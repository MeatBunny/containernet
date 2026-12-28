"""
Node objects for Mininet.

Nodes provide a simple abstraction for interacting with hosts, switches
and controllers. Local nodes are simply one or more processes on the local
machine.

Node: superclass for all (primarily local) network nodes.

Host: a virtual host. By default, a host is simply a shell; commands
    may be sent using Cmd (which waits for output), or using sendCmd(),
    which returns immediately, allowing subsequent monitoring using
    monitor(). Examples of how to run experiments using this
    functionality are provided in the examples/ directory. By default,
    hosts share the root file system, but they may also specify private
    directories.

CPULimitedHost: compatibility subclass of Host for CFS bandwidth limits.

Switch: superclass for switch nodes.

OVSSwitch: a switch using the Open vSwitch OpenFlow-compatible switch
    implementation (openvswitch.org).

OVSBridge: an Ethernet bridge implemented using Open vSwitch.
    Supports STP.

Controller: superclass for OpenFlow controllers. The default controller
    is ovs-testcontroller(8) from Open vSwitch.

OVSController: The test controller from Open vSwitch.

RemoteController: a remote controller node, which may use any
    arbitrary OpenFlow-compatible controller, and which is not
    created or managed by Mininet.
"""
import errno
import hashlib
import json
import os
import pty
import re
import signal
import select
import shlex
import socket
import termios
import docker
from contextlib import ExitStack
from contextvars import ContextVar
from functools import wraps
from math import isfinite
from subprocess import Popen, PIPE, TimeoutExpired
from sys import exit  # pylint: disable=redefined-builtin
from time import monotonic, sleep

from mininet.log import info, error, warn, debug
from mininet import cgroup
from mininet.util import ( quietRun, errRun, errFail, moveIntf, isShellBuiltin,
                           numCores,
                           getincrementaldecoder, which, removedAttr,
                           IFNAMELEN, checkLab, ifindex )
from mininet.teardown import attempt, checked, raiseFailures
from mininet.moduledeps import pathCheck
from mininet.link import Link, Intf, TCIntf, OVSIntf


# pylint: disable=too-many-arguments


_construction = ContextVar( 'construction', default=None )


def createNode( net, factory, /, *args, _autoPin=False, **params ):
    """Pass the lab to Node even through factories that take only a name.
       Roll back if the factory raises after creating the node."""
    with ExitStack() as rollback:
        token = _construction.set( ( net, rollback, _autoPin ) )
        try:
            node = factory( *args, **params )
            if net is not None and node is not None:
                net._checkLab( node.lab )
            rollback.pop_all()
            return node
        finally:
            _construction.reset( token )


def _nodeLab( params ):
    "A factory may omit lab= or pass its own defaults to a constructor."
    context = _construction.get()
    net = context and context[ 0 ]
    if net is None:
        return params.get( 'lab', '' )
    net._checkLab( params.get( 'lab', net.lab ) )
    return net.lab


def _constructor( init ):
    "The outermost constructor or network factory owns the rollback."
    @wraps( init )
    def guarded( *args, **params ):
        if _construction.get() is None:
            return createNode( None, init, *args, **params )
        return init( *args, **params )
    return guarded


def _disableEcho( fd ):
    "Keep the terminal from returning the command along with its output."
    attrs = termios.tcgetattr( fd )
    attrs[ 3 ] &= ~termios.ECHO
    termios.tcsetattr( fd, termios.TCSANOW, attrs )


class _PrivatePopen( Popen ):
    "Kill the command with its waiting mnexec, even after a credential change."

    def kill( self ):
        if self.poll() is None:
            try:
                os.killpg( self.pid, signal.SIGKILL )
            except ProcessLookupError:
                pass


