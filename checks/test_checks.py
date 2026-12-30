"""Run each script checks/NN-name.sh as one test. README.md has the rules.

Exit code 0 passes, 77 skips with the reason of the script, 75 fails with
INFRA (a download failed after its tries). Each other code fails.
"""

import glob
import os
import signal
import subprocess
import sys
import tempfile
import time

import pytest

CHECKS = os.path.dirname( os.path.abspath( __file__ ) )
PROJECT = os.path.dirname( CHECKS )
# A check ends after this many seconds without output. The checks 09, 13 and 53
# are silent during a long build or test run, check 68 during the download of its
# image and the boot of a guest: its number stays above its boot limit of up to
# 1000 seconds. Check 40 prints, but one slow download needs the time, see MARGIN.
LIMIT = 600
LONG = { '09': 750, '13': 1600, '40': 900, '53': 1920, '68': 1200 }
# No check runs for more seconds, also one that prints forever. One such check
# and the others must fit in the limits of the workflows and of util/test-vm.sh.
CAP = 2400
SLOW = { '13', '49', '53' }
# One download gets this many seconds less than the time without output, and all
# of them end this many seconds before CAP: time to report and clean up
MARGIN = 30


def params():
    for path in sorted( glob.glob( os.path.join( CHECKS, '[0-9][0-9]-*.sh' ) ) ):
        name = os.path.basename( path )[ :-3 ]
        marks = [ pytest.mark.slow ] if name[ :2 ] in SLOW else []
        yield pytest.param( path, id=name, marks=marks )


def lastLine( out, prefix ):
    "The text after prefix in the last output line that starts with it"
    lines = [ l for l in out.splitlines() if l.startswith( prefix ) ]
    return lines[ -1 ][ len( prefix ): ].strip() if lines else ''


def processes():
    "Each process that is not a zombie: { pid: ( parent pid, start time ) }"
    table = {}
    for pid in filter( str.isdigit, os.listdir( '/proc' ) ):
        try:
            with open( '/proc/%s/stat' % pid ) as f:
                stat = f.read()
        except OSError:
            continue
        # The name in brackets can hold spaces: split only after it
        fields = stat[ stat.rindex( ')' ) + 2: ].split()
        if fields[ 0 ] not in 'ZX':
            table[ int( pid ) ] = ( int( fields[ 1 ] ), fields[ 19 ] )
    return table


def collect( known, root=None ):
    """Add each descendant of root and of the live processes of known
       { pid: start time } to known, across sessions and sudo.
       Return the live processes of known."""
    table = processes()
    live = [ p for p, s in known.items() if p in table and table[ p ][ 1 ] == s ]
    children = {}
    for pid, ( ppid, _start ) in table.items():
        children.setdefault( ppid, [] ).append( pid )
    todo = live + ( [ root ] if root else [] )
    while todo:
        for pid in children.get( todo.pop(), [] ):
            if known.get( pid ) != table[ pid ][ 1 ]:
                known[ pid ] = table[ pid ][ 1 ]
                live.append( pid )
                todo.append( pid )
    return live


def holders( proc, work ):
    """The processes that keep the output of proc open: { pid: start time }.
       With CHECK_TS, it goes through a FIFO in work, see lib.sh."""
    links = subprocess.run( [ 'sudo', 'find', '/proc', '-maxdepth', '3',
                              '-lname', 'pipe:\\[%d\\]' % os.fstat( proc.stdout.fileno() ).st_ino,
                              '-o', '-lname', work + '/*' ],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            universal_newlines=True, check=False ).stdout
    table = processes()
    pids = { int( path.split( '/' )[ 2 ] ) for path in links.splitlines() }
    return { p: table[ p ][ 1 ] for p in pids - { os.getpid() } if p in table }


def killLeft( known ):
    "Kill the live processes of known and their descendants: 'pid command' lines"
    killed = {}
    for _round in range( 5 ):
        live = collect( known )
        if not live:
            break
        for pid in live:
            try:
                with open( '/proc/%d/cmdline' % pid, 'rb' ) as f:
                    cmd = f.read().replace( b'\0', b' ' ).decode( errors='replace' )
            except OSError:
                cmd = ''
            killed.setdefault( pid, '%d %s' % ( pid, cmd.strip() ) )
        subprocess.run( [ 'sudo', 'kill', '-KILL' ] + [ str( p ) for p in live ],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False )
        time.sleep( 1 )
    return list( killed.values() )


