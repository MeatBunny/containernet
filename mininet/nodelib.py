"""
Node Library for Mininet

This contains additional Node types which you may find to be useful.
"""

import json
import re
import socket
from contextlib import contextmanager
from ipaddress import ip_network
from time import sleep

from mininet.node import Node, Switch
from mininet.moduledeps import pathCheck
from mininet.util import errFail, quietRun, labGroup, netParse


class LinuxBridge( Switch ):
    "Linux Bridge (with optional spanning tree)"

    nextPrio = 100  # next bridge priority for spanning tree

    def __init__( self, name, stp=False, prio=None, **kwargs ):
        """stp: use spanning tree protocol? (default False)
           prio: optional explicit bridge priority for STP"""
        self.stp = stp
        if prio is not None:
            self.prio = prio
        else:
            self.prio = LinuxBridge.nextPrio
            LinuxBridge.nextPrio += 1
        Switch.__init__( self, name, **kwargs )

    def connected( self ):
        "Are we forwarding yet?"
        if self.stp:
            return 'forwarding' in self.cmd( 'ip -d link show master',
                                             self.deployed_name )
        else:
            return True

    def ownsBridge( self ):
        "Only delete a Linux bridge marked for this lab"
        dev = '/sys/class/net/' + self.deployed_name
        return self.cmd( 'test -d {0}/bridge && cat {0}/ifalias '
                         '{0}/netdev_group'.format( dev ) ).split() == [
                             'containernet', str( labGroup( self.lab ) ) ]

    def start( self, _controllers ):
        "Start Linux bridge"
        br = self.deployed_name
        if self.ownsBridge():
            self.cmd( 'ip link del', br )
        group = 'group %d' % labGroup( self.lab ) if self.lab else ''
        # Set the alias after creation. Some kernels ignore it on add.
        result = self.cmd( 'ip link add', br, group, 'type bridge &&',
                           'ip link set', br, 'alias containernet && echo created' )
        if result.strip() != 'created':
            raise Exception( 'Cannot create bridge %s: %s' % ( br, result ) )
        if self.stp:
            self.cmd( 'ip link set', br, 'type bridge priority', self.prio,
                      'stp_state 1' )
        for i in self.intfList():
            if self.ownsIntfName( i ):
                self.cmd( 'ip link set', i, 'master', br )
        for ipt in self.calls():
            self.cmd( ipt, '-C', self.rule(), '||', ipt, '-I', self.rule() )
        self.cmd( 'ip link set', br, 'up' )

    def stop( self, deleteIntfs=True ):
        """Stop Linux bridge
           deleteIntfs: delete interfaces? (True)"""
        if self.ownsBridge():
            self.cmd( 'ip link del', self.deployed_name )
        for ipt in 'iptables', 'ip6tables':
            self.cmd( ipt, '-D', self.rule(), '2>/dev/null' )
        super( LinuxBridge, self ).stop( deleteIntfs )

    def rule( self ):
        """The rule that accepts the frames inside the bridge, with a
           comment with the node name for iptables -C and -D"""
        return ( 'FORWARD -i {0} -o {0} -m comment --comment '
                 'mininet-lxbr:{1} -j ACCEPT'.format( self.deployed_name,
                                                      self.labName ) )

    @staticmethod
    def calls():
        """With br_netfilter, the frames inside a bridge pass iptables
           and ip6tables, where the FORWARD policy of Docker drops them.
           Return the commands of the tables that they pass."""
        found = []
        for ipt in 'iptables', 'ip6tables':
            try:
                with open( '/proc/sys/net/bridge/bridge-nf-call-' + ipt ) as f:
                    if f.read().strip() == '1':
                        found.append( ipt )
            except OSError:
                pass  # no br_netfilter
        return found

    def dpctl( self, *args ):
        "Run bridge command"
        return self.cmd( 'bridge', *args )

    @classmethod
    def setup( cls ):
        "Check dependencies"
        pathCheck( 'bridge', moduleName='iproute2' )


