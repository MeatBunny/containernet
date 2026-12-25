"Utility functions for Mininet."

import codecs
import json
import os
import re
import socket

from fcntl import fcntl, flock, F_GETFL, F_SETFL, LOCK_EX, LOCK_NB
from functools import partial
from os import O_NONBLOCK
from resource import getrlimit, setrlimit, RLIMIT_NPROC, RLIMIT_NOFILE
from select import poll, POLLIN, POLLHUP
from subprocess import Popen, PIPE, STDOUT
from sys import exit  # pylint: disable=redefined-builtin
from time import monotonic, sleep
from zlib import crc32

from mininet.log import output, info, error, warn, debug

# pylint: disable=too-many-arguments


getincrementaldecoder = partial( codecs.getincrementaldecoder( 'utf-8' ),
                                 errors='replace' )


# Command execution support

# pylint doesn't understand explicit type checking
# pylint: disable=maybe-no-member

# This is a bit complicated, but it enables us to
# monitor command output as it is happening

# pylint: disable=too-many-branches,too-many-statements
def errRun( *cmd, **kwargs ):
    """Run a command and return stdout, stderr and return code
       cmd: string or list of command and args
       stderr: STDOUT to merge stderr with stdout
       shell: run command using shell
       echo: monitor output to console"""
    # By default we separate stderr, don't run in a shell, and don't echo
    stderr = kwargs.get( 'stderr', PIPE )
    shell = kwargs.get( 'shell', False )
    echo = kwargs.get( 'echo', False )
    if echo:
        # cmd goes to stderr, output goes to stdout
        info( cmd, '\n' )
    if len( cmd ) == 1:
        cmd = cmd[ 0 ]
    # Allow passing in a list or a string
    if isinstance( cmd, str ) and not shell:
        cmd = cmd.split( ' ' )
        cmd = [ str( arg ) for arg in cmd ]
    elif isinstance( cmd, list ) and shell:
        cmd = " ".join( arg for arg in cmd )
    debug( '*** errRun:', cmd, '\n' )
    popen = Popen( cmd, stdout=PIPE, stderr=stderr, shell=shell )
    poller = poll()
    streams = {}
    for stream in ( popen.stdout, popen.stderr ):
        if stream:
            poller.register( stream, POLLIN )
            streams[ stream.fileno() ] = stream, getincrementaldecoder()
    out, err = '', ''
    while streams:
        for fd, _event in poller.poll():
            stream, decoder = streams[ fd ]
            # A buffered read can wait for more data while the other pipe fills.
            raw = os.read( fd, 4096 )
            data = decoder.decode( raw, final=not raw )
            if echo:
                output( data )
            if stream is popen.stdout:
                out += data
            else:
                err += data
            if not raw:
                poller.unregister( fd )
                del streams[ fd ]

    returncode = popen.wait()
    # Python 3 complains if we don't explicitly close these
    popen.stdout.close()
    if stderr == PIPE:
        popen.stderr.close()
    debug( out, err, returncode )
    return out, err, returncode
# pylint: enable=too-many-branches

def errFail( *cmd, **kwargs ):
    "Run a command using errRun and raise exception on nonzero exit"
    out, err, ret = errRun( *cmd, **kwargs )
    if ret:
        raise Exception( "errFail: %s failed with return code %s: %s"
                         % ( cmd, ret, err ) )
    return out, err, ret

def quietRun( cmd, **kwargs ):
    "Run a command and return merged stdout and stderr"
    return errRun( cmd, stderr=STDOUT, **kwargs )[ 0 ]

def which(cmd, **kwargs ):
    "Run a command and return merged stdout and stderr"
    out, _, ret = errRun( ["which", cmd], stderr=STDOUT, **kwargs )
    return out.rstrip() if ret == 0 else None

# pylint: enable=maybe-no-member

def versionTuple( version ):
    "Return a version string such as '2.17.9' as a tuple of numbers"
    return tuple( int( n ) for n in version.split( '.' ) )

def isShellBuiltin( cmd ):
    "Return True if cmd is a bash builtin."
    if isShellBuiltin.builtIns is None:
        isShellBuiltin.builtIns = set(quietRun( 'bash -c enable' ).split())
    space = cmd.find( ' ' )
    if space > 0:
        cmd = cmd[ :space]
    return cmd in isShellBuiltin.builtIns


