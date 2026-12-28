#!/usr/bin/env python3
"""Ownership and recovery of delegated cgroup v2 subtrees."""

import os
from pathlib import Path
import signal
import subprocess
import sys
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from mininet import cgroup
from mininet.clean import cleanup, shells
from mininet.node import Host, Switch


class testCgroup( unittest.TestCase ):
    "Exercise the real delegated hierarchy without creating a network."

    def leaf( self, name, owner=None, lab='' ):
        path = Path( cgroup.createGroup( lab, name, owner ) )
        self.addCleanup( cgroup.removeGroup, path )
        return path

    def testDelegation( self ):
        "Only siblings share a delegation. The caller stays in its own group."
        before = Path( '/proc/self/cgroup' ).read_text()
        owner = object()
        first = self.leaf( 'h1', owner )
        sibling = self.leaf( 'h2', owner )
        other = self.leaf( 'h1', object() )
        self.assertEqual( first.parent, sibling.parent )
        self.assertNotEqual( first.parent, other.parent )
        self.assertEqual( Path( '/proc/self/cgroup' ).read_text(), before )
        for directory in first.parent, first.parent.parent:
            self.assertEqual( ( directory / 'cgroup.procs' ).read_text(), '' )
            self.assertFalse( ( directory / 'cgroup.subtree_control' ).read_text().strip() )
        cgroup.enableController( first, 'cpu' )
        self.assertEqual( ( sibling / 'cpu.max' ).read_text().split()[ 0 ], 'max' )
        self.assertFalse( ( other / 'cpu.max' ).exists() )
        self.assertFalse( ( first / 'cpuset.cpus' ).exists() )
        cgroup.removeGroup( first )
        self.assertTrue( sibling.exists() )
        cgroup.removeGroup( sibling )
        self.assertFalse( first.parent.exists() )
        self.assertTrue( other.exists() )

    def testInvalid( self ):
        for name in '', '.', '..', '../h1', 'h1/', 'h1/h2', '/h1', 'h1\n', 'h1;':
            with self.assertRaises( ValueError ):
                cgroup.createGroup( '', name )
        with patch( 'mininet.cgroup.subprocess.check_output', return_value=b'no' ):
            with self.assertRaisesRegex( RuntimeError, 'Delegate=yes' ):
                self.leaf( 'h1' )

    def testUnmanagedRoot( self ):
        "A direct installation can run at the real root without a manager."
        with patch( 'os.path.isdir', return_value=False ), \
             patch.object( cgroup, '_group', return_value=cgroup.ROOT ) as here, \
             patch.object( subprocess, 'Popen', side_effect=AssertionError ):
            self.assertEqual( cgroup._delegate( '', 'abc' ), ( cgroup.ROOT, None ) )
            here.return_value = cgroup.ROOT / 'other'
            with self.assertRaisesRegex( RuntimeError, 'root' ):
                cgroup._delegate( '', 'abc' )

    def testManagedService( self ):
        "The administrator's slice contains both the manager and workloads."
        cpu = max( os.sched_getaffinity( 0 ) )
        code = """
import os, sys
from mininet import cgroup
from mininet.net import Mininet
from pathlib import Path
net = Mininet( lab='cg', autoPinCpus=True, controller=None )
try:
    host = net.addHost( 'h1' )
    assert os.sched_getaffinity( host.pid ) == { int( sys.argv[1] ) }
    assert host.cmd( 'grep Cpus_allowed_list /proc/self/status' ).split()[-1] == sys.argv[1]
    unit = cgroup._group().parent
    assert unit.name == 'containernet-lab-cg.service'
    assert Path( host.cgroupPath ).parent.parent == unit
    assert 'cg' in cgroup.cgroupLabs()
    cgroup.cleanupLab( 'cg' )
    assert not Path( host.cgroupPath ).exists()
finally:
    net.stop()
"""
        # SELinux denies systemd the file of pytest for the output, and a
        # program in a home directory without env.
        proc = subprocess.run( [ 'systemd-run', '--quiet', '--collect', '--pipe',
                                 '--wait', '--unit=containernet-lab-cg',
                                 '--slice=labtest.slice', '-p', 'Delegate=yes',
                                 '-p', 'DelegateSubgroup=manager',
                                 '-p', 'AllowedCPUs=%d' % cpu, '/usr/bin/env',
                                 sys.executable, '-c', code, str( cpu ) ],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, timeout=30, check=False )
        self.assertEqual( proc.returncode, 0, proc.stdout )

    def testMisconfiguredService( self ):
        "Never escape a lab unit through a fresh foreground scope."
        service = cgroup.ROOT / 'labtest.slice' / 'containernet-lab-cg.service'
        with patch.object( cgroup, '_group' ) as here, \
             patch.object( subprocess, 'Popen', side_effect=AssertionError ):
            for path, lab in ( service, 'cg' ), ( service / 'manager', 'cx' ):
                here.return_value = path
                with self.assertRaisesRegex( RuntimeError, 'containernet-lab-cg' ):
                    cgroup._delegate( lab, 'abc' )

    def testShellCleanup( self ):
        "Only exempt shells need a tree walk and escalation by process handle."
        from mininet import clean
        host = Host( 'h1', lab='cg' )
        self.addCleanup( host.terminate )
        switch = Switch( 's1', lab='cg' )
        self.addCleanup( switch.terminate )
        for node in host, switch:
            node.cmd( 'sleep 1937 &' )
        with subprocess.Popen( [ 'sleep', '1937' ] ) as foreign:
            try:
                with patch.object( clean, 'pgrep', wraps=clean.pgrep ) as children, \
                     patch.object( signal, 'pidfd_send_signal',
                                   wraps=signal.pidfd_send_signal ) as send:
                    cleanup( 'cg' )
                self.assertIsNone( foreign.poll() )
            finally:
                foreign.kill()
        self.assertIsNotNone( host.shell.poll() )
        self.assertIsNotNone( switch.shell.poll() )
        walked = { pid for call in children.call_args_list
                   for pid in call.args[ 1 ].split( ',' ) }
        self.assertIn( str( switch.pid ), walked )
        self.assertNotIn( str( host.pid ), walked )
        self.assertNotIn( str( host.lastPid ), walked )
        self.assertIn( signal.SIGKILL, [ call.args[ 1 ] for call in send.call_args_list ] )

    def testAttachments( self ):
        "Cleaning the lab ends both util/m and the command it started."
        for cls, name in ( Host, 'h1' ), ( Switch, 's1' ):
            with self.subTest( name=name ):
                node = cls( name, lab='cg' )
                self.addCleanup( node.terminate )
                cmd = [ 'util/m', 'cg.' + name, 'sh', '-c', 'echo $$; exec sleep 30' ]
                with subprocess.Popen( cmd, stdout=subprocess.PIPE, text=True ) as proc:
                    pid = int( proc.stdout.readline() )
                    cleanup( 'cg' )
                    proc.wait( timeout=3 )
                    self.assertFalse( Path( '/proc/%s' % pid ).exists() )

    def testReplaced( self ):
        "A directory at the right path without the marker is not ours."
        owner = object()
        leaf = self.leaf( 'h1', owner, 'cg' )
        leaf.rmdir()
        leaf.mkdir()
        self.addCleanup( leaf.rmdir )
        with self.assertRaises( RuntimeError ):
            cgroup.createGroup( 'cg', 'h1', owner )
        with self.assertRaisesRegex( RuntimeError, 'foreign' ):
            cgroup.enableController( leaf, 'cpu' )
        with self.assertRaisesRegex( RuntimeError, 'foreign' ):
            cgroup.removeGroup( leaf )
        with subprocess.Popen(
                [ 'bash', '--norc', '--noediting', '-is', 'mininet:cg.h1' ],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True ) as foreign:
            try:
                ( leaf / 'cgroup.procs' ).write_text( str( foreign.pid ) )
                foreign.stdin.write( b'echo ready\n' )
                foreign.stdin.flush()
                self.assertEqual( foreign.stdout.readline(), b'ready\n' )
                self.assertIn( str( foreign.pid ), shells( 'cg' ) )
                cleanup( 'cg' )
                self.assertIsNone( foreign.poll() )
            finally:
                foreign.kill()
        self.assertTrue( leaf.exists() )

    def testVanished( self ):
        "systemd can remove an empty group between the open and the read of a file."
        for name in 'cgroup.procs', 'cgroup.events':
            with self.subTest( name=name ):
                leaf = self.leaf( 'h1' )

                def read( path ):
                    with path.open() as f:
                        if path == leaf / name:
                            leaf.rmdir()
                        return f.read()

                with patch.object( Path, 'read_text', read ):
                    cgroup.removeGroup( leaf )
                self.assertFalse( leaf.exists() )

    def testVanishedManager( self ):
        "The scope of a dead lab can end while another process cleans up."
        leaf = self.leaf( 'h1', lab='cg' )
        manager = leaf.parent.parent / 'manager'
        keeper = next( keeper for root, keeper in cgroup._active.values()
                       if root == leaf.parent )

        def read( path ):
            with path.open() as f:
                if path == manager / 'cgroup.procs':
                    cgroup._close( keeper )
                    end = monotonic() + 5
                    while manager.exists() and monotonic() < end:
                        sleep( .01 )
                return f.read()

        with patch.dict( cgroup._active, clear=True ), \
             patch.object( Path, 'read_text', read ):
            cgroup.cleanupLab( 'cg' )
        self.assertFalse( manager.exists() )

    def testCrash( self ):
        "Recover a detached process ignoring SIGTERM after its manager dies."
        self.addCleanup( cgroup.cleanupLab, 'cg' )
        other = self.leaf( 'h1', lab='cx' )
        code = """
from mininet.cgroup import createGroup
import signal
print( createGroup( 'cg', 'h1' ), flush=True )
signal.pause()
"""
        with subprocess.Popen( [ sys.executable, '-c', code ],
                               stdout=subprocess.PIPE, text=True ) as manager:
            try:
                leaf = Path( manager.stdout.readline().strip() )
                self.assertTrue( leaf.is_relative_to( cgroup.ROOT ) )
                member = subprocess.Popen(
                    [ 'mnexec', '-g', str( leaf.relative_to( cgroup.ROOT ) ),
                      'sh', '-c', 'trap "" TERM; echo ready; exec sleep 120' ],
                    stdout=subprocess.PIPE, start_new_session=True )
                self.addCleanup( member.wait, 5 )
                self.addCleanup( member.kill )
                with member.stdout:
                    self.assertEqual( member.stdout.readline(), b'ready\n' )
            finally:
                manager.kill()
        self.assertIsNone( member.poll() )
        self.assertIn( 'cg', cgroup.cgroupLabs() )
        cgroup.cleanupLab( 'cg' )
        cgroup.cleanupLab( 'cg' )
        self.assertEqual( member.wait( timeout=5 ), -9 )
        self.assertFalse( leaf.parent.exists() )
        self.assertNotIn( 'cg', cgroup.cgroupLabs() )
        self.assertTrue( other.exists() )
