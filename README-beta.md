# Containernet 4.x beta

<img align="left" width="200" height="200" style="margin: 30px 30px 0 0" src="/assets/logo.png" />

Containernet is a fork of the [Mininet](http://mininet.org) network emulator. Mininet builds a virtual network of hosts, switches and links on one Linux machine. Containernet uses [Docker](https://www.docker.com) containers as the hosts of this network. With it, you can build emulators and testbeds for networks and cloud systems.

This file describes the 4.x beta line of an unofficial fork of Containernet. Version 4 keeps the core Python API of Mininet and Containernet 3: `Containernet`, `addDocker()`, `addSwitch()`, `addLink()` and the command line interface (CLI). These are the main changes of version 4:

- `net.addVM()` adds an integrated VM that starts and stops with the lab. It can share a switch with containers, plain hosts and external VMs. The playbook installs QEMU, Cloud Hypervisor and UEFI firmware on supported x86-64 hosts. See [Integrated or external VMs?](doc/vm-integration.md#integrated-or-external-vms).
- `net.addExternal()` connects an existing network device to a lab switch. External VMs stay under their own manager's control when the lab disconnects them. See [Devices of the machine and VMs on a lab switch](#devices-of-the-machine-and-vms-on-a-lab-switch) and [Docker Compose networks in a lab](#docker-compose-networks-in-a-lab).
- `privatePids=True` lets a plain host run services as a separate machine does, without an image and without an engine. The host gets its own process list, host name and IPC objects. It also starts about twice as fast as a Docker host. See [Hosts with their own processes, host name and IPC](#hosts-with-their-own-processes-host-name-and-ipc).
- Each plain host, router, local controller and integrated VM gets a cgroup. You can read CPU usage, set CPU limits on plain hosts and stop detached processes with their node. See [Workload cgroups and CPU limits](#workload-cgroups-and-cpu-limits).
- Containernet holds the shell of each Docker host on its own connection to the engine. No `docker exec` program for each container stays on the machine, and a Docker host uses about 10 MB less memory. See [The shell of a Docker host](#the-shell-of-a-docker-host).
- The image of a Docker host needs no network tools, and with `shell='sh'` no `bash`. A container publishes no port by default. New options of `addDocker()` run systemd as the main process, and `Containernet( dockerNetMode='none' )` keeps the containers off the Docker networks. `cmdDetached()` starts a service without the control shell, and `popen()` and `pexec()` of a Docker host run without a pty by default. See [Lab images without network tools](#lab-images-without-network-tools), [New options of addDocker()](#new-options-of-adddocker) and [Detached commands](#detached-commands).
- Podman can replace Docker as the engine, as a best effort. See [Podman as a second engine](#podman-as-a-second-engine).
- `LinuxRouter` forwards IPv4 and IPv6 between its links. See [LinuxRouter for IPv4 and IPv6](#linuxrouter-for-ipv4-and-ipv6).
- `mn -c` removes only the Open vSwitch bridges and the containers of Containernet. Other bridges and containers of the machine stay. See [A cleanup that keeps other bridges and containers](#a-cleanup-that-keeps-other-bridges-and-containers).
- Several labs can run on one machine at the same time, also with the same node names. Each lab gets an id of two characters, `mn --lab ab` or `Containernet( lab='ab' )`, and `mn -c --lab ab` removes one lab. See [Several labs on one machine](#several-labs-on-one-machine).
- A lab can run in the background as a systemd unit, `mn --detach`, and take one line of the CLI at a time, `mn --cmd`, with the exit code of the line. The CLI command `state` prints the state of the lab as JSON. So a script or an AI agent can drive a lab with plain commands. See [Run a lab in the background](#run-a-lab-in-the-background).
- Version 4 runs on current systems only: Python 3, cgroup v2, `iproute2` and the test controller of Open vSwitch, with one install path through the playbook. Parts that did not work on current systems are gone. See [Supported systems](#supported-systems), [Current system tools](#current-system-tools) and [Breaking changes](#breaking-changes).
- `make testall` runs the whole test suite in a throwaway machine. See [Tests in throwaway machines](#tests-in-throwaway-machines).
- `examples/internetinabox.py` emulates a small internet with 36 routers, three libvirt networks for VMs with a home PC next to the VMs of each home, and a Compose project. The router of the first home is an OpenWrt microVM on KVM, with its own DHCP, DNS, firewall and web interface. It shows most of these changes in one lab. Without the option `--libvirt`, it runs on plain Linux bridges and needs no libvirt. With `--sealed`, it is a closed network with no path to the real internet. See [A fake internet in a box](#a-fake-internet-in-a-box).


## Terms in this file

- **Lab**: the virtual network that Containernet starts, with its hosts, switches and links. A Mininet text calls it a "network" or a "topology".
- **Lab id**: two characters of `a-z` and `0-9`, for example `ab`, that name a lab. With ids, several labs run on one machine at the same time. A lab without an id works as in Mininet. See [Several labs on one machine](#several-labs-on-one-machine).
- **Node**: one element of a lab, for example a host, a switch, a router or a controller.
- **Docker host**: a node of the lab that is a Docker container. Each `addDocker()` call adds one.
- **The machine**: the computer or VM on which Containernet runs. Its operating system is the "host system".
- **Switch**: a virtual network switch of the lab. By default, it is an Open vSwitch bridge (`OVSSwitch`).
- **Controller**: a program that tells the switches how to forward packets (OpenFlow).
- **Clone**: your local copy of this git repository.
- **Playbook**: the Ansible file `ansible/install.yml`. It installs everything that Containernet needs.
- **venv**: a Python virtual environment, a directory with its own Python packages.
- **Engine**: the container program, Docker or Podman.

## State of this branch

This branch is the 4.x beta line. Beta means three things:

- The API and the behavior can change from one beta to the next.
- Each beta passes the complete test suite on the supported systems.
- The project promises no final release and no release date.

The current beta is `4.0.0b2`. The command `mn --version` prints it.

## Supported systems

- Ubuntu 24.04 and 26.04
- Debian 13
- Kali Linux (rolling release)
- Rocky Linux 10, with Podman only and with SELinux in the mode enforcing. Docker is not supported on it. [Install on Rocky Linux 10](#install-on-rocky-linux-10) has the install, and [doc/podman.md](doc/podman.md#rocky-linux-10) has its limits.

The complete test suite passes on each of these systems before a change goes into this branch. Debian-based distributions outside this list can work, but nobody tests them. Ubuntu 22.04 is not supported.

Debian Testing with Docker or Podman is an unofficial system. Containernet works on it, but it is not part of the regular tests. The install is the same as on Debian 13. Docker has no apt repository for Debian Testing, so the playbook takes the Docker apt repository of Debian 13.

## Requirements

- A machine with one of the supported systems. A VM is fine.
- A user with `sudo` rights. Containernet needs root rights to create the network.
- Internet access, to download the packages and the container images.
- Python 3. The tests pass with Python 3.12 on Ubuntu 24.04 and Rocky Linux 10, 3.13 on Debian 13 and 3.14 on Ubuntu 26.04 and Kali.
- A writable [cgroup v2 hierarchy](#workload-cgroups-and-cpu-limits) at `/sys/fs/cgroup` for local workloads. Each supported system uses cgroup v2 by default.

The playbook installs everything else: Docker, Open vSwitch, the network tools, `mnexec` and the example image. `mnexec` is a small helper program of Mininet that runs commands in the network namespace of a node.

## Installation

There are two ways to install Containernet. Both use the same Ansible playbook:

- [Option 1: Host installation](#option-1-host-installation) on the operating system of a physical machine or a VM.
- [Option 2: Nested Docker deployment](#option-2-nested-docker-deployment) in a Docker container.

### Option 1: Host installation

A host installation installs Containernet on the operating system of the machine itself, physical or VM, not inside a container. The word "host" stands for this machine here, not for a host of a lab. This option is the most flexible.

On Ubuntu, Debian and Kali, follow the [quick start](QUICKSTART.md) to install and run your first lab. `setup.sh` does not install on Rocky Linux, see [Install on Rocky Linux 10](#install-on-rocky-linux-10).
Run `./setup.sh` in a clone you can write to, as a regular user with sudo rights.
It installs Ansible if needed, runs the playbook with Docker CE by default, installs Containernet into `venv/` with pip and installs the man pages.
After a `git pull`, run it again with the same options. It reuses the venv.

| Command | What it does |
|---|---|
| `./setup.sh` | Install in normal mode and check the result. |
| `./setup.sh --dev` | Install in edit mode with the test tools and MCP. |
| `./setup.sh --mcp` | Include MCP in a normal install. |
| `./setup.sh --podman` | Use [Podman](doc/podman.md#requirements) in place of Docker CE. Works with either Python mode. |
| `./setup.sh --check` | Check the installed commands, Open vSwitch, the container API and the example image without running an install or starting a lab. |

#### Run the steps by hand

These are the same steps that `setup.sh` runs after you clone the repository. Use them for custom playbook options.

First, install Ansible and git:

```bash
sudo apt-get update && sudo apt-get install ansible git
```

Then clone the repository:

```bash
git clone -b 4.x-beta https://github.com/MeatBunny/containernet.git
```

Run the Ansible playbook to install the dependencies:

```bash
sudo ansible-playbook -i "localhost," -c local containernet/ansible/install.yml
```

The playbook installs the system packages, Docker and Open vSwitch. It builds and installs `mnexec` and builds the example image `containernet_example:debian13`. Two examples need the OpenSSH server. If the machine has none, the playbook installs it and leaves it off. If NetworkManager is installed, the playbook also configures it to leave the network devices of a lab alone, so that NetworkManager does not change or remove them ([doc/vm-integration.md](doc/vm-integration.md)).

The clone can have any name and can be in any directory. Give the playbook the path to the `ansible/install.yml` file of your clone. You can run the playbook again at any time, for example after a `git pull`. To install Podman instead of Docker, follow [doc/podman.md](doc/podman.md).

The playbook installs Docker CE from the Docker apt repository. If the machine has a Docker from another source, for example `docker.io` of the distribution, `moby-engine` or the Docker snap, the playbook stops before it changes anything and names that Docker. Uninstall it and run the playbook again. To keep `docker.io` of the distribution, run the playbook with `-e docker_source=distribution` instead.

If the Docker apt repository is already a source of apt in another file than `/etc/apt/sources.list.d/docker.sources`, for example `docker.list` of an older guide of Docker, the playbook keeps that source and writes no source of its own. A second source with another key file would stop each `apt-get update`. With `-e docker_repo_mirror=<URL>`, the playbook takes Docker CE from a mirror of the Docker apt repository with the directories `ubuntu` and `debian`. The default is `https://download.docker.com/linux`. The key of the repository still comes from `download.docker.com`, and apt checks the signature as before.

The option `-e docker_source=distribution` installs `docker.io` and the Docker Compose of the distribution (`docker-compose-v2` on Ubuntu, `docker-compose` on Debian and Kali) and no Docker apt repository. Containernet does not support such an install. The playbook stops if the machine has Docker CE. The option has no effect with `-e containernet_engine=podman`. The Docker of the distribution can be too old for a feature of Containernet: `docker.io` of Debian 13 is Docker 26.1.5, and the example `examples/internetinabox.py` needs Docker 28.0 or later, see [doc/internetinabox.md](doc/internetinabox.md#preconditions).

Finally, install Containernet in a Python virtual environment (venv). Ubuntu, Debian and Kali do not let `pip` install packages into the Python of the system, not even as root. If you try, `pip` stops with the error `externally-managed-environment` (see PEP 668). Create the venv in the clone and activate it:

```bash
cd containernet
python3 -m venv venv
source venv/bin/activate
```

Then run one of the four `pip install` commands below:

- Edit mode (`-e`): Python uses the files of the clone directly. A change to the code takes effect at once, without a new install. Use it if you want to change Containernet.
- Normal mode: `pip` copies the code into the venv. A change to the clone takes effect only after a new `pip install`.
- The extra `test` also installs the packages that the tests need (`pytest`, `pexpect` and the MCP SDK). Use it if you want to run the tests.
- The extra `mcp` installs the MCP SDK for `mn --mcp`, the MCP server of [doc/automation.md](doc/automation.md#mcp), for example `pip install ".[mcp]"`. The extra `test` includes it.

```bash
# Edit mode
pip install -e .
# Normal mode
pip install .
# Normal mode with the extra "test"
pip install ".[test]"
# Edit mode with the extra "test"
pip install -e ".[test]"
```

To install the man pages of `mn` and `mnexec`, run this command in the clone. `make` makes the man page of `mn` with the Python of the venv, so the command gives that Python with `PYTHON`:

```bash
sudo make install-manpages PYTHON=venv/bin/python3
```

Each new shell needs the venv again. Activate it with `source venv/bin/activate` in the clone. After the install, go to [Get started](#get-started).

#### Install on Rocky Linux 10

On Rocky Linux 10, the host installation works with Podman only. The playbook is the same. Install Ansible and git with `dnf`. Rocky Linux has no package `ansible`, so install `ansible-core`:

```bash
sudo dnf install -y ansible-core git
git clone -b 4.x-beta https://github.com/MeatBunny/containernet.git
sudo ansible-playbook -i "localhost," -c local containernet/ansible/install.yml -e containernet_engine=podman
```

Then create the venv and run `pip install` as above. On Rocky Linux, the playbook adds the repositories EPEL and the NFV SIG of CentOS (for Open vSwitch), and it builds the controller `ovs-testcontroller` from the source of Open vSwitch, because no Rocky package has it. SELinux stays in the mode enforcing, and firewalld can stay on. [doc/podman.md](doc/podman.md#rocky-linux-10) describes the build and the limits of SELinux, for example for volumes.

### Option 2: Nested Docker deployment

Containernet can run inside a privileged Docker container. This setup is a nested Docker deployment: Containernet in a container starts the containers of the lab. This branch does not publish a ready-made image, so you build the image from your clone.

The image needs a private cgroup v2 namespace with a writable `/sys/fs/cgroup`. Keep Docker's private namespace setting or pass `--cgroupns=private`. Leave the machine's cgroup hierarchy outside the container. A plain host in the nested lab can use quotas or pinning only if its parent already provides the corresponding controller.

The machine needs Docker. If its kernel module `openvswitch` is not loaded, the container loads it. Run this command in the directory of the clone to build the image:

```bash
sudo docker build -t containernet/containernet .
```

The image build runs the same playbook. It installs Containernet with the extra `test` into the venv `/opt/venv` of the image.

The examples use the example image `containernet_example:debian13`. The Containernet container uses the Docker of the machine to start the lab containers, so this image must exist on the machine. Build it there:

```bash
sudo docker build -t containernet_example:debian13 -f examples/example-containers/Dockerfile.debian13 examples/example-containers
```

Start the default example of Containernet:

```bash
sudo docker run --name containernet -it --rm --privileged --pid='host' --net='host' -v /var/run/docker.sock:/var/run/docker.sock containernet/containernet
```

Or start the container with a shell:

```bash
sudo docker run --name containernet -it --rm --privileged --pid='host' --net='host' -v /var/run/docker.sock:/var/run/docker.sock containernet/containernet /bin/bash
```

## Get started

Containernet works like Mininet. You describe a lab in a Python script, called a topology script. The `mn` command starts the standard topologies of Mininet without a script. This section assumes a [host installation](#option-1-host-installation).

### Run a basic example

Containernet needs root rights, so you start it with `sudo`. But `sudo` does not keep your `PATH`. So a command that runs as root does not find the programs of your venv, even when the venv is active. Give the path of the program in the venv instead: `venv/bin/python3` for a topology script and `venv/bin/mn` for the `mn` command. The Python of the venv finds Containernet by itself.

Go to the `containernet` directory of your clone. Then start the example topology:

```bash
sudo venv/bin/python3 examples/containernet_example.py
```

The example starts two Docker containers `d1` and `d2` on two switches, pings between them and opens the CLI.

The commands in this README use the path `venv/bin/...` from the `containernet` directory. In another directory, give the path to the venv from there, or the full path, for example `~/containernet/venv/bin/python3`.

`sudo` also drops most other variables of your environment. If the command needs one of them, give it with `env`. For example, for `DOCKER_HOST`:

```bash
sudo env DOCKER_HOST="$DOCKER_HOST" venv/bin/python3 examples/containernet_example.py
```

Do not use `sudo -E` to keep your variables. The `sudo` of Ubuntu 26.04 and later (sudo-rs) ignores `-E`.

### The CLI and the mn command

After the network starts, the Mininet CLI shows the prompt `containernet>`. If a command starts with the name of a node, it runs in that node. For example:

- `containernet> d1 ip address` shows the addresses of container `d1`.
- `containernet> d1 ping -c4 d2` pings from `d1` to `d2`.
- `containernet> pingall` pings between all hosts.
- `containernet> help` lists the commands of the CLI.

`containernet> exit` ends the CLI. The script then stops the network.

From another shell, the helper script `util/m` of the clone runs a command in a node of a running lab. For example, `util/m d1 hostname` runs `hostname` in the container `d1`. A lab without a terminal takes its commands with `mn --cmd`, see [Run a lab in the background](#run-a-lab-in-the-background).

The `mn` command starts a standard topology without a script, for example:

```bash
sudo venv/bin/mn --test pingall
```

`sudo venv/bin/mn -h` lists the options of `mn`.

### Run a lab in the background

A lab can also run in the background, without a terminal. `mn --detach` starts it as a systemd unit and returns when the lab is up. `mn --cmd` then sends one line of the CLI to the lab, prints its output and ends with the exit code of the line:

```bash
sudo venv/bin/mn --lab ab --topo single,2 --detach
sudo venv/bin/mn --lab ab --cmd 'h1 ping -c1 h2'
sudo venv/bin/mn --lab ab --cmd state
sudo systemctl stop containernet-lab-ab
```

`--lab ab` gives the lab the id `ab`, see [Several labs on one machine](#several-labs-on-one-machine). `state` prints the state of the lab as JSON. Each line has a time limit of 60 seconds, `--timeout` sets another one. A topology script runs the same way, for example `sudo venv/bin/mn --lab ab --detach examples/containernet_example.py`. The log of the lab is in the journal: `sudo journalctl -u containernet-lab-ab`.

[doc/automation.md](doc/automation.md) describes the exit codes, the time limit, the stop, the cleanup after a crash and the security of a lab in the background.

### Run a client-server example

This example emulates a web server and a client that sends requests to it. It needs a Docker image for the server and one for the client.
First, change into the `examples/basic_webserver` directory. It holds the Python web server `app.py`, the two Dockerfiles and the topology script `demo.py`.

The `docker` commands use `sudo`, because the installation does not add your user to the `docker` group. If you added your user to the `docker` group (see [Linux post-installation steps for Docker Engine](https://docs.docker.com/engine/install/linux-postinstall/)), you can omit `sudo` in the `docker` commands.

To build the server image, run:

```bash
sudo docker build -f Dockerfile.server -t test_server:latest .
```

The client sends a request with `curl`. To build the client image, run:

```bash
sudo docker build -f Dockerfile.client -t test_client:latest .
```

Then start the topology script `demo.py`. The venv is two directories up, in the `containernet` directory:

```bash
sudo ../../venv/bin/python3 demo.py
```

If the example works, it shows this output:

```txt
Execute: client.cmd("time curl 10.0.0.251")
Hello world.
```

The script then opens the CLI. Type `exit` to stop the network.

### Write a topology script

A topology script creates a `Containernet` object, adds nodes and links, starts the network and stops it at the end. This script connects two containers through one switch:

```python
from mininet.net import Containernet
from mininet.node import Controller
from mininet.cli import CLI
from mininet.log import setLogLevel

setLogLevel('info')
net = Containernet(controller=Controller)
net.addController('c0')
d1 = net.addDocker('d1', ip='10.0.0.251', dimage="containernet_example:debian13")
d2 = net.addDocker('d2', ip='10.0.0.252', dimage="containernet_example:debian13")
s1 = net.addSwitch('s1')
net.addLink(d1, s1)
net.addLink(d2, s1)
net.start()
CLI(net)
net.stop()
```

You can also add hosts with resource limits or with mounted volumes:

```python
from mininet.node import Docker
# ...

d1 = net.addDocker('d1', ip='10.0.0.251', dimage="containernet_example:debian13")
d2 = net.addDocker('d2', ip='10.0.0.252', dimage="containernet_example:debian13", cpu_period=50000, cpu_quota=25000)
d3 = net.addHost('d3', ip='11.0.0.253', cls=Docker, dimage="containernet_example:debian13", cpu_shares=20)
d4 = net.addDocker('d4', dimage="containernet_example:debian13", volumes=["/:/mnt/vol1:rw"])

# ...
```

In this script:

- `d1` has no limits.
- `d2` can use 25,000 microseconds of CPU time in each period of 50,000 microseconds, so at most half of one CPU.
- `d3` shows the second way to add a Docker host: `addHost()` with `cls=Docker`. `cpu_shares=20` gives it a low CPU weight. The default weight of Docker is 1024, so `d3` gets less CPU time than the other containers when the CPU is busy.
- `d4` sees the root directory `/` of the machine at `/mnt/vol1`, with read and write access. The format is the same as for `docker run -v`. On Rocky Linux, SELinux denies `d4` most of these files, unless `d4` also gets `security_opt=['label=disable']`, see [doc/podman.md](doc/podman.md#selinux).

A link with `cls=TCLink` can limit the bandwidth and add delay, packet loss and jitter. This link has a delay of 100 ms and a bandwidth of 1 Mbit/s:

```python
from mininet.link import TCLink
# ...
net.addLink(s1, s2, cls=TCLink, delay='100ms', bw=1)
```

A lab takes the addresses of its hosts from `10.0.0.0/8` by default. If the network of the machine also uses addresses from `10.0.0.0/8`, the two can clash, for example on a cloud machine whose name server is `10.0.0.2`. The machine or the lab then sends packets for such an address to the wrong side, so name resolution or other connections fail while the lab runs. `ip route` shows the networks of the machine, and `resolvectl dns` or the file `/etc/resolv.conf` its name servers. Give the lab a range that the machine does not use: `Containernet(ipBase='198.18.0.0/24')` in a script, or `sudo venv/bin/mn --ipbase 198.18.0.0/24`. The range `198.18.0.0/15` is reserved for network tests. `ipBase` changes only the addresses that Containernet chooses. Change the addresses that a script gives with `ip=` too, for example `ip='198.18.0.251'`.

[examples/README.md](examples/README.md) describes the Mininet and Containernet examples, including `chvm.py` for integrated VMs and `vmnet.py` for external VM networks. The `examples/` directory also has `internetinabox.py`, `containernet_volume_example.py` and `dockerhosts.py`.

### Clean up a stopped lab

If a topology script stops before its end, for example after an error, parts of the lab can stay on the machine. To remove them, run this command in the `containernet` directory:

```bash
sudo venv/bin/mn -c
```

`mn -c` cleans up one lab at a time. A lab with an id (see [Several labs on one machine](#several-labs-on-one-machine)) stays, unless you name it:

| Command | Removes |
|---|---|
| `sudo venv/bin/mn -c` | The lab without an id. On a machine where no lab has an id, this is everything that `mn -c` can remove. |
| `sudo venv/bin/mn -c --lab ab` | The lab with the id `ab`. |
| `sudo venv/bin/mn -c --all` | Each lab: the lab without an id, then each lab with an id, then the directory `/var/log/mininet`. |

`mn -c` and `mn -c --lab` end with a line that names the ids of the labs that are left, for example `The labs with these ids are left: ab cd`. In a Python script, `cleanup()` of `mininet.clean` does the same work: `cleanup()` for the lab without an id, `cleanup( 'ab' )` for one lab and `cleanup( None )` for each lab.

If cleanup cannot inspect or remove a resource, it continues with the other resources and reports the failure. `mn -c` exits with status 1 and a detached lab's cleanup step fails. Python callers can catch `mininet.clean.CleanupError`. Its `left` attribute lists the named labs that were still visible. The list can be incomplete if discovery failed. Other labs deliberately left running do not make a single-lab cleanup fail.

For its lab, the cleanup removes these parts:

- Each marked workload cgroup and its processes, including the node shell, `util/m` sessions and detached daemons. Cleanup leaves unmarked cgroups in place.
- The shells and descendants of exempt nodes and older labs without workload cgroups. Cleanup follows the process tree for these shells.
- Integrated VM processes and their temporary files, including disposable disk overlays. Cleanup leaves the supplied images and externally managed VMs in place. If the Python script is still running, call `net.stop()` to release its disk locks and lab id.
- The log files of the lab in `/var/log/mininet`, and the directory when it is empty.
- The X11 tunnels of the lab and their cookie files in `/tmp`. The tunnels let a node open a graphical window, for example an `xterm`.
- The Open vSwitch bridges that Containernet created for the lab. Containernet marks each of its bridges with the key `external-ids:containernet`, and a bridge of a lab with an id also with `external-ids:containernet-lab=<id>`.
- The network interfaces of the lab. In the lab without an id, these are the interfaces of the links, named `<node>-eth<n>`, the interface pairs `cnxv<n>a` that `addExternal()` creates, and the Linux bridges of `LinuxBridge`, which carry the alias `containernet`. In a lab with an id, these are all interfaces in the device group of the lab, Linux bridges included. The device group is a number that Containernet gives each interface that a lab with an id creates.
- The iptables firewall rules of the `NAT` nodes of the lab, by their comment `mininet-nat:<node>`, and the iptables and ip6tables rules of its `LinuxBridge` switches, by their comment `mininet-lxbr:<node>`, see the table in [Several labs on one machine](#several-labs-on-one-machine).
- The containers with the label `com.containernet`, together with their anonymous volumes. A container of a lab with an id also has the label `com.containernet.lab=<id>`.

Run `mn -c` on the lab machine for full cleanup. Inside a host such as `h1`, the private `/sys` hides the cgroup hierarchy. There, cleanup keeps the calling shell alive and can miss daemons that have detached. Stop the lab or run cleanup from the lab machine to remove them.

In the lab without an id, two of these steps find their targets by name only, so they can also remove things that Containernet did not create:

- `mn -c` deletes each interface of the machine (in the root network namespace) in the default device group whose name has the form `<text>-eth<n>`, no matter which program created it.
- `mn -c` kills each shell of the form `bash --norc -is mininet:<name>` whose name does not start with a lab id and a dot. This includes the shells of a plain Mininet on the same machine.

`mn -c` restores `net.ipv4.ip_forward` when it removes the last `NAT` of the machine, see [Changed behavior](#changed-behavior). It does not restore this setting and `net.ipv6.conf.all.forwarding` after a `LinuxRouter` in the root namespace that did not stop. A normal stop with `net.stop()` restores both.

Versions before 4 did not mark their Open vSwitch bridges, so `mn -c` keeps them. To remove a bridge that such a version left, run `sudo ovs-vsctl del-br <bridge>`.

### Several labs on one machine

Several labs can run on one machine at the same time, also with the same node names such as `h1`, `s1` and `c0`. Give each lab an id: two characters of `a-z` and `0-9`, for example `ab`, `x9` or `01`. The id `io` remains reserved for compatibility with earlier versions.

Start two labs with the same topology, each in its own shell:

```bash
sudo venv/bin/mn --lab ab --topo single,2
sudo venv/bin/mn --lab cd --topo single,2
```

Both labs ping, and the stop of one lab leaves the other alone. If the lab `ab` does not stop cleanly, this command removes what is left of it and keeps the lab `cd`:

```bash
sudo venv/bin/mn -c --lab ab
```

In a script, give the id to `Containernet` or `Mininet`:

```python
net = Containernet( controller=Controller, lab='ab' )
```

`addHost()`, `addDocker()`, `addSwitch()` and `addController()` give the network's id to each node, even when a custom factory omits `lab=` in the constructor. A conflicting `lab=` raises `ValueError`. This also applies to an unnamed network, whose id is `''`.

To create a controller in the network's subtree, use `net.addController( 'c0', controller=Controller )`. You can also pass an existing controller with the same lab id. It keeps its original cgroup and stops with the network. If its id differs, the network rejects it and the caller remains responsible for stopping it.

Inside the lab, nothing changes: the CLI and the script use the names `h1` and `s1`, and a node has its own name as host name and `h1-eth0` as the name of its interface. Outside the lab, on the machine, the node `h1` of the lab `ab` is `ab.h1`:

| Object | Without an id | Lab `ab` |
|---|---|---|
| Node name in the script and in the CLI | `h1`, `s1` | the same |
| Host name and interfaces inside a node | `h1`, `h1-eth0` | the same |
| Container of a Docker host | `mn.d1` | `mn.ab.d1` |
| Shell of a node in `ps` | `mininet:h1` | `mininet:ab.h1` |
| End of the cgroup path of a plain host | `cn-default-<token>/h1` | `cn-ab-<token>/h1` |
| Bridge of a switch, Open vSwitch and `LinuxBridge` | `s1` | `ab.s1` |
| Interface in the root network namespace: switch port, `NAT`, other node without a namespace | `s1-eth1`, `nat0-eth0` | `ab.s1-eth1`, `ab.nat0-eth0` |
| Temporary interface pair of a link | `cnxvl<n>a` | `ab.cnxvl<n>a` |
| Interface pair of `addExternal()` | `cnxv<n>a` | `ab.cnxv<n>a` |
| Log of a controller | `/var/log/mininet/c0.log` | `/var/log/mininet/ab.c0.log` |
| Port of the default controller | 6653 | 17024, see below |
| Comment of the firewall rules of a `NAT` | `mininet-nat:nat0` | `mininet-nat:ab.nat0` |
| Comment of the firewall rules of a `LinuxBridge` | `mininet-lxbr:s1` | `mininet-lxbr:ab.s1` |
| Cookie file of an `xterm` | `/tmp/mn-xauth-<random>` | `/tmp/ab.mn-xauth-<random>` |
| systemd unit of a lab in the background | `containernet-lab` | `containernet-lab-ab` |
| Socket of the CLI of a lab in the background | `/run/containernet/lab.sock` | `/run/containernet/lab-ab.sock` |

So in another shell, `util/m ab.h1 ping -c1 10.0.0.2` runs `ping` in the host `h1` of the lab `ab`, and `sudo docker exec -it mn.ab.d1 bash` opens a shell in the Docker host `d1` of the lab `ab`. `util/m h1` finds the host `h1` of the lab without an id.

A script that names an interface in the root network namespace uses the name with the id in a lab with an id: `s1.intf( 'ab.s1-eth1' )`, not `s1.intf( 's1-eth1' )`, and `ab.nat0-eth0` for the outside of a `NAT`. Names inside a node, such as `h1-eth0`, stay. An interface name that a script gives with `intfName1=` is used as written. [Interface names](#interface-names) has the limits of the length.

The default controller of a lab with an id listens on its own port: 16653 plus the id read as a number in base 36, so 16653 to 17948. The lab `ab` uses 17024. A `port=` of the controller wins. `RemoteController` keeps its usual ports 6653 and 6633, because its controller runs outside the lab. `mn` asks each switch to listen for `ovs-ofctl` on a port from 6654 on only in the lab without an id. In a lab with an id, it does so only with `--listenport`.

A lab with an id holds its id while its process runs. A second start of the same id, by `mn` or by a script, stops before it creates anything, with the message `a lab with the id ab runs already`. The id is free again when the process of the first lab ends, also after a crash or a kill. `mn -c --lab ab` does not free it while that process still runs. A second `mn` without `--lab` also stops while the first runs, with the message `a lab without an id runs already. Give this lab an id with --lab`. After an error or Ctrl-C, `mn` removes only its own lab. An `mn` that stops before it holds its id, for example at an error in its options or at an id in use, removes nothing. `mn -c` removes only the lab without an id, see [Clean up a stopped lab](#clean-up-a-stopped-lab).

Each object of a lab with an id carries the id as a mark: a label on a container, a key on an Open vSwitch bridge, a device group on an interface. The cleanup goes by these marks, not by the names. The playbook tells NetworkManager to leave each interface whose name has a dot in the third place, `interface-name:??.*`, alone. That covers each interface of a lab with an id. On a machine that ran an older playbook, run the playbook again.

[Known limits](#known-limits) lists the rules for several labs on one machine.

## What is new in version 4

Version 4 can boot integrated VMs and attach the networks of external VMs to the same lab. The [VM guide](doc/vm-integration.md) compares the two and shows how to use them together. [Breaking changes](#breaking-changes) lists what a script for version 3 must change.

### Native VM nodes

An integrated VM is a native lab node. It requires KVM on the lab machine.
Use `net.addVM('vm1', image='/path/to/guest.qcow2', ip='10.0.0.10/24')`
and connect it with `net.addLink()` before `net.start()`. A VM defaults
to Cloud Hypervisor, two vCPUs, 1 GiB RAM and a disposable disk overlay.
Keep the base image in place and unchanged while overlays use it.
For an independent disposable clone, set `reflink=True` on a filesystem
that supports reflinks and holds both the image and the VM directory.
Use `backend='qemu'` to run QEMU and add `gui=True` for a private
[VNC console](doc/vm-integration.md#graphical-console).
Managed Linux guests need cloud-init and qemu-guest-agent in the image.
Prepared [Windows guests](doc/vm-integration.md#windows-guest-commands)
use the QEMU Guest Agent on COM1 and need `cnet-timeout.exe` for guest commands.
Use `console vm1` for [serial access](doc/vm-integration.md#interactive-consoles)
or `vnc vm1` for a graphical QEMU guest. The agent supports
[file transfers](doc/vm-integration.md#guest-commands-and-files) with
`vm.copyTo()` and `vm.copyFrom()`, [interface discovery and live IP
changes](doc/vm-integration.md#networking-and-access). Try the
[example](examples/chvm.py) with a [prepared image](doc/vm-integration.md#prepare-a-disk).

For [Linux microVMs](doc/vm-integration.md#linux-microvms),
`net.addMicroVM()` boots a kernel directly on Cloud Hypervisor with
one vCPU and 256 MiB by default. Supply a prepared disk and its kernel,
or add `-e microvm=true` to the playbook and convert a local Docker
filesystem to an ext4 disk. Each guest writes to its own temporary overlay.
With a prepared disk, pass `seed=True` for NoCloud or supply a
[read-only seed disk](doc/vm-integration.md#seed-disks-for-direct-boot).

### Devices of the machine and VMs on a lab switch

`net.addExternal( name, switch )` of the class `Containernet` connects a lab switch to a network device that already exists on the machine. The device can be a plain network interface, a Linux bridge, the bridge of a libvirt network or a Docker network with the driver `bridge`. The switch must be an `OVSSwitch`. The method returns the new port of the switch.

```python
net.addExternal( 'virbr5', s1 )
```

If you call it after `net.start()`, it also adds the port to the running switch. The method refuses a plain interface that has an IPv4 address. This protects the network connection of the machine: you cannot attach it to a lab by mistake. To detach an external device at run time and allow re-attaching it later, call `net.removeExternal( name )` or `switch.detach( port )`.

The example [examples/vmnet.py](examples/vmnet.py) attaches lab network cards, tap devices and bridges, and it can serve DHCP and DNS to them. The [external VM guide](doc/vm-integration.md#externally-managed-vms) covers running Containernet inside a VM or on the hypervisor host.

### Docker Compose networks in a lab

A Docker Compose project can join a lab without changes to its own files. A small override file gives the network of the project a fixed subnet and a fixed bridge name. Then `addExternal()` attaches a lab switch to that bridge. The directory `examples/compose_network/` holds a full example. [doc/compose-networks.md](doc/compose-networks.md) has the steps.

### A fake internet in a box

`examples/internetinabox.py` shows most of the new features in one lab. It emulates a small internet with 36 routers. 34 of these routers form five autonomous systems, the networks of separate providers that exchange routes with BGP. The other two are home routers with only static routes. 34 routers run FRR (a routing program) from a Docker image without a container: each is a plain host with `privatePids=True` whose root is the unpacked image. Such a host starts about twice as fast as a container and needs about the same memory. The first home router is OpenWrt, the system of many real home routers, in a [microVM](doc/internetinabox.md#the-openwrt-home) with one vCPU and 80 MiB of RAM. It boots its own kernel on Cloud Hypervisor. It serves DHCP, DNS and its web interface to its home and gets its IPv6 prefix by DHCPv6 prefix delegation. The second home router is a `LinuxRouter` of the library, and its home is behind the carrier-grade NAT of its provider. The routers connect three libvirt networks with VMs and a Compose project, with IPv4 and IPv6. Each home network has a home PC, a Docker host on the bridge of the libvirt network next to the VMs there. It gets its addresses by DHCP and SLAAC as a VM does. Long lines between cities have a delay and the lines of the homes a speed limit, set by `TCLink`. A rented server of the hosting provider runs systemd as its main process, with a size that changes at run time and a web server port on the loopback of the machine. The exit to the real internet carries IPv4 only. NAT64 translates the IPv6 packets of the lab into IPv4 packets, so the lab can reach the outside over IPv6 too. The example needs x86-64 with KVM, Docker Compose, and libvirt for the option `--libvirt`, which makes the libvirt networks for the VMs. Without the option, plain Linux bridges take the place of the libvirt networks, and the lab needs no libvirt. The option `--sealed` makes the lab a closed network: no node reaches the real internet or the host. [doc/internetinabox.md](doc/internetinabox.md) is the guide.

```bash
sudo venv/bin/python3 examples/internetinabox.py --libvirt
```

Enable nested KVM if you run the example in a VM. On first start the example adds QEMU Guest Agent to the OpenWrt container image, converts it to ext4 with [`util/prepare-microvm`](util/prepare-microvm) and caches the disk and matching kernel. Try `homegw cat /etc/openwrt_release` at the CLI or use `console homegw` for the serial console. Press Ctrl-] to detach. The guide has the size of the machine in [Preconditions](doc/internetinabox.md#preconditions) and the closed network in [The sealed mode](doc/internetinabox.md#the-sealed-mode).

#### A trace and two failover tests

This trace goes from the home PC behind OpenWrt to a rented server of the hosting provider, across four autonomous systems. The images have no `traceroute`, so the trace is `ping` with a growing TTL. The names come from the DNS of the lab. The round trip of 71 ms comes from the delays of the long lines.

```
$ sudo env PATH="$PATH" python3 examples/internetinabox.py
...
*** Starting FRR in 34 routers
...
*** Starting CLI:
containernet> homepc for t in $(seq 1 24); do r=$(ping -4 -c 1 -W 2 -t $t vps1.bigcloud.example | grep -m 1 -E '^From|bytes from'); echo "$t $r"; case $r in *bytes*) break;; esac; done
1 From OpenWrt.home1.cust.homeisp.example (192.168.148.1) icmp_seq=1 Time to live exceeded
2 From edge1.homeisp.example (198.18.65.1) icmp_seq=1 Time to live exceeded
3 From agg1.homeisp.example (198.18.65.6) icmp_seq=1 Time to live exceeded
4 From core1.homeisp.example (198.18.65.26) icmp_seq=1 Time to live exceeded
5 From border.homeisp.example (198.18.65.38) icmp_seq=1 Time to live exceeded
6 From edge1.westcarrier.example (198.18.81.1) icmp_seq=1 Time to live exceeded
7 From core1.westcarrier.example (198.18.81.6) icmp_seq=1 Time to live exceeded
8 From core4.westcarrier.example (198.18.81.25) icmp_seq=1 Time to live exceeded
9 From peer.westcarrier.example (198.18.81.29) icmp_seq=1 Time to live exceeded
10 From peer.eastcarrier.example (198.18.81.38) icmp_seq=1 Time to live exceeded
11 From core2.eastcarrier.example (198.18.97.6) icmp_seq=1 Time to live exceeded
12 From core3.eastcarrier.example (198.18.97.14) icmp_seq=1 Time to live exceeded
13 From edge1.eastcarrier.example (198.18.97.25) icmp_seq=1 Time to live exceeded
14 From border.bigcloud.example (198.18.97.34) icmp_seq=1 Time to live exceeded
15 From core1.bigcloud.example (240.0.1.2) icmp_seq=1 Time to live exceeded
16 From gw-servers.bigcloud.example (240.0.1.13) icmp_seq=1 Time to live exceeded
17 64 bytes from vps1.bigcloud.example (203.0.113.10): icmp_seq=1 ttl=48 time=71.0 ms
```

Then two failover tests cut a link on purpose, while the home PC pings the server every 50 ms. First a long line inside Tier-1 network A is cut, and IS-IS moves the traffic to the other line. Then the peering link between the two Tier-1 networks is cut, and BGP picks the path through AS 64500. That path has 18 routers, and the round trip grows from 71 to 81 ms.

```
containernet> homepc ping -4 -n -D -i 0.05 vps1.bigcloud.example > /tmp/p1.log 2>&1 &
...
containernet> link t1acore4 t1acore1 down
...
containernet> link t1apeer t1bpeer down
containernet> t1aedge vtysh -c 'show bgp ipv4 unicast 203.0.113.0/24'
BGP routing table entry for 203.0.113.0/24, version 180
Paths: (2 available, best #1, table default)
...
  64500 64499 64498
    198.18.80.3 (metric 40) from 198.18.80.8 (198.18.80.3)
      Origin IGP, localpref 100, valid, internal, multipath, best (Neighbor IP)
...
containernet> homepc tail -n 4 /tmp/p1.log
--- vps1.bigcloud.example ping statistics ---
1022 packets transmitted, 1013 received, +7 errors, 0.880626% packet loss, time 51731ms
rtt min/avg/max/mdev = 70.410/74.003/106.050/4.983 ms, pipe 3
```

This command finds the gaps of more than 0.15 seconds between replies in the ping log. The timestamps come from `ping -D`, with one probe every 50 ms:

```
containernet> homepc awk '/bytes from/ { t = substr($1, 2, length($1) - 2); match($0, /icmp_seq=[0-9]+/); s = substr($0, RSTART + 9, RLENGTH - 9); if (pt && t - pt > 0.15) printf "no reply for %.2f s: after icmp_seq %d at %.3f, next icmp_seq %d at %.3f\n", t - pt, ps, pt, s, t; pt = t; ps = s }' /tmp/p1.log
```

```
no reply for 0.15 s: after icmp_seq 100 at 1797110800.812, next icmp_seq 103 at 1797110800.965
no reply for 0.36 s: after icmp_seq 464 at 1797110819.243, next icmp_seq 471 at 1797110819.606
```

The first gap is the cut inside Tier-1 network A, the second the cut of the peering link. Both ends saw the link go down, so no timer had to expire. 5 of the 6 lost probes in the second gap died in a short routing loop while BGP converged. The 7 "errors" are ICMP errors from the routers. Both links came back up during the same ping, with no gap over 0.15 seconds.

### Podman as a second engine

The playbook option `-e containernet_engine=podman` installs Podman instead of Docker. The Python code still talks to the Docker API, and Podman offers the same API on its socket. Podman support is best effort. Docker stays the default. [doc/podman.md](doc/podman.md) has the details.

### Lab images without network tools

Containernet runs `ip`, `tc` and `ethtool` for a Docker host from the machine, inside the network namespace of the container. So the image of a Docker host needs no `ip` and no `ifconfig`. A plain image such as `debian:13` works as a lab host.

By default, the image needs `bash` and `stty`. With `shell='sh'`, a Docker host uses a POSIX shell in place of `bash`, for example dash or the ash of BusyBox. Then the image needs neither `bash` nor `stty`. So plain images such as `alpine` and `busybox` work too, and so does an OpenWrt image:

```python
r1 = net.addDocker( 'r1', dimage='openwrt/rootfs:x86-64-25.12.6', shell='sh' )
```

The shell runs the commands of `cmd()`, `cmdDetached()` and `popen( ..., shell=True )`. The `xterm` of the CLI and `util/m` start it too. Without `dcmd`, it is also the main process of the container. Some limits stay:

- A command runs in the shell of the node. A command in bash syntax, for example with `[[` or `source`, fails in a POSIX shell.
- `waitListening()` uses the machine's Bash in the container's network namespace when the container uses another shell or the call sets a timeout. In these cases the machine resolves the server name.
- BusyBox ash prints an empty line and a new prompt when a command in the background ends while the shell waits for input. Containernet leaves this out of the output of the next command. A `monitor()` of the host between two commands can still return the empty line. When such a command ends while ash prints its prompt, the prompt can get lost, see [Known limits](#known-limits).

### The shell of a Docker host

Containernet keeps a control shell in each node. For a Docker host, version 3 ran one `docker exec` program on the machine for each container, and this program held the shell for the life of the host. Version 4 holds the shell on a connection of its own to the socket of the engine, so no such program stays on the machine.

- A Docker host uses less memory on the machine. In a measurement on Ubuntu 26.04, a Docker host with an FRR router used about 10 MB less, 37.7 MB in place of 47.8 MB.
- `cmd()`, `sendCmd()` and the CLI work as before. A host whose shell ends leaves `Mininet.monitor()`.
- When the shell of a Docker host ends, for example after `exit`, the command that ended it returns, and the next command starts a new shell. In version 3, the command that ended the shell never returned.
- The same code serves Docker and Podman, because Podman offers the same API on its socket.
- The engine must run on the machine, and the client must reach it on its local socket (`unix://`). `DOCKER_HOST` with a unix socket works. With an engine on another machine (`tcp://` or `ssh://`), the start of the shell stops with an error. Version 3 also needed a local engine, because Containernet enters the namespaces of each container by its process ID.

### LinuxRouter for IPv4 and IPv6

`LinuxRouter` of `mininet.nodelib` is a node that forwards IPv4 and IPv6 packets between its links. When it stops, it restores the forwarding settings of the machine. It turns off the duplicate check of Linux for the IPv6 addresses of its links, because it cannot forward IPv6 before its link-local addresses are ready. `examples/linuxrouter.py` uses it.

### New options of addDocker()

A container publishes no port on the machine by default. Before version 4, Docker published each exposed port of a container on all addresses of the machine. To get this behavior back, give `publish_all_ports=True` to `addDocker()`. To publish one port, give `port_bindings`. For example, `port_bindings={80: 8080}` makes port 80 of the container available on port 8080 of the machine.

`extra_hosts` adds names to the file `/etc/hosts` of a container. It also works with `network_mode='none'`. An example is `extra_hosts={'server.lab': '10.0.0.2'}`.

Some options help to run a container with systemd as its main process (PID 1):

- `cgroupns='private'` or `cgroupns='host'` sets the cgroup namespace of a container. Without it, the container gets the default of the engine.
- `security_opt` gives a list of security options to the engine, as `docker run --security-opt` does. An example is `security_opt=['apparmor=unconfined']` on a machine with AppArmor. Without it, the container gets the default of the engine.
- `stop_signal` sets the signal that stops the main process of a container, for example `stop_signal='SIGRTMIN+3'` for systemd. `stop_timeout` gives the main process that many seconds after the signal. After that time, the engine kills it. Without `stop_timeout`, the stop of the lab kills each container at once, with no time for a clean shutdown.

`cgroup_parent` sets the parent cgroup of a container. Without it, the container uses the parent cgroup that Docker uses by default.

`shell` names the shell of the node in the container. The default is `bash`. `shell='sh'` uses a POSIX shell, for an image without `bash`. The section [Lab images without network tools](#lab-images-without-network-tools) has the details.

By default, each container also gets an interface `eth0` on a Docker network, in addition to its lab links. `Containernet( dockerNetMode='none' )` gives `network_mode='none'` to each Docker host that sets no `network_mode` itself, also to one of a topology or of `addHost( ..., cls=Docker )`. Then the lab links are the only network of these containers. A `network_mode` that a host sets itself takes priority.

### Detached commands

Containernet keeps a control shell in each node. The `cmd()` method of a node sends commands to this shell and waits for their output.

`d1.cmdDetached( '<command>' )` runs a command in the container through the engine, without the control shell, and returns at once. Use it to start a service. The service keeps running when the script exits without `net.stop()`. The output of the command is not kept, so redirect it to a file.

`d1.pexec( '<command>', timeout=... )` and `d1.popen( '<command>' )` run `docker exec` without allocating a pty by default (`tty=False`), keeping `stdout` and `stderr` separate and avoiding `SIGHUP` on backgrounded commands when the call returns. Pass `tty=True` when a command requires a pty. On a Docker host, `timeout=` kills the `docker exec` client process.

`cleanup()` of a node closes its control shell and its terminal (pty). A Docker host has no such terminal on the machine: `cleanup()` closes only its connection to the engine, and the shell stays in the container with the commands that it started. The container or the switch keeps running. A later `cmd()` of a Docker host starts a new control shell.

This script starts a service and exits. The lab keeps running until `mn -c` removes it:

```python
from mininet.net import Containernet
from mininet.node import OVSBridge

net = Containernet(controller=None, switch=OVSBridge)
d1 = net.addDocker('d1', ip='10.0.0.251', dimage="containernet_example:debian13")
s1 = net.addSwitch('s1')
net.addLink(d1, s1)
net.start()
d1.cmdDetached('dnsmasq --keep-in-foreground --port=5353 > /var/log/dnsmasq.log 2>&1')
for node in net.hosts + net.switches:
    node.cleanup()
# The script ends without net.stop()
```

### Labs for scripts and AI agents

`mn --detach` starts `mn` or a topology script as the systemd unit `containernet-lab-<id>` and returns when the lab is up. `mn --cmd '<line>'` runs one line of the CLI in the lab, prints its output and ends with the exit code of the line, also of a command in a node. The CLI command `state` prints the state of the lab as JSON. Each line has a time limit from the moment it runs. A call waits without a limit while another line runs. systemd keeps the log of the lab and runs the cleanup when the lab process ends without its stop. `mn --mcp` serves the same actions as MCP tools over stdin and stdout. [doc/automation.md](doc/automation.md) has the details.

### Workload cgroups and CPU limits

A cgroup is a set of processes the kernel can account for and stop together. Each plain host, custom host derived from `Node`, local router, local controller and integrated VM gets one. A node joins its cgroup before starting its shell. The same group covers commands from the CLI, `popen()`, `pexec()`, `util/m` and terminals, including daemons that start a new session. Removing a node or calling `net.stop()` ends these processes even without `privatePids=True`. For a standalone node such as `Host( 'h1' )`, call `h1.stop()` when done.

On the supported systems a foreground lab asks systemd for a delegated scope automatically. A detached lab uses its service. On a shared machine, an administrator can [assign each named lab its own CPU set](doc/automation.md#run-a-lab-in-a-specific-slice). A lab cannot fall back to the machine root if delegation fails.

On a dedicated machine without systemd, you can run an installed venv script or the foreground CLI as root at the root of an unmanaged cgroup v2 hierarchy. Containernet creates only its own subtree. It leaves the machine's controllers unchanged, so the administrator must already have enabled any requested CPU or cpuset controller. See [Without systemd](doc/automation.md#without-systemd) for socket commands. Nested Docker still needs a writable private cgroup namespace.

When `net.stop()` closes several ordinary hosts, their remaining services receive `SIGTERM` and share a one-second grace period. Containernet then kills any processes still in those groups. Integrated VMs keep their own guest shutdown sequence.

`node.cgroupPath` gives the absolute directory on the lab machine. `node.cpuStat()` reads `cpu.stat` and returns a dictionary of integer counters. The counter `usage_usec` measures CPU time in microseconds across the group. Subtract two readings to measure an interval. These counters cannot account for all kernel work on forwarded packets.

```python
from mininet.net import Mininet

net = Mininet( controller=None )
try:
    h1 = net.addHost( 'h1', cpu=0.25, period_us=100000 )
    net.start()
    print( h1.cgroupPath )
    before = h1.cpuStat()[ 'usage_usec' ]
    h1.cmd( 'ip link show' )
    print( h1.cpuStat()[ 'usage_usec' ] - before )
    h1.setCPUs( [ 0 ] )
    h1.setCPUFrac( -1 )
finally:
    net.stop()
```

- By default a host has no quota or pinning. `cpu=0.25` or `setCPUFrac( 0.25 )` allows a quarter of the machine's total CPU time. On a four-CPU machine that is one CPU's worth of time. `setCPUFrac( -1 )` removes the quota and keeps the pinning.
- The kernel takes a `period_us` between 1,000 and 1,000,000 microseconds and a quota of at least 1,000 microseconds. For small fractions Containernet lengthens a valid period to reach this quota.
- `cores=0`, `cores=[ 0, 1 ]` and `cores='0-1'` select allowed CPUs, as does `setCPUs()` at run time. Memory placement defaults to the group's effective NUMA nodes. Use `setCPUs( 1, mems=0 )` to request a particular memory node.
- `autoPinCpus=True` or `mn --pin` rotates through the CPUs available to the workload. Hosts with explicit placement and hosts without a workload group take no turn. The quota still uses the machine's total CPU count.
- Only requested controls are enabled. Enabling a controller makes its files visible to siblings in the lab. Each sibling keeps its own settings. A missing controller, an invalid limit or a failed placement raises an error.
- `CPULimitedHost` and `mn --host cfs,cpu=.25` still work. The scheduler must be `cfs`.
- `net.runCpuLimitTest( cpu=.25 )` needs a finite quota on every host. It runs on locally managed hosts, including hosts with private PIDs. It excludes integrated VMs because the group measures the hypervisor and its helpers while commands run inside the guest. Results give percentages of total machine CPU time, grouped by host, including other work in that host's group.

Docker and Podman manage their containers' own cgroups and limits. Switches, bridges, `NAT` and `RemoteController` also have no Containernet workload group. For these nodes `cgroupPath` is `None`. External VMs and Compose networks stay under their existing managers.

**Migration.** Stop running labs and their `util/m` sessions before upgrading. The new cleanup code cannot identify processes in the old flat CPU groups by ownership marks.

Replace paths such as `/sys/fs/cgroup/h1` and `/sys/fs/cgroup/ab.h1` with `h1.cgroupPath`. Each lab gets a fresh token in its path. Read it from the live node, for example with `py h1.cgroupPath` in the CLI. Use `py h1.cpuStat()` to read the counters directly. A script launching commands can use `h1.popen()` or `util/m ab.h1`. For direct use of `mnexec -g`, give the path relative to `/sys/fs/cgroup` before any namespace options.

### Hosts with their own processes, host name and IPC

A host of Mininet has its own network and its own mounts, but it shares the process list, the host name and the IPC objects of the machine. `privatePids=True` gives a host its own PID, UTS and IPC namespaces:

```python
r1 = net.addHost( 'r1', privatePids=True )
```

- `ps` in the host shows only the processes of the host. Its shell is process 1, and the host gets its own `/proc`.
- `hostname` in the host prints `r1`, the name of the node. The host name of the machine does not change.
- System V IPC objects (`ipcs`) and POSIX message queues of the host are its own. The host gets its own `/dev/mqueue`, if the machine has that directory.
- `cmd()`, `popen()`, `pexec()` and an `xterm` of the CLI run inside the namespaces. `host.pid` is the number of the shell on the machine. `host.lastPid` and `$!` are numbers inside the host: use them with commands in the host, for example `host.cmd( 'kill', host.lastPid )`. The `pid` of a `Popen` object from `popen()` belongs to the waiting `mnexec` helper, which forwards signals to the command.
- Use the returned object's `kill()` method to stop a command. It and a `pexec()` timeout kill the command's process group, including the helper, even if the command changed credentials. A daemon that starts a separate session can outlive that group. Stopping the host also stops its daemons.
- Process 1 of a PID namespace gets a signal from inside the host only if it has a handler for it, so `kill 1` in the host does nothing.
- `CPULimitedHost` takes the option too. A Docker host has its own PID and UTS namespaces, and its own IPC namespace unless `ipc_mode` of `addDocker()` shares one, so it ignores the option.

When to use it instead of a Docker host:

- The host needs no image and no engine. It runs the programs that are installed on the machine, so there is nothing to build or pull, and a lab of `Mininet` without Docker or Podman can use it.
- The files of the machine are there. Scripts, configuration files, capture files and tools such as `tcpdump` or `strace` work in the host without a volume or a copy. `privateDirs` gives the host its own version of single directories, for example of `/var/run`.
- `ps`, `pkill` and `killall` in the host see and signal only the processes of that host. So a `pkill` in one host does not stop the same service in another host.
- Programs that print or log the host name show the name of the node.
- Programs that use System V shared memory, semaphores or POSIX message queues do not collide between hosts.
- It suits labs with many nodes: such a host starts about twice as fast as a Docker host and needs about the same memory. [doc/internetinabox.md](doc/internetinabox.md) has the figures of a lab with 35 such routers.
- A plain host can also run programs from an image. `InetboxRouter` in `examples/internetinabox.py` unpacks the image once and each router uses it as its root.

A Docker host is the better choice when a node needs its own distribution, its own packages or its own file system, when the software ships as an image, when a node needs a memory limit (`mem_limit`, `memswap_limit`) or another option of the engine, or when systemd must be the main process.

### A cleanup that keeps other bridges and containers

`mn -c` removes only the Open vSwitch bridges and the containers that carry the mark of Containernet. Other Open vSwitch bridges, the bridges of a hypervisor such as libvirt, and the containers of other programs stay. In the lab without an id, interfaces and node shells are still found by their names, see [Clean up a stopped lab](#clean-up-a-stopped-lab). The `NAT` node adds and removes only its own firewall rules, so the rules of Docker and libvirt stay. [Changed behavior](#changed-behavior) lists the details.

### Labs side by side

A lab with an id, `mn --lab ab` or `Containernet( lab='ab' )`, puts the id into each name that the machine sees, and it marks each of its objects with the id. So several labs run on one machine at the same time, also with the same node names, and `mn -c --lab ab` removes one lab and keeps the others. [Several labs on one machine](#several-labs-on-one-machine) has the details.

### Interface names

`addLink()` names the interfaces of a link `<node>-eth<n>`, for example `h1-eth0`. `<n>` is the port number. Linux allows at most 15 characters in an interface name. If `<node>-eth<n>` is longer, Containernet shortens the node part to the first 4 characters of the node name plus a tag of 4 hex digits: `<first 4 characters><tag>-eth<n>`. For example, the node `mail-server` gets `mailab9f-eth0`. Containernet computes the tag from the CRC-32 checksum of the node name. Each node in the program gets a different tag, and a node gets the same tag on each run. From port 1000 on, the name keeps only 3 characters of the node name. A name that fits stays as it is.

In a script, `link.intf1.name` and `link.intf2.name` give the interface names of a link. `host.intf().name` gives the name of the first interface of a host. A link creates the end for a node with its own network namespace under a temporary name `cnxvl<n>a` or `cnxvl<n>b` in the root namespace, moves it into the node and renames it there. So a link never deletes or collides with an interface of the machine, also with a custom name such as `intfName1='eth0'`. `Link( fast=False )` is deprecated: it prints a warning, creates both ends in the root namespace with their final names and moves them into the nodes afterwards, as version 3 did. It fails with an error when the machine has an interface with the name of an end. Leave `fast` out.

A switch name can have at most 15 characters, because Linux creates a network device with the name of the switch. `addSwitch()` raises an exception for a longer name.

In a lab with an id, each interface in the root network namespace has the id and a dot in front: `ab.s1` for the bridge of a switch, `ab.s1-eth1` for a switch port, `ab.nat0-eth0` for the outside of a `NAT` and `ab.cnxvl0a` for a temporary name. Interfaces inside a node keep their names. The id and the dot take 3 of the 15 characters, so these limits hold in a lab with an id:

- A switch name has at most 12 characters. `addSwitch()` raises an exception for a longer name.
- A node in the root namespace, such as a switch or a `NAT`, keeps the form `ab.<node>-eth<n>` with a name of up to 7 characters for the ports 0 to 9, up to 6 for the ports 10 to 99 and up to 5 for the ports 100 to 999. A longer name gets the short form above, made from `ab.<node>`: `ab.` and the first character of the node name, then the tag, for example `ab.sab9f-eth1`. From port 1000 on, the name keeps only `ab.`. So each name still starts with the id.

A lab without an id keeps the limits above.

### Datapath ids

Each OpenFlow switch has a datapath id (dpid), a number that identifies it to the controller. If you give a switch no `dpid`, Containernet takes the id from the first number in the switch name. For example, `s1` gets 1 and `s23` gets `0x17` (23 in hex). If the name has no number, the id is the first 16 hex digits of the SHA-256 hash of the name. If another switch of the network already has the id, the new switch also gets the id from the hash. If the hash id is taken too, Containernet tries the hash of `<name>/1`, `<name>/2` and so on. For example, `sw-lan10` gets `0xa`, and a later `sw-dmz10` gets an id from its hash. The id is the same on each run of the same topology. `switch.dpid` gives the id in a script. A `dpid` that you give stays as it is, also when another switch has the same one.

### Current system tools

- Containernet runs on Python 3 only.
- `mnexec -g` places local processes in their [workload cgroups](#workload-cgroups-and-cpu-limits).
- Containernet sets links and addresses with the `ip` command of `iproute2`, not with `ifconfig`. The install has no `net-tools` and no `bridge-utils`. `intf.ifconfig( 'up' )` and `intf.ifconfig( 'down' )` still work, and they use `ip`.
- `Controller` runs `ovs-testcontroller`, the test controller of Open vSwitch.
- There is one install path: the playbook `ansible/install.yml`, then `pip install` in a venv.

### Tests in throwaway machines

`make testall` runs the whole test suite on one machine: the unit tests, the example tests and the checks. A check is a shell script that tests one user action, for example a command of this file. The tests change the machine, so run them only on a throwaway machine, for example a new VM that you delete after the tests. [Tests](#tests) has the commands.

## Guides

- The [VM guide](doc/vm-integration.md) covers integrated guests with `addVM()` and external networks with `addExternal()`.
- [doc/compose-networks.md](doc/compose-networks.md): connect the network of a Docker Compose project to a lab.
- [doc/internetinabox.md](doc/internetinabox.md): the fake internet example with FRR routers, IPv4 and IPv6.
- [doc/podman.md](doc/podman.md): use Podman instead of Docker.
- [doc/automation.md](doc/automation.md): run a lab in the background and drive it from a script or an AI agent with `mn --detach`, `mn --cmd` and the MCP server `mn --mcp`.
- [doc/design.md](doc/design.md): the main design decisions and their reasons.
- [Mininet and Containernet examples](examples/README.md) include `chvm.py`, `vmnet.py` and `internetinabox.py`.
- [checks/README.md](checks/README.md): how the checks run and how to add one.
- The [Mininet website](http://mininet.org/) has the documentation of Mininet. `pydoc mininet.net` shows the API.

## Breaking changes

Some scripts and commands for version 3 need changes for version 4. If you use a common removed choice or option of `mn`, `mn` stops with an error that names the replacement. An import of `UserSwitch`, `IVSSwitch`, `NOX`, `Ryu` or `TCULink` also fails with an error that names the replacement.

### Removed parts and their replacements

| Removed part | Replacement |
|---|---|
| `util/install.sh`, `util/colorfilters`, `INSTALL` | The playbook and the section [Installation](#installation) |
| `Vagrantfile`, `StandaloneVagrantfile`, `ansible/install_vagrant.yml`, `util/motd` | The playbook in a VM |
| `util/vm/`, `util/kbuild/`, `util/sch_htb-ofbuf/`, `util/build-ovs-packages.sh`, `util/unpep8` | None. They did not work on current systems. |
| `clear_crash.sh` | `mn -c` |
| `make doc`, `doc/doxygen.cfg`, `util/doxify.py` | `pydoc mininet.net` |
| `make man` | `make mn.1 mnexec.1`, or `make install-manpages` to build and install the man pages |
| `make install`, `make develop` and `util/sysctl_addon` | The playbook, then `pip install .` in a venv, see [Installation](#installation) |
| `.pylint`, `util/versioncheck.py`, the `pylint` step of `make codecheck` | `pyflakes3` and `pycodestyle` in `make codecheck`, `pyflakes3` in `make errcheck` |
| The OpenFlow reference code and its build in the playbook, `util/openflow-patches/`, `UserSwitch`, `TCULink`, `MininetWithControlNet`, the parameter `inNamespace` of `Mininet`, the choices `--switch user`, `--controller ref`, `--link tcu` and the option `--innamespace` of `mn`, `examples/controlnet.py` and `examples/scratchnetuser.py` | `OVSSwitch` and the test controller of Open vSwitch. `Controller` runs `ovs-testcontroller`. |
| `IVSSwitch`, `NOX`, `Ryu`, `util/nox-patches/` and the choices `--switch ivs`, `--controller nox`, `--controller ryu` of `mn` | `RemoteController` or `Controller( command=... )` for another controller |
| `--host rt`, `sched='rt'` of `CPULimitedHost`, the cgroup v1 code, `mnexec -r` | `--host cfs` and `sched='cfs'` |
| The terminal `gterm` in the CLI | `xterm` |
| `addExtSAP()` | A node in the root namespace with a link and an address: `Node( 'root', inNamespace=False )` |
| `addSAPNAT()`, `removeSAPNAT()` | `net.addNAT()`. `net.stop()` removes its rules. |
| `removeExtSAP()` | `net.removeExternal( name )` or `switch.detach( intf )` |
| The parameter `flush` of `NAT` | None. The `NAT` node adds and removes only its own rules. |
| `addCleanupCallback()` and `killprocs()` of `mininet.clean` | None. `mn -c` kills the node shells with their processes. |
| `NullCodec` and the `Pexpect` wrapper of `mininet.util` | `bytes.decode()`, `str.encode()` and `import pexpect` |
| `run()` and `oldQuietRun()` of `mininet.util` | `errRun()` and `quietRun()` |
| `OVS_KMOD`, `OF_KMOD`, `TUN`, `lsmod()`, `rmmod()`, `modprobe()` and `moduleDeps()` of `mininet.moduledeps` | None. The Python code loads no kernel module, and each supported system has Open vSwitch 2.17 or later. `pathCheck()` of `mininet.moduledeps` stays. |
| `OVSSwitch.attachInternalIntf()` | None. Each call of it failed. |
| `examples/tree1024.py` and its test | `examples/treeping64.py` |
| `examples/test/runner.py` and its option `-quick` | `pytest examples/test/` and the mark `slow` |
| The example images on CentOS 7, CentOS Stream 8 and Ubuntu 14.04 to 20.04, `Dockerfile.iperf` | `Dockerfile.debian13`, `Dockerfile.ubuntu2404` and `Dockerfile.alpine3` in `examples/example-containers/` |
| The image `ubuntu:trusty` in the examples and the tests | `containernet_example:debian13`, which the playbook builds |
| `examples/ray_distributed_learning/`, `examples/proxied_webserver/` and `examples/docker_cpuset.py` | None. `examples/basic_webserver/` shows a server and a client. |
| The packages `net-tools`, `bridge-utils` and `telnet` of the install | `ip`, `bridge` and `ss` of `iproute2`, and `/dev/tcp` of `bash` |
| `pytest` and `pexpect` as run-time dependencies of the package | The extra `test`: `pip install ".[test]"` |
| Faultynet: `mininet/fault_injectors.py`, `mininet/faultlogger.py`, `mininet/fault_controllers/`, `examples/faultinjector_examples/` and the parameters `faultFilepath` and `faultControllerStarter` of `Mininet` | None. |
| `Python3`, `BaseString`, `Encoding`, `decode()`, `encode()` and `checkRun()` of `mininet.util` | `True`, `str`, `'utf-8'`, `bytes.decode()`, `str.encode()` and `subprocess.check_call()` |
| `OVSSwitch.isOldOVS()` | None. Each supported system has Open vSwitch 2.17 or later. |
| `CPULimitedHost.checkRtGroupSched()` | None. `sched='rt'` raises an error. |
| `examples/miniedit.py` and `examples/consoles.py` | None. `mn -x` opens an xterm for each node. |
| The cluster edition: `mn --cluster`, `mn --placement`, `examples/cluster.py`, `clustercli.py`, `clusterdemo.py`, `clusterperf.py`, `clusterSanity.py` and `util/clustersetup.sh` | None. Containernet runs a lab on one server. |

Two old names of Mininet still work. `mn --switch ovsk` means `--switch ovs`. `intf.ifconfig( 'up' )` and `intf.ifconfig( 'down' )` use `ip`.

### Changed behavior

- Local workloads require cgroup v2 even when they have no resource limits. A node fails to start if it cannot create or join its group. See [Workload cgroups and CPU limits](#workload-cgroups-and-cpu-limits) for the path change and CPU API.
- Use letters, digits, dots, underscores and hyphens for local workload names. The names `.` and `..` are invalid. A node name must fit in one cgroup directory name.
- A switch refuses to replace a device from outside the lab. A custom Open vSwitch class that creates its own bridge must set the ownership marks from `bridgeOpts()` for automatic removal.
- `Mininet( cleanup=True )` and `Containernet( cleanup=True )` now raise `ValueError`. This option used to do nothing. To remove a stopped lab before building another, call `mininet.clean.cleanup( lab )` explicitly with its id, or `cleanup()` for the lab without an id.
- `mn --version` prints the version of Containernet, `4.0.0b2`. Version 3 printed the Mininet version `2.3.1b1`.
- `mn -c` removes only the Open vSwitch bridges with the key `external-ids:containernet`. Version 3 removed each Open vSwitch bridge. [Clean up a stopped lab](#clean-up-a-stopped-lab) lists what `mn -c` removes and what it keeps.
- `mn -c` keeps the `.log` and `.out` files in `/tmp` and the `ping` and `controller` processes of other programs. Version 3 deleted these files and killed these processes.
- Removing a host also removes its links and the corresponding switch ports. Scripts that remove the links first still work.
- `Controller` and the default controller of `mn` run `ovs-testcontroller` of Open vSwitch. Version 3 ran `controller` of the OpenFlow reference code.
- If a cleanup step fails, `net.stop()` still stops independent nodes, reports the failures together and keeps the lab id locked. After correcting the cause, call `net.stop()` again to finish the remaining work and release the lock.
- `net.run()` and `net.interact()` call `net.stop()` even when a callback fails or the user interrupts it. A successful stop is final. You can call `stop()` again, but starting another lab or adding nodes or links requires a new network object.
- The controllers write their logs to `/var/log/mininet`, for example `c0.log`. Version 3 wrote them to `/tmp`.
- `mn` ends with exit code 1 after an error in the lab, with 130 after Ctrl-C in a start, in `--test` or in `--cmd`, and with 2 for an argument that it does not take. Version 3 ended with exit code 0.
- When the switches do not connect to the controller within the time of `--twait`, `mn --test` says so, runs the test and ends with exit code 1. Version 3 then waited without a limit.
- `cmd()` and `sendCmd()` raise `ValueError` for a command line of more than 4095 bytes. The terminal of the node drops the rest of such a line, so version 3 ran only a part of the command. Use `popen()`, `pexec()` or a script file.
- In the CLI, a `#` starts a comment only at the start of a word outside quotes, as in a shell. Version 3 cut each line at its first `#`.
- When a command at the prompt of the CLI fails with an exception, the CLI prints it and goes on. Version 3 left the CLI, and `mn` then stopped the lab.
- `addDocker( ..., rm=True )` replaces an existing container only when the name and the Containernet labels match this lab.
- A Docker host publishes no port on the machine by default. Give `publish_all_ports=True` for the old behavior. The section [New options of addDocker()](#new-options-of-adddocker) has an example.
- A Docker host uses the parent cgroup of Docker. Version 3 used the fixed parent `mininetcgroup.slice`. The parameter `cgroup_parent` of `addDocker()` sets another parent.
- A host can use the IPv6 address of `ip=` or `setIP()` at once, also when another host has the same address. Version 3 left the duplicate check of Linux on, so such an address was ready 1 to 2 seconds later. For VMs, see [Networking and access](doc/vm-integration.md#networking-and-access).
- When Linux refuses the default route of a host, for example because no link of the host reaches the gateway, Containernet prints an error with the name of the host and goes on. The host keeps the default route that it had. Version 3 printed nothing and removed that route.
- `net.addNAT()` keeps the default route of a host that has its own `defaultRoute=`. Version 3 replaced it with the route to the NAT.
- A failed pull of an image raises `docker.errors.APIError`. Version 3 ignored the error. When the registry only refuses the pull for the moment (HTTP 429 or 5xx, a time-out, or a connection that the registry closed or reset), Containernet first tries again after 10 and after 30 seconds, but starts no new try after 100 seconds.
- `retry()` of `mininet.util` raises an exception when the last try fails. Version 3 ended the program with `exit( 1 )`.
- `pip install .` installs only `docker` as a run-time dependency.
- `examples/containernet_topology_example.py` builds a tree of 4 Docker hosts. Version 3 built a tree of 10,000 Docker hosts.
- A node with a long name gets a short default interface name, see [Interface names](#interface-names). Version 3 failed with an error of `ip link`.
- An address that a script gives an interface wins over the automatic address of the host. This applies to `ip` in `params1=` and `params2=` of `addLink()` and to `setIP()` when the host has no `ip=`, and to `addr1=` and `addr2=` with `autoSetMacs=True` or `mn --mac`. Version 3 replaced such an address with the automatic one at the start.
- A port of an Open vSwitch switch with an IP address, for example from `params2={'ip': '192.0.2.1/24'}` of `addLink()`, is in the bridge like each other port. Version 3 left it out without a message.
- `OVSSwitch( stp=True )` turns on the Spanning Tree Protocol also with the default `failMode='secure'`. The switches forward about 30 seconds after the start, and `waitConnected=True`, `mn --wait` and `mn --test` wait for that. Version 3 ignored `stp` without a message unless the switch had `failMode='standalone'`.
- The bandwidth `bw` of a `TCLink` has no upper limit. Version 3 ignored a value above 1000 Mbit/s and left the link without a limit. The machine must be fast enough for the rate.
- An interface that a script set down stays down when it gets another MAC address with `setMAC()`, `mac=` or `mn --mac`, and when `addLink()` or `attach()` connects it to a running switch. Version 3 set it up.
- A new MAC address, for example of `mac=` or `mn --mac`, keeps the global IPv6 addresses of the interface, for example one from `params1=` of `addLink()`. Version 3 lost them.
- `TorusTopo` (`mn --topo torus,x,y`) takes each size. Below 3x3, two switches can have several links, and a switch can have a link to itself. Version 3 refused such a torus.
- `addSwitch()` refuses a switch name of more than 15 characters. Version 3 created a switch without its network device.
- Containernet derives a different datapath id for each switch of a network, see [Datapath ids](#datapath-ids). Version 3 gave `sw-lan10` and `sw-dmz10` the same id and raised an exception for a name without a number.
- `OVSSwitch.detach( intf )` removes `intf` from the switch's interface maps (`delIntf()`) when the switch owns it, matching `net.removeExternal()` and `intf.delete()`. Pass `switch.addIntf( intf )` before `switch.attach( intf )` if re-attaching a detached port.
- The `NAT` node drops a packet from the lab that the connection tracking of Linux marks as invalid, for example a TCP reset for an unknown connection. Version 3 forwarded such a packet without address translation, so it left the machine with its lab address.
- `Docker.popen()` and `Docker.pexec()` run `docker exec` without a pty by default (`tty=False`), keeping `stdout` and `stderr` separate and avoiding `SIGHUP` on backgrounded commands. Pass `tty=True` for the old behavior.
- `popen( ..., shell=True )` of a Docker host runs the command in the shell of the node, `bash` by default. Version 3 ran the shell of `$SHELL` of the machine in the container.
- `OVSSwitch( prefix=... )` is deprecated. It prints a warning and still puts the text in front of the bridge name. Together with a lab id, it raises an exception. Give the lab an id instead: `Containernet( lab='ab' )`.
- `Link( fast=False )` is deprecated. It prints a warning and creates both ends of the link in the root namespace, as version 3 did, but fails with an error when an interface of the machine has the name of an end. Version 3 first deleted that interface. `Link.makeIntfPair()` no longer deletes interfaces by name unless it gets `deleteIntfs=True`. Leave `fast` out.
- `mn -c` and `cleanup()` remove only the lab without an id, `mn -c --lab ab` and `cleanup( 'ab' )` one lab with an id, and `mn -c --all` and `cleanup( None )` each lab. Version 3 had no lab ids, and its `mn -c` removed each lab of the machine.
- After an error or Ctrl-C, `mn` removes only its own lab, and nothing when it stops before it holds the id of its lab. Version 3 ran the cleanup of the whole machine.
- A lab without an id refuses a node name that starts with two characters of `a-z` and `0-9` and a dot, such as `gw.lan`, with an error that names the rule. Such a name has the form of a node of a lab with an id, and the cleanup would take it for a node of the lab `gw`. Version 3 took such a name. Rename the node, for example `gw-lan`, or give the lab an id.
- A second `mn` without `--lab` stops before it changes anything while the first one runs. Version 3 failed at the port of the controller and then removed the first lab.
- `Mininet.iperf()` stops only the server it starts. Other servers keep running, even in the same network namespace. Select a free port for each measurement.
- `mountCgroups()` is deprecated. A local workload now verifies cgroup v2 delegation and placement when it starts.
- A start of xterms keeps the X11 tunnels and the cookie files of other labs. Version 3 removed them all.
- A `NAT` refuses to start when an interface of another lab already has a route for an address range that overlaps its own. The message names the interface. Give the lab another range with `--ipbase` or `ipBase=`.
- The host NATs of one network namespace share a record `/run/mininet-nat-forward-<n>`, where `<n>` is the number of the namespace. It records the original `net.ipv4.ip_forward` value, the active NATs and the interfaces they added to the firewalld zone `trusted`. Both `net.stop()` and `mn -c` use this record. They leave pre-existing zone entries alone and restore forwarding when the last NAT is gone. If cleanup fails, retry it after fixing the reported problem. The record survives the lab process and is removed after the last successful cleanup. A record `/run/mininet-nat-forward` that a crashed lab of an earlier beta left is not read. Set `net.ipv4.ip_forward` back yourself in that case.
- The locks of the labs and of the `NAT` nodes are files in `/run` that only root can open, `containernet-lab-<id>.lock` and `mininet-nat.lock`. Other users cannot block a start or a cleanup any more. An empty lock file stays until the next boot.
- The files of integrated VMs are in `/var/lib/containernet/vms`. Earlier betas used `/var/tmp/containernet-vms`, and `mn -c` cleans up both. With `reflink=True`, the image must be on the filesystem of the new directory.
- A forced stop of an integrated VM prints a warning with the reason. An integrated VM is stopped by force when its guest does not power off within 30 seconds.
- A plain interface that was down before `addExternal()` goes down again when it leaves the lab. Before, it stayed up. When a script attaches the detached port again with `addIntf()` and `attach()`, the interface comes up again and then stays up after the lab.
- The OpenFlow port of a switch, from 6654 on with `mn` or from `listenPort=` on in a script, listens only on `127.0.0.1`. Version 3 opened it on all addresses of the machine.
- The default controller listens only on `127.0.0.1`. Give it another address with `ip=`, for example `net.addController( 'c0', ip='192.0.2.1' )`, and it listens on all addresses, as in version 3.
- The stop of a switch deletes the interfaces of its links and leaves a device that a script added with `Intf()`. Version 3 chose by name, so it also deleted a device whose name held the name of the switch.
- `dockerNetMode` of `Containernet` applies to each Docker host that sets no `network_mode` itself, also from a topology. Earlier betas applied it only to `addDocker()`.
- `py` and `px` in the CLI report an exception at the log level `error`, so that `mn --cmd` ends with exit code 1. Version 3 reported it at the level `output`. With `mn -v warning` or `-v error`, the text now shows.
- A script that gives `Mininet()` or `Containernet()` no `lab=` takes the lab id from the environment variable `CONTAINERNET_LAB`. Without the variable, the lab has no id, as before. `lab=''` gives a lab without an id also with the variable.
- The CLI has the new command `state`. At the prompt, it hides a node with the name `state`, as the commands `net` and `time` hide a node with their names. `py state.cmd( '<command>' )` still reaches such a node.
- A `LinuxBridge` (`--switch lxbr`) forwards also when the kernel module `br_netfilter` is loaded, as Docker often does. With the module and `net.bridge.bridge-nf-call-iptables` or `-ip6tables` at 1, the frames inside a bridge pass the chain `FORWARD`, where the policy `DROP` of Docker drops them. The start adds a rule `FORWARD -i <bridge> -o <bridge> -j ACCEPT` with the comment `mininet-lxbr:<node>` to iptables or ip6tables, and the stop and the cleanup of the lab remove it. While firewalld runs, the bridge is also in its zone `trusted` for the time of the lab, else firewalld rejects the frames. Version 3 printed the warning `Linux bridge may not work` and lost the frames.

### Known limits

- The [external VM instructions](doc/vm-integration.md#externally-managed-vms) and [Compose guide](doc/compose-networks.md) are drafts. A command block with the mark "not tested" did not run in a test. This includes the blocks for VMware Workstation and VirtualBox.
- `addExternal()` requires an `OVSSwitch` and provides network access only. Use the external VM's own manager for power and console access.
- The examples `vmnet.py` and `compose_network/lab.py` use IPv4 only. [doc/internetinabox.md](doc/internetinabox.md) describes a lab with IPv4 and IPv6. [doc/compose-networks.md](doc/compose-networks.md) lists the limits of a Compose network in a lab.
- The OpenWrt router in `examples/internetinabox.py` always needs x86-64 with KVM. The example uses plain Linux bridges by default. The option `--libvirt` needs libvirt, which the install does not bring.
- With `shell='sh'` and BusyBox ash, as in Alpine and OpenWrt images, `cmd()` can hang when a background command of the host ends at the moment ash prints its prompt: ash then prints no prompt. After a `kill` of such a command, this happened up to about once in 100 times. End a background command with `kill <pid>; wait <pid> 2>/dev/null` in one command, or use an image with bash or dash.
- Several labs on one machine, see [Several labs on one machine](#several-labs-on-one-machine):
  - Only one `mn` without an id runs at a time. Separate unnamed Python networks have separate cgroups but share the names of other resources. `mn -c` covers all unnamed networks. Give labs distinct ids for separate cleanup.
  - Labs with a node in the root namespace, such as a `NAT`, need different address ranges: `--ipbase` or `ipBase=`.
  - A port that a Docker host publishes is a port of the machine, so two labs cannot publish the same port.
  - The Docker hosts of all labs share the default network of the engine, so they can reach each other through it. `Containernet( dockerNetMode='none' )` keeps them off it.
  - A remote controller that two labs share sees equal datapath ids, because the id comes from the switch name. Give the switches of one lab other ids with `dpid=`.
  - `examples/internetinabox.py` runs once on a machine. A second start stops before it changes anything.
  - A lab without an id refuses a node name that starts with two characters of `a-z` and `0-9` and a dot, such as `ab.h1` or `gw.lan`: the cleanup would take it for a node of the lab `ab` or `gw`. Rename the node or give the lab an id.
  - NetworkManager leaves alone each interface of the machine with a dot in the third place of its name, for example a bridge `br.lan`, after the install.
- A lab in the background, see [doc/automation.md](doc/automation.md):
  - It runs one line at a time. A line waits while another one runs.
  - A program that ignores the interrupt at the time limit keeps the lab busy until the program ends. `mn --cmd` gives up 10 seconds after the limit with exit code 124, and `systemctl stop` stops the lab.
  - The reply of a line keeps the last 1 MiB of its output.
  - `mn --detach` needs systemd. The nested Docker deployment has none: start the lab there with the variable `CONTAINERNET_SERVE` (not tested).
- Podman needs Podman 5.7.0 or later and no Docker on the same machine. Debian 13 has Podman 5.4.2, so Containernet on Debian 13 needs Docker. Podman uses `podman-compose` from PyPI, see [doc/podman.md](doc/podman.md#install). [doc/podman.md](doc/podman.md) lists the supported systems and the differences from Docker.

## Tests

The tests need root rights, and they change the network, the firewall and the Docker state of the machine. So run them only on a throwaway machine, such as a fresh VM or a GitHub-hosted runner, after a complete install. Install Containernet with the extra `test`, for example `pip install -e ".[test]"`.

The tests start `pytest`, `python` and `mn` by name, so as root they need the `PATH` of your venv. `env PATH="$PATH"` gives it to them. Run the two commands below in the clone, with the venv active.

`make test` runs `pytest` on the unit tests in `mininet/test/` and on the example tests that do not have the mark `slow`:

```bash
sudo env PATH="$PATH" make test
```

`make slowtest` runs all example tests:

```bash
sudo env PATH="$PATH" make slowtest
```

`make testall` runs the whole suite: first the unit tests and the example tests as root, then the checks as your user. Run it as a normal user with `sudo` rights, with the venv active:

```bash
make testall
```

`make testall` runs only in a VM, on a GitHub-hosted runner of GitHub Actions, or with `THROWAWAY=yes`. On any other machine, it refuses to run. On a throwaway machine that is not a VM, run `make testall THROWAWAY=yes`.

`SUITE` selects the parts of the suite, and `PYTEST_ARGS` gives arguments to `pytest`. This command runs only one check:

```bash
make testall SUITE=checks PYTEST_ARGS='-k 16-nat-rules'
```

[checks/README.md](checks/README.md) describes the checks. On a machine with KVM, `util/test-vm` starts a fresh VM and runs the whole suite in it, see [Run the whole suite in a test VM](checks/README.md#run-the-whole-suite-in-a-test-vm).

## Contributing

Contributions are very welcome. Report a problem on the [issue page](https://github.com/MeatBunny/containernet/issues) of this fork, not to the upstream project. Send a change as a pull request to [this fork](https://github.com/MeatBunny/containernet).

Before you open a pull request, the whole suite passes on each supported system:
in throwaway VMs, or on GitHub with a branch `test/full/<name>` of your own fork.
See [Tests](#tests) and the [rules for the tests](AGENTS.md#safety-and-tests).
You can reuse a passing run if all changes since then
are documentation edits that leave behavior unchanged. Check affected
links, file references, formatting and examples directly. For example, editing
the explanation around a tested command needs no rerun. Changing the command
that a check reads from this guide requires the full suite, as does changing
a fixture or other content that drives a build, install or test.

## Credits and license

Containernet 4 builds on the work of the authors of Mininet and Containernet (see `CONTRIBUTORS` and `LICENSE`). Research that uses it can cite the Containernet paper [MeDICINE](http://ieeexplore.ieee.org/document/7919490/) (IEEE NFV-SDN 2016, doi: 10.1109/NFV-SDN.2016.7919490).

The license is in the file `LICENSE`.
