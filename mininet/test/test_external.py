#!/usr/bin/env python3

"""net.addExternal( name, switch ) attaches a host device that exists
   before the lab: a plain interface, a Linux bridge or a Docker network.
   A veth pair, a Linux bridge and a Docker network stand in for the
   devices of a VM or a Compose project."""

import os
import re
import subprocess
import sys
import unittest
from unittest import mock

import requests

from mininet.clean import cleanup
from mininet.net import Containernet
from mininet.node import OVSBridge
from mininet.nodelib import LinuxBridge

IMAGE = 'containernet_example:debian13'
NS = 'cnxt'          # network namespace of the far end
NS2 = 'cnxtp'        # namespace of a second far end
BRIDGE = 'cnxtbr'    # Linux bridge
DNET = 'cnxtnet'     # Docker network
DPEER = 'cnxt-peer'  # container on the Docker network
DMV = 'cnxtmv'       # Docker network with the driver macvlan
# A Docker network and testRefusals give the host an address. The test range
# 198.18.0.0/15 keeps it apart from the networks of the host.


def sh( cmd ):
    "Run a shell command, raise on failure"
    subprocess.check_call( cmd, shell=True )


def quiet( cmd ):
    "Run a shell command, ignore its output and its failure"
    subprocess.call( cmd, shell=True, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL )


def exists( dev ):
    "Is dev a network device of the host?"
    return os.path.exists( '/sys/class/net/' + dev )


def isUp( dev ):
    "Is the administrative state of dev up?"
    with open( '/sys/class/net/%s/flags' % dev ) as f:
        return bool( int( f.read(), 16 ) & 1 )


def veths():
    "Return the veth ends of addExternal() on the host"
    out = subprocess.check_output( [ 'ip', '-o', 'link', 'show' ],
                                   universal_newlines=True )
    return re.findall( r'^\d+: (cnxv\d+[ab])[@:]', out, re.M )


def farEnd( dev, ip, ns=NS ):
    "Make the veth pair dev and dev-peer with dev-peer in ns at ip"
    sh( 'ip link add %s type veth peer name %sp' % ( dev, dev ) )
    sh( 'ip link set %sp netns %s' % ( dev, ns ) )
    sh( 'ip -n %s address add %s dev %sp' % ( ns, ip, dev ) )
    sh( 'ip -n %s link set %sp up' % ( ns, dev ) )
    sh( 'ip link set %s up' % dev )


def outside( test ):
    """Make a host outside of the lab of test, behind this machine, until
       the end of test. Return its address. It answers only the address of
       this machine, so an answer shows that the NAT translated the source"""
    test.addCleanup( quiet, 'ip netns del %s; ip link del cnxt0' % NS )
    sh( 'ip netns add ' + NS )
    farEnd( 'cnxt0', '198.18.14.2/30' )
    sh( 'ip address add 198.18.14.1/30 dev cnxt0' )
    sh( 'ip netns exec %s iptables -A INPUT ! -s 198.18.14.1 -j DROP' % NS )
    return '198.18.14.2'


