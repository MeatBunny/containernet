#!/usr/bin/env python3

"""
Test for internetinabox.py: three Linux bridges stand in for the libvirt
networks, network namespaces for the VMs on them. The IPv6 settings of
the host must be the same before, during and after the lab.
"""

import glob
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager
from ipaddress import ip_address, ip_interface, ip_network
from pathlib import Path
from unittest.mock import Mock, call, patch

import pexpect
import pytest
import docker
from mininet.examples import internetinabox as box
from mininet.examples.internetinabox import ( APP, CGN, CLASSE, CONSOLE,
                                             DELAYS, FIXED, LIBVIRT, NAMES,
                                             OPENWRT, PCS, PD, ROOTS, ROUTERS,
                                             SEAL, SIZE, SPEEDS,
                                             InetboxRouter, build, compose,
                                             hop, image, podman, seal,
                                             segments, stop )
from mininet.node import Docker
from mininet.vm import MicroVM, VM, writeFatDisk
from mininet.nodelib import LinuxRouter
from mininet.util import numCores, quietRun
from test_vmnet import DHCP, inVm, outside, sh, vm

SRC = os.path.join( os.path.dirname( os.path.abspath( __file__ ) ), '..' )
BRIDGES = ( 'cnsh-home0', 'cnsh-cloud0', 'cnsh-cgn0' )  # as LIBVIRT
VMS = ( 'cnsha', 'cnshb', 'cnshc' )  # the VM stand-ins on BRIDGES
WEB = ( '198.51.100.10', '2001:db8:9ec3:2:42:c6ff:fe33:640a' )
NAT64 = ip_network( '2001:db8:3380:64::/96' )
POOL = '192.52.193.0/24'  # the public pool of the CG-NAT
# The programs of the lab routers: FRR, and the services of some routers
FRRD = { 'watchfrr', 'zebra', 'mgmtd', 'staticd', 'bgpd', 'isisd' }
DAEMONS = FRRD | { 'tayga', 'unbound', 'kea-dhcp6', 'dhcpcd' }
requiresKVM = pytest.mark.skipif(
    os.uname().machine != 'x86_64' or not Path( '/dev/kvm' ).is_char_device() or
    not os.access( '/dev/kvm', os.R_OK | os.W_OK ),
    reason='OpenWrt microVM needs x86-64 with nested KVM' )

# DNS query of the type argv[3] (1 A, 28 AAAA, 12 PTR) for argv[2] at the
# server argv[1]. Prints the address or name of each answer of that type,
# NXDOMAIN for an unknown name, or the error. A short timeout leaves time
# for more tries in until().
DNS = r'''
import socket, struct, sys
server, name, qtype = sys.argv[ 1 ], sys.argv[ 2 ], int( sys.argv[ 3 ] )
s = socket.socket( socket.AF_INET6 if ':' in server else socket.AF_INET,
                   socket.SOCK_DGRAM )
s.settimeout( 3 )
q = b''.join( bytes( [ len( p ) ] ) + p.encode()
              for p in name.split( '.' ) ) + b'\0'
try:
    s.sendto( b'\x12\x34\1\0\0\1\0\0\0\0\0\0' + q +
              struct.pack( '>HH', qtype, 1 ), ( server, 53 ) )
    d = s.recv( 4096 )
except OSError as e:
    print( e )
    sys.exit()
if d[ 3 ] & 15 == 3:
    print( 'NXDOMAIN' )

def label( i ):
    out = []
    while d[ i ]:
        if d[ i ] >= 192:
            i = ( d[ i ] & 63 ) << 8 | d[ i + 1 ]
        else:
            out.append( d[ i + 1:i + 1 + d[ i ] ].decode() )
            i += d[ i ] + 1
    return '.'.join( out )

i = 12 + len( q ) + 4
for _ in range( struct.unpack( '>H', d[ 6:8 ] )[ 0 ] ):
    while d[ i ] and d[ i ] < 192:
        i += d[ i ] + 1
    i += 2 if d[ i ] else 1
    t, _c, _ttl, l = struct.unpack( '>HHIH', d[ i:i + 10 ] )
    if t == qtype == 12:
        print( label( i + 10 ) )
    elif t == qtype:
        print( socket.inet_ntop( socket.AF_INET6 if t == 28 else
                                 socket.AF_INET, d[ i + 10:i + 10 + l ] ) )
    i += 10 + l
'''

# Three TCP resets to port 80 of the IPv4 address argv[1], for a
# connection that nobody knows. conntrack marks them INVALID.
RST = r'''
import socket, struct, sys
dst = sys.argv[ 1 ]
u = socket.socket( socket.AF_INET, socket.SOCK_DGRAM )
u.connect( ( dst, 80 ) )
pseudo = ( socket.inet_aton( u.getsockname()[ 0 ] ) + socket.inet_aton( dst ) +
           struct.pack( '>HH', 6, 20 ) )
tcp = struct.pack( '>HHIIBBHHH', 40000, 80, 1, 0, 5 << 4, 4, 0, 0, 0 )
c = sum( struct.unpack( '>16H', pseudo + tcp ) )
c = ( c & 0xffff ) + ( c >> 16 )
c = ( c & 0xffff ) + ( c >> 16 )
tcp = tcp[ :16 ] + struct.pack( '>H', ~c & 0xffff ) + tcp[ 18: ]
r = socket.socket( socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP )
for _ in range( 3 ):
    r.sendto( tcp, ( dst, 0 ) )
'''

# A UDP server on port 9999: prints the source address of the first
# datagram, or nothing after 20 seconds
RECV = r'''
import socket
s = socket.socket( socket.AF_INET, socket.SOCK_DGRAM )
s.bind( ( '', 9999 ) )
s.settimeout( 20 )
print( s.recvfrom( 16 )[ 1 ][ 0 ] )
'''

# A UDP datagram to port 9999 of the IPv4 address argv[1]
SEND = r'''
import socket, sys
socket.socket( socket.AF_INET, socket.SOCK_DGRAM ).sendto(
    b'x', ( sys.argv[ 1 ], 9999 ) )
'''

# A TCP connection to port 80 of the address argv[1]. Prints open,
# timeout, or the error of the connection.
CONNECT = r'''
import socket, sys
try:
    socket.create_connection( ( sys.argv[ 1 ], 80 ), timeout=5 )
    print( 'open' )
except socket.timeout:
    print( 'timeout' )
except OSError as e:
    print( e.strerror )
'''

# A server on port 80 of each IPv6 address. It ends 30 seconds after the
# last connection.
LISTEN = r'''
import socket
s = socket.socket( socket.AF_INET6 )
s.setsockopt( socket.SOL_SOCKET, socket.SO_REUSEADDR, 1 )
s.bind( ( '::', 80 ) )
s.listen( 5 )
s.settimeout( 30 )
while True:
    s.accept()[ 0 ].close()
'''

# A TCP transfer of argv[3] seconds on port 5001. argv[1]: send or
# receive, argv[2]: the address to connect to, or listen. The receiver
# prints the rate in Mbit/s from its first to its last byte.
SPEED = r'''
import socket, sys, time
role, peer, secs = sys.argv[ 1 ], sys.argv[ 2 ], float( sys.argv[ 3 ] )
if peer == 'listen':
    srv = socket.create_server( ( '', 5001 ) )
    srv.settimeout( 20 )
    s = srv.accept()[ 0 ]
else:
    for _ in range( 20 ):
        try:
            s = socket.create_connection( ( peer, 5001 ), timeout=20 )
            break
        except OSError:
            time.sleep( 0.5 )
s.settimeout( 20 )
if role == 'send':
    end = time.time() + secs
    while time.time() < end:
        s.sendall( bytes( 65536 ) )
    s.close()
else:
    n, first = 0, None
    while True:
        d = s.recv( 65536 )
        if not d:
            break
        first, n = first or time.time(), n + len( d )
    print( '%.1f' % ( n * 8e-6 / ( time.time() - first ) ) )
'''

# The HTTP status of the URL argv[1], without a proxy, or the error. A
# short timeout leaves time for more tries in until().
GET = r'''
import sys, urllib.request
opener = urllib.request.build_opener( urllib.request.ProxyHandler( {} ) )
try:
    print( opener.open( sys.argv[ 1 ], timeout=3 ).status )
except OSError as e:
    print( e )
'''

# The HTTP status of the URL argv[1], also an error status, and whether
# the page has the password field of the login form of LuCI
LUCI = r'''
import sys, urllib.error, urllib.request
opener = urllib.request.build_opener( urllib.request.ProxyHandler( {} ) )
try:
    r = opener.open( sys.argv[ 1 ], timeout=10 )
except urllib.error.HTTPError as e:
    r = e
print( r.getcode(), 'luci_password' in r.read().decode( errors='replace' ) )
'''

# A UDP datagram to port 9999 of the IPv4 address argv[3] in an Ethernet
# frame to the MAC address argv[2], sent raw on the interface argv[1],
# whatever the routes say: what root in a node can send. The source is
# the address of the node toward argv[3].
FRAME = r'''
import socket, struct, sys
dev, mac, dst = sys.argv[ 1:4 ]
u = socket.socket( socket.AF_INET, socket.SOCK_DGRAM )
u.connect( ( dst, 9999 ) )
s = socket.socket( socket.AF_PACKET, socket.SOCK_RAW )
s.bind( ( dev, 0 ) )
udp = struct.pack( '>HHHH', 40000, 9999, 9, 0 ) + b'x'
ip = struct.pack( '>BBHHHBBH4s4s', 0x45, 0, 29, 0, 0, 64, 17, 0,
                  socket.inet_aton( u.getsockname()[ 0 ] ),
                  socket.inet_aton( dst ) )
c = sum( struct.unpack( '>10H', ip ) )
c = ( c & 0xffff ) + ( c >> 16 )
c = ( c & 0xffff ) + ( c >> 16 )
ip = ip[ :10 ] + struct.pack( '>H', ~c & 0xffff ) + ip[ 12: ]
s.send( bytes.fromhex( mac.replace( ':', '' ) ) + s.getsockname()[ 4 ] +
        b'\x08\x00' + ip + udp )
'''

# The router advertisements on the interface argv[1] for argv[2] seconds,
# after a router solicitation. Prints the link-local address of the
# sender with each prefix and each DNS server in them.
RA = r'''
import socket, sys, time
s = socket.socket( socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6 )
s.setsockopt( socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255 )
s.sendto( bytes( [ 133, 0, 0, 0, 0, 0, 0, 0 ] ),
          ( 'ff02::2', 0, 0, socket.if_nametoindex( sys.argv[ 1 ] ) ) )
s.settimeout( 1 )
end = time.time() + float( sys.argv[ 2 ] )
while time.time() < end:
    try:
        d, a = s.recvfrom( 4096 )
    except OSError:
        continue
    src, i = a[ 0 ].split( '%' )[ 0 ], 16
    while d[ 0 ] == 134 and i + 8 <= len( d ) and d[ i + 1 ]:
        t, n = d[ i ], d[ i + 1 ] * 8
        if t == 3:
            print( src, 'prefix', '%s/%d' % ( socket.inet_ntop(
                socket.AF_INET6, d[ i + 16:i + 32 ] ), d[ i + 2 ] ) )
        for k in range( i + 8, i + n, 16 ) if t == 25 else ():
            print( src, 'dns', socket.inet_ntop( socket.AF_INET6,
                                                 d[ k:k + 16 ] ) )
        i += n
'''


def until( check, seconds, want=None ):
    """Call check until it returns a true value, or want if given, or a
       value for which the function want is true, or the time is over.
       Return its last result."""
    end = time.time() + seconds
    while True:
        result = check()
        if callable( want ):
            done = want( result )
        else:
            done = result if want is None else result == want
        if done or time.time() > end:
            return result
        time.sleep( 1 )


def ping( ns, addr, ttl=None ):
    """The TTL of the reply to one ping from the stand-in ns, or None.
       With ttl, the ping leaves with this TTL: the address of the router
       that answers with "Time to live exceeded", or None."""
    out = subprocess.run( [ 'ip', 'netns', 'exec', ns, 'ping', '-n', '-c',
                            '1', '-W', '2', addr ] +
                          ( [ '-t', str( ttl ) ] if ttl else [] ),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True ).stdout
    if ttl:
        m = re.search( r'From ([\d.]+).* Time to live exceeded', out )
    else:
        m = re.search( r'ttl=(\d+)', out )
    return ( m.group( 1 ) if ttl else int( m.group( 1 ) ) ) if m else None


def rtt( ns, addr ):
    "The shortest round-trip time in ms of three pings from the stand-in ns"
    out = subprocess.run( [ 'ip', 'netns', 'exec', ns, 'ping', '-n', '-c', '3',
                            '-i', '0.2', addr ], stdout=subprocess.PIPE,
                          universal_newlines=True ).stdout
    m = re.search( r'= ([\d.]+)/', out )
    return float( m.group( 1 ) ) if m else None


def dns( name, qtype, ns=VMS[ 1 ], server='203.0.113.2' ):
    """The answers of the lab DNS server server to the stand-in ns, [] if
       none, or the error. qtype 12 takes an address in place of name."""
    if qtype == 12:
        name = ip_address( name ).reverse_pointer
    try:
        return inVm( ns, sys.executable, '-c', DNS, server, name,
                     str( qtype ) ).splitlines()
    except subprocess.CalledProcessError:
        return []


def service( name, cmd ):
    "Run cmd in the Compose service name, return its output"
    return inContainer( 'internetinabox-%s-1' % name, cmd )


def inContainer( name, cmd ):
    "Run cmd in the container name, return its output"
    return subprocess.run( [ 'docker', 'exec', name, 'sh', '-c', cmd ],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True ).stdout


def inNetns( name, *cmd ):
    """Run the command cmd of this machine in the network namespace of the
       container name, return its output"""
    pid = quietRun( 'docker inspect -f {{.State.Pid}} ' + name ).strip()
    return subprocess.run( [ 'nsenter', '-t', pid, '-n' ] + list( cmd ),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=60 ).stdout


def netns( name ):
    """The network namespace of name: a VM stand-in, a container, or the
       shell of a node of the script. Never the one of this machine."""
    if os.path.exists( '/run/netns/' + name ):
        return '/run/netns/' + name
    pid = quietRun( 'docker inspect -f {{.State.Pid}} ' + name ).strip()
    if not pid.isdigit():
        pid = quietRun( [ 'pgrep', '-o', '-f', 'mininet:%s$' % name ] ).strip()
    path = '/proc/%s/ns/net' % pid
    if os.stat( path ).st_ino == os.stat( '/proc/1/ns/net' ).st_ino:
        raise Exception( '%s is in the network namespace of this machine'
                         % name )
    return path


def inNs( name, *cmd ):
    "Run the command cmd of this machine in netns( name ), return its output"
    return subprocess.run( [ 'nsenter', '--net=' + netns( name ) ] +
                           list( cmd ), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True,
                           timeout=60 ).stdout


