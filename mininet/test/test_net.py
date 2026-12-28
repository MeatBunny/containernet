#!/usr/bin/env python3

"""Test methods of the class Mininet on small labs of process hosts and
   a bridge without a controller."""

from abc import ABCMeta
from inspect import signature
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from mininet.clean import cleanup
from mininet.link import Link
from mininet.net import Containernet, Mininet
from mininet.node import Host, OVSBridge, RemoteController
from mininet.topo import SingleSwitchTopo
from mininet.util import errFail, numCores, quietRun, waitListening
from mininet.vm import seedFiles

# A TCP reset from argv[1] to port 80 of argv[2], for a connection that
# nobody knows. conntrack marks it INVALID.
RST = r'''
import socket, struct, sys
src, dst = sys.argv[ 1: ]
tcp = struct.pack( '>HHIIBBHHH', 40000, 80, 1, 0, 5 << 4, 4, 0, 0, 0 )
pseudo = ( socket.inet_aton( src ) + socket.inet_aton( dst ) +
           struct.pack( '>HH', 6, 20 ) )
c = sum( struct.unpack( '>16H', pseudo + tcp ) )
c = ( c & 0xffff ) + ( c >> 16 )
c = ( c & 0xffff ) + ( c >> 16 )
tcp = tcp[ :16 ] + struct.pack( '>H', ~c & 0xffff ) + tcp[ 18: ]
socket.socket( socket.AF_INET, socket.SOCK_RAW,
               socket.IPPROTO_TCP ).sendto( tcp, ( dst, 0 ) )
'''


def timeout( _signum, _frame ):
    "Stop a test that hangs"
    raise Exception( 'the test did not end within 60 s' )


