"""Network entry points, final stop and lab ownership."""

from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch

import docker
import pytest

from mininet.clean import cleanup
from mininet.net import Containernet, Mininet
from mininet.node import Controller, Docker, Host, OVSBridge


@pytest.mark.parametrize( 'interactive', [ False, True ] )
@pytest.mark.parametrize( 'failure', [ RuntimeError, KeyboardInterrupt ] )
def testRunFailure( interactive, failure ):
    "A callback or CLI failure releases the lab and its detached processes."
    net = Mininet( lab='ab', controller=None )
    try:
        host = net.addHost( 'h1' )
        child = host.popen( [ 'sh', '-c', 'echo ready; exec sleep 99' ] )
        assert child.stdout.readline() == b'ready\n'

        def fail( current ):
            assert current is net
            raise failure( 'interrupted' )

        with pytest.raises( failure, match='interrupted' ):
            if interactive:
                with patch( 'mininet.net.CLI', fail ):
                    net.interact()
            else:
                net.run( fail, net )
        assert net.stopped and host.shell is None
        assert not Path( host.cgroupPath ).exists()
        assert child.wait( timeout=3 ) != 0
        Mininet( lab='ab', controller=None ).stop()
    finally:
        net.stop()


def testBusyHost():
    "A callback can fail while a linked host has a command in flight."
    net = Mininet( lab='ab', controller=None )
    host = net.addHost( 'h1', privateDirs=[ '/tmp' ] )
    try:
        net.addLink( host, net.addHost( 'h2' ) )

        def fail():
            host.sendCmd( 'sleep 60' )
            raise RuntimeError( 'interrupted' )

        with patch( 'mininet.node.sleep', side_effect=AssertionError( 'busy shell' ) ):
            with pytest.raises( RuntimeError, match='interrupted' ):
                net.run( fail )
        assert net.stopped and not Path( host.cgroupPath ).exists()
        Mininet( lab='ab', controller=None ).stop()
    finally:
        if host.shell and host.waiting:
            host.sendInt()
            host.waitOutput()
        net.stop()


def testBusyPrivateDir():
    "A process that keeps a file of a private directory open ends with its host."
    net = Mininet( lab='ab', controller=None )
    host = net.addHost( 'h1', privateDirs=[ '/mnt' ] )
    child = host.popen( [ 'sh', '-c', 'exec > /mnt/log; echo ready >&2; exec sleep 99' ] )
    try:
        assert child.stderr.readline() == b'ready\n'
        net.stop()
        assert child.wait( timeout=3 ) != 0
        assert net.stopped and not Path( host.cgroupPath ).exists()
    finally:
        child.kill()
        net.stop()


def testDockerFactory():
    "A factory can fail after starting a container but before registration."
    net = Containernet( lab='ab', controller=None )
    created = []

    def fail( name, **params ):
        created.append( Docker( name, **params ) )
        raise RuntimeError( 'factory failed' )

    try:
        with pytest.raises( RuntimeError, match='factory failed' ):
            net.addDocker( 'd1', cls=fail, dimage='containernet_example:debian13' )
        assert not net.hosts
        node = created[ 0 ]
        with pytest.raises( docker.errors.NotFound ):
            node.dcli.inspect_container( node.did )
        replacement = net.addDocker( 'd1', dimage='containernet_example:debian13' )
        assert replacement._is_container_running()
    finally:
        for node in created:
            node.terminate()
        net.stop()


def testRouterRestore():
    "A dead shell cannot leave forwarding enabled in the caller's namespace."
    code = """
from mininet.nodelib import LinuxRouter
from pathlib import Path
flag = Path('/proc/sys/net/ipv4/ip_forward')
flag.write_text('0')
router = LinuxRouter('r1', inNamespace=False)
try:
    router.config(ip=None)
    assert flag.read_text().strip() == '1'
    router.shell.kill()
    router.shell.wait()
finally:
    router.terminate()
assert flag.read_text().strip() == '0'
flag.write_text('1')
router.terminate()
assert flag.read_text().strip() == '1'
"""
    subprocess.run( [ 'unshare', '--net', sys.executable, '-c', code ],
                    check=True, timeout=30 )


def testStoppedNetwork():
    "The final stop closes all allocation paths before they acquire resources."
    net = Containernet( controller=None )
    net.stop()
    factory = Mock( side_effect=AssertionError( 'allocated after stop' ) )
    with patch( 'mininet.net.NAT', factory ), patch( 'mininet.net.CloudHypervisor', factory ):
        for action in ( lambda: net.addHost( 'h1', cls=factory ),
                        lambda: net.addController( controller=factory ),
                        lambda: net.addSwitch( 's1', cls=factory ),
                        lambda: net.addDocker( 'd1', cls=factory ),
                        lambda: net.addVM( 'vm1', image='unused' ),
                        lambda: net.addMicroVM( 'm1', image='unused' ),
                        lambda: net.addNAT( connect=False ),
                        lambda: net.addLink( object(), object(), cls=factory ),
                        lambda: net.addExternal( 'device', object() ),
                        net.start, net.build, net.startTerms ):
            with pytest.raises( RuntimeError, match='stopped' ):
                action()
    assert net.nextIP == 1
    net.stop()


