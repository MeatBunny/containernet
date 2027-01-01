# Design decisions of Containernet

This document gives the main design decisions of Containernet and the reasons for them. [README-beta.md](../README-beta.md) and the other guides in this directory describe the use.

## Version 4 keeps the core and removes the rest

**Decision.** Version 4 keeps the Python API of Mininet and of Containernet 3, the `mn` command, the CLI, Open vSwitch, traffic control links and the Docker host.
It removes each part that has no use for labs of Docker hosts, VMs and Compose networks.

**Why.** Faultynet is a separate research add-on that such labs do not use.
The cluster edition cannot place a Docker host on another server.
MiniEdit is a Tk editor of almost 4000 lines that must follow each change of the core. `mn -x` still opens an xterm for each node.
Open vSwitch and its test controller replace the OpenFlow reference switch and controller, a C code base from 2013 with local patches.
The heavy examples built very large images or images of an old stack, or they needed an image of a third party.
The code for Python 2, cgroup v1 and old Open vSwitch releases went too, because no supported system runs it.
The section [Removed parts and their replacements](../README-beta.md#removed-parts-and-their-replacements) lists each removed part with its replacement.

## Integrated VMs and external networks

**Decision.** `net.addVM()` registers a guest as a lab host. Containernet
starts it after the switch ports are ready and stops it with the lab.
It runs Cloud Hypervisor by default or QEMU/KVM on request.
`net.addExternal()` attaches an existing interface or bridge to a lab
switch and leaves the external guest under its own manager's control.

**Why.** An integrated VM can use the same links and traffic control as
other lab hosts. Its disposable disk gives each run a fresh starting point.
For an external VM, the network device is enough to exchange traffic.
The same attachment works with libvirt, VMware Workstation and VirtualBox,
with Containernet inside a VM or on the hypervisor host.
`mn -c` removes only the objects with the mark of Containernet, so the bridges of a hypervisor stay.
The `NAT` node adds and removes only its own rules, so the firewall rules of Docker and libvirt stay.
The method refuses a plain interface with an IPv4 address. This rule protects the management NIC.
[vm-integration.md](vm-integration.md) has the details.

## Compose projects stay unchanged

**Decision.** A Compose project runs unchanged under `docker compose up`.
A small override file gives its network a fixed subnet and a bridge name, and `addExternal()` attaches a lab switch to that bridge.
Containernet reads no Compose file and does not start a Compose project.

**Why.** Compose uses the same bridge attachment as external VMs.
The project needs no change for the lab, and it keeps running when the lab stops.
[compose-networks.md](compose-networks.md) has the steps and the limits.

## Podman as a best-effort second engine

**Decision.** The playbook option `-e containernet_engine=podman` installs Podman 5.7.0 or later from the distribution in place of Docker.
The Python code stays on the Docker API, and Podman serves this API on its socket.
Docker stays the default engine. Docker and Podman never run on the same machine.

**Why.** The Docker API keeps one code path for both engines.
Both engines claim the `docker` command and the Docker socket, so the playbook stops when it finds the other engine.
Best effort means this: Containernet repairs each Podman difference that it can, so a topology works the same on both engines.
A difference that stays gets a test skip that names the Podman cause, and [podman.md](podman.md) lists it.
A fault in the code of Containernet gets a repair, not a skip.

## Several labs on one machine

**Decision.** A lab can have an id of two characters: `mn --lab ab` or `Containernet( lab='ab' )`.
The id goes into each name of the lab that the machine sees: its containers, node shells, cgroups and bridges, its interfaces in the root network namespace, and the log file and the default port of its controller.
Names inside a node stay, so a script and an image see the same names in each lab.
Each object also carries the id as a mark: a label on a container, a key on an Open vSwitch bridge, a device group on an interface.
`mn -c --lab ab` removes the objects with the mark of that lab and no others. A lab without an id works as before.

**Why.** The labs of a machine share one namespace for device names, one container engine, one Open vSwitch, one cgroup tree and one set of TCP ports.
Two labs with the usual names, such as `s1` and `h1`, could not run together, and the cleanup of one removed the other.
A network namespace for each lab would keep the device names apart, but the kernel datapath of Open vSwitch takes only ports in its own namespace, and containers, cgroups and ports would still collide.
A name does not say who owns an object, so the cleanup goes by the marks.
The id is short because Linux limits a device name to 15 characters.
[Several labs on one machine](../README-beta.md#several-labs-on-one-machine) describes the use.

## One cgroup for each local workload

**Decision.** The first local workload creates the lab's cgroup v2 subtree.
On a systemd machine, a foreground lab requests a delegated scope. Detached labs and [administrator-managed labs](automation.md#run-a-lab-in-a-specific-slice) use their delegated service.
Placement checks the service name, manager subgroup and delegation. Placement and crash recovery use the actual unit path, including the administrator's slice.
Without systemd, a direct caller at the root of an unmanaged hierarchy creates its marked subtree there and leaves root controllers unchanged.
The Python caller stays in its original group. The scope helper or detached manager has its own group outside the workload subtree.
The nested Docker image uses the writable subtree of its private cgroup namespace.
Each network has a distinct token, even when two Python networks have no id.
A node created directly outside a network gets its own subtree.

`mnexec -g` joins the node's group before switching namespaces or forking.
This covers the first shell, hosts with a private PID namespace, routing daemons, local controllers and the host processes of integrated VMs.
Containers stay under the engine's control. Switches, bridges, NAT, remote controllers and external networks keep their existing owners.
CPU accounting is always available for managed nodes. Quotas and CPU pinning enable the corresponding controllers on demand.
See [Workload cgroups and CPU limits](../README-beta.md#workload-cgroups-and-cpu-limits).

**Why.** A daemon can leave the process tree of the shell, and a command launched with `popen()` starts outside that tree.
Group membership survives both cases. Joining before the first fork also puts the namespace helper and PID 1 in the same group.
On a normal stop the node first shuts down its services, including the VM's power-off request.
Cleanup checks the ownership marks on the group and its parent, signals remaining members and uses `cgroup.kill` for processes that stay.
It checks that the group is empty before removing it. The last node releases the subtree.

## A detached lab takes one command per action

**Decision.** With the variable `CONTAINERNET_SERVE`, `CLI( net )` serves the lines of the CLI on a Unix socket in `/run/containernet` in place of the prompt, until `exit` or SIGTERM.
`mn --cmd` sends one line and ends with its exit code, and the CLI command `state` prints the state of the lab as JSON.
`mn --detach` starts `mn` or a topology script as a transient systemd service of the type `notify` and returns when the lab serves.
`mn --mcp` serves the same actions as MCP tools over stdin and stdout, with the MCP Python SDK as an optional extra.
Only root can open the socket. There is no network listener.

**Why.** A lab is state in one Python process: the shell of each node on its terminal, the switches and the links as objects. So a process must hold the lab, and "detached" means that this process lives on and takes its commands another way than from a terminal.
A script or an AI agent needs commands that end by themselves, with an exit code. A terminal multiplexer gives neither the end of a command nor its exit code.
The CLI already is the command set that users know, and `py` gives the whole Python API, so the socket carries lines of the CLI and nothing else.
The hook in `CLI( net )` makes each topology script of the usual form serve without a change, and its return still means: stop the lab.
The lab runs one line at a time, as the prompt does, because the objects of Mininet are not thread-safe. A time limit interrupts a line as Ctrl-C does.
systemd gives the wait for the start, the journal, the stop and the cleanup after a crash, so the project needs no PID file, log file or daemon code.
Each line can run any code as root, so the access is root only, and the mode of the directory is the whole access check. A network listener would need users, tokens and TLS, and SSH already gives a remote root shell.
MCP is a thin layer over `mn --cmd` for an AI agent without a shell. Its revisions change fast, so the SDK carries the protocol, outside the base install. The stdio transport needs no listener, no login and no Origin check, and SSH carries it to another machine.
[doc/automation.md](automation.md) describes the use.

## One install path

**Decision.** The playbook `ansible/install.yml` installs the packages, the container engine, Open vSwitch, `mnexec` and the example image.
Then pip installs the Python package into a venv. The nested Docker image runs the same playbook.
The supported systems are Ubuntu 24.04 and 26.04, Debian 13, Kali Linux and Rocky Linux 10, the last one with Podman only.

**Why.** Many options of the old `util/install.sh` failed on current systems.
Two of its options deleted the SSH host keys and changed the boot and sysctl files of the host.
The playbook runs again after a `git pull` and works from a clone of any name and place.
Python 3.11 and later refuse a system-wide pip install, so the package goes into a venv.
The project dropped Ubuntu 22.04, because its standard support ends in 2027 and version 4 starts with this release.

## IPv6 in the example lab

**Decision.** In `examples/internetinabox.py`, each network of the lab has IPv4 and IPv6.
The exit to the internet carries IPv4 only, and NAT64 and DNS64 in the router `internet` give the lab IPv6 to the outside.
The lab never changes an IPv6 setting of the host.

**Why.** IPv6 to the outside needs IPv6 forwarding on the host, and forwarding removes the IPv6 default route that the host learns from router advertisements.
For the same reason, the Compose network has no IPv6 in Docker, and a lab router gives the services their IPv6.
The lab also works when the home or work network of the user has no working IPv6.
[internetinabox.md](internetinabox.md) describes the lab.

## Tests in throwaway machines

**Decision.** The tests run on throwaway machines, which are fresh VMs or GitHub-hosted runners, never on a developer machine.
One command, `make testall`, runs the whole suite in one machine. It refuses to run on a machine that is neither a VM nor a GitHub-hosted runner, without the [override](../README-beta.md#tests) for another throwaway machine.
Each test machine is a fresh system without Containernet. It installs Containernet with the playbook, as [README-beta.md](../README-beta.md) says.
Before a change goes to `4.x-beta` or into a pull request, the suite passes on Ubuntu 24.04, Ubuntu 26.04, Debian 13, Kali Linux and Rocky Linux 10.
A passing run still covers later documentation edits that leave behavior unchanged.
Some checks read commands from the guides, so changing those commands requires a new run.
See [Contributing](../README-beta.md#contributing).

**Why.** The tests need root rights and change the system. They create bridges, links and firewall rules, install helper packages and pull images.
The playbook is the only install path, so the tests must cover the install too.
Server and desktop installs use different network stacks, and NetworkManager can take over the ports of a lab.
So the playbook gives NetworkManager the name patterns of the lab devices to leave alone.
A check tests these patterns in a lab on each system where NetworkManager runs.
