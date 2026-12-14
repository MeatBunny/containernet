#!/usr/bin/env python3

"""Test the control of a running lab: the CLI command state."""

import io
import json
import logging
import os
import signal
import tempfile
import unittest

from mininet.clean import cleanup
from mininet.cli import CLI
from mininet.log import lg
from mininet.net import Containernet
from mininet.node import OVSBridge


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


if __name__ == '__main__':
    unittest.main()