class LinuxRouter( Node ):
    """A Node that forwards IPv4 and IPv6 between its interfaces.
       terminate() puts the forwarding settings back"""

    keys = ( 'net.ipv4.ip_forward', 'net.ipv6.conf.all.forwarding' )

    def __init__( self, name, **params ):
        super( LinuxRouter, self ).__init__( name, **params )
        # A kernel without IPv6 has no IPv6 key: it stays out
        state = ( ( k, self.cmd( 'sysctl -n -e', k ).strip() )
                  for k in self.keys )
        self.forwardState = { k: v for k, v in state if v }
        self._forwarding = False

    # pylint: disable=arguments-differ
    def config( self, **params ):
        super( LinuxRouter, self ).config( **params )
        self._forwarding = True
        self.cmd( 'sysctl -qw', *( '%s=1' % k for k in self.forwardState ) )

    def terminate( self ):
        try:
            if self._forwarding:
                cmd = [ 'sysctl', '-qw' ] + [ '%s=%s' % kv for kv in self.forwardState.items() ]
                if not self.inNamespace:
                    errFail( cmd )
                elif self.shell and self.shell.poll() is None:
                    self.netPexec( cmd )
                self._forwarding = False
        finally:
            super( LinuxRouter, self ).terminate()


# The forwarding state of the machine before its first NAT
FORWARD = '/run/mininet-nat-forward'


@contextmanager
def natLock():
    """Hold the lock of the NATs of the machine, a socket with an abstract
       name that the kernel frees when the process ends. Wait for it."""
    with socket.socket( socket.AF_UNIX, socket.SOCK_DGRAM ) as lock:
        while True:
            try:
                lock.bind( '\0containernet-nat' )
                break
            except OSError:
                sleep( .1 )
        yield


