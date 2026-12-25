#!/usr/bin/env python3

"""
Test for linearbandwidth.py
"""

import unittest
import pexpect
import pytest

class testLinearBandwidth( unittest.TestCase ):

    @pytest.mark.slow
    def testLinearBandwidth( self ):
        "Verify that bandwidth is monotonically decreasing as # of hops increases"
        # The example sets TCP Reno in its hosts only
        with open( '/proc/sys/net/ipv4/tcp_congestion_control' ) as f:
            before = f.read()
        p = pexpect.spawn( 'python -m mininet.examples.linearbandwidth',
                           encoding='utf-8' )
        seen = []
        opts = [ r'(\d+)\s+([\d\.]+) (.bits)',
                 pexpect.EOF ]
        while True:
            index = p.expect( opts, timeout=600 )
            if index == 0:
                n = int( p.match.group( 1 ) )
                seen.append( n )
                bw = float( p.match.group( 2 ) )
                unit = p.match.group( 3 )
                if unit[ 0 ] == 'K':
                    bw *= 10 ** 3
                elif unit[ 0 ] == 'M':
                    bw *= 10 ** 6
                elif unit[ 0 ] == 'G':
                    bw *= 10 ** 9
                # check that we have a previous result to compare to
                if n != 1:
                    info = ( 'bw: %.2e bits/s across %d switches, '
                             'previous: %.2e bits/s across %d switches' %
                             ( bw, n, previous_bw, previous_n ) )
                    self.assertTrue( bw < previous_bw, info )
                previous_bw, previous_n = bw, n
            else:
                break

        # An iperf() without a server report prints no matching line
        self.assertEqual( seen, [ 1, 2, 3, 4 ] )
        self.assertEqual( p.wait(), 0 )
        with open( '/proc/sys/net/ipv4/tcp_congestion_control' ) as f:
            self.assertEqual( f.read(), before )

if __name__ == '__main__':
    unittest.main()
