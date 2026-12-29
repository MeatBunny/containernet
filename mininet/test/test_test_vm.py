"""The reasons that util/test-vm gives for a failed run, and the verdict on GitHub."""

from contextlib import ExitStack
import ctypes
import hashlib
from hashlib import sha256
from itertools import count
import mmap
import os
from pathlib import Path
import random
import re
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
from threading import Thread
from time import monotonic, sleep
from unittest.mock import Mock, call, patch

import pytest

from mininet.teardown import attempt


ROOT = Path( __file__ ).resolve().parents[ 2 ]


def testReasons():
    "util/test-vm tells a fault of the network from one of the boot or the install."
    tool = runpy.run_path( str( ROOT / 'util/test-vm' ) )
    network, install = tool[ 'networkFault' ], tool[ 'installFault' ]
    lookup = "Temporary failure resolving 'deb.debian.org'"
    routed = 'TEST-VM network\r\ndefault via 192.168.150.1 dev ens3\r\n'
    assert network( 'Kernel panic - not syncing\r\n' ) is None and network( routed ) is None
    assert network( 'TEST-VM network\r\nlo UNKNOWN 127.0.0.1/8\r\n' ) == 'the test VM has no default route'
    assert network( routed + lookup + '\r\n' ) == lookup
    fatal = 'fatal: [localhost]: FAILED! => no such package'
    # A download that passed at a later try is not the cause.
    assert install( lookup + '\n' + 'ok\n' * 30 + fatal + '\nPLAY RECAP\n' ) == fatal
    assert install( fatal + '\n' + lookup + '\n' ) == lookup
    # The installer of a desktop sends its journal.
    missing = 'Dec 28 23:31:08 ubuntu subiquity_log.2666[22390]: E: Unable to locate package jq'
    assert install( missing + '\n[ 1699.342321] reboot: Power down\n' ) == missing
    assert install( '' ) == 'no output'


def testBootReason( tmp_path ):
    "The reason of a failed boot has the end of the console, without control sequences."
    boot = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'boot' ]
    console = tmp_path / 'console.log'
    net = Mock( **{ 'addVM.return_value.start.side_effect': TimeoutError( 'no agent' ) } )
    with patch.dict( boot.__globals__, Thread=Mock() ):
        for text, end in ( ( '\x1b[2J\x1b[001;001H\x1b[=3hNo bootable\r\ndevice\r\n', 'No bootable device' ), ( '', 'empty' ) ):
            console.write_text( text )
            with pytest.raises( RuntimeError ) as caught:
                boot( net, 'vm1', Path( 'os.qcow2' ), console )
            assert str( caught.value ) == 'no agent. The end of the console: ' + end


def testDownload( tmp_path ):
    "util/test-vm takes the newest image of a name and refuses a wrong checksum."
    download = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'download' ]
    sums = [ '0' * 64 + '  os-2026.4c-amd64.img', '1' * 64 + '  os-2026.10.1a-amd64.img',
             sha256( b'new' ).hexdigest() + ' *os-2026.10.1c-amd64.img', '2' * 64 + '  os-2026.10.1-amd64.img',
             '3' * 64 + '  os-2026.10-amd64.img', '4' * 64 + '  os-2026.10.1c-amd64.img.torrent',
             '5' * 64 + '  os-2027.1-other.img', '6' * 64 + '  os-2027.1-server-amd64.img' ]

    def curl( url, *options ):
        if options:
            Path( options[ 1 ] ).write_bytes( b'new' )
        return '\n'.join( sums ) + '\n'

    with patch.dict( download.__globals__, curl=curl ):
        image = download( 'https://localhost/', 'SHA256SUMS', 'os-*-amd64.img', tmp_path )
        assert image.name == 'os-2026.10.1c-amd64.img' and image.read_bytes() == b'new'
        with pytest.raises( RuntimeError, match='checksum mismatch' ):
            download( 'https://localhost/', 'SHA256SUMS', 'os-*-other.img', tmp_path )
        with pytest.raises( RuntimeError, match='does not name' ):
            download( 'https://localhost/', 'SHA256SUMS', 'os-*.iso', tmp_path )
        sums[ : ] = [ '# os.img: 3 bytes', 'SHA256 (os.img) = ' + sha256( b'new' ).hexdigest() ]
        assert download( 'https://localhost/', 'CHECKSUM', 'os.img', tmp_path ).read_bytes() == b'new'


