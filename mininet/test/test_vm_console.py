"""Foreground VM consoles, using a real pseudo-terminal and local sockets."""

from concurrent.futures import ThreadPoolExecutor
import io
import os
import select
import socket
import subprocess
import termios
from unittest.mock import Mock

import pytest

from mininet.cli import CLI
from mininet.vm import QEMU


@pytest.fixture
def terminal( monkeypatch ):
    cli = object.__new__( CLI )
    vm = object.__new__( QEMU )
    vm.windows, vm.agent = False, True
    vm.process = Mock()
    vm.process.poll.return_value = None
    cli.mn = dict( vm1=vm, h1=object() )
    cli.messages = []
    monkeypatch.setattr( 'mininet.cli.error', cli.messages.append )
    monkeypatch.setattr( 'mininet.cli.output', cli.messages.append )
    master, slave = os.openpty()
    try:
        with os.fdopen( slave ) as cli.stdin, os.fdopen( os.dup( slave ), 'w' ) as cli.stdout:
            yield cli, master, vm
    finally:
        os.close( master )


def testConsole( terminal ):
    cli, master, vm = terminal
    saved = termios.tcgetattr( cli.stdin )

    def readUntil( marker ):
        data = b''
        while marker not in data:
            assert select.select( [ master ], [], [], 3 )[ 0 ], data
            data += os.read( master, 1024 )

    def interact( guest, detach ):
        with guest:
            guest.settimeout( 3 )
            readUntil( b'Ctrl-]' )
            assert not termios.tcgetattr( cli.stdin )[ 3 ] & ( termios.ECHO | termios.ISIG )
            guest.sendall( b'login: \xff' )
            readUntil( b'login: \xff' )
            if detach:
                os.write( master, b'abc\x03\x1d' )
                with guest.makefile( 'rb' ) as stream:
                    assert stream.read() == b'abc\x03'

    # Detach, reconnect, then let the guest close its end.
    with ThreadPoolExecutor( 1 ) as pool:
        for detach in True, False:
            port, guest = socket.socketpair()
            vm.serial = Mock( return_value=port )
            task = pool.submit( interact, guest, detach )
            cli.onecmd( 'console vm1' )
            task.result()
            assert port.fileno() == -1
            assert termios.tcgetattr( cli.stdin ) == saved
    assert not cli.messages


def testConsoleError( terminal, monkeypatch ):
    cli, _, vm = terminal
    saved = termios.tcgetattr( cli.stdin )
    poller = Mock()
    poller.poll.side_effect = OSError( 'disconnected' )
    monkeypatch.setattr( 'mininet.cli.poll', lambda: poller )
    with socket.socket() as port:
        vm.serial = Mock( return_value=port )
        cli.onecmd( 'console vm1' )
        assert port.fileno() == -1
    assert 'disconnected' in cli.messages.pop()
    assert termios.tcgetattr( cli.stdin ) == saved


def testConsoleGuard( terminal ):
    cli, _, vm = terminal
    vm.windows = True
    cli.onecmd( 'console vm1' )
    assert 'COM1' in cli.messages.pop()
    for line in ( 'console', 'console vm1 h1', 'vnc h1', 'console missing' ):
        cli.onecmd( line )
        assert cli.messages.pop()


def testNoninteractive( terminal, tmp_path, monkeypatch ):
    cli, _, vm = terminal
    vm.serial = Mock()
    vm.gui, vm.vncSocket = True, tmp_path / 'vnc'
    launch = Mock()
    monkeypatch.setattr( 'mininet.cli.vncViewer', launch )
    script = tmp_path / 'commands'
    script.write_text( 'console vm1\nvnc vm1\n' )
    with socket.socket( socket.AF_UNIX ) as server:
        server.bind( str( vm.vncSocket ) )
        cli.do_source( str( script ) )
        assert not cli.sourcing
        cli.serving = True
        cli.onecmd( 'console vm1' )
        cli.onecmd( 'vnc vm1' )
        cli.serving = False
        cli.stdin = io.StringIO()
        cli.onecmd( 'console vm1' )
        cli.onecmd( 'vnc vm1' )
    vm.serial.assert_not_called()
    launch.assert_not_called()
    assert len( cli.messages ) == 6
    for message in cli.messages[ ::2 ]:
        assert 'interactive' in message
    for message in cli.messages[ 1::2 ]:
        assert 'ssvncviewer' in message and str( vm.vncSocket ) in message


def testVnc( terminal, tmp_path, monkeypatch ):
    cli, _, vm = terminal

    class Network( dict ):
        terms = []

    cli.mn = Network( cli.mn )
    vm.gui = False
    cli.onecmd( 'vnc vm1' )
    assert 'gui=True' in cli.messages.pop()
    vm.gui, vm.vncSocket = True, tmp_path / 'vnc'
    cli.onecmd( 'vnc vm1' )
    assert 'socket' in cli.messages.pop()
    monkeypatch.setattr( 'mininet.term.which', lambda _: '/usr/bin/ssvncviewer' )
    launch = Mock()
    monkeypatch.setattr( 'mininet.term.Popen', launch )
    with socket.socket( socket.AF_UNIX ) as server:
        server.bind( str( vm.vncSocket ) )
        server.listen()
        monkeypatch.delenv( 'DISPLAY', raising=False )
        cli.onecmd( 'vnc vm1' )
        assert 'ssvncviewer' in cli.messages.pop()
        monkeypatch.setenv( 'DISPLAY', ':1' )
        monkeypatch.setenv( 'SUDO_UID', '0' )
        cli.onecmd( 'vnc vm1' )
        assert 'ssvncviewer' in cli.messages.pop()
        launch.assert_not_called()

        monkeypatch.setenv( 'SUDO_UID', '1234' )
        user = Mock( pw_uid=1234, pw_gid=4321, pw_dir=str( tmp_path ), pw_name='viewer' )
        monkeypatch.setattr( 'mininet.term.getpwuid', lambda _: user )

        def start( cmd, **options ):
            fd, = options[ 'pass_fds' ]
            assert cmd == [ '/usr/bin/ssvncviewer', 'fd=%d' % fd ]
            assert options[ 'user' ] == 1234 and options[ 'group' ] == 4321
            assert options[ 'extra_groups' ] == []
            assert options[ 'env' ][ 'DISPLAY' ] == ':1'
            os.write( fd, b'connected' )
            return viewer

        viewer = Mock()
        viewer.wait.side_effect = subprocess.TimeoutExpired( 'ssvncviewer', .25 )
        launch.side_effect = start
        cli.onecmd( 'vnc vm1' )
        assert cli.mn.terms == [ viewer ]
        server.settimeout( 3 )
        with server.accept()[ 0 ] as client:
            assert client.recv( 100 ) == b'connected'
