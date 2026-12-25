#!/usr/bin/env python3

"""
Test for scratchnet.py
"""

import errno
import os
import shutil
import socket
import subprocess
import sys
import unittest
from unittest import mock

import pytest
import pexpect

from mininet.clean import cleanup
from mininet.cgroup import cgroupLabs
from mininet.examples.scratchnet import scratchNet
from mininet.node import Node
from mininet.util import errFail, quietRun

class testScratchNet( unittest.TestCase ):

    opts = [ "1 packets transmitted, 1 received, 0% packet loss", pexpect.EOF ]

    def pingTest( self, name ):
        "Verify that no ping packets were dropped"
        p = pexpect.spawn( 'python -m %s' % name, encoding='utf-8' )
        index = p.expect( self.opts, timeout=120 )
        self.assertEqual( index, 0, p.before )
        self.assertEqual( p.wait(), 0 )

    def testPingKernel( self ):
        self.pingTest( 'mininet.examples.scratchnet' )

    def testReuse( self ):
        "A caller can run the example again without keeping the old nodes."
        before = set( Node.outToNode )
        for _ in range( 2 ):
            scratchNet()
            self.assertEqual( set( Node.outToNode ), before )
            self.assertNotIn( '', cgroupLabs() )

    def testControllerAddress( self ):
        "The controller answers on 127.0.0.1 and on no other address."
        codes = []

        def connect( *_args ):
            for ip in '127.0.0.1', '127.0.0.2':
                with socket.socket() as s:
                    s.settimeout( 5 )
                    codes.append( s.connect_ex( ( ip, 6633 ) ) )

        with mock.patch.object( Node, 'cmdPrint', connect ):
            scratchNet()
        self.assertEqual( codes, [ 0, errno.ECONNREFUSED ] )

    def testOccupiedBridge( self ):
        "An existing bridge with the example's name survives unchanged."
        errFail( 'ovs-vsctl add-br dp0' )
        self.addCleanup( quietRun, 'ovs-vsctl --if-exists del-br dp0' )
        query = 'ovs-vsctl get Bridge dp0 _uuid'
        before = errFail( query )[ 0 ]
        with self.assertRaisesRegex( RuntimeError, 'dp0' ):
            scratchNet()
        self.assertEqual( errFail( query )[ 0 ], before )

    def testCleanupRemovesBridge( self ):
        "mn -c removes the bridge dp0 of a scratchnet.py that did not end"
        # Without a controller, the example waits for ever after add-br
        code = ( 'from mininet.log import setLogLevel; '
                 'from mininet.examples.scratchnet import scratchNet; '
                 'setLogLevel( "info" ); scratchNet( cname="true" )' )
        p = pexpect.spawn( 'python', [ '-c', code ], encoding='utf-8' )
        try:
            p.expect( 'Waiting for switch' )
            p.terminate( force=True )
            cleanup()
            bridges = quietRun( 'ovs-vsctl list-br' ).split()
        finally:
            quietRun( 'ovs-vsctl --if-exists del-br dp0' )
        self.assertNotIn( 'dp0', bridges )

def testVerboseController( tmp_path ):
    "A controller can fill an undrained terminal before accepting the connection."
    controller = tmp_path / 'verbose'
    controller.write_text( '#!/bin/sh\nsleep .2\nhead -c 131072 /dev/zero >&2\n'
                           'exec ovs-testcontroller "$@"\n' )
    controller.chmod( 0o755 )
    code = ( 'from mininet.examples.scratchnet import scratchNet; '
             'from mininet.log import setLogLevel; setLogLevel("info"); '
             'scratchNet(cname=%r)' % str( controller ) )
    try:
        out = subprocess.check_output( [ sys.executable, '-c', code ], stderr=subprocess.STDOUT,
                                       timeout=20, text=True )
        assert '1 packets transmitted, 1 received, 0% packet loss' in out
    finally:
        cleanup()


def testScratchBridgeFailure( tmp_path, monkeypatch ):
    ovs = tmp_path / 'ovs-vsctl'
    ovs.write_text( '#!/bin/sh\ncase "$*" in *del-br*) echo refused >&2; exit 17;; esac\n'
                    'exec %s "$@"\n' % shutil.which( 'ovs-vsctl' ) )
    ovs.chmod( 0o755 )
    try:
        with monkeypatch.context() as env:
            env.setenv( 'PATH', str( tmp_path ) + ':' + os.environ[ 'PATH' ] )
            with pytest.raises( RuntimeError, match='refused' ):
                scratchNet()
    finally:
        cleanup()


if __name__ == '__main__':
    unittest.main()