class Node:
    """A virtual network node is simply a shell in a network namespace.
       We communicate with it using pipes."""

    portBase = 0  # Nodes always start with eth0/port0, even in OF 1.0
    _managed = True
    auto = {}  # the ip= and mac= that addHost() chose

    def __init_subclass__( cls, **kwargs ):
        super().__init_subclass__( **kwargs )
        init = cls.__dict__.get( '__init__' )
        if init and cls._managed:
            cls.__init__ = _constructor( init )

    @_constructor
    def __init__( self, name, inNamespace=True, cpu=None, cores=None,
                  period_us=100000, sched='cfs', **params ):
        """name: name of node
           inNamespace: in network namespace?
           privateDirs: list of private directory strings or tuples
           privatePids: own PID, UTS and IPC namespaces? (False) The node
             sees only its own processes and IPC objects, has its name
             as host name, and its stop ends all its processes. A
             Docker host has them anyway and ignores it.
           lab: the id of the lab of the node, or empty
           cpu: fraction of all CPUs, -1 for unlimited
           period_us: CFS period in microseconds
           cores: allowed CPU number, list or range
           params: Node parameters (see config() for details)"""

        # Make sure class actually works
        self.checkSetup()

        self.name = params.get( 'name', name )
        self.privateDirs = params.get( 'privateDirs', [] )
        self._mounted = []
        self.inNamespace = params.get( 'inNamespace', inNamespace )
        self.privatePids = params.get( 'privatePids', False )
        # The name of the node outside the lab: lab.name, or the name
        self.lab = self.checkName( self.name, _nodeLab( params ) )
        self.labName = self.lab + '.' + self.name if self.lab else self.name
        # The name of the devices and the bridge of the node in the machine
        self.deployed_name = self.labName

        # Python 3 complains if we don't wait for shell exit
        self.waitExited = params.get( 'waitExited', True )

        # Stash configuration parameters for future reference
        self.params = params

        # dict of port numbers to interfaces
        self.intfs = {}

        # dict of interfaces to port numbers
        # todo: replace with Port objects, eventually ?
        self.ports = {}

        self.nameToIntf = {}  # dict of interface names to Intfs

        # Make pylint happy
        ( self.shell, self.pid, self.stdin, self.stdout,
            self.lastPid, self.lastCmd, self.pollOut ) = (
                None, None, None, None, None, None, None )
        self.waiting = False
        self.readbuf = ''

        # Incremental decoder for buffered reading
        self.decoder = getincrementaldecoder()

        self.master, self.slave = None, None
        self.cgroupPath = None
        self._terminated = False
        self.period_us, self.sched = period_us, sched
        net, rollback, autoPin = _construction.get()
        rollback.callback( self._releaseGroup )
        rollback.callback( self.cleanup )
        if self._managed:
            self._checkSched( sched )
            owner = net._owner if net is not None else None
            self.cgroupPath = cgroup.createGroup( self.lab, self.name, owner )
            # Only now have CLI and factory defaults supplied any explicit cores.
            if autoPin and cores is None:
                cores = dict( index=net.nextCore )
                rollback.callback( setattr, net, 'nextCore', net.nextCore )
                net.nextCore += 1
            self._configureCPU( cpu, cores )
        self.startShell()
        self.mountPrivateDirs()

    def _releaseGroup( self ):
        if self.cgroupPath and not self._terminated:
            self._releaseGroups( [ self ] )

    @staticmethod
    def _releaseGroups( nodes ):
        "Mark the nodes stopped only after all prepared groups are gone."
        cgroup.removeGroups( node.cgroupPath for node in nodes )
        for node in nodes:
            node._terminated = True

    def _group( self, controller=None ):
        if not self.cgroupPath or self._terminated:
            raise RuntimeError( '%s has no active cgroup' % self.name )
        if controller:
            return cgroup.enableController( self.cgroupPath, controller )
        return cgroup.checkGroup( self.cgroupPath )

    def mnexec( self ):
        "Join the group before mnexec changes mounts or forks."
        cmd = [ 'mnexec' ]
        if self._managed:
            cmd += [ '-g', str( self._group().relative_to( cgroup.ROOT ) ) ]
        return cmd

    def cpuStat( self ):
        "Return the current integer counters from the node's cpu.stat."
        with ( self._group() / 'cpu.stat' ).open() as stats:
            return { k: int( v ) for k, v in ( line.split() for line in stats ) }

    def hasCpuLimit( self ):
        "Check for a finite quota without enabling the CPU controller."
        if not self.cgroupPath:
            return False
        limit = self._group() / 'cpu.max'
        return limit.exists() and limit.read_text().split()[ 0 ] != 'max'

    @staticmethod
    def checkName( name, lab ):
        "Reject ambiguous names before creating a shell or a container"
        if not checkLab( lab ) and re.match( r'[a-z0-9]{2}\.', name ):
            raise Exception(
                'node name %s: in a lab without an id, a node name must not '
                'start with two characters of a-z and 0-9 and a dot, the '
                'form of a node of a lab with an id. Rename the node or give '
                'the lab an id' % name )
        return lab

    # File descriptor to node mapping support
    # Class variables and methods

    inToNode = {}  # mapping of input fds to nodes
    outToNode = {}  # mapping of output fds to nodes

    @classmethod
    def fdToNode( cls, fd ):
        """Return node corresponding to given file descriptor.
           fd: file descriptor
           returns: node"""
        node = cls.outToNode.get( fd )
        return node or cls.inToNode.get( fd )

    # Command support via shell process in namespace
    def startShell( self, mnopts=None ):
        "Start a shell process for running commands"
        if self.shell:
            error( "%s: shell is already running\n" % self.name )
            return
        # mnexec: (c)lose descriptors, (d)etach from tty,
        # (p)rint pid, and run in (n)amespace
        opts = '-cd' if mnopts is None else mnopts
        if self.inNamespace:
            opts += 'n'
        elif self.privateDirs:
            raise ValueError( '%s: privateDirs needs inNamespace' % self.name )
        cmd = self.mnexec() + [ opts ]
        if self.privatePids:
            if not self.inNamespace:
                raise Exception( '%s: privatePids needs inNamespace'
                                 % self.name )
            # (i)solate: the shell is PID 1 of new PID, UTS and IPC
            # namespaces and mnexec waits outside for it
            cmd += [ '-i', self.name ]
        # bash -i: force interactive
        # -s: pass $* to shell, and make process easy to find in ps
        # prompt is set to sentinel chr( 127 )
        # NO_COLOR: ip and tc print no color codes on the pty
        env = dict( os.environ, MN_CGROUP=self.cgroupPath or '',
                    PS1=chr( 127 ), NO_COLOR='1' )
        cmd += [ 'bash', '--norc', '--noediting',
                 '-is', 'mininet:' + self.labName ]

        # Spawn a shell subprocess in a pseudo-tty, to disable buffering
        # in the subprocess and insulate it from signals (e.g. SIGINT)
        # received by the parent
        self.master, self.slave = pty.openpty()
        self.stdin = self.stdout = os.fdopen( self.master, 'r' )
        _disableEcho( self.slave )
        self.shell = self._popen( cmd, env=env, stdin=self.slave, stdout=self.slave,
                                  stderr=self.slave, close_fds=False )
        # Otherwise a failed mnexec leaves the prompt reader waiting forever.
        os.close( self.slave )
        self.slave = None
        self.pid = self.shell.pid
        self.pollOut = select.poll()
        # Only input: the pty is always ready for output
        self.pollOut.register( self.stdout, select.POLLIN )
        # Maintain mapping between file descriptors and nodes
        # This is useful for monitoring multiple nodes
        # using select.poll()
        self.outToNode[ self.stdout.fileno() ] = self
        self.inToNode[ self.stdin.fileno() ] = self
        self.lastCmd = None
        self.lastPid = None
        self.readbuf = ''
        # Wait for prompt
        out = ''
        while not out.endswith( chr( 127 ) ):
            if not self.pollOut.poll( 30000 ):
                raise TimeoutError( '%s: no shell prompt: %s' % ( self.name, out ) )
            data = self.read( 1024 )
            if not data:
                raise RuntimeError( '%s: shell exited: %s' % ( self.name, out ) )
            out += data
        if self.privatePids:
            # The pid of the shell outside its PID namespace, from
            # mnexec -i: it holds the namespaces of the node
            self.pid = int( re.search( chr( 1 ) + r'(\d+)', out ).group( 1 ) )
        self.waiting = False
        self._setupShell()

    def _setupShell( self ):
        # +m: disable job control notification
        self.cmd( 'unset HISTFILE; set +m' )

    def mountPrivateDirs( self ):
        "mount private directories"
        # Avoid expanding a string into a list of chars
        if isinstance( self.privateDirs, str ):
            raise ValueError( 'privateDirs must be a list' )
        for directory in self.privateDirs:
            if isinstance( directory, tuple ):
                privateDir = directory[ 1 ] % self.__dict__
                mountPoint = directory[ 0 ]
                mkdir = [ 'mkdir', '-p', privateDir, mountPoint ]
                mount = [ 'mount', '--bind', privateDir, mountPoint ]
            else:
                mkdir = [ 'mkdir', '-p', directory ]
                mount = [ 'mount', '-n', '-t', 'tmpfs', 'tmpfs', directory ]
            # An earlier mount may have hidden the working directory.
            cwd = '/' if all( map( os.path.isabs, mkdir[ 2: ] ) ) else None
            for cmd in ( mkdir, mount ):
                _, err, code = self.pexec( cmd, cwd=cwd )
                if code:
                    raise RuntimeError( 'privateDirs: %s: %s' % ( cmd, err ) )
            self._mounted.append( ( mount[ -1 ], cwd ) )

    def unmountPrivateDirs( self ):
        "Unmount private directories even while a process of the node uses them."
        # Unmount children first. A retry must never unmount a parent exposed
        # by an earlier successful umount of the same directory.
        while self._mounted:
            directory, cwd = self._mounted[ -1 ]
            _, err, code = self.pexec( [ 'umount', '-l', directory ], cwd=cwd )
            if code and self.pexec( [ 'mountpoint', '-q', directory ], cwd=cwd )[ 2 ] != 32:
                raise RuntimeError( 'umount %s: %s' % ( directory, err.strip() ) )
            self._mounted.pop()

    def _popen( self, cmd, process=Popen, **params ):
        """Internal method: spawn and return a process
            cmd: command to run (list)
            params: parameters to Popen()"""
        # Leave this is as an instance method for now
        assert self
        popen = process( cmd, **params )
        debug( '_popen', cmd, popen.pid, '\n' )
        return popen

    def cleanup( self ):
        """Close the control shell and its pty. The node itself, for
           example its container or its switch, keeps running."""
        # We used to do this, but it slows us down:
        # Intfs may end up in root NS
        # for intfName in self.intfNames():
        # if self.name in intfName:
        # quietRun( 'ip link del ' + intfName )
        if self.stdin:
            # The fd leaves the maps before a new pty can reuse it
            self.inToNode.pop( self.stdin.fileno(), None )
            self.outToNode.pop( self.stdout.fileno(), None )
            self.stdin.close()
            self.stdin, self.stdout = None, None
        if self.slave is not None:
            os.close( self.slave )
            self.slave = None
        if self.shell and self.waitExited:
            debug( 'waiting for', self.pid, 'to terminate\n' )
            try:
                self.shell.wait( timeout=3 )
            except TimeoutExpired:
                # The shell ignores the hangup, for example in a command
                # that ignores SIGHUP. The node does not need the shell.
                self.shell.kill()
                self.shell.wait()
        self.shell = None
        self.master = None

    # Subshell I/O, commands and control

    def read( self, size=1024 ):
        """Buffered read from node, potentially blocking.
           size: maximum number of characters to return"""
        count = len( self.readbuf )
        if not count:
            try:
                data = os.read( self.stdout.fileno(), size )
            except OSError as exc:
                # The end of a pty: no process has it open
                if exc.errno != errno.EIO:
                    raise
                data = b''
            if not data:
                # The shell ended, and so does the command that waits.
                self.waiting = False
            self.readbuf += self.decoder.decode( data )
        if size >= len( self.readbuf ):
            result = self.readbuf
            self.readbuf = ''
        else:
            result = self.readbuf[ :size ]
            self.readbuf = self.readbuf[ size: ]
        return result

    def readline( self ):
        """Buffered readline from node, potentially blocking.
           returns: line (minus newline) or None"""
        if '\n' not in self.readbuf:
            partial, self.readbuf = self.readbuf, ''
            self.readbuf = partial + self.read()
        if '\n' not in self.readbuf:
            return None
        pos = self.readbuf.find( '\n' )
        line = self.readbuf[ 0: pos ]
        self.readbuf = self.readbuf[ pos + 1: ]
        return line

    def write( self, data ):
        """Write data to node.
           data: string"""
        os.write( self.stdin.fileno(), data.encode() )

    def _stopShell( self ):
        "Finish namespace work before signalling the remaining services."
        if self.shell and self.shell.poll() is None:
            self.unmountPrivateDirs()
            try:
                os.killpg( self.shell.pid, signal.SIGHUP )
            except ProcessLookupError:
                pass
        self.cleanup()

    def terminate( self ):
        "Stop a single node, including any services that left its shell."
        self._stopShell()
        self._releaseGroup()

    def stop( self, deleteIntfs=False ):
        """Stop node.
           deleteIntfs: delete interfaces? (False)"""
        if deleteIntfs:
            self.deleteIntfs()
        return self.terminate()

    def waitReadable( self, timeoutms=None ):
        """Wait until node's output is readable.
           timeoutms: timeout in ms or None to wait indefinitely.
           returns: result of poll()"""
        if self.readbuf:
            return [ ( self.stdout.fileno(), select.POLLIN ) ]
        return self.pollOut.poll( timeoutms )

    def sendCmd( self, *args, **kwargs ):
        """Send a command, followed by a command to echo a sentinel,
           and return without waiting for the command to complete.
           args: command and arguments, or string
           printPid: print command's PID? (False)"""
        # be a bit more relaxed here and allow to wait 120s for the shell
        cnt = 0
        while (self.waiting and cnt < 5 * 120):
            debug("Waiting for shell to unblock...\n")
            sleep(.2)
            cnt += 1
        if cnt > 0:
            warn("Shell unblocked after {:.2f}s\n"
                 .format(float(cnt)/5))
        assert self.shell and not self.waiting
        printPid = kwargs.get( 'printPid', False )
        # Allow sendCmd( [ list ] )
        if len( args ) == 1 and isinstance( args[ 0 ], list ):
            cmd = args[ 0 ]
        # Allow sendCmd( cmd, arg1, arg2... )
        elif len( args ) > 0:
            cmd = args
        # Convert to string
        if not isinstance( cmd, str ):
            cmd = ' '.join( [ str( c ) for c in cmd ] )
        if not re.search( r'\w', cmd ):
            # Replace empty commands with something harmless
            cmd = 'echo -n'
        self.lastCmd = cmd
        # if a builtin command is backgrounded, it still yields a PID
        if len( cmd ) > 0 and cmd[ -1 ] == '&':
            # print ^A{pid}\n so monitor() can set lastPid
            cmd += ' printf "\\001%d\\012" $! '
        elif printPid and not isShellBuiltin( cmd ):
            cmd = 'mnexec -p ' + cmd
        # info('execute cmd: {0}'.format(cmd))
        # The terminal drops the rest of a longer line, with a closing quote.
        if max( map( len, cmd.encode().split( b'\n' ) ) ) > 4095:
            raise ValueError( '%s: a command line has more than 4095 bytes. '
                              'Use popen(), pexec() or a script file' % self.name )
        self.write( cmd + '\n' )
        self.lastPid = None
        self.waiting = True

    def sendInt( self, intr=chr( 3 ) ):
        "Interrupt running command."
        debug( 'sendInt: writing chr(%d)\n' % ord( intr ) )
        self.write( intr )

    def monitor( self, timeoutms=None, findPid=True ):
        """Monitor and return the output of a command.
           Set self.waiting to False if command has completed.
           timeoutms: timeout in ms or None to wait indefinitely
           findPid: look for PID from mnexec -p"""
        ready = self.waitReadable( timeoutms )
        if not ready:
            return ''
        data = self.read( 1024 )
        pidre = r'\[\d+\] \d+\r\n'
        # Look for PID
        marker = chr( 1 ) + r'\d+\r\n'
        # The job and PID of a backgrounded command can come in an
        # earlier read than its marker
        background = ( self.lastCmd and self.lastCmd[ -1 ] == '&'
                       and self.lastPid is None )
        if findPid and ( chr( 1 ) in data or background ):
            # Marker can be read in chunks; continue until all of it is read.
            # It comes before the prompt: a command whose printf did not
            # run, for example after a syntax error, has none.
            while ( not re.findall( marker, data ) and self.waiting
                    and chr( 127 ) not in data ):
                data += self.read( 1024 )
            # suppress the job and PID of a backgrounded command
            data = re.sub( pidre, '', data )
            markers = re.findall( marker, data )
            if markers:
                self.lastPid = int( markers[ 0 ][ 1: ] )
                data = re.sub( marker, '', data )
        # Look for sentinel/EOF
        if len( data ) > 0 and data[ -1 ] == chr( 127 ):
            self.waiting = False
            data = data[ :-1 ]
        elif chr( 127 ) in data:
            self.waiting = False
            data = data.replace( chr( 127 ), '' )
        return data

    def waitOutput( self, verbose=False, findPid=True ):
        """Wait for a command to complete.
           Completion is signaled by a sentinel character, ASCII(127)
           appearing in the output stream.  Wait for the sentinel and return
           the output, including trailing newline.
           verbose: print output interactively"""
        log = info if verbose else debug
        output = ''
        while self.waiting:
            data = self.monitor( findPid=findPid )
            output += data
            log( data )
        return output

    def cmd( self, *args, **kwargs ):
        """Send a command, wait for output, and return it.
           cmd: string"""
        verbose = kwargs.get( 'verbose', False )
        log = info if verbose else debug
        log( '*** %s : %s\n' % ( self.name, args ) )
        if self.shell:
            # The pty hangs up before the shell has an exit status
            if self.shell.poll() is not None or any(
                    ev & select.POLLHUP for _, ev in self.pollOut.poll( 0 ) ):
                print("shell died on ", self.name)
                self.cleanup()
                self.startShell()
            self.sendCmd( *args, **kwargs )
            return self.waitOutput( verbose )
        else:
            warn( '(%s exited - ignoring cmd%s)\n' % ( self, args ) )
        return None

    def cmdPrint( self, *args):
        """Call cmd and printing its output
           cmd: string"""
        return self.cmd( *args, **{ 'verbose': True } )

    def popen( self, *args, **kwargs ):
        """Return a Popen() object in our namespace
           args: Popen() args, single list, or string
           kwargs: Popen() keyword args"""
        defaults = { 'stdout': PIPE, 'stderr': PIPE }
        defaults.update( kwargs )
        shell = defaults.pop( 'shell', False )
        if len( args ) == 1:
            if isinstance( args[ 0 ], list ):
                # popen([cmd, arg1, arg2...])
                cmd = args[ 0 ]
            elif isinstance( args[ 0 ], str ):
                # popen("cmd arg1 arg2...")
                cmd = [ args[ 0 ] ] if shell else args[ 0 ].split()
            else:
                raise Exception( 'popen() requires a string or list' )
        elif len( args ) > 0:
            # popen( cmd, arg1, arg2... )
            cmd = list( args )
        if shell:
            # shell can also name the shell program
            if not isinstance( shell, str ):
                shell = os.environ.get( 'SHELL', 'bash' )
            cmd = [ shell, '-c' ] + [ ' '.join( cmd ) ]
        mncmd = defaults.pop( 'mncmd', None )
        if mncmd is None:
            if self.privatePids:
                # Create the command's group before Popen returns, even for an immediate kill().
                defaults.update( process=_PrivatePopen, start_new_session=True )
                mncmd = self.mnexec() + [ '-a', str( self.pid ) ]
            else:
                mncmd = self.mnexec() + [ '-da', str( self.pid ) ]
        elif self._managed:
            if mncmd and mncmd[ 0 ] == 'mnexec':
                mncmd = mncmd[ 1: ]
            mncmd = self.mnexec() + mncmd
        return self._popen( mncmd + cmd, **defaults )

    def pexec( self, *args, **kwargs ):
        """Execute a command using popen
           timeout: seconds to wait before killing the command (optional)
           returns: out, err, exitcode"""
        timeout = kwargs.pop( 'timeout', None )
        kwargs.setdefault( 'stdin', PIPE )
        kwargs.setdefault( 'stdout', PIPE )
        kwargs.setdefault( 'stderr', PIPE )
        popen = self.popen( *args, **kwargs )
        if popen is None:
            return '', '', 1
        # Warning: this can fail with large numbers of fds!
        try:
            out, err = popen.communicate( timeout=timeout )
        except TimeoutExpired:
            popen.kill()
            try:
                popen.communicate( timeout=1 )
            except TimeoutExpired:
                for stream in ( popen.stdin, popen.stdout, popen.stderr ):
                    if stream is not None:
                        stream.close()
                popen.wait()
            raise
        exitcode = popen.wait()
        if isinstance( out, bytes ):
            out = out.decode( errors='replace' )
        if isinstance( err, bytes ):
            err = err.decode( errors='replace' )
        return out or '', err or '', exitcode

    def netCmd( self, *args, **kwargs ):
        "cmd() for a command of the network setup: ip, tc or ethtool"
        return self.cmd( *args, **kwargs )

    def netPexec( self, *args, **kwargs ):
        "pexec() for a command of the network setup: ip, tc or ethtool"
        if self.privateDirs:
            kwargs.setdefault( 'cwd', '/' )
        return self.pexec( *args, **kwargs )

    def netAlive( self ):
        """The root namespace survives even if mn -c killed the node shell.
           Another one goes before a killed shell has an exit status."""
        return not self.inNamespace or (
            self.shell and self.shell.poll() is None and
            os.path.exists( '/proc/%s/ns/net' % self.pid ) )

    def netRun( self, cmd ):
        return self.netPexec( cmd ) if self.inNamespace else errRun( cmd )

    # Interface management, configuration, and routing

    # BL notes: This might be a bit redundant or over-complicated.
    # However, it does allow a bit of specialization, including
    # changing the canonical interface names. It's also tricky since
    # the real interfaces are created as veth pairs, so we can't
    # make a single interface at a time.

    def newPort( self ):
        "Return the next port number to allocate."
        if len( self.ports ) > 0:
            return max( self.ports.values() ) + 1
        return self.portBase

    def addIntf( self, intf, port=None, moveIntfFn=moveIntf ):
        """Add an interface.
           intf: interface
           port: port number (optional, typically OpenFlow port number)
           moveIntfFn: function to move interface (optional)"""
        if port is None:
            port = self.newPort()
        self.intfs[ port ] = intf
        self.ports[ intf ] = port
        self.nameToIntf[ intf.name ] = intf
        debug( '\n' )
        debug( 'added intf %s (%d) to node %s\n' % (
                intf, port, self.name ) )
        if self.inNamespace:
            debug( 'moving', intf, 'into namespace for', self.name, '\n' )
            moveIntfFn( intf.name, self  )

    def delIntf( self, intf ):
        """Remove interface from Node's known interfaces
           Note: to fully delete interface, call intf.delete() instead"""
        port = self.ports.get( intf )
        if port is not None:
            del self.intfs[ port ]
            del self.ports[ intf ]
            del self.nameToIntf[ intf.name ]

    def defaultIntf( self ):
        "Return interface for lowest port"
        ports = self.intfs.keys()
        if ports:
            return self.intfs[ min( ports ) ]
        else:
            warn( '*** defaultIntf: warning:', self.name,
                  'has no interfaces\n' )
        return None

    def intf( self, intf=None ):
        """Return our interface object with given string name,
           default intf if name is falsy (None, empty string, etc).
           or the input intf arg.

        Having this fcn return its arg for Intf objects makes it
        easier to construct functions with flexible input args for
        interfaces (those that accept both string names and Intf objects).
        """
        if not intf:
            return self.defaultIntf()
        elif isinstance( intf, str):
            return self.nameToIntf[ intf ]
        else:
            return intf

    def connectionsTo( self, node):
        "Return [ intf1, intf2... ] for all intfs that connect self to node."
        # We could optimize this if it is important
        connections = []
        for intf in self.intfList():
            link = intf.link
            if link:
                node1, node2 = link.intf1.node, link.intf2.node
                if node1 == self and node2 == node:
                    connections += [ ( intf, link.intf2 ) ]
                elif node1 == node and node2 == self:
                    connections += [ ( intf, link.intf1 ) ]
        return connections

    def deleteIntfs( self, checkName=True ):
        """Delete all of our interfaces.
           checkName: only delete the interfaces of our links, not a
           device of the machine that Intf() added
           A device of addExternal() stays in any case"""
        # In theory the interfaces should go away after we shut down.
        # However, this takes time, so we're better off removing them
        # explicitly so that we won't get errors if we run before they
        # have been removed by the kernel. Unfortunately this is very slow,
        # at least with Linux kernels before 2.6.33
        errors = []
        for intf in list( self.intfs.values() ):
            # Protect against deleting hardware interfaces
            if intf.external:
                continue
            if intf.link or not checkName:
                attempt( errors, intf.delete )
                info( '.' )
        raiseFailures( errors )

    # Routing support

    def setARP( self, ip, mac ):
        """Add an ARP entry.
           ip: IP address as string
           mac: MAC address as string"""
        # ip neigh needs the interface: take the one of the route to ip
        route = self.netCmd( 'ip route get', ip )
        dev = re.search( r' dev (\S+)', route )
        if not dev:
            return route
        return self.netCmd( 'ip neigh replace', ip, 'lladdr', mac,
                            'nud permanent dev', dev.group( 1 ) )

    def setHostRoute( self, ip, intf ):
        """Add route to host.
           ip: IP address as dotted decimal
           intf: string, interface name"""
        return self.netCmd( 'ip route add', ip, 'dev', intf )

    def setDefaultRoute( self, intf=None ):
        """Set the default route to go through intf.
           intf: Intf or {dev <intfname> via <gw-ip> ...}"""
        # Note setParam won't call us if intf is none
        if isinstance( intf, str ) and ' ' in intf:
            params = intf
        else:
            params = 'dev %s' % intf
        cmd = [ 'ip', 'route', 'replace', 'default' ] + shlex.split( params )
        _, err, code = self.netPexec( cmd )
        if code:
            message = '%s: cannot set the default route: %s' % ( self.name, err.strip() )
            # A host that runs no command at all is not alive
            if self.netPexec( [ 'true' ] )[ 2 ]:
                raise RuntimeError( message )
            error( message + '\n' )

    # Convenience and configuration methods

    def setMAC( self, mac, intf=None ):
        """Set the MAC address for an interface.
           intf: intf or intf name
           mac: MAC address as string"""
        return self.intf( intf ).setMAC( mac )

    def setIP( self, ip, prefixLen=8, intf=None, **kwargs ):
        """Set the IP address for an interface.
           intf: intf or intf name
           ip: IP address as a string
           prefixLen: prefix length, e.g. 8 for /8 or 16M addrs
           kwargs: any additional arguments for intf.setIP"""
        return self.intf( intf ).setIP( ip, prefixLen, **kwargs )

    def IP( self, intf=None ):
        "Return IP address of a node or specific interface."
        return self.intf( intf ).IP()

    def MAC( self, intf=None ):
        "Return MAC address of a node or specific interface."
        return self.intf( intf ).MAC()

    def intfIsUp( self, intf=None ):
        "Check if an interface is up."
        return self.intf( intf ).isUp()

    # The reason why we configure things in this way is so
    # That the parameters can be listed and documented in
    # the config method.
    # Dealing with subclasses and superclasses is slightly
    # annoying, but at least the information is there!

    def setParam( self, results, method, **param ):
        """Internal method: configure a *single* parameter
           results: dict of results to update
           method: config method name
           param: arg=value (ignore if value=None)
           value may also be list or dict"""
        name, value = list( param.items() )[ 0 ]
        if value is None:
            return None
        f = getattr( self, method, None )
        if not f:
            return None
        if isinstance( value, list ):
            result = f( *value )
        elif isinstance( value, dict ):
            result = f( **value )
        else:
            result = f( value )
        results[ name ] = result
        return result

    def _checkSched( self, sched ):
        if sched != 'cfs':
            raise ValueError( "sched=%r: %s has only sched='cfs'" %
                              ( sched, type( self ).__name__ ) )

    def cfsInfo( self, f ):
        "CFS takes wall-clock time for period and CPU time for quota."
        period = self.period_us
        # The kernel skips a negative period without an error
        if period < 0:
            raise ValueError( 'period_us must not be negative' )
        if f == -1:
            return period, -1
        if not isfinite( f ) or f <= 0:
            raise ValueError( 'cpu must be positive or -1 for unlimited' )
        cpus = f * numCores()
        quota = int( period * cpus )
        # The minimum quota is 1 ms. Lengthen a valid period for small shares.
        if quota < 1000 <= period <= 1000000:
            quota = 1000
            period = int( quota / cpus )
        return period, quota

    def setCPUFrac( self, f, sched=None ):
        "Limit CPU time to a fraction of all CPUs, or -1 for unlimited."
        self._checkSched( self.sched if sched is None else sched )
        period, quota = self.cfsInfo( f )
        value = '%s %s' % ( 'max' if quota < 0 else quota, period )
        path = self._group( 'cpu' ) / 'cpu.max'
        try:
            path.write_text( value )
        except OSError as exc:
            raise ValueError( 'error: setCPUFrac: cpu.max=%s: %s' %
                              ( value, exc ) ) from exc
        info( '(cfs %d/%dus) ' % ( quota, period ) )

    def setCPUs( self, cores=None, mems=None, *, index=None ):
        "Pin the group to specified CPUs or an index in the effective set."
        if cores is None and index is None:
            return
        directory = self._group( 'cpuset' )
        if cores is None:
            available = []
            for part in ( directory / 'cpuset.cpus.effective' ).read_text().split( ',' ):
                start, _, end = part.partition( '-' )
                available.extend( range( int( start ), int( end or start ) + 1 ) )
            cores = available[ index % len( available ) ]
        if mems is None:
            mems = ( directory / 'cpuset.mems.effective' ).read_text().strip()
        if isinstance( cores, ( list, tuple ) ):
            cores = ','.join( str( c ) for c in cores )
        with ExitStack() as rollback:
            for param, value in ( ( 'cpuset.cpus', cores ), ( 'cpuset.mems', mems ) ):
                path = directory / param
                try:
                    previous = path.read_text()
                    # The newline also hands an empty value to the kernel
                    path.write_text( str( value ) + '\n' )
                    rollback.callback( path.write_text, previous )
                    # Both files use the same canonical ranges, e.g. 0-1 for 0,1.
                    effective = directory / ( param + '.effective' )
                    if path.read_text() != effective.read_text():
                        raise ValueError( 'requested placement is unavailable' )
                except ( OSError, ValueError ) as exc:
                    raise ValueError( 'error: setCPUs: %s=%s: %s' %
                                      ( param, value, exc ) ) from exc
            rollback.pop_all()

    def _configureCPU( self, cpu, cores ):
        results = {}
        self.setParam( results, 'setCPUFrac', cpu=cpu )
        if isinstance( cores, list ):
            # A list of cores is one argument, unlike a list for setParam.
            results[ 'cores' ] = self.setCPUs( cores )
        else:
            self.setParam( results, 'setCPUs', cores=cores )
        return results

    def config( self, mac=None, ip=None,
                defaultRoute=None, lo='up', cpu=None, cores=None, keepIP=False,
                **_params ):
        """Configure Node according to (optional) parameters:
           mac: MAC address for default interface
           ip: IP address for default interface
           keepIP: the interface already has ip, do not set it again
           Subclasses should override this method and call
           the parent class's config(**params)"""
        # If we were overriding this method, we would call
        # the superclass config method here as follows:
        # r = Parent.config( **_params )
        r = self._configureCPU( cpu, cores )
        self.setParam( r, 'setMAC', mac=mac )
        self.setParam( r, 'setIP', ip=None if keepIP else ip )
        self.setParam( r, 'setDefaultRoute', defaultRoute=defaultRoute )
        # This should be examined
        self.netCmd( 'ip link set lo ' + lo )
        return r

    def configDefault( self, **moreParams ):
        """Configure with default parameters. The default interface keeps
           an address that the script gave it, in place of an automatic one"""
        self.params.update( moreParams )
        params = dict( self.params )
        auto = [ k for k, v in self.auto.items() if params.get( k ) == v ]
        intf = self.defaultIntf() if auto and self.intfs else None
        if intf and 'ip' in auto and intf.IP():
            found = re.search( r'inet ([\d.]+)/(\d+)', intf.ipAddr() )
            if found:
                if ':' in intf.IP():
                    # As with an automatic address, IP() gives the IPv4 one
                    intf.ip, intf.prefixLen = found.group( 1 ), int( found.group( 2 ) )
                # The config() of a subclass can need the address
                params.update( ip='%s/%s' % ( intf.ip, intf.prefixLen ), keepIP=True )
        if intf and 'mac' in auto and intf.MAC() not in ( None, intf.randMAC ):
            params[ 'mac' ] = None
        self.config( **params )

    # This is here for backward compatibility
    def linkTo( self, node, link=Link ):
        """(Deprecated) Link to another node
           replace with Link( node1, node2)"""
        return link( self, node )

    # Other methods

    def intfList( self ):
        "List of our interfaces sorted by port number"
        return [ self.intfs[ p ] for p in sorted( self.intfs.keys() ) ]

    def intfNames( self ):
        "The names of our interfaces sorted by port number"
        return [ str( i ) for i in self.intfList() ]

    def intfBase( self ):
        """The base of the default interface names: the name in our
           namespace, else the name with the id of the lab"""
        return self.name if self.inNamespace else self.labName

    def __repr__( self ):
        "More informative string representation"
        intfs = ( ','.join( [ '%s:%s' % ( i.name, i.IP() )
                              for i in self.intfList() ] ) )
        return '<%s %s: %s pid=%s> ' % (
            self.__class__.__name__, self.name, intfs, self.pid )

    def __str__( self ):
        "Abbreviated string representation"
        return self.name

    # Automatic class setup support

    isSetup = False

    @classmethod
    def checkSetup( cls ):
        "Make sure our class and superclasses are set up"
        for clas in reversed( cls.__mro__ ):
            # An inherited isSetup says nothing about the setup() of clas.
            if 'setup' in vars( clas ) and not vars( clas ).get( 'isSetup' ):
                clas.setup()
                clas.isSetup = True

    @classmethod
    def setup( cls ):
        "Make sure our class dependencies are available"
        pathCheck( 'mnexec', 'ip', moduleName='Mininet')


