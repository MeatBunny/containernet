"""VM interface discovery and configuration."""

from contextlib import nullcontext
import base64
import ipaddress
import json
import re
import socket
import subprocess
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from mininet.vm import QEMU, VMIntf, seedFiles


def testLiveSetIPRequiresAgent():
    "An agentless running guest cannot accept a live address change."
    vm = object.__new__( QEMU )
    vm.process, vm.state, vm.agent = None, 'created', False
    intf = object.__new__( VMIntf )
    intf.node, intf.params = vm, {}
    intf.setIP( '192.0.2.1/24' )
    vm.process, vm.state = Mock(), 'booted'
    vm.process.poll.return_value = None
    vm.taps = { intf: 'tap0' }
    with pytest.raises( RuntimeError, match='qemu-ga' ):
        intf.setIP( '192.0.2.2/24' )
    assert intf.ip == '192.0.2.1'


def _nic( *addresses, name='ens4' ):
    return { 'name': name, 'hardware-address': '02-00-00-00-00-AB',
             'ip-addresses': [ { 'ip-address': addr, 'prefix': prefix }
                               for addr, prefix in addresses ] }


@pytest.fixture
def guest( monkeypatch ):
    vm = object.__new__( QEMU )
    vm.name, vm.process, vm.windows = 'vm1', None, False
    intf = object.__new__( VMIntf )
    intf.node, intf.name, intf.params, intf.mac = vm, 'vm1-eth0', {}, '02:00:00:00:00:ab'
    intf.setIP( '192.0.2.1/24' )
    vm.process, vm.state, vm.commandTimeout = Mock(), 'ready', 1
    vm.process.poll.return_value = None
    vm.intfs, vm.nameToIntf = { 0: intf }, { intf.name: intf }
    vm.taps, vm.removing = { intf: 'tap0' }, set()
    vm._agent = lambda _: nullcontext()
    vm._checkedGuest = Mock()
    rpc = Mock()
    monkeypatch.setattr( 'mininet.vm._rpc', rpc )
    return vm, intf, rpc


def testGuestInterfaces( guest ):
    vm, intf, rpc = guest
    intf.params[ 'managed' ] = False
    rpc.return_value = [ dict( name='lo' ), _nic( ( '198.51.100.1', 24 ), ( '2001:db8::1', 64 ) ) ]
    expected = dict( name='ens4', mac=intf.mac, addresses=[ '198.51.100.1/24', '2001:db8::1/64' ] )
    assert vm.guestInterfaces() == { intf.name: expected }
    assert vm.guestInterfaces( intf.name ) == vm.guestInterfaces( intf ) == expected
    assert vm.IP() == '192.0.2.1'
    with pytest.raises( RuntimeError, match='running VM' ):
        vm.setMAC( '02:00:00:00:00:01' )
    assert intf.updateMAC() == '02:00:00:00:00:ab'
    with pytest.raises( RuntimeError, match='unmanaged' ):
        intf.setIP( '192.0.2.2/24' )
    rpc.return_value = []
    with pytest.raises( RuntimeError, match='No guest' ):
        vm.guestInterfaces()
    intf.params.clear()
    rpc.return_value = [ _nic(), _nic( name='ens5' ) ]
    with pytest.raises( RuntimeError, match='Ambiguous' ):
        intf.setIP( '192.0.2.2/24' )
    vm._checkedGuest.assert_not_called()


def testDefaultRoute( guest ):
    vm, _, _ = guest
    vm.agent = True
    vm.setDefaultRoute( 'via 192.0.2.254' )
    assert vm._checkedGuest.call_args.args[ 0 ] == [
        'ip', 'route', 'replace', 'default', 'via', '192.0.2.254' ]
    vm.process, vm.agent, vm.seed = None, False, True
    vm.setDefaultRoute( 'via 192.0.2.1' )
    nics = [ dict( id='nic0', mac='02:00:00:00:00:01', mtu=1500, ip='192.0.2.2/24' ) ]
    files = seedFiles( vm.name, nics, gateway=vm.gateway )
    nic = json.loads( files[ 'network-config' ] )[ 'ethernets' ][ 'nic0' ]
    assert nic[ 'routes' ] == [ dict( to='0.0.0.0/0', via='192.0.2.1' ) ]
    vm.seed = False
    with pytest.raises( NotImplementedError ):
        vm.setDefaultRoute( 'via 192.0.2.1' )


