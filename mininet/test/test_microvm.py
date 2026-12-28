"""Direct Linux boot on the existing Cloud Hypervisor backend."""

from contextlib import nullcontext
from time import monotonic
from unittest.mock import Mock

import pytest

from mininet.net import Containernet
from mininet.vm import MicroVM


@pytest.mark.parametrize( 'initrd, options', [ ( False, {} ), ( True, dict( seed=False ) ) ] )
def testDirectBoot( tmp_path, monkeypatch, initrd, options ):
    image = tmp_path / 'base'
    image.write_bytes( bytes( 512 ) )
    kernel = tmp_path / 'test kernel'
    kernel.touch()
    initramfs = tmp_path / 'initrd' if initrd else None
    if initrd:
        initramfs.touch()
    cmdline = 'console=ttyS0 root=/dev/vda rw' if initrd else ''
    monkeypatch.setattr( 'mininet.vm.CloudHypervisor.firmware', tmp_path / 'missing' )
    net = Containernet( controller=None )
    try:
        vm = net.addMicroVM( 'm1', image, kernel=kernel, initramfs=initramfs,
                             cmdline=cmdline, executable='/bin/false', **options )
        assert isinstance( vm, MicroVM ) and vm.agent and not vm.seed and not vm.firmware
        assert vm.cpus == 1 and vm.memory == 256
        with pytest.raises( ValueError, match='Duplicate node' ):
            net.addMicroVM( 'm1', image, kernel=kernel, cmdline=cmdline )
        vm.directory = tmp_path / 'vm'
        vm.directory.mkdir()
        command = vm._command( monotonic() + 10 )
        assert '--firmware' not in command and 'seed.img' not in ' '.join( command )
        assert command[ command.index( '--kernel' ) + 1 ] == str( kernel )
        assert command[ command.index( '--cmdline' ) + 1 ] == cmdline
        assert ( '--initramfs' in command ) == initrd
        if initrd:
            assert command[ command.index( '--initramfs' ) + 1 ] == str( initramfs )
        assert vm.disk.overlay and ',backing_files=on' in command[ -1 ]
        assert net.removeVM( vm ) and not ( tmp_path / 'vm' ).exists()
    finally:
        net.stop()


@pytest.mark.parametrize( 'generated, agent', [ ( True, True ), ( True, False ), ( False, True ) ] )
def testSeedDisk( tmp_path, generated, agent ):
    image, seed = tmp_path / 'base', tmp_path / 'seed'
    image.write_bytes( bytes( 512 ) )
    directory = tmp_path / 'vm'
    if generated:
        options = dict( seed=True, username='guest', sshKeys=[ 'example-key' ] )
        seed = directory / 'seed.img'
    else:
        seed.write_bytes( bytes( 512 ) )
        options = dict( seed=seed )
    if not agent:
        options[ 'agent' ] = False
    net = Containernet( controller=None )
    try:
        vm = net.addMicroVM( 'm1', image, kernel=image, cmdline='root=/dev/vda',
                             executable='/bin/false', **options )
        assert vm.agent is agent
        intf = net.addLink( vm, net.addHost( 'h1' ), params1=dict( ip='192.0.2.1/24' ) ).intf1
        vm.directory = directory
        directory.mkdir()
        command = vm._command( monotonic() + 10 )
        assert command[ command.index( '--disk' ) + 2 ] == 'path=%s,image_type=raw,readonly=on' % seed
        if generated:
            data = seed.read_bytes()
            assert b'"name": "guest"' in data and b'example-key' in data
            assert ( b'vsock-listen' in data ) == agent
            assert b'192.0.2.1/24' in data and intf.assignedIP == '192.0.2.1/24'
        else:
            assert intf.assignedIP is None
    finally:
        net.stop()
    assert not directory.exists()
    if not generated:
        assert seed.read_bytes() == bytes( 512 )