class Host( Node ):
    "A host is simply a Node"
    pass


class Docker ( Host ):
    """Node that represents a docker container.
    This part is inspired by:
    http://techandtrains.com/2014/08/21/docker-container-as-mininet-host/
    We use the docker-py client library to control docker.
    """

    _managed = False

    # One client for all containers: a new client asks the engine for its
    # version, which takes seconds with Podman
    client = None

    # The seconds before each new try of a pull that failed for the moment
    PULLWAITS = ( 10, 30 )
    # No new try after this many seconds: Podman itself repeats a request after
    # a 429 for up to 2 minutes
    PULLTIME = 100
    # The registry answered 429 or 5xx, did not answer in time, or closed or
    # reset the connection. Docker and Podman give these errors their own status
    # 500, so the status of the registry is only in the text. The text names the
    # image too: each word here stands beside a space, which no image name has.
    TEMPORARY = re.compile( r'(: |HTTP )(429|5\d\d)\b|too many requests|'
                            r'(^|: )toomanyrequests: |(i/o|handshake) timeout|'
                            r'timeout (awaiting|exceeded)| timed out|'
                            r'deadline exceeded|connection reset|'
                            r'server closed idle connection|write: broken pipe|'
                            r'(^|: |unexpected )EOF\b', re.IGNORECASE )

    def __init__(self, name, dimage=None, dcmd=None, build_params={},
                 shell='bash', **kwargs):
        """
        Creates a Docker container as Mininet host.

        shell: the shell of the node in the container, for cmd(),
        cmdDetached(), popen( shell=True ) and the xterm. 'bash' by
        default. Another name, for example 'sh', starts a POSIX shell such
        as dash or BusyBox ash: then the image needs no bash and no stty.
        A command runs in this shell, so bash syntax works only in bash.
        Without dcmd, the shell is also the main process of the container.

        Docker applies cpu_quota and cpu_period (microseconds) through
        cpu.max on cgroup v2. cpu_shares sets the relative CPU weight.

        Default Docker resource limitations:
        * cpu_shares: Relative amount of max. avail CPU for container
            (not a hard limit, e.g. if only one container is busy and the rest idle)
            e.g. usage: d1=4 d2=6 <=> 40% 60% CPU
        * cpuset_cpus: Bind containers to CPU 0 = cpu_1 ... n-1 = cpu_n (string: '0,2')
        * mem_limit: Memory limit (format: <number>[<unit>], where unit = b, k, m or g)
        * memswap_limit: Total limit = memory + swap
        * cgroup_parent: Parent cgroup of the container (default: Docker's)

        All resource limits can be updated at runtime! Use:
        * updateCpuLimit(...)
        * updateMemoryLimit(...)
        """
        self.dimage = dimage
        # The container is mn.<name>, in a lab with an id mn.<id>.<name>
        lab = self.checkName( name, _nodeLab( kwargs ) )
        self.dnameprefix = "mn." + lab if lab else "mn"
        self.dshell = shell
        # bash by any path: the other shells take the path of a POSIX shell
        self.dbash = os.path.basename( shell ) == 'bash'
        if dcmd is None:
            dcmd = "/bin/bash" if shell == 'bash' else shell
        self.dcmd = dcmd
        self.dc = None  # pointer to the dict containing 'Id' and 'Warnings' keys of the container
        self.dcinfo = None
        self.did = None  # Id of running container
        #  let's store our resource limits to have them available through the
        #  Mininet API later on
        defaults = { 'cpu_quota': None,
                     'cpu_period': None,
                     'cpu_shares': None,
                     'cpuset_cpus': None,
                     'domainname': None,
                     'user': None,
                     'mem_limit': None,
                     'memswap_limit': None,
                     'environment': {},
                     'volumes': [],  # use ["/home/user1/:/mnt/vol2:rw"]
                     'tmpfs': [],  # use ["/home/vol1/:size=3G,uid=1000"]
                     'network_mode': None,
                     'publish_all_ports': False,
                     'port_bindings': {},
                     'ports': [],
                     'dns': [],
                     'extra_hosts': None,  # e.g. {'server.lab': '10.0.0.2'}
                     'ipc_mode': None,
                     'devices': [],
                     'privileged': False,
                     'cap_add': ['net_admin'],  # we need this to allow mininet network setup
                     'storage_opt': None,
                     'sysctls': {},
                     'shm_size': '64mb',
                     'cpus': None,
                     'device_requests': [],
                     'runtime': None,  # e.g. 'nvidia'
                     'cgroup_parent': None,  # None: the default of Docker
                     'cgroupns': None,  # 'private' or 'host', None: the default
                     'security_opt': None,  # e.g. ['apparmor=unconfined']
                     'stop_signal': None,  # e.g. 'SIGRTMIN+3', None: the default
                     'stop_timeout': 0,  # seconds after the stop signal, 0: kill at once
                     }
        defaults.update( kwargs )

        # A list or a tuple. A copy, so the object of the caller stays as it is
        defaults['cap_add'] = list( defaults['cap_add'] )
        # The engine takes a name in any case, with or without CAP_
        caps = { c.upper().removeprefix( 'CAP_' ) for c in defaults['cap_add'] }
        # net_admin for the network setup of Mininet. Docker gives net_raw
        # by default, Podman does not. ping needs it.
        for cap in ( 'net_admin', 'net_raw' ):
            if cap.upper() not in caps:
                defaults['cap_add'] += [ cap ]

        # keep resource in a dict for easy update during container lifetime
        self.resources = dict(
            cpu_quota=defaults['cpu_quota'],
            cpu_period=defaults['cpu_period'],
            cpu_shares=defaults['cpu_shares'],
            cpuset_cpus=defaults['cpuset_cpus'],
            mem_limit=defaults['mem_limit'],
            memswap_limit=defaults['memswap_limit']
        )
        self.shm_size = defaults['shm_size']
        self.nano_cpus = round( defaults['cpus'] * 1_000_000_000 ) if defaults['cpus'] else None
        self.device_requests = defaults['device_requests']
        self.domainname = defaults['domainname']
        self.user = defaults['user']
        self.volumes = defaults['volumes']
        self.tmpfs = defaults['tmpfs']
        self.environment = {} if defaults['environment'] is None else defaults['environment']
        # setting PS1 at "docker run" may break the python docker api (update_container hangs...)
        # self.environment.update({"PS1": chr(127)})  # CLI support
        self.network_mode = defaults['network_mode']
        self.publish_all_ports = defaults['publish_all_ports']
        self.port_bindings = defaults['port_bindings']
        self.dns = defaults['dns']
        self.ipc_mode = defaults['ipc_mode']
        self.devices = defaults['devices']
        self.cap_add = defaults['cap_add']
        self.sysctls = defaults['sysctls']
        self.storage_opt = defaults['storage_opt']
        self.runtime = defaults['runtime']
        self.privileged = defaults['privileged']
        self.stop_timeout = defaults['stop_timeout']

        # setup docker client
        # self.dcli = docker.APIClient(base_url='unix://var/run/docker.sock')
        if Docker.client is None:
            Docker.client = docker.from_env()
        self.d_client = Docker.client
        self.dcli = self.d_client.api

        _id = None
        if build_params.get("path", None):
            if not build_params.get("tag", None):
                if dimage:
                    build_params["tag"] = dimage
            _id, output = self.build(**build_params)
            dimage = _id
            self.dimage = _id
            info("Docker image built: id: {},  {}. Output:\n".format(
                _id, build_params.get("tag", None)))
            info(output)

        # pull image if it does not exist
        self._check_image_exists(dimage, True, _id=None)

        # for DEBUG
        debug("Created docker container object %s\n" % name)
        debug("image: %s\n" % str(self.dimage))

        # creats host config for container
        # see: https://docker-py.readthedocs.io/en/stable/api.html#docker.api.container.ContainerApiMixin.create_host_config
        hc = self.dcli.create_host_config(
            network_mode=self.network_mode,
            privileged=self.privileged,
            binds=self.volumes,
            tmpfs=self.tmpfs,
            publish_all_ports=self.publish_all_ports,
            port_bindings=self.port_bindings,
            mem_limit=self.resources.get('mem_limit'),
            cpuset_cpus=self.resources.get('cpuset_cpus'),
            dns=self.dns,
            extra_hosts=defaults['extra_hosts'],
            ipc_mode=self.ipc_mode,  # string
            devices=self.devices,  # see docker-py docu
            cap_add=self.cap_add,  # see docker-py docu
            sysctls=self.sysctls,   # see docker-py docu
            storage_opt=self.storage_opt,
            cgroup_parent=defaults['cgroup_parent'],
            cgroupns=defaults['cgroupns'],
            security_opt=defaults['security_opt'],
            shm_size=self.shm_size,
            nano_cpus=self.nano_cpus,
            device_requests=self.device_requests,
            runtime=self.runtime
        )
        ports = defaults['ports'] or []
        # Docker before version 29 publishes only the exposed ports
        if isinstance(ports, list):
            ports = ports + [tuple(p.split('/', 1)) for p in hc.get('PortBindings', {})]

        if kwargs.get("rm", False):
            cname = "%s.%s" % (self.dnameprefix, name)
            for container in self.dcli.containers(all=True):
                # The names of the API start with "/". Only the exact name,
                # so that "app" leaves mn.app01 alone.
                if "/" + cname in container.get("Names", []):
                    labels = container.get('Labels') or {}
                    if ('com.containernet' not in labels or
                            labels.get('com.containernet.lab', '') != lab):
                        raise Exception('Container %s belongs to another network' % cname)
                    self.dcli.stop(container['Id'], timeout=0)
                    self.dcli.remove_container(container=container['Id'], force=True, v=True)
                    break

        # create new docker container
        self.dc = self.dcli.create_container(
            name="%s.%s" % (self.dnameprefix, name),
            image=self.dimage,
            command=self.dcmd,
            domainname=self.domainname,
            user=self.user,
            entrypoint=list(),  # overwrite (will be executed manually at the end)
            stdin_open=True,  # keep container open
            tty=True,  # allocate pseudo tty
            environment=self.environment,
            # network_disabled=True,  # docker stats breaks if we disable the default network
            host_config=hc,
            ports=ports,
            labels=({'com.containernet': '', 'com.containernet.lab': lab}
                    if lab else ['com.containernet']),
            volumes=[self._get_volume_mount_name(v) for v in self.volumes if self._get_volume_mount_name(v) is not None],
            hostname=name,
            stop_signal=defaults['stop_signal'],
        )

        # The node joins the network only after its start: a container of
        # a failed start would block its name for each later start
        try:
            # start the container
            self.dcli.start(self.dc)
            debug("Docker container %s started\n" % name)

            # fetch information about new container
            self.dcinfo = self.dcli.inspect_container(self.dc)
            self.did = self.dcinfo.get("Id")
            # Podman leaves out the DNS servers of a container without a
            # network. Write them, as Docker does.
            if self.dns and self.network_mode == 'none':
                sh = ('[ "$(sed -n "s/^nameserver //p" /etc/resolv.conf)" = "$(printf "%s\\n" "$@")" ] || '
                      'printf "nameserver %s\\n" "$@" > /etc/resolv.conf')
                self.dcli.exec_start(self.dcli.exec_create(
                    self.dc, ['sh', '-c', sh, 'sh'] + list(self.dns), user='root'))

            # call original Node.__init__
            Host.__init__(self, name, **kwargs)

            # let's initially set our resource limits
            self.update_resources(**self.resources)
        except BaseException:
            try:
                self.dcli.remove_container(self.dc, force=True, v=True)
            except docker.errors.APIError:
                pass  # the error of the start counts
            raise
        # The factory may still fail before addDocker registers the host.
        context = _construction.get()
        if context:
            context[ 1 ].callback( self.terminate )

    def build(self, **kwargs):
        # docker-py keeps the build containers unless told otherwise
        kwargs.setdefault('forcerm', True)
        image, output = self.d_client.images.build(**kwargs)
        output_str = parse_build_output(output)
        return image.id, output_str

    def start(self):
        # Containernet ignores the CMD field of the Dockerfile.
        # Lets try to load it here and manually execute it once the
        # container is started and configured by Containernet:
        cmd = self.imageCmd(self.get_entrypoint_field(self.dimage),
                            self.get_cmd_field(self.dimage))
        if cmd:
            info("{}: running CMD: {}\n".format(self.name, cmd))
            self.cmd(cmd)

    @staticmethod
    def imageCmd(entrypoint, cmd):
        """Return the shell command that runs ENTRYPOINT and CMD of an
           image as Docker does: the argument list entrypoint + cmd. A
           shell form is the list /bin/sh -c <string>, which Docker
           also runs as it is. The output goes to docker logs, and the
           command runs in the background. None: nothing to run."""
        argv = (entrypoint or []) + (cmd or [])
        if not argv:
            return None
        return shlex.join(argv) + " > /dev/pts/0 2>&1 &"

    def get_cmd_field(self, imagename):
        """
        Try to find the original CMD command of the Dockerfile
        by inspecting the Docker image.
        Returns list from CMD field if it is different from
        a single /bin/bash command which Containernet executes
        anyhow, or None.
        """
        try:
            imgd = self.dcli.inspect_image(imagename)
            cmd = imgd.get("Config", {}).get("Cmd")
            # filter the default case: a single "/bin/bash"
            if cmd == ["/bin/bash"]:
                return None
            return cmd
        except Exception as ex:
            error("Error during image inspection of {}:{}\n"
                  .format(imagename, ex))
        return None

    def get_entrypoint_field(self, imagename):
        """
        Try to find the original ENTRYPOINT command of the Dockerfile
        by inspecting the Docker image.
        Returns list or None.
        """
        try:
            imgd = self.dcli.inspect_image(imagename)
            ep = imgd.get("Config", {}).get("Entrypoint")
            if isinstance(ep, list) and len(ep) < 1:
                return None
            return ep
        except Exception as ex:
            error("Error during image inspection of {}:{}\n"
                  .format(imagename, ex))
        return None

    # Command support via shell process in namespace
    def startShell( self, *args, **kwargs ):
        """Start the shell for running commands: an exec of the shell of
           the node with a pty in the container, held through the API of
           the engine. The shell is the socket of the exec, no client
           process runs here."""
        if self.shell:
            error( "%s: shell is already running\n" % self.name )
            return
        # bash -i: force interactive
        # -s: pass $* to shell, and make process easy to find in ps
        # prompt is set to sentinel chr( 127 )
        # NO_COLOR: ip and tc print no color codes on the pty
        if self.dbash:
            cmd = [ 'env', 'PS1=' + chr( 127 ), 'NO_COLOR=1', self.dshell,
                    '--norc', '--noediting', '-is', 'mininet:' + self.labName ]
        else:
            # A POSIX shell has no --norc and no --noediting. Without ENV
            # it reads no rc file. PS2 is empty: no prompt for a continued
            # line. It prints its PID and waits for a line, so that
            # _echoOff() can switch the echo off first.
            cmd = [ self.dshell, '-c', 'echo $$; read _; unset ENV; '
                    'export PS1="$1" PS2= NO_COLOR=1; exec "$0" -is "$2"',
                    self.dshell, chr( 127 ), 'mininet:' + self.labName ]
        self.shell, early = self._startExec( cmd )
        self.stdin = self.stdout = self.shell
        self.pid = self._get_pid()
        if not self.dbash:
            early = self._echoOff( early )
        self.pollOut = select.poll()
        # The engine ends the socket for writing when the exec ends
        self.pollOut.register( self.stdout, select.POLLIN | select.POLLRDHUP )
        # Maintain mapping between file descriptors and nodes
        # This is useful for monitoring multiple nodes
        # using select.poll()
        self.outToNode[ self.stdout.fileno() ] = self
        self.inToNode[ self.stdin.fileno() ] = self
        self.lastCmd = None
        self.lastPid = None
        self.readbuf = ''
        self.syncBuf = None
        self.cutPrompt = True
        # Wait for the prompt, also in the output that came with the reply
        # of the engine. read() ends the wait at the end of the socket.
        self.waiting = True
        out = self.decoder.decode( early )
        while self.waiting and not out.endswith( chr( 127 ) ):
            out += self.read( 1024 )
        if not self.waiting:
            self.cleanup()
            raise Exception( '%s: the shell ended at its start: %s'
                             % ( self.name, out ) )
        self.waiting = False
        # +m: disable job control notification
        if self.dbash:
            self.cmd( 'unset HISTFILE; stty -echo; set +m' )
        else:
            self.cmd( 'unset HISTFILE; set +m' )

    def _echoOff( self, out ):
        """Switch off the echo of the pty of a new POSIX shell from this
           machine: an image without stty works, and BusyBox ash leaves
           out its line editing, which sends a cursor query after the
           prompt. The shell printed its PID in the container and waits.
           The pty is its stdin, seen through the root of the container.
           out: the bytes of the shell so far
           returns: the bytes after the PID"""
        while b'\n' not in out:
            data = self.shell.recv( 1024 )
            if not data:
                break
            out += data
        line, _, rest = out.partition( b'\n' )
        if not line.strip().isdigit():
            self.cleanup()
            raise Exception( '%s: the shell %s ended at its start: %s'
                             % ( self.name, self.dshell,
                                 out.decode( errors='replace' ) ) )
        fd = os.open( '/proc/%d/root/proc/%d/fd/0' % (
            self.pid, int( line.strip() ) ), os.O_RDWR | os.O_NOCTTY )
        try:
            _disableEcho( fd )
        finally:
            os.close( fd )
        self.shell.sendall( b'\n' )
        return rest

    def cleanup( self ):
        """Close the shell. The container keeps running, and so does the
           shell of the exec with the commands that it started: the engine
           keeps the pty of an exec open when its connection closes."""
        if self.shell:
            # The fd leaves the maps before a new socket can reuse it
            self.inToNode.pop( self.stdin.fileno(), None )
            self.outToNode.pop( self.stdout.fileno(), None )
            self.shell.close()
        self.shell = self.stdin = self.stdout = None
        # No output comes from a closed shell: a command that waited ends
        self.waiting = False

    def _startExec( self, cmd ):
        """Run cmd in the container as an exec with stdin and a pty, on a
           connection of our own to the engine, hijacked as the Engine API
           documents it. The socket is the shell, and no object of the
           library holds it.
           returns: the socket, the bytes that came after the reply"""
        # Containernet needs a local engine: it enters the namespaces of
        # each container by its PID. The client reaches a local engine
        # through the unix socket of its adapter.
        api = self.dcli
        path = getattr( api.get_adapter( api.base_url ), 'socket_path', None )
        if not path:
            raise Exception( '%s: the shell needs a local engine socket '
                             '(unix://), the Docker client uses %s'
                             % ( self.name, api.base_url ) )
        execId = api.exec_create( self.dc, cmd, stdin=True, tty=True )[ 'Id' ]
        body = json.dumps( { 'Detach': False, 'Tty': True } ).encode()
        request = ( 'POST /v%s/exec/%s/start HTTP/1.1\r\n'
                    'Host: localhost\r\n'
                    'Content-Type: application/json\r\n'
                    'Content-Length: %d\r\n'
                    'Connection: Upgrade\r\n'
                    'Upgrade: tcp\r\n\r\n'
                    % ( api.api_version, execId, len( body ) ) )
        sock = socket.socket( socket.AF_UNIX )
        try:
            sock.settimeout( api.timeout )
            sock.connect( path )
            sock.sendall( request.encode() + body )
            reply = b''
            while b'\r\n\r\n' not in reply:
                data = sock.recv( 4096 )
                if not data:
                    break
                reply += data
            head, _, rest = reply.partition( b'\r\n\r\n' )
            status = head.split( b'\r\n' )[ 0 ]
            # 101 UPGRADED, or 200 OK from an engine without the upgrade:
            # the raw stream follows the header
            if status.split()[ 1:2 ] not in ( [ b'101' ], [ b'200' ] ):
                raise Exception( '%s: the engine did not start the shell: %s'
                                 % ( self.name, reply.decode( errors='replace' ) ) )
            # read() and write() expect a blocking file, as the pty was
            sock.settimeout( None )
        except BaseException:
            sock.close()
            raise
        return sock, rest

    def _get_volume_mount_name(self, volume_str):
        """ Helper to extract mount names from volume specification strings """
        parts = volume_str.split(":")
        if len(parts) < 3:
            return None
        return parts[1]

    def terminate( self ):
        """ Stop docker container """
        try:
            # Podman waits for the stop timeout of the container before a
            # forced removal kills it, Docker kills at once. stop_timeout
            # gives the main process that time after the stop signal.
            self.dcli.stop(self.dc, timeout=self.stop_timeout)
            self.dcli.remove_container(self.dc, force=True, v=True)
            self.dcli.inspect_container( self.did )
            raise RuntimeError( '%s: container still exists' % self.name )
        except docker.errors.NotFound:
            pass  # removed before
        except docker.errors.APIError as e:
            # Podman refuses while another container shares a namespace of
            # this one. Its shell can still run, so do not wait for it.
            error("%s: cannot remove the container %s.%s: %s\n"
                  % (self.name, self.dnameprefix, self.name, e.explanation or e))
            return False
        self.cleanup()

    def sendCmd( self, *args, **kwargs ):
        """Send a command, followed by a command to echo a sentinel,
           and return without waiting for the command to complete."""
        self._check_shell()
        if not self.shell:
            return
        if self.dbash:
            Host.sendCmd( self, *args, **kwargs )
            return
        # BusyBox ash prints an empty line and a prompt when a signal
        # comes while it waits for a command, for example SIGCHLD of a
        # background command that ends. So a line before the command
        # prints the mark \002, and read() leaves out the output up to
        # the mark and the prompt after it.
        if len( args ) == 1 and isinstance( args[ 0 ], list ):
            args = args[ 0 ]
        cmd = ' '.join( str( arg ) for arg in args )
        self.syncBuf = ''
        self.cutPrompt = True
        Host.sendCmd( self, "printf '\\002'\n" + cmd, **kwargs )
        self.lastCmd = cmd

    def sendInt( self, intr=chr( 3 ) ):
        """Interrupt running command. The interrupt drops the input that
           the shell has not read yet: a POSIX shell first prints the mark
           of sendCmd(), else the wait for it would not end. One byte at a
           time: the output after the mark stays in the socket."""
        while self.syncBuf is not None and self.waiting:
            self.read( 1 )
        Host.sendInt( self, intr )
        if not self.dbash:
            # BusyBox ash loses its prompt when the interrupt comes while
            # it prints it, and acts on the interrupt only after it reads
            # the next line, which it drops: an empty line gives it that
            # line, and the prompt comes after it.
            self.write( '\n' )

    def read( self, size=1024 ):
        """Buffered read from the shell, potentially blocking. After
           sendCmd() to a POSIX shell, only the output after its mark."""
        data = Host.read( self, size )
        if self.syncBuf is not None:
            self.syncBuf += data
            _, mark, data = self.syncBuf.partition( '\x02' + chr( 127 ) )
            if not mark:
                # The mark can come in two reads
                self.syncBuf = self.syncBuf[ -1: ]
                return ''
            self.syncBuf = None
        if not self.dbash and self.cutPrompt and chr( 127 ) in data:
            # The rest came after the end of the command, for example
            # the empty line and the prompt of BusyBox ash. Only the first
            # prompt of a command: later output, as of a command in the
            # background, comes whole, also after a prompt that readline()
            # keeps in readbuf.
            self.cutPrompt = False
            data = data[ :data.index( chr( 127 ) ) + 1 ]
        return data

    def popen( self, *args, **kwargs ):
        """Return a Popen() object in node's namespace
           args: Popen() args, single list, or string
           kwargs: Popen() keyword args (tty=True allocates a pty)"""
        if not self._is_container_running():
            error( self._notRunning() )
            return None
        tty = kwargs.pop( 'tty', False )
        mncmd = [ "docker", "exec" ]
        if tty:
            mncmd.append( "-t" )
        mncmd.append( "%s.%s" % ( self.dnameprefix, self.name ) )
        # shell=True: the shell of the node, not the $SHELL of this machine
        if kwargs.get( 'shell' ):
            kwargs[ 'shell' ] = self.dshell
        return Host.popen( self, *args, mncmd=mncmd, **kwargs )

    def cmd(self, *args, **kwargs ):
        """Send a command, wait for output, and return it.
           cmd: string"""
        verbose = kwargs.get( 'verbose', False )
        log = info if verbose else debug
        log( '*** %s : %s\n' % ( self.name, args ) )
        self.sendCmd( *args, **kwargs )
        return self.waitOutput( verbose )

    def cmdDetached( self, *args ):
        """Run a command in the shell of the node in the container
           through the engine, without the control shell and its pty, and
           return at once. For a service or a setup command without
           output: no call waits on its files, and it keeps running when
           the script exits without net.stop(). Its output goes nowhere.
           args: command and arguments, as for cmd()
           returns: the ID of the exec, for self.dcli.exec_inspect()"""
        cmd = ' '.join( str( arg ) for arg in args )
        execId = self.dcli.exec_create( self.dc, [ self.dshell, '-c', cmd ],
                                        stdout=False, stderr=False )
        self.dcli.exec_start( execId, detach=True )
        return execId[ 'Id' ]

    def netCmd( self, *args, **_kwargs ):
        """Run a command of the network setup on this machine in the
           network namespace of the container: the image needs no ip,
           tc or ethtool"""
        if not self._is_container_running():
            error( self._notRunning() )
            return ''
        cmd = ' '.join( str( arg ) for arg in args )
        return quietRun( [ 'nsenter', '-t', str( self.pid ), '-n',
                           'sh', '-c', cmd ] )

    def netPexec( self, cmd, **_kwargs ):
        "pexec() of the command list cmd, as netCmd() runs it"
        if not self._is_container_running():
            message = self._notRunning()
            error( message )
            return '', message, 1
        return errRun( [ 'nsenter', '-t', str( self.pid ), '-n' ] + cmd )

    def netAlive( self ):
        return self._is_container_running()

    def _get_pid(self):
        state = self.dcinfo.get("State", None)
        if state:
            return state.get("Pid", -1)
        return -1

    def _check_shell(self):
        """Verify if shell is alive and
           try to restart if needed"""
        if self._is_container_running():
            if self.shell:
                # The engine ended the socket: the exec has ended
                if any( ev & ( select.POLLRDHUP | select.POLLHUP )
                        for _, ev in self.pollOut.poll( 0 ) ):
                    debug("*** Shell died for docker host \'%s\'!\n" % self.name )
                    self.cleanup()
                    debug("*** Restarting Shell of docker host \'%s\'!\n" % self.name )
                    self.startShell()
            else:
                debug("*** Restarting Shell of docker host \'%s\'!\n" % self.name )
                self.startShell()
        else:
            error( self._notRunning() )
            if self.shell:
                self.cleanup()

    def _notRunning( self ):
        "The error line for a command on a container that does not run"
        return "%s: the container %s.%s is not running\n" % (
            self.name, self.dnameprefix, self.name )

    def _is_container_running(self):
        """Verify if container is alive. Take the PID of its main process
           again: a restarted container has a new PID and namespace"""
        try:
            self.dcinfo = self.dcli.inspect_container(self.did)
        except docker.errors.NotFound:
            return False
        self.pid = self._get_pid()
        return self.dcinfo["State"].get("Status") == "running"

    def _check_image_exists(self, imagename=None, pullImage=False, _id=None):
        """Return True if the image imagename (or the image ID _id) exists.
           pullImage: pull a missing image. A pull that the registry
           refuses for the moment is tried again after each of PULLWAITS,
           for PULLTIME seconds at most.
           A failed pull raises docker.errors.APIError."""
        image = _id or imagename
        try:
            self.d_client.images.get(image)
            return True
        except docker.errors.ImageNotFound:
            if not pullImage:
                return False
        info('*** Image "%s" not found. Pulling it, this can take some '
             'minutes...\n' % image)
        start = monotonic()
        for wait in self.PULLWAITS + (None,):
            status = None
            try:
                # images.pull() hides an error that comes after the first progress line
                for line in self.dcli.pull(image, stream=True, decode=True):
                    if 'error' in line:
                        # The answer of the engine has status 200 by now
                        status = (line.get('errorDetail') or {}).get('code')
                        raise docker.errors.APIError(line['error'])
                break
            except docker.errors.APIError as exc:
                # Not str(exc), which has the URL with the image
                text = ' '.join(str(exc.explanation or exc).split())
                # A status 4xx of the engine comes from the registry
                again = (429 in (exc.status_code, status) or
                         not exc.is_client_error() and self.TEMPORARY.search(text))
                if wait is None or not again or monotonic() - start > self.PULLTIME:
                    raise
                warn('*** Pull of "%s" failed: %s. Next try in %d s\n'
                     % (image, text, wait))
                sleep(wait)
        info('*** Download of "%s" successful\n' % image)
        return True

    def update_resources(self, **kwargs):
        """
        Update the container's resources using the docker.update function
        re-using the same parameters:
        Args:
           blkio_weight
           cpu_period, cpu_quota, cpu_shares
           cpuset_cpus
           cpuset_mems
           mem_limit
           mem_reservation
           memswap_limit
           kernel_memory
           restart_policy
        see https://docs.docker.com/engine/reference/commandline/update/
        or API docs: https://docker-py.readthedocs.io/en/stable/api.html#module-docker.api.container
        :return:
        """

        # docker-py does not send a value that is None or 0, so do not
        # record or send such a value
        resources_filtered = {res: val for res, val in kwargs.items() if val}
        # No limit: no update call
        if resources_filtered:
            debug("{1}: update resources {0}\n".format(resources_filtered, self.name))
            self.dcli.update_container(self.dc, **resources_filtered)
            self.resources.update(resources_filtered)

    def updateCpuLimit(self, cpu_quota=None, cpu_period=-1, cpu_shares=-1, cores=None):
        """
        Update CPU resource limitations.
        This method allows to update resource limitations at runtime through the Docker API,
        which owns the container's cgroup.
        Args:
            cpu_quota: cfs quota us
            cpu_period: cfs period us
            cpu_shares: cpu shares
            cores: specifies which cores should be accessible for the container e.g. "0-2,16" represents
                Cores 0, 1, 2, and 16
        """
        resources = {}
        # also negative values can be set for cpu_quota (uncontrained setting)
        # just check if value is a valid integer
        if isinstance(cpu_quota, int) and cpu_quota != 0:
            resources['cpu_quota'] = cpu_quota
        if cpu_period > 0:
            resources['cpu_period'] = cpu_period
        if cpu_shares > 0:
            resources['cpu_shares'] = cpu_shares
        if cores:
            resources['cpuset_cpus'] = cores
        self.dcli.update_container(self.dc, **resources)
        self.resources.update(resources)

    def updateMemoryLimit(self, mem_limit=-1, memswap_limit=-1):
        """
        Update Memory resource limitations.
        This method allows to update resource limitations at runtime through the Docker API,
        which owns the container's cgroup.

        Args:
            mem_limit: memory limit in bytes
            memswap_limit: swap limit in bytes

        """
        resources = {}
        if mem_limit > 0:
            resources['mem_limit'] = mem_limit
        if memswap_limit > 0:
            resources['memswap_limit'] = memswap_limit
        elif mem_limit > 0:
            # Docker refuses a memory limit above the swap limit unless
            # the swap limit comes with it. A container without a swap
            # limit (0 or -1) keeps an unlimited swap.
            hostConfig = self.dcli.inspect_container(self.dc)['HostConfig']
            if hostConfig['MemorySwap'] <= 0:
                resources['memswap_limit'] = -1
        self.dcli.update_container(self.dc, **resources)
        self.resources.update(resources)


