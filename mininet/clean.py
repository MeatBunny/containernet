"""
Mininet Cleanup
author: Bob Lantz (rlantz@cs.stanford.edu)

Unfortunately, Mininet and OpenFlow (and the Linux kernel)
don't always clean up properly after themselves. Until they do
(or until cleanup functionality is integrated into the Python
code), this script may be used to get rid of unwanted garbage.
It may also get rid of 'false positives', but hopefully
nothing irreplaceable!
"""

from contextlib import ExitStack, suppress
from subprocess import ( Popen, PIPE, DEVNULL, check_output as co,
                         CalledProcessError )
from subprocess import call
import json
import time
import os
import re
import signal
from glob import glob

from mininet.log import info
from mininet.cgroup import cgroupLabs, cleanupLab, ungrouped
from mininet.term import cleanUpScreens
from mininet.node import LOGDIR
from mininet.vm import cleanVMs, vmLabs
from mininet.util import checkLab, labGroup

def sh( cmd ):
    "Print a command and send it to the shell"
    info( cmd + '\n' )
    result = Popen( [ '/bin/sh', '-c', cmd ], stdout=PIPE ).communicate()[ 0 ]
    return result.decode()

def pgrep( *args ):
    "Return the PIDs that pgrep finds with args"
    try:
        return co( ( 'pgrep', ) + args, universal_newlines=True ).split()
    except CalledProcessError:
        return []

def procs( pattern ):
    """Return ( PID, command line ) of each process whose command line
       matches pattern. Anchor the pattern on the program: else it also
       matches a shell with the text in its command line."""
    try:
        out = co( [ 'pgrep', '-af', pattern ], universal_newlines=True )
    except CalledProcessError:
        return []
    return [ line.split( ' ', 1 ) for line in out.splitlines() ]

def nameLab( name ):
    "Return the lab id of a name <id>.<rest>, else empty"
    m = re.match( r'([a-z0-9]{2})\.', name )
    return m.group( 1 ) if m else ''

def logLab( name ):
    "Return the lab id of a log file <id>.<node>.log, else empty"
    # c0.log is the log of c0 of the lab without an id
    m = re.fullmatch( r'([a-z0-9]{2})\..+\.log', name )
    return m.group( 1 ) if m else ''


# The node shells, also the mnexec that waits for a shell with privatePids
SHELL = r'^(mnexec .* )?bash --norc (--noediting )?-is mininet:'

def shells( lab=None ):
    """Return the PIDs of the node shells of lab ("bash --norc ... -is
       mininet:<id>.<node>"). lab: an id, empty for the lab without an
       id, None for all labs"""
    return [ pid for pid, args in procs( SHELL ) if lab is None or
             nameLab( args.rsplit( 'mininet:', 1 )[ 1 ] ) == lab ]

def stopShells( pids, mine ):
    "Walk only trees outside cgroup cleanup. Never escalate by a reused PID."
    with ExitStack() as close:
        handles = []
        while pids:
            parents = [ pid for pid in pids if ungrouped( pid ) ]
            if not parents:
                break
            for pid in parents:
                if pid not in mine:
                    with suppress( ProcessLookupError ):
                        fd = os.pidfd_open( int( pid ) )
                        close.callback( os.close, fd )
                        handles.append( fd )
            pids = pgrep( '-P', ','.join( parents ) )
        if handles:
            for sig in signal.SIGTERM, signal.SIGKILL:
                if sig == signal.SIGKILL:
                    time.sleep( 1 )
                for fd in handles:
                    with suppress( ProcessLookupError ):
                        signal.pidfd_send_signal( fd, sig )

def containers():
    "Return ( ID, lab id ) of each container of Containernet"
    out = co( [ 'docker', 'ps', '-a', '--filter', 'label=com.containernet',
                '--format', '{{.ID}} {{.Label "com.containernet.lab"}}' ],
              universal_newlines=True, stderr=DEVNULL )
    return [ line.partition( ' ' )[ ::2 ] for line in out.splitlines() ]

