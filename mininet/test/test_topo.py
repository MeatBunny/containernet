"""Port allocation and host options in generated topologies."""

import pytest

from mininet.node import Docker
from mininet.topo import Topo
from mininet.topolib import ContainerTreeTopo, TreeTopo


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
