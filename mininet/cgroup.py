"""Owned cgroup v2 subtrees for locally managed nodes."""

from contextlib import contextmanager, suppress
import errno
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
from time import monotonic, sleep
from threading import RLock

from mininet.teardown import attempt, raiseFailures
from mininet.util import checkLab, systemdRunning

ROOT = Path( '/sys/fs/cgroup' )
_MARK = 'trusted.containernet'
_LAB = re.compile( r'cn-(default|[a-z0-9]{2})-([0-9a-f]{16})' )
_active = {}  # (network token, lab id) -> (lab directory, scope keeper)
_lock = RLock()


def _afterFork():
    "A fork must not keep the caller's scope alive."
    global _lock
    _lock = RLock()
    for _, keeper in _active.values():
        if keeper:
            keeper.stdin.close()
    _active.clear()


os.register_at_fork( after_in_child=_afterFork )


def _group( pid='self' ):
    "Return a process's group relative to the current cgroup namespace."
    for line in Path( '/proc/%s/cgroup' % pid ).read_text().splitlines():
        if line.startswith( '0::/' ):
            return ROOT / line[ 4: ]
    raise RuntimeError( 'Containernet requires cgroup v2' )


def ungrouped( pid ):
    "Use shell cleanup where cgroup cleanup cannot reach the process."
    try:
        parts = _group( pid ).parts
    except ( FileNotFoundError, ProcessLookupError ):
        return False
    # mnexec -n mounts a private sysfs over the cgroup mount (h1 mn -c).
    return '..' not in parts and (
        not ( ROOT / 'cgroup.controllers' ).exists() or
        not any( _LAB.fullmatch( part ) for part in parts ) )


def _make( path ):
    "The kernel drops our privileged marker with the directory."
    path.mkdir()
    try:
        os.setxattr( path, _MARK, os.fsencode( path ) )
    except BaseException:
        path.rmdir()
        raise


def _owned( path ):
    try:
        return os.getxattr( path, _MARK ) == os.fsencode( path )
    except OSError as exc:
        if exc.errno in ( errno.ENOENT, errno.ENODATA ):
            return False
        raise


def checkGroup( path ):
    "Reject stale paths and replacement groups, including replaced parents."
    leaf = Path( path )
    if not _owned( leaf.parent ) or not _owned( leaf ):
        raise RuntimeError( 'Stale or foreign cgroup: %s' % path )
    return leaf


def _close( keeper ):
    if keeper:
        keeper.stdin.close()
        keeper.wait()