def pcPing( name, addr ):
    "The TTL of the reply to one ping from the home PC name, or None"
    m = re.search( r'ttl=(\d+)', inNetns( 'mn.' + name, 'ping', '-n', '-c',
                                          '1', '-W', '2', addr ) )
    return int( m.group( 1 ) ) if m else None


def server( switch ):
    """The address and network of the DHCP and DNS server of the network of
       switch: OpenWrt in homegw in its home, else dhcpdns"""
    node = 'homegw' if switch in segments( 'homegw' ) else 'dhcpdns'
    return ip_interface( segments( node )[ switch ][ 0 ] )


def first64( prefix ):
    "The first /64 of prefix"
    return next( ip_network( prefix ).subnets( new_prefix=64 ) )


def addrs6( out, prefix ):
    "The global IPv6 addresses in the output of ip -6 address in prefix"
    return [ a for a in re.findall( r'inet6 ([0-9a-f:]+)/64 scope global',
                                    out )
             if ip_address( a ) in ip_network( prefix ) ]


def inWeb( cmd ):
    "Run cmd of this machine in the network namespace of the service web"
    pid = quietRun( 'docker inspect -f {{.State.Pid}} internetinabox-web-1' )
    return quietRun( 'nsenter -t %s -n %s' % ( pid.strip(), cmd ) )


def counted( out, source ):
    "Has the rule for source in iptables -v -x -n -L output out a packet?"
    return re.search( r'(?m)^\s*[1-9]\d*\s+\d+\s.*%s(/\d+)?\s'
                      % re.escape( source ), out )


def nat64( addr ):
    "The NAT64 address of the IPv4 address addr"
    return str( NAT64[ int( ip_address( addr ) ) ] )


@contextmanager
def listening():
    """A UDP socket on port 9999 of this machine, with the reverse path
       filter off: the worst case, this machine takes a packet also on a
       device without an address. A running firewalld, as on Rocky Linux,
       opens the port for the time of the block. udev gives a new device
       the rp_filter of sysctl.d: make the devices before the block."""
    sh( 'udevadm settle' )
    rpf = { f: open( f ).read() for f in glob.glob(
        '/proc/sys/net/ipv4/conf/*/rp_filter' ) }
    firewalld = not subprocess.call( 'firewall-cmd --state', shell=True,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL )
    listener = socket.socket( socket.AF_INET, socket.SOCK_DGRAM )
    try:
        if firewalld:
            sh( 'firewall-cmd -q --add-port=9999/udp' )
        listener.bind( ( '', 9999 ) )
        for f in rpf:
            with open( f, 'w' ) as out:
                out.write( '0' )
        yield listener
    finally:
        for f, value in rpf.items():
            if os.path.exists( f ):
                with open( f, 'w' ) as out:
                    out.write( value )
        listener.close()
        if firewalld:
            sh( 'firewall-cmd -q --remove-port=9999/udp' )


# A virsh stand-in: a file in nets/ with the bridge for each defined network.
# A network is active while its bridge exists. "log" has the calls.
VIRSH = r'''#!/bin/sh
shift 2
cd "${0%/*}/nets" || exit
if [ "$1" = net-define ]; then
    name=$(sed "s/.*<name>\(.*\)<.name><bridge name='\([^']*\)'.*/\1 \2/")
    echo "${name#* }" > "${name% *}"
    set -- "$1" "${name% *}"
fi
echo "$*" >> ../log
case $1 in
version | net-define) ;;
net-info) [ -e "$2" ] ;;
net-start) read -r bridge < "$2" &&
    ip link add "$bridge" type bridge stp_state 1 &&
    sysctl -qw "net.ipv6.conf.$bridge.disable_ipv6=1" &&
    ip link set "$bridge" up ;;
net-destroy) read -r bridge < "$2" && ip link del "$bridge" ;;
net-undefine) rm "$2" ;;
net-list) for net in $(ls); do
        read -r bridge < "$net"
        if [ "$3" = --all ] || [ -e "/sys/class/net/$bridge" ]; then echo "$net"; fi
    done ;;
*) exit 1 ;;
esac
'''


def routerState():
    """The processes of DAEMONS outside the mount namespace of this machine,
       as ( pid, name ), and the processes that see a mount of the unpacked
       router image"""
    init = os.readlink( '/proc/1/ns/mnt' )
    procs, mounts = [], []
    for pid in filter( str.isdigit, os.listdir( '/proc' ) ):
        try:
            with open( '/proc/%s/comm' % pid ) as f:
                comm = f.read().strip()
            if comm in DAEMONS and os.readlink(
                    '/proc/%s/ns/mnt' % pid ) != init:
                procs.append( ( pid, comm ) )
            with open( '/proc/%s/mountinfo' % pid ) as f:
                if ROOTS in f.read():
                    mounts.append( pid )
        except OSError:
            pass  # the process ended
    return procs, mounts


def hostState():
    """The settings of the host: IPv6 forwarding and accept_ra of each
       interface, net.ipv4.ip_forward, the IPv6 routes and global
       addresses without their lifetimes, iptables-save and ip6tables-save
       without counters, the links, the containers, the OVS bridges"""
    state = {}
    for path in sorted( glob.glob( '/proc/sys/net/ipv6/conf/*/forwarding' ) +
                        glob.glob( '/proc/sys/net/ipv6/conf/*/accept_ra' ) +
                        [ '/proc/sys/net/ipv4/ip_forward' ] ):
        with open( path ) as f:
            state[ path ] = f.read().strip()
    links = sorted( re.findall( r'^\d+: ([^:@]+)', quietRun( 'ip -o link' ),
                                re.M ) )
    # The routes get a lost carrier up to 1 s late, or when the link is queried
    for link in links:
        quietRun( 'ip link show dev ' + link )
    # A route or address from a router advertisement counts down
    lifetimes = r' expires \d+sec| +(valid|preferred)_lft \S+'
    for key, cmd in ( ( 'default routes', 'ip -6 route show default' ),
                      ( 'routes', 'ip -6 route' ),
                      ( 'addresses', 'ip -6 -o address show scope global' ) ):
        state[ key ] = re.sub( lifetimes, '', quietRun( cmd ) )
    # A table without a rule and with the policy ACCEPT changes no packet.
    # Docker leaves an empty table raw when the containers of a network end.
    for cmd in 'iptables-save', 'ip6tables-save':
        state[ cmd ] = re.sub( r'^\*\w+\n(:[A-Z]+ ACCEPT *\n)*COMMIT\n', '',
                               re.sub( r'^#.*\n|\[\d+:\d+\]', '',
                                       quietRun( cmd, shell=True ),
                                       flags=re.M ), flags=re.M )
    state[ 'links' ] = links
    state[ 'containers' ] = sorted( quietRun(
        'docker ps -a --format {{.Names}}' ).split() )
    state[ 'OVS bridges' ] = quietRun( 'ovs-vsctl list-br' )
    return state


def settledState():
    """hostState() with the images, and with the link-local route that docker0
       gets with its first container since the boot, as vps1 or an image build"""
    image( SRC )
    subprocess.check_call( [ 'docker', 'run', '--rm', '--network', 'bridge',
                             '--entrypoint', 'sleep', box.FRR, '1' ] )
    return hostState()


def testStopBeforePCs():
    "A failed build before the PC links exist owns no such devices."
    net = Mock( boxCleanup=ExitStack() )
    net.values.return_value = []
    link = next( iter( PCS ) ) + '-br'
    sh( 'ip link add %s type dummy' % link )
    try:
        index = socket.if_nametoindex( link )
        stop( net )
        assert socket.if_nametoindex( link ) == index
    finally:
        subprocess.call( [ 'ip', 'link', 'del', link ], stderr=subprocess.DEVNULL )
    net.stop.assert_called_once()


def testBridgeCleanup():
    "A failed bridge setup releases its own device and leaves a replacement alone."
    bridge = BRIDGES[ 0 ]
    try:
        with pytest.raises( RuntimeError ), ExitStack() as cleanup:
            box.plain( bridge, cleanup )
            raise RuntimeError( 'interrupted' )
        assert not os.path.exists( '/sys/class/net/' + bridge )
        with ExitStack() as cleanup:
            box.plain( bridge, cleanup )
            sh( 'ip link del ' + bridge )
            sh( 'ip link add %s type dummy' % bridge )
            index = socket.if_nametoindex( bridge )
        assert socket.if_nametoindex( bridge ) == index
    finally:
        subprocess.call( [ 'ip', 'link', 'del', bridge ], stderr=subprocess.DEVNULL )


def testLostCarrier():
    """hostState() shows a lost carrier at once. The kernel tells the routes
       up to one second later, as after the last container on docker0."""
    link = BRIDGES[ 0 ]
    sh( 'ip link add %s type dummy' % link )
    try:
        sh( 'ip link set %s up' % link )
        for carrier in 'off', 'on', 'off':
            sh( 'ip link set %s carrier %s' % ( link, carrier ) )
        assert [ 'linkdown' in route for route in hostState()[ 'routes' ].split( '\n' )
                 if link in route ] == [ True ]
    finally:
        sh( 'ip link del ' + link )


def testSignals():
    "deferred() holds a signal until the end of its block, shielded() ignores it"
    got = []
    old = signal.signal( signal.SIGTERM, lambda s, _: got.append( s ) )
    try:
        with box.deferred():
            os.kill( os.getpid(), signal.SIGTERM )
            assert not got
        assert got == [ signal.SIGTERM ]
        with box.shielded():
            os.kill( os.getpid(), signal.SIGTERM )
        assert got == [ signal.SIGTERM ]
    finally:
        signal.signal( signal.SIGTERM, old )


def testSignalAtPrompt( tmp_path ):
    """SIGTERM between the prompt and the wait for a key ends the example.
       A thread raises it: that also only marks it for Python and interrupts
       no wait of the main thread."""
    go = tmp_path / 'go'
    os.mkfifo( go )
    code = '''
import signal, threading
from mininet.examples import internetinabox as box
def term():
    open( %r ).close()
    signal.raise_signal( signal.SIGTERM )
threading.Thread( target=term, daemon=True ).start()
box.plain = box.startCompose = box.stop = lambda *args: None
box.build = lambda *args, **kwargs: {}
box.run( False, False, None )
''' % str( go )
    p = pexpect.spawn( sys.executable, [ '-c', code ], encoding='utf-8',
                       timeout=30 )
    try:
        p.expect( 'containernet>' )
        go.write_text( '' )
        p.expect( 'internetinabox: stopped by signal 15' )
    finally:
        p.close( force=True )


def testExitStatus():
    """The status is 0 after exit, also when the end of Python takes long.
       Python deletes slow after it has dropped its signal handlers."""
    code = '''
import time
from mininet.examples import internetinabox as box
class Slow:
    def __del__( self, sleep=time.sleep ):
        sleep( 2 )
slow = Slow()
box.plain = box.startCompose = box.stop = lambda *args: None
box.build = lambda *args, **kwargs: {}
box.run( False, False, None )
'''
    p = subprocess.run( [ sys.executable, '-c', code ], input='exit\n',
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=30 )
    assert p.returncode == 0, p.stdout


@pytest.mark.parametrize( 'program', [ 'ip', 'iptables', 'virsh' ] )
def testTeardownErrors( tmp_path, monkeypatch, program ):
    "Each cleanup step reports its failure, and unaccept() goes on after one"
    bridge = BRIDGES[ 0 ]
    rule = [ 'FORWARD', '-i', bridge, '-m', 'comment', '--comment',
             'internetinabox', '-j', 'ACCEPT' ]
    try:
        remove = ExitStack()
        if program == 'ip':
            box.plain( bridge, remove )
        elif program == 'virsh':
            remove.callback( box.removeNetwork, 'net-destroy', LIBVIRT[ 0 ][ 0 ] )
        else:
            for ipt in 'iptables', 'ip6tables':
                subprocess.check_call( [ ipt, '-I', *rule ] )
            remove.callback( box.unaccept )
        tool = tmp_path / program
        tool.write_text( '#!/bin/sh\necho refused >&2\nexit 17\n' )
        tool.chmod( 0o755 )
        with monkeypatch.context() as env:
            env.setenv( 'PATH', str( tmp_path ) + ':' + os.environ[ 'PATH' ] )
            with pytest.raises( RuntimeError, match='refused' ):
                remove.close()
        assert 'internetinabox' not in subprocess.check_output( [ 'ip6tables-save' ], text=True )
    finally:
        for cmd in ( [ 'ip', 'link', 'del', bridge ], [ 'iptables', '-D', *rule ],
                     [ 'ip6tables', '-D', *rule ] ):
            subprocess.call( cmd, stderr=subprocess.DEVNULL )


def testLeaseProbeFailure():
    pc, gateway = Mock(), Mock()
    pc.pexec.return_value = ( '', 'container stopped', 1 )
    pc.cmd.return_value = ''
    with pytest.raises( RuntimeError, match='container stopped' ):
        box.waitForLease( pc, gateway )
    gateway._showGuest.assert_not_called()
    pc.pexec.side_effect = subprocess.TimeoutExpired( 'probe', 60 )
    pc.cmd.return_value = 'no lease'
    gateway.cmd.side_effect = [ 'no dnsmasq', TimeoutError( 'no agent' ), ValueError( 'broken answer' ) ]
    for state in 'no dnsmasq', 'no agent', 'broken answer':
        with pytest.raises( RuntimeError, match='(?s)no lease.*' + state ):
            box.waitForLease( pc, gateway )
    assert gateway._showGuest.call_count == 3
    # The gateway is already gone.
    gateway = Mock( cgroupPath=None, process=None )
    gateway._showGuest = lambda: VM._showGuest( gateway )
    with pytest.raises( RuntimeError, match='(?s)its lease.*no lease.*OpenWrt: TypeError' ):
        box.waitForLease( pc, gateway )


def testDockerMarker( tmp_path ):
    root, disk = tmp_path / 'root', tmp_path / 'root.img'
    ( root / 'etc' ).mkdir( parents=True )
    ( root / '.dockerenv' ).touch()
    subprocess.check_call( [ '/usr/sbin/mke2fs', '-q', '-t', 'ext4', '-F',
                             '-d', root, disk, '8M' ] )
    # debugfs can exit successfully without removing the file.
    with patch.object( subprocess, 'check_call', return_value=0 ):
        with pytest.raises( RuntimeError, match='dockerenv' ):
            box.removeDockerMarker( disk )
    box.removeDockerMarker( disk )


def testKernelDownload( tmp_path ):
    "A failed download gets two more tries, then its error ends the start."
    tries = [ http.client.IncompleteRead( b'ker' ), ConnectionResetError( 'reset' ), io.BytesIO( b'kernel' ) ]
    with ( patch.object( box, 'ROOTS', tmp_path ),
           patch.object( box, 'KERNEL_SHA256', hashlib.sha256( b'kernel' ).hexdigest() ),
           patch.object( box, 'podman', return_value=True ),
           patch.object( subprocess, 'check_call' ),
           patch.object( time, 'sleep' ) as sleep ):
        with patch.object( box, 'urlopen', side_effect=lambda *_, **__: io.BytesIO( b'ker' ) ):
            with pytest.raises( ValueError, match='checksum mismatch' ):
                box.openwrt( SRC )
        assert sleep.mock_calls == [ call( 10 ), call( 30 ) ]
        with patch.object( box, 'urlopen', side_effect=tries ):
            assert box.openwrt( SRC )[ 'kernel' ].read_bytes() == b'kernel'
        assert sleep.call_count == 4


