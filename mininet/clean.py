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
from subprocess import ( PIPE, DEVNULL, check_output as co,
                         CalledProcessError )
from subprocess import call
import json
import time
import os
import re
import signal
from glob import glob

from mininet.log import info, warn
from mininet.cgroup import cgroupLabs, cleanupLab, ungrouped
from mininet.term import cleanUpScreens
from mininet.node import LOGDIR, OVSSwitch
from mininet.vm import cleanVMs, vmLabs
from mininet.util import checkLab, labGroup

class CleanupError( RuntimeError ):
    "Cleanup could not remove or verify all targets. Other lab ids are informational."

    def __init__( self, errors, left ):
        self.left = left
        super().__init__( 'Cleanup incomplete: ' + '; '.join( dict.fromkeys( errors ) ) )


def attempt( errors, action, *args, **kwargs ):
    "Keep working on independent resources after a discovery or removal failure."
    try:
        return action( *args, **kwargs )
    except Exception as exc:  # A partial inventory must never count as success.
        if errors is None:
            raise
        detail = str( exc )
        if isinstance( exc, CalledProcessError ) and exc.stderr:
            detail += ': ' + exc.stderr.strip()
        errors.append( detail )
        return []


def sh( cmd ):
    "Run a cleanup command and report any failure to the caller."
    info( cmd + '\n' )
    return co( [ '/bin/sh', '-c', cmd ], text=True, stderr=PIPE )


def pgrep( *args ):
    "Return the PIDs that match, distinguishing no matches from an error."
    try:
        return co( ( 'pgrep', ) + args, text=True, stderr=PIPE ).splitlines()
    except CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return []


def procs( pattern ):
    "Return (PID, command line) for each process matching an anchored pattern."
    return [ line.split( ' ', 1 ) for line in pgrep( '-af', pattern ) ]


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

def stopShells( lab ):
    "Walk only trees outside cgroup cleanup. Never escalate by a reused PID."
    targets = { pid for pid in shells( lab ) if ungrouped( pid ) }
    if not targets:
        return
    # util/m into a switch starts a separate tree outside the node shell.
    parents = targets | { pid for pid, args in procs( r'^sudo mnexec -a [0-9]+' )
                          if args.split()[ 3 ] in targets }
    mine = ancestors()
    with ExitStack() as close:
        handles = []
        while parents:
            for pid in parents:
                if pid not in mine:
                    with suppress( ProcessLookupError ):
                        fd = os.pidfd_open( int( pid ) )
                        close.callback( os.close, fd )
                        handles.append( fd )
            parents = [ pid for pid in pgrep( '-P', ','.join( parents ) )
                        if ungrouped( pid ) ]
        if handles:
            for sig in signal.SIGTERM, signal.SIGKILL:
                if sig == signal.SIGKILL:
                    time.sleep( 1 )
                for fd in handles:
                    with suppress( ProcessLookupError ):
                        signal.pidfd_send_signal( fd, sig )

def containers():
    "Return ( ID, lab id ) of each container of Containernet"
    try:
        out = co( [ 'docker', 'ps', '-a', '--filter', 'label=com.containernet',
                    '--format', '{{.ID}} {{.Label "com.containernet.lab"}}' ],
                  text=True, stderr=PIPE )
    except FileNotFoundError:
        return []  # No container engine installed.
    return [ line.partition( ' ' )[ ::2 ] for line in out.splitlines() ]

def bridges( errors=None ):
    "Return ( name, lab id ) of each Open vSwitch bridge of Containernet"
    try:
        owners = OVSSwitch.bridgeOwners()
    except Exception as exc:  # Other cleanup can proceed without OVS.
        if errors is None:
            warn( 'Skipping OVS bridges: %s\n' % exc )
        else:
            errors.append( 'OVS bridges: %s' % exc )
        return []
    return [ ( name, lab ) for name, ( node, lab ) in owners.items() if node ]

def fwRules( errors=None ):
    "Return each marked firewall rule, even if another table is unavailable."
    found = []
    for ipt, table in ( ( 'iptables', 'nat' ), ( 'iptables', 'filter' ),
                        ( 'ip6tables', 'filter' ) ):
        rules = attempt( errors, sh, '%s -t %s -S' % ( ipt, table ) )
        for rule, node in re.findall( r'^-A (.*mininet-(?:nat|lxbr):([^\s"]+).*)$',
                                      rules or '', re.M ):
            found.append( ( ipt, table, rule, node ) )
    return found


def deviceLabs():
    out = co( [ 'ip', '-o', 'link', 'show' ], text=True, stderr=PIPE )
    return { ( int( group ) & 0xffff ).to_bytes( 2, 'big' ).decode( 'ascii', 'replace' )
             for group in re.findall( r' group (\d+) ', out ) if int( group ) >> 16 == 0x636e }


def _labs( errors, verify=False, lab=None ):
    "Scan marks, including unnamed resources when checking the cleanup result."
    found = set( attempt( errors, vmLabs ) )
    found.update( attempt( errors, deviceLabs ) )
    found.update( owner for _br, owner in bridges( errors ) )
    found.update( nameLab( node ) for _ipt, _table, _rule, node in fwRules( errors ) )
    found.update( owner for _id, owner in attempt( errors, containers ) )
    found.update( args[ 9:11 ] for _pid, args in
                  attempt( errors, procs, r'^socat -lp[a-z0-9]{2}\.mnx11 ' ) )
    found.update( nameLab( os.path.basename( f ) ) for f in glob( '/tmp/??.mn-xauth-*' ) )
    if verify:
        for owner in sorted( found ):
            if lab is None or lab == owner:
                errors.append( 'resources remain for lab ' + ( owner or 'without an id' ) )
    # A caller inside the lab and unmarked cgroup children must survive.
    found.update( nameLab( args.rsplit( 'mininet:', 1 )[ 1 ] )
                  for _pid, args in attempt( errors, procs, SHELL ) )
    found.update( attempt( errors, cgroupLabs ) )
    return sorted( owner for owner in found if re.fullmatch( '[a-z0-9]{2}', owner ) )


