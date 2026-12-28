#!/usr/bin/env python3

"""Test nodes and links: the batch startup of Open vSwitch, the Linux
   bridge, the Linux router, the CPU-limited host, the Docker host, and the
   control shell of a node: cleanup() of a running node, the fds of
   the shells, and services that outlive the script."""

import errno
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from functools import partial
from unittest import mock

import docker
from mininet.clean import cleanup
from mininet.link import Link, TCLink
from mininet.net import Containernet, Mininet
from mininet.node import ( CPULimitedHost, Controller, Docker, Node, OVSBridge,
                           OVSController, OVSSwitch, RemoteController )
from mininet.nodelib import LinuxBridge, LinuxRouter
from mininet.term import makeTerm, runX11, tunnelX11
from mininet.topo import LinearTopo
from mininet.util import errRun, quietRun, waitListening

IMAGE = 'containernet_example:debian13'


def hang( _signum, _frame ):
    "Stop a call that hangs"
    raise Exception( 'the call did not return within the time limit' )


class testNodes( unittest.TestCase ):
    "Test nodes and links"

    @staticmethod
    def tearDown():
        cleanup()

    def testForeignBridge( self ):
        "Neither start nor stop replaces a foreign bridge"
        for cls, create, delete in (
                ( LinuxBridge, 'ip link add cnbr1 type bridge',
                  'ip link del cnbr1' ),
                ( OVSBridge, 'ovs-vsctl add-br cnbr1',
                  'ovs-vsctl del-br cnbr1' ) ):
            with self.subTest( cls=cls ):
                subprocess.check_call( create.split() )
                try:
                    index = socket.if_nametoindex( 'cnbr1' )
                    net = Mininet( controller=None )
                    net.addSwitch( 'cnbr1', cls=cls )
                    try:
                        with self.assertRaisesRegex( Exception, 'cnbr1' ):
                            net.start()
                    finally:
                        net.stop()
                    self.assertEqual( socket.if_nametoindex( 'cnbr1' ), index )
                finally:
                    subprocess.call( delete.split() )

    def testBatchStartup( self ):
        "batchStartup() runs each queued command once and nothing else"
        sw = object.__new__( OVSSwitch )
        sw.commands, sw.batch, sw.intfs = [ 'add-br x' ], True, {}
        calls = []
        run = lambda cmd, **_kwargs: calls.append( cmd )
        OVSSwitch.batchStartup( [ sw ], run=run )
        self.assertEqual( calls, [ 'ovs-vsctl add-br x' ] )
        self.assertEqual( ( sw.commands, sw.batch ), ( [], False ) )
        self.assertTrue( sw.started )
        del calls[ : ]
        OVSSwitch.batchStartup( [ sw ], run=run )
        self.assertEqual( calls, [] )

    def testBatchShutdownShell( self ):
        "A batch that stops the switches can leave their shells to the network"
        class BatchBridge( OVSBridge ):
            @classmethod
            def batchShutdown( cls, switches ):
                for switch in switches:
                    switch.stop()
                return switches

        net = Mininet( controller=None )
        sw = net.addSwitch( 's1', cls=BatchBridge )
        self.addCleanup( sw.terminate )
        net.start()
        net.stop()
        self.assertIsNone( sw.shell )

    def testReapplyOnce( self ):
        "A switch restores traffic control once after startup"
        for batch in False, True:
            net = Mininet( controller=None, link=TCLink )
            try:
                sw = net.addSwitch( 's1', cls=OVSBridge, batch=batch )
                port = net.addLink( sw, net.addHost( 'h1' ) ).intf1
                with mock.patch.object( port, 'config' ) as config:
                    net.start()
                config.assert_called_once()
            finally:
                net.stop()

    def testDebugLines( self ):
        "Each debug line of _popen ends with the process ID"
        out = subprocess.run( [ 'mn', '-v', 'debug', '--test', 'none' ],
                              stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=120 ).stdout
        lines = [ line for line in out.splitlines() if '_popen' in line ]
        self.assertTrue( lines, out )
        for line in lines:
            self.assertRegex( line, r'_popen .* \d+ ?$' )

    def testCPUFracRefusesRT( self ):
        "setCPUFrac() refuses sched='rt' with an error"
        net = Mininet( controller=None )
        h1 = net.addHost( 'h1', cls=CPULimitedHost )
        try:
            with self.assertRaises( Exception ) as e:
                h1.setCPUFrac( .5, sched='rt' )
        finally:
            net.stop()
        self.assertIn( "sched='rt'", str( e.exception ) )

    def testDockerZeroLimit( self ):
        "A limit of 0 keeps the limit that the container has"
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE, cpu_shares=512 )
        try:
            d1.update_resources( cpu_shares=0 )
            config = d1.dcli.inspect_container( d1.dc )[ 'HostConfig' ]
        finally:
            net.stop()
        self.assertEqual( ( d1.resources[ 'cpu_shares' ],
                            config[ 'CpuShares' ] ), ( 512, 512 ) )

    def testDockerDocNames( self ):
        "The update methods that the Docker docstring names exist"
        names = re.findall( r'\* (\w+)\(\.\.\.\)', Docker.__init__.__doc__ )
        self.assertTrue( names )
        for name in names:
            self.assertTrue( hasattr( Docker, name ), name )

    def testDockerBuildLeavesNoContainer( self ):
        "The image build of a Docker host leaves no build container"
        path = tempfile.mkdtemp()
        with open( os.path.join( path, 'Dockerfile' ), 'w' ) as f:
            f.write( 'FROM %s\nRUN true\n' % IMAGE )
        client = docker.from_env()
        before = { c.id for c in client.containers.list( all=True ) }
        net = Containernet( controller=None )
        try:
            d1 = net.addDocker( 'd1', build_params={
                'path': path, 'tag': 'cn_nodes_build:test', 'nocache': True } )
            new = { c.id for c in client.containers.list( all=True ) }
        finally:
            net.stop()
            shutil.rmtree( path )
            client.images.remove( 'cn_nodes_build:test', force=True )
        self.assertEqual( new - before, { d1.did } )

    def testStoppedOVSDeletesNoPort( self ):
        "stop() of an OVS switch runs no ovs-vsctl on its deleted bridge"
        net = Mininet( controller=None )
        s1 = net.addSwitch( 's1', cls=OVSSwitch, failMode='standalone' )
        net.addLink( net.addHost( 'h1' ), s1 )
        net.start()
        outs = []
        vsctl = OVSSwitch.vsctl

        def record( sw, *args, **kwargs ):
            out = vsctl( sw, *args, **kwargs )
            outs.append( out )
            return out
        try:
            with mock.patch.object( OVSSwitch, 'vsctl', record ):
                s1.stop()
        finally:
            net.stop()
        self.assertEqual( [ o for o in outs if 'ovs-vsctl:' in ( o or '' ) ],
                          [] )

    def testRemoteStop( self ):
        "Deleting or stopping a remote controller closes its local shell"
        net = Mininet( controller=RemoteController )
        try:
            c0 = net.addController( 'c0', port=6699 )
            c1 = net.addController( 'c1', port=6699 )
            net.delController( c0 )
            self.assertIsNone( c0.shell )
        finally:
            net.stop()
        self.assertIsNone( c1.shell )

    def testRemoteProbeLimit( self ):
        "A controller whose packets are lost holds the start only briefly"
        # A dummy device drops what it gets
        self.addCleanup( subprocess.call, 'ip link del cndrop'.split() )
        for cmd in ( 'link add cndrop type dummy', 'link set cndrop up',
                     'address add 192.0.2.1/24 dev cndrop' ):
            subprocess.check_call( [ 'ip' ] + cmd.split() )
        start = time.monotonic()
        RemoteController( 'c0', ip='192.0.2.9' ).terminate()
        self.assertLess( time.monotonic() - start, 15 )

    def testRemoteNotUp( self ):
        "A remote controller that is not up yet needs no warning with port="
        with mock.patch( 'mininet.node.warn' ) as warn:
            RemoteController( 'c0', port=1 ).terminate()
            warn.assert_not_called()
            with mock.patch.object( RemoteController, 'connects', return_value=False ):
                c0 = RemoteController( 'c0' )
            c0.terminate()
        self.assertEqual( c0.port, 6653 )
        warn.assert_called_once()

    def testControllerVerbose( self ):
        "Controller( verbose=True ) starts the program with -v"
        c0 = Controller( 'c0', port=16699, verbose=True )
        try:
            c0.start()
            self.assertTrue( waitListening( server='127.0.0.1', port=16699,
                                            timeout=10 ) )
            self.assertEqual( subprocess.call( [
                'pgrep', '-x', '-f',
                'ovs-testcontroller -v ptcp:16699:127.0.0.1' ] ), 0 )
        finally:
            c0.terminate()

    def testControllerAddress( self ):
        """A controller listens only on the loopback address, with
           another ip= also on that one, and the switches reach it"""
        self.addCleanup( subprocess.call, 'ip link del cnaddr'.split() )
        for cmd in ( 'link add cnaddr type dummy',
                     'address add 192.0.2.1/24 dev cnaddr' ):
            subprocess.check_call( [ 'ip' ] + cmd.split() )
        for cls, params, outside in (
                ( Controller, {}, False ), ( OVSController, {}, False ),
                ( Controller, dict( ip='127.0.0.1:6633' ), False ),
                ( Controller, dict( ip='192.0.2.1' ), True ) ):
            with self.subTest( cls=cls, **params ):
                net = Mininet( topo=LinearTopo( 2 ), build=False )
                try:
                    c0 = net.addController( 'c0', controller=cls, **params )
                    net.start()
                    self.assertTrue( net.waitConnected( timeout=10 ) )
                    self.assertEqual( net.pingAll(), 0 )
                    with socket.create_connection( ( '127.0.0.1', c0.port ), 5 ):
                        pass
                    with socket.socket() as s:
                        s.settimeout( 5 )
                        code = s.connect_ex( ( '192.0.2.1', c0.port ) )
                    self.assertEqual( code, 0 if outside else errno.ECONNREFUSED )
                finally:
                    net.stop()

    def testControllerCommand( self ):
        "A controller program of the script gets its arguments unchanged"
        with tempfile.TemporaryDirectory() as tmp:
            program = os.path.join( tmp, 'controller' )
            with open( program, 'w' ) as f:
                f.write( '#!/bin/sh\necho "$@"\n' )
            os.chmod( program, 0o755 )
            c0 = Controller( 'c0', port=16699, command=program )
            self.addCleanup( c0.terminate )
            c0.start()
            c0.cmd( 'wait' )
        with open( '/var/log/mininet/c0.log' ) as f:
            self.assertEqual( f.read(), 'ptcp:16699\n' )

    def testControllerInNamespace( self ):
        "A controller in a namespace listens on the address of its link"
        c0 = Controller( 'c0', inNamespace=True )
        self.addCleanup( c0.terminate )
        n0 = Node( 'n0', inNamespace=False )
        self.addCleanup( n0.terminate )
        link = Link( c0, n0 )
        self.addCleanup( link.delete )
        c0.setIP( '192.0.2.1/24' )
        n0.setIP( '192.0.2.2/24' )
        c0.start()
        self.assertTrue( waitListening( server=c0.IP(), port=c0.port,
                                        timeout=10 ) )

    def testConnectedAtOnce( self ):
        """waitConnected() returns as soon as ovs-vswitchd has the TCP
           connections to the controller, and a ping works at once"""
        waits = []
        for _ in range( 3 ):
            net = Mininet( topo=LinearTopo( 2 ), controller=Controller )
            net.start()
            for _ in range( 100 ):
                conns = errRun( 'ss -Htnp state established '
                                'dst 127.0.0.1:6653' )[ 0 ]
                if conns.count( '"ovs-vswitchd"' ) == 2:
                    break
                time.sleep( .1 )
            start = time.monotonic()
            connected = net.waitConnected( timeout=10 )
            waits.append( time.monotonic() - start )
            loss = net.pingAll()
            net.stop()
            self.assertTrue( connected )
            self.assertEqual( loss, 0 )
        # is_connected of ovs-vswitchd can be up to 5 s old
        self.assertLess( max( waits ), 1, waits )

    def testConnectedAtTimeout( self ):
        "Both switches connect on the last poll"
        net = Mininet( controller=None )
        net.switches = [ mock.Mock() for _ in range( 2 ) ]
        for switch in net.switches:
            switch.connected.side_effect = [ False, True ]
        self.assertTrue( net.waitConnected( timeout=0 ) )

    def testWaitConnectedTimeout( self ):
        "waitConnected() without a controller is False after its timeout"
        net = Mininet( topo=LinearTopo( 2 ), controller=lambda name:
                       RemoteController( name, ip='127.0.0.1', port=6699 ) )
        net.start()
        start = time.monotonic()
        connected = net.waitConnected( timeout=1 )
        wait = time.monotonic() - start
        net.stop()
        self.assertFalse( connected )
        self.assertGreaterEqual( wait, 1 )
        self.assertLess( wait, 5 )

    def testLinuxBridgePrioZero( self ):
        "prio=0 gives the bridge priority 0"
        net = Mininet( switch=LinuxBridge, controller=None )
        net.addSwitch( 's1', stp=True, prio=0 )
        net.start()
        try:
            with open( '/sys/class/net/s1/bridge/priority' ) as f:
                prio = f.read().strip()
            with open( '/sys/class/net/s1/ifalias' ) as f:
                self.assertEqual( f.read().strip(), 'containernet' )
        finally:
            net.stop()
        self.assertFalse( os.path.exists( '/sys/class/net/s1' ) )
        self.assertEqual( prio, '0' )

    def testStpSecure( self ):
        """STP cuts a loop of switches with a controller in the default
           fail mode, and the hosts reach each other"""
        net = Mininet( topo=LinearTopo( 2 ), controller=Controller,
                       switch=partial( OVSSwitch, stp=True ) )
        s1, s2 = net[ 's1' ], net[ 's2' ]
        try:
            net.start()
            for s in s1, s2:
                self.assertEqual( s.vsctl( 'get Bridge', s, 'fail_mode', 'stp_enable' ).split(),
                                  [ 'secure', 'true' ] )
            # The second link makes the loop, only now that STP is on
            net.addLink( s1, s2 )
            # listening and learning take 15 s each
            deadline = time.monotonic() + 90
            while True:
                states = s1.dpctl( 'show' ) + s2.dpctl( 'show' )
                if ( states.count( 'STP_FORWARD' ) == 5 and
                     states.count( 'STP_BLOCK' ) == 1 ):
                    break
                self.assertLess( time.monotonic(), deadline, states )
                time.sleep( 1 )
            self.assertEqual( net.pingAll(), 0 )
        finally:
            net.stop()

    def testStpWait( self ):
        "waitConnected() waits until the ports of a switch with STP forward"
        for controller, switch in (
                ( None, partial( OVSBridge, stp=True, protocols='OpenFlow13' ) ),
                ( Controller, partial( OVSSwitch, stp=True ) ) ):
            with self.subTest( switch=switch ):
                net = Mininet( topo=LinearTopo( 2 ), controller=controller, switch=switch )
                try:
                    net.start()
                    connected = net.waitConnected( timeout=90 )
                    self.assertTrue( connected )
                    self.assertEqual( net.pingAll(), 0 )
                finally:
                    net.stop()

    def testStpNoCarrier( self ):
        """A switch with STP and no port with a carrier is ready. A new
           carrier makes it wait again, before STP lists the port"""
        net = Mininet( controller=None, switch=partial( OVSBridge, stp=True ) )
        s1, h1 = net.addSwitch( 's1' ), net.addHost( 'h1' )
        try:
            self.assertFalse( s1.connected(), 'ready without an STP object' )
            net.start()
            self.assertTrue( net.waitConnected( timeout=10 ), 'no link' )
            port = net.addLink( h1, s1 ).intf1
            self.assertFalse( s1.connected(), 'new link' )
            port.ipLink( 'down', check=True )
            self.assertTrue( net.waitConnected( timeout=10 ), 'link down' )
            show = s1.cmd( 'ovs-appctl stp/show s1' )
            port.ipLink( 'up', check=True )
            with mock.patch.object( s1, 'cmd', return_value=show ):
                self.assertFalse( s1.connected(), 'port not listed yet' )
        finally:
            net.stop()

    def testLinuxRouter( self ):
        """LinuxRouter forwards IPv4 and IPv6 and puts the forwarding
           settings of its namespace back at the stop"""
        net = Mininet( controller=None )
        r0 = net.addHost( 'r0', cls=LinuxRouter, ip=None )
        h1 = net.addHost( 'h1', ip='10.1.0.2/24', defaultRoute='via 10.1.0.1' )
        h2 = net.addHost( 'h2', ip='10.2.0.2/24', defaultRoute='via 10.2.0.1' )
        net.addLink( h1, r0, params2={ 'ip': '10.1.0.1/24' } )
        net.addLink( h2, r0, params2={ 'ip': '10.2.0.1/24' } )
        before = [ r0.forwardState[ k ] for k in LinuxRouter.keys ]
        # A new namespace has IPv6 forwarding off
        self.assertIn( '0', before )
        # The handle keeps the namespace of r0 after its stop
        ns = os.open( '/proc/%d/ns/net' % r0.pid, os.O_RDONLY )
        try:
            net.start()
            # The router needs them to find its neighbors
            ready = r0.cmd( 'ip -6 -o address show scope link -tentative' )
            for node, intf, addr, gw in (
                    ( h1, 'h1-eth0', '2001:db8:1::2/64', '2001:db8:1::1' ),
                    ( h2, 'h2-eth0', '2001:db8:2::2/64', '2001:db8:2::1' ),
                    ( r0, 'r0-eth0', '2001:db8:1::1/64', None ),
                    ( r0, 'r0-eth1', '2001:db8:2::1/64', None ) ):
                node.cmd( 'ip -6 address add %s dev %s nodad' % ( addr, intf ) )
                if gw:
                    node.cmd( 'ip -6 route add default via ' + gw )
            during = r0.cmd( 'sysctl -n', *LinuxRouter.keys ).split()
            loss4 = net.ping( [ h1, h2 ] )
            # A ping each second, until one reply or 5 seconds
            out6 = h1.cmd( 'ping -6 -c 1 -w 5 2001:db8:2::2' )
            state = ''.join( node.cmd( 'ip -6 address show; ip -6 neigh show' )
                             for node in ( h1, r0, h2 ) )
            net.stop()
            after = subprocess.check_output(
                [ 'nsenter', '--net=/proc/self/fd/%d' % ns, 'sysctl', '-n',
                  *LinuxRouter.keys ], pass_fds=( ns, ),
                universal_newlines=True ).split()
        finally:
            os.close( ns )
            net.stop()
        self.assertEqual( during, [ '1', '1' ] )
        self.assertEqual( loss4, 0.0 )
        for intf in 'r0-eth0', 'r0-eth1':
            self.assertIn( intf, ready )
        # A reply through the router: one hop less
        self.assertIn( 'ttl=63', out6, state )
        self.assertEqual( after, before )

    def testLinuxRouterNewLink( self ):
        """LinuxRouter can use the link-local address of a new link at once.
           In the root namespace, the setting of the machine stays"""
        key = 'net.ipv6.conf.default.accept_dad'
        for inNamespace in True, False:
            with self.subTest( inNamespace=inNamespace ):
                net = Mininet( controller=None )
                before = quietRun( 'sysctl -n ' + key )
                try:
                    r0 = net.addHost( 'r0', cls=LinuxRouter, ip=None,
                                      inNamespace=inNamespace )
                    net.start()
                    port = net.addLink( r0, net.addHost( 'h1' ) ).intf1
                    # The duplicate check of the kernel takes at least 1 s
                    time.sleep( .5 )
                    state = port.ipAddr()
                    during = quietRun( 'sysctl -n ' + key )
                finally:
                    net.stop()
                self.assertIn( 'inet6 fe80:', state )
                self.assertNotIn( 'tentative', state )
                self.assertEqual( during, before )

    def testCleanupLiveNodes( self ):
        """cleanup() closes the control shell of a running container and
           of a running switch at once, and their fds leave the maps.
           The container and the switch keep running."""
        net = Containernet( controller=None, switch=OVSBridge )
        d1 = net.addDocker( 'd1', ip='10.0.0.1', dimage=IMAGE )
        d2 = net.addDocker( 'd2', ip='10.0.0.2', dimage=IMAGE )
        s1 = net.addSwitch( 's1' )
        net.addLink( d1, s1 )
        net.addLink( d2, s1 )
        try:
            net.start()
            # A shell in a command that ignores the hangup does not exit
            s1.sendCmd( 'trap "" HUP; sleep 60' )
            for node in d1, d2, s1:
                fd = node.stdout.fileno()
                done = threading.Thread( target=node.cleanup, daemon=True )
                done.start()
                done.join( 30 )
                self.assertFalse( done.is_alive(), node )
                self.assertNotIn( fd, Node.inToNode )
                self.assertNotIn( fd, Node.outToNode )
            self.assertTrue( d1._is_container_running() )
            self.assertTrue( d2._is_container_running() )
            self.assertEqual( errRun( 'ovs-vsctl br-exists s1' )[ 2 ], 0 )
        finally:
            net.stop()

    def testFdsAfterCycles( self ):
        """Each start/stop cycle of a network closes the pty fds of its
           nodes and takes them out of the maps"""
        def ptys():
            fds = os.listdir( '/proc/self/fd' )
            return sorted( fd for fd in fds if os.path.realpath(
                '/proc/self/fd/' + fd ).startswith( '/dev/pts/' ) )
        before = ptys()
        for _ in range( 3 ):
            net = Containernet( controller=None, switch=OVSBridge )
            d1 = net.addDocker( 'd1', ip='10.0.0.1', dimage=IMAGE )
            s1 = net.addSwitch( 's1' )
            net.addLink( d1, s1 )
            net.start()
            net.stop()
            for node in d1, s1:
                self.assertNotIn( node, Node.inToNode.values() )
                self.assertNotIn( node, Node.outToNode.values() )
            self.assertEqual( ptys(), before )

    def testDockerShellWithoutClient( self ):
        """The shell of a Docker host runs in the container with no client
           process on this machine. It runs commands, also in the
           background, lives on after Ctrl-C, and starts again after an
           exit and after cleanup(), which closes its socket."""
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE )
        try:
            net.start()
            children = errRun( 'pgrep -a -P %d' % os.getpid() )[ 0 ]
            self.assertNotIn( 'mininet:d1', children )
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
            # The job and PID of bash do not show, the PID is taken
            self.assertEqual( d1.cmd( 'sleep 60 &' ), '' )
            self.assertIsNotNone( d1.lastPid )
            pid = d1.cmd( 'echo $$' )
            d1.sendCmd( 'sleep 60' )
            start = time.monotonic()
            time.sleep( 1 )
            d1.sendInt()
            d1.waitOutput()
            self.assertLess( time.monotonic() - start, 10 )
            self.assertEqual( d1.cmd( 'echo $$' ), pid )
            # exit ends the command, the next command gets a new shell
            d1.cmd( 'exit' )
            self.assertNotEqual( d1.cmd( 'echo $$' ), pid )
            fd = d1.stdout.fileno()
            d1.cleanup()
            self.assertRaises( OSError, os.fstat, fd )
            d1.startShell()
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
        finally:
            net.stop()

    def testDockerCleanupClosesSocket( self ):
        """The shell of a Docker host is a plain socket of its own, which
           no object of the library holds: cleanup() alone frees it"""
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE )
        try:
            net.start()
            shell = d1.shell
            self.assertIs( type( shell ), socket.socket )
            fd = shell.fileno()
            d1.cleanup()
            self.assertIsNone( d1.shell )
            self.assertNotIn( fd, Node.outToNode )
            self.assertRaises( OSError, os.fstat, fd )
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
        finally:
            net.stop()

    def testDockerShellNeedsLocalEngine( self ):
        """The shell of a Docker host fails at its start with a clear
           error when the client reaches the engine by no unix socket"""
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE )
        try:
            net.start()
            d1.cleanup()
            # The adapter of a TCP, TLS or SSH engine has no socket_path
            with mock.patch.object( d1.dcli, 'get_adapter',
                                    return_value=object() ):
                self.assertRaisesRegex( Exception, 'local engine socket',
                                        d1.startShell )
            self.assertIsNone( d1.shell )
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
        finally:
            net.stop()

    def testDockerShellFreed( self ):
        """cleanup() of a Docker host frees the connection of its shell:
           no file descriptor of it stays open here, also after 20 rounds
           of a new shell and cleanup()"""
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE )

        def fds():
            "The count of open file descriptors of this process"
            return len( os.listdir( '/proc/self/fd' ) )

        try:
            net.start()
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
            before = fds()
            d1.cleanup()
            self.assertLessEqual( fds(), before - 1 )
            for _ in range( 20 ):
                d1.startShell()
                self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
                d1.cleanup()
            self.assertLessEqual( fds(), before - 1 )
        finally:
            net.stop()

    def testShellExit( self ):
        "exit ends the command, and the next one gets a new shell"
        for params in {}, dict( privatePids=True ):
            with self.subTest( **params ):
                h1 = Node( 'h1', **params )
                self.addCleanup( h1.terminate )
                self.assertEqual( h1.cmd( 'echo bye; exit' ), 'bye\r\nexit\r\n' )
                self.assertEqual( h1.cmd( 'echo hi' ), 'hi\r\n' )

    def testServicesOutliveScript( self ):
        """A service of cmdDetached() and a service of cmd() keep running
           after the script exits without net.stop(), also after
           cleanup() of the host"""
        script = ( 'import sys\n'
                   'from mininet.net import Containernet\n'
                   'net = Containernet( controller=None )\n'
                   'd1 = net.addDocker( "d1", dimage="%s" )\n'
                   'd1.cmdDetached( "sleep 1001" )\n'
                   'd1.cmd( "sleep 1002 &" )\n'
                   'if sys.argv[ 1 ] == "cleanup":\n'
                   '    d1.cleanup()\n' % IMAGE )
        client = docker.from_env()
        for how in 'exit', 'cleanup':
            with self.subTest( how=how ):
                try:
                    child = subprocess.run(
                        [ sys.executable, '-c', script, how ],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=120 )
                    self.assertEqual( child.returncode, 0, child.stdout )
                    top = client.containers.get( 'mn.d1' ).top()
                    cmds = [ p[ -1 ] for p in top[ 'Processes' ] ]
                    self.assertIn( 'sleep 1001', cmds )
                    self.assertIn( 'sleep 1002', cmds )
                finally:
                    cleanup()

    def testDockerPexecNonTtyAndTimeout( self ):
        """Docker.popen()/pexec() defaults to non-pty (separate stdout/stderr,
           no SIGHUP on background daemons), supports timeout= and tty=True,
           and handles stopped containers cleanly"""
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE )
        client = docker.from_env()
        try:
            net.start()
            out, err, rc = d1.pexec(
                [ 'bash', '-c', 'printf "out\\n"; printf "err\\n" >&2; exit 7' ] )
            self.assertEqual( ( out, err, rc ), ( 'out\n', 'err\n', 7 ) )
            # Caller overrides stderr=STDOUT or text=True without decode crash
            merged, emptyErr, rc = d1.pexec(
                [ 'bash', '-c', 'printf "a\\n"; printf "b\\n" >&2' ],
                stderr=subprocess.STDOUT )
            self.assertEqual( ( sorted( merged.splitlines() ), emptyErr, rc ),
                              ( [ 'a', 'b' ], '', 0 ) )
            textOut, textErr, rc = d1.pexec( [ 'printf', 'hi' ], text=True )
            self.assertEqual( ( textOut, textErr, rc ), ( 'hi', '', 0 ) )
            # Background daemon survives pexec() return (no transient pty SIGHUP)
            _out, _err, rc = d1.pexec(
                [ 'bash', '-c', 'sleep 1003 </dev/null >/dev/null 2>&1 &' ] )
            self.assertEqual( rc, 0 )
            cmds = [ p[ -1 ] for p in client.containers.get( 'mn.d1' ).top()[ 'Processes' ] ]
            self.assertIn( 'sleep 1003', cmds )
            # timeout= kills hanging command promptly
            start = time.monotonic()
            with self.assertRaises( subprocess.TimeoutExpired ):
                d1.pexec( [ 'sleep', '30' ], timeout=0.5 )
            self.assertLess( time.monotonic() - start, 5 )
            # Opt-in tty=True allocates a pty
            ttyOut, _ttyErr, ttyRc = d1.pexec(
                [ 'bash', '-c', 'test -t 1 && echo yes' ], tty=True )
            self.assertEqual( ttyRc, 0 )
            self.assertIn( 'yes', ttyOut )
            # Stopped container returns exit code 1 instead of crashing
            client.api.stop( d1.did, timeout=0 )
            with self.assertLogs( 'mininet', level='ERROR' ):
                self.assertEqual( d1.pexec( [ 'true' ] ), ( '', '', 1 ) )
        finally:
            net.stop()

    def testShellEnvironment( self ):
        "Local shells set up the pty and group marker without external tools."
        net = Mininet( controller=None )
        try:
            with tempfile.TemporaryDirectory() as directory:
                for name in 'env', 'stty':
                    os.symlink( shutil.which( 'false' ), directory + '/' + name )
                path = directory + ':' + os.environ[ 'PATH' ]
                with mock.patch.dict( os.environ, PATH=path, MN_CGROUP='stale' ):
                    for i in range( 2 ):
                        host = net.addHost( 'h%d' % i, privatePids=bool( i ) )
                        self.assertEqual( host.cmd( 'echo "$MN_CGROUP:$NO_COLOR"' ),
                                          host.cgroupPath + ':1\r\n' )
        finally:
            net.stop()

    def testShellOutputHasNoColor( self ):
        """cmd() of a host, a host with privatePids, a node in the root
           namespace and a Docker host returns ip output without color
           codes, although the shell of each runs on a pty"""
        net = Containernet( controller=None )
        h1 = net.addHost( 'h1', ip='10.0.0.1/24' )
        h2 = net.addHost( 'h2', ip='10.0.0.3/24', privatePids=True )
        d1 = net.addDocker( 'd1', ip='10.0.0.2/24', dimage=IMAGE )
        s1 = net.addSwitch( 's1', cls=OVSBridge )
        net.addLink( h1, s1 )
        net.addLink( h2, s1 )
        net.addLink( d1, s1 )
        try:
            net.start()
            for node in h1, h2, s1, d1:
                self.assertEqual( node.cmd( 'test -t 1 && echo pty' ).strip(),
                                  'pty', node )
                for cmd in 'ip -o address', 'ip -o link', 'ip route':
                    out = node.cmd( cmd )
                    self.assertTrue( out.strip(), ( node, cmd ) )
                    self.assertNotIn( '\x1b', out, ( node, cmd, out ) )
            # setARP() reads the interface from ip route get in the shell
            h1.setARP( d1.IP(), d1.MAC() )
            self.assertIn( 'PERMANENT', h1.cmd( 'ip neigh show', d1.IP() ) )
        finally:
            net.stop()

    def testTCLinkBwNoError( self ):
        """A TCLink with bw=100 and one with bw=1000 start without an
           error line of tc, and a transfer keeps to the limit of 100"""
        net = Mininet( controller=None )
        h1, h2 = net.addHost( 'h1' ), net.addHost( 'h2' )
        s1 = net.addSwitch( 's1', cls=OVSBridge )
        try:
            with self.assertNoLogs( 'mininet', level='ERROR' ):
                net.addLink( h1, s1, cls=TCLink, bw=100 )
                net.addLink( h2, s1, cls=TCLink, bw=1000 )
                net.start()
            result = net.iperf( ( h1, h2 ), seconds=5 )
        finally:
            net.stop()
        # 100 Mb/s, plus or minus 25% as in the example tests
        rate = re.match( r'([\d.]+) Mbits/sec', result[ 0 ] )
        self.assertTrue( rate, result )
        self.assertGreaterEqual( float( rate.group( 1 ) ), 75, result )
        self.assertLessEqual( float( rate.group( 1 ) ), 125, result )

    def testTCLinkBwRange( self ):
        """bw has no upper limit, unless a script sets bwParamMax. tc would
           take a negative rate as a huge one, so it is refused"""
        net = Mininet( controller=None )
        port = net.addLink( net.addHost( 'h1' ), net.addHost( 'h2' ), cls=TCLink ).intf1
        try:
            for bw in 10000, 100000:
                rate = 'rate %dGbit ' % ( bw // 1000 )
                with self.assertNoLogs( 'mininet', level='ERROR' ):
                    port.config( bw=bw )
                    self.assertIn( rate, port.tc( '%s class show dev %s' ) )
                    port.config( bw=bw, use_tbf=True )
                    # The queue holds 120 us, as with bw=1000
                    self.assertRegex( port.tc( '%s qdisc show dev %s' ),
                                      rate + r'.* lat 1[12]\d' )
            port.bwParamMax = 1000
            for bw in -10, 1001:
                with self.assertLogs( 'mininet', level='INFO' ) as logs:
                    port.config( bw=bw )
                self.assertIn( 'outside supported range', logs.output[ 0 ] )
                self.assertNotIn( 'Mbit', ''.join( logs.output ) )
                self.assertNotIn( 'rate', port.tc( '%s qdisc show dev %s' ) )
        finally:
            net.stop()

    def testTCLinkBadLoss( self ):
        "The user sees the error of tc for a loss outside 0 to 100 percent"
        net = Mininet( controller=None )
        port = net.addLink( net.addHost( 'h1' ), net.addHost( 'h2' ), cls=TCLink ).intf1
        try:
            for loss in 150, -5:
                with self.assertLogs( 'mininet', level='ERROR' ) as logs:
                    port.config( loss=loss )
                self.assertRegex( logs.output[ 0 ], r'\*\*\* Error: .*loss' )
                self.assertNotIn( 'netem', port.tc( '%s qdisc show dev %s' ) )
        finally:
            net.stop()

    def testLinkCustomNamesInNamespace( self ):
        """addLink() with custom container interface names such as eth0 creates
           each endpoint directly in its target namespace without colliding
           with root-namespace interfaces"""
        net = Containernet( controller=None, switch=OVSBridge,
                            dockerNetMode='none' )
        d1 = net.addDocker( 'd1', dimage=IMAGE, ip=None )
        d2 = net.addDocker( 'd2', dimage=IMAGE, ip=None )
        # Pre-existing host interface whose name matches the second link
        subprocess.call( [ 'ip', 'link', 'del', 'cnxtcol0' ],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL )
        subprocess.check_call( [ 'ip', 'link', 'add', 'cnxtcol0',
                                 'type', 'dummy' ] )
        try:
            net.addLink( d1, d2, intfName1='eth0', intfName2='eth0',
                         params1={ 'ip': '10.9.1.1/24' },
                         params2={ 'ip': '10.9.1.2/24' } )
            net.addLink( d1, d2, intfName1='cnxtcol0', intfName2='cnxtcol0',
                         params1={ 'ip': '10.9.2.1/24' },
                         params2={ 'ip': '10.9.2.2/24' } )
            net.start()
            self.assertTrue( os.path.exists( '/sys/class/net/cnxtcol0' ) )
            self.assertIn( 'eth0', d1.nameToIntf )
            self.assertIn( 'eth0', d2.nameToIntf )
            self.assertIn( 'cnxtcol0', d1.nameToIntf )
            self.assertEqual( net.ping( [ d1 ], manualdestip='10.9.1.2' ), 0.0 )
            self.assertEqual( net.ping( [ d1 ], manualdestip='10.9.2.2' ), 0.0 )
        finally:
            net.stop()
            subprocess.call( [ 'ip', 'link', 'del', 'cnxtcol0' ],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL )

    def testBackgroundWithoutMarker( self ):
        """cmd() of a command that ends in & returns also when its PID
           never comes: a syntax error, a left side of && that fails, and
           an interrupt before the &. On a host, a Docker host with bash
           and one with sh, and the shell runs the next command."""
        net = Containernet( controller=None )
        nodes = [ net.addHost( 'h1' ), net.addDocker( 'd1', dimage=IMAGE ),
                  net.addDocker( 'd2', dimage=IMAGE, shell='sh' ) ]
        signal.signal( signal.SIGALRM, hang )
        try:
            net.start()
            for node in nodes:
                with self.subTest( node=node.name ):
                    signal.alarm( 30 )
                    self.assertIn( 'syntax error',
                                   node.cmd( 'echo hi; &' ).lower() )
                    self.assertEqual( node.cmd( 'false &&' ), '' )
                    node.sendCmd( 'sleep 100; echo x &' )
                    time.sleep( 1 )
                    node.sendInt()
                    node.waitOutput()
                    self.assertEqual( node.cmd( 'echo hi' ), 'hi\r\n' )
                    signal.alarm( 0 )
        finally:
            signal.alarm( 0 )
            net.stop()

    def testDockerBashByPath( self ):
        """A Docker host with shell='/bin/bash' runs bash as one with
           shell='bash': no rc file and no line editing"""
        net = Containernet( controller=None )
        signal.signal( signal.SIGALRM, hang )
        signal.alarm( 60 )
        try:
            d1 = net.addDocker( 'd1', dimage=IMAGE, shell='/bin/bash' )
            net.start()
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
        finally:
            signal.alarm( 0 )
            net.stop()

    def testDockerStoppedWhileWaiting( self ):
        """cmd() on a Docker host whose container stopped while a command
           ran gives the error line and returns '', also when nothing read
           the end of the shell"""
        net = Containernet( controller=None )
        d1 = net.addDocker( 'd1', dimage=IMAGE )
        try:
            net.start()
            d1.sendCmd( 'sleep 100' )
            docker.from_env().api.stop( d1.did, timeout=0 )
            with self.assertLogs( 'mininet', level='ERROR' ):
                self.assertEqual( d1.cmd( 'echo hi' ), '' )
        finally:
            net.stop()

    def testDockerStartFailureLeavesNoContainer( self ):
        """A Docker host whose container does not start, here on a port
           that is taken, leaves no container: the next start works"""
        net = Containernet( controller=None )
        port = { 80: ( '127.0.0.1', 18080 ) }
        try:
            with socket.socket() as s:
                s.setsockopt( socket.SOL_SOCKET, socket.SO_REUSEADDR, 1 )
                s.bind( ( '127.0.0.1', 18080 ) )
                s.listen()
                self.assertRaises( docker.errors.APIError, net.addDocker,
                                   'd1', dimage=IMAGE, port_bindings=port )
            self.assertNotIn( 'mn.d1', [ c.name for c in docker.from_env()
                                         .containers.list( all=True ) ] )
            d1 = net.addDocker( 'd1', dimage=IMAGE, port_bindings=port )
            # Docker before version 29 publishes no other port
            self.assertEqual( d1.dcinfo[ 'Config' ].get( 'ExposedPorts' ), { '80/tcp': {} } )
            net.start()
            self.assertEqual( d1.cmd( 'echo hi' ), 'hi\r\n' )
        finally:
            net.stop()

    def testX11Local( self ):
        "On a local display only the client needs to be stopped."
        node = mock.Mock( privatePids=False )
        with mock.patch( 'mininet.term.tunnelX11', return_value=( ':0', None ) ):
            self.assertEqual( runX11( node, 'xclock' ), [ node.popen.return_value ] )

    def testX11TunnelListens( self ):
        """tunnelX11() returns when its tunnel listens in the host, so an
           X client that starts at once connects at its first try"""
        net = Mininet( controller=None )
        h1 = net.addHost( 'h1' )
        net.start()
        server = socket.socket()
        server.setsockopt( socket.SOL_SOCKET, socket.SO_REUSEADDR, 1 )
        server.bind( ( '127.0.0.1', 6078 ) )
        server.listen()
        server.settimeout( 20 )
        _display, tunnel = tunnelX11( h1, display='localhost:78' )
        try:
            # The sockets of h1 at once: LISTEN (0A) on port 6078, in hex
            lines = []
            for name in 'tcp', 'tcp6':
                with open( '/proc/%d/net/%s' % ( h1.pid, name ) ) as f:
                    lines += [ s.split() for s in f.readlines()[ 1: ] ]
            self.assertTrue( [ s for s in lines if s[ 3 ] == '0A' and
                               s[ 1 ].endswith( ':%04X' % 6078 ) ] )
            h1.cmd( 'echo x11 | socat -u - TCP:localhost:6078' )
            conn, _addr = server.accept()
            conn.settimeout( 10 )
            self.assertEqual( conn.recv( 10 ), b'x11\n' )
            conn.close()
        finally:
            server.close()
            tunnel.kill()
            tunnel.wait()
            net.stop()


class testDockerPosixShell( unittest.TestCase ):
    """Docker hosts with shell='sh': dash in the example image, and
       BusyBox ash in alpine, which has no bash and no stty"""

    @classmethod
    def setUpClass( cls ):
        cls.net = Containernet( controller=None, switch=OVSBridge )
        try:
            cls.hosts = [
                cls.net.addDocker( 'dash', ip='10.0.0.1', dimage=IMAGE,
                                   shell='sh' ),
                cls.net.addDocker( 'ash', ip='10.0.0.2',
                                   dimage='alpine:latest', shell='sh' ) ]
            cls.h1 = cls.net.addHost( 'h1', ip='10.0.0.3' )
            s1 = cls.net.addSwitch( 's1' )
            for node in cls.hosts + [ cls.h1 ]:
                cls.net.addLink( node, s1 )
            cls.net.start()
        except BaseException:
            # tearDownClass() does not run after a failed setUpClass()
            cleanup()
            raise

    @classmethod
    def tearDownClass( cls ):
        cls.net.stop()
        cleanup()

    def testShell( self ):
        """cmd() returns the output alone, also of a long line. The node
           shell, a command of cmdDetached(), pexec( shell=True ), util/m
           and the xterm run sh. sh is also the main process."""
        m = os.path.join( os.path.dirname( os.path.abspath( __file__ ) ),
                          '..', '..', 'util', 'm' )
        for d in self.hosts:
            with self.subTest( host=d.name ):
                self.assertEqual( d.cmd( 'echo hi' ), 'hi\r\n' )
                self.assertEqual( d.cmd( 'echo', 'x' * 300 ),
                                  'x' * 300 + '\r\n' )
                self.assertEqual(
                    d.cmd( 'echo "$0" "$BASH_VERSION" "$NO_COLOR"' ),
                    'sh  1\r\n' )
                execId = d.cmdDetached( 'echo "$0" > /tmp/detached' )
                for _ in range( 50 ):
                    if not d.dcli.exec_inspect( execId )[ 'Running' ]:
                        break
                    time.sleep( .1 )
                self.assertEqual( d.cmd( 'cat /tmp/detached' ), 'sh\r\n' )
                self.assertEqual( d.pexec( 'echo "$0"', shell=True ),
                                  ( 'sh\n', '', 0 ) )
                self.assertEqual( subprocess.run(
                    [ m, d.name ], input='echo "$0"\n', timeout=60,
                    stdout=subprocess.PIPE, universal_newlines=True ).stdout,
                    'sh\n' )
                with mock.patch( 'mininet.term.Popen' ) as popen:
                    makeTerm( d )
                self.assertEqual( popen.call_args[ 0 ][ 0 ][ -1 ],
                                  'env TERM=ansi docker exec -it mn.%s sh'
                                  % d.name )
                self.assertEqual( d.dcli.inspect_container( d.dc )
                                  [ 'Config' ][ 'Cmd' ], [ 'sh' ] )

    def testCommands( self ):
        """A command in the background gives no output and its PID, and
           its end while the shell waits changes no later output. A
           syntax error and an empty command return.
           sendInt() stops a command and the shell stays, monitor()
           returns the output of a running command in parts, and 20000
           lines come back whole"""
        for d in self.hosts:
            with self.subTest( host=d.name ):
                d.cmd( 'sleep .2 &' )
                time.sleep( 1 )
                self.assertEqual( d.cmd( 'echo hi' ), 'hi\r\n' )
                d.sendCmd( 'sleep .2 & echo x' )
                time.sleep( 1 )
                self.assertEqual( d.waitOutput(), 'x\r\n' )
                self.assertIn( 'syntax error', d.cmd( 'fi' ).lower() )
                self.assertEqual( d.cmd( '' ), '' )
                self.assertEqual( d.cmd( 'sleep 60 &' ), '' )
                self.assertIsNotNone( d.lastPid )
                # BusyBox ash loses its prompt when a background job ends
                # while it prints it, so wait for the job in the command
                self.assertEqual(
                    d.cmd( 'kill {0}; wait {0} 2>/dev/null; echo killed'
                           .format( d.lastPid ) ), 'killed\r\n' )
                pid = d.cmd( 'echo $$' )
                d.sendCmd( 'sleep 60' )
                start = time.monotonic()
                time.sleep( 1 )
                d.sendInt()
                d.waitOutput()
                self.assertLess( time.monotonic() - start, 10 )
                self.assertEqual( d.cmd( 'echo $$' ), pid )
                d.sendCmd( 'for i in 1 2 3; do echo $i; sleep .3; done' )
                parts = []
                while d.waiting and len( parts ) < 100:
                    parts.append( d.monitor( timeoutms=5000 ) )
                self.assertEqual( ''.join( parts ), '1\r\n2\r\n3\r\n' )
                self.assertGreater( len( [ p for p in parts if p ] ), 1,
                                    parts )
                self.assertEqual( d.cmd( 'seq 20000' ).split(),
                                  [ str( i ) for i in range( 1, 20001 ) ] )

    def testInterruptAtOnce( self ):
        """sendInt() at once after sendCmd() ends the wait, as on a host
           with bash, also when the shell did not read the command yet,
           and the next command runs in the same shell. sleep 5: a shell
           can miss an interrupt that comes while it starts a command.
           100 times: the timing decides where the interrupt meets the
           shell."""
        signal.signal( signal.SIGALRM, hang )
        for d in self.hosts:
            # Not ash: upstream BusyBox bug, SIGINT in putprompt() frees twice
            if d.name == 'ash':
                continue
            for cmd in 'sleep 5', 'echo hi':
                with self.subTest( host=d.name, cmd=cmd ):
                    signal.alarm( 60 )
                    try:
                        pid = d.cmd( 'echo $$' )
                        for _ in range( 100 ):
                            d.sendCmd( cmd )
                            d.sendInt()
                            d.waitOutput()
                            self.assertEqual( d.cmd( 'echo ok' ),
                                              'ok\r\n' )
                        self.assertEqual( d.cmd( 'echo $$' ), pid )
                    finally:
                        signal.alarm( 0 )

    def testMonitorLate( self ):
        """Mininet.monitor() yields the lines of a background command that
           come after the prompt, as for a host with bash"""
        for d in self.hosts:
            with self.subTest( host=d.name ):
                d.sendCmd( '( sleep 2; echo late1; sleep 1; echo late2 ) & '
                           'echo now' )
                lines = []
                for host, line in self.net.monitor( [ d ], timeoutms=5000 ):
                    if host is None:
                        break
                    lines.append( line.strip( '\r' + chr( 127 ) ) )
                    if lines[ -1 ] == 'late2':
                        break
                # A new shell for the next test
                d.cleanup()
                self.assertEqual( [ s for s in lines
                                    if s in ( 'now', 'late1', 'late2' ) ],
                                  [ 'now', 'late1', 'late2' ], lines )

    def testRestart( self ):
        """exit ends the shell and the next command starts a new one.
           cleanup() closes its socket, and 20 rounds of a new shell and
           cleanup() leave no file descriptor open here."""
        for d in self.hosts:
            with self.subTest( host=d.name ):
                pid = d.cmd( 'echo $$' )
                d.cmd( 'exit' )
                self.assertNotEqual( d.cmd( 'echo $$' ), pid )
                before = len( os.listdir( '/proc/self/fd' ) )
                fd = d.stdout.fileno()
                d.cleanup()
                self.assertRaises( OSError, os.fstat, fd )
                for _ in range( 20 ):
                    d.startShell()
                    self.assertEqual( d.cmd( 'echo hi' ), 'hi\r\n' )
                    d.cleanup()
                self.assertLessEqual( len( os.listdir( '/proc/self/fd' ) ),
                                      before - 1 )
                d.startShell()

    def testWaitListening( self ):
        """waitListening() from a host without bash: True for a port
           that listens, False after the timeout for a closed port"""
        self.h1.cmd( '%s -m http.server 8080 --bind 10.0.0.3 '
                     '> /dev/null 2>&1 &' % sys.executable )
        for d in self.hosts:
            with self.subTest( host=d.name ):
                self.assertTrue( waitListening( d, self.h1, 8080,
                                                timeout=10 ) )
                self.assertFalse( waitListening( d, self.h1, 8081,
                                                 timeout=1 ) )


if __name__ == '__main__':
    unittest.main()
