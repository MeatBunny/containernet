"""Regression tests for runtime setup, monitoring and cleanup."""

import subprocess
import sys
from unittest.mock import Mock, patch

import pytest

from mininet.clean import bridges
from mininet.net import Containernet
from mininet.node import Docker, Host, Node, OVSSwitch
from mininet.util import LabInUse, errRun, getincrementaldecoder, lockLab, waitListening
from mininet.vm import QEMU


def testLabLockSurvivesFailedStart():
    with lockLab( 'ab', hold=True ):
        net = Containernet( lab='ab', controller=None )
        with patch.object( net, '_start', side_effect=ValueError ), pytest.raises( ValueError ):
            net.start()
        assert net.stopped
        with pytest.raises( LabInUse ):
            lockLab( 'ab' ).close()
    lockLab( 'ab' ).close()


def testForeignLabLock():
    "A user without privileges can neither hold nor imitate the lock of a lab."
    user = dict( user='nobody', group='nogroup', extra_groups=[], cwd='/', text=True,
                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE )
    code = ( 'import socket; lock = socket.socket( socket.AF_UNIX, socket.SOCK_DGRAM ); '
             'lock.bind( "\\0containernet-lab-ab" ); print( "ready", flush=True ); input()' )
    with subprocess.Popen( [ '/usr/bin/python3', '-Ic', code ], **user ) as other:
        assert other.stdout.readline() == 'ready\n'
        with lockLab( 'ab' ):
            with pytest.raises( LabInUse ):
                lockLab( 'ab' ).close()
        with subprocess.Popen( [ 'flock', '-n', '/run/containernet-lab-ab.lock', 'true' ],
                               **user ) as flock:
            assert 'Permission denied' in flock.communicate()[ 1 ]
        other.communicate( '\n' )


def testLabLockOfContainer():
    "The nested deployment has a /run of its own and the devices of the machine."
    with lockLab( 'ab' ):
        nested = subprocess.run(
            [ 'unshare', '-m', 'sh', '-c', 'mount -t tmpfs tmpfs /run && exec "$0" -c "$1"',
              sys.executable, 'from mininet.util import lockLab; lockLab( "ab" )' ],
            stderr=subprocess.PIPE, text=True )
    assert nested.returncode == 1 and 'LabInUse' in nested.stderr


def testBridgeQueryFailure():
    # A failed lookup of the lab id used to look like an unnamed bridge.
    with patch( 'mininet.clean.sh', side_effect=[ 'ab.s1', 's1', '' ] ), \
         patch.object( OVSSwitch, 'bridgeOwners', side_effect=TimeoutError ):
        assert bridges() == []


def testPrivateDirs( tmp_path, monkeypatch ):
    net = Containernet( controller=None )
    try:
        with pytest.raises( ValueError, match='privateDirs' ):
            net.addHost( 'h1', inNamespace=False, privateDirs=[ str( tmp_path ) ] )
        with pytest.raises( RuntimeError, match='privateDirs' ):
            net.addHost( 'h2', privateDirs=[ '/proc/invalid-directory' ] )
        work = tmp_path / 'work'
        work.mkdir()
        monkeypatch.chdir( work )
        host = net.addHost( 'h3', privateDirs=[ str( tmp_path ), str( tmp_path / 'second' ) ] )
        assert host.netPexec( [ 'mountpoint', '-q', str( tmp_path / 'second' ) ] )[ 2 ] == 0
    finally:
        net.stop()


@pytest.fixture
def host():
    net = Containernet( controller=None )
    try:
        yield net.addHost( 'h1' )
    finally:
        net.stop()


def testBinaryOutput( host ):
    "Bytes that are not UTF-8 neither raise nor leave the node busy."
    assert host.cmd( r"printf 'a\377b\n'" ) == 'a\ufffdb\r\n'
    # An incomplete character comes before the prompt.
    assert host.cmd( r"printf 'a\351'" ) == 'a\ufffd'
    assert host.cmd( 'echo ok' ) == 'ok\r\n'
    printf = [ 'sh', '-c', r"printf '\377'; printf '\377' >&2" ]
    assert host.pexec( printf ) == errRun( printf ) == ( '\ufffd', '\ufffd', 0 )


def testLongLine( host ):
    "The terminal of the shell takes 4095 bytes a line and drops the rest."
    for text in 'x' * 4091, '\u00e9' * 2046:
        with pytest.raises( ValueError, match='4095' ):
            host.cmd( 'echo', text )
    assert host.cmd( 'echo', 'x' * 4090 ) == 'x' * 4090 + '\r\n'


def testPopenShellUnset( host, monkeypatch ):
    "A container and a system service have no SHELL."
    monkeypatch.delenv( 'SHELL', raising=False )
    assert host.pexec( 'echo a | wc -c', shell=True ) == ( '2\n', '', 0 )


@pytest.mark.parametrize( 'superclassFirst', [ False, True ] )
def testClassSetup( superclassFirst ):
    "A class and its superclasses each run their setup() once."
    calls = []

    class Base( Node ):
        @classmethod
        def setup( cls ):
            calls.append( 'Base' )

    class Derived( Base ):
        @classmethod
        def setup( cls ):
            calls.append( 'Derived' )

    if superclassFirst:
        Base.checkSetup()
    Derived.checkSetup()
    Derived.checkSetup()
    assert calls == [ 'Base', 'Derived' ]