isShellBuiltin.builtIns = None


# Interface management
#
# Interfaces are managed as strings which are simply the
# interface names, of the form 'nodeN-ethM' (see canonicalIntfName()).
#
# To connect nodes, we create a pair of veth interfaces, and then place them
# in the pair of nodes that we want to communicate. We then update the node's
# list of interfaces and connectivity map.
#
# For the kernel datapath, switch interfaces
# live in the root namespace and thus do not have to be
# explicitly moved.

# Linux takes interface names of at most 15 characters (IFNAMSIZ - 1)
IFNAMELEN = 15

# The tag of each node name that is too long for nodeN-ethM
intfTags = {}

def canonicalIntfName( name, n ):
    """Return the default name of interface n of the node name: name-ethN.
       If that has more than IFNAMELEN characters, the first 4 characters
       of name and a tag of 4 hex digits replace name. The tag is the low
       16 bits of the CRC-32 of name. If another name of this process has
       that tag, the CRC-32 of name/1, name/2 ... gives the tag."""
    suffix = '-eth%d' % n
    if len( name + suffix ) <= IFNAMELEN:
        return name + suffix
    if name not in intfTags:
        used, key, salt = set( intfTags.values() ), name, 0
        while True:
            tag = '%04x' % ( crc32( key.encode() ) & 0xffff )
            if tag not in used:
                break
            salt += 1
            key = '%s/%d' % ( name, salt )
        intfTags[ name ] = tag
    # From port 1000 on, the name keeps only 3 characters
    keep = min( 4, IFNAMELEN - 4 - len( suffix ) )
    return name[ :keep ] + intfTags[ name ] + suffix


def systemdRunning():
    "Use the same manager check for lab startup, control and recovery."
    return os.path.isdir( '/run/systemd/system' )


def checkLab( lab ):
    "Return lab, the id of a lab: empty, or two characters of a-z and 0-9"
    # Keep io reserved for compatibility with the old flat cgroup layout.
    if ( not isinstance( lab, str ) or
         not re.fullmatch( '([a-z0-9]{2})?', lab ) or lab == 'io' ):
        raise Exception( 'lab id %r: give two characters of a-z and 0-9, '
                         'other than io' % ( lab, ) )
    return lab


def labGroup( lab ):
    "Return the device group of a lab: the bytes cn and the id, or 0"
    return ( int.from_bytes( b'cn' + lab.encode(), 'big' )
             if checkLab( lab ) else 0 )


class LabInUse( Exception ):
    "Another process runs a lab with this id"


_heldLabs = {}  # lab -> the lock that the next lockLab( lab ) takes over


def lockLab( lab, hold=False ):
    """Return the lock of a lab: a file that only root can open. The
       kernel frees the lock when the process ends, the file stays.
       hold: share a named lab lock with the next call in this process"""
    lock = _heldLabs.pop( lab, None )
    if lock:
        return lock
    ensureRoot()
    # /proc/1/root: the nested deployment shares the devices of the machine,
    # but not its /run.
    lock = open( '/proc/1/root/run/containernet-lab-%s.lock' % checkLab( lab ),
                 'w', opener=partial( os.open, mode=0o600 ) )
    try:
        flock( lock, LOCK_EX | LOCK_NB )
    except BlockingIOError:
        lock.close()
        raise LabInUse( 'a lab %s runs already' % (
            'with the id ' + lab if lab else 'without an id' ) ) from None
    if hold and lab:
        # The CLI must still own its id during cleanup after a failed start.
        _heldLabs[ lab ] = open( os.dup( lock.fileno() ), 'w' )
    return lock


_vethSeq = 0


def _tempVethName( side, lab='' ):
    """Return a unique temporary veth name matching cnxv* for NetworkManager
       without colliding with addExternal()'s cnxv<n>[ab] names. A lab
       with an id has it in front: lab.cnxvl<n>a"""
    global _vethSeq
    while True:
        name = '%scnxvl%d%s' % ( lab + '.' if lab else '', _vethSeq, side )
        _vethSeq += 1
        if not os.path.exists( '/sys/class/net/' + name ):
            return name