@pytest.mark.parametrize( 'nic', [ dict( ip='192.0.2.2/32' ), dict( ip='198.51.100.2/24' ),
                                   dict( ip='192.0.2.2/24', managed=False ), {} ] )
def testUnreachableGateway( guest, nic ):
    "The seed leaves out a gateway that no static address reaches, and the guest still boots."
    vm, _, _ = guest
    nics = [ dict( id='nic0', mac='02:00:00:00:00:01', mtu=1500, **nic ) ]
    with patch( 'mininet.vm.error' ) as log:
        files = seedFiles( vm.name, nics, gateway=ipaddress.ip_address( '192.0.2.1' ) )
    assert b'routes' not in files[ 'network-config' ]
    assert log.call_args.args[ 0 ].startswith( 'vm1: no default route via 192.0.2.1' )


def testRefusedRoute( guest ):
    "A route that the guest refuses is an error message. A failure of the agent stays an exception."
    vm, _, _ = guest
    vm.agent = True
    vm.pexec = Mock( return_value=( '', 'Nexthop has invalid gateway', 2 ) )
    del vm._checkedGuest
    for route, text in ( ( 'via 198.51.100.1', 'invalid gateway' ), ( 'dev eth0', 'dev eth0' ),
                         ( 'via 2001:db8::1', '2001:db8::1' ) ):
        with patch( 'mininet.vm.error' ) as log:
            vm.setDefaultRoute( route )
        message, = log.call_args.args
        assert message.startswith( 'vm1: ' ) and text in message
    vm.pexec.assert_called_once()
    vm.pexec.side_effect = RuntimeError( 'agent failure' )
    with pytest.raises( RuntimeError, match='agent failure' ):
        vm.setDefaultRoute( 'via 198.51.100.1' )


@pytest.mark.parametrize( 'windows', [ False, True ] )
def testDetachedGuest( guest, windows ):
    from mininet.cli import CLI
    from mininet.control import run
    vm, _, rpc = guest
    vm.windows, vm.waiting, vm.shell, vm.stdin = windows, False, True, None
    vm.commandTimeout = 30
    rpc.side_effect = [ dict( pid=7 ), { 'exited': True, 'exitcode': 7, 'out-data': 'BDAK' } ]
    reader, writer = socket.socketpair()
    with reader, writer, reader.makefile() as stdin:
        cli = CLI( { 'test-vm': vm }, stdin=stdin, script='/dev/null' )
        cli.serving = True
        assert run( cli, 'test-vm exit 7', 2 ) == ( '\x040\n', 7, False, False )
    request = rpc.call_args_list[ 0 ].args[ -1 ]
    if windows:
        assert base64.b64decode( request[ 'input-data' ] ).splitlines()[ 0 ] == b'exit 7'
        assert 0 < int( request[ 'arg' ][ 0 ] ) <= 2000
    else:
        assert request[ 'arg' ][ -1 ] == 'exit 7'
        assert 0 < float( request[ 'arg' ][ 2 ] ) <= 2


def testGuestCLIError( guest, monkeypatch ):
    "A guest worker timeout leaves the prompt ready for the next line."
    from mininet.cli import CLI
    vm, _, rpc = guest
    vm.waiting, vm.shell, vm.stdin = False, True, None
    rpc.side_effect = [ TimeoutError( 'agent timeout' ), dict( pid=7 ), dict( exited=True, exitcode=0 ) ]
    errors = Mock()
    monkeypatch.setattr( 'mininet.cli.error', errors )
    with open( '/dev/null' ) as stdin:
        cli = CLI( { 'vm1': vm }, stdin=stdin, script='/dev/null' )
        cli.onecmd( 'vm1 sleep 5' )
        errors.assert_called_once_with( 'TimeoutError: agent timeout\n' )
        assert cli.exitCode == 1 and not vm.waiting
        cli.onecmd( 'vm1 true' )
        assert cli.exitCode == 0


