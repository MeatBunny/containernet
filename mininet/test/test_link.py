"""Interface changes and Open vSwitch startup and patch ports."""

import os
import re
from shutil import which
import socket
from time import monotonic, sleep
from unittest.mock import patch

import pytest

from mininet.examples.mobility import MobilitySwitch
from mininet.link import Intf, Link, OVSLink, TCLink
from mininet.net import Mininet
from mininet.node import Docker, OVSBridge, OVSSwitch
from mininet.nodelib import LinuxBridge
from mininet.util import errFail, errRun, quietRun


@pytest.fixture
def net():
    network = Mininet( controller=None, switch=OVSBridge )
    try:
        yield network
    finally:
        network.stop()


def waitFor( check, seconds=5 ):
    "Repeat check() until it is true or the time is over"
    end = monotonic() + seconds
    while not check() and monotonic() < end:
        sleep( .1 )
    return check()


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
def testRefusedAddress( net, tmp_path, monkeypatch, params ):
    "A refused address fails with the message of ip. The old addresses are gone, the next one works"
    host = net.addHost( 'h1', **params )
    port = net.addLink( host, net.addHost( 'h2' ) ).intf1
    port.setIP( '192.0.2.1/24' )
    port.setIP( '192.0.2.2/24', overwrite=False )
    for invalid in '192.0.2.3', '192.0.2.3/33':
        with pytest.raises( ValueError ):
            port.setIP( invalid )
    # Let the kernel flush the old addresses, then fail only the add.
    ip = tmp_path / 'ip'
    ip.write_text( '#!/bin/sh\n[ "$2" != add ] || { echo refused >&2; exit 1; }\nexec %s "$@"\n' % which( 'ip' ) )
    ip.chmod( 0o755 )
    with monkeypatch.context() as env:
        env.setenv( 'PATH', str( tmp_path ) + ':' + os.environ[ 'PATH' ] )
        with pytest.raises( RuntimeError, match='refused' ):
            port.setIP( '192.0.2.3/24' )
    assert 'inet ' not in port.ipAddr()
    port.setIP( '192.0.2.3/24' )
    assert port.updateIP() == '192.0.2.3'


def testLinkLocal( net ):
    "An IPv6 address replaces the global address, not the link-local one"
    host = net.addHost( 'h1' )
    port = net.addLink( host, net.addHost( 'h2' ) ).intf1
    net.start()
    local = re.search( 'fe80::[0-9a-f:]+/64', port.ipAddr() ).group()
    for addr in '2001:db8::1/64', '2001:db8::2/64':
        port.setIP( addr )
        assert addr in port.ipAddr()
        assert local in port.ipAddr()
    assert '2001:db8::1/64' not in port.ipAddr()
    port.setIP( 'fe80::1/64' )
    assert local not in port.ipAddr() and 'fe80::1/64' in port.ipAddr()


def testMacState( net ):
    """A new MAC address keeps the state of the link, and the IPv6
       link-local address follows it"""
    port = net.addLink( net.addHost( 'h1' ), net.addHost( 'h2' ) ).intf1
    net.start()
    port.setMAC( '02:00:00:00:00:0a' )
    assert port.isUp()
    assert waitFor( lambda: 'fe80::ff:fe00:a/64' in port.ipAddr() )
    port.ipLink( 'down' )
    port.setMAC( '02:00:00:00:00:0b' )
    assert not port.isUp() and '02:00:00:00:00:0b' in port.ipAddr()
    port.ipLink( 'up' )
    assert waitFor( lambda: 'fe80::ff:fe00:b/64' in port.ipAddr() )


@pytest.mark.parametrize( 'options, params', [
    ( dict( autoSetMacs=True ), {} ), ( {}, dict( mac='00:00:00:00:00:01' ) ) ] )
def testMacKeepsAddress( options, params ):
    """The MAC address that the start gives a host keeps the IPv6 address of
       its link, and the link-local address follows the MAC address"""
    net = Mininet( controller=None, **options )
    try:
        h1, h2 = net.addHost( 'h1', **params ), net.addHost( 'h2' )
        port = net.addLink( h1, h2, params1={ 'ip': '2001:db8::5/64' },
                            params2={ 'ip': '2001:db8::6/64' } ).intf1
        show = 'sysctl -n net/ipv6/conf/%s/keep_addr_on_down' % port
        before = h1.cmd( show )
        net.start()
        assert 'link/ether 00:00:00:00:00:01' in port.ipAddr()
        assert h1.pexec( 'ping -c1 -W2 2001:db8::6' )[ 2 ] == 0
        assert waitFor( lambda: sorted( re.findall( r'inet6 (\S+)', port.ipAddr() ) ) ==
                        [ '2001:db8::5/64', 'fe80::200:ff:fe00:1/64' ] )
        assert h1.cmd( show ) == before
    finally:
        net.stop()


