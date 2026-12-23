"""Checked commands and independent steps of lab teardown."""

from subprocess import CalledProcessError

from mininet.util import errRun


def checked( cmd, run=errRun, ok=( 0, ) ):
    "Use the same status checks on the machine and inside a node."
    out, err, code = run( cmd )
    if code not in ok:
        raise RuntimeError( '%s exited %d: %s' % ( ' '.join( cmd ), code, err.strip() ) )
    return out


def attempt( errors, action, *args, **kwargs ):
    "Continue independent cleanup after a failed discovery or removal."
    try:
        return action( *args, **kwargs )
    except Exception as exc:
        if errors is None:
            raise
        if isinstance( exc, CalledProcessError ) and exc.stderr:
            exc = RuntimeError( '%s: %s' % ( exc, exc.stderr.strip() ) )
        errors.append( exc )
        return []


def raiseFailures( errors ):
    "Keep the original exception for a single failure."
    if errors:
        messages = dict.fromkeys( map( str, errors ) )
        if len( messages ) == 1:
            raise errors[ 0 ]
        raise RuntimeError( '; '.join( messages ) ) from errors[ 0 ]