class testNet( unittest.TestCase ):
    "Test methods of the class Mininet"

    def setUp( self ):
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 60 )

    @staticmethod
    def tearDown():
        signal.alarm( 0 )
        cleanup()

    @staticmethod
    def lab():
        "Start h1 and h2 on the bridge s1"
        net = Mininet( topo=SingleSwitchTopo( 2 ), switch=OVSBridge,
                       controller=None )
        net.start()
        return net

    def testRemoveLinkedHost( self ):
        "Both removal methods forget the links and peer ports"
        net = self.lab()
        try:
            self.assertTrue( net.removeHost( 'h1' ) )
            self.assertEqual( len( net.state()[ 'links' ] ), 1 )
            net.delHost( net[ 'h2' ] )
            self.assertEqual( net.links, [] )
            self.assertEqual( net[ 's1' ].intfNames(), [ 'lo' ] )
            net.addLink( net.addHost( 'h1' ), net[ 's1' ] )
        finally:
            net.stop()

    def testRemoveLinkByNameAndObject( self ):
        "removeLink() takes a name and a node object, as addLink() does"
        net = self.lab()
        try:
            net.removeLink( node1='h1', node2=net[ 's1' ] )
            net.removeLink( node1=net[ 's1' ], node2='h2' )
            self.assertEqual( net.links, [] )
        finally:
            net.stop()

    def testHostWithoutLink( self ):
        "A host without a link starts without a warning"
        net = Mininet( controller=None )
        self.addCleanup( net.stop )
        net.addHost( 'h1' )
        with patch( 'mininet.node.warn' ) as warn:
            net.start()
        warn.assert_not_called()

    def testNameOnlyController( self ):
        "A controller factory that takes only a name works in a lab with an id"
        net = Mininet( topo=SingleSwitchTopo( 1 ), lab='ab', controller=lambda name:
                       RemoteController( name, ip='127.0.0.1', port=6699 ) )
        lab = net[ 'c0' ].lab
        net.stop()
        self.assertEqual( lab, 'ab' )

    def testPingFullBusyBox( self ):
        "pingFull() reads the summary of the BusyBox ping"
        net = Containernet( controller=None )
        try:
            hosts = [ net.addDocker( name, dimage='alpine:latest', shell='sh',
                                     network_mode='none' )
                      for name in ( 'd1', 'd2' ) ]
            net.addLink( *hosts )
            net.start()
            results = [ result for _src, _dst, result in net.pingFull() ]
        finally:
            net.stop()
        for sent, received, low, avg, high, dev in results:
            self.assertEqual( ( sent, received, dev ), ( 1, 1, 0 ) )
            self.assertTrue( 0 < low <= avg <= high )

    @staticmethod
    def vmLab( net, image ):
        "Add vm1 in the range of the NAT, vm2 outside of it and vm3 with DHCP, all on s1"
        s1 = net.addSwitch( 's1' )
        for name, ip in ( 'vm1', '10.0.0.1/24' ), ( 'vm2', '192.0.2.1/24' ), ( 'vm3', None ):
            net.addLink( net.addVM( name, image, firmware=image,
                                    executable='/bin/false', ip=ip ), s1 )

    def testVMState( self ):
        "state() gives the guest address, which the namespace veth does not have"
        net = Containernet( switch=OVSBridge, controller=None )
        with tempfile.NamedTemporaryFile() as image:
            try:
                self.vmLab( net, image.name )
                net.build()
                intf = net.state()[ 'nodes' ][ 'vm1' ][ 'intfs' ][ 0 ]
            finally:
                net.stop()
        self.assertEqual( ( intf[ 'ip' ], intf[ 'prefixLen' ] ), ( '10.0.0.1', 24 ) )

    def testNatUnreachableVM( self ):
        """A VM outside the range of the NAT and a VM with DHCP boot without
           the NAT as gateway, and a message names them"""
        net = Containernet( switch=OVSBridge, controller=None )
        with tempfile.NamedTemporaryFile() as image:
            try:
                self.vmLab( net, image.name )
                natIP = net.addNAT( inNamespace=True ).params[ 'ip' ].split( '/' )[ 0 ]
                with self.assertLogs( 'mininet', 'WARNING' ) as logs:
                    net.build()
                    # As start() does it
                    seeds = [ seedFiles( vm.name, vm._interfaces(), gateway=vm.gateway )
                              for vm in net.get( 'vm1', 'vm2', 'vm3' ) ]
            finally:
                net.stop()
        nics = [ json.loads( seed[ 'network-config' ] )[ 'ethernets' ][ 'nic0' ] for seed in seeds ]
        self.assertEqual( [ nic.get( 'routes' ) for nic in nics ],
                          [ [ { 'to': '0.0.0.0/0', 'via': natIP } ], None, None ] )
        self.assertTrue( nics[ 2 ][ 'dhcp4' ] )
        for name in 'vm2', 'vm3':
            self.assertIn( name, ''.join( logs.output ) )

    def testNatUnsupportedVM( self ):
        """addNAT() before and after build() names each VM whose route
           Containernet cannot set, and the other hosts get their route"""
        for early in True, False:
            with self.subTest( early=early ), tempfile.NamedTemporaryFile() as image:
                net = Containernet( switch=OVSBridge, controller=None )
                try:
                    s1 = net.addSwitch( 's1' )
                    for name, params in ( ( 'win', dict( windows=True, seed=False, agent=True ) ),
                                          ( 'plain', dict( seed=False ) ) ):
                        net.addLink( net.addVM( name, image.name, firmware=image.name,
                                                executable='/bin/false', **params ), s1 )
                    h1 = net.addHost( 'h1' )
                    net.addLink( h1, s1 )
                    if not early:
                        net.build()
                    with self.assertLogs( 'mininet', 'ERROR' ) as logs:
                        nat = net.addNAT( inNamespace=True )
                        if early:
                            net.build()
                    for name in 'win', 'plain':
                        net[ name ].configDefault()
                    route = h1.cmd( 'ip -color=never route show default' )
                finally:
                    net.stop()
                self.assertIn( 'default via %s ' % nat.params[ 'ip' ].split( '/' )[ 0 ], route )
                self.assertEqual( len( logs.output ), 2, logs.output )
                for name, line in zip( ( 'win', 'plain' ), logs.output ):
                    self.assertIn( name + ': cannot set the default route', line )

    def testForeignRemoval( self ):
        "A node or link of another lab stays intact, even with the same names."
        left = Mininet( lab='ab', controller=None )
        self.addCleanup( left.stop )
        right = Mininet( lab='cd', controller=None )
        self.addCleanup( right.stop )
        local = left.addHost( 'h1' )
        other = right.addHost( 'h1' )
        link = right.addLink( other, right.addHost( 'h2' ) )
        with self.subTest( method='removeHost' ):
            self.assertFalse( left.removeHost( other ) )
            self.assertIs( left[ 'h1' ], local )
        with self.subTest( method='delLink' ):
            with self.assertRaises( ValueError ):
                left.delLink( link )
            self.assertIs( link.intf1.node, other )
        with self.subTest( method='delHost' ):
            with self.assertRaises( ValueError ):
                left.delHost( other )
            self.assertIsNone( other.shell.poll() )

    def testStaleHostRemoval( self ):
        "An old host reference cannot remove its replacement."
        net = Mininet( lab='ab', controller=None )
        self.addCleanup( net.stop )
        old = net.addHost( 'h1' )
        self.assertTrue( net.removeHost( old ) )
        new = net.addHost( 'h1' )
        self.assertFalse( net.removeHost( old ) )
        self.assertIs( net[ 'h1' ], new )
        self.assertIsNone( new.shell.poll() )

    def testStopTwice( self ):
        "A second stop() does nothing"
        net = self.lab()
        net.stop()
        net.stop()

    def testRetryStop( self ):
        "A failure leaves only unfinished work for the next stop"
        net = self.lab()
        link = net.links[ 0 ]
        stop = link.stop

        def fail():
            raise RuntimeError( 'link failed' )
        link.stop = fail
        try:
            with self.assertRaisesRegex( RuntimeError, 'link failed' ):
                net.stop()
            self.assertIsNone( net[ 'h2' ].shell )
        finally:
            link.stop = stop
            net.stop()
        self.assertIsNone( link.intf1 )

    def testNatBeforeStart( self ):
        "addNAT() before start() gives the hosts the NAT as default route"
        # The NAT gives the host an address in ipBase. The test range
        # 198.18.0.0/15 keeps it apart from the networks of the host.
        net = Mininet( switch=OVSBridge, controller=None,
                       ipBase='198.18.6.0/24' )
        h1 = net.addHost( 'h1' )
        s1 = net.addSwitch( 's1' )
        net.addLink( h1, s1 )
        nat = net.addNAT()
        net.start()
        route = h1.cmd( 'ip -color=never route show default' )
        natIP = nat.IP()
        net.stop()
        self.assertIn( 'default via %s ' % natIP, route )

    def testNatUnreachable( self ):
        """addNAT() before and after start() leaves the route of the hosts
           alone that cannot reach the NAT, and names them"""
        for early in True, False:
            with self.subTest( early=early ):
                net = Containernet( switch=OVSBridge, controller=None,
                                    ipBase='198.18.6.0/24' )
                try:
                    alone = net.addHost( 'alone' )
                    docker = net.addDocker( 'd1', dimage='containernet_example:debian13' )
                    other = net.addHost( 'other', ip='192.0.2.2/24',
                                         defaultRoute='via 192.0.2.1' )
                    far = net.addHost( 'far', ip='192.0.2.3/24' )
                    h1 = net.addHost( 'h1' )
                    s1 = net.addSwitch( 's1' )
                    net.addLink( other, s1 )
                    net.addLink( far, s1 )
                    if not early:
                        net.addLink( h1, s1 )
                        net.start()
                    with self.assertLogs( 'mininet', 'WARNING' ) as logs:
                        nat = net.addNAT()
                        if early:
                            # A link that comes after the NAT counts too
                            net.addLink( h1, s1 )
                            net.start()
                        else:
                            nat.configDefault()
                    show = 'ip -color=never route show default'
                    routes = { h.name: h.netCmd( show ) for h in ( alone, docker, other, far, h1 ) }
                    natIP = nat.IP()
                finally:
                    net.stop()
                self.assertEqual( routes[ 'alone' ], '' )
                self.assertEqual( routes[ 'far' ], '' )
                self.assertRegex( routes[ 'd1' ], ' dev eth0' )
                self.assertIn( 'via 192.0.2.1 ', routes[ 'other' ] )
                self.assertIn( 'via %s ' % natIP, routes[ 'h1' ] )
                for name in 'alone', 'd1', 'far':
                    self.assertIn( name, ''.join( logs.output ) )

    def testNatKeepsRoute( self ):
        """addNAT() before and after start() keeps the defaultRoute= of a
           host. The other hosts get the last NAT"""
        for early in True, False:
            with self.subTest( early=early ):
                net = Mininet( switch=OVSBridge, controller=None )
                try:
                    hosts = [ net.addHost( 'own', defaultRoute='via 10.0.0.99' ),
                              net.addHost( 'h1' ) ]
                    s1 = net.addSwitch( 's1' )
                    for host in hosts:
                        net.addLink( host, s1 )
                    if not early:
                        net.start()
                    for name in 'nat0', 'nat1':
                        nat = net.addNAT( name, inNamespace=True )
                    if early:
                        net.start()
                    routes = [ host.cmd( 'ip -color=never route show default' )
                               for host in hosts ]
                finally:
                    net.stop()
                self.assertIn( 'default via 10.0.0.99 ', routes[ 0 ] )
                self.assertIn( 'default via %s ' % nat.params[ 'ip' ].split( '/' )[ 0 ],
                               routes[ 1 ] )

    def testCleanupOption( self ):
        "Refuse the old no-op before taking the lab lock"
        with self.assertRaisesRegex( ValueError, 'cleanup' ):
            Mininet( cleanup=True, lab='ab' )

    def testNatDropsInvalid( self ):
        """The NAT drops a packet from the lab that conntrack marks
           INVALID, a TCP reset of an unknown connection, so that it does
           not leave with its lab address. The NAT is in a namespace, and
           its uplink goes to h2, which counts the packets with a lab
           address before its reverse path filter can drop them"""
        net = Mininet( switch=OVSBridge, controller=None )
        h1 = net.addHost( 'h1' )
        s1 = net.addSwitch( 's1' )
        net.addLink( h1, s1 )
        nat = net.addNAT( inNamespace=True )
        h2 = net.addHost( 'h2', ip='192.0.2.2/24' )
        net.addLink( nat, h2, params1={ 'ip': '192.0.2.1/24' } )
        net.start()
        h2.cmd( 'iptables -t raw -A PREROUTING -s 10.0.0.0/8' )
        _out, err, code = h1.pexec( sys.executable, '-c', RST, h1.IP(),
                                    h2.IP() )
        # The ping takes the path of the reset after it
        ping = h1.cmd( 'ping -c1 -W2', h2.IP() )
        counts = h2.cmd( 'iptables-save -c -t raw' )
        net.stop()
        self.assertEqual( code, 0, err )
        self.assertIn( ' 0% packet loss', ping )
        self.assertIn( '[0:0] -A PREROUTING -s 10.0.0.0/8', counts )

    def testNatKeepsForwarding( self ):
        """The stop of a NAT keeps the forwarding while the NAT of another
           lab needs it. The last stop, in either order, puts back the
           state of before the first NAT"""
        before = quietRun( 'sysctl -n net.ipv4.ip_forward' ).strip()
        self.addCleanup( quietRun, 'sysctl net.ipv4.ip_forward=' + before )
        for order in ( 0, 1 ), ( 1, 0 ):
            quietRun( 'sysctl net.ipv4.ip_forward=0' )
            nets = []
            for n in ( 1, 2 ):
                net = Mininet( switch=OVSBridge, controller=None,
                               ipBase='198.18.%d.0/24' % ( 6 + n ) )
                net.addSwitch( 's%d' % n )
                net.addNAT( 'nat%d' % n )
                net.start()
                nets.append( net )
            forward = []
            for n in order:
                nets[ n ].stop()
                forward.append(
                    quietRun( 'sysctl -n net.ipv4.ip_forward' ).strip() )
            self.assertEqual( forward, [ '1', '0' ], order )

    def testNatRangeOfMachine( self ):
        """A NAT starts without a warning when the range of the lab holds a
           network or the default gateway of the machine"""
        self.addCleanup( quietRun, 'ip link del cnrange' )
        for address, gateway in ( ( '10.213.7.1/24', None ),
                                  ( '192.0.2.1/24', '10.213.7.9' ) ):
            with self.subTest( address=address, gateway=gateway ):
                quietRun( 'ip link del cnrange' )
                errFail( 'ip link add cnrange type dummy' )
                errFail( 'ip address add %s dev cnrange' % address )
                errFail( 'ip link set cnrange up' )
                if gateway:
                    errFail( 'ip route add default via %s dev cnrange onlink '
                             'metric 9999' % gateway )
                net = Mininet( topo=SingleSwitchTopo( 1 ), switch=OVSBridge,
                               controller=None, ipBase='10.213.0.0/16' )
                try:
                    with self.assertNoLogs( 'mininet', 'WARNING' ):
                        # As mn --nat: configDefault() and start() both
                        # configure the NAT
                        net.addNAT().configDefault()
                        net.start()
                finally:
                    net.stop()

    def testLinkNotFast( self ):
        "addLink() with fast=False makes a link that works"
        net = Mininet( controller=None )
        h1, h2 = net.addHost( 'h1' ), net.addHost( 'h2' )
        net.addLink( h1, h2, fast=False )
        net.start()
        loss = net.ping( [ h1, h2 ] )
        net.stop()
        self.assertEqual( loss, 0 )

    def testLinkNotFastSubclass( self ):
        """fast=False calls makeIntfPair() of a subclass with the four
           arguments of before, and the link works"""
        class OldLink( Link ):
            "A link class that overrides makeIntfPair() as before"
            @classmethod
            def makeIntfPair( cls, intfname1, intfname2, addr1=None,
                              addr2=None ):
                return Link.makeIntfPair( intfname1, intfname2, addr1, addr2 )
        net = Mininet( controller=None )
        h1, h2 = net.addHost( 'h1' ), net.addHost( 'h2' )
        net.addLink( h1, h2, cls=OldLink, fast=False )
        net.start()
        loss = net.ping( [ h1, h2 ] )
        net.stop()
        self.assertEqual( loss, 0 )

    def testLinkNotFastKeepsDevice( self ):
        """addLink() with fast=False leaves a device of the machine with
           the name of an end alone: it fails with an error. It warns that
           fast is deprecated"""
        quietRun( 'ip link add h1-eth0 type dummy' )
        net = Mininet( controller=None )
        h1, h2 = net.addHost( 'h1' ), net.addHost( 'h2' )
        with self.assertLogs( 'mininet', level='WARNING' ) as logs:
            with self.assertRaisesRegex( Exception, 'h1-eth0' ):
                net.addLink( h1, h2, fast=False )
        device = quietRun( 'ip -d link show h1-eth0' )
        net.stop()
        self.assertIn( 'dummy', device )
        self.assertIn( 'fast=False', logs.output[ 0 ] )

    def testIperfKeepsOtherIperf( self ):
        "An independent server survives even in a shared network namespace."
        other = subprocess.Popen( [ 'iperf', '-s', '-p', '5002' ],
                                  stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL )
        self.addCleanup( other.wait )
        self.addCleanup( other.kill )
        for private in True, False:
            with self.subTest( inNamespace=private ):
                net = Mininet( controller=None )
                try:
                    link = net.addLink( net.addHost( 'h1' ), net.addHost(
                        'h2', inNamespace=private ) )
                    if not private and firewalldRuns():
                        # Else firewalld rejects a connection to the machine.
                        zone = 'firewall-cmd -q --zone=trusted --%s-interface=' + str( link.intf2 )
                        self.addCleanup( quietRun, zone % 'remove' )
                        errFail( zone % 'add' )
                    net.start()
                    result = net.iperf( seconds=1 )
                    self.assertTrue( all( result ), result )
                    self.assertIsNone( other.poll() )
                finally:
                    net.stop()

    def testIntfIfconfig( self ):
        "The old Mininet name Intf.ifconfig() sets a link down and up"
        net = Mininet( controller=None )
        h1, h2 = net.addHost( 'h1' ), net.addHost( 'h2' )
        net.addLink( h1, h2 )
        net.start()
        h1.intf().ifconfig( 'down' )
        down = net.ping( [ h1, h2 ] )
        h1.intf().ifconfig( 'up' )
        up = net.ping( [ h1, h2 ] )
        net.stop()
        self.assertEqual( ( down, up ), ( 100, 0 ) )

    def testIperfOccupied( self ):
        "Do not send measurement traffic to someone else's listener."
        net = self.lab()
        client, server = net.hosts
        other = server.popen( 'iperf -s' )
        try:
            self.assertTrue( waitListening( client, server.IP(), 5001, timeout=3 ) )
            with patch.object( client, 'cmd', wraps=client.cmd ) as calls:
                with self.assertRaisesRegex( RuntimeError, 'iperf' ):
                    net.iperf( seconds=1 )
                self.assertFalse( any( c.args[ 0 ].startswith( 'iperf' )
                                       for c in calls.call_args_list ) )
            self.assertIsNone( other.poll() )
            self.assertFalse( server.waiting )
        finally:
            other.kill()
            other.wait()
            net.stop()

    def testIperfUdpNoReport( self ):
        "iperf() over UDP returns when the server gets nothing"
        net = self.lab()
        net.configLinkStatus( 's1', 'h2', 'down' )
        result = net.iperf( l4Type='UDP', seconds=1 )
        waiting = net.get( 'h2' ).waiting
        net.stop()
        self.assertEqual( result[ 1 ], '' )
        self.assertFalse( waiting )

    def testIperfLateReport( self ):
        """iperf() reads a server report that comes 2 s after the end of
           the client: a filter of the server holds back each line with
           'sec' for 2 s, not the connection line, and drops it at the
           Ctrl-C of iperf()"""
        net = self.lab()
        net.get( 'h2' ).cmd( 'iperf() { stdbuf -oL iperf "$@" | ( trap exit '
                             'INT; while IFS= read -r l; do case $l in *sec*)'
                             ' sleep 2 ;; esac; echo "$l"; done ); }' )
        result = net.iperf( seconds=1 )
        net.stop()
        self.assertRegex( result[ 0 ], r'/sec$' )

    def testIperfTcpNoServer( self ):
        "iperf() over TCP stops the server when the client cannot connect"
        net = self.lab()
        net.configLinkStatus( 's1', 'h2', 'down' )
        with self.assertRaisesRegex( RuntimeError, 'Could not connect to iperf' ):
            net.iperf( seconds=1 )
        waiting = net.get( 'h2' ).waiting
        net.stop()
        self.assertFalse( waiting )

    def testHostLimits( self ):
        "Plain hosts accept quotas and pinning before the first command."
        net = Mininet( controller=None, autoPinCpus=True )
        try:
            host = net.addHost( 'h1', cpu=.1, period_us=50000 )
            leaf = Path( host.cgroupPath )
            limit = leaf / 'cpu.max'
            self.assertEqual( limit.read_text().strip(), '%s 50000' % ( 5000 * numCores() ) )
            cpus = ( leaf.parent / 'cpuset.cpus.effective' ).read_text()
            first = cpus.strip().split( ',' )[ 0 ].split( '-' )[ 0 ]
            self.assertEqual( ( leaf / 'cpuset.cpus' ).read_text().strip(), first )
            start = host.cpuStat()[ 'usage_usec' ]
            self.assertGreater( net.runCpuLimitTest( .1, duration=1 )[ 0 ], 0 )
            self.assertGreater( host.cpuStat()[ 'usage_usec' ], start )
            host.setCPUFrac( -1 )
            self.assertEqual( limit.read_text().strip(), 'max 50000' )
            with self.assertRaises( ValueError ):
                host.setCPUs( [ first ], mems=99999 )
            self.assertEqual( ( leaf / 'cpuset.mems' ).read_text(),
                              ( leaf.parent / 'cpuset.mems.effective' ).read_text() )
        finally:
            net.stop()
        self.assertFalse( leaf.exists() )

    def testFailedDirectHost( self ):
        "An interrupted subclass releases even a detached daemon."
        class Broken( Host, metaclass=ABCMeta ):
            def __init__( self, name ):
                super().__init__( name )
                hosts.append( self )
                self.cmd( '(setsid sleep 166 </dev/null >/dev/null 2>&1 &)' )
                raise KeyboardInterrupt()

        class Derived( Broken ):
            pass

        hosts = []
        self.assertEqual( str( signature( Derived ) ), '(name)' )
        self.assertIs( Derived.__init__, Broken.__init__ )
        with self.assertRaises( KeyboardInterrupt ):
            Derived( 'h1' )
        host = hosts[ 0 ]
        self.addCleanup( host.terminate )
        self.assertFalse( Path( host.cgroupPath ).exists() )
        self.assertIsNone( host.shell )
        self.assertNotIn( host, Host.inToNode.values() )
        self.assertNotIn( host, Host.outToNode.values() )

    def testFailedHost( self ):
        "A failed custom constructor leaves the name free to reuse."
        def fail( name, **params ):
            host = Host( name, **params )
            groups.append( Path( host.cgroupPath ) )
            raise RuntimeError( 'interrupted' )

        groups = []
        net = Mininet( controller=None )
        try:
            with self.assertRaisesRegex( RuntimeError, 'interrupted' ):
                net.addHost( 'h1', cls=fail )
            self.assertFalse( groups[ 0 ].exists() )
            self.assertEqual( net.addHost( 'h1' ).cmd( 'echo ready' ).strip(), 'ready' )
        finally:
            net.stop()

    def testCpuLimitTestRefusal( self ):
        "runCpuLimitTest() refuses hosts without CPU limits before it starts"
        net = self.lab()
        with self.assertRaises( Exception ) as cm:
            net.runCpuLimitTest( cpu=0.1, duration=1 )
        jobs = net.get( 'h1' ).cmd( 'jobs -p' )
        net.stop()
        self.assertIn( 'has no CPU limit', str( cm.exception ) )
        self.assertEqual( jobs.strip(), '' )


