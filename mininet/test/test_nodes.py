#!/usr/bin/env python3

"""Test nodes and links: the batch startup of Open vSwitch, the Linux
   bridge, the Linux router, the CPU-limited host, the Docker host, and the
   control shell of a node: cleanup() of a running node, the fds of
   the shells, and services that outlive the script."""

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
from types import SimpleNamespace
from unittest import mock

import docker
from mininet.clean import cleanup
from mininet.link import TCLink
from mininet.net import Containernet, Mininet
from mininet.node import ( CPULimitedHost, Controller, Docker, Node, OVSBridge,
                           OVSSwitch, RemoteController )
from mininet.nodelib import LinuxBridge, LinuxRouter
from mininet.topo import LinearTopo
from mininet.util import errRun

IMAGE = 'containernet_example:debian13'


def hang( _signum, _frame ):
    "Stop a call that hangs"
    raise Exception( 'the call did not return within the time limit' )


class testNodes( unittest.TestCase ):
    "Test nodes and links"

    @staticmethod
    def tearDown():
        cleanup()

    def testBatchStartup( self ):
        "batchStartup() runs each queued command once and nothing else"
        sw = SimpleNamespace( commands=[ 'add-br x' ], batch=True, intfs={} )
        calls = []
        run = lambda cmd, **_kwargs: calls.append( cmd )
        OVSSwitch.batchStartup( [ sw ], run=run )
        self.assertEqual( calls, [ 'ovs-vsctl add-br x' ] )
        self.assertEqual( ( sw.commands, sw.batch ), ( [], False ) )
        del calls[ : ]
        OVSSwitch.batchStartup( [ sw ], run=run )
        self.assertEqual( calls, [] )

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
        finally:
            net.stop()
        self.assertEqual( prio, '0' )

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
            # The first packet can wait seconds for neighbor discovery: a
            # ping each second, until one reply or 5 seconds
            out6 = h1.cmd( 'ping -6 -c 1 -w 5 2001:db8:2::2' )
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
        # A reply through the router: one hop less
        self.assertIn( 'ttl=63', out6 )
        self.assertEqual( after, before )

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
           an interrupt before the &. On a host and a Docker host, and
           the shell runs the next command."""
        net = Containernet( controller=None )
        nodes = [ net.addHost( 'h1' ), net.addDocker( 'd1', dimage=IMAGE ) ]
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


if __name__ == '__main__':
    unittest.main()