@pytest.mark.parametrize( 'lab, other', [ ( 'ab', 'cd' ), ( '', 'cd' ), ( 'ab', '' ) ] )
@pytest.mark.parametrize( 'method', [ 'addHost', 'addSwitch', 'addController' ] )
def testConflictingLab( lab, other, method ):
    "An explicit lab mismatch never reaches a factory."
    factory = Mock( side_effect=AssertionError( 'allocated in wrong lab' ) )
    net = Mininet( lab=lab, host=factory, switch=factory, controller=factory )
    try:
        with pytest.raises( ValueError, match='lab' ):
            getattr( net, method )( 'node', lab=other )
    finally:
        net.stop()


def testFactoryLab():
    "A custom factory can drop lab= but its nodes still belong to their network."
    left = Mininet( lab='ab', controller=None )
    right = Mininet( lab='cd', controller=None )
    try:
        left.addHost( 'h1' )
        host = right.addHost( 'h1', cls=lambda name, **_: Host( name ) )
        controller = right.addController( controller=lambda name, **_: Controller( name ) )
        switch = right.addSwitch( 's1', cls=lambda name, **_: OVSBridge( name ) )
        assert host.lab == controller.lab == switch.lab == 'cd'
        assert switch.deployed_name == 'cd.s1'
        assert Path( host.cgroupPath ).parent == Path( controller.cgroupPath ).parent
        cleanup( 'ab' )
        assert host.cmd( 'echo alive' ).strip() == 'alive'
        assert controller.cmd( 'echo alive' ).strip() == 'alive'
    finally:
        left.stop()
        right.stop()


def testFactoryResult():
    "A factory returning a node with an inconsistent lab must unwind."
    created = []

    def wrong( name, **params ):
        host = Host( name, **params )
        created.append( host )
        host.lab = 'cd'
        return host

    net = Mininet( lab='ab', controller=None )
    try:
        with pytest.raises( ValueError, match='lab' ):
            net.addHost( 'h1', cls=wrong )
        assert not net.hosts
        assert created[ 0 ].shell is None
        assert not Path( created[ 0 ].cgroupPath ).exists()
    finally:
        net.stop()


@pytest.mark.parametrize( 'lab', [ '', 'ab' ] )
def testPrebuiltController( lab ):
    "Rejecting a standalone controller leaves its original lab and shell intact."
    net = Mininet( lab=lab, controller=None )
    controller = Controller( 'c0', lab=lab )
    other = Controller( 'c1', lab='cd' )
    try:
        with pytest.raises( ValueError, match='lab' ):
            net.addController( other )
        with pytest.raises( ValueError, match='lab' ):
            net.addController( controller=lambda *args, **params: other )
        assert other.lab == 'cd' and other.cmd( 'echo alive' ).strip() == 'alive'
        assert not net.controllers
        assert net.addController( controller ) is controller
        net.stop()
        assert controller.shell is None
        assert other.shell is not None
    finally:
        net.stop()
        controller.stop()
        other.stop()


def testSharedGrace( tmp_path ):
    "Both services must receive TERM before either one can shut down."
    net = Mininet( controller=None )
    workers = []
    try:
        for name, peer in ( ( 'h1', 'h2' ), ( 'h2', 'h1' ) ):
            host = net.addHost( name )
            child = host.popen( [
                'sh', '-c', 'trap \'touch "$1"; while ! test -e "$2"; do '
                'sleep .01; done; exit 0\' TERM; echo ready; '
                'while :; do sleep .02; done',
                'service', str( tmp_path / name ), str( tmp_path / peer ) ] )
            workers.append( child )
            assert child.stdout.readline() == b'ready\n'
        net.stop()
        for child in workers:
            assert child.wait( timeout=3 ) == 0
    finally:
        net.stop()
        for child in workers:
            child.kill()
            child.wait()


def testRetryGroupRemoval():
    "A failed group remains retryable without blocking its siblings."
    net = Mininet( controller=None )
    try:
        h1 = net.addHost( 'h1' )
        h2 = net.addHost( 'h2' )
        remove = Path.rmdir

        def busy( leaf ):
            if str( leaf ) == h1.cgroupPath:
                raise OSError( 'busy' )
            remove( leaf )

        with patch.object( Path, 'rmdir', busy ):
            with pytest.raises( OSError, match='busy' ):
                net.stop()
        assert h1.shell is h2.shell is None
        assert Path( h1.cgroupPath ).exists()
        assert not Path( h2.cgroupPath ).exists()
        net.stop()
        for host in ( h1, h2 ):
            assert not Path( host.cgroupPath ).exists()
    finally:
        net.stop()
