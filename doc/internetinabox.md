# A fake internet in a box

`examples/internetinabox.py` starts a small internet with one command.
It has two purposes:

- It is a showcase of the new features of Containernet.
- It is an example of a fake internet for a lab. VMs on three libvirt networks get addresses, names and routes as on the real internet.

By default, the example makes three plain Linux bridges in place of the libvirt networks.
It then needs no libvirt, and the rest of the lab is the same.
The option `--libvirt` makes the libvirt networks, so that VMs can join the lab.
This guide shows the lab with `--libvirt` and VMs.

The lab has 36 routers.
34 of them form five autonomous systems, the two others are home gateways.
It has two home networks, a server network and a Docker Compose project.
Each home network has a home PC, a container next to the VMs there.
One home network is behind OpenWrt, the system of many real home routers, with its own DHCP, DNS, firewall and web interface.
The other one is behind the NAT of its home gateway and the carrier-grade NAT (CG-NAT) of its provider.
Each network has IPv4 and IPv6.
One exit leads to the real internet.
With `--sealed`, the lab is a closed network without it, see [The sealed mode](#the-sealed-mode).

Each command block has the mark "tested" or "not tested".
A test ran each block with the mark "tested" in the same form.

## What the lab shows

These features of Containernet are part of the lab:

- `net.addExternal()` attaches three bridges and a Docker network to lab switches. The bridges are the bridges of the libvirt networks, or the plain Linux bridges of the default form. The commands in [Commands in the CLI](#commands-in-the-cli) detach one with `net.removeExternal()` while the lab runs, and attach it again with `addExternal()`.
- The Docker network joins the lab after `net.start()`.
- The Compose project runs unchanged, with the method of [compose-networks.md](compose-networks.md).
- The routers but `homegw` are plain hosts with their own PID, UTS and IPC namespaces (`privatePids=True`). The 34 routers with FRR run the programs of a Docker image without a container. [The routers](#the-routers) explains it.
- The home router `homegw` runs OpenWrt in a [Linux microVM](vm-integration.md#linux-microvms) with one vCPU and 80 MiB of RAM. See [The OpenWrt home](#the-openwrt-home).
- The host `cpulimited` uses a cgroup v2 limit.
- The host `notools` runs on the image `debian:13`, which has no `ip` and no `ping`.
- `Containernet( dockerNetMode='none' )` keeps each container off the Docker networks: its lab links are its only network.
- `TCLink` gives the long lines a delay and the access lines of the homes a speed limit. See [Delay and speed](#delay-and-speed).
- The `NAT` node `uplinknat` is the second of two NAT steps.
- The rented server `vps1` runs systemd as its main process, with the options `cgroupns`, `security_opt`, `stop_signal` and `stop_timeout` of `addDocker()`. It has a memory and a CPU limit that change at run time, and its web server has a port on the loopback of the machine with `ports` and `port_bindings`. See [The rented server](#the-rented-server).
- The router `internet` runs the NAT64 translator tayga with the tun device of the host.
- The container `dhcpdns` serves DHCP, router advertisements and DNS, as the DHCP server of `examples/vmnet.py` does.
- The home PCs `homepc` and `cgnhomepc` are Docker hosts on the bridge of their home network, not on a lab switch. `Intf()` of the library moves one end of a veth pair into the container, and the other end joins the bridge. See [The home PCs](#the-home-pcs).
- `dhcpdns` starts its service dnsmasq with `cmdDetached()`, outside its control shell, and logs to `/var/log/dnsmasq.log`. `pexec()` with a `timeout` waits at most 10 seconds for the start of dnsmasq.

## Preconditions

- Containernet, installed by the playbook as [README-beta.md](../README-beta.md#installation) says.
- An x86-64 machine with [KVM and Cloud Hypervisor](vm-integration.md#prepare-a-disk). Enable nested KVM when running inside a VM. The optional Docker conversion bundle is unnecessary.
- Internet access on first start to pull the [OpenWrt container image](https://github.com/openwrt/docker), its packages and the matching kernel. This preparation also runs on first start with `--sealed`.
- libvirt with the command `virsh`, only for the option `--libvirt`. The install of Containernet does not install libvirt. With `--libvirt` and without a working libvirt, the example ends with a message. Without the option, the example does not use libvirt. See [Without libvirt](#without-libvirt).
- Docker Compose, the command `docker compose`. Without it, the example ends with a message. With Podman, `docker compose` runs `podman-compose`, which the playbook installs from PyPI in a venv of its own and sets as the Compose of Podman, see [podman.md](podman.md#install).
- The command `pivot_root` for the routers. An install with the playbook has it: it is in the package `util-linux-extra` on Ubuntu 26.04 and Kali, and in `util-linux` on the other supported systems. Without it, the example ends with a message.
- Docker 28.0 or later, or Podman. The tests use the current release of Docker CE. An older Docker lacks the security option `writable-cgroups=true` of the rented server, and the start of the lab fails with `invalid --security-opt 2: "writable-cgroups=true"`. `docker.io` of Debian 13, which the playbook installs with `-e docker_source=distribution`, is Docker 26.1.5: the example does not run with it. With Podman, the tests passed with `podman-compose` 1.6.0 and Podman 5.7.0 on Ubuntu 26.04, Podman 5.8.10 on Kali and on Debian Testing, an unofficial system, and Podman 6.1.4 on Rocky Linux 10 with SELinux in the mode enforcing and firewalld running. Podman needs Podman 5.7.0 or later, see [podman.md](podman.md#requirements).
- Keep the names `cnet-home0`, `cnet-cgn0`, `cnet-cloud0` and `cnet-inetbox0` free for the bridges. The example also needs the Compose project name `internetinabox` and network name `internetinabox_default`. With `--libvirt`, keep the libvirt network names `cnet-home`, `cnet-cgn` and `cnet-cloud` free.

The lab needs a machine of at least this size:

| Resource | Minimum | Measured |
|---|---|---|
| Memory | 4 GB free | The OpenWrt guest has 80 MiB of RAM. The 34 FRR routers account for most of the memory use. |
| CPU | 2 cores | While the routing came up, the routers used up to 1.2 cores. At rest, they used less than 0.2 cores. |
| Disk | 4 GB free | The OpenWrt kernel and sparse disk used 28 MiB together. Allow space for the images, build cache and disposable overlay. |
| Time | Several minutes for the first start | The lab builds and caches the images. The CLI waits for the guest agent and the home PC's DHCP lease. BGP and IS-IS can take a few more seconds to converge. |

The measurements come from tests on machines with 4 cores and 8 or 16 GB of memory.
The CPU values come from a test with the routers in Docker hosts.
The minimum values have a margin of about two times.

## Start and stop

Run the example in the `containernet` directory with the venv active.
The default form needs no libvirt:

Tested.

```
sudo venv/bin/python3 examples/internetinabox.py
```

With libvirt, the option `--libvirt` makes libvirt networks, so that VMs can join the lab.
The rest of this guide uses this form:

Tested.

```
sudo venv/bin/python3 examples/internetinabox.py --libvirt
```

The example does these steps:

1. It makes the plain Linux bridges `cnet-home0`, `cnet-cgn0` and `cnet-cloud0`. With `--libvirt`, it defines and starts the libvirt networks `cnet-home`, `cnet-cgn` and `cnet-cloud` with these bridges. One line of its output names the form.
2. It starts the Compose project of `examples/compose_network/` with the override file `internetinabox.yaml`.
3. It builds the images `containernet_example:frr3` from `examples/example-containers/Dockerfile.frr` and `containernet_example:systemd` from `Dockerfile.systemd` in the same directory, if they are missing. It unpacks the router image to `/var/cache/internetinabox/frr/<image ID>` if that directory is missing.
4. It converts the OpenWrt container image into a microVM disk if needed, starts the lab and opens the CLI.

`exit` in the CLI stops the lab, the Compose project and the three networks.
The example removes the three bridges, or undefines the three libvirt networks.
At their first use after a boot, libvirt and Docker make firewall chains and tables.
They stay after the stop, with no rule other than jumps to empty chains.
So they do not change how the host treats packets.
The first container on the default Docker network since the boot gives the Docker bridge `docker0` a link-local IPv6 route, which stays.
In the example, that is an image build or `vps1`.
Ctrl-C during the start, SIGTERM and SIGHUP do the same.
A second Ctrl-C during the stop stops no part of the stop.
SIGHUP comes for example when the terminal of the example closes.
An error during the start also stops all parts.

Older releases of the example used the images `containernet_example:frr` and `containernet_example:frr2`.
The example does not use them any more.
`sudo docker image rm containernet_example:frr containernet_example:frr2` removes them.
The first start with a new FRR image replaces the unpacked copy under `/var/cache/internetinabox/frr` and keeps the OpenWrt cache.

### The router image

The image is Debian 13 with FRR from the [Debian repository of the FRR project](https://deb.frrouting.org/).
The other programs of the image are the packages of Debian.
FRR comes from the release line `frr-10.7`.
Such a line gets the fixes of its release, here FRR 10.7.1 and later 10.7 releases, and no new major or minor version.
The lab was tested with FRR 10.7.1.
The lines `frr-stable` and `frr-10` follow the newest release.
The FRR project fixes bugs in its two newest releases and security faults in the releases of the last year, and it makes a new release every four months.

`Dockerfile.frr` names the line once, in the build argument `FRR_LINE`.
To use another line, change `FRR_LINE` and the image tag `FRR` in `examples/internetinabox.py`.
The example builds the image only when the tag is missing, and unpacks it when the copy of its image ID is missing.
The directories of https://deb.frrouting.org/frr/dists/trixie/ are the lines for Debian 13.

apt takes the packages of the repository only with a signature of the key that `Dockerfile.frr` names by its fingerprint, `FRR_KEY`.
If the FRR project signs with another key, the build stops at `apt-get update`.
`FRR_KEY` is the key that signs the file `InRelease` of the repository. `keys.gpg` of the repository holds it, but the page https://deb.frrouting.org/ does not list it: the page lists three other keys.
So the page cannot confirm a new key either. `gpg --list-packets` on the signature of `InRelease` shows the fingerprint of the new key. Have the FRR project confirm it, then change `FRR_KEY`.
The build also stops if `frr` does not come from the repository of the FRR project.
To build the image from a mirror of the repository, set the environment variable `FRR_MIRROR` of the example to the URL of the mirror, for example `sudo env FRR_MIRROR=http://mirror.example/frr venv/bin/python3 examples/internetinabox.py`.
The key `keys.gpg` still comes from https://deb.frrouting.org/, and apt checks the signature as before.
In the same way, `DEBIAN_MIRROR` gives both images the Debian packages from a mirror of the Debian archive with the directories `debian` and `debian-security`, for example `DEBIAN_MIRROR=http://mirror.example`. The default is `http://deb.debian.org`.
Each value must be a plain `http` or `https` URL of the letters, the digits and the characters `-._~:/@%[]!$'()*+,;=`, else the example stops before it makes anything: a newline, a space, `#`, `&` or a backslash could add a field such as `Trusted` to the apt sources. A slash at the end does not count.

## The routers

The lab has five kinds of node:

| Kind | Nodes | Use |
|---|---|---|
| OpenWrt in a microVM | `homegw` | A real home router: its own init, DHCP, DNS, router advertisements, DHCPv6 prefix delegation, NAT, a firewall and a web interface |
| `LinuxRouter` of the library | `cgnhomegw` | A simple home gateway: static routes, NAT, a firewall, router advertisements, no program of an image |
| `InetboxRouter` of the example | the 34 other routers | FRR, and in some routers tayga, unbound or Kea, from the router image without a container |
| Other Docker hosts | `dhcpdns`, `notools`, `vps1`, `homepc`, `cgnhomepc` | The DHCP and DNS server, a host on an image without tools, a rented server with systemd, and the two home PCs |
| Compose project and VMs | `web`, `worker`, the VMs on the libvirt networks | Services and machines that join the lab from outside |

Each router but `homegw` is a plain Mininet host with `privatePids=True`: it has its own network, mount, PID, UTS and IPC namespaces.
A router sees only its own processes in `/proc` and `hostname` prints the name of the router.
Each plain router has a [workload cgroup](../README-beta.md#workload-cgroups-and-cpu-limits) for its processes, including the daemons of FRR.
Its `cpuStat()` counters include the routing programs. Kernel packet forwarding can consume additional CPU time outside the group.
A router in a plain host starts about twice as fast as a router in a container and needs about the same memory.
In a measurement on Ubuntu 26.04 with one FRR router in each node, a router in a plain host with `privatePids=True` cost about 37.2 MB of memory on the machine and started in 0.21 seconds, a router in a Docker host about 37.7 MB and 0.45 seconds.

The `InetboxRouter` runs the programs of the router image `containernet_example:frr3`, so nothing is installed on the host:

- The example unpacks the image once to `/var/cache/internetinabox/frr/<image ID>`. The next start uses this copy. A new image ID, for example after a change of `Dockerfile.frr`, gives a new copy, and the unpack removes the old one.
- The root of each router is this copy, read-only and shared by all routers, under a writable layer of its own in memory (overlayfs). So each router has its own `/etc`, `/run`, `/var/log` and `/var/lib`, and all routers share the memory of the program files.
- Each router gets its own `/proc`, `/sys`, `/dev/shm`, and the `/dev` of the host.
- These mounts are in the mount namespace of the router. The host does not see them, and they end with the last process of the router.
- Each command in a router runs in this root: a command of the CLI, `cmd()`, `popen()` and `pexec()`. `netCmd()` runs a program of the host in the network namespace of the router, because the image has no `iptables` and no `sysctl`.

`cgnhomegw` is a `LinuxRouter` with `privatePids=True`: it runs the programs of the host.
It has static default routes, the NAT rule and the firewall rules.
A small Python program of the example sends its router advertisements on `cnet-cgn`: they give the VMs their IPv6 default route.
The program runs in the router's cgroup and ends with the router.

`homegw` is OpenWrt in a microVM. [The OpenWrt home](#the-openwrt-home) explains it.

Run commands on a router directly in the CLI, for example `homegw uci show dhcp` or `t1aedge vtysh -c 'show bgp summary'`.
`docker exec` works for `dhcpdns`, `notools`, `vps1`, the home PCs and the Compose services.

The unpacked FRR image uses about 256 MB on disk. Stop the lab before removing its cache.
These commands also remove the cached OpenWrt files, the two router images and the Docker build cache.

Tested.

```
sudo rm -rf /var/cache/internetinabox
sudo docker image rm containernet_example:frr3 containernet_example:openwrt
sudo docker builder prune -f
```

The last command removes the build cache of all images, not only of this one.
Without it, the cache keeps the layers of the image on the disk, and the next start builds the image from the cache in a few seconds.

## The networks

| Network | IPv4 | IPv6 | Kind |
|---|---|---|---|
| `cnet-home` | 192.168.148.0/24 | 2001:db8:4cbd:200::/64, from the delegated prefix 2001:db8:4cbd:200::/56 | libvirt network, bridge `cnet-home0`, behind OpenWrt in `homegw` |
| `cnet-cgn` | 192.168.217.0/24 | 2001:db8:4cbd:100::/64, from the fixed prefix 2001:db8:4cbd:100::/56 | libvirt network, bridge `cnet-cgn0`, behind the NAT of `cgnhomegw` and the CG-NAT of `acccgn` |
| `cnet-cloud` | 203.0.113.0/24 | 2001:db8:9ec3:1::/64 | libvirt network, bridge `cnet-cloud0`, the public network of the hosting provider |
| Compose | 198.51.100.0/24 | 2001:db8:9ec3:2::/64 | Docker network `internetinabox_default`, bridge `cnet-inetbox0` |
| Loopbacks, links and LANs of the routers | 198.18.0.0/15, 192.0.2.0/24 and 240.0.0.0/16, see below | /64 prefixes of 2001:db8::/32 | lab links |
| WAN link of `cgnhomegw` | 100.72.13.216/30 | 2001:db8:4cbd:6::/64 | lab link |

Each kind of network has its own look:

- 192.168.x.x inside a home.
- 100.64.x.x between the home behind the CG-NAT and its provider.
- 192.52.193.x, the block of RFC 7450, for the public pool of the CG-NAT.
- 198.18.x.x for the carriers of the "real" internet: the access provider and the two Tier-1 networks.
- 192.0.2.x for AS 64500, all other networks of the internet, with the exit.
- The documentation ranges 198.51.100.0/24 and 203.0.113.0/24 for the customers of the hosting provider.
- 240.0.x.x inside the hosting provider, for its own routers and the links between them. See [The hosting provider](#the-hosting-provider).

Each autonomous system has its own block:

| AS | IPv4 | IPv6 |
|---|---|---|
| 64496 | 198.18.64.0/20 and 192.52.193.0/24 | 2001:db8:4cbd::/48 |
| 64497 | 198.18.80.0/20 | 2001:db8:e102::/48 |
| 64499 | 198.18.96.0/20 | 2001:db8:b964::/48 |
| 64498 | 240.0.0.0/16, not announced | 2001:db8:9ec3::/48 |
| 64500 | 192.0.2.0/24 | 2001:db8:3380::/48 |

In each block of 198.18.0.0/15, the first /24 holds the loopbacks and the second /24 the links.
In 192.0.2.0/24, the loopbacks start at .1 and the links at .64.
In 240.0.0.0/16, the loopbacks are in 240.0.0.0/24 and the links in 240.0.1.0/24.
198.18.128.0/20 holds the pool of NAT64 (see [The exit to the internet](#the-exit-to-the-internet)).
The lab keeps 198.18.0.0/20 and 198.19.0.0/16 free.

The three libvirt networks have no address of the host, no DHCP of libvirt and no NAT of libvirt.
The lab serves them.
In the default form, the bridge in the column "Kind" is the network.
A VM on `cnet-home` gets an address from 192.168.148.100 to 192.168.148.199 and a SLAAC address from OpenWrt.
A VM on `cnet-cgn` gets an address from 192.168.217.100 to 192.168.217.199 and a SLAAC address.
A VM on `cnet-cloud` gets an address from 203.0.113.100 to 203.0.113.199 and a SLAAC address.
The tables of the script hold the addresses of the lab: `LINKS` those of the links, `ROUTERS` the loopbacks, `PCS` the home PCs and `NAT64` the pool of NAT64.
The Compose services get theirs from the override file `internetinabox.yaml`.

## The routing design

| AS | Role | Routers |
|---|---|---|
| 64496 | Access provider of the two home networks | `accedge`, `accedge2`, `acccgn`, `accagg1`, `accagg2`, `acccore1`, `acccore2`, `accborder` |
| 64497 | Tier-1 network A | `t1aedge`, `t1apeer`, `t1aedge2`, `t1acore1` to `t1acore4`, `t1arr1`, `t1arr2` |
| 64499 | Tier-1 network B | `t1bpeer`, `t1bedge`, `t1bedge2`, `t1bcore1` to `t1bcore4`, `t1brr1`, `t1brr2` |
| 64498 | Hosting provider of the server network and of the Compose project | `hostborder`, `hostcore1`, `hostcore2`, `servergw`, `appgw` |
| 64500 | All other networks, with the exit | `internet`, `ineta`, `inetb` |

The two home gateways `homegw` and `cgnhomegw` run no BGP.
Each has static default routes to its provider, as a real home router does.
`homegw` has them in the configuration of OpenWrt, `cgnhomegw` in the kernel.
With them, the lab has 36 routers.

The roles of the routers:

- The access provider has two edge routers for its customers. `accedge` serves `cnet-home`, `accedge2` serves `cnet-cgn`. `acccgn` is the CG-NAT. It sits between `accedge2` and the rest of the network, so each IPv4 packet of `cnet-cgn` passes it. The two aggregation routers `accagg1` and `accagg2` connect the edge to the two core routers `acccore1` and `acccore2`. `accborder` is the border router to Tier-1 network A.
- Each Tier-1 network has two sites with two core routers each. The four core routers form a ring. In Tier-1 network A, `t1aedge` at the first site connects the access provider. `t1apeer` at the second site connects Tier-1 network B, and `t1aedge2` connects AS 64500. In Tier-1 network B, `t1bpeer` at the first site connects Tier-1 network A. `t1bedge` at the second site connects the hosting provider, and `t1bedge2` connects AS 64500.
- The hosting provider has a border router, two core routers, and one router for each server network: `servergw` for `cnet-cloud` and `appgw` for the Compose project.
- In AS 64500, `ineta` connects Tier-1 network A and `inetb` connects Tier-1 network B. `internet` between them holds the exit.

eBGP connects the autonomous systems.
The two Tier-1 networks meet on the private peering link `t1apeer` to `t1bpeer`.
Inside each autonomous system, IS-IS carries the loopbacks and the links, and iBGP runs between the loopbacks.
A router sends a new LSP of IS-IS up to once a second (`lsp-gen-interval 1`), so the iBGP sessions come up with the IS-IS adjacencies. With the default interval of FRR, the iBGP sessions came up only about 30 seconds after the start.

The access provider and the two Tier-1 networks use route reflectors for iBGP.
A full mesh of 8 or 9 routers needs 28 or 36 iBGP sessions, and each new router needs a session to each other router.
With two route reflectors, each router has two sessions, and the system has 13 or 15.
Large provider networks work this way.
In the access provider, the two core routers are the route reflectors.
The Tier-1 networks have two route reflectors of their own, `t1arr1` and `t1arr2`, as large networks often have.
Each of them hangs on the two core routers of one site.
The direct link between these two core routers is shorter, so no packet passes a route reflector.
The hosting provider with 5 routers and AS 64500 with 3 routers use a full mesh.

Inside an autonomous system, several paths of the same length can lead to the same place.
IS-IS then uses all of them.
These paths have the same number of routers.

- The path from `cnet-home` to `cnet-cloud` has 16 routers: `homegw`, `accedge`, `accagg1` or `accagg2`, `acccore1` or `acccore2`, `accborder`, `t1aedge`, two core routers of Tier-1 network A, `t1apeer`, `t1bpeer`, two core routers of Tier-1 network B, `t1bedge`, `hostborder`, `hostcore1` or `hostcore2`, and `servergw`.
- When the peering link goes down, the traffic takes the path through the AS 64500: `t1aedge2`, `ineta`, `internet`, `inetb` and `t1bedge2`. That path has 18 routers.
- The path from `cnet-cgn` to `cnet-cloud` or to the Compose project has 17 routers. It starts with `cgnhomegw`, `accedge2` and `acccgn`.

## Delay and speed

A real internet has long lines between cities, and a home has a line of limited speed.
The lab gives these links a `TCLink` of Containernet, which sets the Linux traffic control `tc` on both ends.
A link runs `tc` with `netCmd()`, so a router runs the `tc` of the host in its network namespace, and the router image needs no `tc`.
The tables `DELAYS` and `SPEEDS` of the script hold the values.

- Each Tier-1 network has two sites in two cities. The two lines between the sites have a delay of 10 ms in each direction.
- The two Tier-1 networks meet in a third region. The peering link `t1apeer` to `t1bpeer` and the lines from `ineta` and `inetb` to `internet` have 15 ms.
- The other links are in one city and have no delay.
- The access lines of the two homes, `accedge` to `homegw` and `accedge2` to `cgnhomegw`, have 100 Mbit/s down to the home and 40 Mbit/s up, as a VDSL line.

The path from `cnet-home` to `cnet-cloud` crosses three long lines: 10 + 15 + 10 ms.
So a ping from a VM on `cnet-home` to a VM on `cnet-cloud` takes at least 70 ms.
In the test, it took about 71 ms. Allow a few seconds for routing to converge after the prompt appears.
After `link t1apeer t1bpeer down`, the path through AS 64500 crosses a line of Tier-1 network A and the two lines of AS 64500: 10 + 15 + 15 = 40 ms in each direction.

Tested.

```
containernet> homepc ping -c 3 203.0.113.2
containernet> cpulimited ping -c 3 198.18.65.2
```

The first ping crosses the long lines, the second one only lines in one city.

## The hosting provider

The hosting provider is modelled on a large cloud.
Such a cloud numbers its own routers from the old class E range 240.0.0.0/4, which never appears on the internet, and keeps its public addresses for its customers.

- The loopbacks of the five routers are 240.0.0.1 to 240.0.0.5. The links between them are in 240.0.1.0/24. IS-IS and iBGP inside the provider run between these addresses.
- No route of 240.0.0.0/4 goes into BGP. Over IPv4, the other providers learn only the networks of the customers, 203.0.113.0/24 of `cnet-cloud` and 198.51.100.0/24 of the Compose project, and the link from `hostborder` to `t1bedge` in the block of Tier-1 network B. IPv6 of the provider is as in the other systems.
- No router outside the provider has a route to 240.0.0.0/4. The router `internet` has a blackhole route for it, so a packet to it from another network ends there and does not leave by the exit. From the homes, the routers of the provider do not answer at their addresses in 240.0.0.0/16. The networks of the customers answer as before.
- A trace from a home to `cnet-cloud` shows `hostborder` with its address on the link to `t1bedge`, then `hostcore1` or `hostcore2`, then `servergw`, both with addresses of 240.0.1.0/24. A router sends its ICMP errors from the address of its link toward the sender. The reverse lookup of these addresses gives the names of the routers.
- The routers outside the provider forward these ICMP errors without a route back to 240.0.0.0/4. So each `InetboxRouter` has a loose reverse path filter (`rp_filter` 2), also on a machine with a strict one, as Rocky Linux has. A strict filter of `t1bedge` drops the ICMP errors, and the trace shows no router of the provider.
- The router `internet` has no reverse path filter. Its only route to 240.0.0.0/4 is the blackhole route, and a loose filter drops each packet from an address without another route. So the trace over AS 64500, after `link t1apeer t1bpeer down`, shows the routers of the provider too.
- The routers of the provider are set up as all other routers: Containernet gives them their addresses, and their `frr.conf` has no special command. FRR 10.4 and later take an address of 240.0.0.0/4 as any other address. FRR before 10.4 needs the command `allow-reserved-ranges` for it, so the lab does not run on an older FRR.

## The rented server

`vps1` is a server that a customer rents from the hosting provider, as a small cloud instance.
It is on `cnet-cloud` with 203.0.113.10 and 2001:db8:9ec3:1::10, and its name is `vps1.bigcloud.example`.
The example builds its image `containernet_example:systemd` from `examples/example-containers/Dockerfile.systemd` at its first start.

systemd is the main process (PID 1) of the container, as on a real server.
It starts the web server lighttpd as a service.
`addDocker()` gives the container these options:

- `dcmd='/usr/lib/systemd/systemd'`: systemd as the main process.
- `cgroupns='private'`: systemd gets its own cgroup tree, with the cgroup of the container as its root.
- `security_opt=['writable-cgroups=true']`: Docker mounts the cgroup tree of a container read-only, and systemd then stops at its start with "Failed to create /init.scope control group: Read-only file system". The option makes the tree writable. With the private cgroup namespace, systemd can only change the cgroups below its own. Each supported system needs the option with Docker. It needs Docker 28.0 or later. The container needs no `SYS_ADMIN`, no `privileged` and no change of AppArmor. Podman refuses the option, and it gives systemd as the main process a writable cgroup tree itself. So with Podman, the example leaves the option out. On Rocky Linux, SELinux needs no change for it.
- `tmpfs` for `/run`, `/run/lock` and `/tmp`: without `SYS_ADMIN`, systemd mounts no file system itself.
- `stop_signal='SIGRTMIN+3'` and `stop_timeout=10`: at the stop of the lab, systemd gets the signal that shuts it down, stops its services and ends with exit code 0. In the test, this took 0.4 to 0.5 seconds. Without `stop_timeout`, the stop of the lab kills the container at once.

The size of the server comes from the table `SIZE` of the script: 1 CPU (`cpu_quota=100000`, `cpu_period=100000`) and 512 MB of memory (`mem_limit`).
As with a cloud instance, the size can change while the server runs:

Tested.

```
containernet> py vps1.updateCpuLimit( cpu_quota=200000 )
containernet> py vps1.updateMemoryLimit( mem_limit=1024 * 1024 ** 2 )
containernet> vps1 cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max
```

The server then has 2 CPUs and 1 GB.

A rented server has a console outside its own network.
Here, the web server of `vps1` is also on port 18080 of the loopback address 127.0.0.1 of the machine, on no other address (`ports=[80]`, `port_bindings={80: ('127.0.0.1', 18080)}`).
In another terminal of the machine:

Tested.

```
curl -I http://127.0.0.1:18080/
```

A published port needs an interface on a Docker network.
So `vps1` has the network mode `bridge`, which takes priority over `dockerNetMode='none'` of the lab, and an interface `eth0` on the default Docker network.
It carries only the port:

- The default routes of `vps1` lead into the lab, to `servergw`. The example replaces the default route of Docker.
- `vps1` forwards no packet between its two interfaces, and `eth0` has no IPv6 address.
- Its DNS server is `dhcpdns` at 203.0.113.2.

So each packet of `vps1` to the lab or to the outside goes through the lab and its exit.

## The OpenWrt home

`cnet-home` is a home network as most homes have it: a home router of its own between the home and the access provider.
`homegw` is that router.
It runs OpenWrt, the open source system of many real home routers, from the image of the OpenWrt project.
So a VM on `cnet-home` meets the same router as at home.
The router gives it its addresses and answers its DNS queries, translates IPv4, routes IPv6, blocks connections from the outside and has a web interface.

### The microVM

The example converts a container image to a disk and boots it with the matching OpenWrt kernel. On the first start it takes four steps.

1. [Dockerfile.openwrt](../examples/example-containers/Dockerfile.openwrt) starts with the official x86-64 OpenWrt root filesystem, pinned by digest.
2. It installs LuCI, QEMU Guest Agent, virtio-vsock and VFAT support and the GNU utilities for timeouts and file transfers. It copies the [agent configuration](../examples/example-containers/openwrt/qemu-ga.conf) and [seed reader](../examples/example-containers/openwrt/99-inetbox) into the image.
3. [`util/prepare-microvm`](../util/prepare-microvm) streams the filesystem of the stopped container into a sparse 104 MiB ext4 disk. The example removes Docker's `/.dockerenv` marker and checks that it is gone before caching the disk so that OpenWrt mounts `/proc` and `/sys` at boot.
4. The lab verifies the downloaded kernel against its SHA-256 digest and passes the disk and kernel to `net.addMicroVM()` with `image=` and `kernel=`. This lets OpenWrt start its own init system and manage both interfaces.

If the download of the packages or of the kernel fails, the example prints the error, waits for 10 to 30 seconds and tries again: up to four times for the packages, up to two times for the kernel.

The lab caches the disk and kernel under `/var/cache/internetinabox`. Changes to the build recipe, kernel, agent configuration or seed reader select a new cache directory. Changing lab addresses reuses the same base disk.

Each start uses [`writeFatDisk()`](vm-integration.md#seed-disks-for-direct-boot) to put the network configuration and a UCI batch for the hostname, DHCP and DNS on a separate disk. The lab passes it to `addMicroVM(seed=...)`. These files come from the trusted lab script and OpenWrt applies them as root.

Before network services start, the reader mounts `/dev/vdb` read-only as VFAT, applies the settings and unmounts the disk. The lab checks for `/tmp/inetbox-seeded` through the guest agent and stops if the reader did not finish. The lab removes its private temporary seed file after this check or on startup failure. Cloud Hypervisor holds the open disk until shutdown.

Cloud Hypervisor boots the kernel directly. Each run writes to its own disposable qcow2 overlay. Changes made in LuCI or the shell last until the lab stops.
The guest agent listens on vsock port 9000. Commands and [file transfers](vm-integration.md#guest-commands-and-files) work even when the lab has no routes.

OpenWrt runs its own kernel and init (`procd`). On first boot it applies these settings before starting network services.

- The home network `lan` on `eth0`: 192.168.148.1/24, and the first /64 of the delegated prefix.
- The WAN `wan` on `eth1`: the static addresses 198.18.65.2/30 and 2001:db8:4cbd:3::2/64 with the default routes to `accedge`, as the provider gives them, and the DNS server of the lab, `dhcpdns`, as upstream.
- `wan6` on the same link: DHCPv6 for the prefix only.
- dnsmasq of OpenWrt: the DHCP range 192.168.148.100 to 192.168.148.199, the domain `home1.cust.homeisp.example`, and the home PC with a static lease and a host name.
- dnsmasq treats the documentation ranges as private, and the lab numbers its public networks from them. So the example turns off two options of dnsmasq. The rebind protection would drop each answer of the lab DNS with such an address, and `boguspriv` would answer each reverse lookup of such an address with "no such name".

The firewall and the other settings are the defaults of OpenWrt.

### What the home gets

- IPv4: dnsmasq of OpenWrt gives a VM an address from 192.168.148.100 to 192.168.148.199 by DHCP, with 192.168.148.1 as gateway and DNS server. OpenWrt masquerades the home to its WAN address 198.18.65.2.
- IPv6: OpenWrt asks its provider for a prefix by DHCPv6 prefix delegation, as RIPE-690 and RFC 7084 describe it. Kea in `accedge` is the DHCPv6 server, odhcp6c of OpenWrt the client. The pool of Kea holds only the prefix 2001:db8:4cbd:200::/56, so the home gets the same prefix at each start. `accedge` routes the /56 to `homegw` by a static route: Kea does not make routes.
- OpenWrt puts the first /64 of the prefix on the home network, 2001:db8:4cbd:200::1/64. odhcpd of OpenWrt sends router advertisements with this /64 and with OpenWrt as DNS server. A VM makes its address by SLAAC. odhcpd also offers DHCPv6 addresses, as OpenWrt does by default, so a VM that asks gets one more address.
- DNS: OpenWrt answers the names of its home, `pc.home1.cust.homeisp.example` and the DHCP host names of the VMs in the domain `home1.cust.homeisp.example`. It asks `dhcpdns` for each other name.
- The firewall: the home can open each connection to the outside, and the answers come back. OpenWrt rejects a connection from the outside into the home. Over IPv6, echo requests and the ICMPv6 errors reach the home, as RFC 4890 asks. Over IPv4, the home network has no route from the outside anyway.
- The web interface LuCI is on http://192.168.148.1/ for the home. The firewall closes it toward the outside. The user `root` has no password, as on a new OpenWrt router, for LuCI and for SSH on port 22.

### Commands for the OpenWrt home

Run commands through the guest agent at the lab prompt. The same guest supports `cmd()`, `pexec()`, `copyTo()` and `copyFrom()` from Python.

Tested.

```
containernet> homegw cat /etc/openwrt_release
containernet> homegw ubus call network.interface.wan6 status
containernet> homegw ip -6 address show dev eth0
containernet> accedge cat /var/log/kea-dhcp6.log
containernet> homegw cat /tmp/dhcp.leases
containernet> homegw logread -e dnsmasq
containernet> homegw uci show dhcp
containernet> homegw nft list chain inet fw4 forward_wan
```

For an interactive shell, use `console homegw` and press Enter. Press Ctrl-] to detach.

`ubus` shows the delegated prefix of `wan6`, `ip` its first /64 on the home network.
The log of Kea in `accedge` shows the delegation.
`dhcp.leases` has the lease of each VM and of the home PC.

The web interface: with `--libvirt`, open http://192.168.148.1/ in the browser of a VM on `cnet-home`.
In both forms, this command on the machine asks LuCI from the network namespace of the home PC:

Tested.

```
sudo nsenter -t "$(sudo docker inspect -f '{{.State.Pid}}' mn.homepc)" -n curl -s -o /dev/null -w '%{http_code}\n' http://192.168.148.1/cgi-bin/luci/
```

It prints 403: LuCI answers with its login form.

## The home behind the CG-NAT

`cnet-cgn` is a home network as many access providers run it today.
The provider has too few public IPv4 addresses for each customer.
So it gives the home gateway an address from the shared address space 100.64.0.0/10 (RFC 6598).
IPv6 has no such shortage, so the home gets native IPv6 without NAT.

### IPv4: two NAT steps

A packet from a VM on `cnet-cgn` to the outside passes two NAT steps:

1. `cgnhomegw` masquerades 192.168.217.0/24 to its WAN address 100.72.13.218.
2. `acccgn` translates 100.64.0.0/10 to an address of its pool 192.52.193.0/24.

A server in the lab sees an address of the pool.
`acccgn` gives each address of the shared address space the same address of the pool for all its connections.
RFC 6888 calls this "paired" pooling.
A packet to the pool without a translation goes to a blackhole route.

In the lab, 100.64.0.0/10 is only on the link from `accedge2` to `cgnhomegw`.
`acccgn` has a static route to this link.
No route of the shared address space goes into BGP, so no route to it leaves AS 64496.
RFC 6598 asks this of a provider.
The routers of AS 64496 and the router `internet` have a blackhole route for 100.64.0.0/10.
So a packet to another address of the shared address space ends in the lab and does not leave by the exit.

### IPv6: a fixed prefix

The provider follows RIPE-690, the best current practice of the RIPE community for IPv6 prefixes of end users:

- The home gets a persistent /56: 2001:db8:4cbd:100::/56.
- The prefix is fixed. `cgnhomegw` has it in its configuration: a `LinuxRouter` runs the programs of the host, and the host has no DHCPv6 client for it. The OpenWrt home gets its prefix by DHCPv6 prefix delegation.
- `cgnhomegw` puts the first /64 of the prefix on the home network: 2001:db8:4cbd:100::1/64. For the rest of the /56, it has a route that rejects.
- `cgnhomegw` sends router advertisements with this /64. `dhcpdns` sends router advertisements with the same /64 and the DNS server 2001:db8:4cbd:100::2, with the router lifetime 0. A VM makes its address by SLAAC.
- `accedge2` routes the /56 to `cgnhomegw`. The route is static, as the prefix is persistent.
- The WAN link has a global /64 from the provider, 2001:db8:4cbd:6::/64, as RIPE-690 recommends.

The WAN addresses and the default routes of `cgnhomegw` are static, as with `homegw`.
A real home gateway gets them by DHCPv4, by router advertisements or by DHCPv6.

`cgnhomegw` has the simple security of RFC 6092 for IPv6:

- The home can open each connection to the outside. The answers come back.
- A connection from the outside into the home ends at `cgnhomegw`. It drops the packet.
- An echo request from the outside reaches the home. RFC 4890 lists echo requests among the ICMPv6 messages that a firewall must not drop.

### A VM on cnet-cgn

A VM on `cnet-cgn` gets:

- an IPv4 address from 192.168.217.100 to 192.168.217.199 by DHCP, with the gateway 192.168.217.1 and the DNS server 192.168.217.2,
- a SLAAC address in 2001:db8:4cbd:100::/64, the default route from the router advertisements of `cgnhomegw`, and the DNS server 2001:db8:4cbd:100::2 from those of `dhcpdns`.

[Attach a VM](#attach-a-vm) shows the interface element.
Use `cnet-cgn` as the network.

## The exit to the internet

The whole lab is behind two NAT steps.
The router `internet` masquerades the lab to the exit link.
`uplinknat` masquerades the exit link to the addresses of the host.
A packet from `cnet-cgn` passes four NAT steps.
The lab routers with NAT, `homegw`, `cgnhomegw`, `acccgn` and `internet`, drop each packet that their connection tracking marks invalid, for example a reset of a connection that they do not know.
No NAT rule sees such a packet, so it would leave with the address that the NAT hides.

The exit carries IPv4 only, for two reasons:

- The lab changes no IPv6 setting of the host. IPv6 to the outside needs IPv6 forwarding of the host. That removes the IPv6 default route that the host learns from router advertisements.
- The lab works when the home or work network of the user has no working IPv6.

NAT64 and DNS64 in the router `internet` give the IPv6 of the lab the outside.
The DNS server unbound gives each outside name an IPv6 address in 2001:db8:3380:64::/96.
The translator tayga turns the IPv6 packets to these addresses into IPv4 packets from its pool 198.18.130.0/24.
These IPv4 packets then take the two NAT steps.
So a VM of the lab reaches each outside name over IPv6, as in many mobile networks.

## The sealed mode

With `--sealed`, the lab is a closed network.
The option is a network seal, not a sandbox.
No node of the lab has a network path to the real internet or to the host.
This holds for the routers, the Docker hosts, OpenWrt, the home PCs, the Compose project and the VMs on the three networks.

Tested.

```
sudo venv/bin/python3 examples/internetinabox.py --sealed
```

The option also works with `--libvirt` and with Podman.
It needs the command `nft` of the package `nftables`, which the playbook installs.
Without `nft`, the example ends with a message.

The sealed mode closes each path from the lab to the host:

- The exit. `uplinknat` is a plain host in a network namespace of its own, with no NAT, no route and no link to the host. The default route of the router `internet` ends there. A packet to an outside address crosses the lab and stops in `uplinknat`. So NAT64 leads nowhere, and a lookup of an outside name, for example `deb.debian.org`, gets no address, neither from the DNS server of the lab nor from the DNS of Docker in a Compose service.
- The Docker network of `vps1`. `vps1` has only its lab link: no Docker network `bridge` with the NAT of Docker, and no port on the loopback of the host.
- The bridges on the host: `cnet-home0`, `cnet-cgn0`, `cnet-cloud0` and the bridge `cnet-inetbox0` of the Compose network. The table `bridge internetinabox` of nftables drops each frame that one of them passes to the host: frames to the bridge itself, broadcasts, and link-local multicast frames that a bridge passes up from a port. A bridge passes up the frames to the STP group address and to LLDP before nftables sees them. So each bridge runs without STP and with `group_fwd_mask` 0x4000: it then handles these frames as others, and the rule sees them. So the host does not answer a lab node and does not route its packets, whatever routes the node sets. Without these steps, root in a node could send a raw frame to the bridge. A host with the reverse path filter off (`rp_filter` 0) would take it, and the Docker NAT of the Compose network would send it to the internet.
- The devices of the lab switches `s1` to `s6` on the host. They stay down, so they take no frame.

The libvirt networks of `--libvirt` have no forward mode, no address and no DHCP of libvirt, also without `--sealed`.
The Compose services start after the seal of their bridge.
The rule goes after the example removes the bridges.
After a `kill -9` of the example, the table stays, and it would seal the bridges of the next lab.
The next start then stops and names the command that removes it, see [After a crash](#after-a-crash).

What stays:

- The whole lab: the routing, DHCP, DNS of the lab names, the web services and the NAT steps inside the lab.
- The CLI, `docker exec` and `nsenter` reach each node from the host. The host can send a packet into the lab, but no answer comes back.

Limits of the sealed mode:

- The sealed mode closes network paths only. Containers and network namespaces are not security boundaries: the plain hosts and containers share the kernel of the machine, and the FRR routers run as root on it. See [Limits](#limits).
- The machine that runs Containernet is the boundary: a dedicated VM or a dedicated physical machine. When the lab itself runs VMs, it is a physical machine or a VM with nested virtualization. For a red team range, malware analysis, or tests of untrusted software or AI agents, lock that machine down: no shared folders, no credentials, and no network path out that you did not choose.
- A VM in the lab with a second network device on another network has the path of that network.
- One lab runs on a machine: the bridges of the lab have fixed names.

`testSealed` in `examples/test/test_internetinabox.py` checks the sealed mode.
From each kind of node, it sends packets to an outside address by the routes of the node.
They reach `uplinknat` and stop there.
It also sends raw frames from a node on each bridge of the lab and from `servergw` on the switch `s4`, to the bridge, to all, and as link-local multicast, to the outside and to the host.
For this part, it turns the reverse path filter of the host off.
No packet leaves the host, and the host takes none of them.
The same frame from a VM stand-in on a bridge without the seal reaches the host, so a firewall of the host that drops the frame fails the test.
With firewalld, the test opens the UDP port of the frames for this part.
`testSealStp` checks the seal of a bridge with STP on, as libvirt makes it.

## The Compose network

The Docker network has no IPv6 on purpose.
For a network with IPv6, Docker turns on IPv6 forwarding for the whole machine and leaves it on.
A machine that learns its own IPv6 route from router advertisements then loses that route.
So `appgw` gives the services their IPv6.

The override file `examples/compose_network/internetinabox.yaml` does these things:

- It names the bridge `cnet-inetbox0` and gives the network 198.51.100.0/24.
- `com.docker.network.bridge.inhibit_ipv4` keeps the address 198.51.100.1 off the bridge. The router `appgw` holds it.
- The endpoint sysctl `net.ipv6.conf.IFNAME.disable_ipv6=0` keeps IPv6 on in each service. Docker disables IPv6 on an interface that it gives no IPv6 address.
- The service `web` has a fixed MAC address. Its SLAAC address is therefore fixed: 2001:db8:9ec3:2:42:c6ff:fe33:640a. The key `mac_address` is at the level of the service, not of its network: Podman reports the Docker API 1.41, and Docker Compose refuses the MAC address of a network below the API 1.44.
- The services ask the DNS server of the lab at 203.0.113.2.
- The network has the name `internetinabox_default` and the key `x-podman` asks `podman-compose` for the names of Docker Compose, for example `internetinabox-web-1`.

With Podman, the example makes the network `internetinabox_default` itself before Compose starts.
Podman puts the gateway address 198.51.100.1 on the bridge of a network, its Docker API drops `inhibit_ipv4`, and its bridge would take the router advertisements of `appgw`.
So the example makes the bridge `cnet-inetbox0` as a plain bridge of [Without libvirt](#without-libvirt), without an address and with IPv6 of the host off.
It makes the network on this bridge in the bridge mode `unmanaged` of Podman, which leaves the bridge as it is, without the DNS server of Podman and with the subnet, the range and the gateway of the override file and the labels of Compose.
Compose then uses this network.
After `docker compose down`, the example removes the network and the bridge.
After a `kill -9` of the example, the network stays. The next start then stops and names the command that removes it, `docker network rm internetinabox_default`, and `ip link del cnet-inetbox0` if the bridge stayed too.

Before the first router advertisement, the example checks that the host takes nothing from them.
The Docker network must have no IPv6, and each bridge must have `accept_ra` 0 or IPv6 off.
Else the example stops.

The exit link `uplinknat-eth0` is the one lab interface on the host with an address of the lab.
The other lab interfaces on the host, such as `homepc-br`, `cgnhomepc-br` and the veth pairs of `addExternal()`, have no address of the lab.
It has the addresses 192.0.2.73/30 and 2001:db8:3380:3::1/64, so that each network of the lab has IPv6.
The example sets its `accept_ra` to 0 when the link exists, before the first router starts.
So the host takes no route and no address from the lab on it.
The check above covers this interface too.

With the kernel module `br_netfilter`, the frames inside a bridge pass iptables and ip6tables.
A FORWARD policy DROP then drops the frames of the lab.
Docker also drops the frames to the Compose services that come through a bridge port.
In that case, the example adds a rule for each of its four bridges that accepts these frames.
It also adds a rule that accepts the bridged frames to 198.51.100.0/24 before the rules of Docker.
The stop removes these rules.

## DNS

`dhcpdns` is the DNS server of the lab.
In the OpenWrt home, OpenWrt answers DNS and asks `dhcpdns` for the names of the lab and of the outside.
Each organisation of the lab has a domain of its own under `example`:

| Organisation | AS | Domain |
|---|---|---|
| Access provider of the two homes | 64496 | `homeisp.example` |
| Tier-1 network A | 64497 | `westcarrier.example` |
| Tier-1 network B | 64499 | `eastcarrier.example` |
| Hosting provider | 64498 | `bigcloud.example` |
| All other networks, with the exit | 64500 | `restofworld.example` |
| The Compose project, a customer of the hosting provider | | `smallshop.example` |

The names follow these rules:

- The nodes keep their short names in the lab and in the CLI. Only DNS uses the names of the organisations.
- A name says the role of the node in its organisation, for example `edge1.homeisp.example` for `accedge`, `peer.westcarrier.example` for `t1apeer` and `gw-servers.bigcloud.example` for `servergw`. The table `NAMES` of the script holds the name of each node. A name changes there.
- The name of a router points to its loopback, IPv4 and IPv6. A node without a loopback has the name of its address toward its default route. For example, `ns.bigcloud.example` is `dhcpdns` with 203.0.113.2.
- The reverse lookup of each address of a node gives its name, for the loopback and for each link. So a trace shows the names of the routers.
- The home gateways are customers of the access provider: `home1.cust.homeisp.example` is `homegw`, `home2.cust.homeisp.example` is `cgnhomegw`. The only IPv4 address of `cgnhomegw` toward its provider is a shared address of the CG-NAT, so its name has only its IPv6 address. The reverse lookup of each of its addresses gives its name.
- `www.smallshop.example` is the Compose service `web`. The reverse lookup of its addresses gives the names that the hosting provider gives them: `host-198-51-100-10.bigcloud.example` and `host-2001-db8-9ec3-2-42-c6ff-fe33-640a.bigcloud.example`. These names point to the addresses too.
- `vps1.bigcloud.example` is the rented server `vps1`.
- `nat64.restofworld.example` is the NAT64 translator tayga in `internet`. `cpulimited` and `notools` are `demo-cpu.homeisp.example` and `demo-notools.westcarrier.example`.
- `pc.home1.cust.homeisp.example` is the home PC `homepc`, `pc.home2.cust.homeisp.example` is `cgnhomepc`. Each name has the IPv4 address of the PC in its home and its IPv6 address.
- A VM on `cnet-cgn` or `cnet-cloud` gets its DHCP host name in the domain `example`. A VM on `cnet-home` gets it in the domain `home1.cust.homeisp.example`, from OpenWrt. Only OpenWrt knows this name.

`dhcpdns` answers the names of `example` and the reverse lookups of the ranges of the lab itself, also for an address without a name.
These ranges are the ones in [Limits](#limits) and 2001:db8::/32.
So the reverse lookup of a NAT64 address gets no name.
`dhcpdns` asks unbound for each other name.

The service `web` asks the DNS server of the lab:

Tested.

```
sudo docker exec internetinabox-web-1 getent hosts peer.westcarrier.example
sudo docker exec internetinabox-web-1 getent hosts 198.18.81.37
```

The first command shows a loopback address of `t1apeer`.
The second one shows the name of `t1apeer` for the address of its link to `t1bpeer`.

## Commands in the CLI

Tested.

```
containernet> t1aedge vtysh -c 'show bgp ipv4 unicast 203.0.113.0/24'
containernet> t1apeer vtysh -c 'show isis neighbor'
containernet> t1arr1 vtysh -c 'show bgp ipv4 unicast summary'
containernet> cpulimited ping -c 2 notools
containernet> cpulimited ping -c 2 2001:db8:9ec3:2:42:c6ff:fe33:640a
containernet> dhcpdns curl -s tftp://198.51.100.10/marker
containernet> dhcpdns curl -s -g tftp://[2001:db8:9ec3:2:42:c6ff:fe33:640a]/marker
```

The CLI replaces the node name `notools` with its address.
The service `web` serves its marker over TFTP.

The log of dnsmasq, with each DHCP lease:

Tested.

```
containernet> dhcpdns cat /var/log/dnsmasq.log
```

The home behind the CG-NAT:

Tested.

```
containernet> py acccgn.netCmd( 'iptables -t nat -v -n -L POSTROUTING' )
containernet> cgnhomegw ip -6 address show dev cgnhomegw-eth0
containernet> cgnhomegw ip6tables -v -n -L FORWARD
```

The router image has no `iptables`.
The example sets the NAT rules of `acccgn` with the `iptables` of the host in the network namespace of the router.
`netCmd()` runs a command in the same way.
`cgnhomegw` runs the programs of the host, so its `ip6tables` is the one of the host.

[Commands for the OpenWrt home](#commands-for-the-openwrt-home) shows the first home.

The failover:

Tested.

```
containernet> link t1apeer t1bpeer down
containernet> t1aedge vtysh -c 'show bgp ipv4 unicast 203.0.113.0/24'
containernet> link t1apeer t1bpeer up
```

Wait a few seconds after the first command.
Right after it, the second command can still show the old path.
After the link goes down, the best path of 203.0.113.0/24 on `t1aedge` has the AS path 64500 64499 64498.
In the test, the failover took less than 1 second, and the return about 1 second.
A ping every 50 ms from `homepc` to `vps1` had no reply for 0.36 seconds after the cut.

The first home loses its line to the lab and gets it back, while the lab runs:

Tested.

```
containernet> py net.removeExternal( 'cnet-home0' )
containernet> py net.addExternal( 'cnet-home0', 's1' )
```

`removeExternal()` takes the bridge of `cnet-home` off the lab switch `s1`, and `addExternal()` attaches it again.
In between, a VM on `cnet-home` reaches nothing of the lab, not even its gateway.
After the second command, it reaches the lab again with its old address.
The test does the same with the stand-in of `cnet-home`.

## The home PCs

Each home network has a home PC: a Docker host on the router image `containernet_example:frr3`, which has the DHCP client dhcpcd.

| PC | Network | IPv4 | IPv6 | Name |
|---|---|---|---|---|
| `homepc` | `cnet-home` | 192.168.148.10 | 2001:db8:4cbd:200:42:c0ff:fea8:940a | `pc.home1.cust.homeisp.example` |
| `cgnhomepc` | `cnet-cgn` | 192.168.217.10 | 2001:db8:4cbd:100:42:c0ff:fea8:d90a | `pc.home2.cust.homeisp.example` |

A PC hangs on the bridge of its home network, as a VM there does.
The example makes a veth pair for it.
`Intf()` of the library moves one end into the container: `homepc-eth0`.
The other end, `homepc-br`, stays on the machine and joins the bridge `cnet-home0`.
So the frames of the PC go to the bridge, from there to the lab switch, and then to the home gateway, as the frames of a VM do.
A VM on the same network reaches the PC directly, without a router.
With `--libvirt`, the bridge is the bridge of the libvirt network.

A PC gets its addresses as a VM does:

- dhcpcd asks for an IPv4 address by DHCP. The DHCP server of the home gives the PC a fixed address for its fixed MAC address, with the gateway and the DNS server of the network. In the first home, this is OpenWrt, with a static lease. In the second home, it is dnsmasq in `dhcpdns`.
- The kernel of the PC makes its IPv6 address by SLAAC from the router advertisements of the home gateway. The fixed MAC address gives a fixed address.

The example starts dhcpcd before FRR, and dhcpcd skips the ARP check of its address.
So the PCs have their addresses and DNS servers when the CLI starts.
A name lookup in a PC answers as soon as the routing reaches the DNS server of the lab, 2 to 3 seconds later in the test.

The PC behind the CG-NAT shows the NAT steps.
A server of the lab sees the first PC at the address of `homegw` toward its provider, 198.18.65.2.
It sees `cgnhomepc` at an address of the pool of the CG-NAT, 192.52.193.0/24.
Over IPv6, each PC reaches the other one at its own address.
Over IPv4, no PC reaches the other home: each home is behind its NAT.
The firewall of each home gateway stops a TCP connection from the other home.

In the CLI, with a VM on `cnet-home` next to `homepc` and a VM on `cnet-cloud`:

Not tested.

```
containernet> homepc ping -c 2 www.smallshop.example
containernet> cgnhomepc ping -6 -c 2 vps1.bigcloud.example
containernet> homepc ping -c 2 <address of the VM on cnet-home>
containernet> homepc ping -c 2 <address of the VM on cnet-cloud>
containernet> homepc cat /var/log/dhcpcd.log
```

The first ping crosses the lab to the Compose service `web`, the second one goes to the rented server over IPv6.
The third ping stays on the bridge of the home: its reply has the TTL 64.
The fourth one crosses 16 routers.
The PC takes the DNS server of its home from DHCP, so names work in it.

## Attach a VM

With `--libvirt`, a VM attaches to a libvirt network of the lab while the lab runs.
It needs only DHCP on its interface.
The interface element of the libvirt domain:

Not tested.

```xml
<interface type='network'>
  <source network='cnet-home'/>
  <model type='virtio'/>
</interface>
```

## Without libvirt

Only the option `--libvirt` decides whether the example uses libvirt.
The example does not look for libvirt on the machine.
With the option and without a working libvirt, the example ends with a message.
It does not fall back to plain bridges.

Without the option, the example makes three plain Linux bridges with the names of the bridges of the libvirt networks.
It makes them as libvirt makes the bridge of a network without an address:

- The bridge has no address.
- IPv6 of the host is off on the bridge (`disable_ipv6` 1), with `accept_ra` 0 and `autoconf` 0. So the host takes nothing from the router advertisements of the lab.
- With `br_netfilter`, the rule of [The Compose network](#the-compose-network) accepts the frames inside the bridge, as for each bridge of the lab.

The lab on these bridges is the same as on the libvirt networks.
Only the VMs are missing: libvirt attaches a VM only to a network that it knows.

The home PCs hang on these bridges.
So all that [The home PCs](#the-home-pcs) shows works the same from them: their addresses, their names, the web service, the rented server, the other home and the NAT steps.

## After a crash

`exit` removes all that the example made.
If the example ends without its stop, some parts can stay.
That happens for example after SIGKILL or a power loss.

- The plain bridges, or the libvirt networks of `--libvirt`. The next start refuses to run and names them.
- The table `bridge internetinabox` of nftables of `--sealed`. The next start refuses to run and names it.
- The NAT rules of `uplinknat` in iptables. `mn -c` removes them.
- The value 1 of `net.ipv4.ip_forward`. `mn -c` puts back the value from before `uplinknat`. That is 1 too, because Docker sets it when it makes the Compose network.
- With `br_netfilter`, the rules with the comment `internetinabox` in iptables and ip6tables (see [The Compose network](#the-compose-network)). `mn -c` does not remove them.
- The Compose project. With Podman, also the network `internetinabox_default` and its bridge `cnet-inetbox0`.
- The lab containers and switches.

The plain routers end with the example, also after SIGKILL: their shells lose their terminal.
With them end their processes, their mounts, their NAT rules, the firewall of `cgnhomegw`, its router advertisements and Kea.
`mn -c` also ends the routers of a lab that still runs.
The copy of the image in `/var/cache/internetinabox` stays for the next start.

These commands remove them:

Tested.

```
sudo virsh net-destroy cnet-home; sudo virsh net-undefine cnet-home
sudo virsh net-destroy cnet-cgn; sudo virsh net-undefine cnet-cgn
sudo virsh net-destroy cnet-cloud; sudo virsh net-undefine cnet-cloud
(cd examples/compose_network && sudo docker compose -p internetinabox -f compose.yaml -f internetinabox.yaml down)
sudo venv/bin/mn -c
sudo venv/bin/python3 -c 'from mininet.examples.internetinabox import unaccept; unaccept()'
```

The last command removes the rules with the comment `internetinabox`.
`podman-compose` needs the two files for `down`, Docker Compose finds the project by its name.
With Podman, these commands remove the network and its bridge:

Tested.

```
sudo docker network rm internetinabox_default
sudo ip link del cnet-inetbox0
```

After the default form, these commands remove the bridges in place of the `virsh` commands:

Tested.

```
sudo ip link del cnet-home0
sudo ip link del cnet-cgn0
sudo ip link del cnet-cloud0
```

After `--sealed`, this command removes the table of nftables:

Tested.

```
sudo nft delete table bridge internetinabox
```

## Limits

- The lab uses the blocks of 198.18.0.0/15 in the table of [the networks](#the-networks). Some VPN and proxy tools use 198.18.0.0/15 too. If the network or the DNS server of the host is in a range of the lab, the lab routes these packets inside the lab.
- The lab also uses 192.168.148.0/24, 192.168.217.0/24, 192.0.2.0/24, 192.52.193.0/24, 203.0.113.0/24, 198.51.100.0/24, 100.64.0.0/10 and 240.0.0.0/4. The same holds for them. A host behind carrier-grade NAT or with Tailscale has addresses in 100.64.0.0/10. The lab does not reach them.
- Windows drops each packet from or to 240.0.0.0/4 in its network stack. A Windows VM in the lab reaches the servers of the hosting provider, but its trace shows `* * *` for the routers of the provider, and it cannot ping them.
- `web` has a SLAAC address. Docker gives no fixed IPv6 address on a network without IPv6.
- `cpu=0.25` of `cpulimited` is a quarter of all cores of the host, not of one core.
- No IPv6 packet leaves the lab. The lab reaches the outside over IPv6 only through NAT64.
- The CG-NAT of `acccgn` is a SNAT rule of iptables with paired pooling. It has no limit of ports for each customer, no port control protocol and no log of the translations. RFC 6888 asks for these.
- The firewall of `cgnhomegw` drops a connection from the outside at once. RFC 6092 recommends to answer a TCP connection attempt with an ICMPv6 error after 6 seconds.
- The user `root` of OpenWrt has no password, and its web interface and SSH are open to `cnet-home`.
- The port 18080 of `vps1` must be free on the loopback of the machine. Else the start of the example fails. With `--sealed`, `vps1` has no such port.
- The routers but `homegw` are plain hosts. Their programs run as root of the host with all capabilities. Their namespaces separate their network, mounts, processes, host name and IPC objects, but they do not limit the rights of these programs as a container does.
