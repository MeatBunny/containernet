#!/usr/bin/env python3

"""
Test for mobility.py
"""

import subprocess
import sys
import unittest

class testMobility( unittest.TestCase ):

    def testMobility( self ):
        "Run the example and verify its 4 ping results"
        out = subprocess.check_output( [ sys.executable, '-m', 'mininet.examples.mobility' ],
                                       stderr=subprocess.STDOUT, text=True )
        self.assertEqual( out.count( ' 0% dropped' ), 4, out )

if __name__ == '__main__':
    unittest.main()
