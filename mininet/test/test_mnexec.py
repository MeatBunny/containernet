"""Exercise mnexec's command line independently of Node's option order."""

import os
from pathlib import Path
import subprocess

import pytest


def run( *args, **kwargs ):
    return subprocess.run( [ 'mnexec', *args ], capture_output=True, text=True,
                           timeout=5, **kwargs )


def testMissingCommand():
    assert run( '-h' ).returncode == 0
    for options in ( [], [ '-n', '-i', 'h1' ] ):
        result = run( *options )
        assert result.returncode and '\001' not in result.stdout


@pytest.mark.parametrize( 'suffix', [ 'junk', 'overflow' ] )
def testInvalidPID( suffix ):
    pid = os.getpid()
    invalid = str( pid ) + suffix if suffix == 'junk' else str( pid + 2**32 )
    result = run( '-a', invalid, 'true' )
    assert result.returncode and 'invalid PID' in result.stderr


def testRemovedDirectory( tmp_path ):
    def remove():
        os.chdir( tmp_path )
        os.rmdir( tmp_path )

    result = run( '-a', str( os.getpid() ), 'true', preexec_fn=remove )
    assert result.returncode and 'working directory' in result.stderr


@pytest.mark.parametrize( 'options', [
    [ '-p', '-n', '-i', 'h1' ], [ '-n', '-i', 'h1', '-p' ],
    [ '-n', '-i', 'h1', '-d' ], [ '-ddn', '-i', 'h1' ]
] )
def testPrivateOptions( options ):
    result = run( *options, 'sh', '-c', 'echo $$; exit 42' )
    assert result.returncode == 42
    marker, pid = result.stdout.splitlines()
    assert marker.startswith( '\001' ) and int( marker[ 1: ] ) > 1 and pid == '1'


def testLateClose( tmp_path ):
    "Neither the waiting parent nor its child may retain the caller's file."
    with ( tmp_path / 'file' ).open( 'w' ) as stream:
        fd = stream.fileno()
        with subprocess.Popen( [ 'mnexec', '-n', '-i', 'h1', '-c', 'cat' ],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               pass_fds=( fd, ) ) as proc:
            child = int( proc.stdout.readline()[ 1: ] )
            proc.stdin.write( b'ready\n' )
            proc.stdin.flush()
            assert proc.stdout.readline() == b'ready\n'
            for pid in ( proc.pid, child ):
                path = Path( '/proc/%d/fd/%d' % ( pid, fd ) )
                assert not path.exists() or not path.samefile( stream.name )
