<img align="right" width="120" src="/assets/logo.png" alt="Containernet logo" />

# Containernet 4.x

[![Quick tests](https://github.com/MeatBunny/containernet/actions/workflows/tests.yml/badge.svg?branch=4.x-beta)](https://github.com/MeatBunny/containernet/actions/workflows/tests.yml)
[![Full tests: host installs](https://github.com/MeatBunny/containernet/actions/workflows/full.yml/badge.svg?branch=4.x-beta&event=schedule)](https://github.com/MeatBunny/containernet/actions/workflows/full.yml)
[![Full tests: VMs](https://github.com/MeatBunny/containernet/actions/workflows/vm.yml/badge.svg?branch=4.x-beta&event=schedule)](https://github.com/MeatBunny/containernet/actions/workflows/vm.yml)

The quick tests run on each push to `4.x-beta`, the full tests each night.

Build a network lab on one Linux machine with microVMs, full VMs, routers, containers and Docker Compose services.
This is the 4.x beta line, a fork of [Containernet](https://github.com/containernet/containernet), which builds on [Mininet](http://mininet.org).

**[Quick start](/QUICKSTART.md) · [Full documentation](/README-beta.md)**

> [!IMPORTANT]
> **Containernet is not a security boundary**
> Now that AI agent support has been added and people other than networking nerds might use this, this is worth emphasizing.
> Regular Docker and podman containers are not security boundaries. Containernet nodes are **absolutely** not security boundaries.
> Default nodes only have ~240KB of overhead but run with full access to the host except for their own `/sys` and network namespace (IP address, routing, etc).
> For more information about Linux namespaces and what each one isolates, see [Linux namespaces(7)](https://man7.org/linux/man-pages/man7/namespaces.7.html). 

## Why this fork exists

Upstream Containernet has had no commit since September 2024. On current Ubuntu its install fails part way through, and newer compilers, Python 3.12 and later, cgroup v2 and Docker 28 each broke a part.
The fixes were offered upstream in nine pull requests, [#281 to #289](https://github.com/containernet/containernet/pulls?q=is%3Apr+is%3Aopen+author%3AMeatBunny), with the umbrella issue [#280](https://github.com/containernet/containernet/issues/280). Each applies to upstream `master` on its own; they are open and have no review yet.
The 4.x line goes further on its own, on top of upstream `master`.

## What is new in 4.x

- [Linux microVMs](/doc/vm-integration.md#linux-microvms) boot a kernel directly on Cloud Hypervisor. `net.addMicroVM()` defaults to one vCPU and 256 MiB of RAM. Use a prepared disk or [convert a Docker image to ext4](/doc/vm-integration.md#convert-a-docker-image-once).
- [Full VMs](/doc/vm-integration.md#native-vm-nodes) run Linux or Windows and start and stop with the lab. `net.addVM()` uses Cloud Hypervisor by default. Choose QEMU/KVM for a [graphical console](/doc/vm-integration.md#graphical-console).
- `net.addExternal()` connects [external VM networks](/doc/vm-integration.md#externally-managed-vms), host devices and Docker Compose networks to a lab switch. External VMs stay under their own manager's control.
- `privatePids=True` gives a plain host its own processes, host name and IPC, so it runs services without an image.
- Docker hosts need no network tools in their image and can run systemd as their main process.
- Podman can replace Docker, as a best effort.
- `LinuxRouter` forwards IPv4 and IPv6.
- `mn -c` removes only what Containernet made.
- Several labs run on one machine at the same time, each with its own two-character id (`mn --lab ab`).
- A lab runs in the background for scripts and AI agents: `mn --detach` starts it, `mn --cmd` sends one command at a time and returns its exit code, and `mn --mcp` offers the same as an MCP server. See [doc/automation.md](/doc/automation.md).
- Current systems only, one install path through an Ansible playbook, and `make testall` runs the whole suite in a throwaway machine.

The line is in beta: the API can change between betas.
The details: [What is new in version 4](/README-beta.md#what-is-new-in-version-4).

## Example: the internet in a box

`examples/internetinabox.py` shows most of the changes of 4.x in one lab.
One command starts a small internet: 36 routers, 34 of them in 5 autonomous systems with BGP and IS-IS, two home networks, a hosting provider with a Compose project, IPv4 and IPv6 in every network, and one exit to the real internet.

```
sudo venv/bin/python3 examples/internetinabox.py
```

- The lab converts the OpenWrt container image into a bootable disk for the first home router. Its microVM runs OpenWrt’s own kernel with one vCPU and 80 MiB of RAM. Run `homegw cat /etc/openwrt_release` at the lab prompt or open its serial console with `console homegw`.
- Failover test: with the peering link between the two Tier-1 networks cut on purpose, BGP moved the traffic to the path through AS 64500. In a recorded run, the traffic paused for 0.36 seconds.
- The lab needs x86-64 with KVM, at least 2 cores and 4 GB of free memory. Enable nested KVM if you run it inside a VM.
- With `--sealed`, no packet from the lab reaches the internet or the host. Its test acts as a hostile process with root inside the lab would: it sends packets from every kind of node and forged frames on every bridge of the lab and on one switch, and none leave the machine. See [the sealed mode](/doc/internetinabox.md#the-sealed-mode).

```mermaid
flowchart TB
  home["Home 1<br/>home PC, VMs"] --- homegw["homegw<br/>OpenWrt microVM"]
  cgn["Home 2<br/>home PC, VMs"] --- cgnhomegw["cgnhomegw<br/>home NAT"]

  subgraph acc["AS 64496 access provider, 8 routers"]
    accedge["edge"]
    cgnat["acccgn<br/>CG-NAT"]
    core["aggregation, core, border"]
    accedge --- core
    cgnat --- core
  end
  homegw --- accedge
  cgnhomegw --- cgnat

  core --- t1a["AS 64497<br/>Tier-1 A, 9 routers"]
  t1a ---|private peering| t1b["AS 64499<br/>Tier-1 B, 9 routers"]
  t1a --- rest["AS 64500<br/>rest of the world, 3 routers"]
  t1b --- rest

  subgraph host["AS 64498 hosting provider, 5 routers"]
    hcore["border, core"]
    cloud["server network<br/>rented server, VMs"]
    compose["Compose project"]
    hcore --- cloud
    hcore --- compose
  end
  t1b --- hcore

  rest --- exit["one exit<br/>NAT to the real internet"]
```

The guide: [doc/internetinabox.md](/doc/internetinabox.md).
A recorded trace, two failover tests with links cut on purpose, and the measured times: [A fake internet in a box](/README-beta.md#a-fake-internet-in-a-box).

## More

- [README-beta.md](/README-beta.md): install, first steps, the changes of 4.x and the breaking changes.
- [doc/](/doc/): guides to the internet in a box, VMs in a lab, Compose networks, Podman, and the design decisions.
- [Issues](https://github.com/MeatBunny/containernet/issues) of this fork. Please do not report problems of this fork to the upstream project.

Containernet builds on the work of the authors of Mininet and Containernet. The license is in [LICENSE](/LICENSE).
