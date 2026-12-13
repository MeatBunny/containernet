#!/usr/bin/env python3

"""Test labs with an id: several labs with the same node names run on one
   machine, and no lab changes a part of another one."""

import os
import re
import signal
import subprocess
import unittest

from mininet.clean import cleanup
from mininet.net import Containernet
from mininet.node import Docker, OVSBridge, OVSSwitch, CPULimitedHost, Controller
from mininet.nodelib import LinuxBridge
from mininet.topo import Topo
from mininet.util import LabInUse, labGroup, quietRun

IMAGE = 'containernet_example:debian13'
# util/m of this tree
M = os.path.join( os.path.dirname( os.path.abspath( __file__ ) ),
                  '..', '..', 'util', 'm' )


def timeout( _signum, _frame ):
    "Stop a test that hangs"
    raise Exception( 'the test did not end within 120 s' )


def pgrep( pattern ):
    "Return the PIDs of the processes whose command line matches pattern"
    return subprocess.run( [ 'pgrep', '-f', pattern ], check=False,
                           stdout=subprocess.PIPE,
                           universal_newlines=True ).stdout.split()


def exists( dev ):
    "Is dev a network device of the machine?"
    return os.path.exists( '/sys/class/net/' + dev )


def devices( group, node=None ):
    "Return the names of the devices in group, of the machine or of node"
    cmd = 'ip -o link show group %d' % group
    out = node.cmd( cmd ) if node else quietRun( cmd )
    return sorted( re.findall( r'^\d+: ([^:@]+)', out, re.M ) )


def containers():
    "Return the containers of Containernet: name -> label of the lab"
    out = quietRun( [ 'docker', 'ps', '--filter', 'label=com.containernet',
                      '--format',
                      '{{.Names}} {{.Label "com.containernet.lab"}}' ] )
    return dict( line.partition( ' ' )[ ::2 ] for line in out.splitlines() )