@pytest.mark.parametrize( 'line, text', [
    ( 'xterm vm1', 'console vm1' ), ( 'x vm1 xeyes', 'console vm1' ),
    ( 'iperf vm1 vm1', 'Use the VM as the client' ) ] )
def testPromptGuest( guest, monkeypatch, line, text ):
    "A command that a VM cannot do leaves the prompt ready and starts no tunnel."
    from mininet.cli import CLI
    from mininet.net import Containernet
    vm, _, _ = guest
    vm.inNamespace = vm.privatePids = True
    vm.pid = 1
    errors, xauth = [], Mock( return_value=( '', '', 0 ) )
    monkeypatch.setenv( 'DISPLAY', 'localhost:10' )
    monkeypatch.setattr( 'mininet.term.errRun', xauth )
    for module in 'cli', 'term':
        monkeypatch.setattr( 'mininet.%s.error' % module, errors.append )
    net = Containernet( controller=None )
    net.nameToNode[ 'vm1' ] = vm
    try:
        with open( '/dev/null' ) as stdin:
            cli = CLI( net, stdin=stdin, script='/dev/null' )
            assert not cli.onecmd( line )
    finally:
        del net.nameToNode[ 'vm1' ]
        net.stop()
    assert text in ''.join( errors )
    xauth.assert_not_called()


def testSourceGuestStatus( guest, tmp_path ):
    "A host's status marker must not overwrite the next guest's output or exit code."
    from mininet.cli import CLI
    from mininet.control import run
    from mininet.node import Host
    vm, _, rpc = guest
    vm.waiting, vm.shell, vm.stdin = False, True, None
    rpc.side_effect = [ dict( pid=7 ), { 'exited': True, 'exitcode': 7, 'out-data': 'BDAK' } ]
    script = tmp_path / 'commands'
    script.write_text( 'h1 echo first\nvm1 exit 7\n' )
    host = Host( 'h1' )
    try:
        reader, writer = socket.socketpair()
        with reader, writer, reader.makefile() as stdin:
            cli = CLI( { 'h1': host, 'vm1': vm }, stdin=stdin, script='/dev/null' )
            cli.serving = True
            assert run( cli, 'source ' + str( script ), 5 ) == ( 'first\n\x040\n', 7, False, False )
    finally:
        host.terminate()


@pytest.mark.parametrize( 'windows', [ False, True ] )
def testInterruptGuest( guest, windows ):
    vm, _, rpc = guest
    vm.windows, vm.waiting, vm.stdin = windows, False, None

    def reply( _sock, _end, op, args ):
        if op == 'guest-exec':
            if 'capture-output' in args:
                vm.sendInt()
                assert vm.waiting
                return dict( pid=7 )
            assert '7' in args[ 'arg' ]
            return dict( pid=8 )
        if args[ 'pid' ] == 8:
            return dict( exited=True )
        return dict( exited=rpc.call_count == 5, signal=15 )

    rpc.side_effect = reply
    vm.sendCmd( 'sleep 30' )
    assert vm.waitOutput() == '' and vm.lastExitCode == 143
    assert not vm.waiting


@pytest.mark.parametrize( 'overwrite', [ True, False ] )
def testReaddress( guest, overwrite ):
    vm, intf, rpc = guest
    intf.assignedIP = '192.0.2.1/24'
    old, new, other = ( '192.0.2.1', 24 ), ( '192.0.2.2', 24 ), ( '198.51.100.1', 24 )
    after = _nic( new, other ) if overwrite else _nic( old, new, other )
    rpc.side_effect = [ [ _nic( old, other ) ], [ after ] ]
    vm.setIP( '192.0.2.2', prefixLen=24, intf=intf, overwrite=overwrite )
    assert vm.IP() == '192.0.2.2'
    vm._checkedGuest.assert_called_once()
    cmd, _ = vm._checkedGuest.call_args.args
    assert cmd[ 4: ] == [ 'ens4', intf.mac, '', '192.0.2.1/24' if overwrite else '', '192.0.2.2/24' ]


