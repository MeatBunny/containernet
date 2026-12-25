"""Cleanup errors must reach the caller without blocking unrelated work."""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest

from mininet import clean, control
from mininet.firewall import natLock
from mininet.net import Containernet
from mininet.node import OVSBridge, OVSSwitch
from mininet.util import LabInUse, lockLab


def block( tmp_path, monkeypatch, program, args, status=17 ):
    "Fail one operation, leaving the real tools available for verification."
    path = tmp_path / program
    path.write_text( '#!/bin/sh\ncase "$*" in %s) echo refused >&2; exit %d;; esac\n'
                     'exec %s "$@"\n' % ( args, status, shutil.which( program ) ) )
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
    block( tmp_path, monkeypatch, 'docker', '*' )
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


@pytest.mark.parametrize( 'operation', [ 'stop', 'removeExternal', 'detach' ] )
def testExternalRetry( tmp_path, monkeypatch, operation ):
    subprocess.check_call( [ 'ip', 'link', 'add', 'retrybr', 'type', 'bridge' ] )
    net = Containernet( controller=None, lab='ab' )
    try:
        switch = net.addSwitch( 's1', cls=OVSBridge )
        port = net.addExternal( 'retrybr', switch )
        lab = Path( '/sys/class/net' ) / port.name
        net.start()
        with monkeypatch.context() as env:
            block( tmp_path, env, 'ip', '"link del %s"' % port.name )
            with pytest.raises( RuntimeError, match='refused' ):
                if operation == 'stop':
                    net.stop()
                elif operation == 'detach':
                    switch.detach( port )
                else:
                    net.removeExternal( port )
        assert lab.exists() and net.externals[ 'retrybr' ][ 1 ] is port
        assert not net.stopped
        with pytest.raises( LabInUse ):
            lockLab( 'ab' ).close()
        if operation == 'stop':
            assert switch.shell is None
            net.stop()
        else:
            net.removeExternal( 'retrybr' )
        assert not lab.exists() and not net.externals
    finally:
        net.stop()
        clean.cleanup( 'ab' )
        subprocess.run( [ 'ip', 'link', 'del', 'retrybr' ], check=False )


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


def testReusedExternalName():
    subprocess.check_call( [ 'ip', 'link', 'add', 'retrybr', 'type', 'bridge' ] )
    net = Containernet( controller=None, lab='ab' )
    try:
        switch = net.addSwitch( 's1', cls=OVSBridge )
        port = net.addExternal( 'retrybr', switch )
        subprocess.check_call( [ 'ip', 'link', 'del', port.name ] )
        subprocess.check_call( [ 'ip', 'link', 'add', port.name, 'type', 'dummy' ] )
        try:
            net.stop()
            assert ( Path( '/sys/class/net' ) / port.name ).exists()
        finally:
            subprocess.run( [ 'ip', 'link', 'del', port.name ], check=False )
    finally:
        net.stop()
        subprocess.run( [ 'ip', 'link', 'del', 'retrybr' ], check=False )


def testLinkRetry( tmp_path, monkeypatch ):
    net = Containernet( controller=None )
    try:
        host = net.addHost( 'h1' )
        link = net.addLink( host, net.addHost( 'h2' ) )
        with monkeypatch.context() as env:
            block( tmp_path, env, 'ip', '"link del h1-eth0"' )
            with pytest.raises( RuntimeError, match='refused' ):
                net.delLink( link )
        assert link in net.links and host.nameToIntf[ 'h1-eth0' ] is link.intf1
        net.delLink( link )
        assert not host.nameToIntf
    finally:
        net.stop()


@pytest.fixture
def lab( monkeypatch ):
    net = Containernet( lab='ab', controller=None, ipBase='198.18.41.0/24' )
    try:
        yield net
    finally:
        monkeypatch.undo()
        try:
            net.stop()
        except Exception:
            clean.cleanup( 'ab' )
            raise


