"""VM release pins, guest disks, commands and VM nodes."""

import hashlib
import json
from pathlib import Path
import runpy

import pytest

from mininet.vm import CloudHypervisor, QEMU


def testReleasePins( tmp_path, monkeypatch ):
    root = Path( __file__ ).resolve().parents[ 2 ]
    script = runpy.run_path( str( root / 'util/update-cloud-hypervisor-pins' ) )
    path = tmp_path / 'install.yml'
    original = ( root / 'ansible/install.yml' ).read_text()
    path.write_text( original )
    name = 'CLOUDHV.fd'
    url = script[ 'DOWNLOAD' ].format( 'edk2', 'ch-123', name )
    data = b'firmware'
    digest = hashlib.sha256( data ).hexdigest()
    asset = dict( name=name, browser_download_url=url, digest='sha256:' + digest )
    release = dict( tag_name='ch-123', assets=[ asset ], draft=False, prerelease=False )
    check = script[ 'digest' ]
    monkeypatch.setitem( check.__globals__, 'fetch', lambda _: data )
    assert check( release, 'edk2', 'ch-123', name ) == digest
    for key, bad in ( ( 'digest', None ), ( 'digest', 'sha256:' + '0' * 64 ),
                      ( 'browser_download_url', url + '.old' ), ( 'name', 'other' ) ):
        with monkeypatch.context() as patch:
            patch.setitem( asset, key, bad )
            with pytest.raises( ValueError ):
                check( release, 'edk2', 'ch-123', name )
    update = script[ 'update' ]
    pins = dict( cloud_hypervisor_version='v99.1', cloud_hypervisor_sha256='a' * 64,
                 cloudhv_version='ch-123', cloudhv_sha256=digest )
    monkeypatch.setitem( update.__globals__, 'pins', lambda: pins )
    update( path )
    assert all( key + ': ' + value in path.read_text() for key, value in pins.items() )
    broken = original.replace( 'cloudhv_sha256:', 'missing:' )
    path.write_text( broken )
    with pytest.raises( ValueError ):
        update( path )
    assert path.read_text() == broken


def testDisks( tmp_path ):
    from mininet.vm import Disk
    source = tmp_path / 'base'
    source.write_bytes( bytes( 512 ) )
    for name in ( 'a', 'b' ):
        folder = tmp_path / name
        folder.mkdir()
        disk = Disk( source, folder )
        assert disk.kind == 'raw' and disk.path.read_bytes() == bytes( 512 )
        disk.path.write_bytes( b'x' * 512 )
    assert source.read_bytes() == bytes( 512 )
    disk = Disk( source, tmp_path, persistent=True )
    try:
        with pytest.raises( BlockingIOError ):
            Disk( source, tmp_path, persistent=True )
        disk.path.write_bytes( b'QFI\xfb' + bytes( [ 0, 0, 0, 3 ] ) + bytes( 504 ) )
    finally:
        disk.close()
    assert Disk( source, tmp_path ).kind == 'qcow2'
    source.write_bytes( b'QFI\xfb' )
    with pytest.raises( ValueError ):
        Disk( source, tmp_path )
    assert not ( tmp_path / 'guest.img' ).exists()


