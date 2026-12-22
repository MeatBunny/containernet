"""Interface changes and Open vSwitch startup and patch ports."""

import os
from shutil import which
import socket

import pytest

from mininet.examples.mobility import MobilitySwitch
from mininet.link import OVSLink, TCLink
from mininet.net import Mininet
from mininet.node import Docker, OVSBridge
from mininet.util import errFail, quietRun


@pytest.fixture
def net():
    network = Mininet( controller=None, switch=OVSBridge )
    try:
        yield network
    finally:
        network.stop()


def testRenameCollision( net ):
    host = net.addHost( 'h1' )
    port = net.addLink( host, net.addHost( 'h2' ) ).intf1
    host.cmd( 'ip link add taken type dummy' )
    for state in 'up', 'down':
        port.ipLink( state )
        with pytest.raises( RuntimeError ):
            port.rename( 'taken' )
        assert port.name == 'h1-eth0' and host.nameToIntf == { port.name: port }
        assert port.isUp() == ( state == 'up' )
    port.rename( 'renamed' )
    assert host.nameToIntf == { 'renamed': port }
    net.delLink( port.link )
    assert 'taken' in host.cmd( 'ip -o link show' )


@pytest.mark.parametrize( 'params', [
    {}, dict( privatePids=True ),
    dict( cls=Docker, dimage='containernet_example:debian13', network_mode='none' )
] )
def testAddressRollback( net, tmp_path, monkeypatch, params ):
    host = net.addHost( 'h1', **params )
    port = net.addLink( host, net.addHost( 'h2' ) ).intf1
    port.setIP( '192.0.2.1/24' )
    port.setIP( '192.0.2.2/24', overwrite=False )
    host.setDefaultRoute( 'via 192.0.2.254' )
    for invalid in '192.0.2.3', '192.0.2.3/33':
        with pytest.raises( ValueError ):
            port.setIP( invalid )
    # Let the kernel flush the old addresses, then fail only the add.
    ip = tmp_path / 'ip'
    ip.write_text( '#!/bin/sh\n[ "$2" != add ] || exit 1\nexec %s "$@"\n' % which( 'ip' ) )
    ip.chmod( 0o755 )
    with monkeypatch.context() as env:
        env.setenv( 'PATH', str( tmp_path ) + ':' + os.environ[ 'PATH' ] )
        with pytest.raises( RuntimeError ):
            port.setIP( '192.0.2.3/24' )
    assert port.IP() == '192.0.2.2'
    assert 'via 192.0.2.254' in host.netCmd( 'ip route show default' )
    for addr in '192.0.2.1/24', '192.0.2.2/24':
        assert addr in port.ipAddr()
    port.setIP( '192.0.2.3/24' )
    assert port.updateIP() == '192.0.2.3'


def testClearLoss( net ):
    port = net.addLink( net.addHost( 'h1' ), net.addHost( 'h2' ), cls=TCLink ).intf1
    net.start()
    # Keep ARP retries from outlasting the simulated outage.
    net.staticArp()
    assert net.ping( timeout=1 ) == 0
    port.config( loss=100 )
    assert net.ping( timeout=1 ) == 100
    port.config( loss=0 )
    assert 'netem' not in port.tc( '%s qdisc show dev %s' )
    assert net.ping( timeout=1 ) == 0


def testPatchDeletionKeepsDevice( net ):
    errFail( 'ip link add cnpatch type dummy' )
    try:
        index = socket.if_nametoindex( 'cnpatch' )
        link = net.addLink( net.addSwitch( 's1' ), net.addSwitch( 's2' ),
                            cls=OVSLink, intfName1='cnpatch' )
        net.delLink( link )
        assert socket.if_nametoindex( 'cnpatch' ) == index
        assert net[ 's1' ].intfNames() == [ 'lo' ]
    finally:
        quietRun( 'ip link del cnpatch' )


def testLivePatch( net ):
    left, right = net.addSwitch( 's1' ), net.addSwitch( 's2' )
    net.addLink( net.addHost( 'h1' ), left )
    net.addLink( net.addHost( 'h2' ), right )
    net.start()
    link = net.addLink( left, right, cls=OVSLink, port1=7, port2=8 )
    assert errFail( 'ovs-vsctl get Interface s1-eth7 ofport' )[ 0 ].strip() == '7'
    port = net.state()[ 'nodes' ][ 's1' ][ 'intfs' ][ -1 ]
    assert port[ 'name' ] == 's1-eth7' and port[ 'up' ]
    assert net.ping( timeout=2 ) == 0
    net.delLink( link )
    assert 's1-eth7' not in quietRun( 'ovs-vsctl list-ports s1' )


def testMoveLivePort():
    net = Mininet( controller=None, switch=MobilitySwitch, lab='ab' )
    try:
        left, right = ( net.addSwitch( name, failMode='standalone' )
                        for name in ( 's1', 's2' ) )
        port = net.addLink( net.addHost( 'h1' ), left ).intf2
        net.addLink( net.addHost( 'h2' ), right )
        net.start()
        left.moveIntf( port, right, port=9 )
        assert 'ab.s1-eth1' not in left.nameToIntf
        assert right.nameToIntf[ 'ab.s2-eth9' ] is port
        assert errFail( 'ovs-vsctl get Interface ab.s2-eth9 ofport' )[ 0 ].strip() == '9'
        assert net.ping( timeout=2 ) == 0
    finally:
        net.stop()


@pytest.mark.parametrize( 'batch', [ False, True ] )
def testSwitchFailure( net, batch ):
    switch = net.addSwitch( 's1', batch=batch )
    switch.bridgeOpts = lambda: ' -- invalid-ovs-command'
    with pytest.raises( Exception, match='ovs-vsctl' ):
        net.start()
    assert not switch.started


def testBatchAddress( net ):
    switch = net.addSwitch( 's1', batch=True, ip='192.0.2.1/24' )
    switch.start( [] )
    assert not switch.started
    switch.batchStartup( [ switch ] )
    assert switch.started
    assert '192.0.2.1/24' in errFail( 'ip -4 address show dev s1' )[ 0 ]