@pytest.mark.parametrize( 'program,pattern', [
    ( 'ip', '"link del ab.s1"' ), ( 'iptables', '*-D*' ), ( 'ip6tables', '*-D*' )
] )
def testBridgeRetry( lab, tmp_path, monkeypatch, program, pattern ):
    from mininet.nodelib import LinuxBridge
    switch = lab.addSwitch( 's1', cls=LinuxBridge )
    monkeypatch.setattr( switch, 'calls', lambda: ( 'iptables', 'ip6tables' ) )
    other = lab.addHost( 'h1' )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, program, pattern )
        with pytest.raises( RuntimeError, match='refused' ):
            lab.stop()
    assert other.shell is None and switch.shell is not None
    assert ( Path( '/sys/class/net/ab.s1' ).exists() == ( program == 'ip' ) )
    assert [ ipt for ipt, _, _, node in clean.fwRules() if node == 'ab.s1' ] == (
        [] if program == 'ip' else [ program ] )
    lab.stop()
    assert 'ab' not in clean.labs()


@pytest.mark.parametrize( 'pattern', [ '*-D*', '*"-t nat -S"*' ] )
def testNatRetry( lab, tmp_path, monkeypatch, pattern ):
    lab.addSwitch( 's1', cls=OVSBridge )
    nat = lab.addNAT()
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'iptables', pattern )
        with pytest.raises( RuntimeError, match='refused' ):
            lab.stop()
    assert nat.shell is not None and not lab.stopped
    assert any( node == nat.labName for _, _, _, node in clean.fwRules() )
    lab.stop()
    assert 'ab' not in clean.labs()


@pytest.mark.parametrize( 'recover', [ False, True ] )
def testForwardRetry( lab, tmp_path, monkeypatch, recover ):
    flag = Path( '/proc/sys/net/ipv4/ip_forward' )
    before = flag.read_text()
    try:
        flag.write_text( '0' )
        lab.addSwitch( 's1', cls=OVSBridge )
        lab.addNAT()
        lab.start()
        assert flag.read_text().strip() == '1'
        stop = ( lambda: clean.cleanup( 'ab' ) ) if recover else lab.stop
        with monkeypatch.context() as env:
            block( tmp_path, env, 'sysctl', '*ip_forward=0*' )
            with pytest.raises( RuntimeError, match='refused' ):
                stop()
        assert flag.read_text().strip() == '1'
        assert 'ab' in clean.labs()
        stop()
        assert flag.read_text().strip() == '0'
        flag.write_text( '1' )
        lab.stop()
        assert flag.read_text().strip() == '1'
    finally:
        flag.write_text( before )


def testForwardNodeCleanup( lab ):
    "Cleanup inside a node leaves the forwarding of the machine to the lab."
    flag = Path( '/proc/sys/net/ipv4/ip_forward' )
    before = flag.read_text()
    try:
        flag.write_text( '0' )
        host = lab.addHost( 'h1' )
        lab.addLink( host, lab.addSwitch( 's1', cls=OVSBridge ) )
        lab.addNAT()
        lab.start()
        assert 'Cleanup complete' in host.cmd( 'mn -c --lab ab' )
        assert flag.read_text().strip() == '1'
        lab.stop()
        assert flag.read_text().strip() == '0'
    finally:
        flag.write_text( before )


def testNatLock():
    "No other user can hold the lock that every cleanup takes."
    with socket.socket( socket.AF_UNIX, socket.SOCK_DGRAM ) as lock:
        lock.bind( '\0containernet-nat' )
        subprocess.run( [ 'mn', '-c', '--lab', 'ab' ], check=True, timeout=30 )
    assert Path( '/run/mininet-nat.lock' ).stat().st_mode & 0o777 == 0o600


def testNatLockSharedNamespace():
    "A nested container has its own /run, but the firewall of the machine."
    code = 'from mininet.firewall import natLock\nwith natLock(): pass'
    cmd = [ 'unshare', '--mount', 'sh', '-c', 'mount -t tmpfs none /run && exec timeout 5 "$@"',
            'sh', sys.executable, '-c', code ]
    with natLock():
        assert subprocess.run( cmd, check=False ).returncode == 124
    assert subprocess.run( cmd, check=False ).returncode == 0


