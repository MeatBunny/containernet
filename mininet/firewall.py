"""Firewall ownership shared by running nodes and recovery after an interrupt."""

from contextlib import contextmanager
from fcntl import LOCK_EX, flock
import json
import os
from pathlib import Path
import shlex

from mininet.teardown import attempt, checked, raiseFailures
from mininet.util import errRun, systemdRunning


NAT_TABLES = ( ( 'iptables', 'nat' ), ( 'iptables', 'filter' ) )
BRIDGE_TABLES = ( ( 'iptables', 'filter' ), ( 'ip6tables', 'filter' ) )
ALL_TABLES = NAT_TABLES + BRIDGE_TABLES[ 1: ]
# A nested container with the network of the machine has its own /run
RUN = Path( '/proc/1/root/run' )
FORWARD = RUN / 'mininet-nat-forward'
LOCK = RUN / 'mininet-nat.lock'
IP_FORWARD = 'net.ipv4.ip_forward'


def markedRules( ipt, table, run ):
    "Parse the actual comment argument, never a substring of another rule."
    rules = []
    for line in checked( [ ipt, '-t', table, '-S' ], run ).splitlines():
        if not line.startswith( '-A ' ) or 'mininet-' not in line:
            continue
        rule = shlex.split( line )[ 1: ]
        if '--comment' in rule:
            tag = rule[ rule.index( '--comment' ) + 1 ]
            if tag.startswith( ( 'mininet-nat:', 'mininet-lxbr:' ) ):
                rules.append( ( rule, tag ) )
    return rules


def fwRules( errors=None ):
    "Return marked rules even if another table is unavailable."
    return [ ( ipt, table, rule, tag.split( ':', 1 )[ 1 ] )
             for ipt, table in ALL_TABLES
             for rule, tag in attempt( errors, markedRules, ipt, table, errRun ) ]


def removeRules( tables, matches, run=errRun ):
    "Remove only matching tags. A missing rule is already clean."
    errors = []
    for ipt, table in tables:
        rules = attempt( errors, markedRules, ipt, table, run )
        targets = [ ( rule, tag ) for rule, tag in rules if matches( tag ) ]
        for rule, tag in targets:
            # The rule names the bridge: keep it until the zone is clear
            if ( tag.startswith( 'mininet-lxbr:' ) and
                 attempt( errors, clearZone, rule[ rule.index( '-i' ) + 1 ] ) is not None ):
                continue
            attempt( errors, checked, [ ipt, '-t', table, '-D', *rule ], run )
        if targets:
            for _, tag in attempt( errors, markedRules, ipt, table, run ):
                if matches( tag ):
                    errors.append( RuntimeError( '%s rule remains: %s' % ( ipt, tag ) ) )
    raiseFailures( errors )


def restore( state, run=errRun ):
    "Read back forwarding settings before relinquishing ownership."
    errors = []
    for key, value in state.items():
        attempt( errors, checked, [ 'sysctl', '-qw', key + '=' + value ], run )
        actual = attempt( errors, checked, [ 'sysctl', '-n', key ], run )
        if isinstance( actual, str ) and actual.strip() != value:
            errors.append( RuntimeError( 'Could not restore ' + key ) )
    raiseFailures( errors )


@contextmanager
def natLock():
    "Serialize changes to forwarding and its users across labs."
    # Any user can take an abstract socket name, and lock a file it can read.
    with open( LOCK, 'w', opener=lambda path, flags: os.open( path, flags, 0o600 ) ) as lock:
        flock( lock, LOCK_EX )
        yield


def forwardFile():
    "Nodes see /run of the machine, but each network namespace has its own setting."
    return FORWARD.with_name( '%s-%d' % ( FORWARD.name, os.stat( '/proc/self/ns/net' ).st_ino ) )


def natState():
    try:
        state = json.loads( forwardFile().read_text() )
    except FileNotFoundError:
        return {}
    if ( not isinstance( state, dict ) or state.get( 'forward' ) not in ( '0', '1' )
         or not isinstance( state.get( 'owners' ), dict ) ):
        raise RuntimeError( 'Invalid NAT state in %s' % forwardFile() )
    return state


def saveState( state ):
    path = forwardFile()
    if not state[ 'owners' ]:
        path.unlink( missing_ok=True )
        return
    temp = path.with_suffix( '.tmp' )
    temp.write_text( json.dumps( state ) )
    temp.replace( path )


def firewalldRuns():
    if not systemdRunning():
        return False
    status = checked( [ 'systemctl', 'is-active', 'firewalld' ], ok=( 0, 3, 4 ) )
    return status.strip() == 'active'


ZONE = [ 'firewall-cmd', '--zone=trusted' ]


def trusted( permanent=False ):
    args = [ '--permanent' ] if permanent else []
    return checked( ZONE + args + [ '--list-interfaces' ] ).split()


def registerNat( name, intf ):
    "Record the original host setting and only zone entries we add."
    state = natState()
    if not state:
        value = checked( [ 'sysctl', '-n', IP_FORWARD ] ).strip()
        if value not in ( '0', '1' ):
            raise RuntimeError( 'Invalid ' + IP_FORWARD )
        state = { 'forward': value, 'owners': {} }
    owners = state[ 'owners' ]
    if name not in owners:
        add = firewalldRuns() and intf not in trusted()
        owners[ name ] = intf if add else None
        saveState( state )
        if add:
            checked( ZONE + [ '-q', '--add-interface=' + intf ] )
    return state[ 'forward' ], bool( owners[ name ] )


def clearZone( intf ):
    if firewalldRuns() and intf in trusted() and intf not in trusted( permanent=True ):
        checked( ZONE + [ '-q', '--remove-interface=' + intf ] )
        if intf in trusted():
            raise RuntimeError( 'Interface still trusted: ' + intf )


@natLock()
def cleanFirewall( matches, tables=NAT_TABLES ):
    "Under natLock, release forwarding only after the last NAT has gone."
    errors = []
    attempt( errors, removeRules, tables, matches )
    state = natState()
    owners = state.get( 'owners', {} )
    for name, intf in list( owners.items() ):
        if not matches( 'mininet-nat:' + name ):
            continue
        if intf and attempt( errors, clearZone, intf ) is None:
            owners[ name ] = None
            saveState( state )
        if errors:
            continue
        if len( owners ) == 1:
            rules = markedRules( 'iptables', 'nat', errRun )
            if not any( tag.startswith( 'mininet-nat:' ) for _, tag in rules ):
                restore( { IP_FORWARD: state[ 'forward' ] } )
        del owners[ name ]
        saveState( state )
    raiseFailures( errors )