def _delegate( lab, token ):
    """Keep the caller outside the delegation. A foreground scope survives
       while its pipe is open or a workload is still running."""
    here = _group()
    if os.environ.get( 'CONTAINERNET_NESTED' ):
        # The hierarchy root has no cgroup.kill. Never accept a host mount.
        if ( here != ROOT or not ( ROOT / 'cgroup.kill' ).exists() or
             str( os.getpid() ) not in ( ROOT / 'cgroup.procs' ).read_text().split() ):
            raise RuntimeError( 'Nested Containernet needs a writable private '
                                'cgroup v2 namespace (--cgroupns=private)' )
        return ROOT, None
    if not systemdRunning():
        if ( here != ROOT or ( ROOT / 'cgroup.kill' ).exists() or
             not ( ROOT / 'cgroup.controllers' ).is_file() ):
            raise RuntimeError( 'Without systemd run at the cgroup v2 hierarchy root' )
        return ROOT, None

    # A lab service may be in a slice chosen by the administrator.
    parent = next( ( p for p in ( here, *here.parents )
                     if p.match( 'containernet-lab*.service' ) ), None )
    keeper = None
    if parent:
        expected = 'containernet-lab' + ( '-' + lab if lab else '' ) + '.service'
        if parent.name != expected or here != parent / 'manager':
            raise RuntimeError( 'Expected %s/manager, running in %s' % ( expected, here ) )
    else:
        unit = 'containernet-%s.scope' % token
        keeper = subprocess.Popen(
            [ 'systemd-run', '--quiet', '--collect', '--scope',
              '--unit=' + unit, '-p', 'Delegate=yes',
              '-p', 'TasksMax=infinity', '--expand-environment=no',
              'sh', '-c', 'echo $$; read -r line || :' ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True )
    try:
        if keeper:
            with keeper.stdout:
                pid = keeper.stdout.readline().strip()
            parent = _group( int( pid ) ) if pid.isdigit() else None
            if not parent or parent.name != unit:
                raise RuntimeError( 'Could not start delegated systemd scope ' + unit )
        properties = subprocess.check_output(
            [ 'systemctl', 'show', '-p', 'Delegate', '-p', 'ControlGroup',
              parent.name ], text=True ).splitlines()
        if 'Delegate=yes' not in properties:
            raise RuntimeError( 'Need Delegate=yes on ' + parent.name )
        if 'ControlGroup=/' + str( parent.relative_to( ROOT ) ) not in properties:
            raise RuntimeError( 'Unexpected systemd cgroup: %s' % parent )
        if keeper:
            manager = parent / 'manager'
            _make( manager )
            ( manager / 'cgroup.procs' ).write_bytes( pid )
        return parent, keeper
    except BaseException:
        _close( keeper )
        raise


def createGroup( lab, name, owner=None ):
    "Create a lab on first use. A standalone node owns a separate lab."
    if name in ( '.', '..' ) or not re.fullmatch( r'[A-Za-z0-9_.-]{1,255}', name ):
        raise ValueError( 'Invalid cgroup node name: %r' % name )
    key = owner if owner is not None else object(), checkLab( lab )
    with _lock:
        try:
            return _create( lab, name, key )
        except ( OSError, subprocess.CalledProcessError ) as exc:
            raise RuntimeError( 'Cannot create cgroup for %s. Check writable '
                                'cgroup v2 delegation: %s' % ( name, exc ) ) from exc


def _create( lab, name, key ):
    if key not in _active:
        token = secrets.token_hex( 8 )
        parent, keeper = _delegate( lab, token )
        root = parent / ( 'cn-%s-%s' % ( lab or 'default', token ) )
        try:
            _make( root )
        except BaseException:
            _close( keeper )
            raise
        _active[ key ] = root, keeper
    root, _ = _active[ key ]
    if not _owned( root ):
        raise RuntimeError( 'Stale or foreign lab cgroup: %s' % root )
    try:
        _make( root / name )
    except BaseException:
        _release( root )
        raise
    return str( root / name )


def enableController( path, controller ):
    "Enable only a requested controller along the delegated path."
    leaf = checkGroup( path )
    if controller not in ( 'cpu', 'cpuset' ):
        raise ValueError( 'Unsupported controller: ' + controller )
    for parent in ( leaf.parent.parent, leaf.parent ):
        if controller in ( parent / 'cgroup.subtree_control' ).read_text().split():
            continue
        available = ( parent / 'cgroup.controllers' ).read_text().split()
        if parent == ROOT or controller not in available:
            raise RuntimeError( '%s controller unavailable at %s' % ( controller, parent ) )
        ( parent / 'cgroup.subtree_control' ).write_text( '+' + controller )
    return leaf


def _release( root ):
    "Release the delegation with its last node."
    if _owned( root ):
        try:
            root.rmdir()
        except OSError as exc:
            if exc.errno in ( errno.EBUSY, errno.ENOTEMPTY ):
                return  # another node still uses the lab
            if exc.errno != errno.ENOENT:
                raise
    for key, ( path, keeper ) in list( _active.items() ):
        if path == root:
            del _active[ key ]
            _close( keeper )
            return
    # mn -c from another process. The manager pipe may still be open.
    manager = root.parent / 'manager'
    if root.parent.suffix == '.scope' and _owned( manager ):
        with _vanishing():
            _terminate( manager )


@contextmanager
def _vanishing():
    "An open file of a removed cgroup gives ENODEV, its path gives ENOENT."
    try:
        yield
    except OSError as exc:
        if exc.errno not in ( errno.ENOENT, errno.ENODEV ):
            raise


def _populated( leaf ):
    return 'populated 1' in ( leaf / 'cgroup.events' ).read_text()


def _terminate( leaf ):
    "Signal current members only, even if the kernel has reused a PID."
    for pid in ( leaf / 'cgroup.procs' ).read_text().split():
        with suppress( ProcessLookupError, FileNotFoundError ):
            fd = os.pidfd_open( int( pid ) )
            try:
                if _group( pid ) == leaf and _owned( leaf ):
                    signal.pidfd_send_signal( fd, signal.SIGTERM )
            finally:
                os.close( fd )


def _remove( leaves ):
    "Allow members to exit in parallel before killing any stragglers."
    errors = []
    for leaf in leaves:
        try:
            with _vanishing():
                _terminate( leaf )
        except OSError as exc:
            errors.append( exc )
    deadline = monotonic() + 1
    for leaf in leaves:
        attempt( errors, _empty, leaf, deadline )
    raiseFailures( errors )


def _empty( leaf, deadline ):
    # An empty scope can disappear as soon as its final process exits.
    with _vanishing():
        while _populated( leaf ) and monotonic() < deadline:
            sleep( .01 )
        if _populated( leaf ):
            with ( leaf / 'cgroup.kill' ).open( 'w' ) as kill:
                checkGroup( leaf )
                kill.write( '1' )
            end = monotonic() + 3
            while _populated( leaf ):
                if monotonic() >= end:
                    raise RuntimeError( 'Cannot empty cgroup: %s' % leaf )
                sleep( .01 )
        if _owned( leaf ):
            leaf.rmdir()


def removeGroups( paths ):
    "Give prepared workloads one grace period, also after external cleanup."
    with _lock:
        leaves = [ Path( path ) for path in paths ]
        _remove( [ checkGroup( leaf ) for leaf in leaves if leaf.exists() ] )
        for parent in { leaf.parent for leaf in leaves }:
            if any( root == parent for root, _ in _active.values() ):
                _release( parent )


def removeGroup( path ):
    removeGroups( [ path ] )


def _labs():
    "Find only marked subtrees, including those of dead lab processes."
    parents = [ ROOT ]
    if ( systemdRunning() and not os.environ.get( 'CONTAINERNET_NESTED' )
         and ( ROOT / 'cgroup.controllers' ).exists() ):
        groups = subprocess.check_output(
            [ 'systemctl', 'show', '-P', 'ControlGroup', 'containernet-*.scope',
              'containernet-lab*.service' ], text=True )
        parents.extend( ROOT / path[ 1: ] for path in groups.splitlines()
                        if path.startswith( '/' ) )
    for parent in parents:
        for root in parent.glob( 'cn-*' ):
            match = _LAB.fullmatch( root.name )
            if match and _owned( root ):
                yield '' if match[ 1 ] == 'default' else match[ 1 ], root


def cgroupLabs():
    return { lab for lab, _ in _labs() }


def cleanupLab( lab ):
    "Keep the calling shell alive when a node runs mn -c."
    here = _group()
    errors = []
    with _lock:
        for owner, root in list( _labs() ):
            if owner == lab:
                with suppress( FileNotFoundError ):
                    leaves = [ leaf for leaf in root.iterdir()
                               if leaf.is_dir() and not here.is_relative_to( leaf )
                               and _owned( leaf ) ]
                    attempt( errors, _remove, leaves )
                    attempt( errors, _release, root )
    raiseFailures( errors )