@pytest.mark.slow
@requiresKVM
def testOpenwrtSeeds( tmp_path ):
    "Three private overlays share a base. Only the two valid seeds should apply."
    Path( ROOTS ).mkdir( mode=0o700, exist_ok=True )
    base = box.openwrt( SRC )

    def checksum():
        with base[ 'image' ].open( 'rb' ) as disk:
            return hashlib.file_digest( disk, 'sha256' ).digest()

    before = checksum()
    net = box.Containernet( controller=None )
    try:
        for name in ( 'east', 'west', 'invalid' ):
            files = box.openwrtSeed()
            files[ 'settings' ] = ( b'bad-setting\n' if name == 'invalid' else
                                    files[ 'settings' ].replace( b'homegw', name.encode() ) )
            seed = tmp_path / ( name + '.img' )
            writeFatDisk( seed, files )
            net.addMicroVM( name, **base, seed=seed, memory=80, ip=None,
                            cmdline='console=ttyS0,115200 earlyprintk=ttyS0,115200 '
                                    'root=/dev/vda rootwait rw' )
        net.start()
        for name in ( 'east', 'west' ):
            box.checkOpenwrtSeed( net[ name ] )
            assert net[ name ].cmd( 'uci get system.@system[0].hostname' ).strip() == name
        with pytest.raises( RuntimeError, match='failed to apply the seed' ):
            box.checkOpenwrtSeed( net[ 'invalid' ] )
    finally:
        net.stop()
    assert checksum() == before