def ifindex( name ):
    "A missing device and an unreadable device are different outcomes."
    try:
        with open( '/sys/class/net/%s/ifindex' % name ) as file:
            return file.read().strip()
    except FileNotFoundError:
        return None
    except OSError:
        # A veth can unregister between open and read. Confirm it vanished.
        if any( dev == name for _, dev in socket.if_nameindex() ):
            raise
        return None


def deleteLink( name, node=None, runCmd=None, index=None ):
    "Verify removal, including when deleting a veth peer already did the work."
    if node is not None and node.inNamespace:
        if not node.netAlive():
            return
        _, err, _ = node.netRun( [ 'ip', 'link', 'del', name ] )
        out, detail, code = node.netRun( [ 'ip', '-j', 'link', 'show' ] )
        if code:
            raise RuntimeError( 'Cannot verify %s: %s' % ( name, detail.strip() ) )
    elif runCmd:
        err = runCmd( 'ip link del ' + name )
        out = runCmd( 'ip -j link show' )
    else:
        current = ifindex( name )
        if current is None or ( index is not None and index != current ):
            return
        _, err, _ = errRun( [ 'ip', 'link', 'del', name ] )
        if ifindex( name ) != current:
            return
        raise RuntimeError( 'Cannot delete %s: %s' % ( name, err.strip() ) )
    if any( dev[ 'ifname' ] == name for dev in json.loads( out ) ):
        raise RuntimeError( 'Cannot delete %s: %s' % ( name, err.strip() ) )


def makeIntfPair( intf1, intf2, addr1=None, addr2=None, node1=None, node2=None,
                  deleteIntfs=True, runCmd=None ):
    """Make a veth pair connnecting new interfaces intf1 and intf2
       intf1: name for interface 1
       intf2: name for interface 2
       addr1: MAC address for interface 1 (optional)
       addr2: MAC address for interface 2 (optional)
       node1: home node for interface 1 (optional)
       node2: home node for interface 2 (optional)
       deleteIntfs: delete intfs before creating them
       runCmd: function to run shell commands (quietRun)
       raises Exception on failure"""

    """
        Containernet: Major changes in this method
        The problem here is that we can not add a link to another
        netns within a Docker container since it does not know
        the other process (process not found error).
        So we have to do it different:
        We create the veth pair inside the default netns using temporary
        unique cnxvl* names for namespace-bound endpoints, then atomically
        move and rename each endpoint into its target namespace so names
        such as eth0 never collide in the root namespace or race
        NetworkManager.
    """
    # runCmd runs in the default namespace of the server of both nodes
    # (default: this host)
    sh = runCmd or partial( quietRun, shell=True )
    ns1 = node1 is not None and getattr( node1, 'inNamespace', False )
    ns2 = node2 is not None and getattr( node2, 'inNamespace', False )

    if deleteIntfs:
        # Delete any old interfaces with the same names without touching
        # root-namespace devices for endpoints that belong to a node netns
        deleteLink( intf1, node1, runCmd )
        deleteLink( intf2, node2, runCmd )

    # Both ends carry the device group of the lab of node1
    lab = getattr( node1, 'lab', '' )
    tmp1 = _tempVethName( 'a', lab ) if ns1 else intf1
    tmp2 = _tempVethName( 'b', lab ) if ns2 else intf2

    spec1 = 'name %s' % tmp1
    if addr1 is not None:
        spec1 += ' address %s' % addr1
    spec2 = 'name %s' % tmp2
    if addr2 is not None:
        spec2 += ' address %s' % addr2
    if lab:
        spec1 += ' group %d' % labGroup( lab )
        spec2 += ' group %d' % labGroup( lab )

    cmdOutput = sh( 'ip link add %s type veth peer %s' % ( spec1, spec2 ) )
    if cmdOutput:
        raise Exception( "Error creating interface pair (%s,%s): %s " %
                         ( intf1, intf2, cmdOutput ) )
    try:
        if node1 is not None:
            moveIntf( tmp1, node1, runCmd=runCmd or quietRun,
                      newName=intf1 if ns1 else None )
        if node2 is not None:
            moveIntf( tmp2, node2, runCmd=runCmd or quietRun,
                      newName=intf2 if ns2 else None )
    except Exception:
        try:
            deleteLink( tmp1, runCmd=runCmd )
        finally:
            deleteLink( tmp2, runCmd=runCmd )
        raise

