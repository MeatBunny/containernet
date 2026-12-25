"""
A simple command-line interface for Mininet.

The Mininet CLI provides a simple control console which
makes it easy to talk to nodes. For example, the command

containernet> h27 ip address

runs 'ip address' on host h27.

Having a single console rather than, for example, an xterm for each
node is particularly convenient for networks of any reasonable
size.

The CLI automatically substitutes IP addresses for node names,
so commands like

containernet> h2 ping h3

should work correctly and allow host h2 to ping host h3

Several useful commands are provided, including the ability to
list all nodes ('nodes'), to print out the network topology
('net') and to check connectivity ('pingall', 'pingpair')
and bandwidth ('iperf'.)
"""

from codecs import getincrementaldecoder
from subprocess import call, Popen, DEVNULL, PIPE, STDOUT
from cmd import Cmd
from os import isatty
from select import poll, POLLIN
import signal
import sys
import time
import os
import re
import shlex
import termios
import tty
import atexit
import json
import string

from mininet.control import serve
from mininet.log import info, output, error
from mininet.term import makeTerms, runX11, vncViewer
from mininet.util import ( quietRun, dumpNodeConnections,
                           dumpPorts )
from mininet.vm import VM

# CLI() serves the socket of the lab (mininet.control). No node inherits it.
SERVE = os.environ.pop( 'CONTAINERNET_SERVE', None )

# A comment: a # that starts a word outside quotes, as in a shell
COMMENT = re.compile(
    r'''((?:[^'"#\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*"|(?<=[^\s;&|()])#)*+)#.*''' )

