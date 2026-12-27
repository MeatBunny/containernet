#!/usr/bin/env python3

"""
Test for nat.py
"""

import unittest
import pexpect
from test_vmnet import outside

class testNAT( unittest.TestCase ):

    prompt = 'containernet>'

    def testNAT( self ):
        "Attempt to ping an IP outside of the lab and verify 0% packet loss"
        p = pexpect.spawn( 'python -m mininet.examples.nat', encoding='utf-8' )
        p.expect( self.prompt )
        with outside() as destIP:
            p.sendline( 'h1 ping -c 1 %s' % destIP )
            p.expect ( r'(\d+)% packet loss' )
            percent = int( p.match.group( 1 ) ) if p.match else -1
            p.expect( self.prompt )
        p.sendline( 'exit' )
        self.assertEqual( p.wait(), 0 )
        self.assertEqual( percent, 0 )

if __name__ == '__main__':
    unittest.main()