def retry( retries, delaySecs, fn, *args, **keywords ):
    """Try something several times before giving up.
       n: number of times to retry
       delaySecs: wait this long between tries
       fn: function to call
       args: args to apply to function call"""
    tries = 0
    while not fn( *args, **keywords ):
        if tries >= retries:
            raise Exception( '%s: gave up after %i retries' %
                             ( fn.__name__, tries ) )
        sleep( delaySecs )
        tries += 1

def moveIntfNoRetry( intf, dstNode, printError=False, runCmd=quietRun,
                     newName=None ):
    """Move interface to node, without retrying.
       intf: string, interface
        dstNode: destination Node
        printError: if true, print error
        runCmd: function to run shell commands (quietRun)
        newName: optional name to assign inside dstNode's namespace"""
    intf = str( intf )
    # A Docker host takes the PID of its container again: a restarted
    # container has a new one
    refreshPid = getattr( dstNode, '_is_container_running', None )
    if refreshPid:
        refreshPid()
    cmd = 'ip link set %s netns %s' % ( intf, dstNode.pid )
    if newName and newName != intf:
        cmd += ' name ' + newName
    cmdOutput = runCmd( cmd )
    # If ip link set does not produce any output, then we can assume
    # that the link has been moved successfully.
    if cmdOutput:
        if printError:
            error( '*** Error: moveIntf: ' + intf +
                   ' not successfully moved to ' + dstNode.name + ':\n',
                   cmdOutput )
        return False
    return True

def moveIntf( intf, dstNode, printError=True,
              retries=3, delaySecs=0.001, runCmd=quietRun, newName=None ):
    """Move interface to node, retrying on failure.
       intf: string, interface
       dstNode: destination Node
       printError: if true, print error
       runCmd: function to run shell commands (quietRun)
       newName: optional name to assign inside dstNode's namespace"""
    retry( retries, delaySecs, moveIntfNoRetry, intf, dstNode,
           printError=printError, runCmd=runCmd, newName=newName )

# Support for dumping network

def dumpNodeConnections( nodes ):
    "Dump connections to/from nodes."

    def dumpConnections( node ):
        "Helper function: dump connections to node"
        for intf in node.intfList():
            output( ' %s:' % intf )
            if intf.link:
                intfs = [ intf.link.intf1, intf.link.intf2 ]
                intfs.remove( intf )
                output( intfs[ 0 ] )
            else:
                output( ' ' )

    for node in nodes:
        output( node.name )
        dumpConnections( node )
        output( '\n' )

def dumpNetConnections( net ):
    "Dump connections in network"
    nodes = net.controllers + net.switches + net.hosts
    dumpNodeConnections( nodes )

def dumpPorts( switches ):
    "dump interface to openflow port mappings for each switch"
    for switch in switches:
        output( '%s ' % switch.name )
        for intf in switch.intfList():
            port = switch.ports[ intf ]
            output( '%s:%d ' % ( intf, port ) )
        output( '\n' )

# IP and Mac address formatting and parsing

def _colonHex( val, bytecount ):
    """Generate colon-hex string.
       val: input as unsigned int
       bytecount: number of bytes to convert
       returns: chStr colon-hex string"""
    pieces = []
    for i in range( bytecount - 1, -1, -1 ):
        piece = ( ( 0xff << ( i * 8 ) ) & val ) >> ( i * 8 )
        pieces.append( '%02x' % piece )
    chStr = ':'.join( pieces )
    return chStr

def macColonHex( mac ):
    """Generate MAC colon-hex string from unsigned int.
       mac: MAC address as unsigned int
       returns: macStr MAC colon-hex string"""
    return _colonHex( mac, 6 )

def ipStr( ip ):
    """Generate IP address string from an unsigned int.
       ip: unsigned int of form w << 24 | x << 16 | y << 8 | z
       returns: ip address string w.x.y.z"""
    w = ( ip >> 24 ) & 0xff
    x = ( ip >> 16 ) & 0xff
    y = ( ip >> 8 ) & 0xff
    z = ip & 0xff
    return "%i.%i.%i.%i" % ( w, x, y, z )

def ipNum( w, x, y, z ):
    """Generate unsigned int from components of IP address
       returns: w << 24 | x << 16 | y << 8 | z"""
    return ( w << 24 ) | ( x << 16 ) | ( y << 8 ) | z

