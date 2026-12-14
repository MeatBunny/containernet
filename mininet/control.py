"""
Control of a running lab.

With the environment variable CONTAINERNET_SERVE set, CLI( net ) does not
read a terminal: the lab process serves the lines of its CLI on the Unix
socket /run/containernet/lab-<id>.sock, one connection at a time, until
exit or SIGTERM. mn --cmd sends one line and prints its output.

A connection carries one request and one reply, each a JSON object on one
line: {"line": "h1 ping -c1 h2"} and {"output": "...", "exit": 0}. The
exit code is the one of a node command or of sh, else 1 if the line logged
an error, else 0.
"""

import json
import logging
import os
import re
import signal
import socket
import time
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


def run( cli, line ):
    """Run one line of the CLI
       returns: its output, its exit code and whether it ends the CLI"""
    tail, level = Tail(), lg.level
    lg.addHandler( tail )
    # A script with setLogLevel( 'error' ) still gives the caller output
    lg.setLevel( min( level, OUTPUT ) )
    cli.stdout, cli.exitCode = tail, None
    stop = False
    try:
        with redirect_stdout( tail ):
            stop = bool( cli.onecmd( cli.precmd( line ) ) )
    except Exception as e:  # pylint: disable=broad-except
        tail.write( '%s: %s\n' % ( type( e ).__name__, e ) )
        tail.failed = True
    finally:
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
    return text, code, stop


def request( cli, conn ):
    """Read the request of a connection, run its line and send the reply
       returns: whether the line ends the CLI"""
    conn.settimeout( 5 )
    stop = False
    try:
        with conn.makefile( 'rb' ) as f:
            line = json.loads( f.readline( TAIL ) )[ 'line' ]
        if not isinstance( line, str ) or '\n' in line:
            raise ValueError( 'the line is not one line of text' )
    except ( OSError, ValueError, KeyError, TypeError ) as e:
        reply = { 'output': 'bad request: %s\n' % e, 'exit': 125 }
    else:
        out, code, stop = run( cli, line )
        reply = { 'output': out, 'exit': code }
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


def send( lab, line ):
    """Send one line to the CLI of a lab
       returns: its output and exit code"""
    with socket.socket( socket.AF_UNIX ) as sock:
        try:
            sock.connect( sockPath( lab ) )
        except ( FileNotFoundError, ConnectionRefusedError ):
            names = ' '.join( one or '(no id)' for one in labs() )
            return ( 'no detached lab %s. Detached labs: %s\n' % (
                lab or 'without an id', names or 'none' ), 125 )
        sock.sendall( json.dumps( { 'line': line } ).encode() + b'\n' )
        with sock.makefile( 'rb' ) as f:
            reply = f.readline()
    if not reply:
        return 'the lab stopped before its reply\n', 125
    reply = json.loads( reply )
    return reply[ 'output' ], reply[ 'exit' ]
