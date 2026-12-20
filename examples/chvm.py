#!/usr/bin/env python3
"""Connect a Linux cloud image with qemu-guest-agent to a Docker host."""

import argparse

from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.net import Containernet
from mininet.node import OVSBridge


def run( image, backend='cloud-hypervisor', gui=False, reflink=False ):
    net = Containernet( controller=None, switch=OVSBridge, dockerNetMode='none' )
    try:
        vm = net.addVM( 'vm1', image=image, backend=backend, gui=gui,
                        reflink=reflink, ip='10.0.0.10/24' )
        peer = net.addDocker( 'd1', dimage='containernet_example:debian13', ip='10.0.0.20/24' )
        switch = net.addSwitch( 's1' )
        net.addLink( vm, switch )
        net.addLink( peer, switch )
        net.start()
        if vm.vncSocket:
            print( 'Use "vnc vm1" for the graphical console.', vm.vncSocket )
        print( 'Use "console vm1" for serial login. Ctrl-] detaches.' )
        print( 'Guest interfaces', vm.guestInterfaces() )
        print( vm.cmd( 'uname -a' ) )
        net.ping( [ vm, peer ], timeout=2 )
        CLI( net )
    finally:
        net.stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser( description=__doc__ )
    parser.add_argument( 'image', help='UEFI cloud image (standalone raw or qcow2)' )
    parser.add_argument( '--backend', choices=( 'cloud-hypervisor', 'qemu' ),
                         default='cloud-hypervisor', help='VM backend (default: %(default)s)' )
    parser.add_argument( '--gui', action='store_true', help='enable VNC with --backend qemu' )
    parser.add_argument( '--reflink', action='store_true', help='require a native filesystem clone' )
    setLogLevel( 'info' )
    run( **vars( parser.parse_args() ) )
