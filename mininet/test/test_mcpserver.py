#!/usr/bin/env python3

"""Test the MCP server of detached labs, mn --mcp, with the client of the
   MCP SDK: the current protocol and the initialize handshake of the
   revisions up to 2025-11-25."""

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import unittest

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from mininet.clean import labs
from mininet.control import send, sockPath, unitName

SERVER = StdioServerParameters( command=sys.executable,
                                args=[ '-m', 'mininet.mn', '--mcp' ] )
TOOLS = [ 'lab_cmd', 'lab_list', 'lab_start', 'lab_state', 'lab_stop' ]


def timeout( _signum, _frame ):
    "Stop a test that hangs"
    raise Exception( 'the test did not end within 180 s' )


class testMcp( unittest.TestCase ):
    "The tools of mn --mcp"

    def setUp( self ):
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 180 )
        self.addCleanup( subprocess.call,
                         [ 'systemctl', 'stop', unitName( 'ab' ) ] )

    @staticmethod
    def tearDown():
        signal.alarm( 0 )

    async def session( self ):
        "Drive a detached lab through both kinds of client"
        async with Client( SERVER ) as new, \
                Client( SERVER, mode='legacy' ) as old:
            for client in new, old:
                names = sorted( t.name for t in
                                ( await client.list_tools() ).tools )
                self.assertEqual( names, TOOLS )

            async def call( client, tool, **args ):
                "The structured result of a tool"
                r = await client.call_tool( tool, args )
                self.assertFalse( r.is_error, r.content )
                return r.structured_content

            r = await call( new, 'lab_start', lab='ab',
                            args=[ '--topo', 'single,2' ] )
            self.assertEqual( r[ 'exit' ], 0, r[ 'output' ] )
            self.assertIn( 'The lab ab runs as', r[ 'output' ] )
            self.assertIn( 'ab', ( await call( old, 'lab_list' ) )[
                'result' ] )
            for client in new, old:
                for line, code in ( 'h1 true', 0 ), ( 'h1 false', 1 ), \
                                  ( 'h1 ping -c1 h2', 0 ):
                    r = await call( client, 'lab_cmd', lab='ab', line=line )
                    self.assertEqual( r[ 'exit' ], code, r[ 'output' ] )
            r = await call( new, 'lab_cmd', lab='ab', line='h1 echo hi' )
            self.assertEqual( ( r[ 'output' ], r[ 'exit' ] ),
                              send( 'ab', 'h1 echo hi' ) )
            r = await call( old, 'lab_cmd', lab='ab', line='h1 sleep 60',
                            timeout=2 )
            self.assertEqual( r[ 'exit' ], 124 )
            state = await call( new, 'lab_state', lab='ab' )
            self.assertEqual( ( state[ 'lab' ], sorted( state[ 'nodes' ] ) ),
                              ( 'ab', [ 'c0', 'h1', 'h2', 's1' ] ) )
            r = await new.call_tool( 'lab_state', { 'lab': 'zz' } )
            self.assertTrue( r.is_error )
            self.assertIn( 'no detached lab zz.', r.content[ 0 ].text )
            r = await call( old, 'lab_stop', lab='ab' )
            self.assertEqual( r[ 'exit' ], 0, r[ 'output' ] )
            self.assertNotIn( 'ab', ( await call( new, 'lab_list' ) )[
                'result' ] )

    def testTools( self ):
        """Both clients list the tools, start, drive and stop a lab, and get
           the replies of mn --cmd"""
        asyncio.run( self.session() )
        self.assertFalse( os.path.exists( sockPath( 'ab' ) ) )
        self.assertNotIn( 'ab', labs() )

    async def start( self, server ):
        "Start and stop a lab through a server"
        async with Client( server ) as client:
            r = await client.call_tool( 'lab_start', { 'lab': 'ab', 'args': [
                '--topo', 'single,2' ] } )
            self.assertEqual( r.structured_content[ 'exit' ], 0,
                              r.structured_content[ 'output' ] )
            r = await client.call_tool( 'lab_stop', { 'lab': 'ab' } )
            self.assertEqual( r.structured_content[ 'exit' ], 0 )

    def testWorkdir( self ):
        """lab_start uses the installed mininet, also in a directory with
           another package mininet"""
        tmp = tempfile.mkdtemp()
        self.addCleanup( subprocess.call, [ 'rm', '-rf', tmp ] )
        os.mkdir( tmp + '/mininet' )
        with open( tmp + '/mininet/__init__.py', 'w' ) as f:
            f.write( 'raise ImportError( "the mininet of the working '
                     'directory" )' )
        asyncio.run( self.start( StdioServerParameters(
            command=sys.executable, args=[ '-P', '-m', 'mininet.mn', '--mcp' ],
            cwd=tmp ) ) )


if __name__ == '__main__':
    unittest.main()
