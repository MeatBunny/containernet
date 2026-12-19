"""Network entry points, final stop and lab ownership."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from mininet.clean import cleanup
from mininet.net import Containernet, Mininet
from mininet.node import Controller, Host, OVSBridge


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
