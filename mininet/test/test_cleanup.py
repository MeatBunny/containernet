"""Cleanup errors must reach the caller without blocking unrelated work."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from mininet import clean, control
from mininet.node import OVSSwitch


def block( tmp_path, monkeypatch, program, args ):
    "Fail one operation, leaving the real tools available for verification."
    path = tmp_path / program
    path.write_text( '#!/bin/sh\ncase "$*" in %s) echo refused >&2; exit 17;; esac\n'
                     'exec %s "$@"\n' % ( args, shutil.which( program ) ) )
    path.chmod( 0o755 )
    monkeypatch.setenv( 'PATH', str( tmp_path ) + ':' + os.environ[ 'PATH' ] )


@pytest.fixture
def container():
    docker = shutil.which( 'docker' )
    cid = subprocess.check_output(
        [ docker, 'create', '--network=none', '--label=com.containernet',
          '--label=com.containernet.lab=ab', 'containernet_example:debian13', 'true' ],
        text=True ).strip()
    try:
        yield cid
    finally:
        subprocess.run( [ docker, 'rm', '-f', cid ], check=False )


def testDiscovery( tmp_path, monkeypatch ):
    monkeypatch.setenv( 'DOCKER_HOST', 'unix://' + str( tmp_path / 'missing' ) )
    with pytest.raises( RuntimeError, match='docker' ):
        clean.labs()
    with pytest.raises( RuntimeError, match='docker' ):
        clean.cleanup( None )


def testRemoval( container, tmp_path, monkeypatch ):
    block( tmp_path, monkeypatch, 'docker', 'rm*' )
    assert clean.cleanup( 'cd' ) == [ 'ab' ]
    for args in ( '--lab', 'ab' ), ( '--all', ):
        proc = subprocess.run( [ 'mn', '-c', *args ], text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=30 )
        assert proc.returncode == 1 and 'refused' in proc.stdout
        assert 'Cleanup complete' not in proc.stdout
    with pytest.raises( RuntimeError, match='refused' ) as failed:
        clean.cleanup( None )
    assert failed.value.left == [ 'ab' ]
    assert any( container.startswith( cid ) for cid, _ in clean.containers() )
    monkeypatch.setenv( 'EXIT_CODE', 'exited' )
    monkeypatch.setenv( 'EXIT_STATUS', '0' )
    with pytest.raises( RuntimeError, match='refused' ):
        control.stopPost( 'ab', tmp_path / 'env' )


def testForcedRemoval( container, tmp_path, monkeypatch ):
    block( tmp_path, monkeypatch, 'docker', 'stop*' )
    assert clean.cleanup( 'ab' ) == []
    assert not any( container.startswith( cid ) for cid, _ in clean.containers() )


def testUnnamedRemoval( tmp_path, monkeypatch ):
    docker = shutil.which( 'docker' )
    cid = subprocess.check_output(
        [ docker, 'create', '--network=none', '--label=com.containernet',
          'containernet_example:debian13', 'true' ], text=True ).strip()
    try:
        block( tmp_path, monkeypatch, 'docker', 'rm*' )
        with pytest.raises( RuntimeError, match='refused' ):
            clean.cleanup()
    finally:
        subprocess.run( [ docker, 'rm', '-f', cid ], check=False )


def testBridgeFailure( container, monkeypatch ):
    def unavailable():
        raise TimeoutError( 'OVS unavailable' )

    monkeypatch.setattr( OVSSwitch, 'bridgeOwners', unavailable )
    with pytest.raises( RuntimeError, match='OVS unavailable' ):
        clean.cleanup( None )
    assert not any( container.startswith( cid ) for cid, _ in clean.containers() )


def testFirewallFailure( tmp_path, monkeypatch ):
    rule = [ 'FORWARD', '-m', 'comment', '--comment', 'mininet-nat:ab.nat0', '-j', 'ACCEPT' ]
    subprocess.check_call( [ 'iptables', '-A' ] + rule )
    try:
        with monkeypatch.context() as env:
            block( tmp_path, env, 'iptables', '*-D*' )
            with pytest.raises( RuntimeError, match='refused' ):
                clean.cleanup( 'ab' )
    finally:
        subprocess.run( [ 'iptables', '-D' ] + rule, check=False )


def testDeviceNames():
    "A partial name in the default group must not select a device in another group."
    subprocess.check_call( [ 'ip', 'link', 'add', 'rep-eth0', 'group', '42', 'type', 'dummy' ] )
    try:
        subprocess.check_call( [ 'ip', 'link', 'add', 'rep-eth0x', 'type', 'dummy' ] )
        clean.cleanup()
        for name in 'rep-eth0', 'rep-eth0x':
            assert ( Path( '/sys/class/net' ) / name ).exists()
    finally:
        for name in 'rep-eth0', 'rep-eth0x':
            subprocess.run( [ 'ip', 'link', 'del', name ], check=False )