@pytest.mark.parametrize( 'cls', [ Link, TCLink ] )
def testAttachState( net, cls ):
    "A running switch leaves a port down that the script set down"
    switch = net.addSwitch( 's1' )
    first = net.addLink( net.addHost( 'h1' ), switch, cls=cls ).intf2
    first.ipLink( 'down' )
    net.start()
    second = net.addLink( net.addHost( 'h2' ), switch, cls=cls, params2={ 'up': False } ).intf2
    third = net.addLink( net.addHost( 'h3' ), switch, cls=cls ).intf2
    assert [ port.isUp() for port in ( first, second, third ) ] == [ False, False, True ]
    third.ipLink( 'down' )
    switch.attach( third )
    assert not third.isUp()


def testGivenAddress():
    """A given address stays in place of the automatic one. An interface
       without one and the lowest port of a host get the automatic one"""
    net = Mininet( controller=None, autoSetMacs=True )
    try:
        h1, h2, h3 = ( net.addHost( 'h%d' % i ) for i in ( 1, 2, 3 ) )
        net.addLink( h1, h2, params1={ 'ip': '192.0.2.5/24' }, addr1='02:00:00:00:00:05' )
        h1.setIP( '2001:db8::5/64' )
        net.addLink( h3, h1, port1=5, params1={ 'ip': '198.51.100.3/24' } )
        net.addLink( h3, h2, port1=0 )
        net.start()
        for host in h1, h2, h3:
            host.configDefault()
        for name, port, ip, mac in ( ( 'h1', 0, '192.0.2.5/24', '02:00:00:00:00:05' ),
                                     ( 'h2', 0, '10.0.0.2/8', '00:00:00:00:00:02' ),
                                     ( 'h3', 0, '10.0.0.3/8', '00:00:00:00:00:03' ),
                                     ( 'h3', 5, '198.51.100.3/24', None ) ):
            out = net[ name ].intfs[ port ].ipAddr()
            assert re.findall( r'inet (\S+)', out ) == [ ip ]
            assert mac is None or 'link/ether ' + mac in out
        assert '2001:db8::5/64' in h1.intf().ipAddr()
        h1.configDefault( ip='192.0.2.6/24', mac='02:00:00:00:00:06' )
        out = h1.intf().ipAddr()
        assert '192.0.2.6/24' in out and '02:00:00:00:00:06' in out
    finally:
        net.stop()


def testGivenAddresses( net ):
    "The start keeps each address and route that the script gave a link"
    h1, h2 = net.addHost( 'h1' ), net.addHost( 'h2' )
    port = net.addLink( h1, h2, params1={ 'ip': '192.0.2.5/24' },
                        params2={ 'ip': '192.0.2.7/24' } ).intf1
    h1.setIP( '192.0.2.6/24', overwrite=False )
    h1.setHostRoute( '198.51.100.0/24', port.name )
    h2.setIP( '2001:db8::7/64' )
    with patch.object( h1, 'config', wraps=h1.config ) as config:
        net.start()
    # The config() of a subclass still gets an address
    assert config.call_args.kwargs[ 'ip' ] == '192.0.2.6/24'
    assert re.findall( r'inet (\S+)', port.ipAddr() ) == [ '192.0.2.5/24', '192.0.2.6/24' ]
    assert '198.51.100.0/24' in h1.cmd( 'ip route' )
    assert ( h1.IP(), h2.IP() ) == ( '192.0.2.6', '192.0.2.7' )
    assert '2001:db8::7/64' in h2.intf().ipAddr()
    assert net.ping() == 0


def testAddressReady( net ):
    "Hosts can use the IPv6 address of ip= and of setIP() at once"
    hosts = [ net.addHost( 'h%d' % i, ip='2001:db8::%d/64' % i ) for i in ( 1, 2 ) ]
    port = net.addLink( *hosts ).intf1
    net.start()
    # The link-local address can still be tentative
    states = re.findall( 'inet6 2001:db8::.*', ''.join( host.intf().ipAddr() for host in hosts ) )
    assert len( states ) == 2 and 'tentative' not in ' '.join( states )
    assert net.ping() == 0
    port.setIP( '2001:db8::3/64', overwrite=False )
    state = re.search( 'inet6 2001:db8::3/64.*', port.ipAddr() ).group()
    assert 'tentative' not in state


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


@pytest.mark.parametrize( 'ports, names', [
    ( {}, [ 's1-eth1', 's1-eth2' ] ),
    ( dict( port1=5 ), [ 's1-eth5', 's1-eth1' ] ),
    ( dict( port2=1 ), [ 's1-eth2', 's1-eth1' ] )
] )
def testLinkToItself( net, ports, names ):
    "Both ends of a link from a switch to itself get a port, also at runtime"
    # Without a controller, this switch forwards nothing around the loop
    switch = net.addSwitch( 's1', cls=OVSSwitch )
    link = net.addLink( switch, switch, **ports )
    assert [ link.intf1.name, link.intf2.name ] == names
    net.start()
    net.addLink( switch, switch )
    found = quietRun( 'ovs-vsctl list-ports s1' ).split()
    assert set( names ) < set( found ) and len( found ) == 4
    net.delLink( link )
    assert len( quietRun( 'ovs-vsctl list-ports s1' ).split() ) == 2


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


