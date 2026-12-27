"""

    Mininet: A simple networking testbed for OpenFlow/SDN!

author: Bob Lantz (rlantz@cs.stanford.edu)
author: Brandon Heller (brandonh@stanford.edu)

Mininet creates scalable OpenFlow test networks by using
process-based virtualization and network namespaces.

Simulated hosts are created as processes in separate network
namespaces. This allows a complete OpenFlow network to be simulated on
top of a single Linux kernel.

Each host has:

A virtual console (pipes to a shell)
A virtual interfaces (half of a veth pair)
A parent shell (and possibly some child processes) in a namespace

Hosts have a network interface which is configured via ip
link/etc.

The switches are Open vSwitch bridges (openvswitch.org) or Linux
bridges. The controller and the switches are processes in the root
namespace. Each switch port is one side of a veth pair; the other side
resides in the host namespace. The switches connect to the controller
via the loopback interface.

Consistent, straightforward naming is important in order to easily
identify hosts, switches and controllers, both from the CLI and
from program code. Interfaces are named to make it easy to identify
which interfaces belong to which node.

The basic naming scheme is as follows:

    Host nodes are named h1-hN
    Switch nodes are named s1-sN
    Controller nodes are named c0-cN
    Interfaces are named {nodename}-eth0 .. {nodename}-ethN
    (a shorter name for a long node name, see canonicalIntfName())

Note: If the network topology is created using mininet.topo, then
node numbers are unique among hosts and switches (e.g. we have
h1..hN and SN..SN+M) and also correspond to their default IP addresses
of 10.x.y.z/8 where x.y.z is the base-256 representation of N for
hN. This mapping allows easy determination of a node's IP
address from its name, e.g. h1 -> 10.0.0.1, h257 -> 10.0.1.1.

Note also that 10.0.0.1 can often be written as 10.1 for short, e.g.
"ping 10.1" is equivalent to "ping 10.0.0.1".

Currently we wrap the entire network in a 'mininet' object, which
constructs a simulated network based on a network topology created
using a topology object (e.g. LinearTopo) from mininet.topo or
mininet.topolib, and a Controller which the switches will connect
to. Several configuration options are provided for functions such as
automatically setting MAC addresses, populating the ARP table, or
even running a set of terminals to allow direct interaction with nodes.

After the network is created, it can be started using start(), and a
variety of useful tasks maybe performed, including basic connectivity
and bandwidth tests and running the mininet CLI.

Once the network is up and running, test code can easily get access
to host and switch objects which can then be used for arbitrary
experiments, typically involving running a series of commands on the
hosts.

After all desired tests or activities have been completed, the stop()
method may be called to shut down the network.

"""

import errno
import os
import re
import select
import random

from contextlib import ExitStack
from sys import exit  # pylint: disable=redefined-builtin
from time import sleep, monotonic
from itertools import chain, groupby
from math import ceil

import docker

from mininet.cli import CLI
from mininet.log import info, error, debug, output, warn
from mininet.node import ( Node, Docker, Host, OVSKernelSwitch,
                           DefaultController, Controller, OVSSwitch, createNode )
from mininet.nodelib import NAT, LinuxBridge
from mininet.vm import CloudHypervisor, MicroVM, QEMU, VM, VMIntf
from mininet.link import Link, Intf, OVSIntf
from mininet.util import ( quietRun, errRun, errFail, fixLimits, numCores,
                           ensureRoot, macColonHex, netParse,
                           ipAdd, waitListening, checkLab, lockLab,
                           deleteLink, ifindex, labGroup )
from mininet.teardown import attempt, raiseFailures
from mininet.term import cleanUpScreens, makeTerms

# The only version: mn --version, mnexec -v and the version of the package
VERSION = "4.0.0b2"
CONTAINERNET_VERSION = VERSION