def run( script, limit, env, results='/tmp', cap=CAP ):
    """Run a check in a new work directory CHECK_DIR: ( output, exit code ).
       After limit seconds without output, or cap seconds in all, end it: exit
       code 124 or 137, and the last line of the output is TIMEOUT with the reason.
       Its pictures and the kernel logs of its VMs go to the directory results."""
    work = tempfile.mkdtemp( prefix='check-' )
    env = dict( env, CHECK_DIR=work )
    # An interrupt also ends the check before it ends pytest.
    interrupts = []
    handler = signal.signal( signal.SIGINT, lambda *args: interrupts.append( args ) )
    try:
        start = heard = time.monotonic()
        # timeout ends the check at the cap, also when pytest was killed. It sends TERM to its
        # command and then to the group. In bash 5.3, a second TERM ends an EXIT trap that runs.
        # So its command is a shell that waits for the check, which gets only the TERM to the group.
        # uutils sends KILL only to the command: with --pdeathsig, the check ends with that shell.
        # The shell has no error output of its own: it would print "Terminated" after the check.
        proc = subprocess.Popen( [ 'timeout', '-k', '30', str( cap ), 'sh', '-c',
                                   'trap : TERM; exec 2> /dev/null; (exec setpriv --pdeathsig KILL bash "$0" 2>&1); exit $?', script ],
                                 cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 universal_newlines=True, errors='replace' )
        known, left, size, reason, stop, kill = {}, None, 0, '', False, float( 'inf' )
        while True:
            try:
                out = proc.communicate( timeout=1 )[ 0 ]
                break
            except subprocess.TimeoutExpired as exc:
                now = time.monotonic()
                if len( exc.output or b'' ) > size:
                    size, heard = len( exc.output ), now
                if not reason and now - start >= cap - 1:
                    reason = 'TIMEOUT after %ds: the cap of %ds' % ( cap, cap )
                elif not reason and ( interrupts or now - heard >= limit ):
                    reason = 'TIMEOUT after %ds: no output for %ds' % ( now - start, limit )
                    stop = True
                if not reason:
                    continue
                if proc.poll() is None:
                    # timeout signals only its process group: a process behind
                    # sudo or in another session can live on. Note it before.
                    collect( known, proc.pid )
                    if stop and kill == float( 'inf' ):
                        kill = now + 30
                        proc.terminate()
                    if interrupts:
                        # The workflows give an interrupted pytest 10 seconds for its junit file.
                        kill = min( kill, now + 5 )
                    if now >= kill:
                        os.killpg( proc.pid, signal.SIGKILL )
                    continue
                # The wrapper ended but a descendant still has the pipe.
                known.update( holders( proc, work ) )
                left = killLeft( known )
                proc.stdout.close()
                out = ( exc.output or b'' ).decode( errors='replace' )
                out += '\n== check exited with its output still open\n'
                break
        rc = 124 if stop or left is not None else proc.returncode
        if rc == -signal.SIGKILL:
            # timeout sends its KILL to its own process group, also to itself
            rc = 137
        if rc in ( 124, 137 ):
            reason = reason or 'TIMEOUT by the check itself: exit code %d' % rc
            if left is None:
                left = killLeft( known )
            if left:
                out += ( '\n== the processes of the check after the time limit, killed\n' +
                         '\n'.join( left ) + '\n' )
            # The time limit ended the check: show the end of its work files,
            # for example a build log, before they are removed. grep -I leaves
            # out binary files such as a disk image.
            tails = subprocess.run( [ 'sudo', 'find', work, '-maxdepth', '1', '-type', 'f',
                                      '-size', '-10M', '-exec', 'grep', '-Iq', '.', '{}', ';',
                                      '-exec', 'tail', '-v', '-n', '30', '{}', '+' ],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    universal_newlines=True, errors='replace',
                                    check=False )
            out += '\n== the work files at the time limit\n' + tails.stdout + '\n' + reason + '\n'
        # pytest creates the directory of its junit file only at its end.
        os.makedirs( results, exist_ok=True )
        # Not at the end, which has the reason of a failure
        out = subprocess.run( [ 'sudo', 'find', work, '-maxdepth', '1', '(', '-name', '*.png',
                                '-o', '-name', '*.console', ')', '-exec', 'install', '-v', '-m', '644', '-t', results, '{}', '+' ],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, errors='replace', check=False ).stdout + out
    finally:
        # A check can leave root-owned files in its work directory
        subprocess.run( [ 'sudo', 'rm', '-rf', work ], check=False )
        signal.signal( signal.SIGINT, handler )
    if interrupts:
        raise KeyboardInterrupt
    return out, rc


@pytest.mark.parametrize( 'script', list( params() ) )
def testCheck( script, pytestconfig ):
    name = os.path.basename( script )[ :-3 ]
    limit = LONG.get( name[ :2 ], LIMIT )
    env = dict( os.environ, D=PROJECT, CHECKS=CHECKS, CHECK_LIMIT=str( limit - MARGIN ),
                CHECK_END=str( CAP - MARGIN ), OWNER='user' if os.access( PROJECT, os.W_OK ) else 'root' )
    if sys.prefix != sys.base_prefix:
        # The venv of this pytest, also without an activated venv
        env.update( VIRTUAL_ENV=sys.prefix,
                    PATH=os.path.join( sys.prefix, 'bin' ) + os.pathsep +
                    env.get( 'PATH', '' ) )
    # The checks run iptables and other root tools with "root". The PATH of
    # a user on Debian has no sbin directory. Check 20 removes them itself.
    path = env.get( 'PATH', '' ).split( os.pathsep )
    env[ 'PATH' ] = os.pathsep.join(
        path + [ d for d in ( '/usr/local/sbin', '/usr/sbin', '/sbin' ) if d not in path ] )
    # The junit file is in the directory that a test runner keeps
    junit = pytestconfig.option.xmlpath
    out, rc = run( script, limit, env, os.path.dirname( os.path.abspath( junit ) ) if junit else '/tmp' )
    print( out )
    if rc == 0:
        return
    if rc == 77:
        pytest.skip( lastLine( out, 'SKIP:' ) )
    # A failed check can leave a network behind. The next check needs a clean system.
    subprocess.run( [ 'sudo', 'env', 'PATH=' + env[ 'PATH' ], 'mn', '-c', '--all' ],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False )
    if rc == 75:
        pytest.fail( 'INFRA: ' + lastLine( out, 'INFRA:' ), pytrace=False )
    if rc in ( 124, 137 ):
        pytest.fail( 'TIMEOUT ' + lastLine( out, 'TIMEOUT' ), pytrace=False )
    pytest.fail( 'exit code %d, the end of the output:\n%s' %
                 ( rc, '\n'.join( out.splitlines()[ -5: ] ) ), pytrace=False )