@pytest.mark.parametrize( 'byName', [ False, True ] )
def testAttachAgain( net, byName ):
    "attach() takes a port that addLink() attached, also by its name"
    switch = net.addSwitch( 's1' )
    net.start()
    port = net.addLink( net.addHost( 'h1' ), switch ).intf2
    switch.attach( port.name if byName else port )
    assert quietRun( 'ovs-vsctl list-ports s1' ).split() == [ 's1-eth1' ]


@pytest.fixture
def device():
    "A device of the machine whose name holds the name of the switch s1"
    errFail( 'ip link add cns1 type dummy' )
    try:
        yield 'cns1'
    finally:
        quietRun( 'ip link del cns1' )


def testAttachDevice( net, device ):
    """attach() takes the name of a device of the machine. detach(), delete()
       and the stop of the switch leave the device on the machine."""
    index = socket.if_nametoindex( device )
    switch = net.addSwitch( 's1' )
    net.start()
    for release in ( lambda: switch.detach( device ),
                     lambda: switch.intf( device ).delete() ):
        switch.attach( device )
        assert quietRun( 'ovs-vsctl list-ports s1' ).split() == [ device ]
        release()
        assert not quietRun( 'ovs-vsctl list-ports s1' )
        assert switch.intfNames() == [ 'lo' ]
    switch.attach( device )
    switch.stop()
    assert socket.if_nametoindex( device ) == index
    # A failed attach() leaves no interface in the switch: s2 has no bridge
    other = net.addSwitch( 's2' )
    for name in device, 'cnmissing':
        with pytest.raises( Exception, match='no (bridge|device)' ):
            other.attach( name )
    assert other.intfNames() == [ 'lo' ]


def testListenPort( device ):
    "The OpenFlow port of a switch answers only on the loopback address"
    errFail( 'ip address add 192.0.2.1/24 dev ' + device )
    net = Mininet( controller=None, switch=OVSBridge, listenPort=6654 )
    try:
        net.addSwitch( 's1' )
        net.start()
        show = 'ovs-ofctl --timeout=5 show tcp:%s:6654'
        assert 'dpid:0000000000000001' in errFail( show % '127.0.0.1' )[ 0 ]
        assert errRun( show % '192.0.2.1' )[ 2 ]
    finally:
        net.stop()


@pytest.mark.parametrize( 'cls', [ OVSBridge, LinuxBridge ] )
def testPortAddress( net, cls ):
    "A switch port with an address is in the bridge, the loopback device is not"
    switch = net.addSwitch( 's1', cls=cls )
    for i in 1, 2:
        net.addLink( net.addHost( 'h%d' % i ), switch, params2={ 'ip': '192.0.2.%d/32' % i } )
    net.start()
    assert '192.0.2.1/32' in switch.intf( 's1-eth1' ).ipAddr()
    assert net.ping( timeout=2 ) == 0
    assert not os.path.exists( '/sys/class/net/lo/master' )


def testBridgePortNames( net ):
    "A Linux bridge takes each port, whatever its name"
    switch = net.addSwitch( 's1', cls=LinuxBridge )
    for name in 'left', 'right':
        net.addLink( net.addHost( 'h-' + name ), switch, intfName2=name )
    net.start()
    assert net.ping( timeout=2 ) == 0


def testBridgeLiveLink( net ):
    "A started Linux bridge takes a new port at once, a stopped one at its start"
    switch = net.addSwitch( 's1', cls=LinuxBridge )
    net.addLink( net.addHost( 'h1' ), switch )
    net.start()
    net.addLink( net.addHost( 'h2' ), switch )
    net[ 'h2' ].configDefault()
    assert net.ping( timeout=2 ) == 0
    switch.stop( deleteIntfs=False )
    net.addLink( net.addHost( 'h3' ), switch )
    net[ 'h3' ].configDefault()
    switch.start( [] )
    assert net.ping( timeout=2 ) == 0


def testBridgeInNamespace( net ):
    "A Linux bridge in its own namespace has its first port as default"
    switch = net.addSwitch( 's1', cls=LinuxBridge, inNamespace=True )
    port = net.addLink( net.addHost( 'h1' ), switch ).intf2
    net.addLink( net.addHost( 'h2' ), switch )
    assert switch.defaultIntf() is port and switch.IP() is None
    net.start()
    assert net.ping( timeout=2 ) == 0


@pytest.mark.parametrize( 'cls', [ LinuxBridge, OVSBridge ] )
def testMachineDevice( net, device, cls ):
    "A switch leaves a device of the machine, whatever its name"
    index = socket.if_nametoindex( device )
    switch = net.addSwitch( 's1', cls=cls )
    Intf( device, node=switch )
    end = net.addLink( net.addHost( 'h1' ), switch, intfName2='left' ).intf2
    net.start()
    assert os.path.exists( '/sys/class/net/%s/master' % device )
    switch.stop()
    assert socket.if_nametoindex( device ) == index
    assert not os.path.exists( '/sys/class/net/' + end.name )