def testRetry( capsys ):
    "util/test-vm tries again when a server ends the connection without an answer, and shows each download."
    curl = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'curl' ]
    requests = []
    with socket.create_server( ( '127.0.0.1', 0 ) ) as server:
        def serve():
            server.accept()[ 0 ].close()
            requests.append( 'closed' )
            with server.accept()[ 0 ] as connection:
                requests.append( connection.recv( 4096 ) )
                connection.sendall( b'HTTP/1.0 200 OK\r\n\r\nsums' )
        Thread( target=serve, daemon=True ).start()
        url = 'http://127.0.0.1:%d/' % server.getsockname()[ 1 ]
        assert curl( url ) == 'sums'
        out, shown = capsys.readouterr()
        assert len( requests ) == 2
        # What curl says about the failed try comes first, in the words of its version.
        assert re.fullmatch( r'.*\S.*\n%s from 127\.0\.0\.1: 4 bytes in .*\n' % re.escape( url ), shown, re.S )
        # The workflow reads the output of --image-key.
        assert not out
    with pytest.raises( RuntimeError, match=r'curl: \(7\)' ):
        curl( 'http://127.0.0.1:9/', '--retry', '0' )


@pytest.mark.parametrize( 'answered', range( 4 ) )
def testDeadVM( tmp_path, answered ):
    "A test VM that dies is reported after about 5 minutes, also when it dies during the copy of its results."
    follow = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'follow' ]
    ( tmp_path / 'console.log' ).touch()
    clock, calls = [ 0 ], []

    def call( *_args, timeout, **_options ):
        calls.append( timeout )
        if len( calls ) > answered:
            clock[ 0 ] += timeout
            raise TimeoutError( 'no answer' )
        return 'active\n', '', 0

    def pause( seconds ):
        clock[ 0 ] += seconds

    vm = Mock( **{ 'process.poll.return_value': None }, copyFrom=call, pexec=call )
    with patch.dict( follow.__globals__, sleep=pause, monotonic=lambda: clock[ 0 ] ), \
         pytest.raises( RuntimeError, match='does not answer' ):
        follow( vm, tmp_path )
    assert 300 < clock[ 0 ] < 400


def testRecord( tmp_path ):
    "A record has all output of its command while it runs, and its command ends with the run."
    record = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'record' ]
    path = tmp_path / 'record.txt'
    with ExitStack() as cleanup:
        record( cleanup, path, 'sh', '-c', 'echo $$; echo error >&2; exec sleep 60' )
        limit = monotonic() + 30
        while not path.read_text().endswith( 'error\n' ):
            assert monotonic() < limit
            sleep( .1 )
        process = Path( '/proc', path.read_text().split()[ 0 ] )
        assert process.exists()
    assert not process.exists()


def testMirror( tmp_path, capsys ):
    "While the suite runs, the results directory gets what the test VM has written so far."
    follow = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'follow' ]
    out, results, rounds = tmp_path / 'out', tmp_path / 'results', []
    ( out / 'checks' ).mkdir( parents=True )
    results.mkdir()
    ( out / 'log' ).write_text( 'first\nsec' )

    def copyFrom( _source, destination, **_options ):
        with tarfile.open( destination, 'w:gz' ) as tar:
            tar.add( out, '.' )

    def pexec( command, **_options ):
        return 'entry\n' if 'journalctl' in command else 'active\ninstall 0 9\n' if 'is-active' in command else '', '', 0

    def pause( _seconds ):
        rounds.append( capsys.readouterr().out )
        if len( rounds ) == 2:
            raise KeyboardInterrupt
        ( out / 'log' ).write_text( 'first\nsecond\nthi' )
        ( out / 'checks/09.ts' ).write_text( '== phase' )

    with patch.dict( follow.__globals__, sleep=pause ), pytest.raises( KeyboardInterrupt ):
        follow( Mock( copyFrom=copyFrom, pexec=pexec ), results )
    assert rounds[ 0 ].startswith( 'first\n' ) and rounds[ 1 ] == 'second\n'
    assert ( results / 'log' ).read_text() == 'first\nsecond\nthi'
    assert ( results / 'checks/09.ts' ).read_text() == '== phase'
    assert ( results / 'journal.txt' ).read_text() == 'entry\nentry\n'