def testSeed( tmp_path ):
    from mininet.vm import seedFiles, _fat
    nics = [ dict( id='nic0', mac='02:00:00:00:00:01', ip='10.0.0.2/24', mtu=1400 ),
             dict( id='nic1', mac='02:00:00:00:00:02', mtu=1500 ) ]
    files = seedFiles( 'vm1', nics, 'guest', [ 'ssh-ed25519 example' ] )
    assert json.loads( files[ 'meta-data' ] )[ 'local-hostname' ] == 'vm1'
    user = json.loads( files[ 'user-data' ].split( b'\n', 1 )[ 1 ] )
    assert user[ 'user' ][ 'name' ] == 'guest'
    assert user[ 'ssh_authorized_keys' ] == [ 'ssh-ed25519 example' ]
    assert b'vsock-listen -p 3:9000' in files[ 'user-data' ]
    assert user[ 'runcmd' ][ -1 ] == [ 'systemctl', 'enable', '--now', 'containernet-agent.service' ]
    qemu = seedFiles( 'vm1', nics, backend='qemu' )
    serial = json.loads( qemu[ 'user-data' ].split( b'\n', 1 )[ 1 ] )
    assert serial[ 'runcmd' ][ -1 ] == [ 'systemctl', 'start', 'qemu-guest-agent.service' ]
    config = json.loads( files[ 'network-config' ] )[ 'ethernets' ]
    assert config[ 'nic0' ][ 'addresses' ] == [ '10.0.0.2/24' ]
    assert config[ 'nic1' ][ 'match' ][ 'macaddress' ] == nics[ 1 ][ 'mac' ]
    assert config[ 'nic1' ][ 'dhcp4' ]
    seed = tmp_path / 'seed'
    _fat( seed, files )
    image = seed.read_bytes()
    assert image[ 43:54 ].strip() == b'cidata'
    assert image[ 512:5120 ] == image[ 5120:9728 ]
    import subprocess
    mount = tmp_path / 'mnt'
    mount.mkdir()
    subprocess.run( [ 'mount', '-t', 'vfat', '-o', 'ro,loop', seed, mount ], check=True )
    try:
        assert { f.name: f.read_bytes() for f in mount.iterdir() } == files
    finally:
        subprocess.run( [ 'umount', mount ], check=True )
    with pytest.raises( ValueError ):
        _fat( seed, { 'user-data': bytes( 1500000 ) } )


@pytest.mark.parametrize( 'params, provider', [
    ( {}, CloudHypervisor ), ( dict( backend='cloud-hypervisor' ), CloudHypervisor ),
    ( dict( backend='qemu' ), QEMU ) ] )
def testVMRegistration( tmp_path, monkeypatch, params, provider ):
    from mininet.net import Containernet
    net = Containernet( controller=None )
    image = tmp_path / 'image'
    options = dict( image=image, executable='/bin/false', firmware=image )
    with pytest.raises( FileNotFoundError ):
        net.addVM( 'vm1', **options )
    image.write_bytes( bytes( 512 ) )
    for invalid in ( dict( inNamespace=False ), dict( privatePids=False ),
                     dict( cpus=0 ), dict( memory=-1 ), dict( bootTimeout=float( 'nan' ) ),
                     dict( backend='bogus' ), dict( gui=True ), dict( backend='cloud-hypervisor', gui=True ) ):
        with pytest.raises( ValueError ):
            net.addVM( 'vm1', **invalid, **options )
    assert not net.hosts
    vm = net.addVM( 'vm1', **options, **params )
    try:
        assert isinstance( vm, provider ) and vm is net[ 'vm1' ]
        assert vm.privatePids and vm.inNamespace
        assert vm.netCmd( 'hostname' ).strip() == 'vm1'
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: path != '/dev/kvm' )
        with pytest.raises( RuntimeError, match='/dev/kvm' ):
            net.start()
        assert vm.directory is None and vm.shell is None
    finally:
        net.stop()


@pytest.mark.parametrize( 'windows, agent', [ ( True, True ), ( True, False ), ( False, True ) ] )
def testQEMUDevices( tmp_path, monkeypatch, windows, agent ):
    "Only the Windows agent needs a UART outside the firmware console."
    from types import SimpleNamespace
    vm = object.__new__( QEMU )
    vm.directory = tmp_path
    vm.disk = SimpleNamespace( kind='raw', path=tmp_path / 'disk' )
    vm.apiSocket, vm.serialSocket = tmp_path / 'api', tmp_path / 'serial'
    vm.windows, vm.agent = windows, agent
    vm.gui, vm.cpus, vm.memory = False, 2, 4096
    monkeypatch.setattr( 'mininet.vm.shutil.copyfile', lambda *_: None )
    cmd = vm._launch( [], None )
    assert ( 'virtio-pci.disable-legacy=on' in cmd ) == windows
    assert ( 'isa-serial.iobase=0x3e8' in cmd ) == ( windows and agent )
    assert ( 'virtio-serial-pci' in cmd ) == ( not windows and agent )


