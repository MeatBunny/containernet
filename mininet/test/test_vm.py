"""VM release pins, guest disks, commands and VM nodes."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys

import pytest

from mininet.vm import CloudHypervisor, Disk, QEMU, seedFiles, writeFatDisk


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


@pytest.mark.parametrize( 'kind', [ 'raw', 'qcow2' ] )
def testDisks( tmp_path, monkeypatch, kind ):
    monkeypatch.chdir( tmp_path )
    source = tmp_path / 'base image'
    subprocess.run( [ 'qemu-img', 'create', '-f', kind, source, '1M' ], check=True )
    subprocess.run( [ 'qemu-io', '-f', kind, '-c', 'write -P 1 0 512', source ], check=True )
    original = source.read_bytes()
    other = tmp_path / 'other'
    other.mkdir()
    with closing( Disk( source.name, tmp_path ) ) as first:
        assert first.kind == 'qcow2' and first.path.parent == tmp_path
        cmd = [ 'qemu-img', 'info', '--output=json', first.path ]
        info = json.loads( subprocess.check_output( cmd ) )
        assert info[ 'format' ] == 'qcow2' and info[ 'virtual-size' ] == 1024 * 1024
        assert info[ 'backing-filename' ] == str( source )
        assert info[ 'backing-filename-format' ] == kind
        with closing( Disk( source, other ) ) as second:
            subprocess.run( [ 'qemu-io', '-f', 'qcow2', '-c', 'write -P 2 0 512', first.path ],
                            check=True )
            for disk, pattern in ( ( first, 2 ), ( second, 1 ) ):
                raw = disk.path.parent / 'result'
                subprocess.run( [ 'qemu-img', 'convert', '-O', 'raw', disk.path, raw ], check=True )
                assert raw.read_bytes()[ :512 ] == bytes( [ pattern ] ) * 512
        with pytest.raises( BlockingIOError ):
            Disk( source, tmp_path, persistent=True )
        for persistent in ( True, False ):
            with pytest.raises( ValueError, match='backing file' ):
                Disk( first.path, other, persistent=persistent )
    assert source.read_bytes() == original
    with closing( Disk( source, tmp_path, persistent=True ) ) as disk:
        assert disk.kind == kind and disk.path == source
        with pytest.raises( BlockingIOError ):
            Disk( source, tmp_path, persistent=True )
        with pytest.raises( BlockingIOError ):
            Disk( source, other )


def testBlockDevice( tmp_path ):
    "The image can be a block device, for example a logical volume."
    source = tmp_path / 'base'
    source.write_bytes( bytes( 1024 * 1024 ) )
    loop = subprocess.check_output( [ 'losetup', '--find', '--show', source ], text=True ).strip()
    try:
        # udevd holds a shared lock on a new device for a moment
        subprocess.run( [ 'udevadm', 'settle' ], check=True )
        with closing( Disk( loop, tmp_path ) ) as disk:
            info = json.loads( subprocess.check_output( [ 'qemu-img', 'info', '--output=json', disk.path ] ) )
            assert info[ 'backing-filename' ] == loop and info[ 'virtual-size' ] == 1024 * 1024
        with closing( Disk( loop, tmp_path, persistent=True ) ) as disk:
            assert disk.kind == 'raw' and str( disk.path ) == loop
    finally:
        subprocess.run( [ 'losetup', '-d', loop ], check=True )


@pytest.mark.parametrize( 'kind', [ 'raw', 'qcow2' ] )
def testReflink( tmp_path, kind ):
    source = tmp_path / 'base'
    subprocess.run( [ 'qemu-img', 'create', '-f', kind, source, '1M' ], check=True )
    probe = tmp_path / 'probe'
    if subprocess.run( [ 'cp', '--reflink=always', source, probe ] ).returncode:
        with pytest.raises( subprocess.CalledProcessError, match='--reflink=always' ):
            Disk( source, tmp_path, reflink=True )
        assert not ( tmp_path / 'guest.img' ).exists()
        Disk( source, tmp_path, persistent=True ).close()
        return
    with closing( Disk( source, tmp_path, reflink=True ) ) as disk:
        assert disk.kind == kind and not disk.overlay
        assert disk.path.read_bytes() == source.read_bytes()
        with closing( Disk( source, tmp_path, persistent=True ) ):
            disk.path.write_bytes( b'private' )
            assert source.read_bytes() == probe.read_bytes()


def testDiskFailure( tmp_path, monkeypatch ):
    source = tmp_path / 'base'
    for invalid in ( b'QFI\xfb', bytes( 513 ), b'' ):
        source.write_bytes( invalid )
        with pytest.raises( ValueError ):
            Disk( source, tmp_path )
    subprocess.run( [ 'qemu-img', 'create', '-f', 'qcow2', '-o',
                      'data_file=%s' % ( tmp_path / 'data' ), source, '1M' ], check=True )
    with pytest.raises( ValueError, match='external data file' ):
        Disk( source, tmp_path )
    ( tmp_path / 'data' ).unlink()
    source.write_bytes( bytes( 512 ) )
    prefix = [ 'mnexec', '-g', 'group' ]

    def fail( cmd, check, timeout ):
        assert cmd[ :4 ] == prefix + [ 'qemu-img' ] and check and timeout == 2
        cmd[ -1 ].write_bytes( b'partial' )
        raise subprocess.TimeoutExpired( cmd, timeout )

    monkeypatch.setattr( subprocess, 'run', fail )
    with pytest.raises( subprocess.TimeoutExpired ):
        Disk( source, tmp_path, prefix=prefix, timeout=2 )
    assert list( tmp_path.iterdir() ) == [ source ]
    Disk( source, tmp_path, persistent=True ).close()
    existing = tmp_path / 'guest.img'
    existing.symlink_to( source )
    with pytest.raises( FileExistsError ):
        Disk( source, tmp_path )
    assert existing.is_symlink() and source.read_bytes() == bytes( 512 )


@pytest.mark.parametrize( 'persistent', [ False, True ] )
def testCloudHypervisorDisks( tmp_path, persistent ):
    vm = object.__new__( CloudHypervisor )
    vm.directory, vm.windows, vm.cpus, vm.memory = tmp_path, False, 2, 1024
    vm.apiSocket, vm.serialSocket = tmp_path / 'api', tmp_path / 'serial'
    image, seed = tmp_path / 'image', tmp_path / 'seed'
    subprocess.run( [ 'qemu-img', 'create', '-f', 'qcow2', image, '1M' ], check=True )
    with closing( Disk( image, tmp_path, persistent=persistent ) ) as vm.disk:
        cmd = vm._launch( [], seed )
        assert '--kernel' not in cmd and cmd[ cmd.index( '--firmware' ) + 1 ] == vm.firmware
        guest, config = cmd[ cmd.index( '--disk' ) + 1: ]
        backing = '' if persistent else ',backing_files=on'
        assert guest == 'path=%s,image_type=qcow2%s' % ( vm.disk.path, backing )
        assert config == 'path=%s,image_type=raw,readonly=on' % seed


def testSeed( tmp_path ):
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
    # The commands and files of the user come first, and those of Containernet stay.
    own = dict( packages=[ 'jq' ], hostname='own', runcmd=[ 'touch /own' ],
                write_files=[ dict( path='/own.conf', content='own' ) ] )
    seeded = seedFiles( 'vm1', nics, 'guest', userData=own )
    merged = json.loads( seeded[ 'user-data' ].split( b'\n', 1 )[ 1 ] )
    assert merged[ 'packages' ] == [ 'jq' ] and merged[ 'hostname' ] == 'own'
    assert merged[ 'user' ] == user[ 'user' ]
    for key in 'runcmd', 'write_files':
        assert merged[ key ] == own[ key ] + user[ key ]
    config = json.loads( files[ 'network-config' ] )[ 'ethernets' ]
    assert config[ 'nic0' ][ 'addresses' ] == [ '10.0.0.2/24' ]
    assert config[ 'nic1' ][ 'match' ][ 'macaddress' ] == nics[ 1 ][ 'mac' ]
    assert config[ 'nic1' ][ 'dhcp4' ] and config[ 'nic1' ][ 'optional' ]
    # The guest downloads packages only after it has its lease.
    assert not json.loads( seeded[ 'network-config' ] )[ 'ethernets' ][ 'nic1' ][ 'optional' ]
    seed = tmp_path / 'seed'
    files[ 'agent.deb' ] = bytes( range( 256 ) ) * 10
    writeFatDisk( str( seed ), files )
    assert seed.stat().st_mode & 0o777 == 0o600
    image = seed.read_bytes()
    assert image[ 43:54 ].strip() == b'cidata'
    assert image[ 512:5120 ] == image[ 5120:9728 ]
    mount = tmp_path / 'mnt'
    mount.mkdir()
    subprocess.run( [ 'mount', '-t', 'vfat', '-o', 'ro,loop', seed, mount ], check=True )
    try:
        assert { f.name: f.read_bytes() for f in mount.iterdir() } == files
    finally:
        subprocess.run( [ 'umount', mount ], check=True )
    with pytest.raises( FileExistsError ):
        writeFatDisk( seed, files )
    assert seed.read_bytes() == image
    link = tmp_path / 'link'
    link.symlink_to( tmp_path / 'missing' )
    with pytest.raises( FileExistsError ):
        writeFatDisk( link, files )
    assert link.is_symlink() and not link.exists()


def testInvalidFatDisk( tmp_path ):
    path = tmp_path / 'disk'
    for name in ( '', '.', '..', 'a.', 'a/b', 'a\\b', 'é', 'a\0b', 'a' * 65,
                  'cidata', 'NUL.txt', 'file0002.dat', 'DATA', 1 ):
        with pytest.raises( ValueError ):
            writeFatDisk( path, { name: b'a', 'data': b'b' } )
    for files in ( [], {}, { 'a': b'' }, { 'a': 'text' }, { 'a': bytes( 1500000 ) },
                   { str( i ): b'a' for i in range( 112 ) } ):
        with pytest.raises( ValueError ):
            writeFatDisk( path, files )
    assert not path.exists()


def testFatWriteFailure( tmp_path, monkeypatch ):
    from unittest.mock import mock_open
    path = tmp_path / 'disk'
    stream = mock_open()
    stream.return_value.write.side_effect = OSError( 'disk full' )
    monkeypatch.setattr( 'mininet.vm.open', stream, raising=False )
    path.touch()
    with pytest.raises( OSError, match='disk full' ):
        writeFatDisk( path, { 'data': b'a' } )
    assert not path.exists()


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
                     dict( persistent=True, reflink=True ),
                     dict( diskSize='2G', persistent=True ), dict( diskSize='2G', reflink=True ),
                     dict( userData={ 'packages': [ 'jq' ] }, seed=False ),
                     dict( persistent='false' ), dict( reflink='false' ),
                     dict( memory=-1 ), dict( bootTimeout=float( 'nan' ) ),
                     dict( backend='bogus' ), dict( gui=True ), dict( backend='cloud-hypervisor', gui=True ),
                     dict( firmware=False ),
                     dict( cdrom=image ), dict( kernel=image, cmdline='quiet' ) ):
        with pytest.raises( ValueError ):
            net.addVM( 'vm1', **{ **options, **invalid } )
    assert not net.hosts
    vm = net.addVM( 'vm1', cpus=300, **options, **params )
    try:
        assert isinstance( vm, provider ) and vm is net[ 'vm1' ] and vm.firmware == image
        assert vm.privatePids and vm.inNamespace and vm.cpus == 300
        assert vm.netCmd( 'hostname' ).strip() == 'vm1'
        if provider is QEMU:
            assert net.addVM( 'bios', **{ **options, **params, 'firmware': False } ).firmware is None
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: path != '/dev/kvm' )
        with pytest.raises( RuntimeError, match='/dev/kvm' ):
            net.start()
        assert vm.directory is None and vm.shell is None
    finally:
        net.stop()


def testVMOptions( tmp_path, monkeypatch ):
    "The options of addVM() reach the overlay and the seed of the guest."
    from time import monotonic
    from mininet.net import Containernet
    image, directory = tmp_path / 'image', tmp_path / 'vm'
    image.write_bytes( bytes( 512 ) )
    directory.mkdir()
    net = Containernet( controller=None )
    try:
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/false', diskSize='2M',
                        userData={ 'packages': [ 'jq' ] } )
        vm.directory = directory
        monkeypatch.setattr( vm, '_launch', lambda nics, seed: seed )
        seed = vm._command( monotonic() + 10 )
        assert b'"packages": ["jq"]' in seed.read_bytes()
        info = json.loads( subprocess.check_output( [ 'qemu-img', 'info', '--output=json', vm.disk.path ] ) )
        assert info[ 'virtual-size' ] == 2 * 1024 * 1024 and info[ 'backing-filename' ] == str( image )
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
    # fstrim in the guest frees space on the lab machine.
    assert 'if=none,id=disk,discard=unmap,format=raw,file=%s' % vm.disk.path in cmd
    assert ( 'virtio-pci.disable-legacy=on' in cmd ) == windows
    assert ( 'isa-serial.iobase=0x3e8' in cmd ) == ( windows and agent )
    assert ( 'virtio-serial-pci' in cmd ) == ( not windows and agent )
    assert ' '.join( cmd ).count( 'if=pflash' ) == 2
    vm.firmware = None
    assert 'pflash' not in ' '.join( vm._launch( [], None ) )


def testQEMUBoot( tmp_path, monkeypatch ):
    "A VM on QEMU can start an installer from a CD with a kernel command line of its own."
    from time import monotonic
    from mininet.net import Containernet
    files = dict( ( name, tmp_path / name ) for name in ( 'image', 'cdrom', 'kernel', 'initramfs' ) )
    for path in files.values():
        path.write_bytes( bytes( 512 ) )
    monkeypatch.setattr( 'mininet.vm.shutil.copyfile', lambda *_: None )
    net = Containernet( controller=None )
    try:
        vm = net.addVM( 'vm1', backend='qemu', executable='/bin/false', firmware=files[ 'image' ],
                        cmdline='autoinstall console=ttyS0', **files )
        net.addLink( vm, net.addHost( 'h1' ) )
        vm.directory = tmp_path
        cmd = vm._command( monotonic() + 10 )
        options = dict( zip( cmd, cmd[ 1: ] ) )
        assert options[ '-kernel' ] == str( files[ 'kernel' ] )
        assert options[ '-initrd' ] == str( files[ 'initramfs' ] )
        assert options[ '-append' ] == 'autoinstall console=ttyS0'
        disc, = [ arg for arg in cmd if 'media=cdrom' in arg ]
        assert 'readonly=on' in disc and disc.endswith( 'file=%s' % files[ 'cdrom' ] )
        # The guest boots from the disk as soon as the disk has a system. Linux sees no
        # IDE drive after a direct start, because OVMF did not turn the ports on.
        assert 'virtio-blk-pci,drive=disk,bootindex=1' in cmd and 'scsi-cd,drive=cd,bootindex=2' in cmd
        # A CD does not change the PCI slot of a NIC, which gives the NIC its name in the guest.
        cards = [ arg.partition( ',' )[ 0 ] for arg in cmd ]
        assert cards.index( 'virtio-net-pci' ) < cards.index( 'virtio-scsi-pci' )
    finally:
        net.stop()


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


def testSlowPowerOff():
    "The hypervisor of a slow guest is not terminated while the guest powers off."
    from unittest.mock import Mock
    vm = object.__new__( CloudHypervisor )
    vm.name, vm.directory, vm.disk, vm.process = 'vm1', None, None, Mock()
    process, vm._powerButton = vm.process, Mock()
    process.poll.return_value = None

    def wait( timeout ):
        if timeout < 20:
            raise subprocess.TimeoutExpired( 'VMM', timeout )
        process.poll.return_value = 0

    process.wait.side_effect = wait
    vm.shutdown()
    vm._powerButton.assert_called_once()
    process.terminate.assert_not_called()
    assert vm.process is None and vm.state == 'stopped'


@pytest.mark.parametrize( 'remove', [ False, True ] )
def testExternalCleanup( tmp_path, monkeypatch, remove ):
    "The manager can still release a VM after mn -c removed its workspace."
    from mininet.net import Containernet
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


def testRestart( tmp_path, monkeypatch ):
    "A guest keeps its links after a failed boot and after a stop."
    from mininet.net import Containernet
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    running = []
    net = Containernet( controller=None )
    try:
        net.start()
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/sleep', seed=False, bootTimeout=1 )
        intf = net.addLink( vm, net.addHost( 'h1' ) ).intf1
        monkeypatch.setattr( Path, 'is_char_device', lambda path: True )
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: True )
        monkeypatch.setattr( vm, '_launch', lambda *_: [ 'sleep', '120' ] )
        monkeypatch.setattr( vm, '_running', lambda _: running )
        with pytest.raises( TimeoutError, match='guest boot' ):
            vm.start()
        running.append( True )
        for _ in range( 2 ):
            vm.start()
            assert not vm.removing
            for dev in 'tap0', intf.name:
                assert vm.netCmd( 'tc filter show dev', dev, 'ingress' ).count( 'mirred' ) == 1
            vm.removing.add( intf )
            vm.shutdown( graceful=False )
        net.delLink( net.links[ 0 ] )
        assert not vm.taps and 'tap0' not in vm.netCmd( 'ip link' )
    finally:
        net.stop()


def testTimeoutLog( tmp_path, monkeypatch ):
    "QEMU stays alive after a KVM error: the timeout must show its output."
    from time import monotonic
    from mininet.net import Containernet
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    net = Containernet( controller=None )
    try:
        net.start()
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/sleep', seed=False, bootTimeout=10 )
        monkeypatch.setattr( Path, 'is_char_device', lambda path: True )
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: True )
        monkeypatch.setattr( vm, '_launch', lambda *_: [ 'sh', '-c', 'echo hypervisor error >&2; exec sleep 120' ] )
        monkeypatch.setattr( vm, '_running', lambda _: 'error' in ( vm.directory / 'log' ).read_text() )
        vm.start()
        with pytest.raises( TimeoutError, match='(?s)waiting for the guest.*hypervisor error' ):
            vm._wait( lambda _: False, monotonic(), 'the guest' )
    finally:
        net.stop()


def testCounters( tmp_path, monkeypatch ):
    "A boot timeout on Cloud Hypervisor shows its threads, what its devices did, the kernel file and the serial output."
    from mininet.net import Containernet
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    shown, reads, seconds, readText = [], iter( ( 5, 12 ) ), iter( ( 1, 4 ) ), Path.read_text

    def read( path, *args, **kwargs ):
        if path.name == 'cgroup.threads':
            return '7\n'
        if path == Path( '/proc/7/task/7/stat' ):
            return '7 (vcpu (0)) R%s %d 0 0\n' % ( ' 0' * 10, next( seconds ) * os.sysconf( 'SC_CLK_TCK' ) )
        if path.parent == Path( '/proc/7' ):
            return dict( comm='vcpu (0)\n', wchan='kvm_vcpu_halt' )[ path.name ]
        return readText( path, *args, **kwargs )

    def wait( *_args ):
        raise TimeoutError( 'guest boot' )

    def api( operation, **_kwargs ):
        assert operation == 'counters'
        return { '_disk0': { 'read_ops': next( reads ), 'write_ops': 3, 'name': 'disk' } }

    port, guest = socket.socketpair()
    guest.sendall( b'early line\r\n' * 70 + b'\x1b[2JKernel panic\r\n' )
    guest.close()
    net = Containernet( controller=None )
    try:
        net.start()
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/sleep', seed=False )
        monkeypatch.setattr( vm, 'serial', lambda **_: port )
        monkeypatch.setattr( Path, 'is_char_device', lambda path: True )
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: True )
        monkeypatch.setattr( 'mininet.vm.error', shown.append )
        monkeypatch.setattr( vm, '_launch', lambda *_: [ 'sh', '-c', 'exec sleep 120', '--kernel', str( image ) ] )
        monkeypatch.setattr( vm, '_wait', wait )
        monkeypatch.setattr( vm, '_api', api )
        monkeypatch.setattr( Path, 'read_text', read )
        with pytest.raises( TimeoutError, match='guest boot' ):
            vm.start()
        assert vm.process is vm.directory is None
    finally:
        net.stop()
    waits, text, kernel, serial = shown
    assert '%s: 512 bytes, SHA-256 %s\n' % ( image, hashlib.sha256( bytes( 512 ) ).hexdigest() ) in kernel
    changes, total = text.splitlines()
    assert 'CPU time of vcpu (0) 7 (ms) +3000' in changes
    assert '_disk0 read_ops +7' in changes and 'write_ops' not in changes
    assert '_disk0 read_ops 12, _disk0 write_ops 3' in total and waits.endswith( ': vcpu (0) kvm_vcpu_halt\n' )
    assert serial.count( 'early line\n' ) == 69 and serial.endswith( '\n[2JKernel panic\n' )


@pytest.mark.parametrize( 'refused', [ None, 'screendump', 'human-monitor-command', 'no file' ] )
def testTimeoutState( tmp_path, monkeypatch, refused ):
    "A boot timeout on QEMU shows the CPUs and the screen, and it stays a timeout without them."
    from mininet.net import Containernet
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    shown = []

    def qmp( operation, timeout=3, **arguments ):
        if operation == refused:
            raise ConnectionError( 'QMP disconnected' )
        if operation == 'screendump' and not refused:
            Path( arguments[ 'filename' ] ).write_bytes( b'picture' )
        return '\r\nCPU#0\r\nRAX=1\r\nRIP=%d HLT=0\r\nCR0=1\r\n' % ( len( shown ) - 2 )

    net = Containernet( controller=None )
    try:
        net.start()
        vm = net.addVM( 'vm1', image, backend='qemu', gui=True, firmware=image, executable='/bin/sleep',
                        seed=False, bootTimeout=1 )
        monkeypatch.setattr( Path, 'is_char_device', lambda path: True )
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: True )
        monkeypatch.setattr( 'mininet.vm.error', shown.append )
        monkeypatch.setattr( 'tempfile.tempdir', str( tmp_path ) )
        monkeypatch.setattr( vm, '_launch', lambda *_: [ 'sleep', '120' ] )
        monkeypatch.setattr( vm, '_running', lambda _: False )
        monkeypatch.setattr( vm, '_qmp', qmp )
        with pytest.raises( TimeoutError, match='guest boot' ):
            vm.start()
        assert vm.process is vm.directory is None
    finally:
        net.stop()
    _threads, counters, *states, last = shown
    assert counters.startswith( '*** vm1 has used ' ) and '. In 3 s: ' in counters
    pictures = list( tmp_path.glob( 'vm1-*' ) )
    if refused:
        assert not pictures
        if refused == 'no file':
            assert last.startswith( '*** Cannot show the state of vm1: ' ) and 'screen.png' in last
        else:
            assert last == '*** Cannot show the state of vm1: QMP disconnected\n'
    else:
        path, = pictures
        assert path.read_bytes() == b'picture' and str( path ) in last
    if refused == 'human-monitor-command':
        assert not states
    else:
        first, second = states
        assert 'CPU time' in first and first.endswith( ':\nCPU#0\nRIP=0 HLT=0\n' )
        assert second.endswith( ':\nCPU#0\nRIP=1 HLT=0\n' )


_SLOW_EXIT = """
import ctypes, fcntl, os, signal, struct, time
signal.pthread_sigmask( signal.SIG_BLOCK, [ signal.SIGTERM ] )
ctypes.CDLL( None ).prctl( 1, signal.SIGTERM )  # PR_SET_PDEATHSIG, the launcher ended
os.setsid()
tun = open( '/dev/net/tun', 'r+b', buffering=0 )
fcntl.ioctl( tun, 0x400454ca, struct.pack( '16sH22x', b'tap0', 0x1002 ) )  # TUNSETIFF, a tap without a header
print( 'ready', flush=True )
signal.sigwait( [ signal.SIGTERM ] )
if not os.fork():  # As io_uring does, keep only the tap after the exit.
    os.closerange( 3, tun.fileno() )
    os.closerange( tun.fileno() + 1, 256 )
    time.sleep( .5 )
