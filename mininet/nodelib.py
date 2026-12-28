"""
Node Library for Mininet

This contains additional Node types which you may find to be useful.
"""

import json
import re
import shlex
from ipaddress import ip_network

from mininet.firewall import ( BRIDGE_TABLES, NAT_TABLES, IP_FORWARD, ZONE, cleanFirewall,
                               firewalldRuns, natLock, registerNat, removeRules, restore )
from mininet.teardown import attempt, checked, raiseFailures
from mininet.node import Node, Switch
from mininet.moduledeps import pathCheck
from mininet.util import quietRun, labGroup, netParse


class LinuxBridge( Switch ):
    "Linux Bridge (with optional spanning tree)"

    nextPrio = 100  # next bridge priority for spanning tree
    started = False  # True from start() to stop()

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
        if not self.netAlive():
            return False
        links = checked( [ 'ip', '-j', '-d', '-N', 'link', 'show' ], self.netRun )
        return any( d.get( 'ifname' ) == self.deployed_name and
                    d.get( 'linkinfo', {} ).get( 'info_kind' ) == 'bridge' and
                    d.get( 'ifalias' ) == 'containernet' and
                    str( d.get( 'group', 0 ) ) == str( labGroup( self.lab ) )
                    for d in json.loads( links ) )

    def _removeBridge( self ):
        if self.ownsBridge():
            checked( [ 'ip', 'link', 'del', self.deployed_name ], self.netRun )
            if self.ownsBridge():
                raise RuntimeError( 'Bridge remains: ' + self.deployed_name )
        self.started = False

    def attach( self, intf ):
        "Connect a data port"
        checked( [ 'ip', 'link', 'set', str( intf ), 'master', self.deployed_name ],
                 self.netRun )

    def start( self, _controllers ):
        "Start Linux bridge"
        br = self.deployed_name
        self._removeBridge()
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
            if i is not self.controlIntf:
                self.attach( i )
        calls = self.calls()
        for ipt in calls:
            self.cmd( ipt, '-C', self.rule(), '||', ipt, '-I', self.rule() )
        if calls and not self.inNamespace and firewalldRuns():
            # firewalld rejects the frames of a bridge that is in no zone
            checked( ZONE + [ '-q', '--add-interface=' + br ] )
        self.cmd( 'ip link set', br, 'up' )
        self.started = True

    def stop( self, deleteIntfs=True ):
        """Stop Linux bridge
           deleteIntfs: delete interfaces? (True)"""
        errors = []
        attempt( errors, self._removeBridge )
        if self.netAlive():
            attempt( errors, removeRules, BRIDGE_TABLES,
                     lambda tag: tag == 'mininet-lxbr:' + self.labName, self.netRun )
        attempt( errors, super().stop, deleteIntfs )
        raiseFailures( errors )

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
        state = ( ( k, checked( [ 'sysctl', '-n', '-e', k ], self.netRun ).strip() )
                  for k in self.keys )
        self.forwardState = { k: v for k, v in state if v }
        self._forwarding = False

    def addIntf( self, intf, *args, **kwargs ):
        """The router looks for its neighbors from its link-local addresses.
           Turn off their duplicate check, which takes 1 to 2 seconds"""
        super().addIntf( intf, *args, **kwargs )
        if self.inNamespace or intf.link:  # not a device of the machine
            checked( [ 'sysctl', '-e', '-qw', 'net/ipv6/conf/%s/accept_dad=0' % intf ],
                     self.netRun )

    # pylint: disable=arguments-differ
    def config( self, **params ):
        super( LinuxRouter, self ).config( **params )
        self._forwarding = True
        self.cmd( 'sysctl -qw', *( '%s=1' % k for k in self.forwardState ) )

    def terminate( self ):
        if self._forwarding and self.netAlive():
            restore( self.forwardState, self.netRun )
            self._forwarding = False
        super().terminate()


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
        self.forwardState = checked( [ 'sysctl', '-n', IP_FORWARD ], self.netRun ).strip()
        self._configured = False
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
            super().config( **params )
            self._configured = True
            if not self.inNamespace:
                self.forwardState, self.trusted = registerNat( self.labName, str( self.localIntf ) )
            # build() can call config() again after configDefault().
            for table, add, rule in self.rules():
                cmd = [ 'iptables', '-t', table ]
                args = shlex.split( rule )
                if self.netRun( cmd + [ '-C', *args ] )[ 2 ]:
                    checked( cmd + [ add, *args ], self.netRun )
            checked( [ 'sysctl', '-qw', IP_FORWARD + '=1' ], self.netRun )

    def terminate( self ):
        "Stop NAT/forwarding between Mininet and external network"
        if self._configured:
            def mine( tag ):
                return tag == 'mininet-nat:' + self.labName

            if not self.inNamespace:
                cleanFirewall( mine )
            elif self.netAlive():
                removeRules( NAT_TABLES, mine, self.netRun )
                restore( { IP_FORWARD: self.forwardState }, self.netRun )
            self.trusted = self._configured = False
        super().terminate()
