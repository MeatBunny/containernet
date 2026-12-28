#!/usr/bin/env python3

"""Test the command line of mn: its choices, its version, the error
   for a busy controller port, its tests and its CLI. The test runs the
   installed mn command."""

import os
import re
import socket
import subprocess
import tempfile
import unittest
from importlib.metadata import version
from unittest.mock import Mock, patch

import pexpect

import mininet.cli
import mininet.mn
from mininet.clean import CleanupError, cleanup

# The choices of each option of mn
CHOICES = {
    'switch': 'default lxbr ovs ovsbr ovsk',
    'host': 'cfs proc',
    'controller': 'default none ovsc remote',
    'link': 'default ovs tc',
    'topo': 'linear minimal reversed single torus tree',
}

# The removed choices and options of mn and the text of their replacement
REMOVED = {
    '--switch user': 'Use --switch ovs.',
    '--switch ivs': 'Use --switch ovs.',
    '--controller ref': 'Use --controller default.',
    '--controller nox': 'Use --controller remote.',
    '--controller ryu': 'Use --controller remote.',
    '--host rt': 'Use --host cfs.',
    '--link tcu': 'Use --link tc.',
    '--cluster': 'Containernet 4 runs a lab on one server.',
    '--placement': 'Containernet 4 runs a lab on one server.',
    '--innamespace': 'Leave it out.',
}
# The removed options that take a value
VALUES = { '--cluster': 'a,b', '--placement': 'random' }


def mn( *args, status=0 ):
    "Run mn with args, check its exit status and return its output"
    # A wide terminal: optparse does not break the lines of the help text
    env = dict( os.environ, COLUMNS='1000' )
    # A hung mn fails its test and does not stop the other tests
    p = subprocess.run( [ 'mn' ] + list( args ), env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        timeout=120,
                        universal_newlines=True )
    if p.returncode != status:
        raise AssertionError( 'mn %s: exit status %d, not %d:\n%s' % (
            ' '.join( args ), p.returncode, status, p.stdout ) )
    return p.stdout