def testQMP( monkeypatch ):
    "An event can arrive between the request and the response."
    import socket
    vm = object.__new__( QEMU )
    vm.apiSocket = 'monitor'
    for response in ( { 'return': { 'running': True } },
                      { 'error': { 'desc': 'refused' } } ):
        client, server = socket.socketpair()
        with client, server:
            monkeypatch.setattr( 'mininet.vm._connect', lambda *_: client )
            server.sendall( b'{"QMP":{}}\r\n{"return":{}}\r\n{"event":"RESUME"}\r\n' +
                            json.dumps( response ).encode() + b'\r\n' )
            if 'error' in response:
                with pytest.raises( RuntimeError, match='refused' ):
                    vm._running( 1 )
            else:
                assert vm._running( 1 )
            with server.makefile( 'rb' ) as stream:
                assert [ json.loads( line )[ 'execute' ] for line in stream ] == [
                    'qmp_capabilities', 'query-status' ]


def testShutdownRetry( tmp_path ):
    from unittest.mock import Mock
    import subprocess
    vm = object.__new__( CloudHypervisor )
    vm.directory, vm.disk, vm.process = tmp_path, None, Mock()
    process = vm.process
    process.poll.return_value = None
    process.wait.side_effect = subprocess.TimeoutExpired( 'VMM', 1 )
    with pytest.raises( subprocess.TimeoutExpired ):
        vm.shutdown( graceful=False )
    process.kill.assert_called_once()
    assert vm.process is process and tmp_path.exists()
    process.poll.return_value = 1
    vm.shutdown()
    vm.shutdown()
    assert not tmp_path.exists()


@pytest.mark.parametrize( 'remove', [ False, True ] )
def testExternalCleanup( tmp_path, monkeypatch, remove ):
    "The manager can still release a VM after mn -c removed its workspace."
    import subprocess
    from mininet.net import Containernet
    from mininet.vm import Disk
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    net = Containernet( controller=None, lab='vm' if remove else 'vn' )
    try:
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/sleep',
                        persistent=True, seed=False )
        net.addLink( vm, net.addHost( 'h1' ) )
        monkeypatch.setattr( Path, 'is_char_device', lambda path: True )
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: True )
        monkeypatch.setattr( vm, '_launch', lambda *_: [ 'sleep', '120' ] )
        monkeypatch.setattr( vm, '_running', lambda _: True )
        net.start()
        folder, group = vm.directory, Path( vm.cgroupPath )
        assert folder.exists() and group.exists() and vm.taps
        subprocess.run( [ 'mn', '-c', '--lab', net.lab ], check=True )
        assert not folder.exists() and not group.exists()
        with pytest.raises( BlockingIOError ):
            Disk( image, tmp_path, persistent=True )
        if remove:
            assert net.removeVM( vm ) and not vm.taps
    finally:
        net.stop()
    net.stop()
    assert vm.shell is vm.process is vm.directory is vm.disk is None
    assert image.read_bytes() == bytes( 512 )
    Disk( image, tmp_path, persistent=True ).close()
    Containernet( controller=None, lab=net.lab ).stop()


def testForwarding( tmp_path ):
    from mininet.net import Containernet
    from mininet.link import TCLink
    image = tmp_path / 'image'
    image.touch()
    net = Containernet( controller=None )
    try:
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/false', ip='10.0.0.1/24' )
        link = net.addLink( net.addHost( 'h1' ), vm, cls=TCLink, params2=dict( mtu=1400 ) )
        net.build()
        assert vm.IP() == '10.0.0.1' and '10.0.0.1' not in link.intf2.ipAddr()
        mac = vm.MAC()
        net.delLink( link )
        link = net.addLink( 'h1', vm, cls=TCLink, params2=dict( mtu=1400 ) )
        assert vm.MAC() == mac
        nic, = vm._interfaces()
        assert nic == dict( id='nic0', tap='tap0', mac=vm.MAC(), mtu=1400, ip='10.0.0.1/24' )
        for delay in ( '10ms', '20ms' ):
            link.intf2.config( delay=delay )
            for dev in ( 'tap0', link.intf2.name ):
                assert 'mirred' in vm.netCmd( 'tc filter show dev', dev, 'ingress' )
    finally:
        net.stop()


