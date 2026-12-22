"""Regression tests for runtime setup, monitoring and cleanup."""

import sys
from unittest.mock import Mock, patch

import pytest

from mininet.clean import bridges
from mininet.net import Containernet
from mininet.node import Docker, Host, OVSSwitch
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
    net = Containernet( controller=None )
    try:
        h1 = net.addHost( 'h1' )
        net.addLink( h1, net.addHost( 'h2' ) )
        net.start()
        h1.setDefaultRoute( 'via ' + net[ 'h2' ].IP() )
        before = h1.cmd( 'ip route show default' )
        assert before
        with pytest.raises( RuntimeError ):
            h1.setDefaultRoute( 'missing' )
        assert h1.cmd( 'ip route show default' ) == before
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