def testLoad():
    "The load record has a line with a time for each sample."
    with subprocess.Popen( [ 'bash', ROOT / 'util/load.sh', '1' ], stdout=subprocess.PIPE, text=True ) as load:
        lines = [ load.stdout.readline() for _ in range( 4 ) ]
        load.terminate()
    columns = lines[ 1 ].split()
    assert { 'r', 'free', 'us', 'st', 'UTC' } <= set( columns )
    more = r'load N \| waits cpu N memory N io N \| / \S+ free \| in N kB/s \| KVM N exits/s' \
           r' \| QEMU( -|( \w+: N){2}) \| (\w+ N ){7}\n'
    more = more.replace( 'N', r'[\d.-]+' )
    for line in lines[ 2: ]:
        usual, _, rest = line.partition( ' | ' )
        # The time has two words below one heading.
        assert len( usual.split() ) == len( columns ) + 1 and re.fullmatch( more, rest ), line


def testCompress( tmp_path ):
    "A signal while util/test-vm compresses the image of a desktop leaves no file."
    install = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'install' ]
    images = tmp_path / 'images'

    def command( cmd, **_kwargs ):
        if 'convert' in cmd:
            cmd[ -1 ].touch()
            assert list( images.iterdir() )
            sys.exit( 143 )

    def boot( _net, _name, _disk, console, **_params ):
        console.write_text( 'INSTALLER-DONE\n' )
        return Mock( **{ 'process.wait.return_value': 0 } )

    fakes = dict( boot=boot, writeFatDisk=Mock() )
    with patch.dict( install.__globals__, fakes ), patch( 'subprocess.run', command ), \
         pytest.raises( SystemExit ), ExitStack() as cleanup:
        install( Mock(), tmp_path / 'os.iso', images / 'os.qcow2', tmp_path, cleanup )
    assert not list( images.iterdir() )


def testImageKey( tmp_path, capsys ):
    "The key of a stored image changes with its system, its ISO and its recipe, not with the rest of util/test-vm."
    source, copy = ( ROOT / 'util/test-vm' ).read_text(), tmp_path / 'test-vm'

    def key( system='ubuntu26.04-desktop', iso='1', old='', new='' ):
        assert old in source
        copy.write_text( source.replace( old, new ) )
        main = runpy.run_path( str( copy ) )[ 'main' ]
        sums = '0' * 64 + ' *ubuntu-1.2-desktop-amd64.iso\n' + iso * 64 + ' *ubuntu-1.10-desktop-amd64.iso\n'
        with patch.dict( main.__globals__, curl=lambda _url: sums ), \
             patch( 'sys.argv', [ 'test-vm', '--image-key', system ] ):
            main()
        return capsys.readouterr().out

    first = key()
    assert re.fullmatch( 'ubuntu26.04-desktop-[0-9a-f]{64}-1{64}\n', first )
    assert first == key( old='The end of the console', new='The console' )
    assert first == key( old="diskSize='40G'", new="diskSize='50G'" )
    changed = [ key( system='ubuntu24.04-desktop' ), key( iso='2' ), key( old="'direct'", new="'lvm'" ),
                key( old="size='40G'", new="size='50G'" ), key( old='memory=8192', new='memory=4096' ),
                key( old='compression_type=zstd', new='compression_type=zlib' ) ]
    assert len( { first, *changed } ) == 7


def testRecipe( tmp_path ):
    "The installer gets only what its recipe and the ISO give. A new input belongs in the recipe, for the key."
    tool = runpy.run_path( str( ROOT / 'util/test-vm' ) )
    recipe, install = tool[ 'RECIPE' ], tool[ 'install' ]
    iso, disk, seed, mount, image = ( tmp_path / name for name in ( 'os.iso', 'disk.qcow2', 'seed.img', 'mount', 'os.qcow2' ) )
    net, writeFatDisk, commands = Mock(), Mock(), []
    vm = net.addVM.return_value
    vm.start.side_effect = lambda: ( tmp_path / 'installer.log' ).write_text( 'INSTALLER-DONE\n' )
    vm.process.wait.return_value = 0

    def command( cmd, **_kwargs ):
        commands.append( cmd )
        if 'convert' in cmd:
            cmd[ -1 ].touch()

    with patch.dict( install.__globals__, Thread=Mock(), writeFatDisk=writeFatDisk ), \
         patch( 'subprocess.run', command ), ExitStack() as cleanup:
        install( net, iso, image, tmp_path, cleanup )
    assert commands == [ [ 'qemu-img', 'create', '-q', '-f', 'qcow2', disk, recipe[ 'size' ] ],
                         [ 'mount', '-o', 'loop,ro', iso, mount ],
                         [ 'qemu-img', 'convert', *recipe[ 'convert' ], disk, image.with_suffix( '.part' ) ],
                         [ 'umount', mount ] ]
    writeFatDisk.assert_called_once_with( seed, { name: text.encode() for name, text in recipe[ 'seed' ].items() } )
    net.addVM.assert_called_once_with( 'installer', disk, ip=None, bootTimeout=600, seed=seed, cdrom=iso,
                                       kernel=mount / 'casper/vmlinuz', initramfs=mount / 'casper/initrd',
                                       persistent=True, agent=False, cmdline=recipe[ 'cmdline' ], **recipe[ 'machine' ] )


