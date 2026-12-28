#!/usr/bin/env python3

"""Test helper functions of mininet.util and mininet.term that need no
   network."""

import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mininet.term import makeTerm
from mininet.util import fixLimits, ipAdd, mountCgroups, pmonitor, retry


class testCgroupCompatibility( unittest.TestCase ):

    def testMounted( self ):
        "The legacy helper remains importable for existing scripts."
        with self.assertWarns( DeprecationWarning ):
            mountCgroups()


class testRetry( unittest.TestCase ):
    "Test retry()"

    def testGiveUp( self ):
        "retry() raises an exception when each try fails"
        with self.assertRaises( Exception ):
            retry( 2, 0, lambda: False )

    def testLastTry( self ):
        "retry() accepts a success of the last try"
        calls = []

        def fn():
            calls.append( 1 )
            return len( calls ) == 3

        retry( 2, 0, fn )
        self.assertEqual( len( calls ), 3 )


class testLimits( unittest.TestCase ):
    "Test the limits and the CPU count of the machine"

    def testTCPBuffers( self ):
        "fixLimits() raises each field of the TCP buffer sizes and lowers none"
        for name in 'tcp_rmem', 'tcp_wmem':
            path = Path( '/proc/sys/net/ipv4', name )
            self.addCleanup( path.write_text, path.read_text() )
            for before, after in ( ( '4096 131072 6291456', '10240 131072 16777216' ),
                                   ( '20480 200000 33554432', '20480 200000 33554432' ) ):
                with self.subTest( name=name, before=before ):
                    path.write_text( before )
                    fixLimits()
                    self.assertEqual( path.read_text().split(), after.split() )

    def testRefusedLimit( self ):
        "fixLimits() names the limit that it cannot set"
        refused = PermissionError( errno.EPERM, 'refused', 'somelimit' )
        with patch( 'mininet.util.sysctlTestAndSet', side_effect=refused ), \
             self.assertLogs( 'mininet', level='WARNING' ) as logs:
            fixLimits()
        self.assertIn( "refused: 'somelimit'", logs.output[ 0 ] )

    def testNumCores( self ):
        "The model name of a kvm64 CPU also has the word processor"
        with tempfile.NamedTemporaryFile( 'w' ) as cpuinfo:
            for cpu in range( os.cpu_count() ):
                cpuinfo.write( 'processor\t: %d\n'
                               'model name\t: Common KVM processor\n\n' % cpu )
            cpuinfo.flush()
            out = subprocess.check_output(
                [ 'unshare', '-m', 'sh', '-c',
                  'mount --bind "$0" /proc/cpuinfo && exec "$1" -c "$2"',
                  cpuinfo.name, sys.executable,
                  'from mininet.util import numCores; print( numCores() )' ] )
        self.assertEqual( int( out ), os.cpu_count() )


class testIpAdd( unittest.TestCase ):
    "Test ipAdd()"

    def testBroadcast( self ):
        "The broadcast address of a subnet is not an address of a host"
        self.assertEqual( ipAdd( 6, 29, 0xc6120000 ), '198.18.0.6' )
        for i in 7, 8:
            with self.assertRaises( AssertionError ):
                ipAdd( i, 29, 0xc6120000 )
        # RFC 3021: a /31 has two hosts and no broadcast address
        self.assertEqual( ipAdd( 1, 31, 0xc6120000 ), '198.18.0.1' )


class testPmonitor( unittest.TestCase ):
    "Test pmonitor()"

    def testChunks( self ):
        "readline=False waits for the next output of a running process"
        popen = subprocess.Popen( [ 'sh', '-c', 'printf one; sleep 1; printf two' ],
                                  stdout=subprocess.PIPE )
        with popen:
            out = [ data for _, data in pmonitor( { 'h1': popen }, readline=False ) if data ]
        self.assertEqual( out, [ 'one', 'two' ] )


class testMakeTerm( unittest.TestCase ):
    "Test makeTerm()"

    def testUnknownType( self ):
        "makeTerm() gives no terminal for an unknown terminal type"
        node = SimpleNamespace( name='h1', inNamespace=True )
        self.assertEqual( makeTerm( node, term='noterm' ), [] )


if __name__ == '__main__':
    unittest.main()
