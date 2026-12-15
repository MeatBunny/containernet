"""Cloud Hypervisor release pins, guest disks, commands and VM nodes."""

import hashlib
import json
from pathlib import Path
import runpy

import pytest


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
    config = json.loads( files[ 'network-config' ] )[ 'ethernets' ]
    assert config[ 'nic0' ][ 'addresses' ] == [ '10.0.0.2/24' ]
    assert config[ 'nic1' ][ 'match' ][ 'macaddress' ] == nics[ 1 ][ 'mac' ]
    assert config[ 'nic1' ][ 'dhcp4' ]
    seed = tmp_path / 'seed'
    _fat( seed, files )
    image = seed.read_bytes()
    assert image[ 43:54 ].strip() == b'cidata'
    assert image[ 512:5120 ] == image[ 5120:9728 ]
    assert all( data in image for data in files.values() )
    with pytest.raises( ValueError ):
        _fat( seed, { 'user-data': bytes( 1500000 ) } )