@pytest.mark.parametrize( 'whole', [ True, False ] )
def testStoredImage( tmp_path, whole ):
    "util/test-vm starts from a stored image, but not from the part of one that a failed restore left."
    run = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'run' ]
    disk, stored = tmp_path / 'disk.raw', tmp_path / 'ubuntu26.04-desktop.qcow2'
    disk.write_bytes( random.Random( 1 ).randbytes( 4 << 20 ) )
    subprocess.run( [ 'qemu-img', 'convert', '-c', '-f', 'raw', '-O', 'qcow2', disk, stored ], check=True )
    if not whole:
        os.truncate( stored, stored.stat().st_size // 2 )
    fakes = dict( os=Mock(), IMAGES=tmp_path, startLab=Mock(), download=Mock( side_effect=RuntimeError( 'download' ) ),
                  boot=Mock( side_effect=RuntimeError( 'boot' ) ) )
    with patch.dict( run.__globals__, fakes ), pytest.raises( RuntimeError, match='boot' if whole else 'download' ):
        run( 'ubuntu26.04-desktop', tmp_path, tmp_path, Mock(), [] )
    assert stored.exists() == whole


def testMissingKVM( tmp_path ):
    "A test VM without KVM is a failure of the platform."
    run = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'run' ]
    vm = Mock( **{ 'pexec.return_value': ( '', '', 1 ), 'cmd.return_value': '' } )
    fakes = dict( os=Mock(), download=Mock(), startLab=Mock(), boot=Mock( return_value=vm ),
                  guest=Mock( return_value='' ) )
    with patch.dict( run.__globals__, fakes ), pytest.raises( RuntimeError ) as caught:
        run( 'debian13-server', tmp_path, tmp_path, Mock(), [] )
    ( tmp_path / 'failed' ).write_text( str( caught.value ) )
    # Only the result: the message in the output of this test would hide its failure.
    code = subprocess.run( [ sys.executable, ROOT / '.github/judge.py', tmp_path ], stdout=subprocess.DEVNULL ).returncode
    assert code == 75


@pytest.mark.parametrize( 'keep, ended, served', [ ( True, None, True ), ( True, 1, False ), ( False, None, False ) ] )
def testKeep( tmp_path, keep, ended, served ):
    "After a failure, --keep serves the lab when the results are complete and while the VM runs."
    run = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'run' ]
    vm, calls, errors = Mock( **{ 'process.poll.return_value': ended } ), Mock(), []
    calls.serve.side_effect = lambda _cli: calls.reason( ( tmp_path / 'failed' ).read_text() )
    fakes = dict( os=Mock(), signal=Mock(), CLI=Mock(), download=Mock(), boot=Mock( return_value=vm ),
                  startLab=Mock( return_value=dict( vm1=vm ) ), guest=Mock( side_effect=RuntimeError( 'broken' ) ),
                  collect=calls.collect, serve=calls.serve )
    with patch.dict( run.__globals__, fakes ), ExitStack() as cleanup:
        attempt( errors, run, 'debian13-server', tmp_path, tmp_path, cleanup, errors, False, keep )
    assert [ call[ 0 ] for call in calls.mock_calls ] == [ 'collect' ] + [ 'serve', 'reason' ] * served
    if served:
        calls.reason.assert_called_once_with( 'boot: broken\n' )
    assert len( errors ) == 1


