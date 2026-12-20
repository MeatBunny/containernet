#!/usr/bin/env python3
"""Connect a converted ext4 microVM to the Docker image it came from."""

import argparse

from mininet.cli import CLI
from mininet.net import Containernet
from mininet.node import OVSBridge


def run( rootfs ):
    net = Containernet( controller=None, switch=OVSBridge, dockerNetMode='none' )
    try:
        guest = net.addMicroVM( 'm1', rootfs=rootfs )
        peer = net.addDocker( 'd1', dimage='containernet_example:debian13' )
        switch = net.addSwitch( 's1' )
        net.addLink( guest, switch )
        net.addLink( peer, switch )
        net.start()
        print( guest.cmd( 'cat /proc/version' ) )
        net.ping( [ guest, peer ], timeout=2 )
        CLI( net )
    finally:
        net.stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser( description=__doc__ )
    parser.add_argument( 'rootfs', help='ext4 disk from util/prepare-microvm' )
    run( parser.parse_args().rootfs )