def testInvalidBoot( tmp_path ):
    image = tmp_path / 'image'
    image.touch()
    raw = tmp_path / 'seed'
    raw.write_bytes( bytes( 512 ) )
    options = dict( image=image, kernel=image, cmdline='root=/dev/vda', executable='/bin/false' )
    net = Containernet( controller=None )
    try:
        for invalid in ( dict( image=None ), dict( kernel=None ), dict( cmdline=None ),
                         dict( username='test' ), dict( seed=image ),
                         dict( seed=raw, username='test' ), dict( seed=raw, sshKeys=[] ),
                         dict( firmware=image ), dict( backend='qemu' ), dict( windows=True ),
                         dict( gui=True ), dict( sshKeys=[] ) ):
            with pytest.raises( ValueError ):
                net.addMicroVM( 'm1', **( options | invalid ) )
        with pytest.raises( FileNotFoundError ):
            net.addMicroVM( 'm1', **options, initramfs=tmp_path / 'missing' )
        with pytest.raises( FileNotFoundError ):
            net.addMicroVM( 'm1', **options, seed=tmp_path / 'missing' )
        with pytest.raises( IsADirectoryError ):
            net.addMicroVM( 'm1', **options, seed=tmp_path )
        assert not net.hosts
    finally:
        net.stop()


def testConvertedRoot( tmp_path, monkeypatch ):
    image = tmp_path / 'guest.raw'
    image.write_bytes( bytes( 512 ) )
    net = Containernet( controller=None )
    monkeypatch.setattr( MicroVM, 'assets', tmp_path )
    try:
        for invalid in ( dict( image=image ), dict( kernel=image ), dict( cmdline='custom' ),
                         dict( initramfs=image ), dict( agent=False ), dict( persistent=True ),
                         dict( reflink=True ), dict( seed=True ), dict( seed=image ),
                         dict( username='guest' ), dict( sshKeys=[] ) ):
            with pytest.raises( ValueError ):
                net.addMicroVM( 'm1', rootfs=image, **invalid )
        with pytest.raises( FileNotFoundError ):
            net.addMicroVM( 'm1', rootfs=image )
        for asset in ( 'kernel', 'initramfs' ):
            ( tmp_path / asset ).touch()
        with pytest.raises( ValueError, match='raw ext4 disk' ):
            net.addMicroVM( 'm1', rootfs=image )
        image.write_bytes( bytes( 1080 ) + b'\x53\xef' + bytes( 966 ) )
        vm = net.addMicroVM( 'm1', rootfs=image, seed=False, executable='/bin/false' )
        assert vm.kernel == tmp_path / 'kernel' and vm.initramfs == tmp_path / 'initramfs'
        assert vm.image == image and vm.agent and not vm.seed
    finally:
        net.stop()


@pytest.mark.parametrize( 'reply', [ b'bad json\n', b'{}\n', b'null\n' ] )
def testMalformedShutdown( tmp_path, monkeypatch, reply ):
    "An invalid agent reply cannot prevent termination and disk release."
    warn = Mock()
    monkeypatch.setattr( 'mininet.vm.warn', warn, raising=False )
    vm = object.__new__( MicroVM )
    vm.name = 'm1'
    vm.converted, vm.guestShell = True, '/run/cnet/bin/sh'
    vm.directory = tmp_path / 'vm'
    vm.directory.mkdir()
    process = vm.process = Mock()
    disk = vm.disk = Mock()
    process.poll.return_value = None
    sock = Mock()
    sock.recv.return_value = reply
    vm._agent = lambda _: nullcontext( sock )
    vm.shutdown()
    process.terminate.assert_called_once()
    process.wait.assert_called_once()
    disk.close.assert_called_once()
    warn.assert_called_once()
    assert 'Invalid guest agent reply' in warn.call_args.args[ 0 ]
    assert vm.state == 'stopped' and not ( tmp_path / 'vm' ).exists()


def testConverterErrors( tmp_path, monkeypatch ):
    from pathlib import Path
    import runpy
    import subprocess
    script = Path( __file__ ).resolve().parents[ 2 ] / 'util/prepare-microvm'
    convert = runpy.run_path( str( script ) )[ 'convert' ]
    target = tmp_path / 'guest.raw'
    client = Mock()
    image = client.images.get.return_value
    image.attrs = dict( Os='linux', Architecture='arm64' )
    with pytest.raises( ValueError, match='linux/amd64' ):
        convert( client, 'base', target )
    image.attrs[ 'Architecture' ] = 'amd64'
    target.write_text( 'keep' )
    with pytest.raises( FileExistsError ):
        convert( client, 'base', target )
    assert target.read_text() == 'keep'
    client.containers.create.assert_not_called()
    target.unlink()
    monkeypatch.setattr( subprocess, 'Popen', Mock( side_effect=FileNotFoundError ) )
    with pytest.raises( FileNotFoundError ):
        convert( client, 'base', target )
    container = client.containers.create.return_value
    container.start.assert_not_called()
    container.remove.assert_called_once_with( v=True )
    assert not list( tmp_path.iterdir() )