def ipAdd( i, prefixLen=8, ipBaseNum=0x0a000000 ):
    """Return IP address string from ints
       i: int to be added to ipbase
       prefixLen: optional IP prefix length
       ipBaseNum: option base IP address as int
       returns IP address as string"""
    imax = 0xffffffff >> prefixLen
    # The last address is the broadcast address, but not in a /31 or a /32.
    assert i <= imax - ( prefixLen < 31 ), 'Not enough IP addresses in the subnet'
    mask = 0xffffffff ^ imax
    ipnum = ( ipBaseNum & mask ) + i
    return ipStr( ipnum )

def ipParse( ip ):
    "Parse an IP address and return an unsigned int."
    args = [ int( arg ) for arg in ip.split( '.' ) ]
    while len(args) < 4:
        args.insert( len(args) - 1, 0 )
    return ipNum( *args )

def netParse( ipstr ):
    """Parse an IP network specification, returning
       address and prefix len as unsigned ints"""
    prefixLen = 0
    if '/' in ipstr:
        ip, pf = ipstr.split( '/' )
        prefixLen = int( pf )
    # if no prefix is specified, set the prefix to 24
    else:
        ip = ipstr
        prefixLen = 24
    return ipParse( ip ), prefixLen

def checkInt( s ):
    "Check if input string is an int"
    try:
        int( s )
        return True
    except ValueError:
        return False

def checkFloat( s ):
    "Check if input string is a float"
    try:
        float( s )
        return True
    except ValueError:
        return False

def makeNumeric( s ):
    "Convert string to int or float if numeric."
    if checkInt( s ):
        return int( s )
    elif checkFloat( s ):
        return float( s )
    else:
        return s

# Popen support

def pmonitor(popens, timeoutms=500, readline=True,
             readmax=1024 ):
    """Monitor dict of hosts to popen objects
       a line at a time
       timeoutms: timeout for poll()
       readline: return single line of output
       yields: host, line/output (if any)
       terminates: when all EOFs received"""
    poller = poll()
    fdToHost = {}
    fdToDecoder = {}
    for host, popen in popens.items():
        fd = popen.stdout.fileno()
        fdToHost[ fd ] = host
        fdToDecoder[ fd ] = getincrementaldecoder()
        poller.register( fd, POLLIN )
        flags = fcntl( fd, F_GETFL )
        fcntl( fd, F_SETFL, flags | O_NONBLOCK )
    # pylint: disable=too-many-nested-blocks
    while popens:
        fds = poller.poll( timeoutms )
        if fds:
            for fd, event in fds:
                host = fdToHost[ fd ]
                decoder = fdToDecoder[ fd ]
                popen = popens[ host ]
                if event & ( POLLIN | POLLHUP ):
                    while True:
                        try:
                            f = popen.stdout
                            # read() returns None when no data waits.
                            line = decoder.decode( f.readline() if readline
                                                   else f.read( readmax ) or b'' )
                        except IOError:
                            line = ''
                        if line == '':
                            break
                        yield host, line
                if event & POLLHUP:
                    poller.unregister( fd )
                    del popens[ host ]
        else:
            yield None, ''

# Other stuff we use
def sysctlTestAndSet( name, limit ):
    """Helper function to set sysctl limits
       limit: an int or a tuple of ints raises each lower field, and a
              string replaces the value"""
    # convert non-directory names into directory names
    if '/' not in name:
        name = '/proc/sys/' + name.replace( '.', '/' )
    # read limit
    with open( name, 'r' ) as readFile:
        oldLimit = readFile.readline()
    if not isinstance( limit, str ):
        old = tuple( map( int, oldLimit.split() ) )
        new = tuple( map( max, old, limit if isinstance( limit, tuple ) else ( limit, ) ) )
        if new == old:
            return
        limit = ' '.join( map( str, new ) )
    with open( name, 'w' ) as writeFile:
        writeFile.write( limit )

def rlimitTestAndSet( name, limit ):
    "Helper function to set rlimits"
    soft, hard = getrlimit( name )
    if soft < limit:
        hardLimit = hard if limit < hard else limit
        setrlimit( name, ( limit, hardLimit ) )