@pytest.mark.parametrize( 'late', [ False, True ] )
def testSigterm( tmp_path, late ):
    "SIGTERM ends a run of --keep with the whole cleanup, also after a failure and when sudo sends it on a second time."
    main = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'main' ]
    calls, works, vm = [], [], Mock( **{ 'process.poll.return_value': None } )

    def startLab( _results, cleanup, _errors ):
        cleanup.callback( lambda: calls.append( works[ 0 ].exists() ) )
        cleanup.callback( signal.raise_signal, signal.SIGTERM )
        return dict( vm1=vm )

    def guest( *_args, **_kwargs ):
        if not late:
            signal.raise_signal( signal.SIGTERM )
        raise RuntimeError( 'broken' )

    def collect( *_args ):
        signal.raise_signal( signal.SIGTERM )
        raise RuntimeError( 'collect' )

    fakes = dict( os=Mock(), download=lambda *args: works.append( args[ -1 ] ), startLab=startLab, guest=guest,
                  boot=Mock( return_value=vm ), collect=collect, CLI=Mock(),
                  serve=lambda _cli: calls.append( 'served' ) )
    old = signal.signal( signal.SIGTERM, lambda *_args: None )
    try:
        with patch.dict( main.__globals__, fakes ), pytest.raises( SystemExit ) as caught, \
             patch( 'sys.argv', [ 'test-vm', '--keep', 'debian13-server', str( tmp_path / 'results' ) ] ):
            main()
    finally:
        signal.signal( signal.SIGTERM, old )
    assert calls == [ True ] and caught.value.code == 143


def testJudge( tmp_path ):
    "Only a failure that is entirely one of the platform gives exit code 75."
    parts = [ tmp_path / ( part + '.xml' ) for part in ( 'unit', 'examples', 'checks' ) ]
    failed = tmp_path / 'failed'
    # Not the real list: its text in the output of this test would hide a failure of this test.
    script = shutil.copy( ROOT / '.github/judge.py', tmp_path )
    ( tmp_path / 'platform-failures.txt' ).write_text( '# Of a test (\n\nanother fault\nbroken [a-z]+ machine\n\n' )

    def judge():
        proc = subprocess.run( [ sys.executable, script, tmp_path, '68-vm-node' ],
                               stdout=subprocess.PIPE, text=True )
        return proc.returncode, proc.stdout.splitlines()

    for reason, code in ( ( 'boot: Kernel panic', 1 ), ( 'boot: timed out. broken test machine', 75 ) ):
        failed.write_text( reason + '\n' )
        rc, lines = judge()
        assert rc == code and len( lines ) == 1 and lines[ 0 ].endswith( '::' + reason )
    failed.unlink()
    assert judge()[ 0 ] == 1 and len( judge()[ 1 ] ) == 4  # three parts and the guest
    suite = '<testsuite><testcase name="testCheck[68-vm-node]">%s</testcase></testsuite>'
    for path in parts:
        path.write_text( suite % '' )
    assert judge() == ( 0, [] )
    failed.write_text( 'tests: TimeoutError\n' )
    assert judge() == ( 1, [ '::error::tests: TimeoutError' ] )
    # An interrupted pytest writes a case without a name.
    parts[ 2 ].write_text( ( suite % '' ).replace( '</testsuite>', '<testcase time="0.001" /></testsuite>' ) )
    assert judge() == ( 1, [ '::error::tests: TimeoutError' ] )
    failed.unlink()
    assert judge() == ( 1, [ '::error::checks: pytest was interrupted' ] )
    parts[ 2 ].write_text( suite % '' )
    failed.write_text( 'tests: unit (exit code 1)\n' )
    for output, code in ( ( 'broken test machine', 75 ), ( 'AssertionError', 1 ) ):
        parts[ 0 ].write_text( suite % ( '<failure message="wrong">%s</failure>' % output ) )
        rc, lines = judge()
        assert rc == code and len( lines ) == 1 and 'testCheck[68-vm-node]' in lines[ 0 ]
    parts[ 1 ].unlink()
    assert judge() == ( 1, [ '::error::tests: unit (exit code 1)', '::error::testCheck[68-vm-node]: wrong' ] )


def judge( results, content ):
    "The exit code and the lines of judge.py for a unit test with this content of its junit case"
    for part, text in ( 'unit', content ), ( 'examples', '' ), ( 'checks', '' ):
        ( results / ( part + '.xml' ) ).write_text( '<testsuite><testcase name="testCheck[68-vm-node]">%s</testcase></testsuite>' % text )
    proc = subprocess.run( [ sys.executable, ROOT / '.github/judge.py', results, '68-vm-node' ],
                           stdout=subprocess.PIPE, text=True )
    return proc.returncode, proc.stdout.splitlines()