def testFailedReplacement( guest ):
    "Run the guest script with a fake ip command that refuses the new address."
    vm, intf, rpc = guest
    intf.assignedIP = '192.0.2.1/24'
    rpc.return_value = [ _nic( ( '192.0.2.1', 24 ) ) ]

    def refuse( cmd, _deadline ):
        shell, flags, script, arg0, _, _, *args = cmd
        fake = 'PATH=; ip() { echo "$@"; [ "$3" != "192.0.2.2/24" ]; }\n'
        result = subprocess.run( [ shell, flags, fake + script, arg0, 'lo', '00:00:00:00:00:00', *args ],
                                 capture_output=True, text=True, check=False )
        assert result.returncode and result.stdout.splitlines() == [
            'link set dev lo up', 'address del 192.0.2.1/24 dev lo',
            'address replace 192.0.2.2/24 dev lo' ]
        raise RuntimeError( 'refused' )

    vm._checkedGuest.side_effect = refuse
    with pytest.raises( RuntimeError, match='refused.*Observed.*192.0.2.1/24' ):
        intf.setIP( '192.0.2.2/24' )
    assert vm.IP() == '192.0.2.1'


@pytest.mark.parametrize( 'taken', [ False, True ] )
def testAddressReady( guest, taken ):
    "Run the guest script in a host: it ends with a usable IPv6 address, also when another host has it."
    from mininet.net import Containernet
    vm, _, _ = guest
    old, other, new = [ '2001:db8::%d/64' % i for i in ( 1, 2, 3 ) ]
    net = Containernet( controller=None )
    try:
        host = net.addHost( 'h1', ip=old )
        port = net.addLink( host, net.addHost( 'h2', ip=other ) ).intf1
        net.start()

        def run( cmd, _deadline ):
            _, err, code = host.pexec( cmd )
            if code:
                raise RuntimeError( err )

        vm._checkedGuest = run
        address = other if taken else new
        vm._linuxNIC( dict( name=port.name, mac=port.mac ), address, old, None, None )
        state, = re.findall( 'inet6 2001:db8::.*', port.ipAddr() )
        assert address in state and 'tentative' not in state
    finally:
        net.stop()


@pytest.mark.parametrize( 'promote', [ 0, 1 ] )
@pytest.mark.parametrize( 'new', [ '192.0.2.2', '192.0.2.3' ] )
def testReplacePrimary( guest, promote, new ):
    """setIP() replaces the primary address of a subnet, also with one that the guest has.
       The kernel, here that of a host, keeps or removes the other addresses."""
    from mininet.net import Containernet
    vm, intf, rpc = guest
    net = Containernet( controller=None )
    try:
        host = net.addHost( 'h1', ip='192.0.2.1/24', mac=intf.mac )
        port = net.addLink( host, net.addHost( 'h2' ) ).intf1
        net.start()
        for name, value in ( 'all', 0 ), ( port.name, promote ):
            host.cmd( 'sysctl -qw net/ipv4/conf/%s/promote_secondaries=%d' % ( name, value ) )
        port.setIP( '192.0.2.3/24', overwrite=False )

        def addresses():
            return re.findall( r'inet ([\d.]+)/24', port.ipAddr() )

        def run( cmd, _deadline ):
            _, err, code = host.pexec( cmd )
            if code:
                raise RuntimeError( err )

        vm._checkedGuest = run
        rpc.side_effect = lambda *_: [ _nic( *( ( addr, 24 ) for addr in addresses() ), name=port.name ) ]
        intf.assignedIP = '192.0.2.1/24'
        assert addresses() == [ '192.0.2.1', '192.0.2.3' ]
        intf.setIP( new + '/24' )
        assert set( addresses() ) == ( { '192.0.2.3', new } if promote else { new } )
        assert vm.IP() == new
    finally:
        net.stop()


