#!/usr/bin/env python3

"""
Create a network and start sshd(8) on each host.

While something like rshd(8) would be lighter and faster,
(and perfectly adequate on an in-machine network)
the advantage of running sshd is that scripts can work
unchanged on mininet and hardware.

In addition to providing ssh access to hosts, this example
demonstrates:

- creating a convenience function to construct networks
- connecting the host network to the root namespace
- running server processes (sshd in this case) on hosts
"""

import os
import sys

from mininet.net import Mininet
from mininet.cli import CLI
from mininet.log import lg, info
from mininet.node import Node
from mininet.topolib import TreeTopo
from mininet.util import waitListening


def TreeNet( depth=1, fanout=2, **kwargs ):
    "Convenience function for creating tree networks."
    topo = TreeTopo( depth, fanout )
    return Mininet( topo, waitConnected=True, **kwargs )

def connectToRootNS( network, switch, ip, routes ):
    """Connect hosts to root namespace via switch. Starts network.
      network: Mininet() network object
      switch: switch to connect to root namespace
      ip: IP address for root namespace node
      routes: host networks to route to
      returns: the standalone root node, to stop after the network"""
    # Create a node in root namespace and link to switch 0
    root = Node( 'root', inNamespace=False, lab=network.lab )
    try:
        intf = network.addLink( root, switch ).intf1
        root.setIP( ip, intf=intf )
        # Start network that now includes link to root namespace
        network.start()
        # Add routes from root ns to hosts
        for route in routes:
            root.cmd( 'ip route add ' + route + ' dev ' + str( intf ) )
        return root
    except BaseException:
        root.stop()
        raise

# pylint: disable=too-many-arguments
def sshd( network, cmd='/usr/sbin/sshd', opts='-D',
          ip='198.18.1.254/32', routes=None, switch=None ):
    """Start a network, connect it to root ns, and run sshd on all hosts.
       ip: root-eth0 IP address in root namespace (198.18.1.254/32)
       routes: Mininet host networks to route to (198.18.1.0/24)
       switch: Mininet switch to connect to root namespace (s1)"""
    if not switch:
        switch = network[ 's1' ]  # switch to use
    if not routes:
        routes = [ '198.18.1.0/24' ]
    root = None
    try:
        root = connectToRootNS( network, switch, ip, routes )
        # sshd needs its privilege separation directory. Only the ssh service of
        # the system creates it, and with socket activation it may not have run.
        os.makedirs( '/run/sshd', mode=0o755, exist_ok=True )
        for host in network.hosts:
            host.cmd( cmd + ' ' + opts + '&' )
        info( "*** Waiting for ssh daemons to start\n" )
        for server in network.hosts:
            waitListening( server=server, port=22, timeout=5 )

        info( "\n*** Hosts are running sshd at the following addresses:\n" )
        for host in network.hosts:
            info( host.name, host.IP(), '\n' )
        info( "\n*** Type 'exit' or control-D to shut down network\n" )
        CLI( network )
    finally:
        try:
            network.stop()
        finally:
            if root is not None:
                root.stop()


if __name__ == '__main__':
    lg.setLogLevel( 'info')
    # The root namespace gets a route to the hosts. The test range
    # 198.18.0.0/15 keeps them apart from the networks of the machine.
    net = TreeNet( depth=1, fanout=4, ipBase='198.18.1.0/24' )
    # get sshd args from the command line or use default args
    # useDNS=no -u0 to avoid reverse DNS lookup timeout
    argvopts = ' '.join( sys.argv[ 1: ] ) if len( sys.argv ) > 1 else (
        '-D -o UseDNS=no -u0' )
    sshd( net, opts=argvopts )
