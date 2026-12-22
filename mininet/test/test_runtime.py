"""Regression tests for runtime setup, monitoring and cleanup."""

from unittest.mock import Mock
import pytest

from mininet.net import Containernet
from mininet.node import Host


def testNodeRegistration():
    net = Containernet( controller=None, ipBase='192.0.2.0/30' )
    try:
        with pytest.raises( ValueError ):
            net.addHost( 'bad', cls=Mock( side_effect=ValueError ) )

        def factory( name, **params ):
            net.addHost( 'helper' )
            return Host( name, **params )

        host = net.addHost( 's1', cls=factory )
        assert host.params[ 'ip' ] == '192.0.2.1/30'
        assert net[ 'helper' ].params[ 'ip' ] == '192.0.2.2/30'
        for add in net.addSwitch, net.addController, net.addHost:
            with pytest.raises( ValueError, match='Duplicate node' ):
                add( 's1' )
        assert net[ 's1' ] is host
        net.delHost( host )
    finally:
        net.stop()
