#!/usr/bin/env python3

"""
Test for treeping64.py
"""

import unittest
from unittest.mock import patch
import pexpect
import pytest
from mininet.examples import treeping64

class testTreePing64( unittest.TestCase ):

    def testFractionalLoss( self ):
        "One lost packet must remain visible in the summary."
        with patch.object( treeping64, 'TreeNet' ) as tree, patch.object( treeping64, 'info' ) as log:
            tree.return_value.run.return_value = 100 / 4032
            treeping64.treePing64()
        log.assert_any_call( 'Open vSwitch kernel: 0.0248016% packet loss\n' )

    @pytest.mark.slow
    def testTreePing64( self ):
        "Run the example and verify ping results"
        p = pexpect.spawn( 'python -m mininet.examples.treeping64',
                           encoding='utf-8' )
        p.expect_exact( '4032/4032 received', timeout=6000 )
        p.expect( 'Tree network ping results:' )
        count = 0
        while True:
            index = p.expect( [ r': (\S+)% packet loss', pexpect.EOF ] )
            if index == 0:
                percent = float( p.match.group( 1 ) )
                self.assertEqual( percent, 0 )
                count += 1
            else:
                break
        self.assertEqual( p.wait(), 0 )
        self.assertTrue( count > 0 )

if __name__ == '__main__':
    unittest.main()