def labs():
    "Return the named labs, raising on incomplete discovery."
    errors = []
    left = _labs( errors )
    if errors:
        raise CleanupError( errors, left )
    return left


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
        errors = []
        targets = [ '' ] + _labs( errors ) if lab is None else [ checkLab( lab ) ]
        for one in targets:
            attempt( errors, cls.cleanLab, one, errors )
        if lab is None:
            attempt( errors, sh, 'rm -rf ' + LOGDIR )
        left = _labs( errors, verify=True, lab=lab )
        if left:
            info( "*** The labs with these ids are left: %s. "
                  "mn -c --lab <id> removes one of them.\n" % ' '.join( left ) )
        if errors:
            raise CleanupError( errors, left )
        info( "*** Cleanup complete.\n" )
        return left

    @classmethod
    def cleanLab( cls, lab, errors=None ):
        "Clean up one lab: an id, or empty for the lab without an id"
        name = 'the lab ' + lab if lab else 'the lab without an id'
        info( "*** Cleaning up %s\n" % name )
        info( "*** Killing the node shells and their processes\n" )
        # A cleanup that a node shell started (h1 mn -c) must not end
        # itself or the shell it runs in, so that it finishes its work
        attempt( errors, stopShells, lab )

        attempt( errors, cleanupLab, lab )
        attempt( errors, cleanVMs, lab )

        info( "*** Removing the logs of %s in %s\n" % ( name, LOGDIR ) )
        for path in glob( LOGDIR + '/*' ):
            if logLab( os.path.basename( path ) ) == lab:
                attempt( errors, sh, 'rm -rf ' + path )
        if os.path.isdir( LOGDIR ) and not os.listdir( LOGDIR ):
            attempt( errors, os.rmdir, LOGDIR )

        info( "*** Removing old X11 tunnels\n" )
        attempt( errors, cleanUpScreens, lab )

        info( "***  Removing the OVS bridges of Containernet\n" )
        for br, brLab in bridges( errors ):
            if brLab == lab:
                attempt( errors, sh, 'ovs-vsctl --timeout=1 --if-exists del-br ' + br )

        if lab:
            info( "*** Removing the devices of the device group of %s\n"
                  % name )
            group = labGroup( lab )
            devices = attempt( errors, sh, 'ip -o link show group %d' % group )
            links = re.findall( r'^\d+: ([^:@]+)', devices or '', re.M )
            if links:
                attempt( errors, sh, 'ip link del group %d' % group )
        else:
            links = attempt( errors, cls.cleanNames, errors )

        # A NAT puts its lab side into the run-time zone trusted of
        # firewalld, and only its stop takes it out: take out each removed
        # link, but not an entry of the permanent configuration. Without
        # firewalld, each firewall-cmd would wait 10 s.
        if links:
            attempt( errors, cls.cleanZone, links )

        info( "*** Removing the firewall rules of %s\n" % name )
        for ipt, table, rule, node in fwRules( errors ):
            if nameLab( node ) == lab:
                attempt( errors, sh, '%s -t %s -D %s' % ( ipt, table, rule ) )

        # Containernet should also cleanup pending Docker
        # Podman waits for the stop timeout before a forced removal kills
        # a container, Docker kills at once. -v removes the anonymous
        # volumes, as Docker.terminate() does. Nothing to do without one.
        ids = [ cid for cid, cLab in attempt( errors, containers ) if cLab == lab ]
        if ids:
            try:
                co( [ 'docker', 'stop', '-t', '0' ] + ids, text=True, stderr=PIPE )
            except CalledProcessError as exc:
                warn( 'Docker stop failed, trying forced removal: %s\n' % ( exc.stderr or exc ) )
            attempt( errors, co, [ 'docker', 'rm', '-f', '-v' ] + ids, text=True, stderr=PIPE )

    @staticmethod
    def cleanZone( links ):
        if call( [ 'systemctl', 'is-active', '--quiet', 'firewalld' ], stderr=DEVNULL ):
            return
        zone = sh( 'firewall-cmd --zone=trusted --list-interfaces' )
        keep = sh( 'firewall-cmd --permanent --zone=trusted --list-interfaces' )
        for intf in ( set( links ) & set( zone.split() ) ) - set( keep.split() ):
            sh( 'firewall-cmd -q --zone=trusted --remove-interface=%s' % intf )

    @staticmethod
    def cleanNames( errors=None ):
        "Match complete names in the default group, never peer names or aliases."
        links = []
        devices = json.loads( sh( 'ip -j -d link show group default' ) )
        for dev in devices:
            if not dev:  # iproute2 can emit {} for a filtered-out device.
                continue
            name = dev[ 'ifname' ]
            if re.fullmatch( r'[-.\w]+-eth\d+', name ):
                links.append( name )
            elif not ( re.fullmatch( r'cnxvl?\d+[ab]', name ) or
                       ( dev.get( 'ifalias' ) == 'containernet' and
                         dev.get( 'linkinfo', {} ).get( 'info_kind' ) == 'bridge' ) ):
                continue
            # Deleting one end of a veth pair removes its peer too.
            if os.path.exists( '/sys/class/net/' + name ):
                attempt( errors, sh, 'ip link del ' + name )
        return links


cleanup = Cleanup.cleanup