def testNodeRegistration():
    net = Containernet( controller=None, ipBase='192.0.2.0/30' )
    try:
        with pytest.raises( ValueError ):
            net.addHost( 'bad', cls=Mock( side_effect=ValueError ) )

        def factory( name, **params ):
            net.addHost( 'helper' )
            return Host( name, **params )

        host = net.addHost( 's1', cls=factory )
        assert host.params[ 'ip' ] == '192.0.2.1/30'
        assert net[ 'helper' ].params[ 'ip' ] == '192.0.2.2/30'
        for add in net.addSwitch, net.addController, net.addHost:
            with pytest.raises( ValueError, match='Duplicate node' ):
                add( 's1' )
        assert net[ 's1' ] is host
        net.delHost( host )
    finally:
        net.stop()


def testGivenAddresses():
    "A host with ip= needs no free address in ipBase, but it still counts"
    net = Containernet( controller=None, ipBase='192.0.2.0/30' )
    try:
        for i in range( 1, 4 ):
            net.addHost( 'h%d' % i, ip='198.51.100.%d/24' % i )
            assert net[ 'h%d' % i ].params[ 'ip' ] == '198.51.100.%d/24' % i
        with pytest.raises( AssertionError, match='Not enough' ):
            net.addHost( 'h4' )
    finally:
        net.stop()


def testPingFraction():
    host = Mock( name='host' )
    host.cmd.return_value = '101 packets transmitted, 100 received'
    net = Containernet( controller=None )
    try:
        with patch( 'mininet.net.output' ) as log:
            assert net.ping( [ host ], manualdestip='192.0.2.1' ) == 100 / 101
        log.assert_called_with( '*** Results: 0.990099% dropped (100/101 received)\n' )
    finally:
        net.stop()


def testFailedRouteChange():
    "A refused default route is an error message, and the lab goes on"
    net = Containernet( controller=None )
    try:
        net.addHost( 'alone', defaultRoute='via 10.0.0.9' )
        h1 = net.addHost( 'h1', defaultRoute='via 192.0.2.1' )
        net.addLink( h1, net.addHost( 'h2' ) )
        with patch( 'mininet.node.error' ) as log:
            net.start()
        text = ''.join( call.args[ 0 ] for call in log.call_args_list )
        for name in 'alone', 'h1':
            assert name + ': cannot set the default route: ' in text
        assert net.ping( [ h1, net[ 'h2' ] ] ) == 0
        h1.setDefaultRoute( 'via ' + net[ 'h2' ].IP() )
        before = h1.cmd( 'ip route show default' )
        assert before
        with patch( 'mininet.node.error' ) as log:
            h1.setDefaultRoute( 'missing' )
        assert 'missing' in log.call_args.args[ 0 ]
        assert h1.cmd( 'ip route show default' ) == before
    finally:
        net.stop()


@pytest.mark.parametrize( 'params', [
    {}, dict( inNamespace=False ),
    dict( cls=Docker, dimage='containernet_example:debian13' )
] )
def testRouteOfDeadHost( params ):
    "A host that is not alive raises: its kernel refused nothing"
    net = Containernet( controller=None )
    try:
        host = net.addHost( 'h1', **params )
        with patch( 'mininet.node.error' ) as log:
            host.setDefaultRoute( 'missing' )
        assert 'missing' in log.call_args.args[ 0 ]
        if isinstance( host, Docker ):
            host.dcli.stop( host.did, timeout=0 )
        else:
            host.shell.kill()
            host.shell.wait()
        with pytest.raises( RuntimeError, match='h1: cannot set the default route' ):
            host.setDefaultRoute( 'missing' )
    finally:
        net.stop()


def testDockerUpdateFailure():
    host = object.__new__( Docker )
    host.name, host.dc = 'd1', {}
    host.resources = dict( cpu_shares=512 )
    host.dcli = Mock()
    update = host.dcli.update_container
    update.side_effect = [ ValueError, None ]
    with pytest.raises( ValueError ):
        host.update_resources( cpu_shares=-2 )
    host.update_resources( mem_limit='100m' )
    assert host.resources == dict( cpu_shares=512, mem_limit='100m' )
    assert update.call_args.kwargs.get( 'cpu_shares', 512 ) == 512


def testErrRunDrainsBothPipes():
    # The child exits on alarm if the reader deadlocks.
    code = ( 'import os, signal; signal.alarm(5); os.write(1, b"x"); '
             'os.write(2, b"y" * 1048576)' )
    out, err, status = errRun( [ sys.executable, '-c', code ] )
    assert ( out, len( err ), status ) == ( 'x', 1048576, 0 )


def testProbeDeadline():
    client = Mock( dshell='bash' )
    client.netCmd.return_value = ''
    with patch( 'mininet.util.monotonic', create=True, side_effect=[ 0, .25, 2, 2 ] ), \
         patch( 'mininet.util.sleep' ):
        assert not waitListening( client, timeout=1 )
    client.netCmd.assert_called_once()
    assert float( client.netCmd.call_args.args[ 0 ].split()[ 1 ] ) == .75


def testGuestMonitor():
    vm = object.__new__( QEMU )
    vm.waiting, vm.readbuf, vm.stdin = False, '', None
    vm.decoder = getincrementaldecoder()
    vm._requireAgent = Mock()
    vm.cmd = Mock( return_value='a\nb\n' )
    net = Containernet( controller=None )
    try:
        vm.sendCmd( 'example' )
        assert list( net.monitor( [ vm ] ) ) == [ ( vm, 'a' ), ( vm, 'b' ) ]
        assert not vm.waiting and vm.stdout is vm.stdin
        with pytest.raises( ValueError, match='streaming' ):
            net.iperf( [ 'client', vm ] )
    finally:
        net.stop()