def bridges():
    "Return ( name, lab id ) of each Open vSwitch bridge of Containernet"
    found = []
    for br in sh( 'ovs-vsctl --timeout=1 list-br' ).split():
        # Only the bridges with the mark of OVSSwitch.bridgeOpts()
        if sh( 'ovs-vsctl --timeout=1 br-get-external-id %s '
               'containernet' % br ).strip():
            found.append( ( br, sh( 'ovs-vsctl --timeout=1 '
                                    'br-get-external-id %s containernet-lab'
                                    % br ).strip() ) )
    return found

def fwRules():
    """Return ( command, table, rule, node ) of each firewall rule of a NAT
       node or a LinuxBridge"""
    return [ ( ipt, table ) + rule
             for ipt, table in ( ( 'iptables', 'nat' ),
                                 ( 'iptables', 'filter' ),
                                 ( 'ip6tables', 'filter' ) )
             for rule in re.findall(
                 r'^-A (.*mininet-(?:nat|lxbr):([^\s"]+).*)$',
                 sh( '%s -t %s -S 2>/dev/null' % ( ipt, table ) ), re.M ) ]

def labs():
    """Return the ids of the labs that a mark shows: a node shell, an Open
       vSwitch bridge, a device group, a firewall rule, a container, an X11
       tunnel or a cookie file"""
    found = { nameLab( args.rsplit( 'mininet:', 1 )[ 1 ] )
              for _pid, args in procs( SHELL ) }
    found |= vmLabs() | cgroupLabs()
    found |= { lab for _br, lab in bridges() }
    found |= { nameLab( node ) for _ipt, _table, _rule, node in fwRules() }
    for group in re.findall( r' group (\d+) ', co(
            [ 'ip', '-o', 'link', 'show' ], universal_newlines=True ) ):
        if int( group ) >> 16 == 0x636e:
            found.add( ( int( group ) & 0xffff ).to_bytes( 2, 'big' ).decode() )
    try:
        found |= { lab for _id, lab in containers() }
    except ( CalledProcessError, OSError ):
        pass  # no container engine
    found |= { args[ 9:11 ] for _pid, args in
               procs( r'^socat -lp[a-z0-9]{2}\.mnx11 ' ) }
    found |= { nameLab( os.path.basename( f ) )
               for f in glob( '/tmp/??.mn-xauth-*' ) }
    return sorted( lab for lab in found
                   if re.fullmatch( '[a-z0-9]{2}', lab ) )

def ancestors():
    "Return the PIDs of this process and of its ancestors"
    pids, pid = [], os.getpid()
    while pid:
        pids.append( str( pid ) )
        with open( '/proc/%d/stat' % pid ) as f:
            # After the name in parentheses: the state, then the parent PID
            pid = int( f.read().rsplit( ')', 1 )[ 1 ].split()[ 1 ] )
    return pids

