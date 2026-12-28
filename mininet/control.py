"""
Control of a running lab.

With the environment variable CONTAINERNET_SERVE set, CLI( net ) does not
read a terminal: the lab process serves the lines of its CLI on the Unix
socket /run/containernet/lab-<id>.sock, one connection at a time, until
exit or SIGTERM. mn --cmd sends one line and prints its output. mn --detach
starts a lab as the transient systemd service containernet-lab-<id> and
returns when the lab serves.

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
import subprocess
import sys
import time
from threading import TIMEOUT_MAX
import tempfile
from contextlib import redirect_stdout, suppress

from mininet.clean import CleanupError, cleanup, labs as leftLabs
from mininet.log import lg, info, output, OUTPUT
from mininet.util import lockLab, LabInUse, systemdRunning

RUNDIR = '/run/containernet'
TAIL = 1 << 20  # the bytes of output that a reply keeps


def labName( lab ):
    "Return the name of the files of a lab: lab-<id>, or lab without an id"
    return 'lab-' + lab if lab else 'lab'


def sockPath( lab ):
    "Return the path of the socket of a lab"
    return '%s/%s.sock' % ( RUNDIR, labName( lab ) )


def unitName( lab ):
    "Return the name of the systemd unit of a detached lab"
    return 'containernet-' + labName( lab )


def notify( state ):
    "Send a state such as READY=1 to systemd: sd_notify(3)"
    addr = os.environ.get( 'NOTIFY_SOCKET' )
    if not addr:
        return
    if addr[ 0 ] == '@':
        addr = '\0' + addr[ 1: ]
    with socket.socket( socket.AF_UNIX, socket.SOCK_DGRAM ) as sock:
        sock.connect( addr )
        sock.sendall( state )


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

    def tell( self ):
        return self.dropped + len( self.text )

    def nodeStatus( self, start ):
        "Consume only this shell command's marker, even inside a source file."
        pos = self.text.rfind( '\x04', max( 0, start - self.dropped ) )
        mark = re.match( r'\x04(\d+)\r?\n', self.text[ pos: ] )
        if not mark:
            return 2  # A syntax error prevents the shell from printing the mark.
        self.text = self.text[ :pos ] + self.text[ pos + mark.end(): ]
        return int( mark.group( 1 ) )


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
        cli.deadline = time.monotonic() + timeout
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
        cli.deadline = None
        signal.signal( signal.SIGALRM, old )
        lg.removeHandler( tail )
        lg.setLevel( level )
    text = tail.text.replace( '\r\n', '\n' )
    code = int( tail.failed ) if cli.exitCode is None else cli.exitCode
    data = text.encode( 'utf-8', errors='replace' )
    if len( data ) > TAIL:
        last = data[ -TAIL: ].decode( 'utf-8', errors='ignore' )
        tail.dropped += len( text ) - len( last )
        text = last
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


def serves( path ):
    "Return whether a lab serves on the socket of path"
    with socket.socket( socket.AF_UNIX ) as probe:
        return probe.connect_ex( path ) == 0


def stopSignal( signum, _frame ):
    "Stop serving at the first SIGTERM"
    signal.signal( signum, signal.SIG_IGN )
    raise Stop()


def serve( cli ):
    "Serve the lines of the CLI of a lab on its socket until exit or SIGTERM"
    lab = os.environ.get( 'CONTAINERNET_LAB' )
    if lab is not None and lab != cli.mn.lab:
        # The caller would look for the lab under the wrong id, and the
        # cleanup of a detached lab would clean the wrong lab
        cli.mn.stop()
        raise Exception( 'CONTAINERNET_LAB is %s, but the script gives the '
                         'lab %s. mn --detach sets it to the id of --lab' % (
                             lab, 'the id ' + cli.mn.lab
                             if cli.mn.lab else 'no id' ) )
    path = sockPath( cli.mn.lab )
    os.makedirs( RUNDIR, exist_ok=True )
    os.chmod( RUNDIR, 0o700 )
    if os.path.exists( path ):
        if serves( path ):
            raise Exception( 'a lab serves on %s already' % path )
        os.unlink( path )
    sock = socket.socket( socket.AF_UNIX )
    sock.bind( path )
    old = signal.getsignal( signal.SIGTERM )
    try:
        # A client can send SIGTERM as soon as listen() succeeds.
        signal.signal( signal.SIGTERM, stopSignal )
        sock.listen()
        cli.serving = True
        info( '*** Serving the CLI on %s\n' % path )
        notify( b'READY=1' )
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
        notify( b'STOPPING=1' )


def labs():
    "Return the ids of the labs that serve, '' for the lab without an id"
    try:
        names = os.listdir( RUNDIR )
    except FileNotFoundError:
        return []
    return sorted( name[ 4:-5 ] for name in names
                   if name.startswith( 'lab' ) and name.endswith( '.sock' )
                   and serves( '%s/%s' % ( RUNDIR, name ) ) )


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


# The variables that systemd gives a service itself
SYSTEMD_ENV = { 'INVOCATION_ID', 'JOURNAL_STREAM', 'LISTEN_FDNAMES',
                'LISTEN_FDS', 'LISTEN_PID', 'MANAGERPID', 'NOTIFY_SOCKET',
                'SYSTEMD_EXEC_PID', 'WATCHDOG_PID', 'WATCHDOG_USEC' }


def detach( lab, argv, timeout=600 ):
    """Start a lab as a transient systemd service with the environment and
       the directory of the caller, and wait until it serves
       argv: the command of the lab process
       timeout: the time limit of the start in seconds
       returns: the exit code for mn"""
    if not systemdRunning():
        raise Exception( '--detach needs systemd. Without it, start the lab '
                         'in the background with CONTAINERNET_SERVE=1' )
    unit = unitName( lab )
    try:
        lockLab( lab ).close()
    except LabInUse:
        if subprocess.call( [ 'systemctl', 'is-active', '--quiet',
                              unit ] ) == 0:
            raise LabInUse( 'the lab %s runs detached. Stop it with '
                            'systemctl stop %s' % ( lab or 'without an id',
                                                    unit ) ) from None
        raise
    # The environment goes into a file of root, not into Environment= of
    # the unit, which each user can read. stopPost() removes it.
    os.makedirs( RUNDIR, exist_ok=True )
    os.chmod( RUNDIR, 0o700 )
    env = dict( os.environ, CONTAINERNET_SERVE='1', CONTAINERNET_LAB=lab,
                PYTHONUNBUFFERED='1' )
    with tempfile.NamedTemporaryFile(
            'w', dir=RUNDIR, prefix=labName( lab ) + '.', suffix='.env',
            delete=False, errors='surrogateescape' ) as f:
        for name in sorted( env ):
            if re.fullmatch( '[A-Za-z_][A-Za-z0-9_]*', name ) and \
               name not in SYSTEMD_ENV:
                f.write( '%s="%s"\n' % ( name, re.sub(
                    r'([\\"`$])', r'\\\1', env[ name ] ) ) )
    # -P: not the package mininet of the working directory. env: SELinux lets
    # systemd start no program in a home directory, but env may.
    cmd = [ 'systemd-run', '--quiet', '--collect', '--unit=' + unit,
            '--service-type=notify', '--same-dir', '--expand-environment=no',
            '-p', 'Delegate=yes', '-p', 'DelegateSubgroup=manager',
            '-p', 'EnvironmentFile=-' + f.name,
            '-p', 'KillMode=mixed', '-p', 'TimeoutStartSec=%g' % timeout,
            # Each VM of the lab can need 30 seconds, one after another
            '-p', 'TimeoutStopSec=600',
            '-p', 'TasksMax=infinity', '-p', 'ExecStopPost=/usr/bin/env "%s" -P -c '
            '"from mininet.control import stopPost; stopPost(\'%s\', \'%s\')"' %
            ( sys.executable, lab, f.name ), '/usr/bin/env' ] + argv
    start = int( time.time() )
    if subprocess.call( cmd ):
        with suppress( FileNotFoundError ):
            os.unlink( f.name )
        output( '*** The lab did not start. The end of its log:\n' )
        subprocess.call( [ 'journalctl', '-u', unit, '--since=@%d' % start,
                           '-n', '30', '--no-pager', '-o', 'cat' ],
                         stdout=sys.stderr )
        return 1
    arg = ' --lab ' + lab if lab else ''
    output( "*** The lab %s runs as %s.service\n"
            "*** Command: mn%s --cmd '<line>'   State: mn%s --cmd state\n"
            "*** Stop: systemctl stop %s   Log: journalctl -u %s\n" % (
                lab or 'without an id', unit, arg, arg, unit, unit ) )
    return 0


def stopPost( lab, path ):
    """The ExecStopPost step of a detached lab: remove the file of its
       environment, and clean up the requested lab unless its
       process exited with 0 and left nothing, or another process holds the
       lab"""
    with suppress( FileNotFoundError ):
        os.unlink( path )
    end = os.environ.get( 'EXIT_CODE' ), os.environ.get( 'EXIT_STATUS' )
    # A script can end with 0 without net.stop(). The marks show only a
    # lab with an id.
    try:
        lock = lockLab( lab )
    except LabInUse:
        return  # a start that found the id in use
    with lock:
        try:
            if end == ( 'exited', '0' ) and lab:
                # An incomplete inventory cannot justify skipping cleanup.
                with suppress( CleanupError ):
                    if lab not in leftLabs():
                        return
            output( '*** The lab process ended: %s %s. Cleaning up the lab %s\n'
                    % ( end + ( lab or 'without an id', ) ) )
            cleanup( lab )
        finally:
            with suppress( FileNotFoundError ):
                os.unlink( sockPath( lab ) )