class testLabs( unittest.TestCase ):
    "Labs with an id"

    def setUp( self ):
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 120 )
        # The cleanups run in reverse order: this one after each stop
        self.addCleanup( cleanup )

    @staticmethod
    def tearDown():
        signal.alarm( 0 )

    def lab( self, lab, switch=OVSBridge, s2=False, **params ):
        """A started lab of two hosts h1 and h2 on the switch s1, or h2 on
           the switch s2 that a link connects to s1"""
        net = Containernet( controller=None, lab=lab, **params )
        self.addCleanup( net.stop )
        s1 = net.addSwitch( 's1', cls=switch )
        net.addLink( net.addHost( 'h1' ), s1 )
        if s2:
            net.addLink( s1, net.addSwitch( 's2', cls=switch ) )
        net.addLink( net.addHost( 'h2' ), net[ 's2' if s2 else 's1' ] )
        net.start()
        return net

    def testShellTag( self ):
        "The node shells of the lab ab have the tag mininet:ab.<name>"
        net = self.lab( 'ab' )
        h1 = net[ 'h1' ]
        self.assertEqual( ( h1.lab, h1.labName ), ( 'ab', 'ab.h1' ) )
        self.assertEqual(
            pgrep( r'^bash --norc --noediting -is mininet:ab\.h1$' ),
            [ str( h1.pid ) ] )

    def testLabInUse( self ):
        """A second lab with the id of a running lab raises LabInUse, the
           first lab still pings, and the id is free after its stop"""
        net = self.lab( 'ab' )
        with self.assertRaises( LabInUse ):
            Containernet( controller=None, lab='ab' )
        self.assertEqual( net.pingAll(), 0 )
        net.stop()
        Containernet( controller=None, lab='ab' ).stop()

    def testBuildFails( self ):
        "A lab whose build raises frees its id"
        def broken( *_args, **_params ):
            "A switch class that fails"
            raise Exception( 'broken switch' )
        topo = Topo()
        topo.addHost( 'd1', cls=Docker, dimage=IMAGE )
        topo.addSwitch( 's1' )
        failed = None
        try:
            Containernet( topo=topo, switch=broken, controller=None,
                          lab='ab' )
        except Exception as e:  # pylint: disable=broad-except
            # The traceback keeps the object, as in a caller that logs it
            failed = e
        self.assertIn( 'broken switch', str( failed ) )
        self.assertNotIn( 'mn.ab.d1', containers() )
        Containernet( controller=None, lab='ab' ).stop()

    def testIds( self ):
        """Two characters of a-z and 0-9 are an id, except io. Each other
           value raises"""
        for lab in '12', 'a1', '1a', 'zz':
            Containernet( controller=None, lab=lab ).stop()
        for lab in 'a', 'abc', 'AB', 'a.', 'a\n', 'io', ' ab':
            with self.assertRaisesRegex( Exception, 'lab id' ):
                Containernet( controller=None, lab=lab )
        self.assertEqual( labGroup( 'ab' ), 1668178274 )
        self.assertEqual( labGroup( '' ), 0 )

    def testIdLikeNames( self ):
        """A lab without an id refuses a node name that starts with two
           characters of a-z and 0-9 and a dot, as gw.lan: the cleanup
           would take it for a node of the lab gw. Other names with a dot
           and such a name in a lab with an id work"""
        net = Containernet( controller=None )
        self.addCleanup( net.stop )
        for name in 'gw.lan', '12.h1':
            with self.assertRaisesRegex(
                    Exception, '%s.*two characters of a-z and 0-9 and a dot'
                    % re.escape( name ) ):
                net.addHost( name )
        self.assertEqual( pgrep( r'mininet:(gw\.lan|12\.h1)$' ), [] )
        net.addHost( 'gwy.lan' )
        other = Containernet( controller=None, lab='ab' )
        self.addCleanup( other.stop )
        self.assertEqual( other.addHost( 'gw.lan' ).labName, 'ab.gw.lan' )

    def checkLabNames( self, net, switches ):
        """The bridges, the ports and the ends in the nodes of a started
           lab have the names, the device group and the key of the lab"""
        lab, group = net.lab, labGroup( net.lab )
        ports = []
        for s in switches:
            self.assertTrue( exists( lab + '.' + s ), lab + '.' + s )
            ports += [ i.name for i in net[ s ].intfList() if i.name != 'lo' ]
        for name in ports:
            self.assertTrue( name.startswith( lab + '.' ), name )
            self.assertLessEqual( len( name ), 15, name )
        found = devices( group )
        for name in ports:
            self.assertIn( name, found )
        for h in net.hosts:
            self.assertEqual( devices( group, h ), h.intfNames() )
        return found

    def testTwoLabsOVS( self ):
        """Two labs with the same node names and OVSBridge run at once and
           ping. Their bridges, ports and links have the names, device
           groups and keys of their labs"""
        nets = [ self.lab( lab, s2=True ) for lab in ( 'ab', '12' ) ]
        for net in nets:
            self.checkLabNames( net, ( 's1', 's2' ) )
            key = quietRun( 'ovs-vsctl br-get-external-id %s.s1 '
                            'containernet-lab' % net.lab ).strip()
            self.assertEqual( key, net.lab )
            self.assertEqual( net[ 's1' ].dpid, '0000000000000001' )
        for net in nets:
            self.assertEqual( net.pingAll(), 0 )

    def testTwoLabsLinuxBridge( self ):
        """Two labs with the same node names and LinuxBridge run at once
           and ping. The bridges are in the device groups of their labs"""
        nets = [ self.lab( lab, switch=LinuxBridge, s2=True )
                 for lab in ( 'ab', 'cd' ) ]
        for net in nets:
            found = self.checkLabNames( net, ( 's1', 's2' ) )
            self.assertIn( net.lab + '.s1', found )
        for net in nets:
            self.assertEqual( net.pingAll(), 0 )

    def testLongSwitchName( self ):
        """A switch name of 12 characters gives names of at most 15
           characters that start with the id. 13 characters are refused"""
        net = Containernet( controller=None, lab='ab' )
        self.addCleanup( net.stop )
        s = net.addSwitch( 'core-switch1', cls=OVSBridge )
        hosts = [ net.addHost( 'mail-server%d' % n ) for n in ( 1, 2 ) ]
        for h in hosts:
            net.addLink( h, s )
        net.start()
        self.checkLabNames( net, ( 'core-switch1', ) )
        self.assertEqual( net.ping( hosts ), 0 )
        with self.assertRaisesRegex( Exception, 'ab.core-switch01' ):
            net.addSwitch( 'core-switch01', cls=OVSBridge )

    def testExternalPair( self ):
        "The veth pair of addExternal() has the id and the device group"
        quietRun( 'ip link add cnbr5 type bridge' )
        self.addCleanup( quietRun, 'ip link del cnbr5' )
        net = self.lab( 'ab' )
        net.addExternal( 'cnbr5', 's1' )
        self.assertEqual( devices( labGroup( 'ab' ) )[ :2 ],
                          [ 'ab.cnxv0a', 'ab.cnxv0b' ] )

    def testPrefix( self ):
        """OVSSwitch( prefix='x' ) gives the bridge xs1 and warns that
           prefix is deprecated. With a lab id it raises"""
        net = Containernet( controller=None )
        self.addCleanup( net.stop )
        with self.assertLogs( 'mininet', level='WARNING' ) as logs:
            s1 = net.addSwitch( 's1', cls=OVSBridge, prefix='x' )
        net.addLink( net.addHost( 'h1' ), s1 )
        net.start()
        self.assertTrue( exists( 'xs1' ) )
        self.assertTrue( exists( 's1-eth1' ) )
        self.assertIn( 'prefix', logs.output[ 0 ] )
        other = Containernet( controller=None, lab='ab' )
        self.addCleanup( other.stop )
        with self.assertRaisesRegex( Exception, 'prefix' ):
            other.addSwitch( 's1', cls=OVSBridge, prefix='x' )


    def testContainers( self ):
        """mn.ab.d1 with the label of the lab ab runs beside mn.d1, and
           rm=True in the lab ab keeps mn.d1"""
        plain = Containernet( controller=None )
        self.addCleanup( plain.stop )
        plain.addDocker( 'd1', dimage=IMAGE, network_mode='none' )
        net = Containernet( controller=None, lab='ab' )
        self.addCleanup( net.stop )
        d1 = net.addDocker( 'd1', dimage=IMAGE, network_mode='none',
                            rm=True )
        found = containers()
        self.assertEqual( found.get( 'mn.d1' ), '' )
        self.assertEqual( found.get( 'mn.ab.d1' ), 'ab' )
        self.assertEqual( d1.cmd( 'hostname' ).strip(), 'd1' )

    def testCgroups( self ):
        """Two labs with the CPULimitedHost h1 have the cgroups ab.h1 and
           cd.h1, and both stop without an exception. util/m ab.h2 runs
           its command in the cgroup ab.h2"""
        nets = [ self.lab( lab, host=CPULimitedHost )
                 for lab in ( 'ab', 'cd' ) ]
        for name in 'ab.h1', 'ab.h2', 'cd.h1', 'cd.h2':
            self.assertTrue( os.path.isdir( '/sys/fs/cgroup/' + name ),
                             name )
        out = subprocess.check_output( [ M, 'ab.h2', 'cat',
                                         '/proc/self/cgroup' ],
                                       universal_newlines=True )
        self.assertEqual( out.strip(), '0::/ab.h2' )
        for net in nets:
            net.stop()


    def testControllers( self ):
        """The default controllers of the lab ab and of a lab without an
           id run at once on 17024 and 6653, and both labs ping. The log
           of ab is /var/log/mininet/ab.c0.log. port= wins"""
        nets = []
        for lab in 'ab', '':
            net = Containernet( controller=Controller, lab=lab,
                                waitConnected=True )
            self.addCleanup( net.stop )
            net.addController( 'c0' )
            s1 = net.addSwitch( 's1', cls=OVSSwitch )
            for h in 'h1', 'h2':
                net.addLink( net.addHost( h ), s1 )
            net.start()
            nets.append( net )
        self.assertEqual( [ net[ 'c0' ].port for net in nets ],
                          [ 17024, 6653 ] )
        for net in nets:
            self.assertEqual( net.pingAll(), 0 )
        self.assertTrue( os.path.exists( '/var/log/mininet/ab.c0.log' ) )
        other = Containernet( controller=None, lab='cd' )
        self.addCleanup( other.stop )
        c0 = other.addController( 'c0', controller=Controller, port=6699 )
        self.assertEqual( c0.port, 6699 )


if __name__ == '__main__':
    unittest.main()