def testAgentCommand( monkeypatch ):
    from unittest.mock import Mock
    vm = object.__new__( CloudHypervisor )
    vm.process, vm.state, vm.commandTimeout = Mock(), 'ready', 3
    vm.process.poll.return_value = None
    vm.windows = False
    vm.stdin = vm.stdout = vm.vsockSocket = None
    vm.waiting = False
    sock = Mock()
    sock.recv.side_effect = [ b'OK 1\n', b'{"return":{"pid":7}}\n',
                              b'{"return":{"exited":true,"exitcode":23,',
                              b'"out-data":"YQpiCg==","err-data":"Yw=="}}\n' ]
    monkeypatch.setattr( 'mininet.vm._connect', lambda *_: __import__( 'contextlib' ).nullcontext( sock ) )
    vm.sendCmd( 'example' )
    assert vm.waitOutput() == 'a\nb\nc' and vm.lastExitCode == 23
    assert not vm.waiting
    vm.state = 'booted'
    with pytest.raises( RuntimeError, match='qemu-ga' ):
        vm.cmd( 'hostname' )


@pytest.mark.parametrize( 'backend', [ CloudHypervisor, QEMU ] )
def testWindowsAgent( monkeypatch, backend ):
    import base64
    from contextlib import nullcontext
    from threading import Lock
    from time import monotonic
    from unittest.mock import Mock
    vm = object.__new__( backend )
    vm.name = 'vm1'
    vm.windows = vm.agent = True
    vm._serialLock = Lock()
    vm.process, vm.state, vm.commandTimeout = Mock(), 'booted', 3
    vm.process.poll.return_value = None
    vm.serialSocket, vm.vsockSocket = 'serial', 'vsock'
    sock = Mock()

    connect = Mock( return_value=nullcontext( sock ) )
    monkeypatch.setattr( 'mininet.vm._connect', connect )
    monkeypatch.setattr( 'mininet.vm.monotonic_ns', Mock( side_effect=[ 11, 12, 13 ] ) )
    sock.recv.side_effect = [ b'boot\n\xff{"return":-1}\n', b'partial\xff{"return":', b'11}\n',
                              b'{"return":{}}\n', b'\xff{"return":12}\n',
                              b'{"return":{"pid":7}}\n', b'{"return":{"exited":true,"exitcode":23}}\n',
                              b'\xff{"return":13}\n', b'{"return":{"pid":8}}\n',
                              b'{"return":{"exited":true,"exitcode":0}}\n' ]
    with pytest.raises( TimeoutError, match='COM1' ):
        vm._ready( monotonic() )
    connect.assert_not_called()
    pause = Mock()
    monkeypatch.setattr( 'mininet.vm.sleep', pause )
    vm._ready( monotonic() + 3 )
    pause.assert_not_called()
    assert vm.state == 'ready'
    assert connect.call_args.args[ 0 ] == vm.serialSocket
    reset, sync = sock.sendall.call_args_list[ 0 ].args[ 0 ].splitlines()
    assert reset == b'\xff'
    assert json.loads( sync ) == { 'execute': 'guest-sync-delimited', 'arguments': { 'id': 11 } }
    with pytest.raises( RuntimeError, match='COM1' ):
        vm.serial()
    helper = r'C:\Program Files\QGA\cnet-timeout.exe'
    monkeypatch.setattr( 'mininet.vm.monotonic', lambda: 10 )
    assert vm.pexec( 'echo "test argument"&exit /b 23' ) == ( '', '', 23 )
    command = json.loads( sock.sendall.call_args_list[ -2 ].args[ 0 ] )[ 'arguments' ]
    assert command[ 'path' ] == helper
    assert command[ 'arg' ] == [ '3000', r'C:\Windows\System32\cmd.exe /d /q /k "echo off"' ]
    assert base64.b64decode( command[ 'input-data' ] ).splitlines()[ 0 ] == b'echo "test argument"&exit /b 23'
    path = r'C:\Program Files\example.exe'
    assert vm.pexec( [ path, 'one argument' ], timeout=.125 ) == ( '', '', 0 )
    command = json.loads( sock.sendall.call_args_list[ -2 ].args[ 0 ] )[ 'arguments' ]
    assert command == { 'path': helper, 'arg': [ '125', '"%s" "one argument"' % path ],
                        'capture-output': True }