def testHotplugRename( guest ):
    "udev can rename a newly detected adapter before the first ip command."
    vm, intf, rpc = guest
    rpc.side_effect = [ [ _nic( name='eth0' ) ], [ _nic( name='ens8' ) ],
                        [ _nic( ( '192.0.2.1', 24 ), name='ens8' ) ] ]
    vm._checkedGuest.side_effect = [ RuntimeError( 'No such device' ), '' ]
    deadline = monotonic() + 1
    vm._configureNIC( intf, deadline )
    assert [ ( cmd[ 4 ], cmd[ 5 ], end ) for cmd, end in
             ( call.args for call in vm._checkedGuest.call_args_list ) ] == [
                 ( 'eth0', intf.mac, deadline ), ( 'ens8', intf.mac, deadline ) ]
    assert intf.assignedIP == '192.0.2.1/24'


def testExistingAddress( guest ):
    vm, intf, rpc = guest
    rpc.return_value = [ _nic( ( '192.0.2.1', 24 ) ) ]
    vm._configureNIC( intf, monotonic() + 1 )
    vm._checkedGuest.assert_not_called()
    assert intf.assignedIP is None


def testUnverifiedAddress( guest ):
    vm, intf, rpc = guest
    rpc.return_value = [ _nic( ( '198.51.100.1', 24 ) ) ]
    with pytest.raises( RuntimeError, match='Observed.*198.51.100.1/24' ):
        intf.setIP( '192.0.2.2/24' )
    assert vm.IP() == '192.0.2.1' and intf.assignedIP is None


@pytest.mark.parametrize( 'ip, family', [ ( '192.0.2.1', 'IPv4' ), ( '2001:db8::1', 'IPv6' ) ] )
def testWindowsNIC( guest, ip, family ):
    vm, intf, rpc = guest
    vm.windows, vm._powershell = True, Mock()
    intf.params[ 'mtu' ] = 1400
    intf.ip = ip
    name = "Ethernet ' $x"
    rpc.side_effect = [ [], [ _nic( name=name ) ], [ _nic( ( ip, 24 ), name=name ) ] ]
    vm._configureNIC( intf, monotonic() + 2 )
    script, _ = vm._powershell.call_args.args
    assert name not in script and '02-00-00-00-00-ab' in script
    assert 'New-NetIPAddress' in script and script.index( 'New-NetIPAddress' ) < script.index( 'Remove-NetIPAddress' )
    assert 'Get-NetIPAddress' in script and 'Tentative' in script and 'Preferred' in script
    assert '-AddressFamily ' + family in script
    assert '-NlMtuBytes 1400' in script and script.count( '-PolicyStore ActiveStore' ) == 3


def testVMRequests( tmp_path ):
    from mininet.net import Containernet
    image = tmp_path / 'base'
    image.touch()
    net = Containernet( controller=None )
    try:
        vm = net.addVM( 'vm1', image, executable='/bin/false', firmware=image )
        peer = net.addHost( 'h1' )
        for nodes, params in ( ( ( peer, vm ), dict( params2=dict( ip='fe80::1%eth0/64' ) ) ),
                               ( ( vm, peer ), dict( params1=dict( ip='192.0.2.1/33' ) ) ) ):
            with pytest.raises( ValueError ):
                net.addLink( *nodes, **params )
            assert not net.links and not peer.intfs and not vm.intfs
        first = net.addLink( peer, vm ).intf2
        second = net.addLink( vm, peer, params1=dict( ip=None ) ).intf1
        spare = net.addLink( peer, vm, params2=dict( ip='192.0.2.2/24', managed=False ) ).intf2
        with pytest.raises( ValueError, match='Duplicate VM MAC' ):
            net.addLink( vm, peer, addr1=first.mac.upper() )
        with pytest.raises( ValueError, match='Duplicate VM MAC' ):
            second.setMAC( first.mac )
        nics = vm._interfaces()
        seed = json.loads( seedFiles( vm.name, nics )[ 'network-config' ] )[ 'ethernets' ]
        assert seed[ 'nic0' ][ 'addresses' ] == [ '10.0.0.1/8' ]
        assert seed[ 'nic1' ][ 'dhcp4' ] and 'nic2' not in seed
        assert spare in vm.taps
        for intf in first, second, spare:
            vm._configureNIC( intf, monotonic() + 1 )  # No agent call.
        first.setIP( '192.0.2.1/24' )
        assert first.requestedIP
    finally:
        net.stop()
