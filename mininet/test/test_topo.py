"""Port allocation and host options in generated topologies."""

import pytest

from mininet.topo import Topo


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
