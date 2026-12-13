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
from mininet.node import OVSBridge
from mininet.nodelib import LinuxBridge
from mininet.util import LabInUse, labGroup, quietRun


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


if __name__ == '__main__':
    unittest.main()
