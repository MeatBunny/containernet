"""
Control of a running lab.

With the environment variable CONTAINERNET_SERVE set, CLI( net ) does not
read a terminal: the lab process serves the lines of its CLI on the Unix
socket /run/containernet/lab-<id>.sock, one connection at a time, until
exit or SIGTERM. mn --cmd sends one line and prints its output.

A connection carries one request, a start notice and one reply, each a JSON
object on one line: {"line": "h1 ping -c1 h2", "timeout": 60}, then
{"running": true} when the lab takes the connection, then {"output": "...",
"exit": 0, "timedOut": false}. The exit code is the one of a node command
or of sh, else 1 if the line logged an error, else 0, and 124 when the line
did not end within its time limit.
"""

import json
import logging
import os
import re
import signal
import socket
import time
from threading import TIMEOUT_MAX
from contextlib import redirect_stdout

from mininet.log import lg, info, OUTPUT

RUNDIR = '/run/containernet'
TAIL = 1 << 20  # the characters of output that a reply keeps


def labName( lab ):
    "Return the name of the files of a lab: lab-<id>, or lab without an id"
    return 'lab-' + lab if lab else 'lab'


def sockPath( lab ):
    "Return the path of the socket of a lab"
    return '%s/%s.sock' % ( RUNDIR, labName( lab ) )


class Stop( BaseException ):
    "SIGTERM: stop serving. Not an Exception, which do_py catches"


class Tail( logging.Handler ):
    """A log handler and a text sink that keep the last TAIL characters of
       the output of a line, and note an error"""

    def __init__( self ):
        logging.Handler.__init__( self, OUTPUT )
        self.text, self.dropped, self.failed = '', 0, False

    def emit( self, record ):
        self.failed |= record.levelno >= logging.ERROR
        self.write( self.format( record ) )

    def write( self, data ):
        self.text += data
        if len( self.text ) > 2 * TAIL:
            self.dropped += len( self.text ) - TAIL
            self.text = self.text[ -TAIL: ]


def quiet( net, seconds=2 ):
    "Interrupt each node that runs a command, and read its output"
    for node in net.values():
        if node.waiting:
            node.sendInt()
            end = time.monotonic() + seconds
            # ponytail: a program that ignores SIGINT keeps its node busy
            while node.waiting and time.monotonic() < end:
                node.monitor( timeoutms=100 )


def run( cli, line, timeout ):
    """Run one line of the CLI, interrupt it as Ctrl-C does at the prompt
       after timeout seconds
       returns: its output, its exit code, whether it timed out and whether
       it ends the CLI"""
    tail, level = Tail(), lg.level
    lg.addHandler( tail )
    # A script with setLogLevel( 'error' ) still gives the caller output
    lg.setLevel( min( level, OUTPUT ) )
    cli.stdout, cli.exitCode = tail, None
    stop, timedOut = False, []

    def alarm( _signum, _frame ):
        "CLI.waitForNode() sends a KeyboardInterrupt on to the node"
        timedOut.append( True )
        raise KeyboardInterrupt()

    old = signal.signal( signal.SIGALRM, alarm )
    try:
        signal.setitimer( signal.ITIMER_REAL, timeout )
        try:
            with redirect_stdout( tail ):
                stop = bool( cli.onecmd( cli.precmd( line ) ) )
        finally:
            signal.setitimer( signal.ITIMER_REAL, 0 )
    except KeyboardInterrupt:
        quiet( cli.mn )
    except SystemExit:
        stop = True  # py exit() ends the CLI as exit does
    except Exception as e:  # pylint: disable=broad-except
        tail.write( '%s: %s\n' % ( type( e ).__name__, e ) )
        tail.failed = True
    finally:
        signal.signal( signal.SIGALRM, old )
        lg.removeHandler( tail )
        lg.setLevel( level )
    text = tail.text.replace( '\r\n', '\n' )
    code = int( tail.failed ) if cli.exitCode is None else cli.exitCode
    # The exit code of a node command: CLI.default()
    marks = re.findall( r'\x04(\d+)\n', text )
    if marks and cli.exitCode is not None:
        code = int( marks[ -1 ] )
        text = re.sub( r'\x04\d+\n', '', text )
    if tail.dropped:
        text = '*** %d characters dropped\n' % tail.dropped + text
    return text, 124 if timedOut else code, bool( timedOut ), stop


