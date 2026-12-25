#!/usr/bin/env python3

"""Test monitor() of the nodes and of the network on a lab with a process
   host and a Docker host."""

import signal
import time
import unittest

from mininet.clean import cleanup
from mininet.net import Containernet
from mininet.node import OVSBridge


def timeout( _signum, _frame ):
    "Stop a test that hangs"
    raise Exception( 'monitor() did not return within 30 s' )


class testMonitor( unittest.TestCase ):
    "Test Node.monitor() and Mininet.monitor()"

    @staticmethod
    def tearDown():
        signal.alarm( 0 )
        cleanup()

    @staticmethod
    def lab():
        "Start h1 and d1 on the bridge s1, then allow 30 s"
        net = Containernet( switch=OVSBridge, controller=None )
        h1 = net.addHost( 'h1' )
        d1 = net.addDocker( 'd1', dimage='containernet_example:debian13' )
        s1 = net.addSwitch( 's1' )
        net.addLink( h1, s1 )
        net.addLink( d1, s1 )
        net.start()
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 30 )
        return net

    def testNodeIdle( self ):
        "Node.monitor() with a timeout returns on an idle host"
        net = self.lab()
        results = []
        for host in net.hosts:
            start = time.time()
            data = host.monitor( timeoutms=500 )
            results.append( ( host.name, data, time.time() - start < 5 ) )
        signal.alarm( 0 )
        net.stop()
        self.assertEqual( results, [ ( 'h1', '', True ),
                                     ( 'd1', '', True ) ] )

    def testIdle( self ):
        "Mininet.monitor() with a timeout returns on an idle lab"
        net = self.lab()
        start = time.time()
        result = next( net.monitor( timeoutms=500 ) )
        elapsed = time.time() - start
        signal.alarm( 0 )
        net.stop()
        self.assertEqual( result, ( None, None ) )
        self.assertLess( elapsed, 5 )

    def testShellEnds( self ):
        """Mininet.monitor() yields the rest of the output of a Docker
           host whose shell ends, also without a newline. Then the host
           leaves: the iterator ends when no host is left, and the idle
           h1 gives None, None. No loop turns without a pause."""
        net = self.lab()
        d1 = net.hosts[ 1 ]
        d1.sendCmd( 'echo hello; printf rest; kill -9 $$' )
        start, cpu = time.time(), time.process_time()
        lines = list( net.monitor( hosts=[ d1 ] ) )
        idle = next( net.monitor( timeoutms=500 ) )
        elapsed = time.time() - start
        cpu = time.process_time() - cpu
        signal.alarm( 0 )
        # The next command gets a new shell
        echo = d1.cmd( 'echo hi' )
        net.stop()
        self.assertEqual( lines, [ ( d1, 'hello\r' ), ( d1, 'rest' ) ] )
        self.assertEqual( idle, ( None, None ) )
        self.assertLess( elapsed, 5 )
        self.assertLess( cpu, 1 )
        self.assertEqual( echo, 'hi\r\n' )

    def testProcessShellEnds( self ):
        "The pty of a process host ends with an error, and the rest comes too"
        net = self.lab()
        h1 = net.hosts[ 0 ]
        h1.sendCmd( 'echo hello; printf rest; kill -9 $$' )
        try:
            lines = list( net.monitor( hosts=[ h1 ] ) )
            # Its output ends a moment before its process does
            h1.shell.wait()
        finally:
            signal.alarm( 0 )
            net.stop()
        self.assertEqual( lines, [ ( h1, 'hello\r' ), ( h1, 'rest' ) ] )

    def testBufferedLines( self ):
        "Two complete lines from one write need no further input."
        net = self.lab()
        try:
            h1 = net.hosts[ 0 ]
            h1.cmd( "( sleep .2; printf 'one\\ntwo\\n' ) &" )
            lines = net.monitor( [ h1 ], timeoutms=2000 )
            self.assertEqual( next( lines ), ( h1, 'one\r' ) )
            self.assertEqual( next( lines ), ( h1, 'two\r' ) )
            self.assertEqual( h1.cmd( 'echo ok' ), 'ok\r\n' )
        finally:
            net.stop()

    def testSplitLine( self ):
        "Mininet.monitor() yields a line that comes in two reads once"
        net = self.lab()
        h1 = net.hosts[ 0 ]
        h1.cmd( '( sleep 1; printf ab; sleep 1; echo c ) &' )
        result = next( net.monitor( hosts=[ h1 ] ) )
        signal.alarm( 0 )
        net.stop()
        self.assertEqual( result, ( h1, 'abc\r' ) )


if __name__ == '__main__':
    unittest.main()