class CPULimitedHost( Host ):
    "Compatibility name and positional scheduler for CPU-limited hosts."

    def __init__( self, name, sched='cfs', **kwargs ):
        super().__init__( name, sched=sched, **kwargs )

    def config( self, cpu=None, cores=None, **params ):
        "Preserve positional CPU arguments."
        return super().config( cpu=cpu, cores=cores, **params )


# Some important things to note:
#
# The "IP" address which setIP() assigns to the switch is not
# an "IP address for the switch" in the sense of IP routing.
# Rather, it is the IP address for the control interface,
# on the control network, and it is only relevant to the
# controller. If you are running in the root namespace
# (which is the only way to run OVS at the moment), the
# control interface is the loopback interface, and you
# normally never want to change its IP address!
#
# In general, you NEVER want to attempt to use Linux's
# network stack (i.e. ifconfig) to "assign" an IP address or
# MAC address to a switch data port. Instead, you "assign"
# the IP and MAC addresses in the controller by specifying
# packets that you want to receive or send. The "MAC" address
# reported by ifconfig for a switch data port is essentially
# meaningless. It is important to understand this if you
# want to create a functional router using OpenFlow.

class Switch( Node ):
    "A Switch is a Node that is running an OpenFlow switch."

    _managed = False
    portBase = 1  # Switches start with port 1 in OpenFlow
    dpidLen = 16  # digits in dpid passed to switch
    controlIntf = None  # lo, for a switch in the namespace of the machine

    def __init__( self, name, dpid=None, opts='', listenPort=None, **params):
        """dpid: dpid hex string (or None to derive from name, e.g. s1 -> 1,
                 a name without a number gives hashDpid())
           opts: additional switch options, for a subclass that reads them
           listenPort: port to listen on for dpctl connections"""
        lab = checkLab( _nodeLab( params ) )
        full = lab + '.' + name if lab else name
        if len( full ) > IFNAMELEN:
            # The device of the switch has its name
            raise Exception( 'switch name %s has more than %d characters, '
                             'the limit of Linux for a device name'
                             % ( full, IFNAMELEN ) )
        Node.__init__( self, name, **params )
        self.dpid = self.defaultDpid( dpid )
        self.givenDpid = bool( dpid )  # else the dpid comes from the name
        self.opts = opts
        self.listenPort = listenPort
        if not self.inNamespace:
            self.controlIntf = Intf( 'lo', self, port=0 )
        else:
            # The listen port of the switch is on 127.0.0.1
            self.cmd( 'ip link set lo up' )

    def defaultDpid( self, dpid=None ):
        "Return correctly formatted dpid from dpid or switch name (s1 -> 1)"
        if dpid:
            # Remove any colons and make sure it's a good hex number
            dpid = dpid.replace( ':', '' )
            assert len( dpid ) <= self.dpidLen and int( dpid, 16 ) >= 0
        else:
            # Use hex of the first number in the switch name
            nums = re.findall( r'\d+', self.name )
            dpid = hex( int( nums[ 0 ] ) )[ 2: ] if nums else ''
            if not dpid or len( dpid ) > self.dpidLen:
                dpid = self.hashDpid()
        return '0' * ( self.dpidLen - len( dpid ) ) + dpid

    def hashDpid( self, n=0 ):
        """Return a dpid from the switch name: the first 16 hex digits of
           the SHA-256 of the name, or of name/n for n > 0"""
        key = '%s/%d' % ( self.name, n ) if n else self.name
        return hashlib.sha256( key.encode() ).hexdigest()[ :self.dpidLen ]

    def defaultIntf( self ):
        "Return control interface"
        if self.controlIntf:
            return self.controlIntf
        else:
            return Node.defaultIntf( self )

    def connected( self ):
        "Is the switch connected to a controller? (override this method)"
        # Assume that we are connected by default to whatever we need to
        # be connected to. This should be overridden by any OpenFlow
        # switch, but not by a standalone bridge.
        debug( 'Assuming', repr( self ), 'is connected to a controller\n' )
        return True

    def stop( self, deleteIntfs=True ):
        """Stop switch
           deleteIntfs: delete interfaces? (True)"""
        if deleteIntfs:
            self.deleteIntfs()