class testAddExternal( unittest.TestCase ):
    "Attach host devices to a lab switch"

    def setUp( self ):
        self.tearDownDevices()
        sh( 'ip netns add ' + NS )
        sh( 'ip -n %s link set lo up' % NS )
        self.net = Containernet( controller=None )
        self.s1 = self.net.addSwitch( 's1', cls=OVSBridge )

    def addD1( self ):
        "Add the lab container d1 on s1, for the tests that ping from it"
        self.d1 = self.net.addDocker( 'd1', dimage=IMAGE, ip='198.18.8.1/24',
                                      network_mode='none' )
        self.net.addLink( self.d1, self.s1 )

    def tearDown( self ):
        self.stop()
        cleanup()
        self.tearDownDevices()

    def stop( self ):
        "Stop the lab once"
        if self.net:
            self.net.stop()
            self.net = None

    @staticmethod
    def tearDownDevices():
        "Remove the stand-ins"
        quiet( 'ip netns del ' + NS )
        quiet( 'ip netns del ' + NS2 )
        for dev in ( 'cnxt0', 'cnxt1', 'cnxt2', 'cnxt3', BRIDGE ):
            quiet( 'ip link del ' + dev )
        quiet( 'ovs-vsctl --if-exists del-br cnxtovs' )
        quiet( 'docker rm -f ' + DPEER )
        quiet( 'docker network rm %s %s' % ( DNET, DMV ) )

    def pingFar( self, ip='198.18.8.100' ):
        "Packet loss of a ping from d1 to ip"
        return self.net.ping( [ self.d1 ], manualdestip=ip, timeout=2 )

    def bridge( self ):
        "Make the Linux bridge with the far end on cnxt1"
        sh( 'ip link add %s type bridge' % BRIDGE )
        sh( 'ip link set %s up' % BRIDGE )
        farEnd( 'cnxt1', '198.18.8.100/24' )
        sh( 'ip link set cnxt1 master ' + BRIDGE )

    def testRenamedExternal( self ):
        "A caller-owned port stays caller-owned after a rename."
        farEnd( 'cnxt0', '198.18.8.100/24' )
        port = self.net.addExternal( 'cnxt0', self.s1 )
        port.rename( 'cnxt2' )
        self.assertTrue( exists( 'cnxt2' ) )
        self.assertEqual( self.net.state()[ 'externals' ][ 0 ][ 'device' ], 'cnxt2' )
        with self.assertRaisesRegex( Exception, 'already attached' ):
            self.net.addExternal( 'cnxt2', self.s1 )
        self.net.start()
        with self.assertRaisesRegex( ValueError, 'Detach' ):
            port.rename( 'cnxt3' )
        self.stop()
        self.assertTrue( exists( 'cnxt2' ) )

    def testFailedAttachment( self ):
        self.bridge()
        with mock.patch( 'mininet.net.errFail', side_effect=RuntimeError ):
            with self.assertRaises( RuntimeError ):
                self.net.addExternal( BRIDGE, self.s1 )
        self.assertEqual( veths(), [] )

    def testRemoveExternalSwitch( self ):
        self.bridge()
        self.net.addExternal( BRIDGE, self.s1 )
        self.net.delSwitch( self.s1 )
        self.assertEqual( veths(), [] )
        self.assertFalse( self.net.externals )
        self.net.addExternal( BRIDGE, self.net.addSwitch( 's2', cls=OVSBridge ) )

    def testPlainDevice( self ):
        "A plain interface becomes a switch port and stays after the stop"
        self.addD1()
        farEnd( 'cnxt0', '198.18.8.100/24' )
        port = self.net.addExternal( 'cnxt0', self.s1 )
        self.assertEqual( port.name, 'cnxt0' )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )
        self.stop()
        self.assertTrue( exists( 'cnxt0' ) )

    def testDeviceState( self ):
        "A plain interface gets back its state of before the lab"
        for dev, state in ( 'cnxt1', 'down' ), ( 'cnxt2', 'down' ), ( 'cnxt3', 'up' ):
            sh( 'ip link add %s type dummy' % dev )
            sh( 'ip link set %s %s' % ( dev, state ) )
            self.net.addExternal( dev, self.s1 )
        self.net.start()
        self.assertTrue( isUp( 'cnxt1' ) )
        self.net.removeExternal( 'cnxt1' )
        self.assertFalse( isUp( 'cnxt1' ) )
        self.assertTrue( isUp( 'cnxt2' ) )
        self.stop()
        self.assertEqual( [ isUp( 'cnxt%d' % n ) for n in ( 1, 2, 3 ) ],
                          [ False, False, True ] )

    def testReattachedState( self ):
        """A device that detach() set down comes up with the next attach(),
           one that the script set down stays down"""
        for dev in 'cnxt1', 'cnxt2':
            sh( 'ip link add %s type dummy' % dev )
        ports = [ self.net.addExternal( dev, self.s1 ) for dev in ( 'cnxt1', 'cnxt2' ) ]
        self.net.start()
        ports[ 1 ].ipLink( 'down' )
        for port, up in zip( ports, ( True, False ) ):
            self.s1.detach( port )
            self.assertFalse( isUp( port.name ) )
            self.s1.addIntf( port )
            self.s1.attach( port )
            self.assertEqual( isUp( port.name ), up )

    def testSwitchNameInDevice( self ):
        """A device whose name holds the switch name, ens33 on s3, is
           attached, and a direct switch.stop() and net.stop() keep it"""
        if exists( 'ens33' ):
            self.skipTest( 'the host has a device ens33' )
        sh( 'ip link add ens33 type dummy' )
        self.addCleanup( quiet, 'ip link del ens33' )
        s3 = self.net.addSwitch( 's3', cls=OVSBridge )
        self.net.addExternal( 'ens33', s3 )
        self.net.start()
        self.assertIn( 'ens33', s3.cmd( 'ovs-vsctl list-ports s3' ).split() )
        s3.stop()
        self.assertTrue( exists( 'ens33' ) )
        s3.start( [] )
        self.assertIn( 'ens33', s3.cmd( 'ovs-vsctl list-ports s3' ).split() )
        self.stop()
        self.assertTrue( exists( 'ens33' ) )

    def testBridge( self ):
        "A Linux bridge gets a veth pair that the stop removes"
        self.addD1()
        self.bridge()
        port = self.net.addExternal( BRIDGE, 's1' )
        self.assertRegex( port.name, r'^cnxv\d+b$' )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )
        self.stop()
        self.assertEqual( veths(), [] )
        self.assertTrue( exists( BRIDGE ) )

    def testDockerNetwork( self ):
        "A Docker network: the lab container and its container meet"
        self.addD1()
        sh( 'docker network create --subnet 198.18.8.0/24 '
            '--gateway 198.18.8.254 ' + DNET )
        sh( 'docker run -d --name %s --network %s --ip 198.18.8.100 %s '
            'sleep infinity' % ( DPEER, DNET, IMAGE ) )
        self.net.addExternal( DNET, self.s1 )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )
        out = subprocess.check_output(
            [ 'docker', 'exec', DPEER, 'ping', '-c', '1', '-W', '2',
              '198.18.8.1' ], universal_newlines=True )
        self.assertIn( ' 0% packet loss', out )
        self.stop()
        self.assertEqual( veths(), [] )

    def testDockerNetworkWithoutContainer( self ):
        """A Docker network without a container: Docker has its bridge,
           Podman makes it with the first container of the network"""
        sh( 'docker network create --subnet 198.18.8.0/24 ' + DNET )
        engine = subprocess.check_output( [ 'docker', '--version' ],
                                          universal_newlines=True )
        if engine.startswith( 'podman' ):
            # The request to the libpod API has the time limit of the client
            get, limits = requests.Session.get, []

            def spy( api, url, **kwargs ):
                if '/libpod/' in url:
                    limits.append( ( kwargs.get( 'timeout' ), api.timeout ) )
                return get( api, url, **kwargs )

            with mock.patch( 'requests.Session.get', spy ):
                with self.assertRaisesRegex( Exception, 'Start a container '
                                             'in the network first' ):
                    self.net.addExternal( DNET, self.s1 )
            self.assertEqual( len( limits ), 1 )
            self.assertIsNotNone( limits[ 0 ][ 0 ] )
            self.assertEqual( limits[ 0 ][ 0 ], limits[ 0 ][ 1 ] )
        else:
            self.net.addExternal( DNET, self.s1 )

    def testDockerNetworkWithoutGateway( self ):
        """A Docker network whose bridge has no address: a lab node is its
           gateway. Docker with inhibit_ipv4, Podman in the bridge mode
           unmanaged on a bridge of the host."""
        self.addD1()
        opts = '-o com.docker.network.bridge.inhibit_ipv4=true'
        engine = subprocess.check_output( [ 'docker', '--version' ],
                                          universal_newlines=True )
        if engine.startswith( 'podman' ):
            sh( 'ip link add %s type bridge' % BRIDGE )
            sh( 'ip link set %s up' % BRIDGE )
            opts = ( '--interface-name %s -o mode=unmanaged --disable-dns'
                     % BRIDGE )
        sh( 'docker network create --subnet 198.18.8.0/24 --gateway '
            '198.18.8.1 %s %s' % ( opts, DNET ) )
        sh( 'docker run -d --name %s --network %s --ip 198.18.8.100 %s '
            'sleep infinity' % ( DPEER, DNET, IMAGE ) )
        port = self.net.addExternal( DNET, self.s1 )
        bridge = os.path.basename( os.readlink(
            '/sys/class/net/%sa/master' % port.name[ :-1 ] ) )
        self.assertEqual( subprocess.check_output(
            [ 'ip', '-4', 'address', 'show', 'dev', bridge ] ), b'' )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )

    def testAttachAfterStart( self ):
        "A bridge attachment to the running switch"
        self.addD1()
        self.bridge()
        self.net.start()
        self.net.addExternal( BRIDGE, self.s1 )
        self.assertEqual( self.pingFar(), 0.0 )

    def testDeviceMadeAgain( self ):
        """A bridge and a plain device that go away and come back with
           the same name (docker compose down and up, a VM restart) can
           be attached again, and their old ports go"""
        self.addD1()
        net, s1 = self.net, self.s1
        self.bridge()
        # In NS, 198.18.8.101 would also answer through the bridge
        sh( 'ip netns add ' + NS2 )
        farEnd( 'cnxt0', '198.18.8.101/24', NS2 )
        net.start()
        net.addExternal( BRIDGE, s1 )
        net.addExternal( 'cnxt0', s1 )
        sh( 'ip link del %s; ip link del cnxt0' % BRIDGE )
        sh( 'ip link add %s type bridge' % BRIDGE )
        sh( 'ip link set %s up' % BRIDGE )
        sh( 'ip link set cnxt1 master ' + BRIDGE )
        farEnd( 'cnxt0', '198.18.8.101/24', NS2 )
        new = net.addExternal( BRIDGE, s1 ).name
        net.addExternal( 'cnxt0', s1 )
        self.assertEqual( self.pingFar(), 0.0 )
        self.assertEqual( self.pingFar( '198.18.8.101' ), 0.0 )
        ports = s1.cmd( 'ovs-vsctl list-ports s1' ).split()
        self.assertEqual( sorted( ports ), sorted( [ 's1-eth1', new,
                                                     'cnxt0' ] ) )
        # The old veth pair is gone, only the new one is left
        self.assertEqual( sorted( veths() ), [ new[ :-1 ] + 'a', new ] )

    def testDetachAtRunTime( self ):
        "switch.detach() removes an external port, clears state, and allows re-attach"
        self.addD1()
        farEnd( 'cnxt0', '198.18.8.100/24' )
        port = self.net.addExternal( 'cnxt0', self.s1 )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )
        self.s1.detach( port )
        self.assertEqual( self.pingFar(), 100.0 )
        self.assertNotIn( 'cnxt0', self.s1.cmd( 'ovs-vsctl list-ports s1' ) )
        self.assertNotIn( 'cnxt0', self.s1.nameToIntf )
        self.assertNotIn( port, self.s1.ports )
        self.assertNotIn( 'cnxt0', self.net.externals )
        self.assertTrue( exists( 'cnxt0' ) )
        # Re-attaching the same device (same ifindex) works cleanly
        port2 = self.net.addExternal( 'cnxt0', self.s1 )
        self.assertEqual( self.pingFar(), 0.0 )
        # Detaching by interface name string also clears state
        self.s1.detach( 'cnxt0' )
        self.assertNotIn( 'cnxt0', self.s1.nameToIntf )
        self.assertNotIn( port2, self.s1.ports )
        self.assertNotIn( 'cnxt0', self.net.externals )
        self.assertTrue( exists( 'cnxt0' ) )

    def testDetachBridgeCleansVeth( self ):
        "Detaching a bridge port deletes its cnxv veth pair and allows re-attach"
        self.addD1()
        self.bridge()
        port = self.net.addExternal( BRIDGE, self.s1 )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )
        self.s1.detach( port )
        self.assertEqual( veths(), [] )
        self.assertTrue( exists( BRIDGE ) )
        self.assertNotIn( port.name, self.s1.nameToIntf )
        self.assertNotIn( BRIDGE, self.net.externals )
        self.net.addExternal( BRIDGE, self.s1 )
        self.assertEqual( self.pingFar(), 0.0 )

    def testDeleteExternalKeepsHostDevice( self ):
        "port.delete() on a plain external device detaches it without ip link del"
        self.addD1()
        farEnd( 'cnxt0', '198.18.8.100/24' )
        port = self.net.addExternal( 'cnxt0', self.s1 )
        self.net.start()
        self.assertEqual( self.pingFar(), 0.0 )
        port.delete()
        self.assertTrue( exists( 'cnxt0' ) )
        self.assertNotIn( 'cnxt0', self.s1.cmd( 'ovs-vsctl list-ports s1' ) )
        self.assertNotIn( 'cnxt0', self.s1.nameToIntf )
        self.assertNotIn( 'cnxt0', self.net.externals )
        self.net.addExternal( 'cnxt0', self.s1 )
        self.assertEqual( self.pingFar(), 0.0 )

    def testRemoveExternal( self ):
        "removeExternal() detaches plain, bridge, Docker network and Intf ports"
        self.addD1()
        farEnd( 'cnxt0', '198.18.8.100/24' )
        self.bridge()
        sh( 'docker network create --subnet 198.18.9.0/24 ' + DNET )
        sh( 'docker run -d --name %s --network %s --ip 198.18.9.100 %s '
            'sleep infinity' % ( DPEER, DNET, IMAGE ) )
        # Removal before start() clears state cleanly
        p0 = self.net.addExternal( 'cnxt0', self.s1 )
        self.net.removeExternal( p0 )
        self.assertTrue( exists( 'cnxt0' ) )
        self.assertNotIn( 'cnxt0', self.s1.nameToIntf )
        self.assertNotIn( 'cnxt0', self.net.externals )
        # Attach all three kinds, start(), and remove each by name
        self.net.addExternal( 'cnxt0', self.s1 )
        self.net.addExternal( BRIDGE, self.s1 )
        self.net.addExternal( DNET, self.s1 )
        self.net.start()
        self.net.removeExternal( 'cnxt0' )
        self.assertTrue( exists( 'cnxt0' ) )
        self.net.removeExternal( BRIDGE )
        self.assertTrue( exists( BRIDGE ) )
        self.net.removeExternal( DNET )
        self.assertEqual( veths(), [] )
        self.assertEqual( self.net.externals, {} )
        with self.assertRaisesRegex( Exception, 'not attached' ):
            self.net.removeExternal( 'cnxt0' )

    def testDetachOtherSwitchDoesNotEvict( self ):
        "s1.detach() cannot evict or delete an external port owned by s2"
        self.bridge()
        farEnd( 'cnxt0', '198.18.8.100/24' )
        s2 = self.net.addSwitch( 's2' )
        self.net.addExternal( 'cnxt0', self.s1 )
        port2 = self.net.addExternal( BRIDGE, s2 )
        self.net.start()
        self.s1.detach( port2.name )
        self.s1.detach( port2 )
        self.assertIn( BRIDGE, self.net.externals )
        self.assertIn( port2.name, s2.nameToIntf )
        self.assertIn( port2.name, veths() )
        self.net.removeExternal( BRIDGE )
        self.assertEqual( veths(), [] )

    def testCleanupAfterKill( self ):
        "mn -c removes the veth pair of a killed lab and keeps the bridge"
        self.bridge()
        lab = ( 'import time\n'
                'from mininet.net import Containernet\n'
                'from mininet.node import OVSBridge\n'
                'net = Containernet( controller=None )\n'
                'net.addSwitch( "s9", cls=OVSBridge )\n'
                'net.start()\n'
                'print( "PORT", net.addExternal( "%s", "s9" ), flush=True )\n'
                'time.sleep( 600 )\n' % BRIDGE )
        p = subprocess.Popen( [ sys.executable, '-c', lab ],
                              stdout=subprocess.PIPE,
                              universal_newlines=True )
        try:
            port = ''
            for line in p.stdout:
                if line.startswith( 'PORT ' ):
                    port = line.split()[ 1 ]
                    break
            self.assertRegex( port, r'^cnxv\d+b$' )
            self.assertIn( port, veths() )
        finally:
            p.kill()
            p.wait()
        # mn -c kills the node shells: stop the lab of setUp first
        self.stop()
        cleanup()
        self.assertEqual( veths(), [] )
        self.assertTrue( exists( BRIDGE ) )

    def testRefusals( self ):
        "Each refused case raises an error and attaches nothing"
        net, s1 = self.net, self.s1
        self.bridge()
        sh( 'ip link add cnxt0 type veth peer name cnxt2' )
        sh( 'ip address add 198.18.10.1/24 dev cnxt0' )
        sh( 'ip link add cnxt3 type dummy' )
        # Docker has the network host, Podman has no network of another
        # driver by default
        sh( 'docker network create -d macvlan -o parent=cnxt3 ' + DMV )
        sh( 'ip link set cnxt3 master ' + BRIDGE )
        sh( 'ovs-vsctl add-br cnxtovs' )
        lb = net.addSwitch( 'lb1', cls=LinuxBridge )
        net.addExternal( BRIDGE, s1 )
        ports = s1.intfNames()
        cases = [ ( 'cnxt0', s1, 'IPv4 address' ),
                  ( BRIDGE, s1, 'already attached' ),
                  ( 'cnxtovs', s1, 'Open vSwitch bridge' ),
                  ( DMV, s1, 'driver macvlan' ),
                  ( 'cnxt3', s1, 'already a port of ' + BRIDGE ),
                  ( 'cnxt2', lb, 'not an OVSSwitch' ),
                  ( 'cnxtnone', s1, 'no device cnxtnone' ) ]
        for name, switch, text in cases:
            with self.subTest( name=name ):
                with self.assertRaisesRegex( Exception, text ):
                    net.addExternal( name, switch )
        # Not a missing network, but no engine that could know it
        with mock.patch.dict( os.environ, DOCKER_HOST='unix:///cnxtnone' ), \
             self.assertRaisesRegex( Exception, 'server API version' ):
            net.addExternal( 'cnxtnone', s1 )
        self.assertEqual( s1.intfNames(), ports )


if __name__ == '__main__':
    unittest.main()