time.sleep( .5 )
"""


@pytest.mark.parametrize( 'persistent', [ False, True ] )
def testRestartAfterKill( tmp_path, monkeypatch, persistent ):
    "A hypervisor that ends after its launcher still holds the disk and the tap."
    from mininet.net import Containernet
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    net = Containernet( controller=None )
    try:
        net.start()
        vm = net.addVM( 'vm1', image, firmware=image, executable='/bin/sleep', seed=False,
                        bootTimeout=10, persistent=persistent )
        net.addLink( vm, net.addHost( 'h1' ) )
        monkeypatch.setattr( Path, 'is_char_device', lambda path: True )
        monkeypatch.setattr( 'mininet.vm.os.access', lambda path, mode: True )
        monkeypatch.setattr( vm, '_launch', lambda *_: [ sys.executable, '-c', _SLOW_EXIT ] )
        monkeypatch.setattr( vm, '_running', lambda _: 'ready' in ( vm.directory / 'log' ).read_text() )
        for stop in vm.shutdown, lambda: net.delLink( net.links[ 0 ] ):
            vm.start()
            vm.process.kill()
            vm.process.wait( timeout=5 )
            stop()
        assert not vm.taps and 'tap0' not in vm.netCmd( 'ip link' )
    finally:
        net.stop()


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


def testMonitorDescriptor():
    "The nodes of a large lab take the descriptors below 1024."
    from concurrent.futures import Future
    import fcntl
    import resource
    import socket
    vm = object.__new__( CloudHypervisor )
    vm.waiting, vm.stdin, vm._result = True, None, Future()
    vm._result.set_result( 'output' )
    limits = resource.getrlimit( resource.RLIMIT_NOFILE )
    resource.setrlimit( resource.RLIMIT_NOFILE, ( max( 2048, limits[ 0 ] ), limits[ 1 ] ) )
    try:
        reader, writer = socket.socketpair()
        with reader, writer:
            vm.stdout = socket.socket( fileno=fcntl.fcntl( reader, fcntl.F_DUPFD, 1024 ) )
            with vm.stdout:
                assert vm.monitor( 0 ) == '' and vm.waiting
                writer.close()
                assert vm.monitor() == 'output' and not vm.waiting
    finally:
        resource.setrlimit( resource.RLIMIT_NOFILE, limits )


@pytest.mark.parametrize( 'backend', [ CloudHypervisor, QEMU ] )
def testWindowsAgent( tmp_path, monkeypatch, backend ):
    import base64
    from contextlib import nullcontext
    from threading import Lock
    from time import monotonic
    from unittest.mock import Mock
    vm = object.__new__( backend )
    vm.name, vm.directory = 'vm1', tmp_path
    ( tmp_path / 'log' ).touch()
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
    from unittest.mock import Mock, call
    vm = object.__new__( CloudHypervisor )
    vm.shell = Mock()
    vm.shell.poll.return_value = None
    vm.process = Mock()
    vm.process.poll.return_value = None
    vm.taps, vm.ports, vm.removing = { 'a': 'tap1' }, { 'a': 1 }, set()
    vm._api, vm._net, vm._waitTap = Mock(), Mock(), Mock()
    vm._present = Mock( return_value=True )
    vm._wait = Mock( side_effect=[ TimeoutError(), None ] )
    with pytest.raises( TimeoutError ):
        vm.detachNIC( 'a' )
    assert vm.taps == { 'a': 'tap1' }
    vm._net.assert_not_called()
    vm.detachNIC( 'a' )
    # No CPU of the guest runs during the removal.
    assert vm._api.mock_calls == [ call( 'pause', timeout=10 ), call( 'remove-device', { 'id': 'nic1' } ), call( 'resume' ) ]
    vm._net.assert_called_once_with( 'ip', 'tuntap', 'del', 'tap1', 'mode', 'tap' )
    assert not vm.taps and not vm.removing


def testFailedRemovalResumesGuest():
    from unittest.mock import Mock
    vm = object.__new__( CloudHypervisor )
    vm._api = Mock( side_effect=[ {}, TimeoutError( 'removal' ), {} ] )
    with pytest.raises( TimeoutError, match='removal' ):
        vm._removeNIC( 'nic1' )
    vm._api.assert_called_with( 'resume' )


def testPauseRetry():
    "After a failed pause, the CPUs of the guest wait until a second pause and its resume."
    from unittest.mock import Mock, call
    vm = object.__new__( CloudHypervisor )
    vm._api = Mock( side_effect=[ RuntimeError( 'pause' ), {}, {}, {} ] )
    vm._removeNIC( 'nic1' )
    pause = call( 'pause', timeout=10 )
    assert vm._api.mock_calls == [ pause, pause, call( 'remove-device', { 'id': 'nic1' } ), call( 'resume' ) ]
    vm._api.side_effect = [ RuntimeError( name ) for name in ( 'pause', 'pause', 'resume' ) ]
    with pytest.raises( RuntimeError, match='pause' ):
        vm._removeNIC( 'nic1' )


def testCleanupOwnership( tmp_path, monkeypatch ):
    from mininet import vm
    monkeypatch.setattr( vm, '_VM_ROOT', tmp_path )
    tmp_path.chmod( 0o700 )
    own, foreign, other, link, mode, user, marker = [ tmp_path / ( 'vm-' + c * 32 ) for c in 'abcdef0' ]
    target = tmp_path / 'target'
    for path in ( own, foreign, other, mode, user, marker, target ):
        path.mkdir( mode=0o700 )
    link.symlink_to( target )
    ( foreign / 'owner' ).write_text( 'unrelated' )
    # Each rejected entry has a marker with its own name, so only one check can reject it.
    for path, lab in ( ( own, '' ), ( other, 'aa' ), ( link, '' ), ( mode, '' ), ( user, '' ) ):
        ( path / 'owner' ).write_text( 'containernet-vm %s %s' % ( path.name, lab ) )
    ( tmp_path / 'marker' ).write_text( 'containernet-vm %s ' % marker.name )
    ( marker / 'owner' ).symlink_to( tmp_path / 'marker' )
    mode.chmod( 0o750 )
    os.chown( user, 1, 0 )
    for uid, rights in ( ( 1, 0o700 ), ( 0, 0o755 ) ):
        os.chown( tmp_path, uid, 0 )
        tmp_path.chmod( rights )
        assert not vm.vmLabs()
    tmp_path.chmod( 0o700 )
    assert vm.vmLabs() == { '', 'aa' }
    vm.cleanVMs( '' )
    assert not own.exists() and foreign.exists() and link.is_symlink()
    assert all( ( path / 'owner' ).exists() for path in ( target, mode, user, marker ) )
    assert vm.vmLabs() == { 'aa' }


def testCleanupOldWorkspaces( tmp_path, monkeypatch ):
    "The directory of earlier versions gets the same cleanup, with the same ownership checks."
    from mininet import vm
    monkeypatch.setattr( vm, '_VM_ROOT', tmp_path / 'vms' )
    monkeypatch.setattr( vm, '_OLD_VM_ROOT', tmp_path / 'old' )
    paths = []
    for root in tmp_path / 'vms', tmp_path / 'old':
        root.mkdir( mode=0o700 )
        paths.append( root / ( 'vm-' + 'a' * 32 ) )
        paths[ -1 ].mkdir( mode=0o700 )
        ( paths[ -1 ] / 'owner' ).write_text( 'containernet-vm %s ab' % paths[ -1 ].name )
    os.chown( tmp_path / 'old', 1, 0 )
    vm.cleanVMs( 'ab' )
    assert not paths[ 0 ].exists() and paths[ 1 ].exists() and not vm.vmLabs()
    os.chown( tmp_path / 'old', 0, 0 )
    assert vm.vmLabs() == { 'ab' }
    vm.cleanVMs( 'ab' )
    assert not paths[ 1 ].exists() and not vm.vmLabs()


def testWorkspaceParents():
    "No user can reserve the directory, and no parent has the age limit of /var/tmp."
    from mininet import vm
    for path in vm._VM_ROOT.parents:
        if path.exists():
            attrs = path.stat()
            assert attrs.st_uid == 0 and not attrs.st_mode & 0o022, path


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
            monkeypatch.setattr( guest, '_launch', lambda *_: [ '/bin/sleep', '20' ] )

        def running( operation, **kwargs ):
            if operation == 'power-button':
                guests[ 0 ].process.terminate()
            return { 'state': 'Running' }

        monkeypatch.setattr( guests[ 0 ], '_api', running )
        with pytest.raises( TimeoutError, match='vm2' ):
            net.start()
        assert not vm.vmLabs()
        assert all( g.process is g.shell is g.disk is g.directory is None for g in guests )
        Disk( image, tmp_path, persistent=True ).close()
    finally:
        net.stop()


def testTapDeadline():
    from unittest.mock import Mock
    vm = object.__new__( CloudHypervisor )
    vm.state, vm.bootDeadline, vm.netPexec = 'starting', 0, Mock()
    with pytest.raises( TimeoutError ):
        vm._net( 'ip', 'link' )
    vm.netPexec.assert_not_called()