def testRouterRetry( lab, tmp_path, monkeypatch ):
    from mininet.nodelib import LinuxRouter
    router = lab.addHost( 'r1', cls=LinuxRouter )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'sysctl', '*-qw*' )
        with pytest.raises( RuntimeError, match='refused' ):
            lab.stop()
    assert router.shell.poll() is None
    lab.stop()


def testUnmountRetry( lab, tmp_path, monkeypatch ):
    host = lab.addHost( 'h1', privateDirs=[ '/mnt' ] )
    with monkeypatch.context() as env:
        block( tmp_path, env, 'umount', '*' )
        with pytest.raises( RuntimeError, match='refused' ):
            lab.stop()
    assert host.shell.poll() is None and Path( host.cgroupPath ).exists()
    lab.stop()


def testPortRetry( lab, tmp_path, monkeypatch ):
    host = lab.addHost( 'h1' )
    switch = lab.addSwitch( 's1', cls=OVSBridge )
    link = lab.addLink( host, switch )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'ovs-vsctl', '*del-port*' )
        with pytest.raises( Exception, match='refused' ):
            lab.delHost( host )
    assert lab.linksBetween( host, switch ) == [ link ]
    lab.delHost( host )
    assert not lab.links and not lab.hosts


def testOVSRetry( lab, tmp_path, monkeypatch ):
    switch = lab.addSwitch( 's1', cls=OVSBridge )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'ovs-vsctl', '*del-br*' )
        with pytest.raises( Exception, match='refused' ):
            lab.delSwitch( switch )
    assert switch.started
    lab.delSwitch( switch )
    assert not clean.bridges()


def testFailedProbe( lab, tmp_path, monkeypatch ):
    link = lab.addLink( lab.addHost( 'h1' ), lab.addHost( 'h2' ) )
    with monkeypatch.context() as env:
        block( tmp_path, env, 'ip', '*' )
        with pytest.raises( RuntimeError, match='refused' ):
            lab.delLink( link )
    lab.delLink( link )


def testScreensRetry( tmp_path, monkeypatch ):
    block( tmp_path, monkeypatch, 'pkill', '*' )
    with pytest.raises( RuntimeError, match='refused' ):
        clean.cleanup( 'ab' )


def testSeveralFailures( lab, monkeypatch ):
    def fail( node ):
        raise RuntimeError( node.name )

    for name in 'h1', 'h2':
        host = lab.addHost( name )
        monkeypatch.setattr( host, 'terminate', lambda h=host: fail( h ) )
    with pytest.raises( RuntimeError, match='h2.*h1' ):
        lab.stop()


@pytest.mark.parametrize( 'operation', [ 'live', 'recovery', 'preexisting' ] )
def testZoneOwnership( lab, tmp_path, monkeypatch, operation ):
    "Model a runtime-only trusted zone, including a failed removal after link loss."
    zone = tmp_path / 'zone'
    intf = 'ab.nat0-eth0'
    if operation == 'preexisting':
        zone.write_text( intf )
    systemctl = tmp_path / 'systemctl'
    systemctl.write_text( '#!/bin/sh\ncase "$*" in *is-active*firewalld*) echo active;;\n'
                          '*) exec %s "$@";; esac\n' % shutil.which( 'systemctl' ) )
    firewall = tmp_path / 'firewall-cmd'
    firewall.write_text( '''#!/bin/sh
zone="%s"
case "$*" in
    *--permanent*) ;;
    *--list-interfaces*) if test -f "$zone"; then cat "$zone"; fi;;
    *--query-interface*) test -f "$zone";;
    *--add-interface*) echo ab.nat0-eth0 > "$zone";;
    *--remove-interface*) if test "$BUSY"; then echo refused >&2; exit 17; fi
                          rm -f "$zone";;
    *) exit 2;;
esac
''' % zone )
    for tool in systemctl, firewall:
        tool.chmod( 0o755 )
    monkeypatch.setenv( 'PATH', str( tmp_path ) + ':' + os.environ[ 'PATH' ] )
    lab.addSwitch( 's1', cls=OVSBridge )
    lab.addNAT()
    lab.start()
    assert zone.read_text().strip() == intf
    if operation == 'preexisting':
        clean.cleanup( 'ab' )
        assert zone.exists()
        return
    stop = lab.stop if operation == 'live' else lambda: clean.cleanup( 'ab' )
    with monkeypatch.context() as env:
        env.setenv( 'BUSY', '1' )
        with pytest.raises( RuntimeError, match='refused' ):
            stop()
    assert zone.exists() and 'ab' in clean.labs()
    stop()
    assert not zone.exists()


