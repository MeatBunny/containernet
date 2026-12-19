#!/usr/bin/env python3

"""
Create a network where different switches are connected to
different controllers, by creating a custom Switch() subclass.
"""

from mininet.net import Mininet
from mininet.node import OVSSwitch, Controller, RemoteController
from mininet.topolib import TreeTopo
from mininet.log import setLogLevel
from mininet.cli import CLI

setLogLevel( 'info' )

class MultiSwitch( OVSSwitch ):
    "Custom Switch() subclass that connects to different controllers"
    def start( self, controllers ):
        return OVSSwitch.start( self, [ cmap[ self.name ] ] )


topo = TreeTopo( depth=2, fanout=2 )
net = Mininet( topo=topo, switch=MultiSwitch, controller=Controller,
               build=False, waitConnected=True )
try:
    c0 = net.addController( 'c0', port=6633 )
    c1 = net.addController( 'c1', port=6634 )
    # The remote points to c0, which starts with the network.
    c2 = net.addController( 'c2', controller=RemoteController,
                            ip='127.0.0.1', port=6633 )
    cmap = { 's1': c0, 's2': c1, 's3': c2 }
    net.start()
    CLI( net )
finally:
    net.stop()