class Cleanup:
    "Wrapper for cleanup()"

    @classmethod
    def cleanup( cls, lab='' ):
        """Clean up junk which might be left over from old runs;
           do fast stuff before slow dp and link removal!
           lab: the id of the lab, empty for the lab without an id, None
           for all labs
           returns: the ids of the labs that are left"""
        if lab is None:
            for one in [ '' ] + labs():
                cls.cleanLab( one )
            sh( 'rm -rf ' + LOGDIR )
            info( "*** Cleanup complete.\n" )
            return []
        cls.cleanLab( checkLab( lab ) )
        left = labs()
        if left:
            info( "*** The labs with these ids are left: %s. "
                  "mn -c --lab <id> removes one of them.\n" % ' '.join( left ) )
        info( "*** Cleanup complete.\n" )
        return left

    @classmethod
    def cleanLab( cls, lab ):
        "Clean up one lab: an id, or empty for the lab without an id"
        name = 'the lab ' + lab if lab else 'the lab without an id'
        info( "*** Cleaning up %s\n" % name )
        info( "*** Killing the node shells and their processes\n" )
        # A cleanup that a node shell started (h1 mn -c) must not end
        # itself or the shell it runs in, so that it finishes its work
        targets = set( shells( lab ) )
        mine = ancestors() if targets else []
        stopShells( targets, mine )

        cleanupLab( lab )
        cleanVMs( lab )

        # And kill off the sudo mnexec of util/m into these shells
        if targets:
            for pid, args in procs( r'^sudo mnexec (-g \S+ )?-a [0-9]+' ):
                if pid not in mine and re.search( r' -a ([0-9]+)', args )[ 1 ] in targets:
                    with suppress( ProcessLookupError ):
                        os.kill( int( pid ), signal.SIGKILL )

        info( "*** Removing the logs of %s in %s\n" % ( name, LOGDIR ) )
        for path in glob( LOGDIR + '/*' ):
            if logLab( os.path.basename( path ) ) == lab:
                sh( 'rm -rf ' + path )
        if os.path.isdir( LOGDIR ) and not os.listdir( LOGDIR ):
            os.rmdir( LOGDIR )

        info( "*** Removing old X11 tunnels\n" )
        cleanUpScreens( lab )

        info( "***  Removing the OVS bridges of Containernet\n" )
        for br, brLab in bridges():
            if brLab == lab:
                sh( 'ovs-vsctl --timeout=1 --if-exists del-br ' + br )

        if lab:
            info( "*** Removing the devices of the device group of %s\n"
                  % name )
            group = labGroup( lab )
            links = re.findall( r'^\d+: ([^:@]+)', sh(
                'ip -o link show group %d' % group ), re.M )
            if links:
                sh( 'ip link del group %d' % group )
        else:
            links = cls.cleanNames()

        # A NAT puts its lab side into the run-time zone trusted of
        # firewalld, and only its stop takes it out: take out each removed
        # link, but not an entry of the permanent configuration. Without
        # firewalld, each firewall-cmd would wait 10 s.
        if links and sh( 'systemctl is-active firewalld 2> /dev/null'
                         ).strip() == 'active':
            zone = sh( 'firewall-cmd --zone=trusted --list-interfaces' )
            keep = sh( 'firewall-cmd --permanent --zone=trusted'
                       ' --list-interfaces' )
            removed = set( links ) & set( zone.split() )
            for intf in removed - set( keep.split() ):
                sh( 'firewall-cmd -q --zone=trusted --remove-interface=%s'
                    % intf )

        info( "*** Removing the firewall rules of %s\n" % name )
        for ipt, table, rule, node in fwRules():
            if nameLab( node ) == lab:
                sh( '%s -t %s -D %s' % ( ipt, table, rule ) )

        # Containernet should also cleanup pending Docker
        # Podman waits for the stop timeout before a forced removal kills
        # a container, Docker kills at once. -v removes the anonymous
        # volumes, as Docker.terminate() does. Nothing to do without one.
        try:
            ids = [ cid for cid, cLab in containers() if cLab == lab ]
        except ( CalledProcessError, OSError ):
            ids = []  # no container engine
        if ids:
            call( [ 'docker', 'stop', '-t', '0' ] + ids, stdout=DEVNULL,
                  stderr=DEVNULL )
            call( [ 'docker', 'rm', '-f', '-v' ] + ids, stdout=DEVNULL,
                  stderr=DEVNULL )

    @staticmethod
    def cleanNames():
        """Remove the devices of the lab without an id by their names, in
           the default device group only: the devices of a lab with an id
           are in its own group. Return the removed links foo-ethX."""
        info( "*** Removing all links of the pattern foo-ethX\n" )
        links = sh( "ip link show group default | "
                    "egrep -o '([-_.[:alnum:]]+-eth[[:digit:]]+)'"
                    ).splitlines()
        # Delete blocks of links
        n = 1000  # chunk size
        for i in range( 0, len( links ), n ):
            cmd = ';'.join( 'ip link del %s' % link
                             for link in links[ i : i + n ] )
            sh( '( %s ) 2> /dev/null' % cmd )

        info( "*** Removing the Linux bridges with the mark of LinuxBridge\n" )
        for link in json.loads( sh( 'ip -j link show group default type '
                                    'bridge' ) or '[]' ):
            if link.get( 'ifalias' ) == 'containernet':
                sh( 'ip link del ' + link[ 'ifname' ] )

        info( "*** Removing the veth pairs of addExternal() and makeIntfPair()\n" )
        # One delete removes both ends cnxv<n>a/b or cnxvl<n>a/b
        seen = set()
        for end in re.findall( r'^\d+: (cnxvl?\d+[ab])[@:]',
                               sh( 'ip -o link show group default' ), re.M ):
            pair = end[ :-1 ]
            if pair not in seen:
                seen.add( pair )
                sh( 'ip link del %s 2>/dev/null' % end )
        return links


cleanup = Cleanup.cleanup