class testMn( unittest.TestCase ):
    "Test the options of mn"

    @staticmethod
    def tearDown():
        # Remove what a failed or hung mn left behind
        cleanup()

    def testChoices( self ):
        "mn --help lists exactly the choices of each option"
        out = mn( '--help' )
        for option, choices in CHOICES.items():
            m = re.search( r'--%s=\w+\s+([\w|]+)\[,param=value' % option, out )
            self.assertTrue( m, 'no choices of --%s in:\n%s' % ( option, out ) )
            self.assertEqual( m.group( 1 ).split( '|' ), choices.split() )

    def testRemoved( self ):
        "Each removed choice and option of mn names its replacement"
        for name, use in REMOVED.items():
            with self.subTest( name=name ):
                # The error comes before mn builds the network
                args = name.split() + VALUES.get( name, '' ).split()
                out = mn( *args, '--test', 'none', status=1 )
                self.assertIn( '%s was removed in Containernet 4.0. %s See '
                               '"Removed parts and their replacements" in '
                               'README-beta.md.' % ( name, use ), out )
        out = mn( '--help' )
        for option in ( '--cluster', '--placement', '--innamespace' ):
            self.assertNotIn( option, out )

    def testVersion( self ):
        "mn --version prints the version of the installed package"
        self.assertEqual( mn( '--version' ).strip(), version( 'mininet' ) )

    def testBusyPort( self ):
        "mn stops and names the process that listens on its controller port"
        with socket.socket() as s:
            s.setsockopt( socket.SOL_SOCKET, socket.SO_REUSEADDR, 1 )
            s.bind( ( '127.0.0.1', 6653 ) )
            s.listen()
            # mn prints the exception and ends with exit status 1
            out = mn( '--controller', 'ovsc', '--test', 'build', status=1 )
        self.assertIn( 'Please shut down the controller which is running '
                       'on port 6653', out )
        self.assertIn( 'pid=%d,' % os.getpid(), out )

    def testTimedWait( self ):
        """Without a controller, a test starts after the time of --twait,
           shows its result, and mn ends with 1"""
        p = subprocess.run( [ 'mn', '--controller', 'remote,port=1',
                              '--twait', '1', '--test', 'pingall' ],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=60, text=True )
        self.assertEqual( p.returncode, 1, p.stdout )
        self.assertEqual( p.stdout.count( 'Waiting for switches' ), 1, p.stdout )
        self.assertIn( 'Timed out', p.stdout )
        self.assertIn( 's1 is not connected', p.stdout )
        self.assertIn( '*** Results: 100% dropped', p.stdout )
        self.assertIn( '*** Done', p.stdout )
        self.assertIn( 'Switches failed to connect before the test', p.stdout )
        self.assertNotIn( 'Caught exception', p.stdout )

    def testNatResolver( self ):
        "mn --nat gives no advice about a name server on the loopback address"
        with tempfile.NamedTemporaryFile( 'w' ) as resolv:
            resolv.write( 'nameserver 127.0.0.53\n' )
            resolv.flush()
            # Only this mn sees the file
            p = subprocess.run( [ 'unshare', '--mount', 'sh', '-ec',
                                  'mount --bind "$0" /etc/resolv.conf\n'
                                  'mn --nat --ipbase 198.18.16.0/24 --test none',
                                  resolv.name ],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=120, text=True )
        self.assertEqual( p.returncode, 0, p.stdout )
        self.assertIn( '*** Done', p.stdout )
        self.assertNotIn( 'resolv.conf', p.stdout )

    def testAll( self ):
        "mn --test all starts the network one time"
        out = mn( '--test', 'all' )
        self.assertEqual( out.count( '*** Starting controller' ), 1, out )
        self.assertNotIn( 'Caught exception', out )

    def testIperfUdp( self ):
        "mn --test iperfudp runs a UDP iperf test"
        out = mn( '--test', 'iperfudp' )
        self.assertNotIn( 'Caught exception', out )
        self.assertIn( "*** Results: ['10M', '", out )

    def testSwitchCommand( self ):
        "The CLI command switch names a wrong switch and shows its usage"
        with tempfile.NamedTemporaryFile( 'w', suffix='.cli' ) as script:
            script.write( 'switch s9 stop\nswitch s1\n' )
            script.flush()
            out = mn( '--pre', script.name, '--test', 'none' )
        self.assertIn( 'invalid switch: s9\n', out )
        self.assertIn( 'switch <switch name> {start, stop}', out )

    def testCustomLinks( self ):
        "A dict links of a --custom file adds its link classes to mn"
        with tempfile.NamedTemporaryFile( 'w', suffix='.py' ) as custom:
            custom.write( 'from mininet.link import TCLink\n'
                          "links = { 'customlink': TCLink }\n" )
            custom.flush()
            out = mn( '--custom', custom.name, '--link', 'customlink',
                      '--test', 'none' )
        self.assertNotIn( 'Caught exception', out )
        self.assertIn( '*** Done', out )

    def testCustomPipe( self ):
        "--custom reads a pipe, and names a file that is missing"
        out = subprocess.check_output( [
            'bash', '-c', "mn --custom <( echo 'print( 6 * 7 )' ) --version" ],
            stderr=subprocess.STDOUT, text=True, timeout=60 )
        self.assertIn( '42', out.split() )
        out = mn( '--custom', '/nosuchfile', status=1 )
        self.assertIn( "No such file or directory: '/nosuchfile'", out )

    def testCmdNoLab( self ):
        "mn --cmd for a lab that does not serve exits with 125"
        out = mn( '--lab', 'zz', '--cmd', 'nodes', status=125 )
        self.assertIn( 'no detached lab zz.', out )

    def testDetachArgs( self ):
        """mn --detach refuses --test, and an argument without --detach
           is an error, also after a line of --cmd without quotes"""
        out = mn( '--detach', '--test', 'pingall', status=1 )
        self.assertIn( '--detach runs the CLI, not --test', out )
        self.assertIn( 'Usage: mn', mn( 'extra', status=2 ) )
        out = mn( '--lab', 'zz', '--cmd', 'h1', 'ping', 'h2', status=2 )
        self.assertIn( 'unexpected argument: ping', out )

    def testInterrupt( self ):
        "Ctrl-C during the start ends mn with 130, not with 0"
        p = pexpect.spawn( 'mn', [ '--controller', 'remote,port=1', '--wait' ],
                           encoding='utf-8', timeout=60 )
        self.addCleanup( p.close, force=True )
        p.expect_exact( 'Waiting for switches' )
        p.sendintr()
        p.expect( pexpect.EOF )
        p.close()
        self.assertEqual( p.exitstatus, 130, p.before )

    def testCleanupFailure( self ):
        "mn reports a cleanup that fails after an interrupt or an exception"
        for exc, status in ( ( KeyboardInterrupt, 130 ), ( ValueError, 1 ) ):
            with self.subTest( exc=exc.__name__ ):
                with patch( 'mininet.mn.MininetRunner',
                            Mock( side_effect=exc, lock=True, lab='' ) ), \
                     patch( 'mininet.mn.cleanup',
                            side_effect=CleanupError( [ 'no ovs' ], [] ) ), \
                     self.assertLogs( 'mininet', level='ERROR' ) as logs, \
                     self.assertRaises( SystemExit ) as end:
                    mininet.mn.main()
                self.assertEqual( end.exception.code, status )
                self.assertIn( 'no ovs', ''.join( logs.output ) )

    def testForeignCookie( self ):
        "mn -c leaves a name of another user that looks like a cookie file"
        path = '/tmp/mn-xauth-test'
        os.mkdir( path )
        self.addCleanup( os.rmdir, path )
        os.chown( path, 65534, 65534 )
        self.assertIn( 'Cleanup complete', mn( '-c' ) )
        self.assertTrue( os.path.isdir( path ) )

    def testCliDocPrompt( self ):
        "The examples of the module text of the CLI show its prompt"
        self.assertIn( 'containernet> h2 ping h3', mininet.cli.__doc__ )
        self.assertNotIn( 'mininet>', mininet.cli.__doc__ )