def testAgentDeadline():
    import socket
    from time import monotonic
    from mininet.vm import _exchange
    first, second = socket.socketpair()
    with first, second, pytest.raises( TimeoutError ):
        _exchange( first, monotonic() + .05, b'probe' )


def testRemovalRetry():
    from unittest.mock import Mock
    vm = object.__new__( CloudHypervisor )
    vm.shell = Mock()
    vm.shell.poll.return_value = None
    vm.process = Mock()
    vm.process.poll.return_value = None
    vm.taps, vm.ports, vm.removing = { 'a': 'tap1' }, { 'a': 1 }, set()
    vm._api, vm._net = Mock(), Mock()
    vm._present = Mock( return_value=True )
    vm._wait = Mock( side_effect=[ TimeoutError(), None ] )
    with pytest.raises( TimeoutError ):
        vm.detachNIC( 'a' )
    assert vm.taps == { 'a': 'tap1' }
    vm._net.assert_not_called()
    vm.detachNIC( 'a' )
    vm._api.assert_called_once_with( 'remove-device', { 'id': 'nic1' } )
    vm._net.assert_called_once_with( 'ip', 'tuntap', 'del', 'tap1', 'mode', 'tap' )
    assert not vm.taps and not vm.removing


def testCleanupOwnership( tmp_path, monkeypatch ):
    from mininet import vm
    monkeypatch.setattr( vm, '_VM_ROOT', tmp_path )
    tmp_path.chmod( 0o700 )
    own, foreign, other, link = [ tmp_path / ( 'vm-' + c * 32 ) for c in 'abcd' ]
    for path in ( own, foreign, other ):
        path.mkdir( mode=0o700 )
    link.symlink_to( foreign )
    ( foreign / 'owner' ).write_text( 'unrelated' )
    for path, lab in ( ( own, '' ), ( other, 'aa' ) ):
        ( path / 'owner' ).write_text( 'containernet-vm %s %s' % ( path.name, lab ) )
    assert vm.vmLabs() == { '', 'aa' }
    vm.cleanVMs( '' )
    assert not own.exists() and foreign.exists() and link.is_symlink()
    assert vm.vmLabs() == { 'aa' }


def testPartialBoot( tmp_path, monkeypatch ):
    "The second guest misses the deadline. Both launches must unwind."
    from mininet.net import Containernet
    from mininet import vm
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    net = Containernet( controller=None )
    guests = []
    monkeypatch.setattr( vm, '_VM_ROOT', tmp_path / 'vms' )
    monkeypatch.setattr( vm.Path, 'is_char_device', lambda path: True )
    monkeypatch.setattr( vm.os, 'access', lambda path, mode: True )
    try:
        for name, backend in ( ( 'vm1', 'cloud-hypervisor' ), ( 'vm2', 'qemu' ) ):
            guest = net.addVM( name, image, backend=backend, seed=False, executable='/bin/sleep',
                               firmware=image, bootTimeout=1 )
            guests.append( guest )
            monkeypatch.setattr( guest, '_command', lambda deadline: [ '/bin/sleep', '20' ] )

        def running( operation, **kwargs ):
            if operation == 'power-button':
                guests[ 0 ].process.terminate()
            return { 'state': 'Running' }

        monkeypatch.setattr( guests[ 0 ], '_api', running )
        with pytest.raises( TimeoutError, match='vm2' ):
            net.start()
        assert not vm.vmLabs()
        assert all( g.process is None and g.shell is None for g in guests )
    finally:
        net.stop()


def testTapDeadline():
    from unittest.mock import Mock
    vm = object.__new__( CloudHypervisor )
    vm.state, vm.bootDeadline, vm.netPexec = 'starting', 0, Mock()
    with pytest.raises( TimeoutError ):
        vm._net( 'ip', 'link' )
    vm.netPexec.assert_not_called()
