#!/usr/bin/env python3

"""Test hosts with privatePids=True: their own PID, UTS and IPC
   namespaces. The host sees only its own processes and IPC objects, has
   its name as host name, and its stop ends each of its processes, also
   a detached daemon."""

import os
import signal
import socket
import subprocess
import time
import unittest

import pexpect

from mininet.clean import cleanup
from mininet.net import Mininet
from mininet.node import CPULimitedHost
from mininet.term import tunnelX11

# The inode: readlink of coreutils 9.12 quotes on the terminal of cmd() only
PIDNS = 'stat -L -c %i /proc/self/ns/pid'


def running( tag ):
    "The PIDs of the machine whose command line has tag"
    return subprocess.run( [ 'pgrep', '-f', tag ], stdout=subprocess.PIPE,
                           universal_newlines=True ).stdout.split()


class testPrivatePids( unittest.TestCase ):
    "Hosts with their own PID, UTS and IPC namespaces"

    @staticmethod
    def tearDown():
        cleanup()

    def net( self, n=1, **params ):
        "A started network of n hosts with privatePids, linked in a row"
        net = Mininet( controller=None )
        hosts = [ net.addHost( 'h%d' % ( i + 1 ), privatePids=True,
                               **params ) for i in range( n ) ]
        for h1, h2 in zip( hosts, hosts[ 1: ] ):
            net.addLink( h1, h2 )
        net.start()
        self.addCleanup( net.stop )
        return net, hosts

    def assertPrivatePids( self, host ):
        "host has its own host name and PID namespace"
        self.assertEqual( host.cmd( 'hostname' ).strip(), host.name )
        self.assertNotEqual( host.cmd( PIDNS ).strip(),
                             str( os.stat( '/proc/self/ns/pid' ).st_ino ) )

    def assertProcessList( self, host ):
        "ps in the host shows only the shell as PID 1 and ps itself"
        # In a pipeline ps can see the forked shell before it execs sort.
        out = host.cmd( 'ps -e -o pid=,comm=' )
        procs = sorted( line.split() for line in out.splitlines() )
        self.assertEqual( procs[ 0 ], [ '1', 'bash' ], out )
        self.assertEqual( sorted( p[ 1 ] for p in procs ), [ 'bash', 'ps' ],
                          out )

    def testProcessList( self ):
        "The private host shell is PID 1 inside its own namespace"
        _net, ( h1, ) = self.net()
        self.assertProcessList( h1 )
        # Node.pid is the shell as the machine sees it
        with open( '/proc/%d/cmdline' % h1.pid ) as f:
            self.assertIn( 'mininet:h1', f.read() )

    def testHostName( self ):
        "The host name is the node name, the machine keeps its own"
        before = socket.gethostname()
        net, ( h1, h2 ) = self.net( 2 )
        self.assertEqual( h1.cmd( 'hostname' ).strip(), 'h1' )
        self.assertEqual( h2.cmd( 'hostname' ).strip(), 'h2' )
        self.assertEqual( socket.gethostname(), before )
        net.stop()
        self.assertEqual( socket.gethostname(), before )

    def testCleanupBeforeStop( self ):
        "After external cleanup, link deletion must not restart a host."
        net, hosts = self.net( 2 )
        cleanup()
        net.stop()
        for host in hosts:
            self.assertIsNone( host.shell )
            self.assertFalse( host.intfs )
            self.assertFalse( os.path.exists( host.cgroupPath ) )

    def testDaemonEnds( self ):
        "A detached daemon ends with its host in either PID mode."
        for private, tag in ( ( True, 'sleep 4711' ), ( False, 'sleep 4712' ) ):
            net = Mininet( controller=None )
            h1 = net.addHost( 'h1', privatePids=private )
            net.start()
            try:
                # A double fork and a new session: the shell has no job
                h1.cmd( '( setsid %s < /dev/null > /dev/null 2>&1 & )' % tag )
                started = running( tag )
            finally:
                net.stop()
            left = running( tag )
            self.assertTrue( started, tag )
            self.assertFalse( left, tag )

    def testPopenPexec( self ):
        """popen() and pexec() run in the namespaces of the host. A signal
           and a timeout reach the command."""
        _net, ( h1, ) = self.net()
        self.assertPrivatePids( h1 )
        out, _err, code = h1.pexec( 'hostname' )
        self.assertEqual( ( out.strip(), code ), ( 'h1', 0 ) )
        out, _err, _code = h1.pexec( PIDNS )
        self.assertEqual( out.strip(), h1.cmd( PIDNS ).strip() )
        self.assertEqual( h1.pexec( 'false' )[ 2 ], 1 )
        p = h1.popen( 'sleep 4713' )
        for _ in range( 50 ):
            if 'sleep' in h1.cmd( 'ps -e -o comm=' ):
                break
            time.sleep( .1 )
        self.assertIn( 'sleep', h1.cmd( 'ps -e -o comm=' ) )
        p.terminate()
        self.assertEqual( p.wait( timeout=10 ), -15 )
        self.assertFalse( running( 'sleep 4713' ) )
        with self.assertRaises( subprocess.TimeoutExpired ):
            h1.pexec( 'sleep 4714', timeout=1 )
        time.sleep( .5 )
        self.assertFalse( running( 'sleep 4714' ) )

    def testCredentialChange( self ):
        "Changing group clears the kernel's parent-death signal."
        _net, ( h1, ) = self.net()
        cmd = [ 'setpriv', '--regid=65534', '--clear-groups', 'sh', '-c',
                'echo ready; exec sleep 4716' ]
        with h1.popen( 'sleep 4717' ) as sibling:
            try:
                with h1.popen( cmd ) as proc:
                    self.assertEqual( proc.stdout.readline(), b'ready\n' )
                    proc.kill()
                    proc.wait( timeout=3 )
                with self.assertRaises( subprocess.TimeoutExpired ):
                    h1.pexec( cmd, timeout=1 )
                self.assertFalse( running( '^sleep 4716$' ) )
                self.assertIsNone( sibling.poll() )
            finally:
                sibling.kill()

    def testTerminalSignals( self ):
        """One Ctrl-C and one Ctrl-\\ in the terminal of mnexec -a reach
           the command in the host once each. The terminal signals the
           waiting mnexec and the command, which are in one process group:
           mnexec must not pass the signal on a second time."""
        _net, ( h1, ) = self.net()
        prog = ( 'import signal, sys, time\n'
                 'n = { signal.SIGINT: 0, signal.SIGQUIT: 0 }\n'
                 'def count( sig, _frame ): n[ sig ] += 1\n'
                 'for sig in n: signal.signal( sig, count )\n'
                 'print( "ready", flush=True )\n'
                 'sys.stdin.readline()\n'
                 'time.sleep( 1 )\n'
                 'print( "INT %d QUIT %d" % ( n[ signal.SIGINT ],'
                 ' n[ signal.SIGQUIT ] ), flush=True )\n' )
        child = pexpect.spawn( 'mnexec', [ '-a', str( h1.pid ), 'python3',
                                           '-c', prog ], timeout=20 )
        try:
            child.expect( 'ready' )
            child.sendintr()
            child.sendcontrol( '\\' )
            time.sleep( 1 )
            child.sendline( '' )
            child.expect( r'INT (\d+) QUIT (\d+)' )
            counts = child.match.group( 1, 2 )
        finally:
            child.close( force=True )
        self.assertEqual( counts, ( b'1', b'1' ) )

    def testIgnoredSignal( self ):
        """A signal that the caller of mnexec -a ignores, as nohup does
           with SIGHUP, stays ignored: a SIGHUP of the waiting mnexec does
           not end the command in the host"""
        _net, ( h1, ) = self.net()
        p = subprocess.Popen( [ 'nohup', 'mnexec', '-a', str( h1.pid ),
                                'sleep', '4715' ],
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL )
        try:
            for _ in range( 50 ):
                if running( '^sleep 4715$' ):
                    break
                time.sleep( .1 )
            self.assertTrue( running( '^sleep 4715$' ) )
            p.send_signal( signal.SIGHUP )
            time.sleep( 1 )
            self.assertIsNone( p.poll() )
            self.assertTrue( running( '^sleep 4715$' ) )
        finally:
            # SIGTERM is not ignored: it ends the command
            p.terminate()
            p.wait( timeout=10 )
        self.assertFalse( running( '^sleep 4715$' ) )

    def testShellAndPing( self ):
        "cmd(), sendCmd(), waitOutput(), sendInt() and a ping work"
        net, ( h1, h2 ) = self.net( 2 )
        self.assertPrivatePids( h1 )
        self.assertPrivatePids( h2 )
        self.assertEqual( h1.cmd( 'echo hello' ).strip(), 'hello' )
        h1.sendCmd( 'echo hi; sleep 1; echo there' )
        self.assertEqual( h1.waitOutput().split(), [ 'hi', 'there' ] )
        start = time.time()
        h1.sendCmd( 'sleep 30' )
        time.sleep( .5 )
        h1.sendInt()
        h1.waitOutput()
        self.assertLess( time.time() - start, 10 )
        # lastPid is the PID in the host
        h1.sendCmd( 'sleep 30 &' )
        h1.waitOutput()
        self.assertEqual( h1.cmd( 'ps -o comm= -p %d' % h1.lastPid ).strip(),
                          'sleep' )
        self.assertEqual( net.ping( [ h1, h2 ] ), 0.0 )

    def testCPULimitedHost( self ):
        "A CPULimitedHost with privatePids runs in its cgroup"
        net, ( h1, ) = self.net( cls=CPULimitedHost, cpu=.2 )
        self.assertPrivatePids( h1 )
        path = h1.cgroupPath
        group = '0::' + path.removeprefix( '/sys/fs/cgroup' )
        self.assertEqual( h1.cmd( 'cat /proc/1/cgroup' ).strip(), group )
        out, _err, _code = h1.pexec( 'cat /proc/self/cgroup' )
        self.assertEqual( out.strip(), group )
        self.assertProcessList( h1 )
        net.stop()
        self.assertFalse( os.path.exists( path ) )

    def testIpc( self ):
        """System V objects and POSIX message queues of a host with
           privatePids are its own: the machine and a second host do
           not see them, popen() and pexec() do, and they end with the
           host"""
        def sizes( out ):
            "The sizes of the shared memory segments of ipcs -m"
            return { int( line.split()[ 4 ] ) for line in out.splitlines()
                     if line.startswith( '0x' ) }

        def machine():
            return sizes( subprocess.run( [ 'ipcs', '-m' ], stdout=subprocess.PIPE,
                                          universal_newlines=True ).stdout )
        mq = os.path.isdir( '/dev/mqueue' )
        subprocess.run( [ 'ipcmk', '-M', '54321' ], stdout=subprocess.PIPE )
        if mq:
            open( '/dev/mqueue/cnetmachine', 'w' ).close()
        try:
            net, ( h1, h2 ) = self.net( 2 )
            self.assertPrivatePids( h1 )
            h1.cmd( 'ipcmk -M 12345' )
            ns = os.readlink( '/proc/%d/ns/ipc' % h1.pid )
            self.assertEqual( sizes( h1.cmd( 'ipcs -m' ) ), { 12345 } )
            self.assertEqual( sizes( h2.cmd( 'ipcs -m' ) ), set() )
            self.assertEqual( sizes( h1.pexec( 'ipcs -m' )[ 0 ] ), { 12345 } )
            out, _err = h1.popen( 'ipcs -m' ).communicate()
            self.assertEqual( sizes( out.decode() ), { 12345 } )
            self.assertIn( 54321, machine() )
            self.assertNotIn( 12345, machine() )
            if mq:
                h1.cmd( 'touch /dev/mqueue/cnethost' )
                self.assertEqual( h1.cmd( 'ls /dev/mqueue' ).split(),
                                  [ 'cnethost' ] )
                self.assertEqual( h2.cmd( 'ls /dev/mqueue' ).split(), [] )
                self.assertFalse( os.path.exists( '/dev/mqueue/cnethost' ) )
            net.stop()
            # The namespace and its objects are gone with the host
            self.assertFalse( any( os.readlink( '/proc/%s/ns/ipc' % p ) == ns
                                   for p in os.listdir( '/proc' )
                                   if p.isdigit() and os.path.exists(
                                       '/proc/%s/ns/ipc' % p ) ) )
            self.assertNotIn( 12345, machine() )
        finally:
            # Also what a host without its own namespace left
            out = subprocess.run( [ 'ipcs', '-m' ], stdout=subprocess.PIPE,
                                  universal_newlines=True ).stdout
            for line in out.splitlines():
                fields = line.split()
                if line.startswith( '0x' ) and fields[ 4 ] in ( '12345',
                                                                '54321' ):
                    subprocess.run( [ 'ipcrm', '-m', fields[ 1 ] ] )
            for name in 'cnetmachine', 'cnethost':
                if os.path.exists( '/dev/mqueue/' + name ):
                    os.unlink( '/dev/mqueue/' + name )

    def testX11Tunnel( self ):
        "The X11 tunnel of an xterm connects to the display of the machine"
        _net, ( h1, ) = self.net()
        self.assertPrivatePids( h1 )
        server = socket.socket()
        server.setsockopt( socket.SOL_SOCKET, socket.SO_REUSEADDR, 1 )
        server.bind( ( '127.0.0.1', 6077 ) )
        server.listen()
        server.settimeout( 20 )
        display, tunnel = tunnelX11( h1, display='localhost:77' )
        try:
            self.assertEqual( display, 'localhost:77' )
            h1.cmd( 'for i in $(seq 50); do echo x11 | '
                    'socat -u - TCP:localhost:6077 && break; sleep .2; done' )
            conn, _addr = server.accept()
            conn.settimeout( 10 )
            self.assertEqual( conn.recv( 10 ), b'x11\n' )
            conn.close()
        finally:
            server.close()
            tunnel.kill()
            tunnel.wait()


if __name__ == '__main__':
    unittest.main()