# The directory of the logs of the switches and controllers. mn -c removes it.
LOGDIR = '/var/log/mininet'


class OVSSwitch( Switch ):
    "Open vSwitch switch. Depends on ovs-vsctl."

    def __init__( self, name, failMode='secure', datapath='kernel',
                  inband=False, protocols=None,
                  reconnectms=1000, stp=False, batch=False, **params ):
        """name: name for switch
           failMode: controller loss behavior (secure|standalone)
           datapath: userspace or kernel mode (kernel|user)
           inband: use in-band control (False)
           protocols: use specific OpenFlow version(s) (e.g. OpenFlow13)
                      Unspecified (or old OVS version) uses OVS default
           reconnectms: max reconnect timeout in ms (0/None for default)
           stp: enable STP (False). The ports forward after about 30 s
           batch: enable batch startup (False)
           prefix: deprecated, a text in front of the bridge name"""
        prefix = params.get( 'prefix' )
        if prefix and _nodeLab( params ):
            # The bridge name would not start with the id of the lab
            raise Exception( 'OVSSwitch %s: prefix does not go with the '
                             'lab id %s' % ( name, _nodeLab( params ) ) )
        Switch.__init__( self, name, **params )
        self.failMode = failMode
        self.datapath = datapath
        self.inband = inband
        self.protocols = protocols
        self.reconnectms = reconnectms
        self.stp = stp
        self._uuids = []  # controller UUIDs
        self.batch = batch
        self.commands = []  # saved commands for batch startup
        self.started = False  # True from start() to stop()

        if prefix:
            warn( 'OVSSwitch( prefix=... ) is deprecated in Containernet '
                  '4.0. Give the lab an id: Containernet( lab=... ).\n' )
            self.deployed_name = prefix + name

    def __init_subclass__( cls, **kwargs ):
        """Set the started flag also after the start() of a subclass
           that does not call OVSSwitch.start()"""
        super( OVSSwitch, cls ).__init_subclass__( **kwargs )
        start = cls.__dict__.get( 'start' )
        if start:
            @wraps( start )
            def startFlag( self, *args, **params ):
                "Run start(), then set the started flag"
                result = start( self, *args, **params )
                if not self.batch:
                    self.started = True
                return result
            cls.start = startFlag

    @classmethod
    def setup( cls ):
        "Make sure Open vSwitch is installed and working"
        pathCheck( 'ovs-vsctl',
                   moduleName='Open vSwitch (openvswitch.org)')
        out, err, exitcode = errRun( 'ovs-vsctl -t 1 show' )
        if exitcode:
            error( out + err +
                   'ovs-vsctl exited with code %d\n' % exitcode +
                   '*** Error connecting to ovs-db with ovs-vsctl\n'
                   'Make sure that Open vSwitch is installed, '
                   'that ovsdb-server is running, and that\n'
                   '"ovs-vsctl show" works correctly.\n'
                   'You may wish to try '
                   '"service openvswitch-switch start".\n' )
            exit( 1 )

    def dpctl( self, *args ):
        "Run ovs-ofctl command"
        return self.cmd( 'ovs-ofctl', args[ 0 ], self.deployed_name, *args[ 1: ] )

    def vsctl( self, *args, check=False, **kwargs ):
        "Run ovs-vsctl command (or queue for later execution)"
        if self.batch or check:
            cmd = ' '.join( str( arg ).strip() for arg in args )
            if not self.batch:
                return errFail( 'ovs-vsctl ' + cmd, shell=True )[ 0 ]
            self.commands.append( cmd )
            return None
        return self.cmd( 'ovs-vsctl', *args, **kwargs )

    @staticmethod
    def TCReapply( intf ):
        """Unfortunately OVS and Mininet are fighting
           over tc queuing disciplines. As a quick hack/
           workaround, we clear OVS's and reapply our own."""
        if isinstance( intf, TCIntf ):
            # up=None: the state of the link stays
            intf.config( **dict( intf.params, up=None ) )

    def attach( self, intf ):
        """Connect a data port: an interface, its name or the name of a
           device of the machine, which the switch never deletes"""
        new = isinstance( intf, str ) and intf not in self.nameToIntf
        if new:
            if ifindex( intf ) is None:
                raise ValueError( 'attach: no device %s' % intf )
            intf = Intf( intf, node=self )
            intf.external = True
        intf = self.intf( intf )
        try:
            # addLink() has attached the port of a started switch
            self.vsctl( '--may-exist add-port', self.deployed_name, intf,
                        self.intfOpts( intf ), check=True )
        except BaseException:
            if new:
                self.delIntf( intf )
            raise
        if intf.detachedDown:
            intf.detachedDown = not intf.isUp( setUp=True )
        self.TCReapply( intf )

    def detach( self, intf ):
        "Disconnect a data port"
        intfObj = ( self.nameToIntf.get( intf )
                    if isinstance( intf, str ) else intf )
        if intfObj is None or intfObj.node is not self:
            return
        self.vsctl( '--if-exists del-port', self.deployed_name, intf, check=True )
        if not self.batch and checked( [ 'ovs-vsctl', '--timeout=5', '--if-exists',
                                         'get', 'Port', str( intf ), '_uuid' ] ).strip():
            raise RuntimeError( 'OVS port remains: %s' % intf )
        onDetach = getattr( self, '_onDetach', None )
        if onDetach is not None:
            onDetach( intfObj )
        self.delIntf( intfObj )

    def controllerUUIDs( self, update=False ):
        """Return ovsdb UUIDs for our controllers
           update: update cached value"""
        if not self._uuids or update:
            controllers = self.cmd( 'ovs-vsctl -- get Bridge', self.deployed_name,
                                    'Controller' ).strip()
            if controllers.startswith( '[' ) and controllers.endswith( ']' ):
                controllers = controllers[ 1 : -1 ]
                if controllers:
                    self._uuids = [ c.strip()
                                    for c in controllers.split( ',' ) ]
        return self._uuids

    def forwarding( self ):
        "Do our ports forward? With STP, this takes about 30 s"
        if not self.stp:
            return True
        # Unlike ovs-ofctl show, this works with each OpenFlow version
        out = self.cmd( 'ovs-appctl stp/show', self.deployed_name )
        states = re.findall( ' (listening|learning|forwarding) ', out )
        if states or 'Bridge ID:' not in out:
            return set( states ) == { 'forwarding' }
        # STP does not list a port at once when it gets a carrier
        return not any( 'LOWER_UP' in intf.ipAddr() for intf in self.intfList()
                        if self.ports[ intf ] )

    def connected( self ):
        "Are we connected to at least one of our controllers and forwarding?"
        if not self.forwarding():
            return False
        for uuid in self.controllerUUIDs():
            status = self.vsctl( '-- get Controller', uuid,
                                 'is_connected', 'target' )
            if 'true' in status or self.openflowUp( status ):
                return True
        return self.failMode == 'standalone'

    @staticmethod
    def openflowUp( status ):
        """Has ovs-vswitchd an OpenFlow connection to each controller with
           the tcp: or ssl: target of status? ovs-vswitchd writes
           is_connected only each stats-update-interval, at least 5 s.
           ss shows the live state: a connection is up when ovs-vswitchd
           has read the hello of the controller (an empty Recv-Q and
           bytes_received)."""
        target = re.search( r'"((?:tcp|ssl):(.+))"', status )
        if not target:
            return False
        rows = quietRun( 'ovs-vsctl --bare --columns=target list Controller'
                         ).split().count( target.group( 1 ) )
        conns = re.findall( r'^0\s[^\n]*"ovs-vswitchd"[^\n]*\n'
                            r'[^\n]*bytes_received:[1-9]',
                            quietRun( 'ss -Htnpi state established dst ' +
                                      target.group( 2 ) ), re.M )
        return 0 < rows <= len( conns )

    def intfOpts( self, intf ):
        "Return OVS interface options for intf"
        opts = ' ofport_request=%s' % self.ports[ intf ]
        if isinstance( intf, OVSIntf ):
            intf1, intf2 = intf.link.intf1, intf.link.intf2
            peer = intf1 if intf1 != intf else intf2
            opts += ' type=patch options:peer=%s' % peer
        return ' -- set Interface %s' % intf + opts

    def bridgeOpts( self ):
        "Return OVS bridge options"
        opts = ( ' other_config:datapath-id=%s' % self.dpid +
                 ' fail_mode=%s' % self.failMode )
        if not self.inband:
            opts += ' other-config:disable-in-band=true'
        if self.datapath == 'user':
            opts += ' datapath_type=netdev'
        if self.protocols:
            opts += ' protocols=%s' % self.protocols
        if self.stp:
            opts += ' stp_enable=true'
        opts += ' other-config:dp-desc=%s' % self.name
        # The mark of a bridge of Containernet: mn -c removes only these
        opts += ' external-ids:containernet=%s' % self.name
        if self.lab:
            opts += ' external-ids:containernet-lab=%s' % self.lab
        return opts

    @staticmethod
    def bridgeOwners( name=None ):
        "Return bridge names and their Containernet marks from one OVS query"
        cmd = [ 'ovs-vsctl', '--timeout=5', '--format=json',
                '--columns=name,external_ids', 'find', 'Bridge' ]
        if name:
            cmd.append( 'name=' + name )
        rows = json.loads( errFail( cmd )[ 0 ] )[ 'data' ]
        owners = {}
        for name, ( _kind, entries ) in rows:
            ids = dict( entries )
            owners[ name ] = ( ids.get( 'containernet' ),
                               ids.get( 'containernet-lab', '' ) )
        return owners

    def start( self, controllers ):
        "Start up a new OVS OpenFlow switch using ovs-vsctl"
        if self.inNamespace:
            raise Exception(
                'OVS kernel switch does not work in a namespace' )
        int( self.dpid, 16 )  # DPID must be a hex string
        # Command to add interfaces
        intfs = ''.join( ' -- add-port %s %s' % ( self.deployed_name, intf ) +
                         self.intfOpts( intf )
                         for intf in self.intfList()
                         if self.ports[ intf ] )
        # Command to create controller entries
        clist = [ ( self.deployed_name + c.name, '%s:%s:%d' %
                  ( c.protocol, c.IP(), c.port ) )
                  for c in controllers ]
        if self.listenPort:
            clist.append( ( self.deployed_name + '-listen',
                            'ptcp:%s:127.0.0.1' % self.listenPort ) )
        ccmd = '-- --id=@%s create Controller target=\\"%s\\"'
        if self.reconnectms:
            ccmd += ' max_backoff=%d' % self.reconnectms
        cargs = ' '.join( ccmd % ( name, target )
                          for name, target in clist )
        # Controller ID list
        cids = ','.join( '@%s' % name for name, _target in clist )
        # The new controller records get new UUIDs
        self._uuids = []
        br = self.deployed_name
        owners = self.bridgeOwners( br )
        if br in owners or os.path.exists( '/sys/class/net/' + br ):
            if owners.get( br ) != ( self.name, self.lab ):
                raise Exception( 'Device %s belongs to another network' % br )
            cargs += ' -- --if-exists del-br %s' % br
        # One ovs-vsctl command to rule them all!
        self.vsctl( cargs +
                    ' -- add-br %s' % self.deployed_name +
                    ' -- set bridge %s controller=[%s]' % ( self.deployed_name, cids  ) +
                    self.bridgeOpts() +
                    intfs, check=True )
        if not self.batch:
            self._finishStart()

    def _finishStart( self ):
        "Restore traffic control after Open vSwitch creates the ports."
        for intf in self.intfList():
            self.TCReapply( intf )
        self.started = True

    # This should be ~ int( quietRun( 'getconf ARG_MAX' ) ),
    # but the real limit seems to be much lower
    argmax = 128000

    @classmethod
    def batchStartup( cls, switches, run=errFail ):
        """Batch startup for OVS
           switches: switches to start up
           run: function to run commands (errFail)"""
        info( '...' )
        cmds = 'ovs-vsctl'
        queued = [ switch for switch in switches if switch.commands ]
        for switch in queued:
            for cmd in switch.commands:
                cmd = cmd.strip()
                # Don't exceed ARG_MAX
                if len( cmds ) + len( cmd ) >= cls.argmax:
                    run( cmds, shell=True )
                    cmds = 'ovs-vsctl'
                cmds += ' ' + cmd
        if cmds != 'ovs-vsctl':
            run( cmds, shell=True )
        for switch in queued:
            switch.commands = []
            switch.batch = False
            switch._finishStart()
        return switches

    def stop( self, deleteIntfs=True ):
        """Terminate OVS switch.
           deleteIntfs: delete interfaces? (True)"""
        self._removeBridges( [ self ] )
        super( OVSSwitch, self ).stop( deleteIntfs )

    @classmethod
    def _removeBridges( cls, switches, run=errFail ):
        owners = cls.bridgeOwners()
        owned = [ s.deployed_name for s in switches
                  if owners.get( s.deployed_name ) == ( s.name, s.lab ) ]
        if owned:
            run( [ 'ovs-vsctl', '--timeout=5' ] + [
                arg for br in owned for arg in ( '--', '--if-exists', 'del-br', br ) ] )
            left = set( owned ).intersection( cls.bridgeOwners() )
            if left:
                raise RuntimeError( 'OVS bridges remain: %s' % sorted( left ) )
        for switch in switches:
            switch.started = False

    @classmethod
    def batchShutdown( cls, switches, run=errFail ):
        "Shut down a list of OVS switches"
        cls._removeBridges( switches, run )
        errors = []
        for switch in switches:
            attempt( errors, switch.terminate )
        raiseFailures( errors )
        return switches


