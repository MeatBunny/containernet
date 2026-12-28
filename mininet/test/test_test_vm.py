"""The reasons that util/test-vm gives for a failed run."""

from contextlib import ExitStack
from pathlib import Path
import re
import runpy
import signal
import socket
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from mininet.teardown import attempt


ROOT = Path( __file__ ).resolve().parents[ 2 ]


def testReasons():
    "util/test-vm tells a fault of the network from one of the boot or the install."
    tool = runpy.run_path( str( ROOT / 'util/test-vm' ) )
    network, install = tool[ 'networkFault' ], tool[ 'installFault' ]
    lookup = "Temporary failure resolving 'deb.debian.org'"
    routed = 'TEST-VM network\r\ndefault via 192.168.150.1 dev ens3\r\n'
    assert network( 'Kernel panic - not syncing\r\n' ) is None and network( routed ) is None
    assert network( 'TEST-VM network\r\nlo UNKNOWN 127.0.0.1/8\r\n' ) == 'the test VM has no default route'
    assert network( routed + lookup + '\r\n' ) == lookup
    fatal = 'fatal: [localhost]: FAILED! => no such package'
    # A download that passed at a later try is not the cause.
    assert install( lookup + '\n' + 'ok\n' * 30 + fatal + '\nPLAY RECAP\n' ) == fatal
    assert install( fatal + '\n' + lookup + '\n' ) == lookup
    assert install( '' ) == 'no output'


def testRetry():
    "util/test-vm tries again when a server ends the connection without an answer."
    curl = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'curl' ]
    with socket.create_server( ( '127.0.0.1', 0 ) ) as server:
        def serve():
            server.accept()[ 0 ].close()
            with server.accept()[ 0 ] as connection:
                connection.recv( 4096 )
                connection.sendall( b'HTTP/1.0 200 OK\r\n\r\nsums' )
        Thread( target=serve, daemon=True ).start()
        assert curl( 'http://127.0.0.1:%d/' % server.getsockname()[ 1 ] ) == 'sums'


def testMissingKVM( tmp_path ):
    "A test VM without KVM is a failure of the platform."
    run = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'run' ]
    vm = Mock( **{ 'pexec.return_value': ( '', '', 1 ), 'cmd.return_value': '' } )
    fakes = dict( os=Mock(), download=Mock(), startLab=Mock(), boot=Mock( return_value=vm ),
                  guest=Mock( return_value='' ) )
    with patch.dict( run.__globals__, fakes ), pytest.raises( RuntimeError ) as caught:
        run( 'debian13-server', tmp_path, tmp_path, Mock(), [] )
    listed = ( ROOT / '.github/platform-failures.txt' ).read_text().splitlines()
    # Only the result: the list in the output of this test would hide its failure.
    platform = bool( re.search( '|'.join( listed ), str( caught.value ) ) )
    assert platform


@pytest.mark.parametrize( 'keep, ended, served', [ ( True, None, True ), ( True, 1, False ), ( False, None, False ) ] )
def testKeep( tmp_path, keep, ended, served ):
    "After a failure, --keep serves the lab when the results are complete and while the VM runs."
    run = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'run' ]
    vm, calls, errors = Mock( **{ 'process.poll.return_value': ended } ), Mock(), []
    calls.serve.side_effect = lambda _cli: calls.reason( ( tmp_path / 'failed' ).read_text() )
    fakes = dict( os=Mock(), signal=Mock(), CLI=Mock(), download=Mock(), boot=Mock( return_value=vm ),
                  startLab=Mock( return_value=dict( vm1=vm ) ), guest=Mock( side_effect=RuntimeError( 'broken' ) ),
                  collect=calls.collect, serve=calls.serve )
    with patch.dict( run.__globals__, fakes ), ExitStack() as cleanup:
        attempt( errors, run, 'debian13-server', tmp_path, tmp_path, cleanup, errors, False, keep )
    assert [ call[ 0 ] for call in calls.mock_calls ] == [ 'collect' ] + [ 'serve', 'reason' ] * served
    if served:
        calls.reason.assert_called_once_with( 'boot: broken\n' )
    assert len( errors ) == 1


@pytest.mark.parametrize( 'late', [ False, True ] )
def testSigterm( tmp_path, late ):
    "SIGTERM ends a run of --keep with the whole cleanup, also after a failure and when sudo sends it on a second time."
    main = runpy.run_path( str( ROOT / 'util/test-vm' ) )[ 'main' ]
    calls, works, vm = [], [], Mock( **{ 'process.poll.return_value': None } )

    def startLab( _results, cleanup, _errors ):
        cleanup.callback( lambda: calls.append( works[ 0 ].exists() ) )
        cleanup.callback( signal.raise_signal, signal.SIGTERM )
        return dict( vm1=vm )

    def guest( *_args, **_kwargs ):
        if not late:
            signal.raise_signal( signal.SIGTERM )
        raise RuntimeError( 'broken' )

    def collect( *_args ):
        signal.raise_signal( signal.SIGTERM )
        raise RuntimeError( 'collect' )

    fakes = dict( os=Mock(), download=lambda *args: works.append( args[ -1 ] ), startLab=startLab, guest=guest,
                  boot=Mock( return_value=vm ), collect=collect, CLI=Mock(),
                  serve=lambda _cli: calls.append( 'served' ) )
    old = signal.signal( signal.SIGTERM, lambda *_args: None )
    try:
        with patch.dict( main.__globals__, fakes ), pytest.raises( SystemExit ) as caught, \
             patch( 'sys.argv', [ 'test-vm', '--keep', 'debian13-server', str( tmp_path / 'results' ) ] ):
            main()
    finally:
        signal.signal( signal.SIGTERM, old )
    assert calls == [ True ] and caught.value.code == 143