class CLI( Cmd ):
    "Simple command-line interface to talk to nodes."

    prompt = 'containernet> '
    serving = False  # a line from the socket of the lab, not the prompt
    sourcing = False
    exitCode = None  # of the last line, if not 1 for an error, else 0
    deadline = None

    def __init__( self, mininet, stdin=sys.stdin, script=None,
                  **kwargs ):
        """Start and run interactive or batch mode CLI
           mininet: Mininet network object
           stdin: standard input for CLI
           script: script to run in batch mode"""
        self.mn = mininet
        # Local variable bindings for py command
        self.locals = { 'net': mininet }
        if SERVE:
            # Not the terminal of a lab in the background. The read end of
            # a pipe whose write end stays open never has input.
            stdin = os.fdopen( os.pipe()[ 0 ] )
        Cmd.__init__( self, stdin=stdin, **kwargs )
        self.identchars = string.ascii_letters + string.digits + '_.-'
        info( '*** Starting CLI:\n' )

        if script:
            self.do_source( script )
            return

        if SERVE:
            serve( self )
            return

        self.initReadline()
        self.run()

    readlineInited = False

    @classmethod
    def initReadline( cls ):
        "Set up history if readline is available"
        # Only set up readline once to prevent multiplying the history file
        if cls.readlineInited:
            return
        cls.readlineInited = True
        try:
            # pylint: disable=import-outside-toplevel
            from readline import ( read_history_file, write_history_file,
                                   set_history_length )
        except ImportError:
            pass
        else:
            history_path = os.path.expanduser( '~/.mininet_history' )
            if os.path.isfile( history_path ):
                read_history_file( history_path )
                set_history_length( 1000 )

            def writeHistory():
                "Write out history file"
                try:
                    write_history_file( history_path )
                except IOError:
                    # Ignore probably spurious IOError
                    pass
            atexit.register( writeHistory )

    def run( self ):
        "Run our cmdloop(), catching KeyboardInterrupt"
        while True:
            try:
                # Make sure no nodes are still waiting
                for node in self.mn.values():
                    while node.waiting:
                        info( 'stopping', node, '\n' )
                        node.sendInt()
                        node.waitOutput()
                if self.isatty():
                    quietRun( 'stty echo sane intr ^C' )
                self.cmdloop()
                break
            except KeyboardInterrupt:
                # Output a message - unless it's also interrupted
                # pylint: disable=broad-except
                try:
                    output( '\nInterrupt\n' )
                except Exception:
                    pass
                # pylint: enable=broad-except

    def onecmd( self, line ):
        "At the prompt, an exception ends the command and not the CLI."
        try:
            return Cmd.onecmd( self, line )
        except Exception as exc:  # pylint: disable=broad-except
            # A script ends, and control.run() replies with the error
            if self.sourcing or self.serving:
                raise
            error( '%s: %s\n' % ( type( exc ).__name__, exc ) )
            return None

    def emptyline( self ):
        "Don't repeat last command when you hit return."
        pass

    def getLocals( self ):
        "Local variable bindings for py command"
        self.locals.update( self.mn )
        return self.locals

    helpStr = (
        'You may also send a command to a node using:\n'
        '  <node> command {args}\n'
        'For example:\n'
        '  containernet> h1 ip address\n'
        '\n'
        'The interpreter automatically substitutes IP addresses\n'
        'for node names when a node is the first arg, so commands\n'
        'like\n'
        '  containernet> h2 ping h3\n'
        'should work.\n'
        '\n'
        'Some character-oriented interactive commands require\n'
        'noecho:\n'
        '  containernet> noecho h2 vi foo.py\n'
        'However, starting up an xterm is generally better:\n'
        '  containernet> xterm h2\n\n'
    )

    def do_help( self, line ):  # pylint: disable=arguments-differ
        "Describe available CLI commands."
        Cmd.do_help( self, line )
        if line == '':
            output( self.helpStr )

    def do_nodes( self, _line ):
        "List all nodes."
        nodes = ' '.join( sorted( self.mn ) )
        output( 'available nodes are: \n%s\n' % nodes )

    def do_ports( self, _line ):
        "display ports and interfaces for each switch"
        dumpPorts( self.mn.switches )

    def do_net( self, _line ):
        "List network connections."
        dumpNodeConnections( self.mn.values() )

    def do_state( self, _line ):
        "Print the state of the lab as JSON."
        output( json.dumps( self.mn.state(), indent=1, sort_keys=True ) +
                '\n' )

    def do_sh( self, line ):
        """Run an external shell command
           Usage: sh [cmd args]"""
        if not self.serving:
            call( line, shell=True )
            return
        # No terminal: the output goes to the caller, as it comes. A
        # program in the background can hold the pipe after the shell ended.
        p = Popen( line, shell=True, stdin=DEVNULL, stdout=PIPE,
                   stderr=STDOUT, start_new_session=True )
        decode = getincrementaldecoder( 'utf-8' )( errors='replace' ).decode
        poller = poll()
        poller.register( p.stdout, POLLIN )
        try:
            while True:
                if poller.poll( 100 ):
                    data = os.read( p.stdout.fileno(), 1024 )
                    if not data:
                        break
                    output( decode( data ) )
                elif p.poll() is not None:
                    break
            self.exitCode = p.wait()
        except BaseException:
            try:
                os.killpg( p.pid, signal.SIGKILL )
            except ProcessLookupError:
                pass
            p.wait()
            raise
        finally:
            p.stdout.close()

    # do_py() and do_px() need to catch any exception during eval()/exec()
    # pylint: disable=broad-except

    def do_py( self, line ):
        """Evaluate a Python expression.
           Node names may be used, e.g.: py h1.cmd('ls')"""
        try:
            # pylint: disable=eval-used
            result = eval( line, globals(), self.getLocals() )
            if result is None:
                return
            elif isinstance( result, str ):
                output( result + '\n' )
            else:
                output( repr( result ) + '\n' )
        except Exception as e:
            error( str( e ) + '\n' )

    # We are in fact using the exec() pseudo-function
    # pylint: disable=exec-used

    def do_px( self, line ):
        """Execute a Python statement.
            Node names may be used, e.g.: px print h1.cmd('ls')"""
        try:
            exec( line, globals(), self.getLocals() )
        except Exception as e:
            error( str( e ) + '\n' )

    # pylint: enable=broad-except,exec-used

    def do_pingall( self, line ):
        "Ping between all hosts."
        self.mn.pingAll( line )

    def do_pingpair( self, _line ):
        "Ping between first two hosts, useful for testing."
        self.mn.pingPair()

    def do_pingallfull( self, _line ):
        "Ping between all hosts, returns all ping results."
        self.mn.pingAllFull()

    def do_pingpairfull( self, _line ):
        "Ping between first two hosts, returns all ping results."
        self.mn.pingPairFull()

    def do_iperf( self, line ):
        """Simple iperf TCP test between two (optionally specified) hosts.
           Usage: iperf node1 node2"""
        args = line.split()
        if not args:
            self.mn.iperf()
        elif len(args) == 2:
            hosts = []
            err = False
            for arg in args:
                if arg not in self.mn:
                    err = True
                    error( "node '%s' not in network\n" % arg )
                else:
                    hosts.append( self.mn[ arg ] )
            if not err:
                self.mn.iperf( hosts )
        else:
            error( 'invalid number of args: iperf src dst\n' )

    def do_iperfudp( self, line ):
        """Simple iperf UDP test between two (optionally specified) hosts.
           Usage: iperfudp bw node1 node2"""
        args = line.split()
        if not args:
            self.mn.iperf( l4Type='UDP' )
        elif len(args) == 3:
            udpBw = args[ 0 ]
            hosts = []
            err = False
            for arg in args[ 1:3 ]:
                if arg not in self.mn:
                    err = True
                    error( "node '%s' not in network\n" % arg )
                else:
                    hosts.append( self.mn[ arg ] )
            if not err:
                self.mn.iperf( hosts, l4Type='UDP', udpBw=udpBw )
        else:
            error( 'invalid number of args: iperfudp bw src dst\n' +
                   'bw examples: 10M\n' )

    def do_intfs( self, _line ):
        "List interfaces."
        for node in self.mn.values():
            output( '%s: %s\n' %
                    ( node.name, ','.join( node.intfNames() ) ) )

    def do_dump( self, _line ):
        "Dump node info."
        for node in self.mn.values():
            output( '%s\n' % repr( node ) )

    def do_link( self, line ):
        """Bring link(s) between two nodes up or down.
           Usage: link node1 node2 [up/down]"""
        args = line.split()
        if len(args) != 3:
            error( 'invalid number of args: link end1 end2 [up down]\n' )
        elif args[ 2 ] not in [ 'up', 'down' ]:
            error( 'invalid type: link end1 end2 [up down]\n' )
        else:
            self.mn.configLinkStatus( *args )

    def _vm( self, command, line ):
        "Look up one VM for a console command."
        if len( line.split() ) != 1:
            error( 'usage: %s vm1\n' % command )
        elif line not in self.mn or not isinstance( self.mn[ line ], VM ):
            error( "'%s' is not a VM in this network\n" % line )
        else:
            return self.mn[ line ]

    def _interactive( self ):
        return ( not self.serving and not self.sourcing and
                 self.stdin.isatty() and self.stdout.isatty() )

    def do_console( self, line ):
        """Attach the foreground terminal to a guest serial console.
           Usage: console vm1
           Log in with guest credentials. Ctrl-] detaches, Ctrl-C goes
           to the guest. Windows needs agent=False to free COM1."""
        vm = self._vm( 'console', line )
        if vm is None:
            return
        if not self._interactive():
            error( 'console requires an interactive foreground terminal\n' )
            return
        try:
            with vm.serial( timeout=3 ) as port:
                self._bridge( port )
        except ( OSError, RuntimeError, termios.error ) as exc:
            error( 'console: %s\n' % exc )

    def _bridge( self, port ):
        "Relay the terminal byte for byte until Ctrl-] or EOF."
        src, dst = self.stdin.fileno(), self.stdout.fileno()
        poller = poll()
        poller.register( src, POLLIN )
        poller.register( port, POLLIN )
        settings = termios.tcgetattr( src )
        try:
            tty.setraw( src )
            print( 'Press Ctrl-] to detach.\r', file=self.stdout, flush=True )
            while True:
                for fd, _ in poller.poll():
                    if fd == src:
                        data = os.read( src, 4096 )
                        keys, detach, _ = data.partition( b'\x1d' )
                        if keys:
                            port.sendall( keys )
                        if detach or not data:
                            return
                    else:
                        data = port.recv( 4096 )
                        if not data:
                            return
                        while data:
                            data = data[ os.write( dst, data ): ]
        finally:
            termios.tcsetattr( src, termios.TCSANOW, settings )
            print( file=self.stdout, flush=True )

    def do_vnc( self, line ):
        """Open a private QEMU graphical console (gui=True).
           Usage: vnc vm1
           Uses ssvncviewer in the invoking user's X session when available."""
        vm = self._vm( 'vnc', line )
        if vm is None:
            return
        if vm.backend != 'qemu' or not vm.gui:
            error( 'vnc requires backend=qemu and gui=True\n' )
            return
        if not vm.vncSocket or not vm.vncSocket.is_socket():
            error( 'vnc: no active VM display socket\n' )
            return
        if self._interactive():
            viewer = vncViewer( vm.vncSocket )
            if viewer:
                self.mn.terms.append( viewer )
                return
        command = 'exec=sudo -n /usr/bin/socat STDIO UNIX-CONNECT:%s' % vm.vncSocket
        output( 'From your desktop user shell, run sudo -v && ssvncviewer %s\n'
                % shlex.quote( command ) )

    def do_xterm( self, line, term='xterm' ):
        """Spawn xterm(s) for the given node(s).
           Usage: xterm node1 node2 ..."""
        args = line.split()
        if not args:
            error( 'usage: %s node1 node2 ...\n' % term )
        else:
            for arg in args:
                if arg not in self.mn:
                    error( "node '%s' not in network\n" % arg )
                else:
                    node = self.mn[ arg ]
                    self.mn.terms += makeTerms( [ node ], term = term )

    def do_x( self, line ):
        """Create an X11 tunnel to the given node,
           optionally starting a client.
           Usage: x node [cmd args]"""
        args = line.split()
        if not args:
            error( 'usage: x node [cmd args]...\n' )
        elif args[ 0 ] not in self.mn:
            error( "node '%s' not in network\n" % args[ 0 ] )
        else:
            node = self.mn[ args[ 0 ] ]
            cmd = args[ 1: ]
            self.mn.terms += runX11( node, cmd )

    def do_exit( self, _line ):
        "Exit"
        assert self  # satisfy pylint and allow override
        return 'exited by user command'

    def do_quit( self, line ):
        "Exit"
        return self.do_exit( line )

    def do_EOF( self, line ):
        "Exit"
        output( '\n' )
        return self.do_exit( line )

    def isatty( self ):
        "Is our standard input a tty?"
        return isatty( self.stdin.fileno() )

    def do_noecho( self, line ):
        """Run an interactive command with echoing turned off.
           Usage: noecho [cmd args]"""
        if self.isatty():
            quietRun( 'stty -echo' )
        self.default( line )
        if self.isatty():
            quietRun( 'stty echo' )

    def do_source( self, line ):
        """Read commands from an input file.
           Usage: source <file>"""
        args = line.split()
        if len(args) != 1:
            error( 'usage: source <file>\n' )
            return
        previous, self.sourcing = self.sourcing, True
        try:
            with open( args[ 0 ] ) as script:
                for line in script:
                    self.onecmd( self.precmd( line ) )
        except IOError as exc:
            error( 'error reading file %s: %s\n' % ( args[ 0 ], exc ) )
        finally:
            self.sourcing = previous

    def do_dpctl( self, line ):
        """Run the dpctl() command of each switch: ovs-ofctl for OVS.
           Usage: dpctl command [arg1] [arg2] ..."""
        args = line.split()
        if len(args) < 1:
            error( 'usage: dpctl command [arg1] [arg2] ...\n' )
            return
        for sw in self.mn.switches:
            output( '*** ' + sw.name + ' ' + ('-' * 72) + '\n' )
            output( sw.dpctl( *args ) )

    def do_time( self, line ):
        "Measure time taken for any command in Mininet."
        start = time.time()
        self.onecmd(line)
        elapsed = time.time() - start
        self.stdout.write("*** Elapsed time: %0.6f secs\n" % elapsed)

    def do_links( self, _line ):
        "Report on links"
        for link in self.mn.links:
            output( link, link.status(), '\n' )

    def do_switch( self, line ):
        "Starts or stops a switch"
        args = line.split()
        if len(args) != 2:
            error( 'invalid number of args: switch <switch name> '
                   '{start, stop}\n' )
            return
        sw = args[ 0 ]
        command = args[ 1 ]
        if sw not in self.mn or self.mn.get( sw ) not in self.mn.switches:
            error( 'invalid switch: %s\n' % sw )
        else:
            sw = args[ 0 ]
            command = args[ 1 ]
            if command == 'start':
                self.mn.get( sw ).start( self.mn.controllers )
            elif command == 'stop':
                self.mn.get( sw ).stop( deleteIntfs=False )
            else:
                error( 'invalid command: '
                       'switch <switch name> {start, stop}\n' )

    def do_wait( self, _line ):
        "Wait until all switches have connected to a controller"
        self.mn.waitConnected()

    def default( self, line ):
        """Called on an input line when the command prefix is not recognized.
           Overridden to run shell commands when a node is the first
           CLI argument.  Past the first CLI argument, node names are
           automatically replaced with corresponding IP addrs."""

        first, args, line = self.parseline( line )

        if first in self.mn:
            if not args:
                error( '*** Please enter a command for node: %s <cmd>\n'
                       % first )
                return
            node = self.mn[ first ]
            rest = args.split( ' ' )
            # Substitute IP addresses for node names in command
            # Without an interface or an address, use node name
            rest = [ self.mn[ arg ].defaultIntf().updateIP() or arg
                     if arg in self.mn and self.mn[ arg ].intfs else arg
                     for arg in rest ]
            rest = ' '.join( rest )
            if isinstance( node, VM ):
                # The agent returns one complete result and takes no terminal input.
                try:
                    node.sendCmd( rest, _deadline=self.deadline )
                    while node.waiting:
                        try:
                            output( node.monitor() )
                        except KeyboardInterrupt:
                            node.sendInt()
                    self.exitCode = node.lastExitCode
                except Exception as exc:  # pylint: disable=broad-except
                    error( '%s: %s\n' % ( type( exc ).__name__, exc ) )
                    self.exitCode = 1
                return
            start = None
            if self.serving:
                # Not the semicolon of find -exec ... \;
                rest = re.sub( r'(?<!\\)[; ]+$', '', rest )
                # The mark of the exit code goes on the line of the command:
                # Docker.sendCmd() sends a line of its own before it. A line
                # without the mark did not run to its end.
                if not rest.endswith( '&' ):
                    start = self.stdout.tell()
                    rest += ' ; printf "\\004%d\\012" $?'
            # Run cmd on node. A Docker host whose container does not run
            # sends nothing and prints an error line: nothing to wait for.
            try:
                node.sendCmd( rest )
            except ValueError as exc:
                error( 'ValueError: %s\n' % exc )
                self.exitCode = 1
                return
            if node.waiting:
                self.waitForNode( node )
                if self.serving:
                    self.exitCode = self.stdout.nodeStatus( start ) if start is not None else 0
        else:
            error( '*** Unknown command: %s\n' % line )

    def waitForNode( self, node ):
        "Wait for a node to finish, and print its output."
        keyboard = self.stdin.fileno()
        poller = poll()
        poller.register( keyboard, POLLIN )
        poller.register( node.stdout, POLLIN )
        settings = None
        if self.isatty():
            # Buffer by character, so that interactive
            # commands sort of work
            settings = termios.tcgetattr( keyboard )
            quietRun( 'stty -isig -icanon min 1' )
        try:
            while node.shell and node.waiting:
                try:
                    for fd, event in poller.poll():
                        if fd == keyboard:
                            # Past the buffer of stdin, which poll() cannot see
                            keys = os.read( fd, 1024 )
                            if keys:
                                os.write( node.stdin.fileno(), keys )
                            else:
                                # poll() always finds the end of a file
                                poller.unregister( fd )
                        elif event & POLLIN:
                            output( node.monitor() )
                        else:
                            # Only a hangup: a pty has no end of file
                            node.waiting = False
                            error( '*** the shell of %s ended\n' % node.name )
                except KeyboardInterrupt:
                    # There is an at least one race condition here, since
                    # it's possible to interrupt ourselves after we've
                    # read data but before it has been printed.
                    node.sendInt()
                except OSError as exc:
                    if not isinstance( exc, InterruptedError ):
                        error( 'select.error: %s\n' % exc )
                        node.sendInt()
        finally:
            if settings:
                termios.tcsetattr( keyboard, termios.TCSANOW, settings )

    def precmd( self, line ):
        "allow for comments in the cli"
        match = COMMENT.match( line )
        return match[ 1 ] if match else line
