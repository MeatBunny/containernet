#!/usr/bin/env python3

"""Test helper functions of mininet.util and mininet.term that need no
   network."""

import subprocess
import unittest
from types import SimpleNamespace

from mininet.term import makeTerm
from mininet.util import mountCgroups, pmonitor, retry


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
