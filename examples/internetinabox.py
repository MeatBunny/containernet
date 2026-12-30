#!/usr/bin/env python3

"""
internetinabox.py: a fake internet for a lab, and a showcase of
Containernet 4.x

The lab makes three networks for VMs: cnet-home (192.168.148.0/24 behind
the NAT of a home gateway), cnet-cgn (192.168.217.0/24 behind the NAT of
a home gateway and the carrier-grade NAT of its provider) and cnet-cloud
(203.0.113.0/24, the public network of the hosting provider). By
default, each is a plain Linux bridge: cnet-home0, cnet-cgn0 and
cnet-cloud0. With --libvirt, each is a libvirt network with that bridge,
and VMs can attach to all three. 36 routers connect them, 34 of them in
five autonomous systems with eBGP between the systems and IS-IS and iBGP
inside them. The carriers have addresses from 198.18.0.0/15, the
provider with the exit from 192.0.2.0/24. The hosting provider numbers
its own routers from 240.0.0.0/16, a range that never leaves it, as a
large cloud does. The Compose project of compose_network/ joins the lab
on 198.51.100.0/24. Each network also has IPv6 from 2001:db8::/32. The
first home gets its IPv6 prefix by DHCPv6 prefix delegation, the home
behind the carrier-grade NAT has a fixed prefix. The router internet
holds the exit to the real internet,
IPv4 only and behind two NAT steps. NAT64 and DNS64 inside the lab give
the IPv6 of the lab the outside. Each organisation of the lab has a DNS
domain of its own under example, the table NAMES holds the name of each
node.

The lab has five kinds of node:

- OpenWrt in a microVM: the home gateway homegw, a real home router
  with its own init, on the image of the OpenWrt project. It serves DHCP,
  DNS and router advertisements to its home, asks its provider for its
  IPv6 prefix by DHCPv6, and has NAT, a firewall and its web interface
  LuCI.
- LinuxRouter of the library: the home gateway cgnhomegw, with static
  routes, NAT, a firewall and router advertisements, and no program of
  an image.
- InetboxRouter of this script: the other 34 routers, which run FRR,
  and in some of them tayga, unbound or Kea. Each is a plain
  host with its own PID, UTS and IPC namespaces (privatePids=True). Its root
  is the router image, unpacked once to /var/cache/internetinabox, so
  that nothing is installed on this machine. A router costs about 37 MB
  of memory this way, about the same as in a Docker host, and starts
  about twice as fast.
- Docker hosts: dhcpdns, the DHCP and DNS server of the lab,
  notools, the rented server vps1, and the home PCs homepc and cgnhomepc.
- The Compose project, and the VMs on the libvirt networks of --libvirt.

Each home has a PC, a Docker host on the router image, which has the
DHCP client dhcpcd. A PC hangs on the bridge of its home network as a
VM there: the other end of its link joins the bridge, not the lab
switch. It gets its IPv4 address by DHCP and its IPv6 address from the
router advertisements, as a VM does.

A rented server of the hosting provider, vps1, runs systemd as its
main process, with a size that can change at run time and its web
server on port 18080 of the loopback of this machine. The long lines
have a delay, the lines of the homes a speed limit.

The example needs Docker Compose, and libvirt (virsh) for --libvirt. It
builds the router image containernet_example:frr3, with FRR from the
release line frr-10.7 of the Debian repository of the FRR project, and
the image of the server containernet_example:systemd at its first start.
The OpenWrt microVM needs x86-64 and KVM. The first start converts
the OpenWrt container image to ext4 and downloads the matching kernel.

    sudo venv/bin/python3 examples/internetinabox.py
    sudo venv/bin/python3 examples/internetinabox.py --libvirt
    sudo venv/bin/python3 examples/internetinabox.py --sealed
    containernet> t1aedge vtysh -c 'show bgp ipv4 unicast 203.0.113.0/24'
    containernet> link t1apeer t1bpeer down
    containernet> exit

With --sealed, the lab is a closed network with no path to the real
internet: the exit ends in uplinknat, a host of its own, vps1 has no
Docker network, and this machine takes no frame from the bridges of the
lab and keeps the devices of the lab switches down. It closes network
paths only. The plain hosts and containers share this machine's kernel
and the FRR routers run as root on it. For untrusted code, run the lab on a dedicated
machine or VM.

exit stops the lab, the Compose project and the three networks.
Ctrl-C during the start, SIGTERM and SIGHUP do the same.
doc/internetinabox.md is the guide.
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from functools import partial
from ipaddress import ip_address, ip_interface, ip_network
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

import docker
from mininet.cli import CLI
from mininet.link import Intf, TCLink
from mininet.log import info, setLogLevel, warn
from mininet.net import Containernet
from mininet.node import Node, OVSBridge
from mininet.nodelib import NAT, LinuxRouter
from mininet.teardown import attempt, checked, raiseFailures
from mininet.util import deleteLink, ensureRoot, errFail, errRun, quietRun
from mininet.vm import writeFatDisk

HERE = os.path.dirname( os.path.abspath( __file__ ) )
FRR = 'containernet_example:frr3'
DEBIAN = 'containernet_example:debian13'
SYSTEMD = 'containernet_example:systemd'
# The image of the OpenWrt project for the home router homegw, a stable
# release for x86-64
OPENWRT = '25.12.6'
KERNEL_SHA256 = '8f70595f3a6eec3112e007450a1a600153904deffa52ab368712342583cb387c'
# Private cache for the unpacked FRR image and OpenWrt disks
ROOTS = '/var/cache/internetinabox'

# The libvirt networks, the bridges and the lab switches. Each libvirt
# network is a plain bridge: no address of the host, no DHCP, no NAT.
LIBVIRT = ( ( 'cnet-home', 'cnet-home0', 's1' ),
            ( 'cnet-cloud', 'cnet-cloud0', 's4' ),
            ( 'cnet-cgn', 'cnet-cgn0', 's6' ) )
# The Compose project, its Docker network on switch s5, and the bridge of
# the network
PROJECT, APP, APPSWITCH = 'internetinabox', 'internetinabox_default', 's5'
APPBRIDGE = 'cnet-inetbox0'
# The nftables table of --sealed
SEAL = 'internetinabox'

# The routers: AS number, IPv4 and IPv6 loopback. Each system has its
# own block of 198.18.0.0/15 or 192.0.2.0/24, and of 2001:db8::/32. The
# hosting provider numbers its routers and the links between them from
# 240.0.0.0/16. The home gateways run only static routes, as a home
# router does.
# homegw is OpenWrt in a microVM, cgnhomegw a LinuxRouter, each other
# router an InetboxRouter with FRR.
ROUTERS = {
    'homegw': ( None, None, None ),
    'cgnhomegw': ( None, None, None ),
    'accedge': ( 64496, '198.18.64.1', '2001:db8:4cbd:ff::1' ),
    'accedge2': ( 64496, '198.18.64.2', '2001:db8:4cbd:ff::2' ),
    'acccgn': ( 64496, '198.18.64.3', '2001:db8:4cbd:ff::3' ),
    'accagg1': ( 64496, '198.18.64.4', '2001:db8:4cbd:ff::4' ),
    'accagg2': ( 64496, '198.18.64.5', '2001:db8:4cbd:ff::5' ),
    'acccore1': ( 64496, '198.18.64.6', '2001:db8:4cbd:ff::6' ),
    'acccore2': ( 64496, '198.18.64.7', '2001:db8:4cbd:ff::7' ),
    'accborder': ( 64496, '198.18.64.8', '2001:db8:4cbd:ff::8' ),
    't1aedge': ( 64497, '198.18.80.1', '2001:db8:e102:ff::1' ),
    't1apeer': ( 64497, '198.18.80.2', '2001:db8:e102:ff::2' ),
    't1aedge2': ( 64497, '198.18.80.3', '2001:db8:e102:ff::3' ),
    't1acore1': ( 64497, '198.18.80.4', '2001:db8:e102:ff::4' ),
    't1acore2': ( 64497, '198.18.80.5', '2001:db8:e102:ff::5' ),
    't1acore3': ( 64497, '198.18.80.6', '2001:db8:e102:ff::6' ),
    't1acore4': ( 64497, '198.18.80.7', '2001:db8:e102:ff::7' ),
    't1arr1': ( 64497, '198.18.80.8', '2001:db8:e102:ff::8' ),
    't1arr2': ( 64497, '198.18.80.9', '2001:db8:e102:ff::9' ),
    't1bpeer': ( 64499, '198.18.96.1', '2001:db8:b964:ff::1' ),
    't1bedge': ( 64499, '198.18.96.2', '2001:db8:b964:ff::2' ),
    't1bedge2': ( 64499, '198.18.96.3', '2001:db8:b964:ff::3' ),
    't1bcore1': ( 64499, '198.18.96.4', '2001:db8:b964:ff::4' ),
    't1bcore2': ( 64499, '198.18.96.5', '2001:db8:b964:ff::5' ),
    't1bcore3': ( 64499, '198.18.96.6', '2001:db8:b964:ff::6' ),
    't1bcore4': ( 64499, '198.18.96.7', '2001:db8:b964:ff::7' ),
    't1brr1': ( 64499, '198.18.96.8', '2001:db8:b964:ff::8' ),
    't1brr2': ( 64499, '198.18.96.9', '2001:db8:b964:ff::9' ),
    'hostborder': ( 64498, '240.0.0.1', '2001:db8:9ec3:ff::1' ),
    'hostcore1': ( 64498, '240.0.0.2', '2001:db8:9ec3:ff::2' ),
    'hostcore2': ( 64498, '240.0.0.3', '2001:db8:9ec3:ff::3' ),
    'servergw': ( 64498, '240.0.0.4', '2001:db8:9ec3:ff::4' ),
    'appgw': ( 64498, '240.0.0.5', '2001:db8:9ec3:ff::5' ),
    'internet': ( 64500, '192.0.2.1', '2001:db8:3380:ff::1' ),
    'ineta': ( 64500, '192.0.2.2', '2001:db8:3380:ff::2' ),
    'inetb': ( 64500, '192.0.2.3', '2001:db8:3380:ff::3' ),
}

# The route reflectors. A system with route reflectors has iBGP only
# between a reflector and each other router. A system without them has a
# full mesh.
REFLECTORS = { 'acccore1', 'acccore2', 't1arr1', 't1arr2', 't1brr1',
               't1brr2' }

# The links in the order of addLink(). Toward a switch: the IPv4 and IPv6
# addresses of the node. Between two nodes: the two prefixes, the first
# node gets .1 and ::1, the second .2 and ::2. None: the address comes
# from DHCPv6 prefix delegation.
LINKS = (
    # AS 64496, the access provider, with the two home networks
    ( 'homegw', 's1', '192.168.148.1/24', None ),
    ( 'accedge', 'homegw', '198.18.65.0/30', '2001:db8:4cbd:3::/64' ),
    ( 'accedge', 's2', '198.18.66.1/24', '2001:db8:4cbd:2::1/64' ),
    ( 'accedge', 'accagg1', '198.18.65.4/30', '2001:db8:4cbd:4::/64' ),
    ( 'accedge', 'accagg2', '198.18.65.8/30', '2001:db8:4cbd:5::/64' ),
    ( 'cgnhomegw', 's6', '192.168.217.1/24', '2001:db8:4cbd:100::1/64' ),
    ( 'accedge2', 'cgnhomegw', '100.72.13.216/30', '2001:db8:4cbd:6::/64' ),
    ( 'accedge2', 'acccgn', '198.18.65.12/30', '2001:db8:4cbd:7::/64' ),
    ( 'acccgn', 'accagg1', '198.18.65.16/30', '2001:db8:4cbd:8::/64' ),
    ( 'acccgn', 'accagg2', '198.18.65.20/30', '2001:db8:4cbd:9::/64' ),
    ( 'accagg1', 'acccore1', '198.18.65.24/30', '2001:db8:4cbd:a::/64' ),
    ( 'accagg2', 'acccore2', '198.18.65.28/30', '2001:db8:4cbd:b::/64' ),
    ( 'acccore1', 'acccore2', '198.18.65.32/30', '2001:db8:4cbd:c::/64' ),
    ( 'acccore1', 'accborder', '198.18.65.36/30', '2001:db8:4cbd:d::/64' ),
    ( 'acccore2', 'accborder', '198.18.65.40/30', '2001:db8:4cbd:e::/64' ),
    # AS 64497, Tier-1 network A: two sites with two core routers each
    ( 't1aedge', 'accborder', '198.18.81.0/30', '2001:db8:e102:1::/64' ),
    ( 't1aedge', 't1acore1', '198.18.81.4/30', '2001:db8:e102:2::/64' ),
    ( 't1aedge', 't1acore2', '198.18.81.8/30', '2001:db8:e102:3::/64' ),
    ( 't1acore1', 't1acore2', '198.18.81.12/30', '2001:db8:e102:4::/64' ),
    ( 't1acore2', 't1acore3', '198.18.81.16/30', '2001:db8:e102:5::/64' ),
    ( 't1acore3', 't1acore4', '198.18.81.20/30', '2001:db8:e102:6::/64' ),
    ( 't1acore4', 't1acore1', '198.18.81.24/30', '2001:db8:e102:7::/64' ),
    ( 't1apeer', 't1acore3', '198.18.81.28/30', '2001:db8:e102:8::/64' ),
    ( 't1apeer', 't1acore4', '198.18.81.32/30', '2001:db8:e102:9::/64' ),
    ( 't1apeer', 's3', '198.18.82.1/24', '2001:db8:e102:10::1/64' ),
    ( 't1apeer', 't1bpeer', '198.18.81.36/30', '2001:db8:e102:a::/64' ),
    ( 't1aedge2', 't1acore3', '198.18.81.40/30', '2001:db8:e102:b::/64' ),
    ( 't1aedge2', 't1acore4', '198.18.81.44/30', '2001:db8:e102:c::/64' ),
    ( 't1aedge2', 'ineta', '198.18.81.48/30', '2001:db8:e102:d::/64' ),
    ( 't1arr1', 't1acore1', '198.18.81.52/30', '2001:db8:e102:e::/64' ),
    ( 't1arr1', 't1acore2', '198.18.81.56/30', '2001:db8:e102:f::/64' ),
    ( 't1arr2', 't1acore3', '198.18.81.60/30', '2001:db8:e102:11::/64' ),
    ( 't1arr2', 't1acore4', '198.18.81.64/30', '2001:db8:e102:12::/64' ),
    # AS 64499, Tier-1 network B, built as A
    ( 't1bpeer', 't1bcore1', '198.18.97.0/30', '2001:db8:b964:1::/64' ),
    ( 't1bpeer', 't1bcore2', '198.18.97.4/30', '2001:db8:b964:2::/64' ),
    ( 't1bcore1', 't1bcore2', '198.18.97.8/30', '2001:db8:b964:3::/64' ),
    ( 't1bcore2', 't1bcore3', '198.18.97.12/30', '2001:db8:b964:4::/64' ),
    ( 't1bcore3', 't1bcore4', '198.18.97.16/30', '2001:db8:b964:5::/64' ),
    ( 't1bcore4', 't1bcore1', '198.18.97.20/30', '2001:db8:b964:6::/64' ),
    ( 't1bedge', 't1bcore3', '198.18.97.24/30', '2001:db8:b964:7::/64' ),
    ( 't1bedge', 't1bcore4', '198.18.97.28/30', '2001:db8:b964:8::/64' ),
    ( 't1bedge', 'hostborder', '198.18.97.32/30', '2001:db8:b964:9::/64' ),
    ( 't1bedge2', 't1bcore3', '198.18.97.36/30', '2001:db8:b964:a::/64' ),
    ( 't1bedge2', 't1bcore4', '198.18.97.40/30', '2001:db8:b964:b::/64' ),
    ( 't1bedge2', 'inetb', '198.18.97.44/30', '2001:db8:b964:c::/64' ),
    ( 't1brr1', 't1bcore1', '198.18.97.48/30', '2001:db8:b964:d::/64' ),
    ( 't1brr1', 't1bcore2', '198.18.97.52/30', '2001:db8:b964:e::/64' ),
    ( 't1brr2', 't1bcore3', '198.18.97.56/30', '2001:db8:b964:f::/64' ),
    ( 't1brr2', 't1bcore4', '198.18.97.60/30', '2001:db8:b964:10::/64' ),
    # AS 64498, the hosting provider
    ( 'hostborder', 'hostcore1', '240.0.1.0/30', '2001:db8:9ec3:3::/64' ),
    ( 'hostborder', 'hostcore2', '240.0.1.4/30', '2001:db8:9ec3:4::/64' ),
    ( 'hostcore1', 'hostcore2', '240.0.1.8/30', '2001:db8:9ec3:5::/64' ),
    ( 'servergw', 'hostcore1', '240.0.1.12/30', '2001:db8:9ec3:6::/64' ),
    ( 'servergw', 'hostcore2', '240.0.1.16/30', '2001:db8:9ec3:7::/64' ),
    ( 'servergw', 's4', '203.0.113.1/24', '2001:db8:9ec3:1::1/64' ),
    ( 'appgw', 'hostcore1', '240.0.1.20/30', '2001:db8:9ec3:8::/64' ),
    ( 'appgw', 'hostcore2', '240.0.1.24/30', '2001:db8:9ec3:9::/64' ),
    ( 'appgw', 's5', '198.51.100.1/24', '2001:db8:9ec3:2::1/64' ),
    # AS 64500, all other networks, with the exit
    ( 'ineta', 'internet', '192.0.2.64/30', '2001:db8:3380:1::/64' ),
    ( 'inetb', 'internet', '192.0.2.68/30', '2001:db8:3380:2::/64' ),
    ( 'uplinknat', 'internet', '192.0.2.72/30', '2001:db8:3380:3::/64' ),
    # The hosts. The home network of homegw has the DHCP and DNS server
    # of OpenWrt.
    ( 'dhcpdns', 's4', '203.0.113.2/24', '2001:db8:9ec3:1::2/64' ),
    ( 'dhcpdns', 's6', '192.168.217.2/24', '2001:db8:4cbd:100::2/64' ),
    ( 'cpulimited', 's2', '198.18.66.10/24', '2001:db8:4cbd:2::10/64' ),
    ( 'notools', 's3', '198.18.82.10/24', '2001:db8:e102:10::10/64' ),
    ( 'vps1', 's4', '203.0.113.10/24', '2001:db8:9ec3:1::10/64' ),
)

# The long lines and their one-way delay, the same in each direction. The
# two sites of each Tier-1 network lie in two cities, and the two Tier-1
# networks meet in a third region: the peering link and the lines of
# AS 64500 between them are long too. A line inside one city has no
# delay.
DELAYS = {
    ( 't1acore2', 't1acore3' ): '10ms', ( 't1acore4', 't1acore1' ): '10ms',
    ( 't1bcore2', 't1bcore3' ): '10ms', ( 't1bcore4', 't1bcore1' ): '10ms',
    ( 't1apeer', 't1bpeer' ): '15ms',
    ( 'ineta', 'internet' ): '15ms', ( 'inetb', 'internet' ): '15ms',
}

# The access lines of the two homes and their speed in Mbit/s: down to
# the home and up from it, as a VDSL line
SPEEDS = { ( 'accedge', 'homegw' ): ( 100, 40 ),
           ( 'accedge2', 'cgnhomegw' ): ( 100, 40 ) }

# The rented server vps1 of the hosting provider: its size at the start,
# 1 CPU and 512 MB, as a small cloud instance. And the address and port
# of this machine for its web server, as the console of a rented server:
# only the loopback, no other address of the machine.
SIZE = { 'cpu_quota': 100000, 'cpu_period': 100000,
         'mem_limit': 512 * 1024 ** 2 }
CONSOLE = ( '127.0.0.1', 18080 )

# The home PCs: the lab switch of their home network, their MAC address,
# the IPv4 address that the DHCP server of the home reserves for them,
# and the IPv6 address that SLAAC makes from the MAC address
PCS = { 'homepc': ( 's1', '02:42:c0:a8:94:0a', '192.168.148.10',
                    '2001:db8:4cbd:200:42:c0ff:fea8:940a' ),
        'cgnhomepc': ( 's6', '02:42:c0:a8:d9:0a', '192.168.217.10',
                       '2001:db8:4cbd:100:42:c0ff:fea8:d90a' ) }

# The prefix that accedge delegates to homegw by DHCPv6, and the fixed
# prefix of cgnhomegw. Each home uses the first /64 of its /56.
PD = '2001:db8:4cbd:200::/56'
FIXED = '2001:db8:4cbd:100::/56'

# Static routes: node, prefix, next hop. The next hop is the address of
# that node on the link or the switch that the two share.
ROUTES = (
    ( 'homegw', '0.0.0.0/0', 'accedge' ),
    ( 'homegw', '::/0', 'accedge' ),
    ( 'accedge', PD, 'homegw' ),  # delegated by DHCPv6
    ( 'cgnhomegw', '0.0.0.0/0', 'accedge2' ),
    ( 'cgnhomegw', '::/0', 'accedge2' ),
    ( 'accedge2', FIXED, 'cgnhomegw' ),
    ( 'acccgn', '100.72.13.216/30', 'accedge2' ),
    ( 'internet', '0.0.0.0/0', 'uplinknat' ),
    ( 'dhcpdns', '0.0.0.0/0', 'servergw' ),
    ( 'dhcpdns', '::/0', 'servergw' ),
    ( 'cpulimited', '0.0.0.0/0', 'accedge' ),
    ( 'cpulimited', '::/0', 'accedge' ),
    ( 'notools', '0.0.0.0/0', 't1apeer' ),
    ( 'notools', '::/0', 't1apeer' ),
    ( 'vps1', '0.0.0.0/0', 'servergw' ),
    ( 'vps1', '::/0', 'servergw' ),
)

# The carrier-grade NAT in acccgn: the shared address space of RFC 6598,
# whose routes stay inside AS 64496, and the public pool, the whole block
# of RFC 7450
CGN = ( '100.64.0.0/10', '192.52.193.0/24' )

# The old class E range 240.0.0.0/4. The hosting provider numbers its
# routers from it, as a large cloud does, because it never appears on the
# internet. No route of it leaves the provider, and the router internet
# discards each packet to it, so it ends in the lab.
CLASSE = '240.0.0.0/4'

# NAT64 in the router internet: the address of tayga, its IPv4 pool and
# the IPv6 prefix of the IPv4 internet
NAT64 = ( '198.18.130.1', '198.18.130.0/24', '2001:db8:3380:64::/96' )

# The Compose service web: its fixed IPv4 address from the override file,
# and the IPv6 address that SLAAC makes from its fixed MAC address
WEB = ( '198.51.100.10', '2001:db8:9ec3:2:42:c6ff:fe33:640a' )

# The DNS names. Each organisation has a domain of its own under example.
# The nodes keep their short names, only DNS uses these. nat64 is tayga
# in the router internet, web the Compose service, and webhost the name
# that the hosting provider gives each address of web.
NAMES = {
    # AS 64496, the access provider, with its customers
    'homegw': 'home1.cust.homeisp.example',
    'cgnhomegw': 'home2.cust.homeisp.example',
    'homepc': 'pc.home1.cust.homeisp.example',
    'cgnhomepc': 'pc.home2.cust.homeisp.example',
    'accedge': 'edge1.homeisp.example',
    'accedge2': 'edge2.homeisp.example',
    'acccgn': 'cgnat.homeisp.example',
    'accagg1': 'agg1.homeisp.example',
    'accagg2': 'agg2.homeisp.example',
    'acccore1': 'core1.homeisp.example',
    'acccore2': 'core2.homeisp.example',
    'accborder': 'border.homeisp.example',
    'cpulimited': 'demo-cpu.homeisp.example',
    # AS 64497, Tier-1 network A
    't1aedge': 'edge1.westcarrier.example',
    't1apeer': 'peer.westcarrier.example',
    't1aedge2': 'edge2.westcarrier.example',
    't1acore1': 'core1.westcarrier.example',
    't1acore2': 'core2.westcarrier.example',
    't1acore3': 'core3.westcarrier.example',
    't1acore4': 'core4.westcarrier.example',
    't1arr1': 'rr1.westcarrier.example',
    't1arr2': 'rr2.westcarrier.example',
    'notools': 'demo-notools.westcarrier.example',
    # AS 64499, Tier-1 network B
    't1bpeer': 'peer.eastcarrier.example',
    't1bedge': 'edge1.eastcarrier.example',
    't1bedge2': 'edge2.eastcarrier.example',
    't1bcore1': 'core1.eastcarrier.example',
    't1bcore2': 'core2.eastcarrier.example',
    't1bcore3': 'core3.eastcarrier.example',
    't1bcore4': 'core4.eastcarrier.example',
    't1brr1': 'rr1.eastcarrier.example',
    't1brr2': 'rr2.eastcarrier.example',
    # AS 64498, the hosting provider, and its customer
    'hostborder': 'border.bigcloud.example',
    'hostcore1': 'core1.bigcloud.example',
    'hostcore2': 'core2.bigcloud.example',
    'servergw': 'gw-servers.bigcloud.example',
    'appgw': 'gw-apps.bigcloud.example',
    'dhcpdns': 'ns.bigcloud.example',
    'vps1': 'vps1.bigcloud.example',
    'webhost': 'host-%s.bigcloud.example',
    'web': 'www.smallshop.example',
    # AS 64500, all other networks, with the exit
    'ineta': 'west.restofworld.example',
    'inetb': 'east.restofworld.example',
    'internet': 'core.restofworld.example',
    'nat64': 'nat64.restofworld.example',
    'uplinknat': 'exit.restofworld.example',
}

# The address ranges of the lab. dnsmasq answers their reverse lookups
# itself and passes none on.
RANGES = ( '192.168.148.0/24', '192.168.217.0/24', '198.18.0.0/15',
           '192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', CGN[ 0 ],
           CGN[ 1 ], CLASSE, '2001:db8::/32' )

# Ctrl-C, and the signals that main() turns into an exit
SIGNALS = { signal.SIGINT, signal.SIGTERM, signal.SIGHUP }

# Router advertisements on the interface argv[1] with the prefix argv[2],
# as zebra sends them with the settings of frrConf(): each 10 seconds,
# with the router lifetime 30 seconds. A LinuxRouter has no zebra.
RADV = r'''
import socket, struct, sys, time
from ipaddress import ip_network
p = ip_network( sys.argv[ 2 ] )
ra = ( struct.pack( '>BBHBBHII', 134, 0, 0, 64, 0, 30, 0, 0 ) +
       struct.pack( '>BBBBIII', 3, 4, p.prefixlen, 0xc0, 2592000, 604800,
                    0 ) + p.network_address.packed )
s = socket.socket( socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6 )
s.setsockopt( socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255 )
dst = ( 'ff02::1', 0, 0, socket.if_nametoindex( sys.argv[ 1 ] ) )
while True:
    try:
        s.sendto( ra, dst )
    except OSError:
        pass  # the link-local address is not ready yet
    time.sleep( 10 )
'''


class InetboxRouter( Node ):
    """A router of the lab: a plain host with forwarding and its own PID,
       UTS and IPC namespaces, which runs the programs of the router image
       without a container. Its root is the unpacked image, read-only and
       shared by all routers, under a writable layer of its own in memory.
       Each command of its shell, popen() and pexec() runs in this root.
       netCmd() and netPexec() run the programs of this machine in its
       network namespace, as for a Docker host: the image has no iptables
       and no sysctl.
       root: the directory of the unpacked image, from image()"""

    def __init__( self, name, root, **params ):
        self.root = root
        super().__init__( name, privatePids=True, **params )

    def startShell( self, mnopts=None ):
        """Start the shell and make the image its root. The mounts and the
           old root stay in the mount namespace of the router: they end
           with its last process, and the machine never sees them."""
        super().startShell( mnopts )
        out = self.cmd(
            'mount -t tmpfs -o mode=755 inetbox /mnt && cd /mnt && '
            'mkdir upper work root && mount -t overlay -o lowerdir=%s,'
            'upperdir=/mnt/upper,workdir=/mnt/work overlay root && cd root && '
            'mount -t proc proc proc && mount -t sysfs sysfs sys && '
            'mount --rbind /dev dev && mount -t tmpfs shm dev/shm && '
            'pivot_root . . && umount -l . && cd / && echo inetbox root'
            % self.root )
        if 'inetbox root' not in out:
            raise Exception( '%s: no root from %s: %s'
                             % ( self.name, self.root, out ) )

    def popen( self, *args, **kwargs ):
        """popen() in the root of the router. mnexec -a goes to the working
           directory of the caller, which is not in the image."""
        kwargs.setdefault( 'cwd', '/' )
        return super().popen( *args, **kwargs )

    def netCmd( self, *args, **_kwargs ):
        "Run a command of the network setup with the programs of this machine"
        return quietRun( self.mnexec() + [ 'nsenter', '-t', str( self.pid ), '-n',
                         'sh', '-c', ' '.join( str( arg ) for arg in args ) ] )

    def netPexec( self, cmd, **_kwargs ):
        "pexec() of the command list cmd, as netCmd() runs it"
        return errRun( self.mnexec() + [ 'nsenter', '-t', str( self.pid ), '-n' ] + cmd )

    # pylint: disable=arguments-differ
    def config( self, **params ):
        r = super().config( **params )
        # A loose reverse path filter, also on a host with a strict one
        # (Rocky Linux): a strict filter of t1bedge drops the ICMP errors
        # from 240.0.0.0/4 of the hosting provider
        self.netCmd( 'sysctl -qw net.ipv4.ip_forward=1 '
                     'net.ipv6.conf.all.forwarding=1 '
                     'net.ipv4.conf.all.rp_filter=2' )
        return r


def isSwitch( name ):
    "Is name a switch of the lab?"
    return name[ :1 ] == 's' and name[ 1: ].isdigit()


def segments( node ):
    """The links of node in the order of its interfaces:
       { segment: ( IPv4 address, IPv6 address, peer ) }.
       A segment is a switch name or the pair of the two nodes."""
    segs = {}
    for a, b, v4, v6 in LINKS:
        if node not in ( a, b ):
            continue
        if isSwitch( b ):
            segs[ b ] = ( v4, v6, b )
            continue
        n = 1 if node == a else 2
        segs[ ( a, b ) ] = tuple(
            '%s/%d' % ( ip_network( p )[ n ], ip_network( p ).prefixlen )
            for p in ( v4, v6 ) ) + ( b if node == a else a, )
    return segs


def hop( node, peer, family ):
    "The address of peer on the segment of node and peer"
    mine = segments( node )
    for seg, addrs in segments( peer ).items():
        if seg in mine:
            return addrs[ 0 if family == 4 else 1 ].split( '/' )[ 0 ]
    raise Exception( '%s and %s share no segment' % ( node, peer ) )


def frrConf( name ):
    "The frr.conf of the router name"
    asn, lo4, lo6 = ROUTERS[ name ]
    mates = [ r for r in ROUTERS if r != name and asn and
              ROUTERS[ r ][ 0 ] == asn ]
    isis = 'AS%s' % asn
    out = [ 'frr defaults traditional', 'hostname ' + name,
            'log file /var/log/frr/frr.log informational' ]
    for node, prefix, peer in ROUTES:
        if node == name:
            v = ip_network( prefix ).version
            out.append( '%s route %s %s' % ( 'ip' if v == 4 else 'ipv6',
                                             prefix, hop( name, peer, v ) ) )
    # BGP: the neighbors, and the prefixes of the loopbacks, the static
    # routes, the links, NAT64 and the pool of the CG-NAT
    nbrs = []
    nets = [ lo4 + '/32', lo6 + '/128' ] if asn else []
    nets += [ p for n, p, _ in ROUTES if n == name ]
    if name == 'internet':
        nets.append( NAT64[ 2 ] )
    if name == 'acccgn':
        # A packet to the pool that no translation awaits ends here
        out.append( 'ip route %s blackhole' % CGN[ 1 ] )
        nets.append( CGN[ 1 ] )
    if asn == ROUTERS[ 'acccgn' ][ 0 ] or name == 'internet':
        # A packet to the shared address space ends in the access provider
        # or at the exit, not outside the lab. The routes of the WAN link
        # are longer. BGP leaves this route out with the others below.
        out.append( 'ip route %s blackhole' % CGN[ 0 ] )
    if name == 'internet':
        out.append( 'ip route %s blackhole' % CLASSE )
    for i, ( v4, v6, peer ) in enumerate( segments( name ).values() ):
        out.append( 'interface %s-eth%d' % ( name, i ) )
        if peer in mates:
            out += [ ' ip router isis ' + isis, ' ipv6 router isis ' + isis,
                     ' isis network point-to-point' ]
        if peer in [ APPSWITCH ] + [ s for _, _, s in LIBVIRT ]:
            # Router advertisements to the VMs and the Compose services
            out += [ ' no ipv6 nd suppress-ra', ' ipv6 nd ra-interval 10',
                     ' ipv6 nd ra-lifetime 30',
                     ' ipv6 nd prefix %s' % ip_interface( v6 ).network ]
        if peer != 'uplinknat':
            # The exit link stays out of BGP: no lab packet goes to
            # the host by this route
            nets += [ str( ip_interface( a ).network ) for a in ( v4, v6 )
                      if a ]
        if peer in ROUTERS and ROUTERS[ peer ][ 0 ] not in ( None, asn ):
            nbrs += [ ( hop( name, peer, v ), ROUTERS[ peer ][ 0 ], False,
                        False ) for v in ( 4, 6 ) ]
    if not asn:
        return '\n'.join( out ) + '\n'
    if mates:
        # The system ID of the NET holds the IPv4 loopback in 12 digits
        d = ''.join( '%03d' % int( o ) for o in lo4.split( '.' ) )
        out += [ 'interface lo', ' ip router isis ' + isis,
                 ' ipv6 router isis ' + isis, ' isis passive',
                 'router isis ' + isis, ' is-type level-2-only',
                 ' metric-style wide',
                 # The LSP of a new adjacency after 1 s, not 30
                 ' lsp-gen-interval 1',
                 ' net 49.0001.%s.%s.%s.00' % ( d[ :4 ], d[ 4:8 ], d[ 8: ] ) ]
        # iBGP: a full mesh, or each reflector with all other routers
        rrs = REFLECTORS.intersection( mates + [ name ] )
        nbrs += [ ( ROUTERS[ m ][ v ], asn, True,
                    name in rrs and m not in rrs ) for m in mates
                  if not rrs or rrs.intersection( ( name, m ) )
                  for v in ( 1, 2 ) ]
    # No route of the shared address space leaves the system (RFC 6598),
    # no route of the class E range leaves the hosting provider
    nets = [ n for n in nets if ip_network( n ).version == 6 or not any(
        ip_network( n ).subnet_of( ip_network( r ) )
        for r in ( CGN[ 0 ], CLASSE ) ) ]
    out += [ 'router bgp %d' % asn, ' bgp router-id ' + lo4,
             ' no bgp ebgp-requires-policy', ' no bgp default ipv4-unicast',
             ' timers bgp 3 9' ]
    for addr, remote, ibgp, _ in nbrs:
        out += [ ' neighbor %s remote-as %d' % ( addr, remote ),
                 ' neighbor %s advertisement-interval 0' % addr ]
        if ibgp:
            out.append( ' neighbor %s update-source lo' % addr )
    for v, family in ( 4, 'ipv4' ), ( 6, 'ipv6' ):
        out.append( ' address-family %s unicast' % family )
        out += [ '  network ' + n for n in nets
                 if ip_network( n ).version == v ]
        for addr, _, ibgp, client in nbrs:
            if ip_address( addr ).version == v:
                out.append( '  neighbor %s activate' % addr )
                if ibgp:
                    out.append( '  neighbor %s next-hop-self' % addr )
                if client:
                    out.append( '  neighbor %s route-reflector-client'
                                % addr )
        out.append( ' exit-address-family' )
    return '\n'.join( out ) + '\n'


def put( node, path, files ):
    """Write files { name: text } into the directory path of node, in the
       root of its shell or of its container"""
    for name, text in files.items():
        dest = '/proc/%d/root%s/%s' % ( node.pid, path, name )
        with open( dest, 'w' ) as f:
            f.write( text )
        os.chmod( dest, 0o644 )


def resolvers():
    "The IPv4 DNS servers of this machine, without the local stub"
    for path in '/etc/resolv.conf', '/run/systemd/resolve/resolv.conf':
        try:
            with open( path ) as f:
                found = [ a for a in re.findall( r'^nameserver\s+(\S+)',
                                                 f.read(), re.M )
                          if '.' in a and not a.startswith( '127.' ) ]
        except OSError:
            found = []
        if found:
            return found
    return []


def mirrors():
    """FRR_MIRROR and DEBIAN_MIRROR of the environment: mirrors of the
       repository of the FRR project and of the Debian archive. The value
       goes into the apt sources of the images, so it must be a plain http
       or https URL: no whitespace, #, & or backslash, which could add a
       field such as Trusted to the apt sources.
       returns: { variable: URL without a trailing slash }"""
    urls = {}
    for var in 'FRR_MIRROR', 'DEBIAN_MIRROR':
        url = os.environ.get( var )
        if not url:
            continue
        if not re.fullmatch( r"https?://[A-Za-z0-9._~:/@%\[\]!$'()*+,;=-]+",
                             url ):
            sys.exit( 'internetinabox: %s must be a plain http or https URL '
                      'of the letters, digits and -._~:/@%%[]!$\'()*+,;= '
                      'only, not %r' % ( var, url ) )
        urls[ var ] = url.rstrip( '/' )
    return urls


def image( src=HERE ):
    """Build the router image from Dockerfile.frr and the image of the
       rented server from Dockerfile.systemd if they are missing, and
       replace the unpacked FRR image if its image ID changed.
       returns: the directory of the unpacked router image"""
    for tag, dockerfile in ( ( FRR, 'Dockerfile.frr' ),
                             ( SYSTEMD, 'Dockerfile.systemd' ) ):
        if subprocess.call( [ 'docker', 'image', 'inspect', tag ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL ):
            info( '*** Building %s, this can take some minutes\n' % tag )
            args = []
            for var, url in mirrors().items():
                if tag == FRR or var != 'FRR_MIRROR':
                    args += [ '--build-arg', var + '=' + url ]
            subprocess.check_call( [ 'docker', 'build', '-t', tag, '-f',
                                     dockerfile ] + args + [ '.' ],
                                   cwd=os.path.join( src,
                                                     'example-containers' ) )
    iid = subprocess.check_output( [ 'docker', 'image', 'inspect', '-f',
                                     '{{.Id}}', FRR ],
                                   universal_newlines=True )
    # Restrict access before unpacking setuid programs, also on an older cache.
    os.makedirs( ROOTS, mode=0o700, exist_ok=True )
    os.chmod( ROOTS, 0o700 )
    frr = os.path.join( ROOTS, 'frr' )
    root = os.path.join( frr, iid.strip().split( ':' )[ -1 ] )
    if not os.path.isdir( root ):
        info( '*** Unpacking %s to %s\n' % ( FRR, root ) )
        # Also an unpack that an earlier start did not finish
        if os.path.isdir( frr ):
            shutil.rmtree( frr )
        os.makedirs( root + '.new' )
        cid = subprocess.check_output( [ 'docker', 'create', FRR ],
                                       universal_newlines=True ).strip()
        try:
            # The owners by number: the users of FRR come from the image
            subprocess.check_call( [ 'bash', '-o', 'pipefail', '-c',
                                     'docker export "$0" | tar -x '
                                     '--numeric-owner -C "$1"', cid,
                                     root + '.new' ] )
        finally:
            subprocess.check_call( [ 'docker', 'rm', cid ],
                                   stdout=subprocess.DEVNULL )
        # Docker writes this file into each container
        with open( root + '.new/etc/hosts', 'w' ) as f:
            f.write( '127.0.0.1 localhost\n::1 localhost\n' )
        os.rename( root + '.new', root )
    return root


def podman():
    "Is Podman the engine behind the docker command?"
    return subprocess.check_output( [ 'docker', '--version' ],
                                    universal_newlines=True ).startswith(
                                        'podman' )


def compose( *args, src=HERE, **kwargs ):
    "Run Docker Compose with the override of the lab."
    subprocess.check_call( [ 'docker', 'compose', '-p', PROJECT, '-f',
                             'compose.yaml', '-f', 'internetinabox.yaml' ]
                           + list( args ),
                           cwd=os.path.join( src, 'compose_network' ),
                           **kwargs )


def startCompose( cleanup, sealed=False, src=HERE ):
    "Arrange cleanup also for a partially completed compose up."
    if podman():
        # Podman puts the gateway on the bridge, its Docker API drops
        # inhibit_ipv4: a network on a bridge of ours that Podman leaves
        # alone, with the labels of Compose and the IPAM of the override
        app = ip_interface( segments( 'appgw' )[ APPSWITCH ][ 0 ] )
        plain( APPBRIDGE, cleanup )
        errFail( [ 'docker', 'network', 'create', '--interface-name',
                   APPBRIDGE, '--opt', 'mode=unmanaged', '--disable-dns',
                   '--subnet', str( app.network ), '--ip-range',
                   str( next( app.network.subnets() ) ), '--gateway',
                   str( app.ip ), '--label', 'com.docker.compose.project=' +
                   PROJECT, '--label', 'com.docker.compose.network=default',
                   APP ] )

        @cleanup.callback
        def removePodmanNetwork():
            networks = checked( [ 'docker', 'network', 'ls', '--format', '{{.Name}}' ] )
            if APP in networks.splitlines():
                checked( [ 'docker', 'network', 'rm', APP ] )
    cleanup.callback( compose, 'down', '-t', '1', src=src, start_new_session=True )
    compose( 'up', '--no-start' if sealed else '-d', src=src, start_new_session=True )


def guard( app, devs ):
    """Stop before the first router advertisement of the lab unless the
       host takes nothing from it on each device of devs"""
    if docker.from_env().networks.get( app ).attrs[ 'EnableIPv6' ]:
        raise Exception( 'internetinabox: the Docker network %s has IPv6. '
                         'Docker then turns on IPv6 forwarding of this '
                         'machine' % app )
    for dev in devs:
        conf = '/proc/sys/net/ipv6/conf/%s/' % dev
        values = [ open( conf + k ).read().strip() if os.path.exists( conf )
                   else '1' for k in ( 'disable_ipv6', 'accept_ra' ) ]
        if values[ 0 ] != '1' and values[ 1 ] != '0':
            raise Exception( 'internetinabox: the device %s takes router '
                             'advertisements (accept_ra %s). This machine '
                             'would take a route from the lab'
                             % ( dev, values[ 1 ] ) )


def build( bridges, app, src=HERE, sealed=False, lock=None ):
    """Build and start the lab.
       bridges: the bridges of the libvirt networks, in the order of
       LIBVIRT
       app: the Docker network of the Compose project
       src: the directory of the examples, for the image build
       sealed: no exit, vps1 without a Docker network, the devices of the
       lab switches down. seal() closes the bridges.
       returns: the running Containernet"""
    if not os.access( '/dev/kvm', os.R_OK | os.W_OK ):
        raise RuntimeError( 'OpenWrt needs /dev/kvm. Enable nested KVM in a VM.' )
    # The lab links are the only network of a container, unless
    # addDocker() sets network_mode itself
    net = Containernet( controller=None, dockerNetMode='none' )
    net.boxCleanup = ExitStack()
    try:
        if lock is None:
            net.boxCleanup.enter_context( labLock() )
        root = image( src )
        gateway = openwrt( src )
        with TemporaryDirectory( dir=ROOTS ) as tmp:
            gateway[ 'seed' ] = Path( tmp, 'seed.img' )
            writeFatDisk( gateway[ 'seed' ], openwrtSeed() )
            # stop() removes only the parts that net holds: a signal waits
            # while a container, a cgroup or a link is made
            with deferred():
                addNodes( net, bridges, root, sealed, gateway )
            net.start()
            checkOpenwrtSeed( net[ 'homegw' ] )
        for switch in net.switches if sealed else ():
            errFail( 'ip link set %s down' % switch.deployed_name )
        # An attachment after the start
        net.addExternal( app, APPSWITCH )
        guard( app, list( net.externals ) + [ 'uplinknat-eth0' ] )
        net.boxCleanup.callback( unaccept )
        accept( net.externals )
        configure( net )
    except BaseException:
        # Also Ctrl-C and the signals of main()
        stop( net )
        raise
    return net


def addNodes( net, bridges, root, sealed, gateway ):
    """The nodes and links of the lab, and the libvirt bridges.
       root: the unpacked router image
       sealed: the exit ends in a host of its own, vps1 has no Docker
       network"""
    for name in ROUTERS:
        if name == 'homegw':
            net.addMicroVM( name, memory=80, ip=None,
                            cmdline='console=ttyS0,115200 earlyprintk=ttyS0,115200 '
                                    'root=/dev/vda rootwait rw',
                            **gateway )
        elif name == 'cgnhomegw':
            net.addHost( name, cls=LinuxRouter, privatePids=True, ip=None )
        else:
            net.addHost( name, cls=InetboxRouter, root=root, ip=None )
    net.addDocker( 'dhcpdns', dimage=DEBIAN, ip=None )
    net.addDocker( 'notools', dimage='debian:13', ip=None )
    # A rented server: systemd as its main process, with the web server
    # lighttpd. systemd needs its own cgroup namespace and a writable
    # cgroup tree: Docker mounts it read-only. Without SYS_ADMIN, systemd
    # mounts no tmpfs itself. At the stop of the lab, systemd gets its
    # stop signal and shuts down within stop_timeout. Podman knows no
    # writable-cgroups: it gives systemd a writable tree itself. The size
    # comes from SIZE. The default Docker network bridge carries only the port
    # of CONSOLE: configure() puts the default routes into the lab, the
    # DNS server is dhcpdns. Sealed, vps1 has neither: that network has
    # the NAT of Docker.
    ns = segments( 'dhcpdns' )[ 's4' ][ 0 ].split( '/' )[ 0 ]
    console = {} if sealed else { 'network_mode': 'bridge', 'ports': [ 80 ],
                                  'port_bindings': { 80: CONSOLE } }
    net.addDocker( 'vps1', dimage=SYSTEMD, ip=None,
                   dcmd='/usr/lib/systemd/systemd', dns=[ ns ],
                   tmpfs=[ '/run', '/run/lock', '/tmp' ], cgroupns='private',
                   security_opt=[] if podman() else [
                       'writable-cgroups=true' ],
                   stop_signal='SIGRTMIN+3', stop_timeout=10, **console,
                   **SIZE )
    net.addHost( 'cpulimited', cpu=0.25, ip=None )
    # A home PC is on the bridge of its home network, as a VM: the other
    # end of its link stays on this machine and joins the bridge
    for name, ( switch, mac, _, _ ) in PCS.items():
        pc = net.addDocker( name, dimage=FRR, ip=None )
        bridge = bridges[ [ s for _, _, s in LIBVIRT ].index( switch ) ]
        errFail( 'ip link add {0}-eth0 address {1} type veth peer name '
                 '{0}-br'.format( name, mac ) )
        trackDevice( net.boxCleanup, name + '-br' )
        Intf( name + '-eth0', node=pc )
        errFail( 'ip link set %s-br master %s up' % ( name, bridge ) )
    exitNet = [ v4 for a, _, v4, _ in LINKS if a == 'uplinknat' ][ 0 ]
    if sealed:
        # The end of the lab: no route, no NAT, no link to this machine
        net.addHost( 'uplinknat', ip=None )
    else:
        net.addHost( 'uplinknat', cls=NAT, inNamespace=False, ip=None,
                     subnet=exitNet )
    for switch in sorted( { b for _, b, _, _ in LINKS if isSwitch( b ) } ):
        net.addSwitch( switch, cls=OVSBridge )
    for a, b, _, _ in LINKS:
        # A switch port has no address: Open vSwitch leaves out a port
        # with an address. OpenWrt sets the addresses of homegw itself.
        seg = b if isSwitch( b ) else ( a, b )
        p1, p2 = ( {} if isSwitch( n ) else { 'managed': False } if n == 'homegw' else
                   { 'ip': segments( n )[ seg ][ 0 ] } for n in ( a, b ) )
        # tc shapes what an interface sends: a's end the way to b, b's end
        # the way back.
        shaped = ( a, b ) in DELAYS or ( a, b ) in SPEEDS
        if shaped:
            bw = SPEEDS.get( ( a, b ), ( None, None ) )
            for p, speed in zip( ( p1, p2 ), bw ):
                p.update( delay=DELAYS.get( ( a, b ) ), bw=speed )
        net.addLink( a, b, cls=TCLink if shaped else None, params1=p1,
                     params2=p2 )
    # Unsealed, the exit link is the one lab link in the namespace of the
    # host. The host takes no router advertisement on it.
    net[ 'uplinknat' ].cmd(
        'sysctl -qw net.ipv6.conf.uplinknat-eth0.accept_ra=0' )
    for bridge, ( _, _, switch ) in zip( bridges, LIBVIRT ):
        net.addExternal( bridge, switch )


@contextmanager
def deferred():
    "Hold Ctrl-C, SIGTERM and SIGHUP until the end of the block"
    held = []
    old = { s: signal.signal( s, lambda s, _: held.append( s ) )
            for s in SIGNALS }
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal( s, handler )
        for s in held[ :1 ]:
            signal.raise_signal( s )


@contextmanager
def shielded():
    """Ignore Ctrl-C, SIGTERM and SIGHUP in the block. Each command that
       the block starts inherits this, so that a Ctrl-C of the terminal
       stops no command of the stop"""
    old = { s: signal.signal( s, signal.SIG_IGN ) for s in SIGNALS }
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal( s, handler )


def accept( bridges ):
    """With br_netfilter, the bridged frames of the lab pass iptables and
       ip6tables. Add the rules that accept them: in the table filter for
       each bridge, and in the table raw for the frames to the Compose
       network, before the rules of Docker that drop a frame to a
       container from another interface. A rule goes only into a table
       that exists."""
    app = ip_interface( segments( 'appgw' )[ APPSWITCH ][ 0 ] ).network
    for ipt in 'iptables', 'ip6tables':
        conf = '/proc/sys/net/bridge/bridge-nf-call-' + ipt
        calls = os.path.exists( conf ) and open( conf ).read().strip() == '1'
        saved = checked( [ ipt + '-save' ] )
        rules = [ ( 'filter', 'FORWARD -i %s -o %s' % ( b, b ) )
                  for b in bridges ]
        if ipt == 'iptables':
            rules.append( ( 'raw', 'PREROUTING -d %s -m physdev '
                            '--physdev-is-in' % app ) )
        for table, rule in rules:
            rule += ' -m comment --comment internetinabox -j ACCEPT'
            if calls and '-A ' + rule not in saved and '*' + table in saved:
                checked( [ ipt, '-t', table, '-I', *shlex.split( rule ) ] )


def seal( bridges ):
    """--sealed: this machine takes no frame from the bridges, so it
       answers no lab node and forwards no packet of the lab. The rule of
       nftables drops each frame that a bridge passes up to the machine,
       also a link-local multicast frame from a port. A bridge passes up
       the frames to the STP group and to LLDP without the hook: without
       STP and with this group_fwd_mask, it treats them as other frames."""
    for bridge in bridges:
        errFail( 'ip link set dev %s type bridge stp_state 0 group_fwd_mask '
                 '0x4000' % bridge )
    subprocess.run( [ 'nft', '-f', '-' ], check=True, universal_newlines=True,
                    input='table bridge {0}\ndelete table bridge {0}\n'
                    'table bridge {0} {{\n chain input {{\n  type filter hook '
                    'input priority 0\n  meta ibrname {{ {1} }} drop\n }}\n'
                    '}}\n'.format( SEAL, ', '.join( '"%s"' % b
                                                    for b in bridges ) ) )


def unaccept():
    """Remove each rule of accept(), also of a bridge that the lab no
       longer holds: net.stop() forgets the attached bridges"""
    errors = []
    for ipt in 'iptables', 'ip6tables':
        table = None
        saved = attempt( errors, checked, [ ipt + '-save' ] )
        for line in ( saved or '' ).splitlines():
            if line.startswith( '*' ):
                table = line[ 1: ]
            elif line.startswith( '-A ' ) and 'internetinabox' in line:
                rule = shlex.split( line )[ 1: ]
                if '--comment' in rule and rule[ rule.index( '--comment' ) + 1 ] == 'internetinabox':
                    attempt( errors, checked, [ ipt, '-t', table, '-D', *rule ] )
    raiseFailures( errors )


def stop( net ):
    """Stop the lab, also after a signal: end the command that the signal
       left in a shell, net.stop(), remove the rules of accept(). No signal
       stops the stop or one of its commands."""
    with shielded(), net.boxCleanup:
        try:
            for node in net.values():
                if node.shell and node.waiting:
                    node.sendInt()
                    end = time.time() + 10
                    while node.waiting and time.time() < end:
                        node.monitor( timeoutms=1000 )
                    node.waiting = False
        finally:
            net.stop()


def configure( net ):
    "IPv6, the routes, the NAT steps, DNS64 and NAT64, FRR and dnsmasq"
    # The link parameter ip holds one address: IPv6 comes after the start.
    # Linux removes the IPv6 addresses of a link that goes down, unless
    # keep_addr_on_down is set. A node that is not a router forwards
    # nothing and takes no router advertisement: dhcpdns is on two
    # networks. Unsealed, uplinknat is in the namespace of the host.
    # OpenWrt in homegw sets its own addresses and routes.
    for name in dict.fromkeys( n for link in LINKS for n in link[ :2 ]
                               if not isSwitch( n ) and n != 'homegw' ):
        intfs = [ '%s-eth%d' % ( name, i )
                  for i in range( len( segments( name ) ) ) ]
        if name in ROUTERS:
            net[ name ].netCmd(
                'sysctl -qw net.ipv6.conf.all.keep_addr_on_down=1' )
        elif net[ name ].inNamespace:
            net[ name ].netCmd(
                'sysctl -qw net.ipv6.conf.all.keep_addr_on_down=1 '
                'net.ipv4.ip_forward=0 ' + ' '.join(
                    'net.ipv6.conf.%s.accept_ra=0' % i for i in intfs ) )
        for intf, ( _, v6, _ ) in zip( intfs, segments( name ).values() ):
            if v6:
                net[ name ].netCmd( 'ip -6 address add %s dev %s nodad'
                                    % ( v6, intf ) )
    # The class of each router switches its forwarding on
    for name, ( asn, lo4, lo6 ) in ROUTERS.items():
        if asn:
            net[ name ].netCmd( 'ip address add %s/32 dev lo && ip -6 '
                                'address add %s/128 dev lo' % ( lo4, lo6 ) )
    # FRR sets the static routes of its routers
    frr = [ n for n in ROUTERS if isinstance( net[ n ], InetboxRouter ) ]
    for name, prefix, peer in ROUTES:
        if name not in frr + [ 'homegw' ]:
            v = ip_network( prefix ).version
            # replace: vps1 has a default route of Docker
            net[ name ].netCmd( 'ip -%d route replace %s via %s'
                                % ( v, prefix, hop( name, peer, v ) ) )
    # cgnhomegw is the default router of its home network for IPv6. The
    # rest of its prefix leads nowhere.
    home = net[ 'cgnhomegw' ]
    home.netCmd( 'ip -6 route add unreachable ' + FIXED )
    for i, ( _, v6, peer ) in enumerate( segments( home.name ).values() ):
        if peer == LIBVIRT[ 2 ][ 2 ]:
            home.popen( [ sys.executable, '-c', RADV, '%s-eth%d' % ( home, i ),
                          str( ip_interface( v6 ).network ) ] )
    # The first NAT step: cgnhomegw masquerades its home network to its
    # provider. IPv6 of the home network is routed. OpenWrt in homegw
    # does the same with its own firewall.
    nat( home, '-s %s -o %s-eth1' % (
        ip_interface( segments( home.name )[ 's6' ][ 0 ] ).network, home ),
        'MASQUERADE' )
    # The home behind the CG-NAT: acccgn translates the shared address
    # space to its pool, with the same pool address for each address of
    # the shared space (paired pooling, RFC 6888). The home gateway lets
    # into the home no IPv6 connection that the home did not open, but
    # it lets echo requests in (simple security, RFC 6092 and RFC 4890).
    pool = ip_network( CGN[ 1 ] )
    nat( net[ 'acccgn' ], '-s ' + CGN[ 0 ], 'SNAT --to-source %s-%s '
         '--persistent' % ( pool[ 0 ], pool[ -1 ] ) )
    net[ 'cgnhomegw' ].netCmd(
        'ip6tables -A FORWARD -i cgnhomegw-eth1 -m conntrack --ctstate '
        'ESTABLISHED,RELATED -j ACCEPT && ip6tables -A FORWARD -i '
        'cgnhomegw-eth1 -p ipv6-icmp --icmpv6-type echo-request -j ACCEPT '
        '&& ip6tables -A FORWARD -i cgnhomegw-eth1 -j DROP' )
    # The exit carries IPv4 only, for two reasons. The lab changes no IPv6
    # setting of this machine: IPv6 to the outside would need IPv6
    # forwarding of the host, and that drops the IPv6 default route that
    # the host learns from router advertisements. And the lab works where
    # the home or work network has no working IPv6. NAT64 and DNS64 in
    # internet give the IPv6 clients of the lab each outside name. The
    # router internet masquerades the lab to the exit link, and uplinknat
    # masquerades the exit link to this machine: two NAT steps.
    inet = net[ 'internet' ]
    nat( inet, '-o internet-eth2', 'MASQUERADE' )
    # No reverse path filter in internet: its only route to 240.0.0.0/4 is
    # the blackhole, so a loose filter drops the ICMP errors of the routers
    # of the hosting provider to a trace over AS 64500
    inet.netCmd( 'for f in /proc/sys/net/ipv4/conf/*/rp_filter; do '
                 'echo 0 > $f; done' )
    forward = ''.join( '  forward-addr: %s\n' % a for a in resolvers() )
    put( inet, '/etc', {
        'tayga.conf': 'tun-device nat64\nipv4-addr %s\nprefix %s\n'
                      'dynamic-pool %s\ndata-dir /var/lib/tayga\n'
                      % ( NAT64[ 0 ], NAT64[ 2 ], NAT64[ 1 ] ),
        # Without a DNS server of the host, unbound asks the root servers
        'unbound/lab.conf': 'server:\n  interface: %s\n'
        '  access-control: 0.0.0.0/0 allow\n'
        '  username: ""\n  chroot: ""\n  pidfile: ""\n  do-ip6: no\n'
        '  module-config: "dns64 iterator"\n  dns64-prefix: %s\n'
        '  dns64-ignore-aaaa: .\n' % ( ROUTERS[ 'internet' ][ 1 ], NAT64[ 2 ] )
        + ( 'forward-zone:\n  name: "."\n' + forward if forward else '' ) } )
    inet.cmd( 'tayga --mktun -c /etc/tayga.conf' )
    inet.netCmd( 'ip link set nat64 up && ip route add %s dev nat64 && '
                 'ip -6 route add %s dev nat64' % ( NAT64[ 1 ], NAT64[ 2 ] ) )
    inet.cmd( 'tayga -c /etc/tayga.conf && unbound -c /etc/unbound/lab.conf' )
    delegate( net[ 'accedge' ], net[ 'homegw' ] )
    dhcpdns( net[ 'dhcpdns' ] )
    # The home PCs get their leases while FRR starts. dhcpcd asks for IPv4
    # only, and without the ARP probe of its address, which takes 6 s. The
    # kernel of the PC takes the router advertisements, as in a VM. dhcpcd
    # ends at its start if it cannot set promote_secondaries itself:
    # /proc/sys of a container is read-only.
    for name in PCS:
        net[ name ].netCmd( 'sysctl -qw net.ipv4.conf.%s-eth0.'
                            'promote_secondaries=1' % name )
        info( net[ name ].cmd( 'dhcpcd -4 -A -b -j /var/log/dhcpcd.log '
                               '%s-eth0' % name ) )
    info( '*** Starting FRR in %d routers\n' % len( frr ) )
    for name in frr:
        node = net[ name ]
        asn = ROUTERS[ name ][ 0 ]
        put( node, '/etc/frr', {
            'frr.conf': frrConf( name ),
            'vtysh.conf': 'service integrated-vtysh-config\n' } )
        if asn:
            node.cmd( "sed -i -e 's/^bgpd=no/bgpd=yes/' "
                      "-e 's/^isisd=no/isisd=yes/' /etc/frr/daemons" )
        info( node.cmd( '/usr/lib/frr/frrinit.sh start' ) )

    waitForLease( net[ 'homepc' ], net[ 'homegw' ] )


def waitForLease( pc, gateway ):
    "Wait for the home PC's lease from gateway before presenting the CLI."
    try:
        _, detail, status = pc.pexec(
            [ 'sh', '-c', 'until ip -4 addr show dev homepc-eth0 | '
              'grep -Fq "inet %s/"; do sleep 0.2; done' % PCS[ 'homepc' ][ 2 ] ],
            timeout=60 )
        if not status:
            return
        detail = detail or 'Lease probe exited with status %d' % status
    except subprocess.TimeoutExpired:
        detail = pc.cmd( 'cat /var/log/dhcpcd.log' )
        try:
            gateway._showGuest()
            detail += '\nThe state of OpenWrt:\n' + gateway.cmd(
                'ip addr; ps w; logread -l 60' )
        except Exception as exc:  # The missing lease is the error to show.
            detail += '\nCannot show the state of OpenWrt: %r' % exc
    raise RuntimeError( 'OpenWrt did not give homepc its lease:\n' + detail )


def nat( node, match, target ):
    """The NAT rule match -j target in node. conntrack gives no NAT rule
       a packet that it marks INVALID, as a reset of a connection that it
       does not know. node drops such a packet, else it would leave with
       the address that the rule hides."""
    node.netCmd( 'iptables -A FORWARD %s -m conntrack --ctstate INVALID '
                 '-j DROP && iptables -t nat -A POSTROUTING %s -j %s'
                 % ( match, match, target ) )


def delegate( server, client ):
    """DHCPv6 prefix delegation: Kea in server gives client the prefix PD.
       The pool holds only PD, so the home gets the same prefix at each
       start."""
    segs = segments( server.name )
    seg = ( server.name, client.name )
    intf = '%s-eth%d' % ( server.name, list( segs ).index( seg ) )
    wan = ip_interface( segs[ seg ][ 1 ] ).network
    pd = ip_network( PD )
    put( server, '/etc/kea', { 'kea-dhcp6.conf': json.dumps( { 'Dhcp6': {
        'interfaces-config': { 'interfaces': [ intf ] },
        'lease-database': { 'type': 'memfile', 'persist': False },
        'subnet6': [ { 'id': 1, 'subnet': str( wan ),
                       'interface': intf,
                       'pd-pools': [ {
                           'prefix': str( pd.network_address ),
                           'prefix-len': pd.prefixlen,
                           'delegated-len': pd.prefixlen } ] } ] } } ) } )
    # The image has no directories of the systemd units of Kea
    server.cmd( 'mkdir -p /run/kea /var/lib/kea && kea-dhcp6 -c '
                '/etc/kea/kea-dhcp6.conf > /var/log/kea-dhcp6.log 2>&1 &' )


def openwrtSeed():
    "The trusted UCI data for this instance of the home router."
    ( _, ( lan, _, _ ) ), ( _, ( wan4, wan6, peer ) ) = segments(
        'homegw' ).items()
    dns = [ a.split( '/' )[ 0 ] for a in segments( 'dhcpdns' )[ 's4' ][ :2 ] ]
    network = (
        "config interface 'loopback'\n\toption device 'lo'\n"
        "\toption proto 'static'\n\tlist ipaddr '127.0.0.1/8'\n\n"
        "config globals 'globals'\n\toption ula_prefix ''\n\n"
        "config interface 'lan'\n\toption device 'eth0'\n"
        "\toption proto 'static'\n\tlist ipaddr '{0}'\n"
        "\toption ip6assign '64'\n\n"
        "config interface 'wan'\n\toption device 'eth1'\n"
        "\toption proto 'static'\n\tlist ipaddr '{1}'\n"
        "\toption gateway '{2}'\n\tlist ip6addr '{3}'\n\toption ip6gw '{4}'\n"
        "\tlist dns '{5}'\n\tlist dns '{6}'\n\n"
        # The prefix only, the WAN address is static
        "config interface 'wan6'\n\toption device 'eth1'\n"
        "\toption proto 'dhcpv6'\n\toption reqaddress 'none'\n"
        "\toption reqprefix '{7}'\n".format(
            lan, wan4, hop( 'homegw', peer, 4 ), wan6,
            hop( 'homegw', peer, 6 ), dns[ 0 ], dns[ 1 ],
            ip_network( PD ).prefixlen ) )
    # The home has the domain of the name of the home PC. The PC has its
    # IPv4 address by a static lease, its SLAAC address by a host name.
    # dnsmasq of OpenWrt treats the documentation ranges as private, and
    # the lab numbers its public networks from them: without the two
    # options, dnsmasq rejects such an address in an answer of the lab DNS
    # server, and it answers a reverse lookup of it itself.
    _, mac, ip, ip6 = PCS[ 'homepc' ]
    host, domain = NAMES[ 'homepc' ].split( '.', 1 )
    settings = (
        'set system.@system[0].hostname=homegw\n'
        'set dhcp.@dnsmasq[0].domain={0}\nset dhcp.@dnsmasq[0].local=/{0}/\n'
        'set dhcp.@dnsmasq[0].rebind_protection=0\n'
        'set dhcp.@dnsmasq[0].boguspriv=0\n'
        # The range of the guide, as in the other home
        'set dhcp.lan.start=100\nset dhcp.lan.limit=100\n'
        'set dhcp.pc=host\nset dhcp.pc.name={1}\nset dhcp.pc.mac={2}\n'
        'set dhcp.pc.ip={3}\n'
        'set dhcp.pc6=domain\nset dhcp.pc6.name={1}\nset dhcp.pc6.ip={4}\n'
        'commit\n'.format(
            domain, host, mac, ip, ip6 ) )

    return { 'network': network.encode(), 'settings': settings.encode() }


def checkOpenwrtSeed( gateway ):
    "The guest agent can start even when applying the seed failed."
    if gateway.pexec( 'test -f /tmp/inetbox-seeded' )[ 2 ]:
        raise RuntimeError( 'OpenWrt failed to apply the seed disk on /dev/vdb' )


def removeDockerMarker( disk ):
    "OpenWrt skips mounting /proc and /sys if it sees Docker's marker."
    subprocess.check_call( [ 'debugfs', '-w', '-R', 'rm /.dockerenv', disk ] )
    # debugfs may return zero on errors. Require a readable root as well.
    listing = subprocess.check_output( [ 'debugfs', '-R', 'ls -p /', disk ] )
    if b'/etc/' not in listing or b'/.dockerenv/' in listing:
        raise RuntimeError( 'Could not verify removal of /.dockerenv from OpenWrt disk' )


def openwrt( src ):
    "Cache a bootable OpenWrt disk independent of the lab addresses."
    context = Path( src, 'example-containers' )
    recipe = context / 'Dockerfile.openwrt'
    digest = hashlib.sha256( KERNEL_SHA256.encode() )
    for path in ( recipe, context / 'openwrt/99-inetbox', context / 'openwrt/qemu-ga.conf' ):
        digest.update( path.read_bytes() )
    key = digest.hexdigest()
    cache = Path( ROOTS ) / ( 'openwrt-' + OPENWRT + '-' + key )
    if not cache.is_dir():
        info( '*** Building OpenWrt %s for homegw\n' % OPENWRT )
        with TemporaryDirectory( dir=ROOTS ) as tmp:
            out = Path( tmp, 'out' )
            out.mkdir()
            url = ( 'https://downloads.openwrt.org/releases/{0}/targets/x86/64/'
                    'openwrt-{0}-x86-64-generic-kernel.bin'.format( OPENWRT ) )
            for wait in 10, 30, None:
                try:
                    with urlopen( url, timeout=60 ) as response:
                        kernel = response.read( 16 * 1024 * 1024 )
                    # read() returns the first part of a cut download without an error
                    if hashlib.sha256( kernel ).hexdigest() != KERNEL_SHA256:
                        raise ValueError( 'OpenWrt kernel checksum mismatch' )
                    break
                except ( OSError, ValueError, http.client.HTTPException ) as exc:
                    if wait is None:
                        raise
                    warn( '*** Download of %s failed: %s. Next try in %d s\n' % ( url, exc, wait ) )
                    time.sleep( wait )
            ( out / 'kernel.bin' ).write_bytes( kernel )
            tag = 'containernet_example:openwrt'
            subprocess.check_call( [ 'docker', 'build', '-f', recipe, '-t', tag, context ] )
            subprocess.check_call( [ sys.executable, Path( src, '..', 'util', 'prepare-microvm' ),
                                     tag, out / 'root.img', '--size-mib', '104' ] )
            if not podman():
                removeDockerMarker( out / 'root.img' )
            out.rename( cache )
    return dict( image=cache / 'root.img', kernel=cache / 'kernel.bin' )


def zones( net ):
    "The reverse zones of the network net, in whole labels"
    net = ip_network( net )
    bits = 8 if net.version == 4 else 4
    size = -( -net.prefixlen // bits ) * bits
    return [ s.network_address.reverse_pointer.split(
        '.', ( net.max_prefixlen - size ) // bits )[ -1 ]
             for s in net.subnets( new_prefix=size ) ]


def dnsConf():
    """The DNS records of the lab for dnsmasq. A router has the name of its
       loopback, another node the name of its address toward its default
       route. The reverse lookup of each address of a node gives its name.
       A shared address of the CG-NAT gets no A record."""
    out = [ 'local=/%s/' % z for r in RANGES for z in zones( r ) ]
    tayga = ( NAT64[ 0 ], str( ip_network( NAT64[ 2 ] )[
        int( ip_address( NAT64[ 0 ] ) ) ] ) )
    recs = [ ( NAMES[ 'web' ], WEB, () ), ( NAMES[ 'nat64' ], tayga, tayga ) ]
    recs += [ ( NAMES[ 'webhost' ] % re.sub( '[.:]', '-', a ), [ a ], [ a ] )
              for a in WEB ]
    recs += [ ( NAMES[ n ], [ v4, v6 ], [ v4, v6 ] )
              for n, ( _, _, v4, v6 ) in PCS.items() ]
    nodes = { n for link in LINKS for n in link[ :2 ] }
    for name in [ n for n in NAMES if n in nodes ]:
        asn, lo4, lo6 = ROUTERS.get( name, ( None, None, None ) )
        mine = [ lo4, lo6 ] if asn else []
        for v4, v6, _ in segments( name ).values():
            # Without an address in LINKS: the address of homegw from
            # the delegated prefix
            mine += [ v4.split( '/' )[ 0 ], v6.split( '/' )[ 0 ] if v6 else
                      str( ip_network( PD )[ 1 ] ) ]
        if asn:
            fwd = [ lo4, lo6 ]
        else:
            gw = ( [ p for n, pre, p in ROUTES
                     if n == name and pre == '0.0.0.0/0' ] or
                   [ list( segments( name ).values() )[ 0 ][ 2 ] ] )[ 0 ]
            fwd = [ a for a in ( hop( gw, name, 4 ), hop( gw, name, 6 ) )
                    if ip_address( a ) not in ip_network( CGN[ 0 ] ) ]
        recs.append( ( NAMES[ name ], fwd, mine ) )
    for name, fwd, rev in recs:
        out.append( 'host-record=%s,%s' % ( name, ','.join( fwd ) ) )
        # A PTR record of ptr-record comes before the one of a host-record
        out += [ 'ptr-record=%s,%s' % ( ip_address( a ).reverse_pointer,
                                         name ) for a in rev ]
    return '\n'.join( out ) + '\n'


def dhcpdns( server ):
    """dnsmasq: DHCPv4, router advertisements with the prefix and the DNS
       server, and DNS for the names of NAMES"""
    put( server, '/etc', { 'dnsmasq-lab.conf': dnsConf() } )
    args = [ '--no-resolv', '--server=' + ROUTERS[ 'internet' ][ 1 ],
             '--local=/example/', '--domain=example', '--enable-ra',
             '--dhcp-leasefile=/tmp/leases',
             '--conf-file=/etc/dnsmasq-lab.conf' ]
    for i, ( switch, ( v4, _, _ ) ) in enumerate(
            segments( server.name ).items() ):
        intf = '%s-eth%d' % ( server.name, i )
        sub = ip_interface( v4 ).network
        gw = [ a for a, b, _, _ in LINKS if b == switch and a in ROUTERS ][ 0 ]
        args += [ '--interface=' + intf,
                  '--dhcp-range=set:%s,%s,%s,1h' % ( switch, sub[ 100 ],
                                                     sub[ 199 ] ),
                  '--dhcp-option=tag:%s,option:router,%s'
                  % ( switch, hop( server.name, gw, 4 ) ) ]
        # The routers give the route. dnsmasq gives the DNS server, its
        # router advertisements have the router lifetime 0. Both give the
        # prefix.
        args += [ '--dhcp-range=::,constructor:%s,ra-only' % intf,
                  '--ra-param=%s,10,0' % intf ]
        # A VM can drop a DHCP reply with a partial checksum: compute the
        # checksum in software, as vmnet.py does
        server.netCmd( 'ethtool -K %s tx off' % intf )
    # The DNS server in the router advertisements: the global address of
    # dnsmasq on the network, not its link-local address
    args.append( '--dhcp-option=option6:dns-server,[::]' )
    # The address of each home PC on its networks
    args += [ '--dhcp-host=%s,%s' % ( mac, v4 )
              for switch, mac, v4, _ in PCS.values()
              if switch in segments( server.name ) ]
    # dnsmasq is a service: it starts outside the control shell and stays
    # in the foreground, with its output in a log file. It ends with the
    # container. The lab waits at most 10 seconds for its start.
    log = '/var/log/dnsmasq.log'
    server.cmdDetached( 'exec dnsmasq --keep-in-foreground --log-facility=- '
                        '%s > %s 2>&1' % ( ' '.join( args ), log ) )
    try:
        server.pexec( [ 'sh', '-c', 'until grep -qs "started, version" %s; '
                        'do sleep 0.1; done' % log ], timeout=10 )
    except subprocess.TimeoutExpired:
        raise Exception( 'internetinabox: dnsmasq did not start:\n' +
                         server.cmd( 'cat ' + log ) ) from None


def virsh( *args, **kwargs ):
    "Run virsh on the system connection"
    return subprocess.call( [ 'virsh', '-c', 'qemu:///system' ] + list( args ),
                            **kwargs )


def removeNetwork( action, name ):
    "A network that already disappeared has nothing left to stop."
    cmd = [ 'virsh', '-c', 'qemu:///system' ]
    args = [ '--all' ] if action == 'net-undefine' else []
    if name in checked( cmd + [ 'net-list', '--name', *args ] ).splitlines():
        subprocess.check_call( cmd + [ action, name ], start_new_session=True )


def leave( signum, _frame ):
    "SIGTERM and SIGHUP: stop all, as Ctrl-C does"
    sys.exit( 'internetinabox: stopped by signal %d' % signum )


@contextmanager
def labLock():
    """The example shares device names and a Compose project across labs.
       The lock is a file that only root can open, as in lockLab()."""
    with open( '/proc/1/root/run/containernet-internetinabox.lock', 'w',
               opener=partial( os.open, mode=0o600 ) ) as lock:
        try:
            flock( lock, LOCK_EX | LOCK_NB )
        except BlockingIOError:
            sys.exit( 'internetinabox: another instance is running' )
        yield lock


def trackDevice( cleanup, name ):
    "The kernel may have removed the device and another may reuse its name."
    cleanup.callback( deleteLink, name, index=str( socket.if_nametoindex( name ) ) )


def plain( bridge, cleanup ):
    """A plain Linux bridge in place of a libvirt network, as libvirt makes
       it for a network without an address: no address and no IPv6 of the
       host on it. accept() adds its forwarding rules."""
    errFail( 'ip link add %s type bridge' % bridge )
    trackDevice( cleanup, bridge )
    errFail( 'sysctl -qw net.ipv6.conf.{0}.disable_ipv6=1 '
             'net.ipv6.conf.{0}.accept_ra=0 net.ipv6.conf.{0}.autoconf=0'
             .format( bridge ) )
    errFail( 'ip link set %s up' % bridge )


def main():
    "Make the three networks, start the Compose project, run the lab"
    parser = argparse.ArgumentParser(
        description='A fake internet for a lab. The guide is '
        'doc/internetinabox.md.' )
    parser.add_argument( '--libvirt', action='store_true',
                         help='make the three networks as libvirt networks, '
                         'so that VMs can attach to them. Without it, they '
                         'are plain Linux bridges.' )
    parser.add_argument( '--sealed', action='store_true',
                         help='run the lab as a closed network: no node '
                         'reaches the real internet or this machine. See '
                         'doc/internetinabox.md.' )
    args = parser.parse_args()
    setLogLevel( 'info' )
    ensureRoot()
    with labLock() as lock:
        run( args.libvirt, args.sealed, lock )


def run( libvirt, sealed, lock ):
    "Hold the example lock from the first check to the end of cleanup."
    mirrors()
    if libvirt and not shutil.which( 'virsh' ):
        sys.exit( 'internetinabox: --libvirt needs libvirt, virsh is '
                  'missing. See doc/internetinabox.md' )
    if libvirt:
        p = subprocess.run( [ 'virsh', '-c', 'qemu:///system', 'version' ],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            universal_newlines=True )
        if p.returncode:
            sys.exit( 'internetinabox: --libvirt needs a working libvirt, '
                      'virsh -c qemu:///system version failed: '
                      + p.stderr.strip() )
    if not shutil.which( 'docker' ):
        sys.exit( 'internetinabox: docker is missing. The example needs '
                  'Docker Compose, see doc/internetinabox.md' )
    if subprocess.call( [ 'docker', 'compose', 'version' ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL ):
        sys.exit( 'internetinabox: the command docker compose is missing. '
                  'The example needs Docker Compose, see '
                  'doc/internetinabox.md' )
    if sealed and not shutil.which( 'nft' ):
        sys.exit( 'internetinabox: --sealed needs nft. Install the package '
                  'nftables, see doc/internetinabox.md' )
    if not shutil.which( 'pivot_root' ):
        sys.exit( 'internetinabox: pivot_root is missing. The routers need '
                  'it. Install the package util-linux-extra, see '
                  'doc/internetinabox.md' )
    for sig in signal.SIGTERM, signal.SIGHUP:
        signal.signal( sig, leave )
    # By default, plain Linux bridges with the names of the libvirt
    # bridges take the place of the libvirt networks
    if libvirt:
        info( '*** --libvirt: the lab makes the libvirt networks %s\n'
              % ', '.join( name for name, _, _ in LIBVIRT ) )
    else:
        info( '*** The lab makes the plain Linux bridges %s. With --libvirt, '
              'it makes libvirt networks for VMs.\n'
              % ', '.join( bridge for _, bridge, _ in LIBVIRT ) )
    for name, bridge, _ in LIBVIRT:
        if libvirt and not virsh( 'net-info', name, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL ):
            sys.exit( 'internetinabox: the libvirt network %s exists. '
                      'Remove it with: virsh net-destroy %s; virsh '
                      'net-undefine %s' % ( name, name, name ) )
    if not subprocess.call( [ 'docker', 'network', 'inspect', APP ],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL ):
        sys.exit( 'internetinabox: the Docker network %s exists. Remove it '
                  'with: docker network rm %s%s' % (
                      APP, APP, '; ip link del ' + APPBRIDGE if os.path.exists(
                          '/sys/class/net/' + APPBRIDGE ) else '' ) )
    if errFail( [ 'docker', 'ps', '-aq', '--filter',
                  'label=com.docker.compose.project=' + PROJECT ] )[ 0 ].strip():
        sys.exit( 'internetinabox: the Compose project %s already exists' % PROJECT )
    # A SIGKILL of --sealed leaves the table: it would seal the bridges of
    # the next lab, also without --sealed
    if shutil.which( 'nft' ) and not subprocess.call(
            [ 'nft', 'list', 'table', 'bridge', SEAL ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL ):
        sys.exit( 'internetinabox: the table bridge %s of nftables exists. '
                  'Remove it with: nft delete table bridge %s'
                  % ( SEAL, SEAL ) )
    # Also with --libvirt: net-start fails on a bridge that exists. With
    # Podman, startCompose() makes the bridge of the Compose network.
    for bridge in [ b for _, b, _ in LIBVIRT ] + [ APPBRIDGE ]:
        if os.path.exists( '/sys/class/net/' + bridge ):
            sys.exit( 'internetinabox: the device %s exists. Remove it '
                      'with: ip link del %s' % ( bridge, bridge ) )
    cleanup = ExitStack()
    table = False
    try:
        if sealed:
            info( '*** --sealed: the lab has no path to the real internet\n' )
        for name, bridge, _ in LIBVIRT:
            with deferred():
                if not libvirt:
                    plain( bridge, cleanup )
                    continue
                xml = ( "<network ipv6='yes'><name>%s</name><bridge name='%s' "
                        "stp='on' delay='0'/></network>" % ( name, bridge ) )
                subprocess.run( [ 'virsh', '-c', 'qemu:///system', 'net-define',
                                  '/dev/stdin' ], input=xml, check=True,
                                universal_newlines=True, start_new_session=True )
                cleanup.callback( removeNetwork, 'net-undefine', name )
                if virsh( 'net-start', name, start_new_session=True ):
                    raise Exception( 'internetinabox: virsh net-start %s failed'
                                     % name )
                cleanup.callback( removeNetwork, 'net-destroy', name )
        # A stopped compose up can leave a container that compose down
        # does not see: compose up ends before a signal acts. Sealed, the
        # services start after the seal of their bridge.
        with deferred():
            startCompose( cleanup, sealed )
            if sealed:
                seal( [ b for _, b, _ in LIBVIRT ] + [ APPBRIDGE ] )
                table = True
                compose( 'start', start_new_session=True )
        net = build( [ bridge for _, bridge, _ in LIBVIRT ], APP,
                     sealed=sealed, lock=lock )
        cleanup.callback( stop, net )
        # The prompt misses a signal just before its wait for a key: end the wait each second
        signal.signal( signal.SIGALRM, lambda *_: None )
        # Python drops the handler as it ends: an alarm would then kill it
        cleanup.callback( signal.setitimer, signal.ITIMER_REAL, 0 )
        signal.setitimer( signal.ITIMER_REAL, 1, 1 )
        CLI( net )
    finally:
        # Keep the seal until the containers and bridges have stopped.
        with shielded():
            try:
                cleanup.close()
            finally:
                if table:
                    if 'table bridge ' + SEAL in checked( [ 'nft', 'list', 'tables' ] ).splitlines():
                        checked( [ 'nft', 'delete', 'table', 'bridge', SEAL ] )


if __name__ == '__main__':
    main()
