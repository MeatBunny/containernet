#!/usr/bin/env python3

"""Test the control of a running lab: the CLI command state, and a lab
   that serves its CLI on its socket."""

import io
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from mininet.clean import cleanup, labs
from mininet.cli import CLI
from mininet.control import send, serve, sockPath
from mininet.log import lg
from mininet.net import Containernet
from mininet.node import OVSBridge

IMAGE = 'containernet_example:debian13'

# A lab of the hosts h1 and h2 on the switch s1 that serves its CLI.
# argv: the arguments of Containernet(), the log level, and Python lines
# that run before net.start()
LAB = r'''
import sys
from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.net import Containernet
from mininet.node import OVSBridge
setLogLevel( sys.argv[ 2 ] )
net = Containernet( controller=None, **eval( sys.argv[ 1 ] ) )
s1 = net.addSwitch( 's1', cls=OVSBridge )
for name in 'h1', 'h2':
    net.addLink( net.addHost( name ), s1 )
exec( sys.argv[ 3 ] )
net.start()
CLI( net )
net.stop()
print( 'stopped' )
'''


def timeout( _signum, _frame ):
    "Stop a test that hangs"
    raise Exception( 'the test did not end within 120 s' )


class testState( unittest.TestCase ):
    "The state of a lab as JSON"

    def setUp( self ):
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 120 )
        self.addCleanup( cleanup, None )

    @staticmethod
    def tearDown():
        signal.alarm( 0 )

    @staticmethod
    def cli( net, lines ):
        "Return the output of the CLI lines"
        out = io.StringIO()
        handler = logging.StreamHandler( out )
        handler.terminator = ''
        lg.addHandler( handler )
        try:
            with tempfile.NamedTemporaryFile( 'w', suffix='.cli' ) as script, \
                 open( os.devnull ) as stdin:
                script.write( lines )
                script.flush()
                # pytest replaces sys.stdin by an object without a file
                CLI( net, stdin=stdin, script=script.name )
        finally:
            lg.removeHandler( handler )
        return out.getvalue()

    def testState( self ):
        """state gives the nodes, their kinds, the live address and state
           of each interface, the links and the peers"""
        net = Containernet( controller=None, lab='ab' )
        self.addCleanup( net.stop )
        s1 = net.addSwitch( 's1', cls=OVSBridge )
        net.addLink( net.addHost( 'h1' ), s1 )
        net.addLink( net.addHost( 'h2' ), s1 )
        net.start()
        state = json.loads( self.cli( net, 'state\n' ) )
        self.assertEqual( ( state[ 'lab' ], sorted( state[ 'nodes' ] ) ),
                          ( 'ab', [ 'h1', 'h2', 's1' ] ) )
        h1, s1 = state[ 'nodes' ][ 'h1' ], state[ 'nodes' ][ 's1' ]
        self.assertEqual( ( h1[ 'kind' ], h1[ 'class' ], h1[ 'name' ] ),
                          ( 'host', 'Host', 'ab.h1' ) )
        self.assertEqual( ( s1[ 'kind' ], s1[ 'class' ] ),
                          ( 'switch', 'OVSBridge' ) )
        self.assertEqual( h1[ 'intfs' ], [ {
            'name': 'h1-eth0', 'mac': net[ 'h1' ].MAC(), 'ip': '10.0.0.1',
            'prefixLen': 8, 'up': True, 'peer': 'ab.s1-eth1' } ] )
        self.assertEqual( state[ 'links' ][ 0 ], {
            'node1': 'h1', 'intf1': 'h1-eth0',
            'node2': 's1', 'intf2': 'ab.s1-eth1' } )
        self.assertEqual( state[ 'externals' ], [] )
        self.cli( net, 'link h1 s1 down\n' )
        self.assertFalse( net.state()[ 'nodes' ][ 'h1' ][ 'intfs' ][ 0 ][ 'up' ] )


