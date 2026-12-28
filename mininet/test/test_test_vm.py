"""The reasons that util/test-vm gives for a failed run, and the verdict on GitHub."""

from contextlib import ExitStack
from pathlib import Path
import re
import runpy
import shutil
import signal
import socket
import subprocess
import sys
from threading import Thread
from unittest.mock import Mock, patch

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
    assert install( '' ) == 'no output'


def testRetry():
    "util/test-vm tries again when a server ends the connection without an answer."
    curl = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'curl' ]
    with socket.create_server( ( '127.0.0.1', 0 ) ) as server:
        def serve():
            server.accept()[ 0 ].close()
            with server.accept()[ 0 ] as connection:
                connection.recv( 4096 )
                connection.sendall( b'HTTP/1.0 200 OK\r\n\r\nsums' )
        Thread( target=serve, daemon=True ).start()
        assert curl( 'http://127.0.0.1:%d/' % server.getsockname()[ 1 ] ) == 'sums'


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
