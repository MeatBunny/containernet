#!/usr/bin/env python3

"""Test labs with an id: several labs with the same node names run on one
   machine, and no lab changes a part of another one."""

import os
import re
import signal
import subprocess
import sys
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

# A lab <argv[1]> with a NAT whose range check takes 5 s. It prints started
# or refused, then waits for the end of its input.
SLOWNAT = r'''
import sys, time
from mininet.log import setLogLevel
from mininet.net import Containernet
from mininet.node import OVSBridge
from mininet.nodelib import NAT
setLogLevel( 'error' )
check = NAT.checkRange
def slow( self ):
    check( self )
    time.sleep( 5 )
NAT.checkRange = slow
net = Containernet( controller=None, lab=sys.argv[ 1 ],
                    ipBase='198.18.50.0/24' )
net.addLink( net.addHost( 'h1' ), net.addSwitch( 's1', cls=OVSBridge ) )
net.addNAT()
try:
    net.start()
    print( 'started', flush=True )
except Exception as e:
    print( 'refused: %s' % e, flush=True )
sys.stdin.read()
net.stop()
'''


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
        self.addCleanup( cleanup, None )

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

    def testFailedMn( self ):
        """A mn that fails before it builds its lab leaves the running
           labs alone: an unknown topo with the id of the running lab ab,
           and an error in the options before the id is known"""
        nets = [ self.lab( lab ) for lab in ( 'ab', '' ) ]
        for args in ( [ '--lab', 'ab', '--topo', 'nosuchtopo' ],
                      [ '--custom', '/nonexistent.py' ] ):
            p = subprocess.run( [ 'mn' ] + args, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=60,
                                universal_newlines=True )
            self.assertEqual( p.returncode, 1, p.stdout )
            for dev in 'ab.s1-eth1', 's1-eth1':
                self.assertTrue( exists( dev ), '%s after mn %s:\n%s' % (
                    dev, ' '.join( args ), p.stdout ) )
        for net in nets:
            self.assertEqual( net.pingAll(), 0 )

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
        "Two labs have distinct host groups. util/m joins the selected one."
        nets = [ self.lab( lab, host=CPULimitedHost )
                 for lab in ( 'ab', 'cd' ) ]
        paths = { h.cgroupPath for net in nets for h in net.hosts }
        self.assertEqual( len( paths ), 4 )
        for net in nets:
            h1, h2 = net.hosts
            self.assertEqual( os.path.dirname( h1.cgroupPath ),
                              os.path.dirname( h2.cgroupPath ) )
            for host in net.hosts:
                self.assertTrue( os.path.isdir( host.cgroupPath ) )
                self.assertEqual( host.cmd( 'cat /proc/self/cgroup' ).strip(),
                                  '0::' + host.cgroupPath.removeprefix( '/sys/fs/cgroup' ) )
        out = subprocess.check_output( [ M, 'ab.h2', 'cat',
                                         '/proc/self/cgroup' ],
                                       universal_newlines=True )
        path = nets[ 0 ][ 'h2' ].cgroupPath
        self.assertEqual( out.strip(), '0::' + path.removeprefix( '/sys/fs/cgroup' ) )
        for net in nets:
            net.stop()
        self.assertFalse( any( os.path.exists( path ) for path in paths ) )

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

    def natLab( self, lab, ipBase ):
        "A started lab with h1 and the NAT nat0 on the bridge s1"
        net = Containernet( controller=None, lab=lab, ipBase=ipBase )
        self.addCleanup( net.stop )
        net.addLink( net.addHost( 'h1' ),
                     net.addSwitch( 's1', cls=OVSBridge ) )
        net.addNAT()
        net.start()
        return net

    def testNats( self ):
        """The NATs of two labs with two ranges both reach the outside. A
           NAT with a range that another lab routes already refuses to
           start, and the first lab still reaches the outside"""
        gw = re.search( r'via (\S+)',
                        quietRun( 'ip -4 route show default' ) ).group( 1 )
        nets = [ self.natLab( 'ab', '198.18.12.0/24' ),
                 self.natLab( 'cd', '198.18.13.0/24' ) ]
        rules = quietRun( 'iptables -t nat -S POSTROUTING' )
        for net in nets:
            self.assertRegex( rules, r'mininet-nat:%s\.nat0\b' % net.lab )
            self.assertIn( ' 0% packet loss',
                           net[ 'h1' ].cmd( 'ping -c1 -W2', gw ) )
        with self.assertRaisesRegex( Exception,
                                     r'ab\.nat0-eth0.*198\.18\.12\.0/24' ):
            self.natLab( 'ef', '198.18.12.0/24' )
        self.assertIn( ' 0% packet loss',
                       nets[ 0 ][ 'h1' ].cmd( 'ping -c1 -W2', gw ) )

    def testNatRangeBridges( self ):
        """A NAT refuses the range of an address on a bridge of Open
           vSwitch of another lab: ab.s1 of the lab ab and s1 of the lab
           without an id"""
        for lab, ip in ( 'ab', '198.18.30.1/24' ), ( '', '198.18.31.1/24' ):
            br = self.lab( lab )[ 's1' ].deployed_name
            quietRun( 'ip address add %s dev %s' % ( ip, br ) )
            quietRun( 'ip link set %s up' % br )
        for lab, ipBase, br in ( ( 'cd', '198.18.30.0/24', 'ab.s1' ),
                                 ( 'ef', '198.18.31.0/24', 's1' ) ):
            with self.assertRaisesRegex( Exception,
                                         r'device %s ' % re.escape( br ) ):
                self.natLab( lab, ipBase )

    def testNatsAtOnce( self ):
        """Of two NATs with one range that start at the same moment, one
           refuses the range. The range check takes 5 s"""
        procs = [ subprocess.Popen( [ sys.executable, '-c', SLOWNAT, lab ],
                                    stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE,
                                    universal_newlines=True )
                  for lab in ( 'ab', 'cd' ) ]
        results = [ next( ( line.strip() for line in p.stdout if
                            line.startswith( ( 'started', 'refused' ) ) ),
                          'no result' ) for p in procs ]
        for p in procs:
            p.communicate( '' )
        self.assertEqual( sorted( r.split( ':' )[ 0 ] for r in results ),
                          [ 'refused', 'started' ], results )

    def testCleanupNatRules( self ):
        """The cleanup of a lab removes the NAT rules that the lab left,
           and no rule of another lab. After it, the stop of a NAT puts
           the forwarding back"""
        before = quietRun( 'sysctl -n net.ipv4.ip_forward' ).strip()
        self.addCleanup( quietRun, 'sysctl net.ipv4.ip_forward=' + before )
        rule = ( 'iptables -t %s -A %s -s 198.18.40.0/24 -m comment '
                 '--comment mininet-nat:%s -j %s' )
        for name in 'ab.nat0', 'cd.nat0', 'nat0':
            quietRun( rule % ( 'nat', 'POSTROUTING', name, 'MASQUERADE' ) )
            quietRun( rule % ( 'filter', 'FORWARD', name, 'ACCEPT' ) )

        def left():
            "The NAT nodes with rules, by table"
            out = [ quietRun( 'iptables -t %s -S' % t )
                    for t in ( 'nat', 'filter' ) ]
            return [ sorted( set( re.findall( r'mininet-nat:([^\s"]+)', o ) ) )
                     for o in out ]
        cleanup( 'ab' )
        self.assertEqual( left(), [ [ 'cd.nat0', 'nat0' ] ] * 2 )
        cleanup()
        self.assertEqual( left(), [ [ 'cd.nat0' ] ] * 2 )
        cleanup( None )
        self.assertEqual( left(), [ [], [] ] )
        quietRun( 'sysctl net.ipv4.ip_forward=0' )
        self.natLab( 'ab', '198.18.41.0/24' ).stop()
        self.assertEqual(
            quietRun( 'sysctl -n net.ipv4.ip_forward' ).strip(), '0' )

    def testCleanupBridgeRules( self ):
        """The cleanup of a lab removes the iptables and ip6tables rules of
           its Linux bridges, and no rule of another lab"""
        rule = ( '%s -A FORWARD -i %s -o %s -m comment '
                 '--comment mininet-lxbr:%s -j ACCEPT' )
        for ipt in 'iptables', 'ip6tables':
            for name in 'ab.s1', 'cd.s1', 's1':
                quietRun( rule % ( ipt, name, name, name ) )

        def left():
            "The bridges with rules, by command"
            return [ sorted( set( re.findall( r'mininet-lxbr:([^\s"]+)',
                                              quietRun( ipt + ' -S' ) ) ) )
                     for ipt in ( 'iptables', 'ip6tables' ) ]
        self.assertEqual( left(), [ [ 'ab.s1', 'cd.s1', 's1' ] ] * 2 )
        cleanup( 'ab' )
        self.assertEqual( left(), [ [ 'cd.s1', 's1' ] ] * 2 )
        cleanup()
        self.assertEqual( left(), [ [ 'cd.s1' ] ] * 2 )
        cleanup( None )
        self.assertEqual( left(), [ [], [] ] )

    def fullLab( self, lab ):
        """A started lab with the controller c0, the switches s1 and s2 of
           Open vSwitch with a link, the Linux bridge s3, h1 on s1 and the
           Docker host d1 on s2"""
        net = Containernet( controller=Controller, lab=lab )
        self.addCleanup( net.stop )
        net.addController( 'c0' )
        s1, s2 = [ net.addSwitch( s, cls=OVSSwitch ) for s in ( 's1', 's2' ) ]
        net.addLink( s1, s2 )
        net.addLink( net.addHost( 'h1' ), s1 )
        net.addLink( net.addSwitch( 's3', cls=LinuxBridge ),
                     net.addDocker( 'd1', dimage=IMAGE,
                                    network_mode='none' ) )
        net.addLink( net[ 's3' ], s2 )
        net.start()
        return net

    def leftOf( self, lab ):
        """Return the parts of a lab that are left: shells, bridges,
           devices, container, log file"""
        pre = lab + '.' if lab else ''
        shells = pgrep( r'^bash --norc --noediting -is mininet:%s(h1|s1)$'
                        % re.escape( pre ) )
        bridges = [ b for b in ( 's1', 's2' ) if not subprocess.call(
            [ 'ovs-vsctl', 'br-exists', pre + b ] ) ]
        devs = [ d for d in ( 's3', 's1-eth1', 's3-eth2' )
                 if exists( pre + d ) ]
        names = [ c for c in containers() if c == 'mn.%sd1' % pre ]
        logs = os.path.exists( '/var/log/mininet/%sc0.log' % pre )
        return ( len( shells ), bridges, devs, names, logs )

    def testCleanup( self ):
        """With the labs ab, cd and one without an id, cleanup( 'ab' )
           removes only ab, cleanup() removes the lab without an id and
           keeps cd, and cleanup( None ) removes cd"""
        for lab in 'ab', 'cd', '':
            self.fullLab( lab )
        full = ( 2, [ 's1', 's2' ], [ 's3', 's1-eth1', 's3-eth2' ],
                 [ 'mn.%sd1' ], True )
        none = ( 0, [], [], [], False )

        def expect( *labs ):
            "The lab in labs is full, each other one is gone"
            for lab in 'ab', 'cd', '':
                want = list( full if lab in labs else none )
                if want[ 3 ]:
                    want[ 3 ] = [ want[ 3 ][ 0 ] % ( lab + '.' if lab
                                                     else '' ) ]
                self.assertEqual( self.leftOf( lab ), tuple( want ),
                                  'the lab %r' % lab )

        expect( 'ab', 'cd', '' )
        self.assertEqual( cleanup( 'ab' ), [ 'cd' ] )
        expect( 'cd', '' )
        self.assertEqual( cleanup(), [ 'cd' ] )
        expect( 'cd' )
        cleanup( None )
        expect()


if __name__ == '__main__':
    unittest.main()