def firewalldRuns():
    "Is firewalld active?"
    return subprocess.call( [ 'systemctl', 'is-active', '-q',
                              'firewalld' ] ) == 0


def trusted():
    "The interfaces of the firewalld zone trusted"
    return quietRun( 'firewall-cmd --zone=trusted --list-interfaces' ).split()


@unittest.skipUnless( firewalldRuns(), 'firewalld does not run' )
class testNatFirewalld( unittest.TestCase ):
    "The NAT and firewalld, which runs on a Rocky Linux server"

    @staticmethod
    def natLab( **params ):
        "Start h1 and the NAT nat0 on the bridge s1, return the time"
        start = time.monotonic()
        # The NAT gives the host an address in ipBase. The test range
        # 198.18.0.0/15 keeps it apart from the networks of the host.
        net = Mininet( topo=SingleSwitchTopo( 1 ), switch=OVSBridge,
                       controller=None, ipBase='198.18.11.0/24' )
        net.addNAT( **params ).configDefault()
        net.start()
        return net, time.monotonic() - start

    @staticmethod
    def tearDown():
        cleanup()
        subprocess.call( [ 'systemctl', 'start', 'firewalld' ] )
        quietRun( 'firewall-cmd -q --zone=trusted'
                  ' --remove-interface=nat0-eth0 --remove-interface=s1' )

    def testTrustedOfUser( self ):
        "An interface that was in the zone trusted stays there"
        quietRun( 'firewall-cmd -q --zone=trusted --add-interface=nat0-eth0' )
        net, _t = self.natLab()
        net.stop()
        self.assertIn( 'nat0-eth0', trusted() )

    def testCleanupAfterInterrupt( self ):
        """The cleanup of an interrupted lab, as mn -c or mn after Ctrl-C
           does it, takes the lab side of the NAT out of the zone trusted"""
        self.natLab()
        self.assertIn( 'nat0-eth0', trusted() )
        cleanup()
        self.assertNotIn( 'nat0-eth0', trusted() )

    def testCleanupBridge( self ):
        """The cleanup of an interrupted lab takes its Linux bridge out of
           the zone trusted, by the firewall rule of the bridge"""
        quietRun( 'iptables -A FORWARD -i s1 -o s1 -m comment'
                  ' --comment mininet-lxbr:s1 -j ACCEPT' )
        quietRun( 'firewall-cmd -q --zone=trusted --add-interface=s1' )
        self.assertIn( 's1', trusted() )
        cleanup()
        self.assertNotIn( 's1', trusted() )

    def testNatInNamespace( self ):
        """A NAT in its own network namespace leaves the firewalld of the
           machine alone: the machine has no interface of its name"""
        net, _t = self.natLab( inNamespace=True )
        zone = trusted()
        net.stop()
        self.assertNotIn( 'nat0-eth0', zone )

    def testFirewalldStopped( self ):
        """The NAT does not wait for firewall-cmd when firewalld is
           stopped, also when it stops while the lab runs"""
        net, _t = self.natLab()
        self.assertIn( 'nat0-eth0', trusted() )
        subprocess.check_call( [ 'systemctl', 'stop', 'firewalld' ] )
        start = time.monotonic()
        net.stop()
        times = { 'stop after firewalld stopped': time.monotonic() - start }
        net, times[ 'start without firewalld' ] = self.natLab()
        start = time.monotonic()
        net.stop()
        times[ 'stop without firewalld' ] = time.monotonic() - start
        self.assertLess( max( times.values() ), 5, times )


if __name__ == '__main__':
    unittest.main()