def fixLimits():
    "Fix ridiculously small resource limits."
    debug( "*** Setting resource limits\n" )
    try:
        rlimitTestAndSet( RLIMIT_NPROC, 8192 )
        rlimitTestAndSet( RLIMIT_NOFILE, 16384 )
        # Increase open file limit
        sysctlTestAndSet( 'fs.file-max', 10000 )
        # Increase network buffer space
        sysctlTestAndSet( 'net.core.wmem_max', 16777216 )
        sysctlTestAndSet( 'net.core.rmem_max', 16777216 )
        sysctlTestAndSet( 'net.ipv4.tcp_rmem', ( 10240, 87380, 16777216 ) )
        sysctlTestAndSet( 'net.ipv4.tcp_wmem', ( 10240, 87380, 16777216 ) )
        sysctlTestAndSet( 'net.core.netdev_max_backlog', 5000 )
        # Increase arp cache size
        sysctlTestAndSet( 'net.ipv4.neigh.default.gc_thresh1', 4096 )
        sysctlTestAndSet( 'net.ipv4.neigh.default.gc_thresh2', 8192 )
        sysctlTestAndSet( 'net.ipv4.neigh.default.gc_thresh3', 16384 )
        # Increase routing table size
        sysctlTestAndSet( 'net.ipv4.route.max_size', 32768 )
        # Increase number of PTYs for nodes
        sysctlTestAndSet( 'kernel.pty.max', 20000 )
    # pylint: disable=broad-except
    except Exception:
        warn( "*** Error setting resource limits. "
              "Mininet's performance may be affected.\n" )
    # pylint: enable=broad-except


def mountCgroups():
    "Deprecated. Local workloads check delegation when they start."
    from warnings import warn as deprecated
    deprecated( 'mountCgroups() is deprecated. Nodes check cgroup v2 at startup.',
                DeprecationWarning, stacklevel=2 )


def natural( text ):
    "To sort sanely/alphabetically: sorted( l, key=natural )"
    def num( s ):
        "Convert text segment to int if necessary"
        return int( s ) if s.isdigit() else s
    return [  num( s ) for s in re.split( r'(\d+)', str( text ) ) ]

def naturalSeq( t ):
    "Natural sort key function for sequences"
    return [ natural( x ) for x in t ]

def numCores():
    "Returns number of CPU cores based on /proc/cpuinfo"
    if hasattr( numCores, 'ncores' ):
        return numCores.ncores
    try:
        numCores.ncores = int( quietRun('grep -c processor /proc/cpuinfo') )
    except ValueError:
        return 0
    return numCores.ncores

def irange(start, end):
    """Inclusive range from start to end (vs. Python insanity.)
       irange(1,5) -> 1, 2, 3, 4, 5"""
    return range( start, end + 1 )

def custom( cls, **params ):
    "Returns customized constructor for class cls."
    # Note: we may wish to see if we can use functools.partial() here
    # and in customConstructor
    def customized( *args, **kwargs):
        "Customized constructor"
        kwargs = kwargs.copy()
        kwargs.update( params )
        return cls( *args, **kwargs )
    customized.__name__ = 'custom(%s,%s)' % ( cls, params )
    return customized

def splitArgs( argstr ):
    """Split argument string into usable python arguments
       argstr: argument string with format fn,arg2,kw1=arg3...
       returns: fn, args, kwargs"""
    split = argstr.split( ',' )
    fn = split[ 0 ]
    params = split[ 1: ]
    # Convert int and float args; removes the need for function
    # to be flexible with input arg formats.
    args = [ makeNumeric( s ) for s in params if '=' not in s ]
    kwargs = {}
    for s in [ p for p in params if '=' in p ]:
        key, val = s.split( '=', 1 )
        kwargs[ key ] = makeNumeric( val )
    return fn, args, kwargs


# The common parts that 4.0 removed. README-beta.md lists all of them.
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
    'mininet.node.UserSwitch': 'Use OVSSwitch.',
    'mininet.node.IVSSwitch': 'Use OVSSwitch.',
    'mininet.node.NOX': 'Use RemoteController or Controller( command=... ).',
    'mininet.node.Ryu': 'Use RemoteController or Controller( command=... ).',
    'mininet.link.TCULink': 'Use TCLink.',
}

