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
from subprocess import PIPE, check_output as co, CalledProcessError
import json
import time
import os
import re
import signal
from glob import glob
from shutil import which

from mininet.firewall import ALL_TABLES, cleanFirewall, fwRules, natState
from mininet.log import info, warn
from mininet.cgroup import cgroupLabs, cleanupLab, ungrouped
from mininet.teardown import attempt
from mininet.term import cleanUpScreens
from mininet.node import LOGDIR, OVSSwitch
from mininet.vm import cleanVMs, vmLabs
from mininet.util import checkLab, deleteLink, labGroup

class CleanupError( RuntimeError ):
    "Cleanup could not remove or verify all targets. Other lab ids are informational."

    def __init__( self, errors, left ):
        self.left = left
        super().__init__( 'Cleanup incomplete: ' + '; '.join( dict.fromkeys( map( str, errors ) ) ) )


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

def docker( *args ):
    """Podman 6 needs the cgroup mount. The private sysfs of a host hides it
       (h1 mn -c)."""
    cmd = [ 'docker', *args ]
    if which( 'docker' ) and not os.path.exists( '/sys/fs/cgroup/cgroup.controllers' ):
        cmd = [ 'unshare', '--mount', 'sh', '-c',
                'mount -t cgroup2 none /sys/fs/cgroup && exec "$@"', 'sh' ] + cmd
    return co( cmd, text=True, stderr=PIPE )

def containers():
    "Return ( ID, lab id ) of each container of Containernet"
    try:
        out = docker( 'ps', '-a', '--filter', 'label=com.containernet',
                      '--format', '{{.ID}} {{.Label "com.containernet.lab"}}' )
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

def deviceLabs():
    out = co( [ 'ip', '-o', 'link', 'show' ], text=True, stderr=PIPE )
    return { ( int( group ) & 0xffff ).to_bytes( 2, 'big' ).decode( 'ascii', 'replace' )
             for group in re.findall( r' group (\d+) ', out ) if int( group ) >> 16 == 0x636e }


def _labs( errors, verify=False, lab=None ):
    "Scan marks, including unnamed resources when checking the cleanup result."
    found = set( attempt( errors, vmLabs ) )
    found.update( attempt( errors, deviceLabs ) )
    state = attempt( errors, natState )
    if state:
        found.update( nameLab( node ) for node in state[ 'owners' ] )
    found.update( owner for _br, owner in bridges( errors ) )
    found.update( nameLab( node ) for _ipt, _table, _rule, node in fwRules( errors ) )
    found.update( owner for _id, owner in attempt( errors, containers ) )
    found.update( args[ 9:11 ] for _pid, args in
                  attempt( errors, procs, r'^socat -lp[a-z0-9]{2}\.mnx11 ' ) )
    for f in glob( '/tmp/??.mn-xauth-*' ):
        with suppress( FileNotFoundError ):
            # Each user can make such a name in /tmp
            if os.lstat( f ).st_uid == os.geteuid():
                found.add( nameLab( os.path.basename( f ) ) )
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
            if devices:
                attempt( errors, sh, 'ip link del group %d' % group )
        else:
            attempt( errors, cls.cleanNames, errors )

        info( "*** Removing the firewall rules of %s\n" % name )
        attempt( errors, cleanFirewall,
                 lambda tag: nameLab( tag.split( ':', 1 )[ 1 ] ) == lab, ALL_TABLES )

        # Containernet should also cleanup pending Docker
        # Podman waits for the stop timeout before a forced removal kills
        # a container, Docker kills at once. -v removes the anonymous
        # volumes, as Docker.terminate() does. Nothing to do without one.
        ids = [ cid for cid, cLab in attempt( errors, containers ) if cLab == lab ]
        if ids:
            with suppress( CalledProcessError ):  # the removal is forced
                docker( 'stop', '-t', '0', *ids )
            attempt( errors, cls.removeContainers, ids )

    @staticmethod
    def removeContainers( ids ):
        "Podman refuses a container while another one shares its namespace."
        while ids:
            try:
                docker( 'rm', '-f', '-v', *ids )
                return
            except CalledProcessError:
                present = { cid for cid, _ in containers() }
                left = [ cid for cid in ids if cid in present ]
                if left == ids:
                    raise
                ids = left

    @staticmethod
    def cleanNames( errors=None ):
        "Match complete names in the default group, never peer names or aliases."
        devices = json.loads( sh( 'ip -j -d link show group default' ) )
        for dev in devices:
            if not dev:  # iproute2 can emit {} for a filtered-out device.
                continue
            name = dev[ 'ifname' ]
            if ( re.fullmatch( r'[-.\w]+-eth\d+|cnxvl?\d+[ab]', name ) or
                 ( dev.get( 'ifalias' ) == 'containernet' and
                   dev.get( 'linkinfo', {} ).get( 'info_kind' ) == 'bridge' ) ):
                attempt( errors, deleteLink, name, index=str( dev[ 'ifindex' ] ) )


cleanup = Cleanup.cleanup