def testFalseSuccess( lab, tmp_path, monkeypatch ):
    from mininet.nodelib import LinuxBridge
    lab.addSwitch( 's1', cls=LinuxBridge )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'ip', '"link del ab.s1"', status=0 )
        with pytest.raises( RuntimeError, match='ab.s1' ):
            lab.stop()
    lab.stop()
    assert not Path( '/sys/class/net/ab.s1' ).exists()


def testWorkspaceRetry( tmp_path, monkeypatch ):
    from mininet import vm
    monkeypatch.setattr( vm, '_VM_ROOT', tmp_path )
    tmp_path.chmod( 0o700 )
    for c in 'ab':
        path = tmp_path / ( 'vm-' + c * 32 )
        path.mkdir( mode=0o700 )
        ( path / 'owner' ).write_text( 'containernet-vm %s ab' % path.name )
        ( path / 'log' ).touch()
    remove = os.rmdir
    busy = []

    def refuse( path, *args, **kwargs ):
        if not busy:
            busy.append( Path( path ) )
            raise OSError( 'busy' )
        remove( path, *args, **kwargs )

    with monkeypatch.context() as env:
        env.setattr( os, 'rmdir', refuse )
        with pytest.raises( OSError, match='busy' ):
            vm.cleanVMs( 'ab' )
    assert list( tmp_path.iterdir() ) == busy
    assert vm.vmLabs() == { 'ab' }
    vm.cleanVMs( 'ab' )
    assert not list( tmp_path.iterdir() )


def testGroupRetry( lab, monkeypatch ):
    from mininet import cgroup
    paths = { Path( lab.addHost( name ).cgroupPath ) for name in ( 'h1', 'h2' ) }
    remove = Path.rmdir
    busy = []

    def refuse( leaf ):
        if leaf in paths and not busy:
            busy.append( leaf )
            raise OSError( 'busy' )
        remove( leaf )

    with monkeypatch.context() as env:
        env.setattr( Path, 'rmdir', refuse )
        with pytest.raises( OSError, match='busy' ):
            cgroup.cleanupLab( 'ab' )
    assert [ path for path in paths if path.exists() ] == busy
    cgroup.cleanupLab( 'ab' )


def testMissingContainerRemoval( lab, monkeypatch ):
    host = lab.addDocker( 'd1', dimage='containernet_example:debian13' )
    with monkeypatch.context() as env:
        env.setattr( host.dcli, 'remove_container', lambda *_a, **_kw: None )
        with pytest.raises( RuntimeError, match='d1' ):
            lab.stop()
    assert not lab.stopped and host in lab.hosts
    lab.stop()
    assert not clean.containers()


def testMissingDeviceRemoval( tmp_path, monkeypatch ):
    name = 'test-eth0'
    subprocess.check_call( [ 'ip', 'link', 'add', name, 'type', 'dummy' ] )
    try:
        with monkeypatch.context() as env:
            block( tmp_path, env, 'ip', '"link del test-eth0"', status=0 )
            with pytest.raises( RuntimeError, match=name ):
                clean.cleanup()
    finally:
        clean.cleanup()


def testSharedNamespace():
    "Podman refuses to remove a container before the one that shares its IPC."
    ipc = 'shareable'
    for _ in range( 2 ):
        cid = subprocess.check_output(
            [ 'docker', 'run', '-d', '--network=none', '--label=com.containernet',
              '--label=com.containernet.lab=ab', '--ipc=' + ipc,
              'containernet_example:debian13', 'sleep', 'infinity' ], text=True ).strip()
        ipc = 'container:' + cid
    clean.cleanup( 'ab' )
    assert not clean.containers()


