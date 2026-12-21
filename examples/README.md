Mininet Examples
========================================================

These examples are intended to help you get started using
Mininet's Python API.

========================================================

#### baresshd.py:

This example uses Mininet's medium-level API to create an sshd
process running in a namespace. Doesn't use OpenFlow.

#### bind.py:

This example shows how you can create private directories for each
node in a Mininet topology.

#### chvm.py:

[chvm.py](chvm.py) boots an [integrated Linux VM](../doc/vm-integration.md#native-vm-nodes)
from a prepared image, runs a guest command and tests connectivity to a
Docker host. It uses Cloud Hypervisor by default. Pass `--backend qemu`
to run QEMU or `--backend qemu --gui` for a QEMU VNC console.

#### microvm.py:

[microvm.py](microvm.py) connects a [Linux microVM](../doc/vm-integration.md#convert-a-docker-image-once)
to a Docker host. Pass the raw ext4 disk produced by `util/prepare-microvm`.

#### controllers.py:

This example creates a network with multiple controllers, by
using a custom `Switch()` subclass.

#### controllers2.py:

This example creates a network with multiple controllers by
creating an empty network, adding nodes to it, and manually
starting the switches.

#### cpu.py:

This example tests iperf bandwidth for varying CPU limits.

#### emptynet.py:

This example demonstrates creating an empty network (i.e. with no
topology object) and adding nodes to it.

#### hwintf.py:

This example shows how to add an interface (for example a real
hardware interface) to a network after the network is created.

#### internetinabox.py:

This example starts a fake internet for a lab and shows the new
features of Containernet. 36 routers connect three networks for VMs
and a Docker Compose project, with IPv4 and IPv6. With the option
--libvirt, the three networks are libvirt networks. Without it, they
are plain Linux bridges, and the example needs no libvirt. 35 routers
are plain hosts with their own PID, UTS and IPC namespaces, 34 of them
run FRR from a Docker image without a container. The router of the
first home network is a microVM that boots the OpenWrt kernel with a
disk converted from the OpenWrt container image. Each run supplies the
router settings on a [read-only seed disk](../doc/internetinabox.md#the-microvm).
The lab needs x86-64 with
KVM, including nested KVM when run in a VM. The second home network
is behind a carrier-grade NAT. Each home network has a home PC, a
container on the bridge of the network. The guide is
`doc/internetinabox.md`.

#### intfoptions.py:

This example reconfigures a TCIntf during runtime with different
traffic control commands to test bandwidth, loss, and delay.

#### limit.py:

This example shows how to use link and CPU limits.

#### linearbandwidth.py:

This example shows how to create a custom topology programatically
by subclassing Topo, and how to run a series of tests on it.

#### linuxrouter.py:

This example shows a router in Mininet that uses Linux IP forwarding.
The router is `LinuxRouter` of `mininet.nodelib`. It forwards IPv4 and IPv6.

#### mobility.py:

This example demonstrates detaching an interface from one switch and
attaching it another as a basic way to move a host around a network.

#### multilink.py:

This example demonstrates the creation of multiple links between
nodes using a custom Topology class.

#### multiping.py:

This example demonstrates one method for
monitoring output from multiple hosts, using `node.monitor()`.

#### multipoll.py:

This example demonstrates monitoring output files from multiple hosts.

#### multitest.py:

This example creates a network and runs multiple tests on it.

#### nat.py:

This example shows how to connect a Mininet network to the Internet
using NAT. It also answers the eternal question "why can't I ping
`google.com`?"

#### natnet.py:

This example demonstrates how to create a network using a NAT node
to connect hosts to the internet.

#### numberedports.py:

This example verifies the mininet ofport numbers match up to the ovs port numbers.
It also verifies that the port numbers match up to the interface numbers

#### popen.py:

This example monitors a number of hosts using `host.popen()` and
`pmonitor()`.

#### popenpoll.py:

This example demonstrates monitoring output from multiple hosts using
the `node.popen()` interface (which returns `Popen` objects) and `pmonitor()`.

#### scratchnet.py:

This example demonstrates how to create a network by using the lowest-
level Mininet functions. Generally the higher-level API is easier to use,
but scratchnet shows what is going on behind the scenes.

#### simpleperf.py:

A simple example of configuring network and CPU bandwidth limits.

#### sshd.py:

This example shows how to run an `sshd` process in each host, allowing
you to log in via `ssh`. This requires connecting the Mininet data network
to an interface in the root namespace (generaly the control network
already lives in the root namespace, so it does not need to be explicitly
connected.)

#### treeping64.py:

This example creates a 64-host tree network, and attempts to check full
connectivity using `ping`.

#### vlanhost.py:

An example of how to subclass Host to use a VLAN on its primary interface.

#### vmnet.py:

[vmnet.py](vmnet.py) connects [externally managed VMs](../doc/vm-integration.md#externally-managed-vms)
to a lab with `net.addExternal()`. The guests keep running when the lab stops.
Each attached switch is one segment with one container.
A router connects the segments.
A `dnsmasq` container can serve DHCP and DNS on the segments.

