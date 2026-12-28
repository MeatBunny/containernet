"""Port allocation and host options in generated topologies."""

from functools import partial
from time import monotonic

import pytest

from mininet.net import Mininet
from mininet.node import Docker
from mininet.nodelib import LinuxBridge
from mininet.topo import Topo
from mininet.topolib import ContainerTreeTopo, TorusTopo, TreeTopo
from mininet.util import quietRun


def testSparsePorts():
    topo = Topo()
    switch = topo.addSwitch( 's1' )
    host = topo.addHost( 'h1' )
    topo.addLink( host, switch, port1=1, port2=2 )
    topo.addLink( host, switch )
    assert topo.port( host, switch ) == [ ( 1, 2 ), ( 2, 3 ) ]
    with pytest.raises( ValueError, match='Port 2 of s1' ):
        topo.addLink( host, switch, port2=2 )
    assert len( topo.ports[ host ] ) == len( topo.ports[ switch ] ) == 2
    topo.addLink( switch, switch )
    assert topo.port( switch, switch ) == [ ( 4, 5 ), ( 5, 4 ) ]


def testTreeOptions():
    tree = TreeTopo( 2, 2, hopts=dict( cpu=.1 ) )
    containers = ContainerTreeTopo( 2, 2, 'image' )
    assert tree.links( withInfo=True ) == containers.links( withInfo=True )
    for host in tree.hosts():
        assert tree.nodeInfo( host ) == dict( cpu=.1 )
        assert containers.nodeInfo( host ) == dict( cls=Docker, dimage='image' )


@pytest.mark.parametrize( 'x, y', [ ( 1, 1 ), ( 1, 2 ), ( 2, 1 ), ( 2, 2 ) ] )
def testSmallTorus( x, y ):
    "Each switch of a small torus has a port for its host and 4 for the torus"
    # Without a controller, the switches forward nothing around the loops
    net = Mininet( topo=TorusTopo( x, y ), controller=None )
    try:
        net.start()
        assert len( net.links ) == 3 * x * y
        for switch in net.switches:
            assert len( quietRun( 'ovs-vsctl list-ports %s' % switch ).split() ) == 5
    finally:
        net.stop()


def testTorusPing():
    "The hosts of a 2x2 torus reach each other with STP"
    net = Mininet( topo=TorusTopo( 2, 2 ), switch=partial( LinuxBridge, stp=True ),
                   controller=None )
    try:
        net.start()
        # STP needs about 30 s
        deadline = monotonic() + 90
        while net.pingAll( timeout=1 ):
            assert monotonic() < deadline
    finally:
        net.stop()