class Mininet:
    "Network emulation with hosts spawned in network namespaces."

    # pylint: disable=too-many-arguments
    def __init__(self, topo=None, switch=OVSKernelSwitch, host=Host,
                 controller=DefaultController, link=Link, intf=Intf,
                 build=True, xterms=False, cleanup=False, ipBase='10.0.0.0/8',
                 autoSetMacs=False, autoStaticArp=False, autoPinCpus=False,
                 listenPort=None, waitConnected=False, lab=None ):
        """Create Mininet object.
           topo: Topo (topology) object or None
           switch: default Switch class
           host: default Host class/constructor
           controller: default Controller class/constructor
           link: default Link class/constructor
           intf: default Intf class/constructor
           ipBase: base IP address for hosts,
           build: build now from topo?
           xterms: if build now, spawn xterms?
           cleanup: obsolete, use mininet.clean.cleanup() explicitly
           autoSetMacs: set MAC addrs automatically like IP addresses?
           autoStaticArp: set all-pairs static MAC addrs?
           autoPinCpus: pin local hosts to (real) cores?
           listenPort: base listening port to open; will be incremented for
               each additional switch in the net
           waitConnected: wait for switches to Connect?
               (False; True/None=wait indefinitely; time(s)=timed wait)
           lab: the id of the lab, two characters of a-z and 0-9, or
               empty. It goes into each name of the lab that the machine
               sees, so that several labs run on one machine. None: the
               environment variable CONTAINERNET_LAB, else empty"""
        if cleanup:
            raise ValueError( 'cleanup=True is obsolete. Call '
                              'mininet.clean.cleanup( lab ) explicitly.' )
        if lab is None:
            lab = os.environ.get( 'CONTAINERNET_LAB', '' )
        self.lab = checkLab( lab )
        self._owner = object()  # Even two unnamed networks need separate groups.
        # A second lab with this id raises LabInUse before it creates anything
        self.labLock = lockLab( lab ) if lab else None
        self.topo = topo
        self.switch = switch
        self.host = host
        self.controller = controller
        self.link = link
        self.intf = intf
        self.ipBase = ipBase
        self.ipBaseNum, self.prefixLen = netParse( self.ipBase )
        hostIP = ( 0xffffffff >> self.prefixLen ) & self.ipBaseNum
        # Start for address allocation
        self.nextIP = hostIP if hostIP > 0 else 1
        self.xterms = xterms
        self.autoSetMacs = autoSetMacs
        self.autoStaticArp = autoStaticArp
        self.autoPinCpus = autoPinCpus
        self.numCores = numCores()
        self.nextCore = 0  # index in the delegated CPU set
        self.listenPort = listenPort
        self.waitConn = waitConnected

        self.hosts = []
        self.switches = []
        self.controllers = []
        self.links = []

        self.nameToNode = {}  # name to Node (Host/Switch) objects

        self.terms = []  # list of spawned xterm processes
        self.stopped = False
        self._finished = set()
        self._natRoutes = {}  # host to the default route that addNAT() gives it

        Mininet.init()  # Initialize Mininet if necessary

        self.built = False
        if topo and build:
            try:
                self.build()
            except BaseException:
                # The caller gets no object to stop.
                try:
                    self.stop()
                except Exception as exc:
                    error( 'Cleanup after failed build: %s\n' % exc )
                finally:
                    if self.labLock:
                        self.labLock.close()
                raise

    def waitConnected( self, timeout=None, delay=.1 ):
        """wait for each switch to connect to a controller
           timeout: time to wait, or None or True to wait indefinitely
           delay: seconds to sleep per iteration
           returns: True if all switches are connected"""
        info( '*** Waiting for switches to connect\n' )
        start = monotonic()
        remaining = list( self.switches )
        # False: 0s timeout; None: wait forever (preserve 2.2 behavior)
        if isinstance( timeout, bool ):
            timeout = None if timeout else 0
        while True:
            for switch in tuple( remaining ):
                if switch.connected():
                    info( '%s ' % switch )
                    remaining.remove( switch )
            if not remaining:
                info( '\n' )
                return True
            if timeout is not None and monotonic() - start >= timeout:
                break
            sleep( delay )
        warn( 'Timed out after %d seconds\n' % ( monotonic() - start ) )
        for switch in tuple( remaining ):
            if not switch.connected():
                warn( 'Warning: %s is not connected to a controller\n'
                      % switch.name )
            else:
                remaining.remove( switch )
        return not remaining

    def getNextIp( self ):
        "Take the next address of ipBase, with its prefix length"
        ip = ipAdd( self.nextIP,
                    ipBaseNum=self.ipBaseNum,
                    prefixLen=self.prefixLen ) + '/%s' % self.prefixLen
        self.nextIP += 1
        return ip

    def _checkActive( self ):
        if self.stopped:
            raise RuntimeError( 'This network has stopped. Create a new network.' )

    def _checkLab( self, lab ):
        if lab != self.lab:
            raise ValueError( 'Node lab %r differs from network lab %r' %
                              ( lab, self.lab ) )

    def _nodeParams( self, name, params ):
        "Check ownership before invoking a factory or allocating addresses."
        self._checkActive()
        self._checkLab( params.get( 'lab', self.lab ) )
        if name in self.nameToNode:
            raise ValueError( 'Duplicate node ' + name )
        if self.lab:
            params[ 'lab' ] = self.lab

    def addHost( self, name, cls=None, **params ):
        """Add host.
           name: name of host to add
           cls: custom host class/constructor (optional)
           params: parameters for host
           returns: added host"""
        self._nodeParams( name, params )
        # Default IP and MAC addresses
        # A factory may register another host before it returns.
        address = self.nextIP
        defaults = {}
        if 'ip' in params:
            # Its place stays free, so that the other hosts keep their addresses
            self.nextIP += 1
        else:
            defaults[ 'ip' ] = self.getNextIp()
        if self.autoSetMacs:
            defaults[ 'mac' ] = macColonHex( address )
        auto = { k: v for k, v in defaults.items() if k not in params }
        defaults.update( params )
        if not cls:
            cls = self.host
        pin = self.autoPinCpus and 'cores' not in params
        try:
            h = createNode( self, cls, name, _autoPin=pin, **defaults )
        except BaseException:
            if self.nextIP == address + 1:
                self.nextIP = address
            raise
        if isinstance( h, VM ):
            h.autoIP = 'ip' not in params
        h.auto = auto
        self.hosts.append( h )
        self.nameToNode[ name ] = h
        return h

    def removeHost( self, name, **params ):
        "Remove a host by name or by its original object."
        h = self.nameToNode.get( name ) if isinstance( name, str ) else name
        if h is None:
            error( "Host: %s not found. Cannot remove it.\n" % name )
            return False
        if not any( h is host for host in self.hosts ):
            return False
        self.delHost( h )
        return h not in self.hosts

    def delNode( self, node, nodes=None):
        """Delete node
           node: node to delete
           nodes: optional list to delete from (e.g. self.hosts)"""
        for group in self.hosts, self.switches, self.controllers:
            if ( ( nodes is None or nodes is group ) and
                 self.nameToNode.get( node.name ) is node and node in group ):
                nodes = group
                break
        else:
            raise ValueError( 'Node does not belong to this network' )
        errors = []
        for link in list( self.links ):
            if any( i and i.node is node for i in ( link.intf1, link.intf2 ) ):
                attempt( errors, self.delLink, link )
        raiseFailures( errors )
        if node.stop( deleteIntfs=True ) is False:
            return
        if nodes is self.switches:
            node.terminate()
        nodes.remove( node )
        del self.nameToNode[ node.name ]
        debug( 'Removed: %s\n' % node.name )

    def delHost( self, host ):
        "Delete a host"
        self.delNode( host, nodes=self.hosts )

    def addSwitch( self, name, cls=None, **params ):
        """Add switch.
           name: name of switch to add
           cls: custom switch class/constructor (optional)
           returns: added switch
           side effect: increments listenPort ivar .
           A derived dpid that another switch has becomes a hash of the
           name, an explicit one raises an exception."""
        self._nodeParams( name, params )
        defaults = { 'listenPort': self.listenPort, 'inNamespace': False }
        defaults.update( params )
        if not cls:
            cls = self.switch
        sw = createNode( self, cls, name, **defaults )
        # Two switches of the network never share a datapath id
        others = { int( s.dpid, 16 ): s for s in self.switches }
        n = 0
        while int( sw.dpid, 16 ) in others:
            if params.get( 'dpid' ):
                sw.terminate()
                raise Exception( 'addSwitch: %s has the dpid %s of the switch '
                                 '%s' % ( name, sw.dpid,
                                          others[ int( sw.dpid, 16 ) ] ) )
            # A derived id: the next id from the hash of the name
            sw.dpid = sw.hashDpid( n )
            n += 1
        if self.listenPort:
            self.listenPort += 1
        self.switches.append( sw )
        self.nameToNode[ name ] = sw
        return sw

    def delSwitch( self, switch ):
        "Delete a switch"
        self.delNode( switch, nodes=self.switches )

    def addController( self, name='c0', controller=None, **params ):
        """Add controller.
           controller: Controller class"""
        self._nodeParams( name.name if isinstance( name, Controller ) else name, params )
        # createNode() gives the lab also to a factory that takes only a name
        params.pop( 'lab', None )
        # Get controller class
        if not controller:
            controller = self.controller
        # Construct new controller if one is not given
        if isinstance( name, Controller ):
            controller_new = name
            self._checkLab( controller_new.lab )
            # Pylint thinks controller is a str()
            # pylint: disable=maybe-no-member
            name = controller_new.name
            # pylint: enable=maybe-no-member
        else:
            controller_new = createNode( self, controller, name, **params )
        # Add new controller to net
        if controller_new:  # allow controller-less setups
            self.controllers.append( controller_new )
            self.nameToNode[ name ] = controller_new
        return controller_new

    def delController( self, controller ):
        """Delete a controller
           Warning - does not reconfigure switches, so they
           may still attempt to connect to it!"""
        self.delNode( controller, nodes=self.controllers )

    def addNAT( self, name='nat0', connect=True, inNamespace=False,
                **params):
        """Add a NAT to the Mininet network
           name: name of NAT node
           connect: switch to connect to | True (s1) | None
           inNamespace: create in a network namespace
           params: other NAT node params, notably:
               ip: used as default gateway address
           A host with its own defaultRoute keeps it"""
        nat = self.addHost( name, cls=NAT, inNamespace=inNamespace,
                            subnet=self.ipBase, **params )
        # find first switch and create link
        if connect:
            if not isinstance( connect, Node ):
                # Use first switch if not specified
                connect = self.switches[ 0 ]
            # Connect the nat to the switch
            self.addLink( nat, connect )
            # Set the default route on hosts
            route = 'via ' + nat.params[ 'ip' ].split('/')[ 0 ]
            for host in self.hosts:
                # A defaultRoute= of the user stays, the route of an earlier NAT does not
                own = host.params.get( 'defaultRoute' ) and host not in self._natRoutes
                if host is nat or not host.inNamespace or own:
                    continue
                self._natRoutes[ host ] = route
                # Else build() sets the route after the address
                if self.built:
                    self._setNatRoute( host )
        return nat

    def _setNatRoute( self, host ):
        "Set the route to the NAT now and in each later configDefault()"
        try:
            host.setDefaultRoute( self._natRoutes[ host ] )
        except NotImplementedError as exc:  # a VM, see VM.setDefaultRoute()
            error( '%s: cannot set the default route: %s\n' % ( host.name, exc ) )
        else:
            host.params[ 'defaultRoute' ] = self._natRoutes[ host ]

    # BL: We now have four ways to look up nodes
    # This may (should?) be cleaned up in the future.
    def getNodeByName( self, *args ):
        "Return node(s) with given name(s)"
        if len( args ) == 1:
            return self.nameToNode[ args[ 0 ] ]
        return [ self.nameToNode[ n ] for n in args ]

    def get( self, *args ):
        "Convenience alias for getNodeByName"
        return self.getNodeByName( *args )

    # Even more convenient syntax for node lookup and iteration
    def __getitem__( self, key ):
        "net[ name ] operator: Return node with given name"
        return self.nameToNode[ key ]

    def __delitem__( self, key ):
        "del net[ name ] operator - delete node with given name"
        self.delNode( self.nameToNode[ key ] )

    def __iter__( self ):
        "return iterator over node names"
        for node in chain( self.hosts, self.switches, self.controllers ):
            yield node.name

    def __len__( self ):
        "returns number of nodes in net"
        return ( len( self.hosts ) + len( self.switches ) +
                 len( self.controllers ) )

    def __contains__( self, item ):
        "returns True if net contains named node"
        return item in self.nameToNode

    def keys( self ):
        "return a list of all node names or net's keys"
        return list( self )

    def values( self ):
        "return a list of all nodes or net's values"
        return [ self[name] for name in self ]

    def items( self ):
        "return (key,value) tuple list for every node in net"
        return zip( self.keys(), self.values() )

    @staticmethod
    def randMac():
        "Return a random, non-multicast MAC address"
        return macColonHex( random.randint(1, 2**48 - 1) & 0xfeffffffffff |
                            0x020000000000 )

    def addLink( self, node1, node2, port1=None, port2=None,
                 cls=None, **params ):
        """"Add a link from node1 to node2
            node1: source node (or name)
            node2: dest node (or name)
            port1: source port (optional)
            port2: dest port (optional)
            cls: link class (optional)
            params: additional link params (optional)
            returns: link object"""
        self._checkActive()
        # Accept node objects or names
        node1 = node1 if not isinstance( node1, str ) else self[ node1 ]
        node2 = node2 if not isinstance( node2, str ) else self[ node2 ]
        options = dict( params )
        # Port is optional
        if port1 is not None:
            options.setdefault( 'port1', port1 )
        if port2 is not None:
            options.setdefault( 'port2', port2 )
        if self.intf is not None:
            options.setdefault( 'intf', self.intf )
        for side, node in ( ( '1', node1 ), ( '2', node2 ) ):
            if isinstance( node, VM ):
                options[ 'cls' + side ] = VMIntf
                end = dict( options.get( 'params' + side ) or {} )
                port = options.get( 'port' + side, end.get( 'port', node.newPort() ) )
                if not node.intfs:
                    if node.params.get( 'mac' ):
                        options.setdefault( 'addr' + side, node.params[ 'mac' ] )
                    if node.autoIP and 'ip' not in end and 'ip' not in options:
                        end[ '_autoIP' ] = True
                    end.setdefault( 'ip', node.params.get( 'ip' ) )
                    if 'mtu' in node.params:
                        end.setdefault( 'mtu', node.params[ 'mtu' ] )
                    options[ 'params' + side ] = end
                mac = options.setdefault( 'addr' + side, node.guestMac( port ) )
                node._checkMac( mac )
        # Set default MAC - this should probably be in Link
        macs = self.randMac(), self.randMac()
        options.setdefault( 'addr1', macs[ 0 ] )
        options.setdefault( 'addr2', macs[ 1 ] )
        cls = self.link if cls is None else cls
        link = cls( node1, node2, **options )
        link.intf1.randMAC, link.intf2.randMAC = macs
        self.links.append( link )
        try:
            # A running switch needs its port before the guest sees the NIC.
            for intf in ( link.intf1, link.intf2 ):
                node = intf.node
                if isinstance( node, ( OVSSwitch, LinuxBridge ) ) and node.started:
                    node.attach( intf )
            for intf in ( link.intf1, link.intf2 ):
                node = intf.node
                if isinstance( node, VM ) and node.process:
                    node.attachNIC( intf )
        except BaseException:
            self.delLink( link )
            raise
        return link

    def removeLink(self, link=None, node1=None, node2=None):
        """
        Removes a link. Can either be specified by link object,
        or the nodes the link connects.
        """
        if link is None:
            if isinstance( node1, str ):
                try:
                    node1 = self.get(node1)
                except Exception:
                    error("Host: %s not found.\n" % node1)
            if isinstance( node2, str ):
                try:
                    node2 = self.get(node2)
                except Exception:
                    error("Host: %s not found.\n" % node2)
            # try to find link by nodes
            link = next( iter( self.linksBetween( node1, node2 ) ), None )
        if link is None:
            error("Couldn't find link to be removed.\n")
            return
        self.delLink( link )

    def delLink( self, link ):
        "Remove a link from this network"
        if not any( link is current for current in self.links ):
            raise ValueError( 'Link does not belong to this network' )
        for intf in ( link.intf1, link.intf2 ):
            if intf and isinstance( intf.node, VM ):
                intf.node.detachNIC( intf )
        link.delete()
        self.links.remove( link )

    def linksBetween( self, node1, node2 ):
        "Return Links between node1 and node2"
        return [ link for link in self.links
                 if link.intf1 and link.intf2 and ( node1, node2 ) in (
                     ( link.intf1.node, link.intf2.node ),
                     ( link.intf2.node, link.intf1.node ) ) ]

    def delLinkBetween( self, node1, node2, index=0, allLinks=False ):
        """Delete link(s) between node1 and node2
           index: index of link to delete if multiple links (0)
           allLinks: ignore index and delete all such links (False)
           returns: deleted link(s)"""
        links = self.linksBetween( node1, node2 )
        if not allLinks:
            links = [ links[ index ] ]
        for link in links:
            self.delLink( link )
        return links

    def configHosts( self ):
        "Configure a set of hosts."
        for host in self.hosts:
            info( host.name + ' ' )
            intf = host.defaultIntf()
            if intf:
                host.configDefault()
            else:
                # Don't configure nonexistent intf
                host.configDefault( ip=None, mac=None )
            if host in self._natRoutes:
                self._setNatRoute( host )
            # You're low priority, dude!
            # BL: do we want to do this here or not?
            # May not make sense if we have CPU lmiting...
            # quietRun( 'renice +18 -p ' + repr( host.pid ) )
            # This may not be the right place to do this, but
            # it needs to be done somewhere.
        info( '\n' )

    def buildFromTopo( self, topo=None ):
        """Build mininet from a topology object
           At the end of this function, everything should be connected
           and up."""

        self._checkActive()
        info( '*** Creating network\n' )

        if not self.controllers and self.controller:
            # Add a default controller
            info( '*** Adding controller\n' )
            classes = self.controller
            if not isinstance( classes, list ):
                classes = [ classes ]
            for i, cls in enumerate( classes ):
                # Allow Controller objects because nobody understands partial()
                if isinstance( cls, Controller ):
                    self.addController( cls )
                else:
                    self.addController( 'c%d' % i, cls )

        info( '*** Adding hosts:\n' )
        for hostName in topo.hosts():
            self.addHost( hostName, **topo.nodeInfo( hostName ) )
            info( hostName + ' ' )

        info( '\n*** Adding switches:\n' )
        for switchName in topo.switches():
            self.addSwitch( switchName, **topo.nodeInfo( switchName ) )
            info( switchName + ' ' )

        info( '\n*** Adding links:\n' )
        for srcName, dstName, params in topo.links(
                sort=True, withInfo=True ):
            self.addLink( **params )
            info( '(%s, %s) ' % ( srcName, dstName ) )

        info( '\n' )

    def build( self ):
        "Build mininet."
        self._checkActive()
        if self.topo:
            self.buildFromTopo( self.topo )
        info( '*** Configuring hosts\n' )
        self.configHosts()
        if self.xterms:
            self.startTerms()
        if self.autoStaticArp:
            self.staticArp()
        self.built = True

    def startTerms( self ):
        "Start a terminal for each node."
        self._checkActive()
        if 'DISPLAY' not in os.environ:
            error( "Error starting terms: Cannot connect to display\n" )
            return
        info( "*** Running terms on %s\n" % os.environ[ 'DISPLAY' ] )
        self.terms += makeTerms( self.controllers, 'controller' )
        self.terms += makeTerms( self.switches, 'switch' )
        self.terms += makeTerms( self.hosts, 'host' )

    def stopXterms( self ):
        "Kill each xterm, then the X11 tunnels and cookie files of the lab"
        errors = []
        for term in self.terms:
            attempt( errors, term.kill )
        attempt( errors, cleanUpScreens, self.lab )
        raiseFailures( errors )

    def staticArp( self ):
        "Add all-pairs ARP entries to remove the need to handle broadcast."
        for src in self.hosts:
            for dst in self.hosts:
                if src != dst:
                    src.setARP( ip=dst.IP(), mac=dst.MAC() )

    def start( self ):
        "Start controller and switches."
        self._checkActive()
        try:
            self._start()
        except BaseException:
            try:
                self.stop()
            except Exception as exc:
                error( 'Cleanup after failed startup: %s\n' % exc )
            raise

    def _start( self ):
        if not self.built:
            self.build()
        info( '*** Starting controller\n' )
        for controller in self.controllers:
            info( controller.name + ' ')
            controller.start()
        info( '\n' )
        info( '*** Starting %s switches\n' % len( self.switches ) )
        for switch in self.switches:
            info( switch.name + ' ')
            switch.start( self.controllers )
        for swclass, switches in groupby(
                sorted( self.switches,
                        key=lambda s: str( type( s ) ) ), type ):
            switches = tuple( switches )
            if hasattr( swclass, 'batchStartup' ):
                swclass.batchStartup( switches )
        info( '\n' )
        if self.waitConn:
            self.waitConnected( self.waitConn )

    def stop( self ):
        "Stop the controller(s), switches and hosts"
        # The nodes and links of a stopped network are gone
        if self.stopped:
            return
        failures = []
        finished = self._finished

        def finish( item, action ):
            "Leave failed work pending while independent cleanup continues"
            if item in finished:
                return
            try:
                if action() is False:
                    raise RuntimeError( 'Could not stop %s' % item )
                finished.add( item )
            except Exception as exc:
                failures.append( exc )

        info( '*** Stopping %i controllers\n' % len( self.controllers ) )
        for controller in self.controllers:
            info( controller.name + ' ' )
            finish( controller, controller.stop )
        info( '\n' )
        if self.terms:
            info( '*** Stopping %i terms\n' % len( self.terms ) )
            finish( self.stopXterms, self.stopXterms )
        # External pairs need no node shell. Keep failed pairs and the lab lock for retry.
        for _index, port in list( getattr( self, 'externals', {} ).values() ):
            finish( port, lambda: self._detachExternal( port.node, port ) )
        info( '*** Stopping %i links\n' % len( self.links ) )
        pending = set()
        for link in self.links:
            info( '.' )
            finish( link, link.stop )
            if link not in finished:
                # A retry still needs the shells at the two ends.
                pending.update( i.node for i in ( link.intf1, link.intf2 ) if i )
        info( '\n' )
        info( '*** Stopping %i switches\n' % len( self.switches ) )
        ready = [ s for s in self.switches
                  if s.stop not in finished and s not in pending ]
        ready.sort( key=lambda s: str( type( s ) ) )
        for swclass, switches in groupby( ready, type ):
            switches = tuple( switches )
            if hasattr( swclass, 'batchShutdown' ):
                try:
                    stopped = swclass.batchShutdown( switches )
                    finished.update( s.stop for s in stopped )
                except Exception as exc:
                    failures.append( exc )
                    if len( switches ) == 1:
                        continue
                    # A refused transaction may have blocked healthy bridges.
            for switch in switches:
                finish( switch.stop, switch.stop )
        # A batch can stop the bridges without closing their local shells.
        for switch in self.switches:
            if switch.stop in finished and switch.shell is not None:
                finish( switch, switch.terminate )
        info( '\n' )
        info( '*** Stopping %i hosts\n' % len( self.hosts ) )
        # A container that shares a namespace of another one comes later.
        # Podman refuses to remove the other one first.
        batch = []
        for host in reversed( self.hosts ):
            info( host.name + ' ' )
            if host in pending or host in finished:
                continue
            # VMs, containers and custom shutdown hooks retain their ordering.
            if ( host.cgroupPath and not host._terminated and
                 getattr( host.terminate, '__func__', None ) is Node.terminate ):
                finish( host._stopShell, host._stopShell )
                if host._stopShell in finished:
                    batch.append( host )
            else:
                finish( host, host.terminate )
        if batch:
            try:
                Node._releaseGroups( batch )
            except Exception as exc:
                # A stale or inaccessible group must not block its siblings.
                failures.append( exc )
                for host in batch:
                    finish( host, host._releaseGroup )
            else:
                finished.update( batch )
        raiseFailures( failures )
        self.stopped = True
        finished.clear()
        if self.labLock:
            self.labLock.close()
        info( '\n*** Done\n' )

    def run( self, test, *args, **kwargs ):
        "Perform a complete start/test/stop cycle."
        try:
            self.start()
            if test is not CLI:
                info( '*** Running test\n' )
            return test( *args, **kwargs )
        finally:
            self.stop()

    def monitor( self, hosts=None, timeoutms=-1 ):
        """Monitor a set of hosts (or all hosts by default),
           and return their output, a line at a time. When the output of
           a host ends (the shell of a Docker host ends with its exec),
           the rest of it comes, also without a newline, and the host
           leaves. The iterator ends when no host is left.
           hosts: (optional) set of hosts to monitor
           timeoutms: (optional) timeout value in ms
           returns: iterator which returns host, line"""
        if hosts is None:
            hosts = self.hosts
        poller = select.poll()
        fdToHost = {}
        for host in hosts:
            # Only input: the pty of a host is always ready for output.
            # The engine can close only its own side of the socket of a
            # Docker shell, which poll() reports as POLLRDHUP.
            poller.register( host.stdout, select.POLLIN | select.POLLRDHUP )
            fdToHost[ host.stdout.fileno() ] = host
        ended = ( select.POLLHUP | select.POLLRDHUP | select.POLLERR |
                  select.POLLNVAL )
        while fdToHost:
            for host in fdToHost.values():
                while '\n' in host.readbuf:
                    yield host, host.readline()
            ready = poller.poll( timeoutms )
            for fd, event in ready:
                host = fdToHost[ fd ]
                if isinstance( host, VM ) and host.waiting:
                    # A guest wakes the poller on completion. Its output is in the future.
                    poller.unregister( fd )
                    del fdToHost[ fd ]
                    for line in host.monitor().splitlines():
                        yield host, line
                    continue
                if event & ended:
                    poller.unregister( fd )
                    del fdToHost[ fd ]
                    # The rest of the output waits in the socket. A closed
                    # shell (POLLNVAL) has none.
                    rest = ''
                    try:
                        data = '' if event & select.POLLNVAL else host.read()
                        while data:
                            rest += data
                            data = host.read()
                    except OSError as exc:
                        # The pty of a process host ends with this error
                        if exc.errno != errno.EIO:
                            raise
                    lines = rest.split( '\n' )
                    if not lines[ -1 ]:
                        lines.pop()
                    for line in lines:
                        yield host, line
                elif event & select.POLLIN:
                    line = host.readline()
                    if line is not None:
                        yield host, line
            # Return if non-blocking
            if not ready and timeoutms >= 0:
                yield None, None

    # XXX These test methods should be moved out of this class.
    # Probably we should create a tests.py for them

    @staticmethod
    def _parsePing( pingOutput ):
        "Parse ping output and return packets sent, received."
        # Check for downed link
        if 'connect: Network is unreachable' in pingOutput:
            return 1, 0
        r = r'(\d+) packets transmitted, (\d+)( packets)? received'
        m = re.search( r, pingOutput )
        if m is None:
            error( '*** Error: could not parse ping output: %s\n' %
                   pingOutput )
            return 1, 0
        sent, received = int( m.group( 1 ) ), int( m.group( 2 ) )
        return sent, received

    def ping( self, hosts=None, timeout=None, manualdestip=None ):
        """Ping between all specified hosts.
           hosts: list of hosts
           timeout: time to wait for a response, as string
           manualdestip: sends pings from each h in hosts to manualdestip
           returns: ploss packet loss percentage"""
        # should we check if running?
        packets = 0
        lost = 0
        ploss = None
        if not hosts:
            hosts = self.hosts
            output( '*** Ping: testing ping reachability\n' )
        for node in hosts:
            output( '%s -> ' % node.name )
            if manualdestip is not None:
                opts = ''
                if timeout:
                    opts = '-W %s' % timeout
                result = node.cmd( 'LANG=c ping -c1 %s %s' %
                                   (opts, manualdestip) )
                sent, received = self._parsePing( result )
                packets += sent
                if received > sent:
                    error( '*** Error: received too many packets' )
                    error( '%s' % result )
                    node.cmdPrint( 'ip route' )
                    exit( 1 )
                lost += sent - received
                output( ( '%s ' % manualdestip ) if received else 'X ' )
            else:
                for dest in hosts:
                    if node != dest:
                        opts = ''
                        if timeout:
                            opts = '-W %s' % timeout
                        if dest.intfs:
                            result = node.cmd( 'LANG=C ping -c1 %s %s' %
                                                (opts, dest.IP()) )
                            sent, received = self._parsePing( result )
                        else:
                            sent, received = 0, 0
                        packets += sent
                        if received > sent:
                            error( '*** Error: received too many packets' )
                            error( '%s' % result )
                            node.cmdPrint( 'ip route' )
                            exit( 1 )
                        lost += sent - received
                        output( ( '%s ' % dest.name ) if received else 'X ' )
            output( '\n' )
        if packets > 0:
            ploss = 100.0 * lost / packets
            received = packets - lost
            output( "*** Results: %g%% dropped (%d/%d received)\n" %
                    ( ploss, received, packets ) )
        else:
            ploss = 0
            output( "*** Warning: No packets sent\n" )
        return ploss

    @staticmethod
    def _parsePingFull( pingOutput ):
        "Parse ping output and return all data."
        errorTuple = (1, 0, 0, 0, 0, 0)
        # Check for downed link
        r = r'[uU]nreachable'
        m = re.search( r, pingOutput )
        if m is not None:
            return errorTuple
        r = r'(\d+) packets transmitted, (\d+)( packets)? received'
        m = re.search( r, pingOutput )
        if m is None:
            error( '*** Error: could not parse ping output: %s\n' %
                   pingOutput )
            return errorTuple
        sent, received = int( m.group( 1 ) ), int( m.group( 2 ) )
        # The ping of BusyBox: round-trip min/avg/max = 0.1/0.1/0.1 ms
        r = r'(?:rtt|round-trip) min/avg/max(?:/mdev)? = '
        r += r'(\d+\.\d+)/(\d+\.\d+)/(\d+\.\d+)(?:/(\d+\.\d+))? ms'
        m = re.search( r, pingOutput )
        if m is None:
            if received == 0:
                return errorTuple
            error( '*** Error: could not parse ping output: %s\n' %
                   pingOutput )
            return errorTuple
        rttmin = float( m.group( 1 ) )
        rttavg = float( m.group( 2 ) )
        rttmax = float( m.group( 3 ) )
        rttdev = float( m.group( 4 ) or 0 )
        return sent, received, rttmin, rttavg, rttmax, rttdev

    def pingFull( self, hosts=None, timeout=None, manualdestip=None ):
        """Ping between all specified hosts and return all data.
           hosts: list of hosts
           timeout: time to wait for a response, as string
           returns: all ping data; see function body."""
        # should we check if running?
        # Each value is a tuple: (src, dsd, [all ping outputs])
        all_outputs = []
        if not hosts:
            hosts = self.hosts
            output( '*** Ping: testing ping reachability\n' )
        for node in hosts:
            output( '%s -> ' % node.name )
            if manualdestip is not None:
                opts = ''
                if timeout:
                    opts = '-W %s' % timeout
                result = node.cmd( 'ping -c1 %s %s' % (opts, manualdestip) )
                outputs = self._parsePingFull( result )
                sent, received, rttmin, rttavg, rttmax, rttdev = outputs
                all_outputs.append( (node, manualdestip, outputs) )
                output( ( '%s ' % manualdestip ) if received else 'X ' )
                output( '\n' )
            else:
                for dest in hosts:
                    if node != dest:
                        opts = ''
                        if timeout:
                            opts = '-W %s' % timeout
                        result = node.cmd( 'ping -c1 %s %s' % (opts, dest.IP()) )
                        outputs = self._parsePingFull( result )
                        sent, received, rttmin, rttavg, rttmax, rttdev = outputs
                        all_outputs.append( (node, dest, outputs) )
                        output( ( '%s ' % dest.name ) if received else 'X ' )
        output( "*** Results: \n" )
        for outputs in all_outputs:
            src, dest, ping_outputs = outputs
            sent, received, rttmin, rttavg, rttmax, rttdev = ping_outputs
            output( " %s->%s: %s/%s, " % (src, dest, sent, received ) )
            output( "rtt min/avg/max/mdev %0.3f/%0.3f/%0.3f/%0.3f ms\n" %
                    (rttmin, rttavg, rttmax, rttdev) )
        return all_outputs

    def pingAll( self, timeout=None ):
        """Ping between all hosts.
           returns: ploss packet loss percentage"""
        return self.ping( timeout=timeout )

    def pingPair( self ):
        """Ping between first two hosts, useful for testing.
           returns: ploss packet loss percentage"""
        hosts = [ self.hosts[ 0 ], self.hosts[ 1 ] ]
        return self.ping( hosts=hosts )

    def pingAllFull( self ):
        """Ping between all hosts.
           returns: ploss packet loss percentage"""
        return self.pingFull()

    def pingPairFull( self ):
        """Ping between first two hosts, useful for testing.
           returns: ploss packet loss percentage"""
        hosts = [ self.hosts[ 0 ], self.hosts[ 1 ] ]
        return self.pingFull( hosts=hosts )

    @staticmethod
    def _parseIperf( iperfOutput ):
        """Parse iperf output and return bandwidth.
           iperfOutput: string
           returns: result string"""
        r = r'([\d\.]+ \w+/sec)'
        m = re.findall( r, iperfOutput )
        if m:
            return m[-1]
        else:
            # was: raise Exception(...)
            error( 'could not parse iperf output: ' + iperfOutput )
            return ''

    # XXX This should be cleaned up

    def iperf( self, hosts=None, l4Type='TCP', udpBw='10M', fmt=None,
               seconds=5, port=5001):
        """Run iperf between two hosts.
           hosts: list of hosts; if None, uses first and last hosts
           l4Type: string, one of [ TCP, UDP ]
           udpBw: bandwidth target for UDP test
           fmt: iperf format argument if any
           seconds: iperf time to transmit
           port: iperf port
           returns: two-element array of [ server, client ] speeds
           note: send() is buffered, so client rate can be much higher than
           the actual transmission rate; on an unloaded system, server
           rate should be much closer to the actual receive rate"""
        hosts = hosts or [ self.hosts[ 0 ], self.hosts[ -1 ] ]
        assert len( hosts ) == 2
        client, server = hosts
        if isinstance( server, VM ):
            raise ValueError( 'iperf requires a streaming server. Use the VM as the client.' )
        output( '*** Iperf: testing', l4Type, 'bandwidth between',
                client, 'and', server, '\n' )
        iperfArgs = 'iperf -p %d ' % port
        bwArgs = ''
        if l4Type == 'UDP':
            iperfArgs += '-u '
            bwArgs = '-b ' + udpBw + ' '
        elif l4Type != 'TCP':
            raise Exception( 'Unexpected l4 type: %s' % l4Type )
        if fmt:
            iperfArgs += '-f %s ' % fmt
        servout = ''
        server.sendCmd( iperfArgs + '-s' )
        try:
            if l4Type == 'TCP':
                # A different listener can answer the probe if our bind failed.
                while 'Server listening' not in servout:
                    data = server.monitor( timeoutms=5000 )
                    if not server.waiting or not data:
                        raise RuntimeError( 'iperf server failed: ' + servout + data )
                    servout += data
                if not waitListening( client, server.IP(), port, timeout=5 ):
                    raise RuntimeError( 'Could not connect to iperf on port %d' % port )
            cliout = client.cmd( iperfArgs + '-t %d -c ' % seconds +
                                 server.IP() + ' ' + bwArgs )
            debug( 'Client output: %s\n' % cliout )
            # The port of the client, to find its connection at the server
            conn = re.search( r'local \S+ port (\d+) connected', cliout )
            # We want the first full report from the iperf server output.
            # For TCP, iperf < 2.0.14 also reports the waitListening probe
            # with a zero interval (0.0- 0.0 sec); newer iperf does not
            # report it at all. So wait for a report with a nonzero interval.
            report = r'-\s*[\d.]*[1-9][\d.]* sec.*/sec'
            while not re.search( report, servout ):
                # The server has printed the connection of the client before
                # the client ends. After it, the loop waits for the report
                # as long as it takes.
                data = server.monitor( timeoutms=1000 )
                servout += data
                connected = conn and re.search( r'port %s\b' % conn.group( 1 ),
                                                servout )
                if not ( data or server.waiting and connected ):
                    # The client has ended, and the server has ended too or
                    # has no connection from it, so no report comes
                    break
        finally:
            # Interrupt only the foreground command in this node's shell.
            if server.waiting:
                server.sendInt()
                servout += server.waitOutput()
        debug( 'Server output: %s\n' % servout )
        # Parse that first report: iperf 2.1.5 reports the client's late
        # end-of-test UDP datagrams as a new, very short connection
        found = re.search( report, servout )
        if not found:
            error( '*** Iperf: no server report for the client:\n' +
                   cliout )
        result = [ self._parseIperf( found.group() ) if found else '',
                   self._parseIperf( cliout ) ]
        if l4Type == 'UDP':
            result.insert( 0, udpBw )
        output( '*** Results: %s\n' % result )
        return result

    def runCpuLimitTest( self, cpu, duration=5 ):
        """Exercise finite quotas on locally managed, non-VM hosts.
        cpu: desired CPU fraction of each host
        duration: test duration in seconds (integer)
        returns percentages of machine CPU time, grouped by host.
        """
        pct = cpu * 100
        info( '*** Testing CPU %.0f%% bandwidth limit\n' % pct )
        hosts = self.hosts
        for host in hosts:
            if isinstance( host, VM ):
                raise ValueError( 'runCpuLimitTest does not support VMs' )
            if not host.hasCpuLimit():
                raise ValueError( 'runCpuLimitTest: %s has no CPU limit' % host )

        def sample( host ):
            return host.cpuStat()[ 'usage_usec' ], monotonic()

        cores = self.numCores
        outputs = { h: [] for h in hosts }
        with ExitStack() as workers:
            for host in hosts:
                for _ in range( ceil( cores * cpu ) ):
                    worker = host.popen( [ 'sh', '-c', 'while :; do :; done' ] )
                    workers.enter_context( worker )
                    workers.callback( worker.terminate )
            usage = { h: sample( h ) for h in hosts }
            for _ in range( duration ):
                sleep( 1 )
                for host in hosts:
                    previous, start = usage[ host ]
                    current, now = usage[ host ] = sample( host )
                    capacity = ( now - start ) * 1000000 * cores
                    outputs[ host ].append( ( current - previous ) * 100 / capacity )
        cpu_fractions = [ pct for h in hosts for pct in outputs[ h ] ]
        output( '*** Results: %s\n' % cpu_fractions )
        return cpu_fractions

    # BL: I think this can be rewritten now that we have
    # a real link class.
    def configLinkStatus( self, src, dst, status ):
        """Change status of src <-> dst links.
           src: node name
           dst: node name
           status: string {up, down}"""
        if src not in self.nameToNode:
            error( 'src not in network: %s\n' % src )
        elif dst not in self.nameToNode:
            error( 'dst not in network: %s\n' % dst )
        else:
            src = self.nameToNode[ src ]
            dst = self.nameToNode[ dst ]
            connections = src.connectionsTo( dst )
            if len( connections ) == 0:
                error( 'src and dst not connected: %s %s\n' % ( src, dst) )
            for srcIntf, dstIntf in connections:
                result = srcIntf.ipLink( status )
                if result:
                    error( 'link src status change failed: %s\n' % result )
                result = dstIntf.ipLink( status )
                if result:
                    error( 'link dst status change failed: %s\n' % result )

    def state( self ):
        """Return the state of the lab for json.dumps(): the nodes with the
           live address, MAC and state of each interface, and the links"""
        def intfState( intf ):
            out = intf.ipAddr()
            ip = re.search( r'inet ([\d.]+)/(\d+)', out )
            ip, prefixLen = ( ip.group( 1 ), int( ip.group( 2 ) ) ) if ip else ( None, None )
            if isinstance( intf, VMIntf ):
                # The namespace does not see the address of the guest
                ip, prefixLen = intf.ip, intf.prefixLen
            mac = Intf._macMatchRegex.search( out )
            flags = re.search( r'<([^>]*)>', out )
            link = intf.link
            peer = link and ( link.intf2 if link.intf1 is intf
                              else link.intf1 )
            return { 'name': intf.name, 'mac': mac and mac.group( 1 ),
                     'ip': ip, 'prefixLen': prefixLen,
                     'up': ( intf.isUp() if isinstance( intf, OVSIntf ) else
                             bool( flags ) and 'UP' in flags.group( 1 ).split( ',' ) ),
                     'peer': peer and peer.name }
        nodes = {}
        for node in self.values():
            kind = ( 'switch' if node in self.switches else
                     'controller' if node in self.controllers else 'host' )
            nodes[ node.name ] = one = {
                'kind': kind, 'class': type( node ).__name__,
                'name': node.labName, 'pid': node.pid,
                'intfs': [ intfState( intf ) for intf in node.intfList() ] }
            if isinstance( node, Docker ):
                one[ 'container' ] = '%s.%s' % ( node.dnameprefix, node.name )
            elif kind == 'switch':
                one.update( dpid=node.dpid, connected=node.connected() )
            elif kind == 'controller':
                one.update( ip=node.ip, port=node.port )
        links = [ { 'node1': link.intf1.node.name, 'intf1': link.intf1.name,
                    'node2': link.intf2.node.name, 'intf2': link.intf2.name }
                  for link in self.links ]
        return { 'version': VERSION, 'lab': self.lab, 'pid': os.getpid(),
                 'nodes': nodes, 'links': links }

    def interact( self ):
        "Start network and run our simple CLI."
        return self.run( CLI, self )

    inited = False

    @classmethod
    def init( cls ):
        "Initialize Mininet"
        if cls.inited:
            return
        ensureRoot()
        fixLimits()
        cls.inited = True