class testInternetinabox( unittest.TestCase ):

    net = None
    cli = None
    project = None
    maxDiff = None

    def setUp( self ):
        self.tearDown()

    def standIns( self ):
        "Save the settings of the host, make the stand-ins, start Compose"
        self.before = settledState()
        for br in BRIDGES:
            # A libvirt network without an address: a bridge with these
            # sysctls and firewall rules. A rule goes only into a filter
            # table that exists: a new table would stay after the test.
            sh( 'ip link add %s type bridge' % br )
            sh( 'sysctl -qw net.ipv6.conf.%s.disable_ipv6=1 '
                'net.ipv6.conf.%s.accept_ra=0 net.ipv6.conf.%s.autoconf=0'
                % ( br, br, br ) )
            sh( 'ip link set %s up' % br )
            for ipt in 'iptables', 'ip6tables':
                if '*filter' in self.before[ ipt + '-save' ]:
                    sh( '%s -I FORWARD -i %s -o %s -j ACCEPT'
                        % ( ipt, br, br ) )
        for name, br in zip( VMS, BRIDGES ):
            vm( name )
            sh( 'ip link set %s master %s' % ( name, br ) )
        self.project = ExitStack()
        box.startCompose( self.project, src=SRC )

    def tearDown( self ):
        if self.net:
            stop( self.net )
            self.net = None
        if self.cli:
            # SIGTERM stops the lab, as exit does
            if self.cli.isalive():
                self.cli.kill( signal.SIGTERM )
                self.cli.expect( pexpect.EOF, timeout=300 )
            self.cli.close()
            self.cli = None
        if self.project:
            self.project.close()
            self.project = None
        else:
            compose( 'down', '-t', '1', src=SRC, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL )
        for name in VMS:
            subprocess.call( 'ip netns del %s; ip link del %s' % ( name, name ),
                             shell=True, stderr=subprocess.DEVNULL )
        for br in BRIDGES:
            for ipt in 'iptables', 'ip6tables':
                rule = 'FORWARD -i %s -o %s -j ACCEPT' % ( br, br )
                if '-A ' + rule in quietRun( ipt + '-save', shell=True ):
                    sh( '%s -D %s' % ( ipt, rule ) )
            subprocess.call( 'ip link del ' + br, shell=True,
                             stderr=subprocess.DEVNULL )
        subprocess.call( 'nft delete table bridge ' + SEAL, shell=True,
                         stderr=subprocess.DEVNULL )

    def assertHost( self, keys ):
        "The values of keys in hostState() are as before the test"
        now = hostState()
        self.assertEqual( { k: now.get( k ) for k in keys },
                          { k: self.before[ k ] for k in keys } )

    def lab( self ):
        "Start the lab, wait for BGP and IS-IS, return the stand-in addresses"
        self.standIns()
        start = time.time()
        net = self.net = build( BRIDGES, APP, src=SRC )
        print( 'build(): %.0f s' % ( time.time() - start ) )
        start = time.time()

        def routing():
            up = adj = 0
            for name, ( asn, _, _ ) in ROUTERS.items():
                if not asn:
                    continue
                try:
                    peers = json.loads( net[ name ].cmd(
                        "vtysh -c 'show bgp summary json'" ) ).values()
                except ValueError:
                    peers = []
                up += sum( p.get( 'state' ) == 'Established' for af in peers
                           for p in af.get( 'peers', {} ).values() )
                adj += len( re.findall( r'\bUp\b', net[ name ].cmd(
                    "vtysh -c 'show isis neighbor'" ) ) )
            return ( up, adj )

        # Without lsp-gen-interval 1, each iBGP session waits about 30 s
        result = until( lambda: routing() == ( 244, 94 ), 15 )
        print( 'BGP sessions and IS-IS adjacencies: %s after %.0f s'
               % ( routing(), time.time() - start ) )
        self.assertTrue( result )
        # IPv6 of the host as before. The exit link is the one lab link on
        # the host: it has its address and takes no router advertisement.
        self.assertHost( [ k for k in self.before
                           if k.startswith( '/proc/sys/net/ipv6/' ) ] +
                         [ 'default routes' ] )
        with open( '/proc/sys/net/ipv6/conf/uplinknat-eth0/accept_ra' ) as f:
            self.assertEqual( f.read().strip(), '0' )
        self.assertIn( 'inet6 2001:db8:3380:3::1/64', quietRun(
            'ip -6 address show dev uplinknat-eth0' ) )
        # AS 64500 numbers its routers and links from 192.0.2.0/24
        with self.subTest( 'AS 64500 on 192.0.2.0/24' ):
            self.assertIn( 'inet 192.0.2.73/30 ', quietRun(
                'ip -4 address show dev uplinknat-eth0' ) )
            for name, mine in ( ( 'internet', ( 1, 66, 70, 74 ) ),
                                ( 'ineta', ( 2, 65 ) ),
                                ( 'inetb', ( 3, 69 ) ) ):
                out = net[ name ].netCmd( 'ip -4 -o address' )
                self.assertEqual( { a for a in re.findall(
                    r'inet ([\d.]+)/', out )
                    if ip_address( a ) in ip_network( '192.0.2.0/24' ) },
                                  { '192.0.2.%d' % i for i in mine } )
        # The first home gets DHCP and DNS from OpenWrt, its prefix by
        # DHCPv6 prefix delegation
        found = {}
        for ns, switch, prefix in ( ( VMS[ 0 ], 's1', first64( PD ) ),
                                    ( VMS[ 1 ], 's4', '2001:db8:9ec3:1::/64' ),
                                    ( VMS[ 2 ], 's6', first64( FIXED ) ) ):
            srv = server( switch )
            sub = srv.network
            ip, router, dnsserver = inVm( ns, sys.executable, '-c', DHCP,
                                          ns + 'p' ).split()
            print( ns, 'DHCP:', ip, router, dnsserver )
            self.assertTrue( sub[ 100 ] <= ip_address( ip ) <= sub[ 199 ] )
            self.assertEqual( ( router, dnsserver ),
                              ( str( sub[ 1 ] ), str( srv.ip ) ) )
            sh( 'ip -n %s address add %s/24 dev %sp' % ( ns, ip, ns ) )
            sh( 'ip -n %s route add default via %s' % ( ns, router ) )
            slaac = until( lambda: 'default via fe80' in inVm(
                ns, 'ip', '-6', 'route' ) and addrs6( inVm(
                    ns, 'ip', '-6', 'address' ), prefix ), 20 )
            print( ns, 'SLAAC:', slaac )
            self.assertEqual( len( slaac or [] ), 1 )
            found[ ns ] = ( ip, slaac[ 0 ] )
        return found

    @pytest.mark.slow
    @requiresKVM
    def testLab( self ):
        "The lab with all its parts, then the host as before"
        found = self.lab()
        net = self.net
        home, pub, cgn = ( found[ ns ] for ns in VMS )
        # 36 routers in five autonomous systems. lab() counted their BGP
        # sessions and IS-IS adjacencies.
        self.assertEqual( len( ROUTERS ), 36 )
        self.assertEqual( len( { a for a, _, _ in ROUTERS.values() if a } ),
                          5 )
        self.routers()
        # The home PCs hang on the bridges of their home networks, next to
        # the stand-ins there: each reaches its stand-in without a router
        with self.subTest( 'the home PCs next to the stand-ins' ):
            for name, br, ns, addrs in (
                    ( 'homepc', BRIDGES[ 0 ], VMS[ 0 ], home ),
                    ( 'cgnhomepc', BRIDGES[ 2 ], VMS[ 2 ], cgn ) ):
                v4, v6 = PCS[ name ][ 2: ]
                self.assertIn( name + '-br',
                               os.listdir( '/sys/class/net/%s/brif' % br ) )
                for addr in v4, v6:
                    self.assertEqual( until( lambda: ping( ns, addr ), 30 ),
                                      64, addr )
                for addr in addrs:
                    self.assertEqual( pcPing( name, addr ), 64, addr )
        # dnsmasq runs outside the control shell of dhcpdns and logs to a
        # file, with its offers to the stand-ins on its two networks
        with self.subTest( 'dnsmasq started by cmdDetached()' ):
            self.assertEqual( set( re.findall(
                r'DHCPOFFER\((dhcpdns-eth\d)\)', net[ 'dhcpdns' ].cmd(
                    'cat /var/log/dnsmasq.log' ) ) ),
                { 'dhcpdns-eth%d' % i for i in range( 2 ) } )
        # Lab names only: ntpd of homegw asks for the NTP pool at any time
        for zone in '|04|arpa|00|', '|07|example|00|':
            net[ 'dhcpdns' ].netCmd(
                "iptables -A OUTPUT -d %s -p udp --dport 53 -m string --algo "
                "bm --hex-string '%s'" % ( ROUTERS[ 'internet' ][ 1 ], zone ) )
        # DNS of the lab: a name of each organisation with its IPv4 and
        # IPv6 address, and the reverse lookup of these addresses and of
        # link addresses of the node. web has the name of the Compose
        # project, its addresses the names of the hosting provider. The
        # old names <node>.example are gone.
        for name, v4, v6, links in (
                ( 'edge1.homeisp.example', '198.18.64.1',
                  '2001:db8:4cbd:ff::1', ( '198.18.65.1',
                                           '2001:db8:4cbd:3::1' ) ),
                ( 'home1.cust.homeisp.example', '198.18.65.2',
                  '2001:db8:4cbd:3::2', ( '192.168.148.1',
                                          '2001:db8:4cbd:200::1' ) ),
                ( 'peer.westcarrier.example', '198.18.80.2',
                  '2001:db8:e102:ff::2', ( '198.18.81.37',
                                           '2001:db8:e102:a::1' ) ),
                ( 'peer.eastcarrier.example', '198.18.96.1',
                  '2001:db8:b964:ff::1', ( '198.18.81.38',
                                           '2001:db8:e102:a::2' ) ),
                ( 'gw-servers.bigcloud.example', '240.0.0.4',
                  '2001:db8:9ec3:ff::4', ( '203.0.113.1', '240.0.1.13',
                                           '2001:db8:9ec3:1::1' ) ),
                ( 'ns.bigcloud.example', '203.0.113.2', '2001:db8:9ec3:1::2',
                  ( '192.168.217.2', '2001:db8:4cbd:100::2' ) ),
                ( 'pc.home1.cust.homeisp.example', PCS[ 'homepc' ][ 2 ],
                  PCS[ 'homepc' ][ 3 ], () ),
                ( 'pc.home2.cust.homeisp.example', PCS[ 'cgnhomepc' ][ 2 ],
                  PCS[ 'cgnhomepc' ][ 3 ], () ),
                ( 'vps1.bigcloud.example', '203.0.113.10',
                  '2001:db8:9ec3:1::10', () ),
                ( 'core.restofworld.example', '192.0.2.1',
                  '2001:db8:3380:ff::1', ( '192.0.2.66',
                                           '2001:db8:3380:1::2' ) ) ):
            for qtype, addr in ( 1, v4 ), ( 28, v6 ):
                self.assertEqual( until( lambda: dns( name, qtype ), 10,
                                         [ addr ] ), [ addr ] )
            for addr in ( v4, v6 ) + links:
                self.assertEqual( dns( addr, 12 ), [ name ], addr )
        for qtype, addr in ( 1, WEB[ 0 ] ), ( 28, WEB[ 1 ] ):
            self.assertEqual( dns( 'www.smallshop.example', qtype ),
                              [ addr ] )
        for addr, name in (
                ( WEB[ 0 ], 'host-198-51-100-10.bigcloud.example' ),
                ( WEB[ 1 ], 'host-2001-db8-9ec3-2-42-c6ff-fe33-640a'
                  '.bigcloud.example' ) ):
            self.assertEqual( dns( addr, 12 ), [ name ] )
            self.assertEqual( dns( name, 28 if ':' in addr else 1 ),
                              [ addr ] )
        # The home gateway behind the CG-NAT: no A record for its shared
        # address, the reverse lookup of each address gives its name
        self.assertEqual( dns( 'home2.cust.homeisp.example', 28 ),
                          [ '2001:db8:4cbd:6::2' ] )
        self.assertEqual( dns( 'home2.cust.homeisp.example', 1 ), [] )
        for addr in ( '100.72.13.218', '192.168.217.1', '2001:db8:4cbd:6::2',
                      '2001:db8:4cbd:100::1' ):
            self.assertEqual( dns( addr, 12 ),
                              [ 'home2.cust.homeisp.example' ], addr )
        for name in 'web.example', 't1apeer.example', 'dhcpdns.example':
            self.assertEqual( dns( name, 1 ), [ 'NXDOMAIN' ] )
        # dnsmasq answers each name and reverse lookup of the lab itself,
        # also of an address without a name: it asks unbound for none
        self.assertEqual( dns( '192.52.193.1', 12 ), [ 'NXDOMAIN' ] )
        self.assertEqual( dns( '240.0.255.1', 12 ), [ 'NXDOMAIN' ] )
        self.assertEqual( dns( '192.0.2.200', 12 ), [ 'NXDOMAIN' ] )
        self.assertEqual( dns( '2001:db8:3380:64::1', 12 ), [ 'NXDOMAIN' ] )
        self.assertFalse( counted( net[ 'dhcpdns' ].netCmd(
            'iptables -v -x -n -L OUTPUT' ), ROUTERS[ 'internet' ][ 1 ] ) )
        # 16 routers from home to cnet-cloud. The NAT of homegw: the cloud
        # stand-in sees the address of homegw at its provider, and the home
        # network has no route from the outside. IPv6 is routed: the cloud
        # stand-in sees the address of the home stand-in.
        ipt = 'ip netns exec %s iptables ' % VMS[ 1 ]
        sh( ipt + '-A INPUT -s 198.18.65.2 -p icmp --icmp-type '
            'echo-request' )
        sh( 'ip netns exec %s ip6tables -A INPUT -s %s -p ipv6-icmp '
            '--icmpv6-type echo-request' % ( VMS[ 1 ], home[ 1 ] ) )
        for v in 0, 1:
            self.assertEqual( until( lambda: ping( VMS[ 0 ], pub[ v ] ), 10 ),
                              48 )
            self.assertEqual( until( lambda: ping( VMS[ 1 ], home[ 1 ] ),
                                     10 ), 48 )
        self.assertTrue( counted( quietRun( ipt + '-v -x -n -L INPUT' ),
                                  '198.18.65.2' ) )
        self.assertTrue( counted( quietRun(
            'ip netns exec %s ip6tables -v -x -n -L INPUT' % VMS[ 1 ] ),
            home[ 1 ] ) )
        self.assertIsNone( ping( VMS[ 1 ], home[ 0 ] ) )
        self.lines( pub )
        self.cloud( pub )
        # A reset that conntrack marks INVALID passes no NAT rule: homegw
        # and internet drop it, so that it does not leave with the address
        # that the NAT hides. The cloud stand-in and the exit of internet
        # count such packets.
        inet = net[ 'internet' ]
        sh( ipt + '-A INPUT -s 192.168.148.0/24' )
        inet.netCmd( 'iptables -t mangle -A POSTROUTING -o internet-eth2 -p '
                     'tcp --tcp-flags RST RST' )
        inVm( VMS[ 0 ], sys.executable, '-c', RST, pub[ 0 ] )
        inVm( VMS[ 1 ], sys.executable, '-c', RST,
              hop( 'internet', 'uplinknat', 4 ) )
        time.sleep( 2 )
        with self.subTest( 'INVALID from homegw' ):
            self.assertNotRegex(
                quietRun( ipt + '-v -x -n -L INPUT' ),
                r'(?m)^\s*[1-9]\d*\s+\d+\s.*192\.168\.148\.0/' )
        with self.subTest( 'INVALID from internet' ):
            self.assertNotRegex( inet.netCmd(
                'iptables -t mangle -v -x -n -L POSTROUTING' ),
                r'(?m)^\s*[1-9]\d*\s+\d+\s.*internet-eth2' )
        # The Compose network: IPv4 only for Docker, IPv6 from appgw
        self.assertIs( docker.from_env().networks.get( APP ).attrs[
            'EnableIPv6' ], False )
        with open( '/proc/sys/net/ipv6/conf/cnet-inetbox0/accept_ra' ) as f:
            self.assertEqual( f.read().strip(), '0' )
        self.assertEqual( quietRun( 'ip -6 address show dev cnet-inetbox0 '
                                    'scope global' ), '' )

        def web():
            "The IPv6 addresses of web if it has its route from appgw"
            return ( 'proto ra' in service( 'web', 'ip -6 route show default' )
                     and addrs6( service( 'web', 'ip -6 address' ),
                                 '2001:db8::/32' ) )

        self.assertEqual( until( web, 20 ), [ WEB[ 1 ] ] )
        self.assertIn( 'default via 198.51.100.1',
                       service( 'web', 'ip route' ) )
        self.assertEqual( len( until( lambda: addrs6( service(
            'worker', 'ip -6 address' ), '2001:db8:9ec3:2::/64' ), 20 ) ), 1 )
        for v in 0, 1:
            self.assertTrue( until( lambda: ping( VMS[ 0 ], WEB[ v ] ), 10 ) )
            self.assertEqual( until( lambda: ping( VMS[ 1 ], WEB[ v ] ), 10 ),
                              61 )
        # web reaches the cloud stand-in with its own IPv6 address
        # A counter rule in the stand-in counts the echo requests by source
        ip6t = 'ip netns exec %s ip6tables ' % VMS[ 1 ]
        sh( ip6t + '-A INPUT -s %s -p ipv6-icmp --icmpv6-type echo-request'
            % WEB[ 1 ] )
        self.assertTrue( until( lambda: ' 0% packet loss' in service(
            'web', 'ping -6 -c 1 -W 2 ' + pub[ 1 ] ), 10 ) )
        self.assertRegex( quietRun( ip6t + '-v -x -n -L INPUT' ),
                          r'(?m)^\s*[1-9]\d*\s+\d+\s.*%s' % WEB[ 1 ] )
        self.assertTrue( until( lambda: '198.18.82.10' in service(
            'web', 'getent ahostsv4 demo-notools.westcarrier.example' ),
                                10 ) )
        compose( 'restart', 'web', src=SRC )
        start = time.time()
        self.assertEqual( until( web, 15 ), [ WEB[ 1 ] ] )
        print( 'web after restart: route and address after %.0f s'
               % ( time.time() - start ) )
        self.openwrtHome( home )
        self.cgnHome( pub, cgn )
        self.server()
        # TFTP from the lab to the service
        for url in ( 'tftp://%s/marker' % WEB[ 0 ],
                     'tftp://[%s]/marker' % WEB[ 1 ] ):
            # A TFTP request without an answer can wait long: the
            # timeout ends it
            self.assertTrue( until( lambda: 'marker of the service web' in
                                    net[ 'dhcpdns' ].pexec(
                                        'curl -s -g ' + url,
                                        timeout=10 )[ 0 ], 10 ) )
        # The exit: a host outside of the lab, over IPv4 and over NAT64,
        # and DNS64 for an outside name. DNS64 needs a DNS answer from the
        # outside for this machine.
        with outside() as addr:
            self.exit( addr )
        # DNS64 is not for the names of the lab
        self.assertEqual( until( lambda: dns( 'www.smallshop.example', 28 ),
                                 10, [ WEB[ 1 ] ] ), [ WEB[ 1 ] ] )
        self.replug()
        # The failover: the peering link goes down, the path takes the AS
        # internet, then the link comes back
        for status, hops in ( 'down', 46 ), ( 'up', 48 ):
            net.configLinkStatus( 't1apeer', 't1bpeer', status )
            start = time.time()
            for v in 0, 1:
                self.assertEqual( until( lambda: ping(
                    VMS[ 0 ], pub[ v ] ) == hops, 30 ), True )
            print( 'link %s: %d routers after %.0f s'
                   % ( status, 64 - hops, time.time() - start ) )
            if status == 'down':
                route = json.loads( net[ 't1aedge' ].cmd(
                    "vtysh -c 'show bgp ipv4 unicast 203.0.113.0/24 json'" ) )
                self.assertEqual( [ p[ 'aspath' ][ 'string' ]
                                    for p in route[ 'paths' ]
                                    if p.get( 'bestpath', {} ).get(
                                        'overall' ) ],
                                  [ '64500 64499 64498' ] )
                # The trace over AS 64500 shows the routers of the
                # hosting provider too, 17 and 18 routers away
                for ttl in 17, 18:
                    src = until( lambda: ping( VMS[ 0 ], pub[ 0 ], ttl ), 10 )
                    self.assertTrue( src and ip_address( src ) in ip_network(
                        '240.0.1.0/24' ), ( ttl, src ) )
        # The CPU limit: cpu=0.25 is a quarter of all cores of the host.
        # And the host without tools.
        with open( net[ 'cpulimited' ].cgroupPath + '/cpu.max' ) as quota:
            self.assertEqual( quota.read().strip(),
                              '%d 100000' % ( 25000 * numCores() ) )
        self.assertEqual( net[ 'notools' ].cmd( 'command -v ip' ).strip(),
                          '' )
        # dockerNetMode='none': a container has no interface of a Docker
        # network, only lo and its lab links. The routers are no
        # containers. vps1 sets its own network mode bridge, with eth0.
        with self.subTest( 'only lab links in the containers' ):
            for node in net.hosts:
                if not isinstance( node, Docker ):
                    continue
                own = { 'lo' } | set( node.intfNames() ) | (
                    { 'eth0' } if node.name == 'vps1' else set() )
                self.assertEqual( node.dcli.inspect_container( node.dc )[
                    'HostConfig' ][ 'NetworkMode' ],
                    'bridge' if node.name == 'vps1' else 'none', node.name )
                self.assertEqual( set( re.findall(
                    r'^\d+: ([^:@]+)', node.netCmd( 'ip -o link' ), re.M ) ),
                    own, node.name )
        for ns in VMS:
            for addr in '198.18.82.10', '2001:db8:e102:10::10':
                self.assertTrue( until( lambda: ping( ns, addr ), 10 ) )
        rules = [ l for l in quietRun( 'iptables-save' ).splitlines()
                  if 'mininet-nat:uplinknat' in l ]
        self.assertEqual( len( rules ), 5 )
        self.assertEqual( len( set( rules ) ), 5 )
        # The stop removes the rules that accept() adds with br_netfilter,
        # also after net.stop() forgot the bridges. This machine can lack
        # br_netfilter, so the test adds such a rule itself.
        for ipt in 'iptables', 'ip6tables':
            if '*filter' in self.before[ ipt + '-save' ]:
                sh( '%s -I FORWARD -i %s -o %s -m comment --comment '
                    'internetinabox -j ACCEPT' % ( ipt, BRIDGES[ 0 ],
                                                   BRIDGES[ 0 ] ) )
        # The events of vps1 while the lab stops. Docker keeps only the
        # last 256 events, so the test reads them as they come.
        vps = net[ 'vps1' ]
        stream = docker.from_env().events( filters={ 'container': vps.did },
                                           until=int( time.time() ) + 120,
                                           decode=True )
        process = net[ 'homegw' ].process
        overlay = net[ 'homegw' ].disk.path
        start = time.time()
        stop( net )
        self.net = None
        self.assertIsNotNone( process.poll() )
        self.assertFalse( overlay.exists() )
        print( 'stop(): %.0f s' % ( time.time() - start ) )
        events = []
        for e in stream:
            attrs = e[ 'Actor' ][ 'Attributes' ]
            print( 'vps1:', e[ 'Action' ], attrs.get( 'signal', '' ),
                   attrs.get( 'exitCode', '' ) )
            events.append( e )
            if e[ 'Action' ] == 'destroy':
                break
        stream.close()
        # systemd in vps1 got its stop signal, shut down and ended with
        # exit code 0 within stop_timeout, without a kill after it
        with self.subTest( 'clean stop of systemd in vps1' ):
            ends = [ e for e in events if e[ 'Action' ] in ( 'kill', 'die' ) ]
            # Podman reports no kill event. Its kill after stop_timeout
            # would give the exit code 137.
            self.assertEqual( [ e[ 'Action' ] for e in ends ],
                              [ 'die' ] if podman() else [ 'kill', 'die' ] )
            self.assertEqual( ends[ -1 ][ 'Actor' ][ 'Attributes' ][
                'exitCode' ], '0' )
            if not podman():
                took = ( ends[ 1 ][ 'timeNano' ] -
                         ends[ 0 ][ 'timeNano' ] ) / 1e9
                print( 'vps1: shutdown of systemd took %.2f s' % took )
                self.assertLess( took, vps.stop_timeout )
        with self.subTest( 'the stop removes the rules of accept()' ):
            for ipt in 'iptables', 'ip6tables':
                self.assertNotIn( 'internetinabox',
                                  quietRun( ipt + '-save', shell=True ) )
        self.assertNotIn( 'mininet-nat:uplinknat', quietRun( 'iptables-save' ) )
        self.assertNotIn( 'cnxv', quietRun( 'ip -o link' ) )
        for br in BRIDGES:
            self.assertTrue( os.path.exists( '/sys/class/net/%s/bridge' % br ) )
        self.assertEqual( quietRun( 'docker ps -q --filter label=com.docker.'
                                    'compose.project=internetinabox --filter '
                                    'status=running' ).count( '\n' ), 2 )
        with self.subTest( 'no router process and no mount after the stop' ):
            self.assertEqual( routerState(), ( [], [] ) )
        # A second start right after the stop
        net = self.net = build( BRIDGES, APP, src=SRC )
        with self.subTest( 'second start' ):
            for name in ROUTERS:
                if isinstance( net[ name ], InetboxRouter ):
                    self.assertIn( 'hostname %s' % name, net[ name ].cmd(
                        "vtysh -c 'show running-config'" ) )
        stop( net )
        self.net = None
        with self.subTest( 'no router process and no mount after the '
                           'second stop' ):
            self.assertEqual( routerState(), ( [], [] ) )
        self.tearDown()
        self.assertHost( list( self.before ) )

    def lines( self, pub ):
        """The delay of the long lines and the speed of the home line.
           pub: the addresses of the cloud stand-in."""
        # From the home to cnet-cloud, the path crosses one of the two lines
        # between the sites of each Tier-1 network and the peering link
        groups = ( ( ( 't1acore2', 't1acore3' ), ( 't1acore4', 't1acore1' ) ),
                   ( ( 't1apeer', 't1bpeer' ), ),
                   ( ( 't1bcore2', 't1bcore3' ), ( 't1bcore4', 't1bcore1' ) ) )
        least, most = ( 2 * sum( f( int( DELAYS[ l ][ :-2 ] ) for l in g )
                                 for g in groups ) for f in ( min, max ) )
        with self.subTest( 'delay of the long lines' ):
            for addr in pub:
                best = rtt( VMS[ 0 ], addr )
                print( 'round trip from the home to %s: %s ms, the long lines '
                       'give %d ms' % ( addr, best, least ) )
                self.assertTrue( best and least <= best < most + 100, best )
        # A transfer of 3 seconds between the home and cpulimited, a host
        # of the access provider behind accedge, down and up
        host = self.net[ 'cpulimited' ]
        addr = segments( 'cpulimited' )[ 's2' ][ 0 ].split( '/' )[ 0 ]
        for down, limit in zip( ( True, False ),
                                SPEEDS[ ( 'accedge', 'homegw' ) ] ):
            with self.subTest( 'speed of the home line', down=down ):
                srv = host.popen( [ sys.executable, '-c', SPEED,
                                   'send' if down else 'receive', 'listen',
                                   '3' ], universal_newlines=True )
                out = inVm( VMS[ 0 ], sys.executable, '-c', SPEED,
                            'receive' if down else 'send', addr, '3' )
                out += srv.communicate( timeout=30 )[ 0 ]
                print( 'home line %s: %s Mbit/s, limit %d'
                       % ( 'down' if down else 'up', out.strip(), limit ) )
                self.assertLess( float( out ), limit * 1.1 )

    def replug( self ):
        """The first home loses its line and gets it back: its bridge
           leaves the running lab with removeExternal() and comes back
           with addExternal()"""
        net = self.net
        gw = segments( 'homegw' )[ 's1' ][ 0 ].split( '/' )[ 0 ]
        self.assertTrue( until( lambda: ping( VMS[ 0 ], gw ), 10 ) )
        net.removeExternal( BRIDGES[ 0 ] )
        with self.subTest( 'the home without its line' ):
            self.assertNotIn( BRIDGES[ 0 ], net.externals )
            self.assertIsNone( ping( VMS[ 0 ], gw ) )
            self.assertIsNone( ping( VMS[ 0 ], WEB[ 0 ] ) )
        net.addExternal( BRIDGES[ 0 ], 's1' )
        with self.subTest( 'the home with its line again' ):
            self.assertTrue( until( lambda: ping( VMS[ 0 ], gw ), 10 ) )
            self.assertTrue( until( lambda: ping( VMS[ 0 ], WEB[ 0 ] ), 10 ) )

    def cloud( self, pub ):
        """The hosting provider numbers its routers and the links between
           them from 240.0.0.0/16, and no route of 240.0.0.0/4 leaves it.
           pub: the addresses of the cloud stand-in."""
        net = self.net
        cloud, classe = ip_network( '240.0.0.0/16' ), ip_network( CLASSE )
        hosts = [ n for n, ( asn, _, _ ) in ROUTERS.items() if asn == 64498 ]
        # Each router has its loopback in 240.0.0.0/16. IS-IS has its
        # neighbors at their link addresses, iBGP runs between loopbacks.
        with self.subTest( 'IS-IS and iBGP of the hosting provider' ):
            for name in hosts:
                node = net[ name ]
                self.assertIn( 'inet %s/32 ' % ROUTERS[ name ][ 1 ],
                               node.netCmd( 'ip -4 address show dev lo' ) )
                peers = json.loads( node.cmd(
                    "vtysh -c 'show bgp summary json'" ) )[ 'ipv4Unicast' ]
                self.assertEqual(
                    { a: p[ 'state' ] for a, p in peers[ 'peers' ].items()
                      if p[ 'remoteAs' ] == 64498 },
                    { ROUTERS[ m ][ 1 ]: 'Established' for m in hosts
                      if m != name } )
                adj = re.findall( r'IPv4 Address\(es\):\s+([\d.]+)',
                                  node.cmd( "vtysh -c 'show isis neighbor "
                                            "detail'" ) )
                mates = [ s for s in segments( name ).values()
                          if s[ 2 ] in hosts ]
                self.assertEqual( len( adj ), len( mates ), adj )
                self.assertTrue( all( ip_address( a ) in cloud for a in adj ),
                                 adj )
        # No other router has a route into 240.0.0.0/4 but the discard
        # route of internet, and no BGP table holds a prefix of it
        with self.subTest( 'no route of 240.0.0.0/4 leaves the provider' ):
            for name, ( asn, _, _ ) in ROUTERS.items():
                if asn != 64498:
                    self.assertEqual( re.sub( r'(?m)^blackhole .*\n?', '',
                                              self.routerCmd( name,
                        'ip -4 route show root %s' % classe ) ), '' )
                if asn:
                    table = json.loads( net[ name ].cmd(
                        "vtysh -c 'show bgp ipv4 unicast json'" ) )
                    self.assertEqual( [ p for p in table[ 'routes' ]
                                        if ip_network( p ).subnet_of(
                                            classe ) ], [], name )
            self.assertRegex( net[ 'internet' ].netCmd(
                'ip -4 route show %s' % classe ), '^blackhole ' )
        # A trace from the home to the server network: the border router
        # answers from its link to Tier-1 network B, the routers behind
        # it from 240.0.0.0/16, the 16th router is servergw
        with self.subTest( 'trace from the home through the provider' ):
            border = hop( 't1bedge', 'hostborder', 4 )
            self.assertEqual( until( lambda: ping( VMS[ 0 ], pub[ 0 ], 14 ),
                                     10 ), border )
            for ttl in 15, 16:
                src = until( lambda: ping( VMS[ 0 ], pub[ 0 ], ttl ), 10 )
                self.assertTrue( src and ip_address( src ) in cloud, src )
        # The routers of the provider do not answer the homes at their
        # addresses, and a packet to 240.0.0.0/4 from each network of the
        # lab ends in the lab: the exit of internet counts none
        inet = net[ 'internet' ]
        inet.netCmd( 'iptables -A FORWARD -o internet-eth2 -d %s' % classe )
        with self.subTest( '240.0.0.0/4 ends in the lab' ):
            for ns in VMS[ 0 ], VMS[ 2 ]:
                for name in 'hostborder', 'servergw':
                    self.assertIsNone( ping( ns, ROUTERS[ name ][ 1 ] ) )
            for ns in VMS:
                self.assertIsNone( ping( ns, '240.1.2.3' ) )
            time.sleep( 2 )
            self.assertFalse( counted( inet.netCmd(
                'iptables -v -x -n -L FORWARD' ), str( classe ) ) )

    def gatewayCLI( self, command ):
        "Run a command on the OpenWrt guest through the lab CLI."
        self.cli.sendline( 'homegw ' + command )
        self.cli.expect_exact( 'containernet>', timeout=35 )
        return self.cli.before

    def routerCmd( self, name, command ):
        if name == 'homegw':
            return self.net[ name ].cmd( command )
        return self.net[ name ].netCmd( command )

    def routers( self ):
        """The routers but homegw are plain hosts with their own PID, UTS
           and IPC namespaces: cgnhomegw a LinuxRouter without FRR, the
           others InetboxRouters in the unpacked image. homegw is OpenWrt in
           a microVM."""
        net = self.net
        frr = [ n for n in ROUTERS if isinstance( net[ n ], InetboxRouter ) ]
        with self.subTest( 'no router is a container' ):
            self.assertEqual( len( frr ), len( ROUTERS ) - 2 )
            self.assertEqual(
                { n for n in quietRun( 'docker ps -a --format '
                                       '{{.Names}}' ).split()
                  if n.startswith( 'mn.' ) },
                { 'mn.' + h.name for h in net.hosts
                  if isinstance( h, Docker ) } )
            self.assertEqual( set( ROUTERS ) & { h.name for h in net.hosts
                                                 if isinstance( h, Docker ) },
                              set() )
            self.assertEqual( { h.name for h in net.hosts
                                if isinstance( h, Docker ) },
                              { 'dhcpdns', 'notools', 'vps1',
                                'homepc', 'cgnhomepc' } )
        with self.subTest( 'host name of each router' ):
            for name in ROUTERS:
                self.assertEqual( net[ name ].cmd(
                    'cat /proc/sys/kernel/hostname' ).strip(), name )
        with self.subTest( 'each router sees only its own processes' ):
            for name in frr:
                node = net[ name ]
                comms = node.cmd( 'cat /proc/[0-9]*/comm' ).split()
                self.assertEqual( node.cmd( 'cat /proc/1/comm' ).strip(),
                                  'bash' )
                self.assertEqual( comms.count( 'zebra' ), 1, comms )
        with self.subTest( 'separate configuration and run directories' ):
            a, b = net[ frr[ 0 ] ], net[ frr[ 1 ] ]
            mark = '/etc/frr/cnet-mark /run/frr/cnet-mark'
            a.cmd( 'touch ' + mark )
            self.assertEqual( a.cmd( 'ls ' + mark ).split(), mark.split() )
            self.assertEqual( b.cmd( 'ls %s 2>/dev/null' % mark ), '' )
            for path in mark.split():
                self.assertFalse( os.path.exists( a.root + path ) )
            self.assertNotEqual( a.cmd( 'grep ^hostname /etc/frr/frr.conf' ),
                                 b.cmd( 'grep ^hostname /etc/frr/frr.conf' ) )
            a.cmd( 'rm ' + mark )
        with self.subTest( 'cgnhomegw is a LinuxRouter without FRR' ):
            gw = net[ 'cgnhomegw' ]
            self.assertIs( type( gw ), LinuxRouter )
            self.assertTrue( gw.privatePids )
            self.assertFalse( FRRD & set( gw.cmd(
                'cat /proc/[0-9]*/comm' ).split() ) )
            self.assertEqual( gw.cmd( 'sysctl -n net.ipv4.ip_forward '
                                      'net.ipv6.conf.all.forwarding' ).split(),
                              [ '1', '1' ] )
        # The default routes of the home stand-ins come from their home
        # gateways
        for name, ns in ( 'homegw', VMS[ 0 ] ), ( 'cgnhomegw', VMS[ 2 ] ):
            with self.subTest( 'the IPv6 default route from ' + name ):
                dev = 'eth0' if name == 'homegw' else name + '-eth0'
                addrs = self.routerCmd( name, 'ip -6 address show dev ' + dev )
                ll = re.search( r'inet6 (fe80::[0-9a-f:]+)/64', addrs ).group( 1 )
                self.assertIn( 'default via %s ' % ll,
                               inVm( ns, 'ip', '-6', 'route' ) )
        with self.subTest( 'the check of the stop sees the routers' ):
            procs, mounts = routerState()
            self.assertEqual( sum( c == 'zebra' for _, c in procs ),
                              len( frr ) )
            self.assertTrue( mounts )

    def server( self ):
        """The rented server vps1: systemd with its web server, the names,
           the size, the port on the loopback of this machine, and the
           routes into the lab"""
        net = self.net
        vps = net[ 'vps1' ]
        v4, v6 = ( a.split( '/' )[ 0 ]
                   for a in segments( 'vps1' )[ 's4' ][ :2 ] )
        with self.subTest( 'systemd in vps1' ):
            # The wait ends when systemd has started all its units
            out = vps.pexec( 'systemctl is-system-running --wait',
                             timeout=60 )[ 0 ].strip()
            self.assertEqual( out, 'running',
                              vps.cmd( 'systemctl --failed --no-pager' ) )
            self.assertEqual( vps.cmd( 'cat /proc/1/comm' ).strip(),
                              'systemd' )
            self.assertEqual( vps.cmd( 'systemctl is-active lighttpd'
                                       ).strip(), 'active' )
        # The web server answers the two homes over IPv4 and IPv6
        with self.subTest( 'web server of vps1 from the homes' ):
            for ns in VMS[ 0 ], VMS[ 2 ]:
                for url in 'http://%s/' % v4, 'http://[%s]/' % v6:
                    self.assertEqual( until( lambda: inVm(
                        ns, sys.executable, '-c', GET, url ).strip(), 10,
                                             '200' ), '200', url )
        # The size: memory.max and cpu.max of the cgroup of the
        # container, at the start and after a change at run time
        with self.subTest( 'size of vps1' ):
            def size():
                return vps.cmd( 'cat /sys/fs/cgroup/memory.max '
                                '/sys/fs/cgroup/cpu.max' ).split()

            self.assertEqual( size(), [ str( SIZE[ k ] ) for k in (
                'mem_limit', 'cpu_quota', 'cpu_period' ) ] )
            vps.updateMemoryLimit( mem_limit=2 * SIZE[ 'mem_limit' ] )
            vps.updateCpuLimit( cpu_quota=2 * SIZE[ 'cpu_quota' ] )
            self.assertEqual( size(), [ str( 2 * SIZE[ 'mem_limit' ] ),
                                        str( 2 * SIZE[ 'cpu_quota' ] ),
                                        str( SIZE[ 'cpu_period' ] ) ] )
        # The web server is on the loopback of this machine, on no other
        # address
        with self.subTest( 'port of vps1 on the loopback' ):
            self.assertEqual( vps.dcli.port( vps.dc, 80 ),
                              [ { 'HostIp': CONSOLE[ 0 ],
                                  'HostPort': str( CONSOLE[ 1 ] ) } ] )
            self.assertEqual( subprocess.check_output(
                [ sys.executable, '-c', GET, 'http://%s:%d/' % CONSOLE ],
                universal_newlines=True ).strip(), '200' )
        # The default routes lead into the lab. No packet to a lab
        # address or to an outside address leaves by the interface eth0
        # of Docker: counter rules in vps1 count them by interface.
        with self.subTest( 'vps1 sends nothing of the lab to Docker' ):
            for v, gw in ( 4, v4 ), ( 6, v6 ):
                self.assertRegex( vps.netCmd( 'ip -%d route show default'
                                              % v ),
                                  r'^default via %s dev vps1-eth0 ' %
                                  re.escape( hop( 'vps1', 'servergw', v ) ) )
            outside = ( re.findall( r'default via (\S+)', quietRun(
                'ip route show default' ) ) or [ '192.88.99.1' ] )[ 0 ]
            lab = ROUTERS[ 't1apeer' ][ 1 ]
            for addr in lab, outside:
                for dev in 'eth0', 'vps1-eth0':
                    vps.netCmd( 'iptables -t mangle -A POSTROUTING -o %s -d %s'
                                % ( dev, addr ) )
                vps.netCmd( 'ping -c 1 -W 2 ' + addr )
            out = vps.netCmd( 'iptables -t mangle -v -x -n -L POSTROUTING' )
            for addr in lab, outside:
                self.assertTrue( re.search(
                    r'(?m)^\s*[1-9]\d*\s+\d+\s.*vps1-eth0\s.*%s'
                    % re.escape( addr ), out ), out )
                self.assertFalse( re.search(
                    r'(?m)^\s*[1-9]\d*\s+\d+\s.*eth0\s.*%s'
                    % re.escape( addr ), re.sub( r'(?m)^.*vps1-eth0.*$', '',
                                                 out ) ), out )
            self.assertNotIn( 'inet6', vps.netCmd(
                'ip -6 address show dev eth0 scope global' ) )

    def openwrtHome( self, home ):
        """The first home behind OpenWrt in homegw, with the IPv4 and IPv6
           addresses of its stand-in home: the microVM, its WAN, the
           delegated prefix, DNS of the home, the firewall and the web
           interface. lab() checked DHCP and SLAAC of the stand-in."""
        net = self.net
        gw = net[ 'homegw' ]
        with self.subTest( 'homegw boots OpenWrt on a private overlay' ):
            self.assertIsInstance( gw, MicroVM )
            self.assertTrue( gw.disk.overlay )
            self.assertEqual( ( gw.cpus, gw.memory ), ( 1, 80 ) )
            self.assertEqual( gw.cmd( 'cat /proc/1/comm' ).strip(), 'procd' )
            self.assertEqual( gw.cmd( 'cat /sys/block/vdb/ro' ).strip(), '1' )
            self.assertEqual( gw.pexec( 'test -f /tmp/inetbox-seeded && '
                                        '! grep -q /dev/vdb /proc/mounts' ), ( '', '', 0 ) )
            self.assertEqual( gw.pexec( 'test ! -e /.dockerenv && test -d /sys/class/net' ),
                              ( '', '', 0 ) )
            self.assertEqual( gw.cmd( 'command -v bash' ).strip(), '' )
            self.assertEqual( gw.pexec( [ 'sh', '-c', '. /etc/openwrt_release '
                                          '&& echo $DISTRIB_RELEASE' ] ),
                              ( OPENWRT + '\n', '', 0 ) )
            print( 'OpenWrt:', gw.cmd( 'head -3 /proc/meminfo' ) )
            self.assertEqual( gw.cmd( "dmesg | grep -Ei 'oom-kill|out of memory'" ),
                              '' )
        with self.subTest( 'guest agent transfers a file in both directions' ):
            with tempfile.TemporaryDirectory() as folder:
                local = Path( folder, 'lease' )
                guest = '/tmp/lease-copy'
                gw.copyFrom( '/tmp/dhcp.leases', local )
                self.assertIn( PCS[ 'homepc' ][ 2 ], local.read_text() )
                gw.copyTo( local, guest )
                local.write_bytes( bytes( range( 256 ) ) )
                gw.copyTo( local, guest, overwrite=True )
                self.assertEqual( gw.pexec( 'wc -c < ' + guest )[ 0 ].strip(),
                                  '256' )
                gw.copyFrom( guest, local, overwrite=True )
                self.assertEqual( local.read_bytes(), bytes( range( 256 ) ) )
                gw.cmd( 'rm ' + guest )
        # The WAN link has the addresses of the address plan
        wan = gw.cmd( 'ip address show dev eth1' )
        for a in segments( 'homegw' )[ ( 'accedge', 'homegw' ) ][ :2 ]:
            self.assertIn( 'inet%s %s ' % ( '6' if ':' in a else '', a ), wan )
        # The prefix comes by DHCPv6 prefix delegation from Kea in accedge.
        # OpenWrt puts its first /64 on the home network.
        status = json.loads( gw.cmd(
            'ubus call network.interface.wan6 status' ) )
        self.assertEqual( [ '%s/%d' % ( p[ 'address' ], p[ 'mask' ] )
                            for p in status[ 'ipv6-prefix' ] ], [ PD ],
                          net[ 'accedge' ].cmd( 'cat /var/log/kea-dhcp6.log' ) )
        lan = gw.cmd( 'ip -6 address show dev eth0' )
        self.assertIn( 'inet6 %s1/64 ' % first64( PD ).network_address, lan )
        self.assertRegex( lan, r'inet6 %s1/64 [^\n]*\n +valid_lft \d+sec'
                          % first64( PD ).network_address )
        # DNS of the home: OpenWrt answers the names of the lab and the
        # name of the home PC from its lease, it asks the lab DNS server
        # for all other names
        dns4 = str( server( 's1' ).ip )
        _, _, pc4, pc6 = PCS[ 'homepc' ]
        for name, qtype, answer in (
                ( 'www.smallshop.example', 1, WEB[ 0 ] ),
                ( 'www.smallshop.example', 28, WEB[ 1 ] ),
                ( 'peer.westcarrier.example', 28, ROUTERS[ 't1apeer' ][ 2 ] ),
                ( ROUTERS[ 't1apeer' ][ 1 ], 12, NAMES[ 't1apeer' ] ),
                ( ROUTERS[ 't1apeer' ][ 2 ], 12, NAMES[ 't1apeer' ] ),
                ( NAMES[ 'homepc' ], 1, pc4 ),
                ( NAMES[ 'homepc' ], 28, pc6 ),
                ( pc4, 12, NAMES[ 'homepc' ] ),
                ( pc6, 12, NAMES[ 'homepc' ] ) ):
            self.assertEqual( until( lambda: dns( name, qtype, VMS[ 0 ],
                                                  dns4 ), 10, [ answer ] ),
                              [ answer ], ( name, qtype ) )
        # The firewall: a listener in the home stand-in. The router reaches
        # it, the outside does not: OpenWrt rejects the connection. Over
        # IPv4, the home network has no route from the outside, so accedge
        # gets one for the test.
        srv = subprocess.Popen( [ 'ip', 'netns', 'exec', VMS[ 0 ],
                                  sys.executable, '-c', LISTEN ] )
        edge = net[ 'accedge' ]
        lan4 = ip_interface( segments( 'homegw' )[ 's1' ][ 0 ] ).network
        wan4 = hop( 'accedge', 'homegw', 4 )
        try:
            def connects( addr ):
                result = gw.cmd( 'nc %s 80 </dev/null && echo open' % addr )
                return result.strip() == 'open'

            for addr in home:
                self.assertTrue( until( lambda: connects( addr ), 10 ), addr )
            with self.subTest( 'the firewall of OpenWrt' ):
                self.assertEqual( inVm( VMS[ 1 ], sys.executable, '-c',
                                        CONNECT, home[ 1 ] ).strip(),
                                  'Connection refused' )
                edge.netCmd( 'ip route add %s via %s' % ( lan4, wan4 ) )
                try:
                    self.assertEqual( edge.netPexec(
                        [ sys.executable, '-c', CONNECT, home[ 0 ] ] )[
                            0 ].strip(), 'Connection refused' )
                finally:
                    edge.netCmd( 'ip route del %s' % lan4 )
            for addr in home:
                self.assertTrue( connects( addr ), addr )
        finally:
            srv.kill()
            srv.wait()
        # The web interface LuCI answers on the home network with its login
        # form, its port is closed toward the outside
        with self.subTest( 'LuCI on the home side only' ):
            self.assertEqual( inVm( VMS[ 0 ], sys.executable, '-c', LUCI,
                                    'http://%s/cgi-bin/luci/' % dns4 ).split(),
                              [ '403', 'True' ] )
            for addr in segments( 'homegw' )[ ( 'accedge', 'homegw' ) ][ :2 ]:
                self.assertEqual( inVm( VMS[ 1 ], sys.executable, '-c',
                                        CONNECT, addr.split( '/' )[ 0 ] )
                                  .strip(), 'Connection refused', addr )

    def cgnHome( self, pub, cgn ):
        """The home behind the CG-NAT, with the IPv4 and IPv6 addresses of
           its stand-in cgn: two NAT steps for IPv4, for IPv6 a fixed
           prefix and a firewall. pub: the addresses of the cloud
           stand-in."""
        net = self.net
        # The shared address space is only on the link from cgnhomegw to
        # its provider, and no route to it leaves AS 64496 (RFC 6598). A
        # route that leads nowhere does not count.
        shared = ip_network( CGN[ 0 ] )
        found = set()
        for name in list( ROUTERS ) + [ 'dhcpdns', 'cpulimited', 'notools' ]:
            found |= { ( name, a ) for a in re.findall(
                r'inet ([\d.]+)/', self.routerCmd( name, 'ip -4 address' ) )
                if ip_address( a ) in shared }
            if ROUTERS.get( name, ( None, ) )[ 0 ] not in ( None, 64496 ):
                self.assertEqual( re.sub( r'(?m)^blackhole .*\n?', '', net[
                    name ].netCmd( 'ip -4 route show root %s' % shared ) ),
                    '' )
        self.assertEqual( found, { ( 'accedge2', '100.72.13.217' ),
                                   ( 'cgnhomegw', '100.72.13.218' ) } )
        # The fixed prefix: its first /64 on the home network. For the rest
        # of the /56, cgnhomegw has a route that rejects.
        gw = net[ 'cgnhomegw' ]
        lan = gw.netCmd( 'ip -6 address show dev cgnhomegw-eth0 scope global' )
        self.assertIn( 'inet6 %s1/64' % ip_network( FIXED )[ 0 ], lan )
        self.assertEqual( len( re.findall( r'inet6 ', lan ) ), 1 )
        self.assertIn( 'unreachable %s ' % FIXED,
                       gw.netCmd( 'ip -6 route show %s' % FIXED ),
                       gw.netCmd( 'ip -6 route' ) )
        # The router advertisements on the home network: cgnhomegw gives
        # the prefix and the route, dhcpdns the prefix and the DNS server
        # of the guide. DNS over IPv6 works there.

        def ll( node, intf ):
            "The link-local address of intf of node"
            return re.search( r'inet6 (fe80::[0-9a-f:]+)/64', net[
                node ].netCmd( 'ip -6 address show dev %s scope link'
                               % intf ) ).group( 1 )
        gwll = ll( 'cgnhomegw', 'cgnhomegw-eth0' )
        nsll = ll( 'dhcpdns', 'dhcpdns-eth%d'
                   % list( segments( 'dhcpdns' ) ).index( 's6' ) )
        ras = set( inVm( VMS[ 2 ], sys.executable, '-c', RA, VMS[ 2 ] + 'p',
                         '15' ).splitlines() )
        dns6 = '%s2' % ip_network( FIXED )[ 0 ]
        with self.subTest( 'router advertisements on the CG-NAT home' ):
            self.assertEqual( ras, { '%s prefix %s' % ( gwll, first64( FIXED ) ),
                                     '%s prefix %s' % ( nsll, first64( FIXED ) ),
                                     '%s dns %s' % ( nsll, dns6 ) } )
        self.assertEqual( until( lambda: dns( 'www.smallshop.example', 28,
                                              VMS[ 2 ], dns6 ), 10,
                                 [ WEB[ 1 ] ] ), [ WEB[ 1 ] ] )
        # web sees the stand-in at an address of the pool over IPv4, after
        # the NAT of cgnhomegw and of acccgn, and at its own address over
        # IPv6. 17 routers from web to the stand-in.
        inWeb( 'iptables -A INPUT -s %s -p icmp --icmp-type echo-request'
               % POOL )
        inWeb( 'ip6tables -A INPUT -s %s -p ipv6-icmp --icmpv6-type '
               'echo-request' % cgn[ 1 ] )
        for v in 0, 1:
            self.assertEqual( until( lambda: ping( VMS[ 2 ], WEB[ v ] ), 10 ),
                              47 )
        self.assertTrue( counted( inWeb( 'iptables -v -x -n -L INPUT' ),
                                  POOL ) )
        self.assertTrue( counted( inWeb( 'ip6tables -v -x -n -L INPUT' ),
                                  cgn[ 1 ] ) )
        for name, target in ( ( 'cgnhomegw', 'MASQUERADE' ),
                              ( 'acccgn', 'SNAT' ) ):
            self.assertRegex( net[ name ].netCmd(
                'iptables -t nat -v -x -n -L POSTROUTING' ),
                r'(?m)^\s*[1-9]\d*\s+\d+\s+%s ' % target )
        # The cloud stand-in sees a datagram of the CG-NAT home from an
        # address of the pool. Nobody outside reaches that address, also
        # while the CG-NAT holds its translation.
        recv = subprocess.Popen( [ 'ip', 'netns', 'exec', VMS[ 1 ],
                                   sys.executable, '-c', RECV ],
                                 stdout=subprocess.PIPE,
                                 universal_newlines=True )

        def sent():
            inVm( VMS[ 2 ], sys.executable, '-c', SEND, pub[ 0 ] )
            return recv.poll() is not None

        try:
            until( sent, 15 )
        finally:
            recv.kill()
        src = recv.communicate()[ 0 ].strip()
        with self.subTest( 'the pool of the CG-NAT' ):
            self.assertTrue( src and ip_address( src ) in ip_network( POOL ),
                             src )
            for ns in VMS[ 0 ], VMS[ 1 ]:
                self.assertIsNone( ping( ns, src ) )
        # From the outside, an echo request reaches the stand-in, a TCP
        # connection does not: cgnhomegw drops it
        self.assertTrue( until( lambda: ping( VMS[ 1 ], cgn[ 1 ] ), 10 ) )
        self.assertEqual( inVm( VMS[ 1 ], sys.executable, '-c', CONNECT,
                                cgn[ 1 ] ).strip(), 'timeout' )
        self.assertRegex( net[ 'cgnhomegw' ].netCmd(
            'ip6tables -v -x -n -L FORWARD' ),
            r'(?m)^\s*[1-9]\d*\s+\d+\s+DROP ' )
        # The home opens a TCP connection to the outside over IPv6
        srv = subprocess.Popen( [ 'ip', 'netns', 'exec', VMS[ 1 ],
                                  sys.executable, '-c', LISTEN ] )
        try:
            self.assertTrue( until( lambda: inVm(
                VMS[ 2 ], sys.executable, '-c', CONNECT,
                pub[ 1 ] ).strip() == 'open', 10 ) )
        finally:
            srv.kill()
            srv.wait()
        # From the outside, the home network and the WAN address of
        # cgnhomegw have no route
        for addr in cgn[ 0 ], '100.72.13.218':
            self.assertIsNone( ping( VMS[ 1 ], addr ) )
        # A reset that conntrack marks INVALID: cgnhomegw drops it from the
        # home network, acccgn from cgnhomegw. The cloud stand-in counts
        # packets with the address of the home. The next router would drop
        # the ones of cgnhomegw too, so the rule of acccgn counts them.
        ipt = 'ip netns exec %s iptables ' % VMS[ 1 ]
        sh( ipt + '-A INPUT -s 192.168.217.0/24' )
        inVm( VMS[ 2 ], sys.executable, '-c', RST, pub[ 0 ] )

        def dropped():
            return int( re.search( r'(?m)^\s*(\d+)\s+\d+\s+DROP ', net[
                'acccgn' ].netCmd( 'iptables -v -x -n -L FORWARD' ) ).group( 1 ) )

        seen = dropped()
        self.assertEqual( gw.netPexec( [ sys.executable, '-c', RST,
                                         pub[ 0 ] ] )[ 2 ], 0 )
        # A packet to the shared address space from each network of the
        # lab ends in the lab: the exit of internet counts none
        inet = net[ 'internet' ]
        inet.netCmd( 'iptables -A FORWARD -o internet-eth2 -d ' + CGN[ 0 ] )
        for ns in VMS:
            self.assertIsNone( ping( ns, '100.100.100.100' ) )
        time.sleep( 2 )
        with self.subTest( 'INVALID from cgnhomegw and acccgn' ):
            out = quietRun( ipt + '-v -x -n -L INPUT' )
            self.assertFalse( counted( out, '192.168.217.0' ), out )
            self.assertGreaterEqual( dropped(), seen + 3 )
        with self.subTest( 'shared address space ends in the lab' ):
            self.assertFalse( counted( inet.netCmd(
                'iptables -v -x -n -L FORWARD' ), '100.64.0.0' ) )
            for name, ( asn, _, _ ) in ROUTERS.items():
                if asn == 64496 or name == 'internet':
                    self.assertRegex( net[ name ].netCmd(
                        'ip -4 route show %s' % shared ), '^blackhole ' )

    def exit( self, addr ):
        "The lab reaches the host addr outside of it through the exit"
        net = self.net

        def nat64rx():
            return int( re.search( r'nat64:\s*\d+\s+(\d+)', net[
                'internet' ].netCmd( 'cat /proc/net/dev' ) ).group( 1 ) )

        rx = nat64rx()
        for target in addr, nat64( addr ):
            self.assertTrue( until( lambda: ' 0% packet loss' in service(
                'web', 'ping -c 1 -W 5 ' + target ), 10 ) )
            for ns in VMS:
                self.assertTrue( until( lambda: ping( ns, target ), 10 ) )
            self.assertTrue( until( lambda: ' 0% packet loss' in net[
                'vps1' ].netCmd( 'ping -c 1 -W 5 ' + target ), 10 ) )
        # tayga writes the request and the reply of each of the 5 pings
        print( 'nat64 packets received: %d' % ( nat64rx() - rx ) )
        self.assertGreaterEqual( nat64rx() - rx, 10 )
        for name in ROUTERS:
            self.assertNotIn( 'unreachable', self.routerCmd( name,
                'ip -6 route get %s' % nat64( addr ) ) )
        # DNS64 for an outside name, if this machine resolves it. The
        # first home asks OpenWrt.
        if quietRun( 'getent ahostsv4 deb.debian.org' ):
            for ns, srv in ( VMS[ 1 ], '203.0.113.2' ), ( VMS[ 0 ], str(
                    server( 's1' ).ip ) ):
                # until IPv6 addresses, not an error or NXDOMAIN
                aaaa = until( lambda: dns( 'deb.debian.org', 28, ns, srv ),
                              20, lambda r: r and all( ':' in a for a in r ) )
                print( 'AAAA deb.debian.org from %s:' % srv, aaaa )
                self.assertTrue( aaaa )
                self.assertTrue( all( ip_address( a ) in NAT64
                                      for a in aaaa ) )
        else:
            print( 'DNS64 not tested: this machine resolves no outside name' )

    @pytest.mark.slow
    @requiresKVM
    def testScript( self ):
        """The script as a user starts it, without --libvirt: plain Linux
           bridges take the place of the libvirt networks, and after exit
           the machine is as before"""
        before = settledState()
        p = self.cli = pexpect.spawn(
            sys.executable, [ os.path.join( SRC, 'internetinabox.py' ) ],
            cwd=os.path.dirname( os.path.abspath( SRC ) ), encoding='utf-8',
            timeout=600 )
        p.logfile_read = sys.stdout
        bridges = [ b for _, b, _ in LIBVIRT ]
        p.expect( 'The lab makes the plain Linux bridges %s. With --libvirt, '
                  'it makes libvirt networks for VMs.' % ', '.join( bridges ) )
        p.expect( 'containernet>' )
        with self.subTest( 'no debug output at the level info' ):
            self.assertNotRegex( p.before, 'kwargs|update resources' )
        for name, ( switch, _, v4, _ ) in PCS.items():
            with self.subTest( 'lease and DNS server at the prompt', pc=name ):
                self.assertIn( 'inet %s/24 ' % v4, inNetns(
                    'mn.' + name, 'ip', '-4', 'address' ) )
                self.assertIn( 'nameserver %s' % server( switch ).ip,
                               inContainer( 'mn.' + name,
                                            'cat /etc/resolv.conf' ) )
        calls = quietRun( 'cat /proc/sys/net/bridge/bridge-nf-call-iptables'
                          ).strip() == '1'
        saved = quietRun( 'iptables-save' )
        for name, ( _, br, switch ) in zip( VMS, LIBVIRT ):
            with self.subTest( 'the bridge ' + br ):
                # No address, no IPv6 of this machine, a port of a veth
                # pair of addExternal() to its lab switch
                self.assertEqual( quietRun( 'ip -o address show dev ' + br ),
                                  '' )
                for key, value in ( 'disable_ipv6', '1' ), ( 'accept_ra',
                                                             '0' ):
                    with open( '/proc/sys/net/ipv6/conf/%s/%s'
                               % ( br, key ) ) as f:
                        self.assertEqual( f.read().strip(), value, key )
                self.assertTrue( [ i for i in os.listdir(
                    '/sys/class/net/%s/brif' % br ) if i.startswith(
                        'cnxv' ) ] )
                if calls and '*filter' in saved:
                    self.assertIn( '-A FORWARD -i %s -o %s -m comment '
                                   '--comment internetinabox -j ACCEPT'
                                   % ( br, br ), saved )
                # A VM stand-in on the bridge gets an offer of the DHCP
                # server of the network
                vm( name )
                sh( 'ip link set %s master %s' % ( name, br ) )
                ip, _, dnsserver = inVm( name, sys.executable, '-c', DHCP,
                                         name + 'p' ).split()
                sub = server( switch ).network
                self.assertTrue( sub[ 100 ] <= ip_address( ip ) <= sub[ 199 ],
                                 ip )
                self.assertEqual( dnsserver, str( server( switch ).ip ) )
        self.homePCs( p )
        p.sendline( 'exit' )
        p.expect( pexpect.EOF, timeout=300 )
        p.close()
        self.cli = None
        self.assertEqual( p.exitstatus, 0, p.before )
        for br in bridges:
            self.assertFalse( os.path.exists( '/sys/class/net/' + br ) )
        # The stand-ins are the only rest: without them, the machine is as
        # before
        self.tearDown()
        self.assertEqual( hostState(), before )

    def homePCs( self, cli ):
        """The home PCs of the script: each on the bridge of its home
           network, its lease, its SLAAC address, its names, and what it
           reaches. cli: the pexpect of the script."""
        for name, ( switch, mac, v4, v6 ) in PCS.items():
            pc = 'mn.' + name
            br = [ b for _, b, s in LIBVIRT if s == switch ][ 0 ]
            srv = server( switch )
            # The DHCP server of the first home is OpenWrt in homegw, its
            # prefix comes by DHCPv6 prefix delegation
            prefix = PD if name == 'homepc' else FIXED

            def leases():
                if name == 'homepc':
                    return self.gatewayCLI( 'cat /tmp/dhcp.leases' )
                return inContainer( 'mn.dhcpdns', 'cat /tmp/leases' )

            with self.subTest( 'the home PC ' + name ):
                # On the bridge of its home network, not on a lab switch
                self.assertIn( name + '-br',
                               os.listdir( '/sys/class/net/%s/brif' % br ) )
                self.assertNotIn( name, quietRun( 'ovs-vsctl show' ) )
                # IPv4 by DHCP: the lease of the DHCP server, the gateway
                # and the DNS server of the network
                self.assertTrue( until( lambda: ' %s %s ' % ( mac, v4 ) in leases(),
                                        30 ),
                                 inContainer( pc, 'cat /var/log/dhcpcd.log' ) )
                self.assertIn( 'inet %s/24 ' % v4, inNetns(
                    pc, 'ip', '-4', 'address', 'show', 'dev',
                    name + '-eth0' ) )
                self.assertIn( 'default via %s ' % srv.network[ 1 ],
                               inNetns( pc, 'ip', '-4', 'route' ) )
                self.assertIn( 'nameserver %s' % srv.ip,
                               inContainer( pc, 'cat /etc/resolv.conf' ) )
                # IPv6 by SLAAC from the router advertisements, in the
                # first /64 of the prefix of the home
                self.assertTrue( until( lambda: 'default via fe80' in inNetns(
                    pc, 'ip', '-6', 'route' ), 30 ) )
                self.assertEqual( addrs6( inNetns( pc, 'ip', '-6', 'address' ),
                                          '2001:db8::/32' ), [ v6 ] )
                self.assertIn( ip_address( v6 ), first64( prefix ) )
                # The names of the lab DNS, from the DNS server of the home
                for qtype, addr in ( 1, v4 ), ( 28, v6 ):
                    for query, answer in ( ( NAMES[ name ], addr ), (
                            ip_address( addr ).reverse_pointer,
                            NAMES[ name ] ) ):
                        self.assertEqual( inNetns(
                            pc, sys.executable, '-c', DNS, str( srv.ip ),
                            query, str( qtype if query == NAMES[ name ]
                                        else 12 ) ).split(), [ answer ] )
        # The routing is up: web over IPv4 and IPv6, by name in the CLI
        for name, opt in ( 'homepc', '-4' ), ( 'cgnhomepc', '-6' ):
            for addr in WEB:
                self.assertTrue( until( lambda: pcPing( name, addr ), 120 ),
                                 ( name, addr ) )
            cli.sendline( '%s ping %s -c 1 -W 2 www.smallshop.example'
                          % ( name, opt ) )
            cli.expect( r'(\d+)% packet loss' )
            self.assertEqual( cli.match.group( 1 ), '0' )
            cli.expect( 'containernet>' )
        # The web server of the rented server vps1, over IPv4 and IPv6
        v4, v6 = ( a.split( '/' )[ 0 ]
                   for a in segments( 'vps1' )[ 's4' ][ :2 ] )
        for name in PCS:
            for url in 'http://%s/' % v4, 'http://[%s]/' % v6:
                self.assertEqual( until( lambda: inNetns(
                    'mn.' + name, sys.executable, '-c', GET, url ).strip(),
                                         10, '200' ), '200', ( name, url ) )
        # vps1 sees the first PC at the address of homegw, the PC behind
        # the CG-NAT at an address of its pool
        for src in '198.18.65.2', POOL:
            inNetns( 'mn.vps1', 'iptables', '-A', 'INPUT', '-s', src, '-p',
                     'icmp', '--icmp-type', 'echo-request' )
        for name in PCS:
            self.assertTrue( pcPing( name, v4 ) )
        out = inNetns( 'mn.vps1', 'iptables', '-v', '-x', '-n', '-L', 'INPUT' )
        for src in '198.18.65.2', POOL:
            self.assertTrue( counted( out, src ), out )
        # The two homes: IPv6 from each to the other, no IPv4 to the
        # address of the other home behind its NAT. Each PC has a listener
        # on its address. The firewall of each home stops a TCP connection
        # into it: cgnhomegw drops it, OpenWrt rejects it.
        home, cgn = PCS[ 'homepc' ], PCS[ 'cgnhomepc' ]
        for name, other in ( 'homepc', cgn ), ( 'cgnhomepc', home ):
            self.assertTrue( pcPing( name, other[ 3 ] ), name )
            self.assertIsNone( pcPing( name, other[ 2 ] ), name )
        srvs = [ subprocess.Popen( [ 'nsenter', '-t', quietRun(
            'docker inspect -f {{.State.Pid}} mn.' + name ).strip(), '-n',
                                     sys.executable, '-c', LISTEN ] )
                 for name in PCS ]
        try:
            for name, me in ( 'homepc', home ), ( 'cgnhomepc', cgn ):
                self.assertTrue( until( lambda: inNetns(
                    'mn.' + name, sys.executable, '-c', CONNECT,
                    me[ 3 ] ).strip() == 'open', 10 ), name )
            for name, other, result in ( ( 'homepc', cgn, 'timeout' ), (
                    'cgnhomepc', home, 'Connection refused' ) ):
                self.assertEqual( inNetns( 'mn.' + name, sys.executable, '-c',
                                           CONNECT, other[ 3 ] ).strip(),
                                  result )
        finally:
            for p in srvs:
                p.kill()
                p.wait()

    @pytest.mark.slow
    @requiresKVM
    def testSealed( self ):
        """The script with --sealed: no node of each kind sends a packet
           out of this machine or reaches this machine itself, also when
           it ignores its routes, and the lab inside works. After exit,
           the machine is as before."""
        before = settledState()
        start = time.time()
        p = self.cli = pexpect.spawn(
            sys.executable, [ os.path.join( SRC, 'internetinabox.py' ),
                              '--sealed' ],
            cwd=os.path.dirname( os.path.abspath( SRC ) ), encoding='utf-8',
            timeout=600 )
        p.logfile_read = sys.stdout
        p.expect( '--sealed: the lab has no path to the real internet' )
        p.expect( 'containernet>' )
        print( 'start of the sealed lab: %.0f s' % ( time.time() - start ) )
        bridges = [ b for _, b, _ in LIBVIRT ] + [ 'cnet-inetbox0' ]
        switches = [ 's%d' % i for i in range( 1, 7 ) ]
        # The parts of the seal: the rule of nftables for the bridges, which
        # forward link-local multicast, the devices of the switches down,
        # no exit link on this machine, vps1 without a Docker network
        table = quietRun( 'nft list table bridge internetinabox' )
        for br in bridges:
            self.assertIn( '"%s"' % br, table )
            for key, value in ( 'stp_state', '0' ), ( 'group_fwd_mask',
                                                       '0x4000' ):
                with open( '/sys/class/net/%s/bridge/%s' % ( br, key ) ) as f:
                    self.assertEqual( f.read().strip(), value, ( br, key ) )
        self.assertIn( 'drop', table )
        for switch in switches:
            with open( '/sys/class/net/%s/operstate' % switch ) as f:
                self.assertEqual( f.read().strip(), 'down', switch )
        self.assertFalse( os.path.exists( '/sys/class/net/uplinknat-eth0' ) )
        self.assertEqual( quietRun( 'docker inspect -f '
                                    '{{.HostConfig.NetworkMode}} mn.vps1'
                                    ).strip(), 'none' )
        self.assertEqual( set( re.findall( r'^\d+: ([^:@]+)', inNs(
            'mn.vps1', 'ip', '-o', 'link' ), re.M ) ), { 'lo', 'vps1-eth0' } )
        # A VM stand-in on each bridge, with an address of its network
        for name, ( _, br, switch ) in zip( VMS, LIBVIRT ):
            sub = server( switch ).network
            vm( name, '%s/24' % sub[ 20 ], str( sub[ 1 ] ) )
            sh( 'ip link set %s master %s' % ( name, br ) )
        # The bridge without the seal for the control: before listening()
        sh( 'ip link add %s type bridge' % BRIDGES[ 0 ] )
        sh( 'ip link set %s up' % BRIDGES[ 0 ] )
        # Run OpenWrt probes through the guest agent. The other nodes
        # can run the network probes in a host network namespace.
        nodes = [ 'appgw', 'internet', 'cgnhomegw', 'cpulimited', 'uplinknat',
                  'mn.dhcpdns', 'mn.vps1', 'mn.homepc', 'mn.cgnhomepc',
                  'internetinabox-web-1', 'internetinabox-worker-1' ] + list( VMS )
        # The lab inside works: each node reaches web, the end of the exit
        # reaches the router internet
        for name in nodes:
            addr = ( hop( 'uplinknat', 'internet', 4 ) if name == 'uplinknat'
                     else WEB[ 0 ] )
            self.assertTrue( until( lambda: ' 0% packet loss' in inNs(
                name, 'ping', '-n', '-c', '1', '-W', '2', addr ), 120 ),
                             ( name, addr ) )
        self.assertTrue( until( lambda: ' 0% packet loss' in self.gatewayCLI(
            'ping -c 1 -W 2 ' + WEB[ 0 ] ), 120 ) )
        self.assertEqual( dns( 'www.smallshop.example', 1 ), [ WEB[ 0 ] ] )
        self.assertIn( '198.18.82.10', service(
            'worker', 'getent ahostsv4 demo-notools.westcarrier.example' ) )
        # The outside: an address behind the default route of this
        # machine. Counter rules of this machine count each packet to it
        # or to the lab DNS server that leaves, one in uplinknat each packet
        # to it that reaches the end of the exit.
        outside = '192.88.99.1'
        uplink = re.search( r'dev (\S+)', quietRun(
            'ip route get ' + outside ) ).group( 1 )
        host = re.search( r'src (\S+)', quietRun(
            'ip route get ' + outside ) ).group( 1 )
        rules = [ 'POSTROUTING -o %s -d %s' % ( uplink, addr )
                  for addr in ( outside, '203.0.113.2' ) ]
        for rule in rules:
            sh( 'iptables -t mangle -A ' + rule )
        try:
            inNs( 'uplinknat', 'iptables', '-t', 'raw', '-A', 'PREROUTING',
                  '-d', outside )
            # The routes of each node, and NAT64 from IPv6
            for name in nodes:
                inNs( name, 'ping', '-n', '-c', '1', '-W', '1', outside )
                inNs( name, sys.executable, '-c', SEND, outside )
            self.assertIn( '100% packet loss', self.gatewayCLI(
                'ping -c 1 -W 1 ' + outside ) )
            self.gatewayCLI( 'nslookup example.org ' + outside )
            inNs( 'mn.cgnhomepc', 'ping', '-n', '-c', '1', '-W', '1',
                  nat64( outside ) )
            self.assertTrue( counted( inNs(
                'uplinknat', 'iptables', '-t', 'raw', '-v', '-x', '-n', '-L',
                'PREROUTING' ), outside ) )
            # Root in a node ignores its routes: frames from each node on a
            # device of this machine, to the device, to all and as
            # link-local multicast, which a bridge can pass up from a port.
            # Neither the outside nor a listener of this machine gets one.
            with listening() as listener:
                attackers = [ ( ns, ns + 'p', br )
                              for ns, ( _, br, _ ) in zip( VMS, LIBVIRT ) ]
                attackers += [
                    ( 'mn.homepc', 'homepc-eth0', LIBVIRT[ 0 ][ 1 ] ),
                    ( 'internetinabox-worker-1', 'eth0', 'cnet-inetbox0' ),
                    ( 'servergw', 'servergw-eth%d' % list( segments(
                        'servergw' ) ).index( 's4' ), 's4' ) ]
                for name, dev, target in attackers:
                    with open( '/sys/class/net/%s/address' % target ) as f:
                        mac = f.read().strip()
                    for dst in ( mac, 'ff:ff:ff:ff:ff:ff', '01:80:c2:00:00:00',
                                 '01:80:c2:00:00:02', '01:80:c2:00:00:0e' ):
                        for addr in host, outside:
                            out = inNs( name, sys.executable, '-c', FRAME,
                                        dev, dst, addr )
                            self.assertEqual( out, '', ( name, dst, addr ) )
                time.sleep( 2 )
                listener.settimeout( 0 )
                self.assertRaises( BlockingIOError, listener.recvfrom, 16 )
                # The listener works: the same frame from a VM stand-in on
                # a bridge without the seal reaches it. A firewall of this
                # machine that drops it fails the test.
                sh( 'ip link set %s master %s' % ( VMS[ 0 ], BRIDGES[ 0 ] ) )
                with open( '/sys/class/net/%s/address' % BRIDGES[ 0 ] ) as f:
                    mac = f.read().strip()
                inNs( VMS[ 0 ], sys.executable, '-c', FRAME, VMS[ 0 ] + 'p',
                      mac, host )
                listener.settimeout( 5 )
                self.assertEqual( listener.recvfrom( 16 )[ 1 ][ 0 ], str(
                    server( LIBVIRT[ 0 ][ 2 ] ).network[ 20 ] ) )
            # The DNS server of the lab and the DNS of Docker in a service
            # give no address of an outside name
            name = 'deb.debian.org'
            self.assertFalse( [ a for a in dns( name, 1 ) if re.fullmatch(
                r'[\d.]+', a ) ] )
            self.assertEqual( service( 'worker', 'getent ahostsv4 ' + name ),
                              '' )
            out = quietRun( 'iptables -t mangle -v -x -n -L POSTROUTING' )
            for addr in outside, '203.0.113.2':
                self.assertFalse( counted( out, addr ), out )
            # The counter works: this machine reaches the outside
            subprocess.call( [ 'ping', '-n', '-c', '1', '-W', '1', outside ],
                             stdout=subprocess.DEVNULL )
            self.assertTrue( counted( quietRun(
                'iptables -t mangle -v -x -n -L POSTROUTING' ), outside ) )
        finally:
            for rule in rules:
                sh( 'iptables -t mangle -D ' + rule )
        # SIGTERM stops all, as exit does in testScript()
        p.kill( signal.SIGTERM )
        p.expect( pexpect.EOF, timeout=300 )
        p.close()
        self.cli = None
        self.assertIn( 'internetinabox: stopped by signal 15', p.before )
        self.assertEqual( p.exitstatus, 1, p.before )
        self.assertNotIn( 'internetinabox', quietRun( 'nft list tables' ) )
        self.tearDown()
        self.assertEqual( hostState(), before )

    def testSealStp( self ):
        """seal() turns STP off: a bridge with STP on, as libvirt makes it,
           passes a frame to the STP group up to this machine before the
           rule of nftables. From a VM stand-in on a bridge with STP on,
           the frame reaches a listener of this machine only without the
           seal."""
        addrs = []
        for name, br, ( _, _, switch ) in zip( VMS, BRIDGES, LIBVIRT[ :2 ] ):
            sh( 'ip link add %s type bridge stp_state 1' % br )
            sh( 'ip link set %s up' % br )
            sub = server( switch ).network
            vm( name, '%s/24' % sub[ 20 ], str( sub[ 1 ] ) )
            sh( 'ip link set %s master %s' % ( name, br ) )
            addrs.append( str( sub[ 20 ] ) )
        seal( BRIDGES[ :1 ] )
        host = re.search( r'src (\S+)', quietRun(
            'ip route get 192.88.99.1' ) ).group( 1 )
        with listening() as listener:
            # The second frame, from the bridge without the seal, shows
            # that the listener works
            for name in VMS[ :2 ]:
                self.assertEqual( inNs( name, sys.executable, '-c', FRAME,
                                        name + 'p', '01:80:c2:00:00:00',
                                        host ), '' )
            listener.settimeout( 5 )
            self.assertEqual( listener.recvfrom( 16 )[ 1 ][ 0 ], addrs[ 1 ] )
            time.sleep( 2 )
            listener.settimeout( 0 )
            self.assertRaises( BlockingIOError, listener.recvfrom, 16 )

    def testLibvirtNoVirsh( self ):
        """With --libvirt and without virsh, the example ends with exit code
           1 and names virsh"""
        p = subprocess.run( [ sys.executable, os.path.join(
            SRC, 'internetinabox.py' ), '--libvirt' ],
                            env=dict( os.environ, PATH='/nonexistent' ),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, timeout=60 )
        self.assertEqual( p.returncode, 1, p.stdout )
        self.assertIn( '--libvirt needs libvirt, virsh is missing', p.stdout )

    @pytest.mark.slow
    @requiresKVM
    def testLibvirt( self ):
        """The script with --libvirt and a virsh stand-in. Ctrl-C during the
           start and SIGHUP at the prompt, with a Ctrl-C during the stop,
           remove the three networks and leave the machine as before"""
        before = settledState()
        # tearDown() stops a lab that still runs: it needs virsh
        tmp = tempfile.mkdtemp()
        self.addCleanup( shutil.rmtree, tmp )
        virsh = Path( tmp, 'virsh' )
        virsh.write_text( VIRSH )
        virsh.chmod( 0o755 )
        nets = Path( tmp, 'nets' )
        nets.mkdir()

        def start():
            p = self.cli = pexpect.spawn(
                sys.executable, [ os.path.join( SRC, 'internetinabox.py' ),
                                  '--libvirt' ],
                env=dict( os.environ, PATH=tmp + ':' + os.environ[ 'PATH' ] ),
                encoding='utf-8', timeout=600 )
            p.logfile_read = sys.stdout
            p.expect( 'the lab makes the libvirt networks' )
            return p

        def ended( p ):
            p.expect( pexpect.EOF, timeout=300 )
            p.close()
            self.cli = None
            calls = Path( tmp, 'log' ).read_text()
            for name, _, _ in LIBVIRT:
                for action in 'net-define', 'net-destroy', 'net-undefine':
                    self.assertIn( action + ' ' + name, calls )
            self.assertEqual( list( nets.iterdir() ), [], p.before )
            self.assertEqual( hostState(), before )
            Path( tmp, 'log' ).unlink()

        p = start()
        self.assertTrue( until( lambda: os.path.exists(
            '/sys/class/net/' + LIBVIRT[ -1 ][ 1 ] ), 60 ) )
        p.sendintr()
        ended( p )
        self.assertEqual( p.signalstatus, signal.SIGINT, p.before )
        self.assertNotIn( 'containernet>', p.before )
        p = start()
        p.expect( 'containernet>' )
        p.kill( signal.SIGHUP )
        p.expect( 'Stopping' )
        p.sendintr()
        ended( p )
        self.assertIn( 'internetinabox: stopped by signal 1', p.before )
        self.assertEqual( p.exitstatus, 1, p.before )

    def testLibvirtDeviceExists( self ):
        """With --libvirt, a device with the name of a bridge of the lab
           ends the example with exit code 1 before it makes anything, as
           without --libvirt. A virsh stand-in knows no network."""
        bridge = LIBVIRT[ 0 ][ 1 ]
        stub = tempfile.mkdtemp()
        virsh = os.path.join( stub, 'virsh' )
        with open( virsh, 'w' ) as f:
            # Only "virsh -c qemu:///system version" succeeds
            f.write( '#!/bin/sh\necho "$*" >> "$0.log"\n[ "$3" = version ]\n' )
        os.chmod( virsh, 0o755 )
        sh( 'ip link add %s type bridge' % bridge )
        try:
            p = subprocess.run( [ sys.executable, os.path.join(
                SRC, 'internetinabox.py' ), '--libvirt' ],
                                env=dict( os.environ, PATH=stub + ':' +
                                          os.environ[ 'PATH' ] ),
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                universal_newlines=True, timeout=300 )
            with open( virsh + '.log' ) as f:
                calls = f.read()
        finally:
            subprocess.call( [ 'ip', 'link', 'del', bridge ] )
            shutil.rmtree( stub )
        self.assertEqual( p.returncode, 1, p.stdout )
        self.assertIn( 'the device %s exists' % bridge, p.stdout )
        self.assertNotIn( 'net-define', calls )

    def example( self, env ):
        "Run the example with env, return its exit code and its output"
        p = subprocess.run( [ sys.executable, os.path.join(
            SRC, 'internetinabox.py' ) ], env=dict( os.environ, **env ),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            universal_newlines=True, timeout=300 )
        return p.returncode, p.stdout

    def testMirrorRefused( self ):
        """FRR_MIRROR or DEBIAN_MIRROR that is no plain http or https URL
           ends the example with exit code 1 before it makes anything. A
           newline would add a field such as Trusted to the apt sources.
           The device of a bridge of the lab stops an example that takes
           the value."""
        bridge = LIBVIRT[ 0 ][ 1 ]
        sh( 'ip link add %s type bridge' % bridge )
        self.addCleanup( subprocess.call, [ 'ip', 'link', 'del', bridge ] )
        for var in 'FRR_MIRROR', 'DEBIAN_MIRROR':
            for url in ( 'http://mirror.example/x\nTrusted: yes',
                         'http://mirror.example/x Trusted=yes',
                         'http://mirror.example/x#', 'http://mirror.example/&',
                         'http://mirror.example/x\\',
                         'ftp://mirror.example/x' ):
                with self.subTest( var=var, url=url ):
                    rc, out = self.example( { var: url } )
                    self.assertEqual( rc, 1, out )
                    self.assertIn( '%s must be a plain http or https URL'
                                   % var, out )

    def testLeftoverNetwork( self ):
        """The network of the Compose project that a SIGKILL
           left ends the example with exit code 1 and the command that
           removes it, before it makes anything"""
        sh( 'docker network create ' + APP )
        self.addCleanup( subprocess.call, [ 'docker', 'network', 'rm', APP ],
                         stdout=subprocess.DEVNULL )
        rc, out = self.example( {} )
        self.assertEqual( rc, 1, out )
        self.assertIn( 'the Docker network %s exists. Remove it with: docker '
                       'network rm %s' % ( APP, APP ), out )
        for _, bridge, _ in LIBVIRT:
            self.assertFalse( os.path.exists( '/sys/class/net/' + bridge ) )

    def testForeignLock( self ):
        "A user without privileges can neither hold nor imitate the lock."
        user = dict( user='nobody', group=65534, extra_groups=[], cwd='/',
                     text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE )
        code = ( 'import socket; s = socket.socket( socket.AF_UNIX, socket.SOCK_DGRAM ); '
                 's.bind( "\\0containernet-internetinabox" ); '
                 'print( "ready", flush=True ); input()' )
        with subprocess.Popen( [ '/usr/bin/python3', '-Ic', code ], **user ) as other:
            self.assertEqual( other.stdout.readline(), 'ready\n' )
            try:
                with box.labLock(), subprocess.Popen(
                        [ 'flock', '-n', '/run/containernet-internetinabox.lock',
                          'true' ], **user ) as flock:
                    self.assertIn( 'Permission denied', flock.communicate()[ 1 ] )
            finally:
                other.communicate( '\n' )

    def testConcurrentStart( self ):
        "A second start is refused even before the first creates a bridge."
        with box.labLock():
            rc, out = self.example( {} )
        self.assertEqual( rc, 1, out )
        self.assertIn( 'another instance is running', out )
        for _, bridge, _ in LIBVIRT:
            self.assertFalse( os.path.exists( '/sys/class/net/' + bridge ) )

    def testLeftoverTable( self ):
        """The table of nftables of --sealed that a SIGKILL left ends the
           example with exit code 1 and the command that removes it, before
           it makes anything: the table would seal the bridges of the lab"""
        sh( 'nft add table bridge ' + SEAL )
        rc, out = self.example( {} )
        self.assertEqual( rc, 1, out )
        self.assertIn( 'the table bridge %s of nftables exists. Remove it '
                       'with: nft delete table bridge %s' % ( SEAL, SEAL ),
                       out )
        for _, bridge, _ in LIBVIRT:
            self.assertFalse( os.path.exists( '/sys/class/net/' + bridge ) )

    def testRootsPrivate( self ):
        """Only root reaches the unpacked router image, also when an
           earlier start left it open: it has setuid programs and a tmp
           that each user can write"""
        with tempfile.TemporaryDirectory() as tmp, patch.object( box, 'ROOTS', tmp ):
            cache = Path( tmp, 'openwrt-test' )
            cache.mkdir()
            disk = cache / 'root.img'
            disk.write_bytes( b'keep' )
            image( SRC )
            self.assertEqual( os.stat( tmp ).st_mode & 0o777, 0o700 )
            os.chmod( tmp, 0o755 )
            image( SRC )
            self.assertEqual( os.stat( tmp ).st_mode & 0o777, 0o700 )
            self.assertEqual( disk.read_bytes(), b'keep' )


if __name__ == '__main__':
    unittest.main()
