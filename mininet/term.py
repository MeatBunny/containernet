"""
Terminal creation and cleanup.
Utility functions to run a terminal (connected via socat(1)) on each host.

Requires socat(1) and xterm(1).
"""

from glob import glob
from os import ( environ, close, remove, waitid, P_PID, WEXITED, WNOHANG,
                 WNOWAIT )
from os.path import exists, expanduser
from subprocess import Popen, PIPE, DEVNULL
from tempfile import mkstemp
from time import sleep, time

from mininet.log import error
from mininet.util import quietRun, errRun

# sudo sets HOME to the home of root, so X programs of root do not find
# the X cookie that "ssh -X" puts into ~/.Xauthority of the user
if 'SUDO_USER' in environ and 'XAUTHORITY' not in environ:
    xauthority = expanduser( '~%s/.Xauthority' % environ[ 'SUDO_USER' ] )
    if exists( xauthority ):
        environ[ 'XAUTHORITY' ] = xauthority

def tunnelX11( node, display=None):
    """Create an X11 tunnel from node:6000 to the root host
       display: display on root host (optional)
       returns: node $DISPLAY, Popen object for tunnel"""
    if display is None and 'DISPLAY' in environ:
        display = environ[ 'DISPLAY' ]
    if display is None:
        error( "Error: Cannot connect to display\n" )
        return None, None
    host, screen = display.split( ':' )
    # Unix sockets should work
    if not host or host == 'unix':
        # GDM3 doesn't put credentials in .Xauthority,
        # so allow root to just connect
        quietRun( 'xhost +si:localuser:root' )
        return display, None
    else:
        # Create a tunnel for the TCP connection
        port = 6000 + int( float( screen ) )
        connection = r'TCP\:%s\:%s' % ( host, port )
        cmd = [ "socat", "TCP-LISTEN:%d,fork,reuseaddr" % port,
                "EXEC:'mnexec -a 1 socat STDIO %s'" % connection ]
    # The tunnel connects from the PID 1 of the machine. A node with
    # privatePids has its own PID 1, so the tunnel runs only in the
    # network namespace of the node.
    if getattr( node, 'privatePids', False ):
        tunnel = node.popen(
            cmd, mncmd=[ 'mnexec', '-d', 'nsenter', '-t', str( node.pid ),
                         '-n' ] )
    else:
        tunnel = node.popen( cmd )
    # The caller starts its X client at once, and a client that finds no
    # tunnel yet cannot open the display. Wait until the port listens in
    # the node, or until the tunnel ends, for example on a port in use.
    # WNOWAIT leaves an ended tunnel to its Popen object.
    end = time() + 5
    while ( tunnel and time() < end and not listening( node.pid, port ) and
            not waitid( P_PID, tunnel.pid, WEXITED | WNOHANG | WNOWAIT ) ):
        sleep( .01 )
    return 'localhost:' + screen, tunnel

def listening( pid, port ):
    "Does a TCP socket listen on port in the network namespace of pid?"
    for name in 'tcp', 'tcp6':
        try:
            with open( '/proc/%d/net/%s' % ( pid, name ) ) as f:
                lines = f.readlines()[ 1: ]
        except OSError:
            continue
        for line in lines:
            # The local address ends with the port in hex, 0A is LISTEN
            local, state = line.split()[ 1 ], line.split()[ 3 ]
            if state == '0A' and local.endswith( ':%04X' % port ):
                return True
    return False