def removed( name ):
    "Return the error text for a removed part, or None"
    if name not in REMOVED:
        return None
    return ( '%s was removed in Containernet 4.0. %s See "Removed parts '
             'and their replacements" in README-beta.md.' %
             ( name, REMOVED[ name ] ) )

def removedAttr( module ):
    "Return a module __getattr__ that names the replacement of a removed class"
    def getattr_( name ):
        text = removed( '%s.%s' % ( module, name ) )
        # "from module import name" keeps the text of an ImportError only
        if text:
            raise ImportError( text, name=module )
        raise AttributeError( 'module %r has no attribute %r' %
                              ( module, name ) )
    return getattr_

def customClass( classes, argStr, option=None ):
    """Return customized class based on argStr
    The args and key/val pairs in argStr will be automatically applied
    when the generated class is later used.
    option: the option of mn, for the text of a removed choice
    """
    cname, args, kwargs = splitArgs( argStr )
    cls = classes.get( cname, None )
    if not cls:
        raise Exception( removed( '--%s %s' % ( option, cname ) ) or
                         "error: %s is unknown - please specify one of %s" %
                         ( cname, classes.keys() ) )
    if not args and not kwargs:
        return cls

    return specialClass( cls, append=args, defaults=kwargs )

def specialClass( cls, prepend=None, append=None,
                  defaults=None, override=None ):
    """Like functools.partial, but it returns a class
       prepend: arguments to prepend to argument list
       append: arguments to append to argument list
       defaults: default values for keyword arguments
       override: keyword arguments to override"""

    if prepend is None:
        prepend = []

    if append is None:
        append = []

    if defaults is None:
        defaults = {}

    if override is None:
        override = {}

    class CustomClass( cls ):
        "Customized subclass with preset args/params"
        def __init__( self, *args, **params ):
            newparams = defaults.copy()
            newparams.update( params )
            newparams.update( override )
            cls.__init__( self, *( list( prepend ) + list( args ) +
                                   list( append ) ),
                          **newparams )

    CustomClass.__name__ = '%s%s' % ( cls.__name__, defaults )
    return CustomClass


def buildTopo( topos, topoStr ):
    """Create topology from string with format (object, arg1, arg2,...).
    input topos is a dict of topo names to constructors, possibly w/args.
    """
    topo, args, kwargs = splitArgs( topoStr )
    if topo not in topos:
        raise Exception( 'Invalid topo name %s' % topo )
    return topos[ topo ]( *args, **kwargs )

def ensureRoot():
    """Ensure that we are running as root.

    Probably we should only sudo when needed as per Big Switch's patch.
    """
    if os.getuid() != 0:
        error( '*** Mininet must run as root.\n' )
        exit( 1 )

def waitListening( client=None, server='127.0.0.1', port=80, timeout=None ):
    """Wait until server is listening on port.
       returns True if server is listening"""
    runCmd = ( client.cmd if client else
               partial( quietRun, shell=True ) )
    # The container image may lack bash or a timeout with fractional seconds.
    if hasattr( client, 'dshell' ) and ( timeout or client.dshell != 'bash' ):
        runCmd = client.netCmd
    # pylint: disable=maybe-no-member
    serverIP = server if isinstance( server, str ) else server.IP()
    # bash connects through /dev/tcp, in the namespace of the client
    cmd = ( "bash -c 'exec 3<>/dev/tcp/%s/%s' 2>&1 && echo Connected" %
            ( serverIP, port ) )
    # Polls every 0.1 s, with one dot for each 0.5 s of the wait
    polls = 0
    deadline = monotonic() + timeout if timeout else None
    while True:
        probe = cmd
        if deadline is not None:
            left = deadline - monotonic()
            if left <= 0:
                error( 'could not connect to %s on port %d\n' % ( server, port ) )
                return False
            probe = 'timeout %.9f ' % left + cmd
        result = runCmd( probe )
        if 'Connected' in result:
            return True
        if 'No route' in result:
            rtable = runCmd( 'ip route' )
            error( 'no route to %s:\n%s' % ( server, rtable ) )
            return False
        if polls % 5 == 0:
            debug( 'waiting for', server, 'to listen on port', port, '\n' )
            info( '.' )
        sleep( .1 if deadline is None else min( .1, max( 0, deadline - monotonic() ) ) )
        polls += 1
