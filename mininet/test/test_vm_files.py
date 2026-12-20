"""Guest file transfers, including failure before publication."""

import base64
from contextlib import nullcontext
import subprocess
from threading import Lock
from unittest.mock import Mock

import pytest

from mininet.vm import QEMU, _remaining


@pytest.fixture
def vm():
    guest = object.__new__( QEMU )
    guest.process, guest.state, guest.commandTimeout = Mock(), 'ready', 5
    guest.process.poll.return_value = None
    guest.windows = False
    guest._serialLock = Lock()
    return guest


def testCopyRequirements( vm, tmp_path ):
    target = tmp_path / 'result'
    vm.state = 'booted'
    with pytest.raises( RuntimeError, match='qemu-ga' ):
        vm.copyTo( target, '/tmp/test' )
    vm.state = 'ready'
    with pytest.raises( ValueError, match='timeout' ):
        vm.copyFrom( '/tmp/test', target, timeout=0 )
    with pytest.raises( ValueError, match='absolute' ):
        vm.copyFrom( 'test', target )
    with vm._serialLock, pytest.raises( TimeoutError, match='agent port' ):
        vm.copyFrom( '/tmp/test', target, timeout=.05 )
    assert not list( tmp_path.iterdir() )


def testUploadDeadline( vm, tmp_path, monkeypatch ):
    "A late close must not grant the move a fresh timeout."
    source = tmp_path / 'input'
    source.touch()
    vm._agent = nullcontext
    vm.pexec = Mock( return_value=( '', '', 0 ) )
    now = Mock( return_value=10 )
    monkeypatch.setattr( 'mininet.vm.monotonic', now )

    def rpc( sock, deadline, operation, args ):
        assert deadline == 12
        if operation == 'guest-file-close':
            now.return_value = 12
        return 1

    monkeypatch.setattr( 'mininet.vm._rpc', rpc )
    with pytest.raises( TimeoutError ):
        vm.copyTo( source, '/tmp/test', timeout=2 )
    create, cleanup = vm.pexec.call_args_list
    assert create.args[ 0 ].startswith( 'umask ' )
    assert cleanup.args[ 0 ].startswith( 'rm -f -- ' )


@pytest.mark.parametrize( 'upload', [ True, False ] )
def testExpiredTransfer( vm, tmp_path, monkeypatch, upload ):
    "A timed-out request leaves an unsynchronized serial port and an open file."
    local = tmp_path / 'input'
    local.write_bytes( b'original' )
    vm.agentSocket = 'agent'
    vm.pexec = Mock( return_value=( '', '', 0 ) )
    now = Mock( return_value=10 )
    monkeypatch.setattr( 'mininet.vm.monotonic', now )
    sockets = [ object(), object() ]
    monkeypatch.setattr( 'mininet.vm._connect', Mock( side_effect=map( nullcontext, sockets ) ) )
    syncs, closed = [], []

    def exchange( sock, deadline, request, sync=None ):
        _remaining( deadline )
        if sync is not None:
            syncs.append( sock )
        elif b'guest-file-open' in request:
            return b'{"return":7}'
        elif b'guest-file-close' in request:
            closed.append( ( sock, deadline ) )
            return b'{"return":{}}'
        else:
            now.return_value = deadline
            raise TimeoutError( 'transfer stalled' )

    monkeypatch.setattr( 'mininet.vm._exchange', exchange )
    with pytest.raises( TimeoutError, match='transfer stalled' ):
        if upload:
            vm.copyTo( local, '/tmp/test', timeout=2 )
        else:
            vm.copyFrom( '/tmp/test', local, overwrite=True, timeout=2 )
    assert syncs == sockets and closed == [ ( sockets[ 1 ], 14 ) ]
    assert not vm._serialLock.locked()
    assert local.read_bytes() == b'original' and list( tmp_path.iterdir() ) == [ local ]
    if upload:
        assert vm.pexec.call_args.args[ 0 ].startswith( 'rm -f -- ' )