def testFailedPairRollback( tmp_path, monkeypatch ):
    from mininet import util
    ip = shutil.which( 'ip' )

    def fail( *_args, **_kwargs ):
        raise ValueError( 'move failed' )

    with monkeypatch.context() as env:
        env.setattr( util, 'moveIntf', fail )
        block( tmp_path, env, 'ip', '"link del "*' )
        try:
            with pytest.raises( RuntimeError, match='refused' ):
                util.makeIntfPair( 'left-eth0', 'right-eth0', node1=object(), deleteIntfs=False )
        finally:
            subprocess.run( [ ip, 'link', 'del', 'left-eth0' ],
                            check=False )


def testBatchRetry( lab, tmp_path, monkeypatch ):
    failed = lab.addSwitch( 's1', cls=OVSBridge )
    other = lab.addSwitch( 's2', cls=OVSBridge )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'ovs-vsctl', '*"del-br ab.s1"*' )
        with pytest.raises( Exception, match='refused' ):
            lab.stop()
    assert other.shell is None and failed.shell is not None
    assert clean.bridges() == [ ( 'ab.s1', 'ab' ) ]
    lab.stop()


def testPortFalseSuccess( lab, tmp_path, monkeypatch ):
    host = lab.addHost( 'h1' )
    switch = lab.addSwitch( 's1', cls=OVSBridge )
    link = lab.addLink( host, switch )
    lab.start()
    with monkeypatch.context() as env:
        block( tmp_path, env, 'ovs-vsctl', '*del-port*', status=0 )
        with pytest.raises( RuntimeError, match=link.intf2.name ):
            lab.delLink( link )
    assert lab.linksBetween( host, switch ) == [ link ]
    lab.delLink( link )


def testDisappearingPeer( monkeypatch ):
    "A veth can unregister between open and read of its sysfs ifindex."
    import errno
    from unittest.mock import mock_open
    from mininet import util

    probe = mock_open()
    probe.return_value.read.side_effect = OSError( errno.EINVAL, 'device unregistering' )
    monkeypatch.setattr( util, 'open', probe, raising=False )
    assert util.ifindex( 'gone-eth0' ) is None
    with pytest.raises( OSError, match='device unregistering' ):
        util.ifindex( 'lo' )


def testDyingShell( lab ):
    "The namespace of a killed shell can be gone before its exit status is there"
    from unittest.mock import patch

    link = lab.addLink( lab.addHost( 'h1' ), lab.addHost( 'h2' ) )
    shell = lab[ 'h1' ].shell
    shell.kill()
    os.waitid( os.P_PID, shell.pid, os.WEXITED | os.WNOWAIT )
    with patch.object( shell, 'poll', return_value=None ):
        lab.delLink( link )
    assert 'h2-eth0' not in lab[ 'h2' ].cmd( 'ip link' )


def testKilledShell( lab ):
    "The namespace of a host can go while ip starts in it"
    link = lab.addLink( lab.addHost( 'h1' ), lab.addHost( 'h2' ) )
    lab[ 'h1' ].shell.kill()
    lab.delLink( link )
    assert 'h2-eth0' not in lab[ 'h2' ].cmd( 'ip link' )


def testForeignCookie( monkeypatch ):
    "A name in /tmp that another user made, or that is gone, is no lab"
    path = '/tmp/ab.mn-xauth-test'
    os.mkdir( path )
    try:
        assert clean.labs() == [ 'ab' ]
        os.chown( path, 65534, 65534 )
        assert clean.labs() == []
        for args in ( '--lab', 'ab' ), ( '--all', ):
            subprocess.run( [ 'mn', '-c', *args ], check=True, timeout=60 )
        assert os.path.isdir( path )
    finally:
        os.rmdir( path )
    monkeypatch.setattr( clean, 'glob', lambda pattern: [ path ] )
    assert clean.labs() == []