class Containernet( Mininet ):
    """
    A Mininet with Docker related methods.
    Inherits Mininet.
    This class is not more than API beautification.
    """

    def __init__(self, *args, dockerNetMode=None, **params):
        """dockerNetMode: network_mode of each Docker host that gives
           none, for example 'none' (None: the default of the engine)"""
        self.dockerNetMode = dockerNetMode
        # addExternal(): attached device -> ( its ifindex, switch port )
        self.externals = {}
        # addExternal(): caller name (e.g. Docker network) -> key in externals
        self._externalNames = {}
        Mininet.__init__(self, *args, **params)

    def addHost( self, name, cls=None, **params ):
        "Add a host. dockerNetMode applies to a Docker class, also from a topology"
        node = cls or self.host
        if ( self.dockerNetMode is not None and isinstance( node, type ) and
             issubclass( node, Docker ) ):
            params.setdefault( 'network_mode', self.dockerNetMode )
        return super().addHost( name, cls=cls, **params )

    def addVM( self, name, image, backend='cloud-hypervisor', **params ):
        "Register an isolated guest. Boot it after the switches start."
        providers = { 'qemu': QEMU, 'cloud-hypervisor': CloudHypervisor }
        if backend not in providers:
            raise ValueError( 'Expected backend=qemu or cloud-hypervisor' )
        return self.addHost( name, cls=providers[ backend ], image=image, **params )

    def addMicroVM( self, name, image=None, **params ):
        """Boot Linux directly on Cloud Hypervisor. With image=, seed may be
           False (default), True for NoCloud, or a read-only raw disk path."""
        return self.addHost( name, cls=MicroVM, image=image, **params )

    def removeVM( self, name ):
        "Remove a guest and its links, accepting the object or its name."
        vm = self.nameToNode.get( name ) if isinstance( name, str ) else name
        if not isinstance( vm, VM ) or vm not in self.hosts:
            return False
        vm.shutdown()
        return self.removeHost( vm )

    def _start( self ):
        "Start the switches and their ports before booting guests."
        super()._start()
        for host in self.hosts:
            if isinstance( host, VM ):
                host.start()

    def addDocker( self, name, cls=Docker, **params ):
        """
        Wrapper for addHost method that adds a
        Docker container as a host.
        """
        if self.dockerNetMode is not None:
            params.setdefault( 'network_mode', self.dockerNetMode )
        return self.addHost( name, cls=cls, **params)

    def removeDocker( self, name, **params):
        """
        Wrapper for removeHost. Just to be complete.
        """
        return self.removeHost(name, **params)

    def addExternal( self, name, switch ):
        """Attach a host device that exists before the lab to a switch.
           name: a plain interface, a Linux bridge or a Docker network
           with the bridge driver. A bridge gets a veth pair cnxv<n>a
           (in the bridge) and cnxv<n>b (the switch port), with the id of
           the lab in front: lab.cnxv<n>a. stop() removes
           the pair, the device and the bridge stay. A plain interface
           that was down goes down again. A device that went away and
           came back can be attached again.
           switch: OVSSwitch or its name
           returns: the switch port (Intf)"""
        self._checkActive()
        switch = switch if not isinstance( switch, str ) else self[ switch ]
        if not isinstance( switch, OVSSwitch ):
            raise Exception( 'addExternal: switch %s is not an OVSSwitch'
                             % switch )
        dev, bridge = name, None
        if not os.path.exists( '/sys/class/net/' + name ):
            try:
                dnet = docker.from_env().networks.get( name )
            except docker.errors.DockerException:
                raise Exception(
                    'addExternal: no device or Docker network %s. For a '
                    'libvirt network give its bridge name: virsh net-info '
                    '<network> shows it' % name )
            if dnet.attrs[ 'Driver' ] != 'bridge':
                raise Exception( 'addExternal: Docker network %s has the '
                                 'driver %s, not bridge'
                                 % ( name, dnet.attrs[ 'Driver' ] ) )
            dev = ( dnet.attrs.get( 'Options' ) or {} ).get(
                'com.docker.network.bridge.name', 'br-' + dnet.id[ :12 ] )
            # The Docker API of Podman does not tell the bridge, the libpod
            # API of Podman does. Docker answers 404.
            api = dnet.client.api
            pod = not os.path.exists( '/sys/class/net/' + dev ) and api.get(
                '%s/v4.0.0/libpod/networks/%s/json' % ( api.base_url,
                                                        dnet.id ),
                timeout=api.timeout )
            if pod:
                dev = pod.json()[ 'network_interface' ]
                if not os.path.exists( '/sys/class/net/' + dev ):
                    raise Exception(
                        'addExternal: Docker network %s has no bridge %s '
                        'yet. Podman makes the bridge with the first '
                        'container of the network. Start a container in '
                        'the network first' % ( name, dev ) )
            if not os.path.exists( '/sys/class/net/%s/bridge' % dev ):
                raise Exception( 'addExternal: no bridge %s of Docker '
                                 'network %s' % ( dev, name ) )
        if os.path.exists( '/sys/class/net/%s/bridge' % dev ):
            bridge = dev
        elif errRun( 'ovs-vsctl --timeout=1 br-exists ' + dev )[ 2 ] == 0:
            raise Exception( 'addExternal: %s is an Open vSwitch bridge'
                             % dev )
        elif quietRun( 'ip -4 -o address show dev ' + dev ):
            # Protect a management interface
            raise Exception( 'addExternal: device %s has an IPv4 address'
                             % dev )
        elif ( dev not in self.externals and
               os.path.exists( '/sys/class/net/%s/master' % dev ) ):
            # A device has one master, so Open vSwitch cannot take it. A
            # device of ours that came back can have the master ovs-system
            raise Exception(
                'addExternal: device %s is already a port of %s'
                % ( dev, os.path.basename(
                    os.readlink( '/sys/class/net/%s/master' % dev ) ) ) )
        index = ifindex( dev )
        if index is None:
            raise ValueError( 'addExternal: device %s disappeared' % dev )
        oldIndex, old = self.externals.get( dev, ( None, None ) )
        if oldIndex == index:
            raise Exception( 'addExternal: %s is already attached' % dev )
        prevKey = self._externalNames.get( name )
        if prevKey and prevKey != dev and prevKey in self.externals:
            self.externals[ prevKey ][ 1 ].delete()
        if old:
            # The device went away and came back with a new index, for
            # example after docker compose down and up: remove its old port
            old.delete()
        if bridge:
            with open( '/sys/class/net/%s/mtu' % bridge ) as f:
                mtu = f.read().strip()
            n = 0
            pre = self.lab + '.' if self.lab else ''
            group = ' group %d' % labGroup( self.lab ) if self.lab else ''
            while True:
                end, dev = pre + 'cnxv%da' % n, pre + 'cnxv%db' % n
                _out, err, ret = errRun(
                    'ip link add %s mtu %s%s type veth peer name %s mtu %s%s'
                    % ( end, mtu, group, dev, mtu, group ) )
                if not ret:
                    break
                if 'File exists' not in err:
                    raise Exception( 'addExternal: ' + err )
                n += 1
        try:
            if bridge:
                errFail( 'ip link set %s master %s up' % ( end, bridge ) )
            with open( '/sys/class/net/%s/flags' % dev ) as f:
                up = int( f.read(), 16 ) & 1
            intf = Intf( dev, node=switch )
        except BaseException:
            if bridge:
                deleteLink( dev )
            raise
        # The switch must not delete it, see Node.deleteIntfs()
        intf.external = True
        intf.pairIndex = ifindex( dev ) if bridge else None
        intf.downIndex = None if bridge or up else index
        if not bridge:
            def renamed( before, after ):
                self.externals[ after ] = self.externals.pop( before )
            intf.onRename = renamed
        key = bridge or dev
        self.externals[ key ] = ( index, intf )
        if name != key:
            self._externalNames[ name ] = key
        switch._onDetach = (
            lambda intf, sw=switch: self._detachExternal( sw, intf ) )
        if switch.started:
            try:
                switch.attach( intf )
            except BaseException:
                intf.delete()
                raise
        return intf

    def delNode( self, node, nodes=None ):
        "Release a switch's external ports before removing its shell."
        if ( nodes is None or nodes is self.switches ) and node in self.switches:
            for _, intf in list( self.externals.values() ):
                if intf.node is node:
                    intf.delete()
        super().delNode( node, nodes )

    def _detachExternal( self, switch, intf ):
        """Evict a detached external port from self.externals and remove
           any veth pair that addExternal() created for a bridge"""
        name = ( intf if isinstance( intf, str )
                 else getattr( intf, 'name', None ) )
        for dev, ( _index, ext ) in list( self.externals.items() ):
            if ext.node is not switch:
                continue
            if ext is intf or ( name and ext.name == name ):
                if ext.pairIndex:
                    deleteLink( ext.name, index=ext.pairIndex )
                elif ext.downIndex and ifindex( ext.name ) == ext.downIndex:
                    errFail( [ 'ip', 'link', 'set', ext.name, 'down' ] )
                del self.externals[ dev ]
                ext.onRename = None
                for alias, key in list( self._externalNames.items() ):
                    if key == dev:
                        del self._externalNames[ alias ]
                return

    def removeExternal( self, name ):
        """Detach a host device that addExternal() attached.
           name: device, bridge or Docker network name, or the switch port"""
        intf = None
        if isinstance( name, Intf ):
            for _dev, ( _index, ext ) in self.externals.items():
                if ext is name:
                    intf = ext
                    break
        else:
            key = self._externalNames.get( name, name )
            entry = self.externals.get( key )
            if entry is not None:
                intf = entry[ 1 ]
            else:
                for _dev, ( _index, ext ) in self.externals.items():
                    if ext.name == name:
                        intf = ext
                        break
        if intf is None:
            raise Exception( 'removeExternal: %s is not attached' % name )
        intf.delete()

    def state( self ):
        "Return the state of the lab, with the devices of addExternal()"
        state = Mininet.state( self )
        state[ 'externals' ] = [
            { 'device': dev, 'port': intf.name, 'switch': intf.node.name }
            for dev, ( _index, intf ) in self.externals.items() ]
        return state