OVSKernelSwitch = OVSSwitch


class OVSBridge( OVSSwitch ):
    "OVSBridge is an OVSSwitch in standalone/bridge mode"

    def __init__( self, *args, **kwargs ):
        """stp: enable Spanning Tree Protocol (False)
           see OVSSwitch for other options"""
        kwargs.update( failMode='standalone' )
        OVSSwitch.__init__( self, *args, **kwargs )

        # ip address of this bridge (eg. 10.10.0.1/24)
        self.ip = kwargs.get('ip')

    def start( self, controllers ):
        "Start bridge, ignoring controllers argument"
        OVSSwitch.start( self, controllers=[] )

    def _finishStart( self ):
        "Wait for bridge creation before assigning its host address."
        if self.ip:
            errFail( [ 'ip', 'address', 'add', self.ip, 'dev', self.deployed_name ] )
            errFail( [ 'ip', 'link', 'set', self.deployed_name, 'up' ] )
        super()._finishStart()

    def connected( self ):
        "Are we forwarding yet?"
        return self.forwarding()


class Controller( Node ):
    "A Controller is a Node that is running an OpenFlow controller."

    def __init__( self, name, inNamespace=False, command='ovs-testcontroller',
                  cargs='ptcp:%d', cdir=None, ip="127.0.0.1",
                  port=None, protocol='tcp', verbose=False, **params ):
        """ip: the address for the switches. With the default, the port of
             an Open vSwitch controller is only on the loopback address,
             else on all addresses. Another command= gets cargs unchanged
           port: the listen port, by default defaultPort()"""
        self.command = command
        self.cargs = '-v ' + cargs if verbose else cargs
        self.cdir = cdir
        # Accept 'ip:port' syntax as shorthand
        if ':' in ip:
            ip, port = ip.split( ':' )
            port = int( port )
        self.ip = ip
        self.protocol = protocol
        Node.__init__( self, name, inNamespace=inNamespace,
                       ip=ip, **params  )
        self.port = port if port is not None else self.defaultPort()
        self.checkListening()

    def defaultPort( self ):
        """The default port: 6653, in a lab with an id a port of its own,
           16653 + the id as a number in base 36"""
        return 16653 + int( self.lab, 36 ) if self.lab else 6653

    def checkListening( self ):
        "Make sure no controllers are running on our port"
        if self.connects( self.ip, self.port ):
            servers = self.cmd( "ss -tlnp 'sport = :%d'" % self.port )
            raise Exception( "Please shut down the controller which is"
                             " running on port %d:\n" % self.port +
                             servers )

    def connects( self, ip, port ):
        "Return whether a TCP connection from our namespace to ip:port works"
        # bash connects through /dev/tcp, in the namespace of this node
        return 'Connected' in self.cmd(
            "timeout 5 bash -c 'exec 3<>/dev/tcp/%s/%d' 2>/dev/null "
            "&& echo Connected" % ( ip, port ) )

    def start( self ):
        """Start <controller> <args> on controller.
           Log to /var/log/mininet/cN.log, in a lab with an id
           /var/log/mininet/<id>.cN.log"""
        pathCheck( self.command )
        cout = LOGDIR + '/' + self.labName + '.log'
        self.cmd( 'mkdir -p ' + LOGDIR )
        if self.cdir is not None:
            self.cmd( 'cd ' + self.cdir )
        cargs = self.cargs % self.port
        # Another program may not know ptcp:port:address
        if ( os.path.basename( self.command ) in
             ( 'ovs-testcontroller', 'ovs-controller', 'test-controller' ) and
             self.cargs.endswith( 'ptcp:%d' ) and self.IP() == '127.0.0.1' ):
            cargs += ':127.0.0.1'
        self.cmd( self.command + ' ' + cargs +
                  ' 1>' + cout + ' 2>' + cout + ' &' )

    def IP( self, intf=None ):
        "Return IP address of the Controller"
        if self.intfs:
            ip = Node.IP( self, intf )
        else:
            ip = self.ip
        return ip

    def __repr__( self ):
        "More informative string representation"
        return '<%s %s: %s:%s pid=%s> ' % (
            self.__class__.__name__, self.name,
            self.IP(), self.port, self.pid )

    @classmethod
    def isAvailable( cls ):
        "Is controller available?"
        return which( 'ovs-testcontroller' )