@pytest.mark.parametrize( 'error, code', [ ( 'NameError: startLabs', 1 ),
                                           ( 'RuntimeError: /dev/kvm is missing or does not open: ENOENT', 75 ) ] )
def testQuotedSource( tmp_path, error, code ):
    "Only the exception in a traceback is a sign of a failure of the platform, not the source code."
    rc, lines = judge( tmp_path, '''<failure message="wrong">
        except OSError as exc:
            raise RuntimeError( '/dev/kvm is missing or does not open: %%s' %% exc )
&gt;       net = startLabs( results )
E       %s

util/test-vm:458: Error</failure>''' % error )
    assert rc == code and len( lines ) == 1


@pytest.mark.parametrize( 'text, code', [
    ( "E       AssertionError: assert (75 == 1)\nE        +  where 75 = len(['testOther: KVM internal error. Suberror: 1'])", 1 ),
    ( "E       assert ['KVM internal error. Suberror: 1'] == []\nE         Left contains one more item: 'KVM internal error'", 1 ),
    ( "E       AssertionError: 'ok' not found in 'vm1: KVM internal error. Suberror: 1'", 1 ),
    ( 'E       AssertionError: vm1 ended: KVM internal error. Suberror: 1\nE       assert 0\n\nE       TypeError: no', 1 ),
    ( 'E       assert 0\n\nE       RuntimeError: vm1 ended: KVM internal error. Suberror: 1', 75 ) ] )
def testQuotedValue( tmp_path, text, code ):
    "The message of an assertion and the values that pytest shows for it are no sign of a failure of the platform."
    assert judge( tmp_path, '<failure message="wrong">%s</failure>' % text )[ 0 ] == code


def testGuestLog( tmp_path, capsys ):
    "Check 68 finds the whole kernel log in the memory of a guest, wherever it lies."
    source = ( ROOT / 'checks/68-vm-node.sh' ).read_text()
    names = dict( Path=Path, re=re, work=tmp_path )
    exec( source[ source.index( 'def showKernel' ):source.index( 'def withEvidence' ) ], names )
    # A small process stands in for the hypervisor: pytest can have an area larger than the memory of the guest.
    hold = 'import mmap, sys; memory = mmap.mmap( int( sys.argv[ 1 ] ), 0 ); print( flush=True ); sys.stdin.read()'
    vm = Mock( cgroupPath=tmp_path, memory=64 )
    vm.name = 'vm1'
    # As long as the buffer of the kernel, with the binary start of a record after each line
    log = b'Linux version 6.12\0' + bytes( range( 8 ) ) + b'Command line: quiet\0' + \
          b'usual line\0\1\2' * 9000 + b'Kernel panic - not syncing: NMI\0'
    fd = os.memfd_create( 'guest' )
    os.truncate( fd, 64 << 20 )
    with open( fd, 'r+b' ), mmap.mmap( fd, 0 ) as memory, \
         subprocess.Popen( [ sys.executable, '-c', hold, str( fd ) ], pass_fds=[ fd ],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE ) as hypervisor:
        assert hypervisor.stdout.readline() == b'\n'
        ( tmp_path / 'cgroup.procs' ).write_text( str( hypervisor.pid ) )
        names[ 'showKernel' ]( vm )
        assert capsys.readouterr().out.startswith( 'No ' )
        # The function reads 16 MiB and a bit more at a time.
        for place in 0, ( 16 << 20 ) - 9, ( 16 << 20 ) + ( 200 << 10 ), ( 64 << 20 ) - len( log ):
            memory[ place:place + len( log ) ] = log
            names[ 'showKernel' ]( vm )
            memory[ place:place + len( log ) ] = bytes( len( log ) )
            assert capsys.readouterr().out.endswith( 'Kernel panic - not syncing: NMI\n' ), place
            assert ( tmp_path / 'vm1-memory.console' ).read_text().count( 'usual line' ) == 9000