class testServe( unittest.TestCase ):
    "A lab that serves its CLI on its socket"

    def setUp( self ):
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 120 )
        self.addCleanup( cleanup, None )

    @staticmethod
    def tearDown():
        signal.alarm( 0 )

    def start( self, lab='ab', level='info', extra='', **env ):
        """Start a lab that serves, wait for its socket and return its
           process. Its output goes to self.log"""
        self.log = tempfile.TemporaryFile( 'w+' )
        self.addCleanup( self.log.close )
        p = subprocess.Popen(
            [ sys.executable, '-c', LAB, repr( { 'lab': lab } ), level,
              extra ], env=dict( os.environ, CONTAINERNET_SERVE='1', **env ),
            stdin=subprocess.DEVNULL, stdout=self.log,
            stderr=subprocess.STDOUT )
        self.addCleanup( self.end, p )
        for _ in range( 600 ):
            with socket.socket( socket.AF_UNIX ) as probe:
                if probe.connect_ex( sockPath( lab ) ) == 0:
                    return p
            if p.poll() is not None:
                break
            time.sleep( .1 )
        self.fail( 'the lab does not serve:\n' + self.output() )
        return None

    def output( self ):
        "Return the output of the lab process"
        self.log.seek( 0 )
        return self.log.read()

    @staticmethod
    def end( p ):
        "Stop the lab process"
        if p.poll() is None:
            p.terminate()
            try:
                p.wait( timeout=30 )
            except subprocess.TimeoutExpired:
                p.kill()
        p.wait()

    def stopped( self, p, lab='ab' ):
        "The lab process ends with 0 and leaves nothing of the lab"
        self.assertEqual( p.wait( timeout=60 ), 0, self.output() )
        self.assertIn( 'stopped', self.output() )
        self.assertFalse( os.path.exists( sockPath( lab ) ) )
        self.assertNotIn( lab, labs() )

    def testOutput( self ):
        "Each command gives its output alone and the exit code 0, else 1"
        self.start()
        self.assertEqual( send( 'ab', 'h1 echo hi' ), ( 'hi\n', 0 ) )
        self.assertEqual( send( 'ab', 'nodes' ),
                          ( 'available nodes are: \nh1 h2 s1\n', 0 ) )
        out, code = send( 'ab', 'net' )
        self.assertEqual( code, 0 )
        self.assertIn( 'h1 h1-eth0:ab.s1-eth1\n', out )
        out, code = send( 'ab', 'help' )
        self.assertEqual( code, 0 )
        self.assertIn( 'Documented commands', out )
        self.assertIn( 'containernet> h2 ping h3', out )
        out, code = send( 'ab', 'state' )
        self.assertEqual( ( json.loads( out )[ 'lab' ], code ), ( 'ab', 0 ) )
        self.assertEqual( send( 'ab', 'px print( 42 )' ), ( '42\n', 0 ) )
        self.assertEqual( send( 'ab', 'nosuchcommand' ),
                          ( '*** Unknown command: nosuchcommand\n', 1 ) )

    def testExitCodes( self ):
        """A node command and sh give their exit code, py and an unknown
           command 1 for an error"""
        self.start()
        for line, reply in (
                ( 'h1 true', ( '', 0 ) ), ( 'h1 false', ( '', 1 ) ),
                ( 'h1 echo hi; ', ( 'hi\n', 0 ) ),
                ( 'h1 sh -c "exit 7"', ( '', 7 ) ),
                ( 'h1 sleep 30 &', ( '', 0 ) ),
                ( 'nosuchcommand', ( '*** Unknown command: nosuchcommand\n',
                                     1 ) ),
                ( 'py 1+1', ( '2\n', 0 ) ),
                ( 'py 1/0', ( 'division by zero\n', 1 ) ),
                ( 'px 1/0', ( 'division by zero\n', 1 ) ),
                ( 'sh echo hi; exit 3', ( 'hi\n', 3 ) ) ):
            with self.subTest( line=line ):
                self.assertEqual( send( 'ab', line ), reply )
        out, code = send( 'ab', 'h1 nosuchprogram' )
        self.assertEqual( code, 127, out )
        # A syntax error ends the line before the mark
        out, code = send( 'ab', 'h1 echo )' )
        self.assertEqual( code, 2, out )
        self.assertEqual( send( 'ab', 'h1 echo ok' ), ( 'ok\n', 0 ) )

    def testEscapedSemicolon( self ):
        "The semicolon that ends find -exec belongs to the command"
        self.start()
        for line, reply in (
                ( 'h1 echo a\\;', ( 'a;\n', 0 ) ),
                ( 'h1 echo a\\; ;', ( 'a;\n', 0 ) ),
                ( 'h1 find /etc/hostname -exec echo {} \\;',
                  ( '/etc/hostname\n', 0 ) ) ):
            with self.subTest( line=line ):
                self.assertEqual( send( 'ab', line ), reply )

    def testDockerShells( self ):
        """The exit codes of a Docker host with bash, with dash and with
           BusyBox ash"""
        self.start( extra=(
            'for name, image, shell in ( ( "d1", %r, "bash" ),\n'
            '        ( "d2", %r, "sh" ), ( "d3", "alpine:latest", "sh" ) ):\n'
            '    net.addLink( net.addDocker( name, dimage=image, '
            'shell=shell ), s1 )\n' % ( IMAGE, IMAGE ) ) )
        for d in 'd1', 'd2', 'd3':
            for line, code in ( ( 'true', 0 ), ( 'false', 1 ),
                                ( 'sh -c "exit 7"', 7 ),
                                ( 'nosuchprogram', 127 ), ( 'echo )', 2 ),
                                ( 'sleep 30 &', 0 ) ):
                with self.subTest( host=d, line=line ):
                    out, got = send( 'ab', '%s %s' % ( d, line ) )
                    self.assertEqual( got, code, out )
            self.assertEqual( send( 'ab', d + ' echo hi' ), ( 'hi\n', 0 ) )

    def testInvalidTimeout( self ):
        "Rejected timeouts leave the lab available"
        self.start()
        for limit in ( float( 'inf' ), float( 'nan' ), 1e100, -11, 0 ):
            self.assertEqual( send( 'ab', 'nodes', limit )[ 1 ], 125 )
            with socket.socket( socket.AF_UNIX ) as sock:
                sock.connect( sockPath( 'ab' ) )
                req = json.dumps( { 'line': 'nodes', 'timeout': limit } )
                sock.sendall( req.encode() + b'\n' )
                with sock.makefile( 'rb' ) as reply:
                    reply.readline()
                    self.assertEqual( json.loads( reply.readline() )[ 'exit' ],
                                      125 )
            self.assertEqual( send( 'ab', 'nodes' )[ 1 ], 0 )

    def testTimeout( self ):
        """A line that does not end within its time limit is interrupted
           and gives 124, and the lab goes on"""
        self.start()
        for line in 'h1 sleep 60', 'py time.sleep( 60 )', 'sh sleep 60':
            with self.subTest( line=line ):
                start = time.monotonic()
                self.assertEqual( send( 'ab', line, timeout=2 )[ 1 ], 124 )
                self.assertLess( time.monotonic() - start, 6 )
                self.assertEqual( send( 'ab', 'h1 echo ok' ), ( 'ok\n', 0 ) )
        p = subprocess.run( [ 'mn', '--lab', 'ab', '--timeout', '2',
                              '--cmd', 'h1 sleep 60' ], timeout=30 )
        self.assertEqual( p.returncode, 124 )

    def testClientGone( self ):
        "The line of a client that left while it waited does not run"
        self.start()
        tmp = tempfile.mkdtemp()
        self.addCleanup( os.rmdir, tmp )
        busy = threading.Thread( target=send, args=( 'ab', 'h1 sleep 3' ) )
        busy.start()
        time.sleep( 1 )
        with socket.socket( socket.AF_UNIX ) as sock:
            sock.connect( sockPath( 'ab' ) )
            sock.sendall( json.dumps(
                { 'line': 'h1 touch %s/x' % tmp } ).encode() + b'\n' )
        busy.join( 10 )
        self.assertEqual( send( 'ab', 'h1 echo ok' ), ( 'ok\n', 0 ) )
        self.assertEqual( os.listdir( tmp ), [] )

    def testQuietScript( self ):
        "A script with the log level error still gives the output"
        self.start( level='error' )
        self.assertEqual( send( 'ab', 'nodes' ),
                          ( 'available nodes are: \nh1 h2 s1\n', 0 ) )

    def testBigOutput( self ):
        "A reply keeps the end of a long output, and the next line works"
        self.start()
        out, code = send( 'ab', 'h1 seq 1000000' )
        self.assertEqual( code, 0 )
        self.assertTrue( out.startswith( '*** ' ), out[ :100 ] )
        self.assertTrue( out.endswith( '\n999999\n1000000\n' ) )
        self.assertLess( len( out ), 2 * 2 ** 20 + 100 )
        self.assertEqual( send( 'ab', 'h1 echo ok' ), ( 'ok\n', 0 ) )

    def testExit( self ):
        "exit ends the CLI: the script stops the lab and ends"
        p = self.start()
        self.assertEqual( send( 'ab', 'exit' ), ( '', 0 ) )
        self.stopped( p )

    def testSigterm( self ):
        "SIGTERM while the lab waits and during a command stops the lab"
        p = self.start()
        p.terminate()
        self.stopped( p )
        p = self.start()
        replies = []
        client = threading.Thread(
            target=lambda: replies.append( send( 'ab', 'h1 sleep 61' ) ) )
        client.start()
        for _ in range( 100 ):
            if subprocess.run( [ 'pgrep', '-fx', 'sleep 61' ],
                               stdout=subprocess.DEVNULL ).returncode == 0:
                break
            time.sleep( .1 )
        p.terminate()
        self.stopped( p )
        client.join( 10 )
        self.assertEqual( replies,
                          [ ( 'the lab stopped before its reply\n', 125 ) ] )

    def testStaleSocket( self ):
        """A lab replaces the socket file of a lab that was killed, and a
           second server on a live socket is refused"""
        p = self.start()
        p.kill()
        p.wait()
        cleanup( 'ab' )
        self.assertTrue( os.path.exists( sockPath( 'ab' ) ) )
        self.start()
        self.assertEqual( send( 'ab', 'h1 echo hi' ), ( 'hi\n', 0 ) )
        with self.assertRaisesRegex( Exception, 'a lab serves on' ):
            serve( SimpleNamespace( mn=SimpleNamespace( lab='ab' ) ) )

    def testPyExit( self ):
        "py exit() ends the CLI as exit does: the script stops the lab"
        p = self.start()
        self.assertEqual( send( 'ab', 'py exit()' ), ( '', 0 ) )
        self.stopped( p )

    def testQueueTime( self ):
        """The time limit of a caller starts with its line, not while it
           waits for the line of another caller"""
        self.start()
        busy = threading.Thread( target=send, args=( 'ab', 'h1 sleep 16' ) )
        busy.start()
        time.sleep( 1 )
        self.assertEqual( send( 'ab', 'h1 sleep 2; echo done', timeout=5 ),
                          ( 'done\n', 0 ) )
        busy.join( 10 )

    def testHalfClose( self ):
        """A client that closes its side for sending after the request, as
           nc -N does, gets its reply"""
        self.start()
        with socket.socket( socket.AF_UNIX ) as sock:
            sock.settimeout( 30 )
            sock.connect( sockPath( 'ab' ) )
            sock.sendall( json.dumps( { 'line': 'h1 echo hi' } ).encode() +
                          b'\n' )
            sock.shutdown( socket.SHUT_WR )
            with sock.makefile( 'rb' ) as f:
                replies = [ json.loads( line ) for line in f ]
        self.assertEqual( replies[ -1: ], [
            { 'output': 'hi\n', 'exit': 0, 'timedOut': False } ] )

    def testShBackground( self ):
        "sh returns when its shell ends, also with a program in the background"
        self.start()
        self.addCleanup( subprocess.call, [ 'pkill', '-f', 'sleep 101' ] )
        start = time.monotonic()
        self.assertEqual( send( 'ab', 'sh sleep 101 &', timeout=10 ),
                          ( '', 0 ) )
        self.assertLess( time.monotonic() - start, 5 )

    def testShTimeoutChild( self ):
        "The foreground child cannot finish work after a timeout"
        with tempfile.TemporaryDirectory() as work:
            self.start()
            marker = work + '/done'
            line = 'sh ( sleep 2; touch %s ); echo done' % marker
            self.assertEqual( send( 'ab', line, timeout=1 )[ 1 ], 124 )
            time.sleep( 2 )
            self.assertFalse( os.path.exists( marker ) )

    def testShTimeoutOutput( self ):
        "sh keeps the output of a line that did not end in its time limit"
        self.start()
        self.addCleanup( subprocess.call, [ 'pkill', '-f', 'sleep 102' ] )
        self.assertEqual( send( 'ab', 'sh echo start; sleep 102', timeout=2 ),
                          ( 'start\n', 124 ) )

    def testQueuedAtStop( self ):
        "A caller that waits in the queue when the lab stops gets 125"
        p = self.start()
        replies = []

        def call( line ):
            "Send a line, note the reply"
            replies.append( send( 'ab', line ) )
        busy = threading.Thread( target=call, args=( 'h1 sleep 63', ) )
        busy.start()
        for _ in range( 100 ):
            if subprocess.run( [ 'pgrep', '-fx', 'sleep 63' ],
                               stdout=subprocess.DEVNULL ).returncode == 0:
                break
            time.sleep( .1 )
        queued = threading.Thread( target=call, args=( 'h1 echo hi', ) )
        queued.start()
        time.sleep( 1 )
        p.terminate()
        self.stopped( p )
        busy.join( 10 )
        queued.join( 10 )
        self.assertEqual( replies, [
            ( 'the lab stopped before its reply\n', 125 ) ] * 2 )

    def testNoLab( self ):
        "A line for a lab that does not serve gives 125 and the labs that do"
        self.start()
        self.assertEqual( send( 'zz', 'nodes' ),
                          ( 'no detached lab zz. Detached labs: ab\n', 125 ) )


if __name__ == '__main__':
    unittest.main()