def x11Env( node, display=None ):
    """The environment of an X client of the node, None for the default.
       A node with privatePids has its own host name. The cookie of a TCP
       display on the machine, as "ssh -X" makes it, is filed under the
       host name of the machine, so the client finds none. It gets a copy
       of the cookie for any host name in a file of its own, which
       cleanUpScreens() removes."""
    display = display or environ.get( 'DISPLAY', '' )
    if ( not getattr( node, 'privatePids', False ) or
         display.split( ':' )[ 0 ] in ( '', 'unix' ) ):
        return None
    out = errRun( [ 'xauth', 'nlist', display ] )[ 0 ]
    # The family ffff of a cookie matches any address
    cookies = ''.join( 'ffff' + line[ 4: ] + '\n'
                       for line in out.splitlines() )
    if not cookies:
        return None
    fd, path = mkstemp( prefix='mn-xauth-', dir='/tmp' )
    close( fd )
    Popen( [ 'xauth', '-f', path, 'nmerge', '-' ], stdin=PIPE,
           stdout=DEVNULL, stderr=DEVNULL,
           universal_newlines=True ).communicate( cookies )
    return dict( environ, XAUTHORITY=path )

def makeTerm( node, title='Node', term='xterm', display=None, cmd=None ):
    """Create an X11 tunnel to the node and start up a terminal.
       node: Node object
       title: base title
       term: 'xterm'
       cmd: the command in the terminal, by default bash, and the shell
       of a Docker host
       returns: two Popen objects, tunnel and terminal"""
    title = '"%s: %s"' % ( title, node.name )
    if not node.inNamespace:
        title += ' (root)'
    cmds = {
        'xterm': [ 'xterm', '-title', title, '-display' ]
    }
    if term not in cmds:
        error( 'invalid terminal type: %s\n' % term )
        return []
    # Docker Hosts don't have DISPLAY. So instead of
    # X11 tunnel, we use terminals from outside Docker
    from mininet.node import Docker
    if isinstance( node, Docker ):
        if not node._is_container_running():
            return []
        if display is None:
            cmds[ term ] = cmds[ term ][:-1]
        else:
            cmds[ term ].append(display)
        cmds[term].append('-e')
        from subprocess import Popen, PIPE
        term = Popen( cmds[ term ] +
                      [ 'env TERM=ansi docker exec -it %s.%s %s' % (
                          node.dnameprefix, node.name, cmd or node.dshell ) ],
                      stdout=PIPE, stdin=PIPE, stderr=PIPE )
        if term:
            return [ term ]
        # Failover alternative for Docker
        # host = None --> Needs docker interface
        # port = 6000
        # from mininet.log import warn
        # warn('Warning: Docker Exec Failed. Trying TCP Connection for Terminal\n')
        # pipe = node.popen( [ 'socat', 'TCP-LISTEN:%d,fork,reuseaddr' % port,
        #     'EXEC:\'%s\',pty,stderr,setsid,sigint,sane' % cmd ] );
        # term = Popen( cmds[ term ] +
        #     [ 'socat FILE:`tty`,raw,echo=0 TCP:%s:%s' % (
        #      host, port ) ], stdout=PIPE, stdin=PIPE, stderr=PIPE )
        # return [ pipe, term ] if pipe else [ term ]
        return []
    env = x11Env( node, display )
    display, tunnel = tunnelX11( node, display )
    if display is None:
        return []
    term = node.popen( cmds[ term ] + [ display, '-e',
                       'env TERM=ansi %s' % ( cmd or 'bash' ) ],
                       env=env )
    return [ tunnel, term ] if tunnel else [ term ]

def runX11( node, cmd ):
    "Run an X11 client on a node"
    _display, tunnel = tunnelX11( node )
    if _display is None:
        return []
    popen = node.popen( cmd, env=x11Env( node ) )
    return [ tunnel, popen ]

def cleanUpScreens():
    "Remove moldy socat X11 tunnels and the cookie files of x11Env()."
    errRun( "pkill -9 -f mnexec.*socat" )
    for path in glob( '/tmp/mn-xauth-*' ):
        remove( path )

def makeTerms( nodes, title='Node', term='xterm' ):
    """Create terminals.
       nodes: list of Node objects
       title: base title for each
       returns: list of created tunnel/terminal processes"""
    terms = []
    for node in nodes:
        terms += makeTerm( node, title, term )
    return terms