@pytest.mark.parametrize( 'payload', [ b'', bytes( range( 256 ) ) * 600 ], ids=[ 'empty', 'binary' ] )
def testFileRoundTrip( vm, tmp_path, monkeypatch, payload ):
    "Use the real Linux publication commands on a local stand-in for the guest."
    source, guest, result = ( tmp_path / name for name in ( 'local', "guest's $file", 'local copy' ) )
    source.write_bytes( payload )
    stream = None

    def command( script, timeout ):
        result = subprocess.run( [ '/bin/sh', '-c', script ], timeout=timeout, text=True, capture_output=True )
        return result.stdout, result.stderr, result.returncode

    def rpc( sock, deadline, operation, args ):
        nonlocal stream
        if operation == 'guest-file-open':
            stream = open( args[ 'path' ], args[ 'mode' ] )
            return 7
        assert args[ 'handle' ] == 7
        if operation == 'guest-file-write':
            data = base64.b64decode( args[ 'buf-b64' ] )
            return dict( count=stream.write( data[ :10000 ] ) )
        if operation == 'guest-file-read':
            data = stream.read( args[ 'count' ] )
            return { 'buf-b64': base64.b64encode( data ).decode(), 'count': len( data ), 'eof': not data }
        if operation == 'guest-file-flush':
            stream.flush()
        else:
            assert operation == 'guest-file-close'
            stream.close()

    vm.pexec, vm._agent = command, nullcontext
    monkeypatch.setattr( 'mininet.vm._rpc', rpc )
    vm.copyTo( source, guest )
    vm.copyFrom( guest, result )
    assert stream.closed and result.read_bytes() == guest.read_bytes() == payload
    assert guest.stat().st_mode & 0o077 == result.stat().st_mode & 0o077 == 0
    source.write_bytes( b'new' )
    with pytest.raises( RuntimeError ):
        vm.copyTo( source, guest )
    assert guest.read_bytes() == payload
    vm.copyTo( source, guest, overwrite=True )
    with pytest.raises( FileExistsError ):
        vm.copyFrom( guest, result )
    assert result.read_bytes() == payload
    vm.copyFrom( guest, result, overwrite=True )
    assert result.read_bytes() == b'new'
    assert set( tmp_path.iterdir() ) == { source, guest, result }


@pytest.mark.parametrize( 'reply', [
    dict( count=0, eof=False ), dict( count=1, eof=True ), dict( count=0, eof='false' ),
    { 'buf-b64': '???', 'count': 0, 'eof': True }, PermissionError( 'denied' )
] )
def testInterruptedDownload( vm, tmp_path, monkeypatch, reply ):
    target = tmp_path / 'existing'
    target.write_bytes( b'original' )
    vm._agent = nullcontext
    partial = { 'buf-b64': 'YQ==', 'count': 1, 'eof': False }
    rpc = Mock( side_effect=[ 1, partial, reply, ConnectionError( 'close failed' ),
                              2, dict( count=0, eof=True ), {} ] )
    monkeypatch.setattr( 'mininet.vm._rpc', rpc )
    with pytest.raises( ( ValueError, PermissionError ) ):
        vm.copyFrom( '/tmp/result', target, overwrite=True )
    assert rpc.call_args.args[ 2 ] == 'guest-file-close'
    assert target.read_bytes() == b'original' and list( tmp_path.iterdir() ) == [ target ]
    vm.copyFrom( '/tmp/empty', target, overwrite=True )
    assert target.read_bytes() == b''


@pytest.mark.parametrize( 'write', [ dict( count=0 ), dict( count=2 ), ConnectionError( 'lost' ) ] )
def testInterruptedUpload( vm, tmp_path, monkeypatch, write ):
    source = tmp_path / 'input'
    source.write_bytes( b'a' )
    vm.windows, vm._agent = True, nullcontext
    vm.pexec = Mock( return_value=( '', '', 0 ) )
    rpc = Mock( side_effect=[ 1, write, {}, 2, dict( count=1 ), {}, {} ] )
    monkeypatch.setattr( 'mininet.vm._rpc', rpc )
    path = r"C:\Temp\a file's $name"
    with pytest.raises( ( ValueError, ConnectionError ) ):
        vm.copyTo( source, path )
    assert rpc.call_args.args[ 2 ] == 'guest-file-close'
    assert rpc.call_args_list[ 0 ].args[ 3 ][ 'mode' ] == 'wb'
    script = base64.b64decode( vm.pexec.call_args.args[ 0 ][ -1 ] ).decode( 'utf-16le' )
    assert '::Delete(' in script and '::Move(' not in script
    vm.copyTo( source, path, overwrite=True )
    assert [ call.args[ 2 ] for call in rpc.call_args_list[ -2: ] ] == [ 'guest-file-flush', 'guest-file-close' ]
    script = base64.b64decode( vm.pexec.call_args.args[ 0 ][ -1 ] ).decode( 'utf-16le' )
    assert '::Replace(' in script and '::Move(' in script
    assert path not in script and base64.b64encode( path.encode() ).decode() in script


def testWindowsUploadSize( vm, tmp_path ):
    "Keep base64-encoded requests within the COM1 receive buffer."
    source = tmp_path / 'input'
    source.write_bytes( bytes( range( 256 ) ) * 17 )
    vm.windows = True
    vm.pexec = Mock( return_value=( '', '', 0 ) )
    received = bytearray()

    def request( operation, **args ):
        if operation == 'write':
            chunk = base64.b64decode( args[ 'buf-b64' ] )
            assert len( chunk ) <= 2048
            received.extend( chunk )
            return dict( count=len( chunk ) )

    vm._guestFile = Mock( return_value=nullcontext( request ) )
    vm.copyTo( source, r'C:\Temp\test.bin' )
    assert received == source.read_bytes()


def testExistingDownload( vm, tmp_path ):
    "Report an existing output before transferring a file over a slow port."
    target = tmp_path / 'result'
    target.write_bytes( b'original' )
    vm._guestFile = Mock( side_effect=TimeoutError )
    with pytest.raises( FileExistsError ):
        vm.copyFrom( '/tmp/result', target )
    vm._guestFile.assert_not_called()
    assert target.read_bytes() == b'original'
