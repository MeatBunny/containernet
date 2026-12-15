#!/usr/bin/env python3
"""Connect a Linux cloud image with qemu-guest-agent to a Docker host."""

import argparse

from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.net import Containernet
from mininet.node import OVSBridge


def run( image ):
    net = Containernet( controller=None, switch=OVSBridge, dockerNetMode='none' )
    try:
        vm = net.addVM( 'vm1', image=image, cpus=2, memory=1024, ip='10.0.0.10/24' )
        peer = net.addDocker( 'd1', dimage='containernet_example:debian13', ip='10.0.0.20/24' )
        switch = net.addSwitch( 's1' )
        net.addLink( vm, switch )
        net.addLink( peer, switch )
        net.start()
        print( vm.cmd( 'uname -a' ) )
        net.ping( [ vm, peer ], timeout=2 )
        CLI( net )
    finally:
        net.stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser( description=__doc__ )
    parser.add_argument( 'image', help='UEFI cloud image (standalone raw or qcow2)' )
    setLogLevel( 'info' )
    run( parser.parse_args().image )
