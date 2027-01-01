# Containernet with Podman

Containernet can use Podman in place of Docker as its container engine.
Podman support is best effort.
The Python code of Containernet stays on the Docker API, and Podman serves this API on its socket.

Each command block has the mark "tested" or "not tested".
A test ran each block with the mark "tested" in the same form.

## Requirements

- Podman 5.7.0 or later from the distribution.
- Ubuntu 26.04 or later, Kali Linux, another Debian-based distribution with such a Podman, or [Rocky Linux 10](#rocky-linux-10).
  Debian 13 has Podman 5.4.2, so it needs Docker.
  Debian Testing works too, as an unofficial system, see [Debian Testing (unofficial)](#debian-testing-unofficial).
- No Docker on the same machine. Both engines claim the `docker` command and the Docker socket.

The tests passed with Podman 5.7.0 on Ubuntu 26.04, Podman 5.8.10 on Kali and Podman 6.1.4 on Rocky Linux 10.

## Install

Follow the host installation in [README-beta.md](../README-beta.md#option-1-host-installation).
It installs Containernet on the operating system of the machine itself, physical or VM.
Give the playbook the option `-e containernet_engine=podman`.

Tested.

```bash
sudo ansible-playbook -i "localhost," -c local containernet/ansible/install.yml -e containernet_engine=podman
```

The playbook installs `podman` and `podman-docker` from the distribution, and `podman-compose` from PyPI.
It adds nothing from the Docker repositories.
It also does these steps:

- It removes the Compose programs of the distribution: the packages `docker-compose`, `docker-compose-v2` and `podman-compose`. `podman` recommends `docker-compose`.
- It installs `podman-compose` of the release `podman_compose_version` of the playbook from PyPI, with its dependencies of the releases `podman_compose_requirements` (PyYAML and python-dotenv), in a venv of its own, `/opt/podman-compose`. On the Debian family, the Python of the system takes no `pip install` (PEP 668). The link `/usr/local/bin/podman-compose` puts the command on the `PATH`.
- It writes `/etc/containers/containers.conf.d/50-containernet.conf` with `compose_providers` set to `/opt/podman-compose/bin/podman-compose` and `compose_warning_logs = false`. So `docker compose` and `podman compose` run this `podman-compose`, without a note at each run.

- It creates `/etc/containers/nodocker`. Without it, each `docker` command of Podman prints a note to stderr. Containernet reads this output.
- It writes `/etc/containers/registries.conf.d/50-containernet.conf`. With it, Podman pulls a short image name such as `user/image` from Docker Hub, as Docker does.
- It starts `podman.socket` and enables it at boot. `docker.from_env()` finds this socket through `/run/docker.sock`.

On the Debian family, the playbook stops before it installs anything if the distribution offers no Podman 5.7.0 or later, for example on Debian 13 and Ubuntu 24.04.
It stops before it installs anything if Docker is installed: `docker-ce`, `docker.io`, `moby-engine` or the Docker snap. On a system with an old Podman and Docker, the message names the version of Podman.
It also stops before it installs anything if `/usr/local/bin/podman-compose` is another file than its link, for example a `podman-compose` of `pip install`. Remove that file and run the playbook again.
On Rocky Linux, it does not check the version of Podman.

A later run of the playbook needs the same option.
Without the option, the playbook stops with the message "Podman is installed. Run the playbook with -e containernet_engine=podman."
It does not install Docker over Podman.

Then install Containernet in a venv, as [README-beta.md](../README-beta.md#option-1-host-installation) shows.

## Use

Run Containernet as root, as with Docker.
The containers of Containernet are in the store of root Podman.

Tested.

```bash
sudo docker ps -a
```

`util/m` enters a container of Containernet with `sudo docker exec`.
A user without root rights has no access to the containers of root Podman.
Podman has no `docker` group.

Tested.

```bash
util/m d1 hostname
```

## Differences from Docker

Containernet removes these differences, so a topology works the same on both engines:

- Containernet stops a container with a timeout of 0 before it removes the container. Podman otherwise waits 10 s before a forced removal kills a container.
- Containernet adds the capability `NET_RAW` to each container. Docker gives it by default, and Podman does not. Without it, `ping` of a current Ubuntu image fails.
- Containernet stops the hosts in the reverse order of their start. Podman refuses to remove a container while another container shares one of its namespaces, for example with `ipc_mode`.
- `addExternal()` finds the bridge of a Podman network in the libpod API of Podman. Podman names the bridge `podman<n>`, and its Docker API does not give this name. So a network in the bridge mode `unmanaged`, whose bridge has no address, works too.
- Containernet writes the DNS servers of a host with `network_mode='none'` into its `/etc/resolv.conf`. Podman ignores them in this mode.
- All Docker hosts share one client of the Docker API. A new client asks the engine for its version, and Podman can take seconds for this answer.

These differences stay:

- Podman takes its subnets from `10.0.0.0/8`, the default subnet of Mininet. Docker takes them from `172.16.0.0/12` and `192.168.0.0/16`.
  - The default network `podman` has `10.88.0.0/16`. Each container of Containernet has its `eth0` in it.
  - A new network without a subnet gets a `/24` from `10.89.0.0` on, for example `10.89.0.0/24`.
- A Mininet host sends packets for `10.0.0.0/8` straight into the Mininet network, not to the NAT of Mininet. So it cannot reach a container in such a Podman network through the NAT. Give the network a subnet outside of `10.0.0.0/8`, or give Mininet another `ipBase`.
- Podman has no network `host`. Docker creates it by default.
- Podman makes the bridge of a network with its first running container and removes it when the last one stops. So `addExternal()` of a Podman network needs a running container in the network.
- Podman refuses `removeDocker()` of a container while another container shares one of its namespaces. The call gives an error line, the container stops, and `net.stop()` removes it after the other container.
- The Docker API of Podman drops the network option `com.docker.network.bridge.inhibit_ipv4`. Podman puts the gateway address on the bridge, and the bridge has `accept_ra` 1. A network in the bridge mode `unmanaged` on a bridge of the host keeps the bridge as it is: `docker network create --interface-name <bridge> --opt mode=unmanaged --disable-dns ...`. The DNS server of Podman needs the gateway address on the bridge.
- Podman takes the MAC address of a container only from its network, not from the configuration of the container (`MacAddress` of the Docker API).
- `docker compose` runs `podman-compose`, see [Install](#install). `podman-compose` names a container `<project>_<service>_1` and the default network `<project>_default`. With `x-podman: {name_separator_compat: true}` in the Compose file, Docker ignores the key and `podman-compose` names the container `<project>-<service>-1`, as Docker does, and the default network `<project>-default`. The override file of `examples/internetinabox.py` has the key and names its network. `podman-compose` puts the key `mac_address` of a service into its first network. Its `down` needs the Compose files and leaves a network that `up` did not make.
- Podman refuses the security option `writable-cgroups=true` of Docker. It gives systemd as the main process of a container a writable cgroup tree itself.
- Podman reports no `kill` event when it stops a container, only `die`.
- The inspect output of a container names the image with its registry, for example `docker.io/openwrt/rootfs:x86-64-25.12.6`.

## Debian Testing (unofficial)

Debian Testing with Podman or Docker is an unofficial system.
Containernet works on it, but it is not part of the regular tests, so a change of Containernet or of Debian Testing can break it without notice.
It is not one of the supported systems of [README-beta.md](../README-beta.md#supported-systems).
The install is the one of Debian 13. With Podman, Debian Testing has Podman 5.8.10.
With Docker, the playbook takes the Docker apt repository of Debian 13 (`docker_fallback_release`): Docker has no apt repository for Debian Testing, and Debian Testing has no `VERSION_ID` in `/etc/os-release`.

## Rocky Linux 10

Rocky Linux 10 is one of the [supported systems](../README-beta.md#supported-systems), with Podman only and with SELinux in the mode enforcing.
Docker is not supported on it. The playbook stops if you do not give it `-e containernet_engine=podman`.

The whole test suite passed on a Rocky Linux 10.3 server with Podman 6.1.4, Open vSwitch 3.5.3, SELinux in the mode enforcing and firewalld running. Only the check of the microVMs and the three checks that need a virtual X display were skipped, see [Skipped tests](#skipped-tests). SELinux gives the limits below.

The example `examples/internetinabox.py` runs on Rocky Linux 10 with SELinux in the mode enforcing and firewalld running. Its tests passed. It needs no change of SELinux and no `label=disable`. The host of Rocky Linux has a strict reverse path filter (`net.ipv4.conf.default.rp_filter` 1), so the routers of the example set a loose one, see [internetinabox.md](internetinabox.md#the-hosting-provider).

### Install on Rocky Linux

Rocky Linux has no package `ansible`. Install `ansible-core` and git:

Tested.

```bash
sudo dnf install -y ansible-core git
```

Then clone the repository and run the playbook with Podman:

Tested.

```bash
git clone -b 4.x-beta https://github.com/MeatBunny/containernet.git
sudo ansible-playbook -i "localhost," -c local containernet/ansible/install.yml -e containernet_engine=podman
```

Then create the venv and run `pip install`, as [README-beta.md](../README-beta.md#option-1-host-installation) shows.

On Rocky Linux, the playbook does these steps in place of the steps for Debian:

- It adds the repositories EPEL and the NFV SIG of CentOS (Open vSwitch) with their release packages from the repository `extras` of Rocky Linux.
  It installs `help2man` from the repository CRB.
- It installs `kernel-modules-extra` for the running kernel, if the system lacks it. The modules of `iptables` are in this package.
  If the repositories no longer have this version, the playbook stops. Run `sudo dnf upgrade`, restart the machine and run the playbook again.
- It installs Open vSwitch as the package `openvswitch3.5` of the NFV SIG, in the version of `ovs_source_version`, not the newest, and starts the unit `openvswitch`.
- It installs `podman` and `podman-docker` with `dnf`. `podman-compose` comes from PyPI, as on the Debian family, see [Install](#install).
- It installs `qemu-kvm-core` and `edk2-ovmf` for the [VM nodes](vm-integration.md#native-vm-nodes) with `backend='qemu'`.
- It builds `ovs-testcontroller`, see below.

### The controller ovs-testcontroller

`Controller`, the default controller of Containernet, runs `ovs-testcontroller` of Open vSwitch.
The Debian family has it in the package `openvswitch-testcontroller`.
No package of Rocky Linux, EPEL or the NFV SIG has it.
So the playbook builds it from the source release of Open vSwitch:

- The source is the release tarball of the installed version from `https://www.openvswitch.org/releases/`.
  The Open vSwitch project publishes no checksum and no signature for its tarballs. It signs the git tag of each release.
  The playbook holds the SHA-256 checksum of the tarball in `ovs_source_sha256`, and the download fails if the checksum differs.
  Before the checksum went into the playbook, the files of the tarball were compared with the signed tag `v3.5.3`: each file of the tag is in the tarball with the same content. The other files of the tarball are made by autotools, for example `configure`.
- The playbook builds only the program `ovs-testcontroller` and the library of Open vSwitch that it links statically.
  It needs no package beyond `gcc`, `make` and `python3`, which the playbook installs anyway.
  The build has no SSL support and no capability support (`--disable-ssl --disable-libcapng`).
  The program uses `/var/run/openvswitch` for its control socket, as `ovs-vswitchd` of the package.
- It installs only `/usr/bin/ovs-testcontroller` and removes the build directory.
  Nothing of the build replaces a file of the package `openvswitch3.5`.
  `/usr/bin` is on the `PATH` of `sudo`. The `sudo` of Rocky Linux has no `/usr/local/bin` on its `PATH`.
- The build (`configure` and `make`) took about 60 seconds in a test VM with 4 CPUs.
- A later run of the playbook builds again only if `ovs-testcontroller --version` does not show the version of the source.

If the NFV SIG no longer has this version, the playbook stops when it installs the packages.
If an update of the system, for example `dnf upgrade`, brings another version of Open vSwitch, a later run of the playbook stops before the build with this message:

```txt
Open vSwitch 3.5.4 is installed, but the playbook builds ovs-testcontroller from the source of Open vSwitch 3.5.3. Set ovs_source_version and ovs_source_sha256 in ansible/install.yml to the release 3.5.4, as doc/podman.md shows.
```

The playbook stops at this task, so its later tasks do not run. The installed `ovs-testcontroller` stays as it is.
To update the playbook to the new version, for example 3.5.4:

1. Download `https://www.openvswitch.org/releases/openvswitch-3.5.4.tar.gz` and compute its checksum with `sha256sum`.
2. Check the tarball against the signed tag `v3.5.4` of `https://github.com/openvswitch/ovs`: `git verify-tag v3.5.4` with the key of the release manager, then compare the files of the tag (`git archive v3.5.4`) with the files of the tarball.
3. Set `ovs_source_version` to `3.5.4` and `ovs_source_sha256` to the checksum in `ansible/install.yml`, and run the playbook again.

### SELinux

SELinux stays in the mode enforcing. The playbook does not change the policy.
`ovs-testcontroller` runs as root in the domain of the user who starts Containernet (`unconfined_t`). It needs no label of its own and no port rule. The audit log had no denial for it in the tests.

`ovs-vswitchd` runs in the confined domain `openvswitch_t`.
The policy lets it connect to the ports of the types `openflow_port_t` (6633 and 6653) and `openvswitch_port_t` (6634), and listen only on `openvswitch_port_t`.
The playbook cannot label the ports that a lab uses in advance: the user chooses them, and a label on a range takes these ports from all other services.
This gives three limits:

- The controller of a switch must listen on 6633, 6634 or 6653.
  The default port of `Controller` and of `RemoteController` is 6653, and the examples `controllers.py` and `controllers2.py` use 6633 and 6634.
  For a controller on another port, for example 6699, `ovs-vswitchd` cannot connect: the switch does not reach the controller, and a ping in the lab fails.
  The audit log shows `avc: denied { name_connect } for comm="ovs-vswitchd" dest=6699`. Add the port to the type:

  Tested.

  ```bash
  sudo semanage port -a -t openflow_port_t -p tcp 6699
  ```

  The default controller of a lab with an id listens on a port of its own, 16653 plus the id read as a number in base 36, for example 17024 for the lab `ab` ([Several labs on one machine](../README-beta.md#several-labs-on-one-machine)).
  Such a port needs the same rule, for example `sudo semanage port -a -t openflow_port_t -p tcp 17024`, or the controller gets `port=6653`.
  Only one lab at a time can use 6653.

- `mn` and `Mininet( listenPort=... )` ask each switch to listen on a port from 6654 on, for `ovs-ofctl` over TCP from this machine: the port is only on the address 127.0.0.1. `mn` does so only in a lab without an id, or with `--listenport`.
  These ports have the type `unreserved_port_t` (6667 and 6697: `ircd_port_t`), so SELinux does not let `ovs-vswitchd` listen there.
  The lab works: Containernet and the command `dpctl` of its CLI reach a switch through its local socket, not through this port.
  `/var/log/openvswitch/ovs-vswitchd.log` shows `socket_util|ERR|6654: bind: Permission denied` for each switch, and `ovs-ofctl show tcp:127.0.0.1:6654` gets no answer.
  To allow these ports, for example for 10 switches:

  Tested.

  ```bash
  sudo semanage port -a -t openvswitch_port_t -p tcp 6654-6663
  ```

- A container runs in the domain `container_t`. It can only write a host folder of a volume with the label `container_file_t`.
  Without it, a write fails with `Permission denied`, for example `touch: cannot touch '/data/x': Permission denied`.
  Give the volume the option `z`: Podman then labels the folder for containers. For example, `volumes=['/srv/lab:/data:z']`.
  Give `z` only to a folder that belongs to the lab. Never give it to a system folder such as `/`, `/home` or `/usr`: Podman would relabel each file in it, and services of the system can fail after that.
  Docker and Podman on the Debian family, which has no SELinux, accept `z` too.

The volume `/:/mnt/vol1:rw` of the example `d4` in [README-beta.md](../README-beta.md#write-a-topology-script) needs one more option on Rocky Linux.
Without it, the container starts, but SELinux denies it most of the files: `cat /mnt/vol1/etc/hostname` gives `Permission denied`, and so does a write to `/mnt/vol1/tmp`.
The option `z` is no remedy here, see above. Turn the SELinux separation off for this one container instead, with the security option `label=disable`. The container then reads and writes the files of the volume as root on the machine does.

Tested.

```python
d4 = net.addDocker('d4', dimage="containernet_example:debian13", volumes=["/:/mnt/vol1:rw"], security_opt=['label=disable'])
```

### firewalld

firewalld runs on a Rocky Linux server by default, and it can stay on.
The tests passed with firewalld running in its default zone `public`, also the tests of the `NAT` node, which forwards the packets of a lab to the outside, and of `addExternal()`.

The lab side of the `NAT` node, for example the interface `nat0-eth0`, is in no zone of firewalld.
firewalld forwards a packet from such an interface only to the interfaces of its default zone, so it would reject the packets of the lab to a container network of the machine.
So while firewalld runs, the `NAT` node puts its lab side into the zone `trusted` for the time of the lab, at run time only, and takes it out at its stop.
This opens the lab side as the rules of the NAT do on a machine without firewalld.
If the interface was in the zone `trusted` before the lab, it stays there after the stop.
If the lab did not stop, for example after `kill -9`, `mn -c` takes the interface out of the zone, as does the cleanup of `mn` after Ctrl-C during the start. An interface of the permanent configuration of the zone stays.
A `NAT` node in a network namespace of its own (`inNamespace=True`) leaves firewalld alone.
When firewalld is stopped, disabled, masked or not installed, the `NAT` node leaves firewalld alone.
With the kernel module `br_netfilter`, firewalld also rejects the frames inside a Linux bridge that is in no zone. So a `LinuxBridge` (`--switch lxbr`) puts its bridge into the zone `trusted` in the same way.
A node in the network namespace of the machine (`inNamespace=False`) is behind firewalld: it rejects a connection from the lab to such a node, for example of `iperf`. To allow it, put the interface of the node into the zone: `sudo firewall-cmd --zone=trusted --add-interface=h2-eth0`.
If firewalld starts, restarts or reloads while the lab runs, the lab side is in no zone again, and the lab hosts no longer reach the container networks of the machine. The path to the outside still works. Stop and start the lab again.

### CPU limits

The kernel of Rocky Linux 10 has `CONFIG_IRQ_TIME_ACCOUNTING`, which the kernel of Debian 13 has not.
So the kernel does not bill the packet processing in softirq to the cgroup of a host, and the CPU limit of a `CPULimitedHost` covers only the work of its programs.
In a test VM with 4 CPUs, iperf between two hosts without a limit used 0.71 CPU in the cgroup of the client on Rocky Linux and 1.00 CPU on Debian 13. The softirq time of 0.4 CPU of the machine was billed to no host on Rocky Linux.
With the same CPU limit, a host on Rocky Linux therefore sends more than on Debian 13.

## Skipped tests

With Podman, only the check `69-microvm` is skipped: the tool that converts an image to the disk of a microVM uses Docker.
The example `examples/internetinabox.py` runs with Podman. Its tests passed with `podman-compose` 1.6.0 and Podman 5.7.0 on Ubuntu 26.04, Podman 5.8.10 on Kali and on Debian Testing, and Podman 6.1.4 on Rocky Linux 10.

On Rocky Linux, the checks `47-xterm-xauthority`, `54-xterm-privatepids` and `55-xterm-two-labs` are skipped too: they need a virtual X display, Xvfb or Xvnc, and no repository of Rocky Linux 10 (BaseOS, AppStream, CRB) and no repository of EPEL has one. They have only Xwayland, which needs a Wayland compositor.