class OVSController( Controller ):
    "Open vSwitch controller"
    def __init__( self, name, **kwargs ):
        kwargs.setdefault( 'command', self.isAvailable() or
                           'ovs-controller' )
        Controller.__init__( self, name, **kwargs )

    @classmethod
    def isAvailable( cls ):
        return (which( 'ovs-controller' ) or
                which( 'test-controller' ) or
                which( 'ovs-testcontroller' ))

class RemoteController( Controller ):
    "Controller running outside of Mininet's control."

    _managed = False

    def __init__( self, name, ip='127.0.0.1',
                  port=None, **kwargs):
        """Init.
           name: name to give controller
           ip: the IP address where the remote controller is
           listening
           port: the port where the remote controller is listening"""
        Controller.__init__( self, name, ip=ip, port=port, **kwargs )

    def start( self ):
        "Overridden to do nothing."
        return

    def defaultPort( self ):
        "None: checkListening() probes the usual ports"
        return None

    def checkListening( self ):
        "Without a port=, look for the controller on the usual ports"
        if self.port is not None:
            return
        for port in 6653, 6633:
            if self.isListening( self.ip, port ):
                self.port = port
                info( "Connecting to remote controller"
                      " at %s:%d\n" % ( self.ip, self.port ))
                return
        self.port = 6653
        warn( 'No remote controller found at %s, using port %d\n' %
              ( self.ip, self.port ) )

    def isListening( self, ip, port ):
        "Check if a remote controller is listening at a specific ip and port"
        return self.connects( ip, port )


DefaultControllers = ( Controller, OVSController )


def findController( controllers=DefaultControllers ):
    "Return first available controller from list, if any"
    for controller in controllers:
        if controller.isAvailable():
            return controller
    return None


def DefaultController( name, controllers=DefaultControllers, **kwargs ):
    "Find a controller that is available and instantiate it"
    controller = findController( controllers )
    if not controller:
        raise Exception( 'Could not find a default OpenFlow controller' )
    return controller( name, **kwargs )


def NullController( *_args, **_kwargs ):
    "Nonexistent controller - simply returns None"
    return None


def parse_build_output(output):
    output_str = ""
    for line in output:
        for item in line.values():
            output_str += str(item)
    return output_str


__getattr__ = removedAttr( __name__ )