class NAT( Node ):
    "NAT: Provides connectivity to external network"

    _managed = False

    def __init__( self, name, subnet='10.0/8',
                  localIntf=None, **params):
        """Start NAT/forwarding between Mininet and external network
           subnet: Mininet subnet (default 10.0/8)"""
        super( NAT, self ).__init__( name, **params )

        self.subnet = subnet
        self.localIntf = localIntf
        self.forwardState = self.cmd( 'sysctl -n net.ipv4.ip_forward' ).strip()
        self.trusted = False  # the lab side is in the firewalld zone trusted

    def rules( self ):
        """Return the NAT rules as ( table, add option, rule ) tuples.
           Each rule has a comment with the node name, so that iptables
           -C and -D find only the rules of this node. conntrack gives
           the nat table no packet that it marks INVALID, such as a TCP
           reset of an unknown connection: the second rule drops it, else
           it would leave with its address from the subnet."""
        intf, subnet = self.localIntf, self.subnet
        tag = '-m comment --comment mininet-nat:%s' % self.labName
        return [ ( 'filter', '-I', 'FORWARD -i %s -d %s %s -j DROP' %
                   ( intf, subnet, tag ) ),
                 ( 'filter', '-I', 'FORWARD -i %s -s %s -m conntrack '
                   '--ctstate INVALID %s -j DROP' % ( intf, subnet, tag ) ),
                 ( 'filter', '-A', 'FORWARD -i %s -s %s %s -j ACCEPT' %
                   ( intf, subnet, tag ) ),
                 ( 'filter', '-A', 'FORWARD -o %s -d %s %s -j ACCEPT' %
                   ( intf, subnet, tag ) ),
                 ( 'nat', '-A',
                   "POSTROUTING -s %s '!' -d %s %s -j MASQUERADE" %
                   ( subnet, subnet, tag ) ) ]

    def firewalldRuns( self ):
        """Is firewalld active? Ask systemd: without the daemon, each
           firewall-cmd waits 10 s for D-Bus."""
        return self.cmd( 'systemctl is-active firewalld 2>/dev/null'
                         ).strip() == 'active'

    def checkRange( self ):
        """Refuse the subnet when a device of another lab has a route for
           a range that overlaps it: the machine would have two routes"""
        subnet = ip_network( netParse( self.subnet ), strict=False )
        groups = { link[ 'ifname' ]: str( link.get( 'group', '' ) )
                   for link in json.loads( quietRun( 'ip -j link show' ) ) }
        bridges = quietRun( 'ovs-vsctl --timeout=1 list-br' ).split()
        for route in json.loads( quietRun( 'ip -4 -j route show' ) ):
            dev, dst = route.get( 'dev', '' ), route.get( 'dst', 'default' )
            if dst == 'default' or not ip_network( dst, strict=False ).overlaps( subnet ):
                continue
            group = groups.get( dev, '' )
            group = int( group ) if group.isdigit() else 0
            if dev in bridges:
                # A bridge of Open vSwitch with the mark of a lab
                ids = quietRun( 'ovs-vsctl --timeout=1 br-get-external-id '
                                + dev )
                lab = re.search( r'^containernet-lab=(\S+)$', ids, re.M )
                other = ( re.search( '^containernet=', ids, re.M ) and
                          ( lab.group( 1 ) if lab else '' ) != self.lab )
            elif group >> 16 == 0x636e:
                # A device in the group of a lab with an id
                other = group != labGroup( self.lab )
            else:
                # In a lab with an id, a device of a lab without one
                other = self.lab and re.search( r'.-eth\d+$', dev )
            if other:
                raise Exception(
                    '%s: the device %s of another lab has a route for %s, '
                    'which overlaps the range %s of this lab. Give this lab '
                    'another ipBase' % ( self.name, dev, dst, self.subnet ) )

    # pylint: disable=arguments-differ
    def config( self, **params ):
        """Configure the NAT and iptables"""

        if not self.localIntf:
            self.localIntf = self.defaultIntf()
        # Else two NATs that start at once both pass the range check
        with natLock():
            if not self.inNamespace:
                self.checkRange()
                # The first NAT of the machine keeps the forwarding state
                # of before for the last one to stop
                self.forwardState = self.cmd(
                    'iptables -t nat -S POSTROUTING | grep -q mininet-nat: '
                    '|| sysctl -n net.ipv4.ip_forward > {0}; cat {0} '
                    '2>/dev/null || sysctl -n net.ipv4.ip_forward'
                    .format( FORWARD ) ).strip()

            super( NAT, self).config( **params )

            # Install NAT rules. config() runs again when build() configures
            # the hosts after configDefault(), so add only the missing rules.
            for table, add, rule in self.rules():
                self.cmd( 'iptables -t', table, '-C', rule,
                          '|| iptables -t', table, add, rule )

        # firewalld filters in a table of its own: it forwards a packet
        # from an interface outside of its zones only to the interfaces of
        # its default zone. Put the lab side into the zone trusted for the
        # time of the lab, as the rules above open the forwarding. Only an
        # interface that the NAT put there leaves the zone at the stop.
        # In a namespace of its own, the lab side is no interface of the
        # machine, but firewall-cmd would reach the firewalld of the machine.
        if not self.trusted and not self.inNamespace and self.firewalldRuns():
            self.trusted = 'added' in self.cmd(
                'firewall-cmd -q --zone=trusted --query-interface={0}'
                ' 2>/dev/null || {{ firewall-cmd -q --zone=trusted'
                ' --add-interface={0} 2>/dev/null && echo added; }}'
                .format( self.localIntf ) )

        # Instruct the kernel to perform forwarding
        self.cmd( 'sysctl net.ipv4.ip_forward=1' )

    def terminate( self ):
        "Stop NAT/forwarding between Mininet and external network"
        if self.trusted and self.firewalldRuns():
            self.cmd( 'firewall-cmd -q --zone=trusted --remove-interface=%s'
                      ' 2>/dev/null' % self.localIntf )
        self.trusted = False
        with natLock():
            # Remove NAT rules
            for table, _add, rule in self.rules():
                self.cmd( 'iptables -t', table, '-D', rule )
            # Put the forwarding state back, unless another NAT needs it
            self.cmd( 'iptables -t nat -S POSTROUTING | grep -q mininet-nat:'
                      ' || sysctl net.ipv4.ip_forward=%s' % self.forwardState )
        super( NAT, self ).terminate()
