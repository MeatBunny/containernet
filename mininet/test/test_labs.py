#!/usr/bin/env python3

"""Test labs with an id: several labs with the same node names run on one
   machine, and no lab changes a part of another one."""

import signal
import subprocess
import unittest

from mininet.clean import cleanup
from mininet.net import Containernet
from mininet.node import OVSBridge
from mininet.util import LabInUse, labGroup


def timeout( _signum, _frame ):
    "Stop a test that hangs"
    raise Exception( 'the test did not end within 120 s' )


def pgrep( pattern ):
    "Return the PIDs of the processes whose command line matches pattern"
    return subprocess.run( [ 'pgrep', '-f', pattern ], check=False,
                           stdout=subprocess.PIPE,
                           universal_newlines=True ).stdout.split()


class testLabs( unittest.TestCase ):
    "Labs with an id"

    def setUp( self ):
        signal.signal( signal.SIGALRM, timeout )
        signal.alarm( 120 )

    @staticmethod
    def tearDown():
        signal.alarm( 0 )
        cleanup()

    def lab( self, lab, switch=OVSBridge, **params ):
        "A started lab of two hosts h1 and h2 on the switch s1"
        net = Containernet( controller=None, lab=lab, **params )
        self.addCleanup( net.stop )
        s1 = net.addSwitch( 's1', cls=switch )
        for h in 'h1', 'h2':
            net.addLink( net.addHost( h ), s1 )
        net.start()
        return net

    def testShellTag( self ):
        "The node shells of the lab ab have the tag mininet:ab.<name>"
        net = self.lab( 'ab' )
        h1 = net[ 'h1' ]
        self.assertEqual( ( h1.lab, h1.labName ), ( 'ab', 'ab.h1' ) )
        self.assertEqual(
            pgrep( r'^bash --norc --noediting -is mininet:ab\.h1$' ),
            [ str( h1.pid ) ] )

    def testLabInUse( self ):
        """A second lab with the id of a running lab raises LabInUse, the
           first lab still pings, and the id is free after its stop"""
        net = self.lab( 'ab' )
        with self.assertRaises( LabInUse ):
            Containernet( controller=None, lab='ab' )
        self.assertEqual( net.pingAll(), 0 )
        net.stop()
        Containernet( controller=None, lab='ab' ).stop()

    def testIds( self ):
        """Two characters of a-z and 0-9 are an id, except io. Each other
           value raises"""
        for lab in '12', 'a1', '1a', 'zz':
            Containernet( controller=None, lab=lab ).stop()
        for lab in 'a', 'abc', 'AB', 'a.', 'a\n', 'io', ' ab':
            with self.assertRaisesRegex( Exception, 'lab id' ):
                Containernet( controller=None, lab=lab )
        self.assertEqual( labGroup( 'ab' ), 1668178274 )
        self.assertEqual( labGroup( '' ), 0 )


if __name__ == '__main__':
    unittest.main()
