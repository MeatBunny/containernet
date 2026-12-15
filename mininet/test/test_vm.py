"""Cloud Hypervisor release pins, guest disks, commands and VM nodes."""

import hashlib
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