class testPrompt( unittest.TestCase ):
    "Test the CLI of mn on a terminal"

    def setUp( self ):
        self.addCleanup( cleanup )
        self.mn = pexpect.spawn( 'mn', [ '--topo', 'single,1' ],
                                 encoding='utf-8', timeout=60 )
        self.addCleanup( self.mn.close, force=True )
        self.mn.expect_exact( mininet.cli.CLI.prompt )
        self.mn.timeout = 10

    def line( self, line ):
        "Type a line and return its echo and its output up to the next prompt"
        self.mn.sendline( line )
        self.mn.expect_exact( mininet.cli.CLI.prompt )
        return self.mn.before

    def testFailedCommand( self ):
        "An exception of a command does not end the CLI"
        self.assertIn( 'IndexError: ', self.line( 'pingpair' ) )
        self.assertIn( 'IndexError: ', self.line( 'time pingpair' ) )
        self.assertIn( 'ok-10.0.0.1', self.line( 'h1 printf ok-%s h1' ) )

    def testUnknownNode( self ):
        "x names a node that is not in the lab, and the CLI goes on"
        self.assertIn( "node 'h9' not in network", self.line( 'x h9' ) )
        self.assertIn( 'ok-10.0.0.1', self.line( 'h1 printf ok-%s h1' ) )

    def testNodeWithoutInterface( self ):
        "The name of a node without an interface stays in a command"
        self.assertIn( 'ok-c0', self.line( 'h1 printf ok-%s c0' ) )

    def testTerminalMode( self ):
        "A node command leaves the terminal with line editing and signals"
        self.line( 'h1 true' )
        out = self.line( 'sh stty -a' )
        self.assertRegex( out, r'\sicanon' )
        self.assertRegex( out, r'\sisig' )

    def testKeys( self ):
        "Keys that arrive together reach the node together"
        self.mn.sendline( "h1 echo re''ady; read -n 3 keys; echo got-$keys" )
        self.mn.expect_exact( 'ready' )
        self.mn.send( 'abc' )
        self.mn.expect_exact( 'got-abc' )
        self.mn.expect_exact( mininet.cli.CLI.prompt )


if __name__ == '__main__':
    unittest.main()