def testChecksum():
    "Check 68 gets the right checksum of a disk with holes and leaves no page of it in the page cache."
    source = ( ROOT / 'checks/68-vm-node.sh' ).read_text()
    data = bytearray( 40 << 20 )
    # /tmp can be in memory: its files are always in the page cache.
    with tempfile.NamedTemporaryFile( dir='/var/tmp' ) as disk:
        disk.truncate( len( data ) )
        for place in 0, ( 16 << 20 ) - 4096, 30 << 20:
            data[ place:place + 8192 ] = random.Random( place ).randbytes( 8192 )
            disk.seek( place )
            disk.write( data[ place:place + 8192 ] )
        disk.flush()
        os.fsync( disk.fileno() )
        names = dict( hashlib=hashlib, image=Path( disk.name ), os=os )
        exec( source[ source.index( 'def checksum' ):source.index( 'def lab' ) ], names )
        assert names[ 'checksum' ]() == sha256( data ).hexdigest()
        pages = ctypes.create_string_buffer( len( data ) // mmap.PAGESIZE )
        with mmap.mmap( disk.fileno(), 0, access=mmap.ACCESS_COPY ) as memory:
            start = ctypes.c_char.from_buffer( memory )
            assert ctypes.CDLL( None ).mincore( ctypes.byref( start ), ctypes.c_size_t( len( data ) ), pages ) == 0
            del start  # The mapping cannot end before it.
        assert sum( page & 1 for page in pages.raw ) == 0


def testMemoryRecord( capsys ):
    "A failed record of the memory in check 68 does not replace the reason of a failed start."
    source = ( ROOT / 'checks/68-vm-node.sh' ).read_text()
    names = dict( VM=Mock( **{ 'start.side_effect': TimeoutError( 'boot' ) } ), stolen=lambda: 0, access=lambda: '-',
                  time=Mock( **{ 'monotonic.return_value': 0 } ) )
    exec( source[ source.index( 'def showMemory' ):source.index( 'def showMachine' ) ], names )
    names[ 'showMemory' ] = Mock( __name__='showMemory', side_effect=ProcessLookupError( 'ended' ) )
    with pytest.raises( TimeoutError, match='boot' ):
        names[ 'timedStart' ]( Mock() )
    assert capsys.readouterr().out.count( 'showMemory failed: ' ) == 2


def testSilentGuest( capsys ):
    "After a command without an answer, check 68 shows each guest that runs, also when its agent stays silent."
    class Guest:
        def __init__( self, state ):
            self.name, self.backend, self.state = 'vm1', 'qemu', state
            self.cmd = Mock( side_effect=TimeoutError( 'silent' ) )

    source = ( ROOT / 'checks/68-vm-node.sh' ).read_text()
    steps = { step: Mock( __name__=step ) for step in re.findall( r'^def (show\w+)\(vm\b', source, re.M ) }
    names = dict( steps, VM=Guest )
    for start, end in ( 'def tryShow', 'starts = []' ), ( 'def withEvidence', 'VM.start = timedStart' ):
        exec( source[ source.index( start ):source.index( end ) ], names )
    Guest._showGuest = names[ 'withEvidence' ]( Mock( __name__='show', side_effect=KeyError( 'counters' ) ) )
    guests = [ Guest( state ) for state in ( 'ready', 'stopped', 'ready' ) ]
    names[ 'showSilent' ]( Mock( hosts=[ Mock(), *guests ] ) )
    assert steps[ 'showKernel' ].mock_calls == [ call( guests[ 0 ] ), call( guests[ 2 ] ) ]
    out = capsys.readouterr().out
    assert out.count( "showProcesses failed: TimeoutError('silent')" ) == out.count( "show failed: KeyError('counters')" ) == 2


@pytest.mark.parametrize( 'first, later', [ ( 30, [ 400, 240 ] ), ( 100, [ 400, 300 ] ), ( 197, [ 591, 591 ] ),
                                            ( 390, [ 1000, 1000 ] ) ] )
def testBootLimit( capsys, first, later ):
    "In check 68, the time of the first start sets the boot limit of the later guests on a slow machine."
    source = ( ROOT / 'checks/68-vm-node.sh' ).read_text()
    names = dict( VM=Mock(), stolen=lambda: 0, access=lambda: '-', time=Mock( monotonic=Mock( side_effect=count( 0, first ) ) ) )
    exec( source[ source.index( 'def showMemory' ):source.index( 'def showMachine' ) ], names )
    names[ 'showMemory' ] = Mock( __name__='showMemory' )
    guests = [ Mock( bootTimeout=limit ) for limit in ( 400, 400, 240 ) ]
    for vm in guests:
        names[ 'timedStart' ]( vm )
    assert [ vm.bootTimeout for vm in guests ] == [ 400 ] + later
    assert re.findall( r'^Boot limit of .*: (\d+) s$', capsys.readouterr().out, re.M ) == [ '400', *map( str, later ) ]