def validTimeout( seconds ):
    "The client allows ten extra seconds for a reply"
    return ( isinstance( seconds, ( int, float ) ) and
             not isinstance( seconds, bool ) and
             0 < seconds <= TIMEOUT_MAX - 10 )


def request( cli, conn ):
    """Tell the client that its turn came, read its request, run its line
       and send the reply
       returns: whether the line ends the CLI"""
    try:
        # The time limit of the client starts here. A client that left
        # while it waited in the queue gets no line; one that only closed
        # its side for sending (nc -N) still waits for its reply.
        conn.sendall( b'{"running": true}\n' )
    except OSError:
        return False
    conn.settimeout( 5 )
    stop = False
    try:
        with conn.makefile( 'rb' ) as f:
            req = json.loads( f.readline( TAIL ) )
        line, timeout = req[ 'line' ], req.get( 'timeout', 60 )
        if not isinstance( line, str ) or '\n' in line:
            raise ValueError( 'the line is not one line of text' )
        if not validTimeout( timeout ):
            raise ValueError( 'invalid timeout' )
    except ( OSError, ValueError, KeyError, TypeError ) as e:
        reply = { 'output': 'bad request: %s\n' % e, 'exit': 125,
                  'timedOut': False }
    else:
        out, code, timedOut, stop = run( cli, line, timeout )
        reply = { 'output': out, 'exit': code, 'timedOut': timedOut }
    try:
        conn.sendall( json.dumps( reply ).encode() + b'\n' )
    except OSError:
        pass  # the client left
    return stop


def stopSignal( _signum, _frame ):
    "Stop serving at SIGTERM"
    raise Stop()


def serve( cli ):
    "Serve the lines of the CLI of a lab on its socket until exit or SIGTERM"
    path = sockPath( cli.mn.lab )
    os.makedirs( RUNDIR, exist_ok=True )
    os.chmod( RUNDIR, 0o700 )
    if os.path.exists( path ):
        with socket.socket( socket.AF_UNIX ) as probe:
            if probe.connect_ex( path ) == 0:
                raise Exception( 'a lab serves on %s already' % path )
        os.unlink( path )
    sock = socket.socket( socket.AF_UNIX )
    sock.bind( path )
    sock.listen()
    old = signal.signal( signal.SIGTERM, stopSignal )
    cli.serving = True
    info( '*** Serving the CLI on %s\n' % path )
    try:
        while True:
            try:
                conn = sock.accept()[ 0 ]
            except KeyboardInterrupt:
                continue
            with conn:
                if request( cli, conn ):
                    break
    except Stop:
        quiet( cli.mn )
    finally:
        signal.signal( signal.SIGTERM, old )
        cli.serving = False
        sock.close()
        os.unlink( path )


def labs():
    "Return the ids of the labs with a socket, '' for the lab without an id"
    try:
        names = os.listdir( RUNDIR )
    except FileNotFoundError:
        return []
    return sorted( name[ 4:-5 ] for name in names
                   if name.startswith( 'lab' ) and name.endswith( '.sock' ) )


def send( lab, line, timeout=60 ):
    """Send one line to the CLI of a lab
       timeout: the time limit of the line in seconds
       returns: its output and exit code"""
    if not validTimeout( timeout ):
        return 'bad request: invalid timeout\n', 125
    with socket.socket( socket.AF_UNIX ) as sock:
        try:
            sock.connect( sockPath( lab ) )
        except ( FileNotFoundError, ConnectionRefusedError ):
            names = ' '.join( one or '(no id)' for one in labs() )
            return ( 'no detached lab %s. Detached labs: %s\n' % (
                lab or 'without an id', names or 'none' ), 125 )
        try:
            sock.sendall( json.dumps( { 'line': line, 'timeout': timeout } )
                          .encode() + b'\n' )
            with sock.makefile( 'rb' ) as f:
                f.readline()  # the start notice: the line runs now
                # Also when the lab does not interrupt the line
                sock.settimeout( timeout + 10 )
                reply = f.readline()
        except socket.timeout:
            return 'no reply of the lab within %g s\n' % ( timeout + 10 ), 124
        except ConnectionError:
            reply = b''  # the lab closed its socket with the request queued
    if not reply:
        return 'the lab stopped before its reply\n', 125
    reply = json.loads( reply )
    return reply[ 'output' ], reply[ 'exit' ]
