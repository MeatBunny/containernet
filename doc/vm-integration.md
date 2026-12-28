# Containernet and virtual machines

## Integrated or external VMs?

Who should start and stop the guest? Choose an **integrated VM** (a native
VM node) to let Containernet boot it with the lab. Choose an **external VM**
to keep using libvirt, VMware, VirtualBox or another manager. For example,
QEMU guests started by libvirt are external to Containernet.

| | [Integrated VM](#native-vm-nodes) | [External VM](#externally-managed-vms) |
| --- | --- | --- |
| What you supply | A standalone raw or qcow2 disk image | An existing tap, lab NIC or Linux bridge on the lab machine |
| What you get | `addVM()` returns a host node. Connect it with `addLink()`. | `addExternal()` returns a port on an `OVSSwitch`. |
| What runs the VM | Cloud Hypervisor by default, or QEMU. Both need KVM on the lab machine. | Your existing hypervisor. The network attachment needs no KVM on the lab machine. |
| Guest access | Run commands through the guest agent, use a configured serial console or enable VNC on QEMU. | Use the existing console or a network service such as SSH or RDP. |
| At `net.stop()` | The guest stops and the lab discards its overlay or reflink clone. With `persistent=True`, writes go directly to the supplied image. | The lab disconnects the network. The guest keeps running and its manager retains the disk. |
| Remove during a lab | `net.removeVM(vm)` stops the guest and removes its links. | `net.removeExternal('virbr5')` detaches the bridge. |
| Example | [chvm.py](../examples/chvm.py) | [vmnet.py](../examples/vmnet.py) |

Both can share a switch. For example, suppose `s1` is an `OVSBridge` in
your lab and `virbr5` is a dedicated libvirt bridge for an existing guest.
Before `net.start()`, connect a [prepared Linux image](#prepare-a-disk)
and the bridge to `s1`.

```python
vm = net.addVM('vm1', image='/path/to/guest.qcow2', ip='10.0.0.10/24')
net.addLink(vm, s1)
port = net.addExternal('virbr5', s1)
```

The bridge connects **every guest on that segment** to the lab. Give the
external guest a free address on the same subnet if it should talk directly
to `vm1`. Only `vm1` appears as a VM node in the CLI.

## Native VM nodes

For direct Linux boot with a prepared disk or a converted Docker
filesystem, see [Linux microVMs](#linux-microvms).

### Prepare a disk

The [beta installation](../README-beta.md#option-1-direct-installation)
installs `qemu-img`, QEMU with OVMF and Cloud Hypervisor with CLOUDHV.fd on
supported x86-64 hosts. `addVM()` runs Cloud Hypervisor by default.
Pass `backend='qemu'` to run QEMU directly. Both backends can share
one lab and neither needs a libvirt daemon.
The machine running the lab needs Linux 6.8 or newer, read and write
access to KVM, and the tun driver. A bare-metal lab needs no nesting.
When Containernet runs inside a VM, as it does in the project tests,
enable nested virtualization on the outer hypervisor and expose the CPU
virtualization extensions.
A missing KVM device leaves plain hosts, containers and external links usable.

Each integrated VM has a [workload cgroup](../README-beta.md#workload-cgroups-and-cpu-limits).
`vm.cgroupPath` locates it on the lab machine. `vm.cpuStat()[ 'usage_usec' ]`
counts CPU time for the hypervisor, its threads and the VM's local helpers.
This includes creating the disk overlay. For CPU use by individual programs
inside the guest, read the guest's own process counters.

Choose a trusted 64-bit UEFI image with virtio block and network drivers.
QEMU can also boot an image that needs a BIOS, with `firmware=False`.
Use a standalone raw or qcow2 file, or a block device. Flatten backing chains before use.
By default, each guest reads from that image and writes changes to its
own temporary qcow2 overlay in `/var/lib/containernet/vms`. Several guests
can share the same base image. Keep it in place and unchanged until they
all stop. Containernet holds a shared lock to prevent a persistent VM
from writing to the base, but other tools can ignore the lock.

On QEMU, `fstrim` in a guest gives the space of deleted files back to
the file system of the lab machine.

If you need to update the base while guests run, use `reflink=True`
or pass `--reflink` to the example. Each guest gets an independent
copy-on-write clone in the original format. The shared lock ends when
cloning finishes. The image and `/var/lib/containernet/vms` must be on
the same filesystem with reflink support. If cloning fails, startup
stops without making a full copy.

For guest commands, prepare Ubuntu or Debian with cloud-init, systemd,
GNU timeout and the `qemu-guest-agent` package. QEMU uses the standard
virtio-serial port `org.qemu.guest_agent.0`. Cloud Hypervisor uses
virtio-vsock. The generated seed selects the service for the backend.
Many stock images lack the package. Install it **inside the guest**
while building the image, run `cloud-init clean --logs` there, then
shut down and copy the disk. The lab itself needs no Internet route.
To boot a stock cloud image as it is, see
[Settings for cloud-init](#settings-for-cloud-init).
Keep a bootloader on the default UEFI boot path. QEMU gets a private
copy of the OVMF variables for each launch. `persistent=True` keeps
disk writes only.

From the repository root, with the venv active, run the example on
a disposable lab machine with the prepared image.

```bash
sudo env PATH="$PATH" python3 examples/chvm.py /path/to/guest.qcow2
```

The example pings between a VM and the Docker image built by the
playbook. At the CLI try `vm1 uname -a`, `vm1 ping -c2 d1`, then `exit`.

### Own the guest from Python

```python
from mininet.net import Containernet
from mininet.node import OVSBridge

net = Containernet(controller=None, switch=OVSBridge, dockerNetMode='none')
try:
    vm = net.addVM('vm1', image='/path/to/guest.qcow2',
                   cpus=2, memory=1024, ip='10.0.0.10/24')
    peer = net.addDocker('d1', dimage='containernet_example:debian13',
                         ip='10.0.0.20/24')
    switch = net.addSwitch('s1')
    net.addLink(vm, switch)
    net.addLink(peer, switch)
    net.start()
    print(vm.cmd('uname -a'))
    out, err, status = vm.pexec('ping -c2 10.0.0.20', timeout=10)
    print(status, out, err)
finally:
    net.stop()
```

The node holds private network and PID namespaces. `net.start()` boots
the VMs after the switch ports are ready. For a guest added while the
lab is running, add its links and call `vm.start()`. After a failed boot
or `vm.shutdown()`, `vm.start()` boots it again on the same links. Use
`net.removeVM(vm)` to stop just that guest and remove its links.

| Option | Behavior |
| --- | --- |
| `backend='cloud-hypervisor'` | Use `'qemu'` for direct QEMU/KVM. Both backends require KVM. |
| `gui=False` | Set to `True` on QEMU to add VGA, a USB tablet and a private VNC socket. |
| `firmware` | The path of another UEFI firmware. On QEMU, `False` boots with the BIOS of QEMU, for an image without a UEFI bootloader. |
| `cpus=2`, `memory=1024` | vCPUs and RAM in MiB per guest. |
| `persistent=False` | Discard the overlay when the VM stops. Allow space under `/var/lib/containernet` for each guest's writes. With `True`, take an exclusive lock and write directly to the supplied image. Keep a backup. |
| `reflink=False` | Set to `True` to use a disposable filesystem clone in place of the overlay. Incompatible with `persistent=True`. |
| `cdrom` | An ISO file or a CD drive of the lab machine as a read-only CD on QEMU. The guest starts from it only while its disk has no system. See [Install a system from a CD image](#install-a-system-from-a-cd-image). |
| `kernel`, `initramfs`, `cmdline` | On QEMU, start this Linux kernel with this initramfs and command line in place of the bootloader of the disk or the CD. For Cloud Hypervisor, see [Linux microVMs](#linux-microvms). |
| `diskSize` | The size of the guest's disk, for example `'40G'`, as `qemu-img` takes it. The default is the size of the image. Only the overlay grows, so the option does not go with `persistent=True` or `reflink=True`. The guest has to grow its own file system. Most cloud images do so at boot. Do not go below the size of the image. |
| `seed=True` | Generate a NoCloud FAT disk labelled `cidata`. Pass a path for an existing raw seed disk, or `False` for none. |
| `username`, `sshKeys` | Optional cloud-init user name and list of SSH public key strings. The node name becomes the guest hostname. |
| `userData` | A dictionary of cloud-init settings for the generated seed, see [Settings for cloud-init](#settings-for-cloud-init). It needs `seed=True`. |
| `agent` | Defaults to enabled with a generated Linux seed. A supplied seed or prepared guest can opt in with `agent=True` if it starts qemu-ga itself. |
| `bootTimeout=240` | Overall deadline in seconds per VM. The VMM must report Running. With the agent enabled the guest must also answer guest-ping. |
| `commandTimeout=30` | Default command deadline in seconds. Override per call with `timeout=`. |
| `windows=True` | Enable Hyper-V CPU features. Use `seed=False` with a prepared UEFI guest with virtio drivers. COM1 defaults to console access. Set `agent=True` to dedicate it to qemu-ga. Installation and TPM management are outside this API. |

### Settings for cloud-init

`userData=` adds your own [cloud-init settings](https://cloudinit.readthedocs.io/en/latest/reference/modules.html)
to the generated seed. This VM boots the cloud image of Debian 13 as it
comes from the publisher and installs the guest agent at the first boot.

```python
vm = net.addVM('vm1', image='/path/to/debian-13-generic-amd64.qcow2',
               ip=None, diskSize='20G', bootTimeout=600,
               userData={'packages': ['qemu-guest-agent'],
                         'runcmd': ['echo ready > /etc/motd']})
```

The guest downloads the package, so it needs a route to the Internet and
a DNS server while it boots. Here `ip=None` takes both from a DHCP server
on the lab switch, and with `packages` the boot waits for the lease. The
boot takes longer, so give `bootTimeout` more time.

The keys are the ones of a `#cloud-config` file. The entries of `runcmd`
and `write_files` come before the ones of Containernet, which start the
guest agent. Each other key replaces the value that Containernet sets,
for example `hostname`.

The cloud image of Rocky Linux 10 has the guest agent, but its agent
refuses commands and file copies, and SELinux confines it. A copy of the
program in `/usr/local/sbin` has neither limit, and SELinux stays in the
mode enforcing.

```python
vm = net.addVM('vm1', image='/path/to/Rocky-10-GenericCloud-Base.latest.x86_64.qcow2',
               backend='qemu', diskSize='20G',
               userData={'bootcmd': [
                   'cp /usr/bin/qemu-ga /usr/local/sbin/',
                   'mkdir -p /etc/systemd/system/qemu-guest-agent.service.d',
                   "printf '[Service]\\nExecStart=\\nExecStart=/usr/local/sbin/qemu-ga\\n'"
                   ' > /etc/systemd/system/qemu-guest-agent.service.d/commands.conf',
                   'systemctl daemon-reload',
                   'systemctl restart qemu-guest-agent']})
```

The agent of the image starts first and answers the ping that ends the
start of the VM. A command in the first seconds after the start can
therefore fail with `guest-exec has been disabled` or time out. Repeat
the first command until it works.

### Install a system from a CD image

QEMU can run the installer of a distribution as a VM node, and the disk
it writes is then the image of other VM nodes. Create an empty disk with
`qemu-img create -f qcow2 disk.qcow2 40G`. With `persistent=True`, the
installer writes to that file. Set `agent=False`, because an installer has
no guest agent.

```python
vm = net.addVM('vm1', image='disk.qcow2', persistent=True, backend='qemu',
               gui=True, memory=8192, ip=None, seed=False, agent=False,
               cdrom='ubuntu-26.04.1-desktop-amd64.iso')
```

Use the installer in the [graphical console](#graphical-console), and
install `qemu-guest-agent` in the new system for guest commands. After the
installation, the guest starts from its disk.

For an installation without questions, give the installer its answers. This
example uses the autoinstall of Ubuntu. The kernel and the initramfs come
from the directory `casper` of the mounted ISO file. The file `seed.img` is
a [seed disk](#seed-disks-for-direct-boot) with the files `meta-data` and
`user-data`.

```python
vm = net.addVM('vm1', image='disk.qcow2', persistent=True, backend='qemu',
               gui=True, memory=8192, ip=None, seed='seed.img', agent=False,
               cdrom='ubuntu-26.04.1-desktop-amd64.iso',
               kernel='/mnt/casper/vmlinuz', initramfs='/mnt/casper/initrd',
               cmdline='autoinstall console=ttyS0')
```

With `kernel=`, each restart of the guest starts the installer again. So
let the installer power the guest off at its end, and use the disk in a new
VM node without `kernel=`.

### Linux microVMs

`net.addMicroVM()` starts Linux directly on Cloud Hypervisor. It uses
one vCPU, 256 MiB RAM and a private qcow2 overlay by default. Increase
`memory=` in MiB to suit the workload. The same [KVM requirements](#prepare-a-disk)
and VM lifecycle apply. Use exactly one of these inputs.

| Input | What boots | Who supplies guest tools |
| --- | --- | --- |
| `image=` | A standalone Linux raw or qcow2 disk | The prepared guest |
| `rootfs=` | A raw ext4 disk from `util/prepare-microvm` | The optional Containernet guest bundle |

#### Direct boot of a prepared disk

Supply the guest's own x86-64 bzImage or PVH ELF kernel and its matching
initramfs. Include virtio block, network and vsock drivers. Omit
`initramfs=` only if all needed drivers are built in. Set `root=` for
the actual guest root device, for example `/dev/vda` for a whole disk or
`/dev/vda1` for its first partition.

```python
vm = net.addMicroVM('m1', image='linux.qcow2', kernel='vmlinuz',
                    initramfs='initrd.img', cmdline='console=ttyS0 root=/dev/vda1 rw')
net.addLink(vm, switch)
```

Direct boot skips firmware and the bootloader. With any seed option,
`agent=True` is the default. The guest must start
`qemu-ga -m vsock-listen -p 3:9000`. It needs
`/bin/sh`, GNU `/usr/bin/timeout` and `ip` for guest commands and network
configuration. With `agent=False`, the guest manages its own network.
Startup then confirms only that the hypervisor is running. Use
[serial access](#interactive-consoles) with a guest configured for ttyS0.
The disk options `persistent=True` and `reflink=True` work as for `addVM()`.

#### Seed disks for direct boot

With `image=`, choose how to pass settings to the guest.

| Option | Guest setup |
| --- | --- |
| `seed=False` (default) | Boot the prepared disk alone. |
| `seed=True` | Containernet generates a NoCloud disk. The guest needs cloud-init for initial addressing. With the agent enabled, the generated service also needs systemd and an installed `/usr/sbin/qemu-ga`. Only this option accepts `username=`, `sshKeys=` and `userData=`. Containernet removes the disk at shutdown. |
| `seed=path` | Supply a raw disk file or block device, a nonzero multiple of 512 bytes. The guest reads it as a second read-only disk, usually `/dev/vdb`. You own the file and its contents. Keep it unchanged while in use and remove it yourself. |

With a custom seed or none, the agent configures managed interfaces.
Use `managed=False` on the guest side of a link when the guest handles
[networking](#networking-and-access) itself. The bundled init used by
`rootfs=` has no seed reader and accepts only `seed=False`.

For a guest that reads a file called `settings` from a VFAT volume,
create a disk in a private directory and pass its path to `addMicroVM()`.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from mininet.vm import writeFatDisk

with TemporaryDirectory() as directory:
    seed = Path(directory) / 'seed.img'
    writeFatDisk(seed, {'settings': b'hostname=m1\n'})
    try:
        vm = net.addMicroVM('m1', image='linux.raw', kernel='vmlinuz',
                            cmdline='console=ttyS0 root=/dev/vda rw', seed=seed)
        net.addLink(vm, switch, params1={'managed': False})
        net.start()
        print(vm.cmd('hostname'))
    finally:
        net.stop()
```

`writeFatDisk(path, files)` creates a private FAT12 disk labelled `cidata`
and refuses existing files and symlinks. Use trusted settings. Guest
startup programs may apply them as root. Map flat filenames to nonempty
bytes. Names start with an ASCII letter or digit and allow letters,
digits, underscores, hyphens and dots, up to 64 characters. Avoid trailing
dots, DOS device names, `cidata`, short aliases like `FILE0001.DAT` and
case-insensitive duplicates. The fixed volume has 2,847 data sectors
of 512 bytes and 223 free root directory entries. Each file takes at
least one sector and two directory entries.

#### Convert a Docker image once

If the image has its own init and guest agent, you can use the converted disk
with `image=` and a matching `kernel=`. [Internet in a Box](internetinabox.md#the-microvm)
does this with OpenWrt. Without the optional guest bundle, the converter
builds a small disk writer on Debian 13 and runs it in a temporary container
with networking disabled.

For `rootfs=` with the optional guest bundle, use the [beta installation](../README-beta.md#run-the-steps-by-hand)
on x86-64 with Docker CE and add `-e microvm=true` to its playbook command.
From the repository root the complete playbook command is

```bash
sudo ansible-playbook -i "localhost," -c local ansible/install.yml -e microvm=true
```

Complete the normal venv installation. With the venv active, convert a
trusted local Linux/amd64 image and start the [example](../examples/microvm.py).
Conversion and guest commands have been exercised with the project's
Debian 13 image, Ubuntu 24.04, Alpine 3.22 and a shell-free test image.

```bash
sudo env PATH="$PATH" util/prepare-microvm containernet_example:debian13 lab.raw
sudo env PATH="$PATH" python3 examples/microvm.py lab.raw
```

The converter resolves the local image ID and exports a temporary
container without starting it. It writes a sparse ext4 disk using a
private copy of the filesystem tools and verifies the result. It refuses
to replace existing files. Choose the total filesystem size, including
space for guest writes, with `--size-mib` (default 2048). Rerun conversion
to a new file after updating an image. The lab only needs the resulting
disk and installed bundle to start a microVM.

```python
vm = net.addMicroVM('m1', rootfs='lab.raw')
net.addLink(vm, switch)
```

Several guests can use the same disk. Each writes to its own disposable
qcow2 overlay on host storage. Keep the base unchanged while in use.
The guest sees a writable root. Persistent writes and reflink clones
require a prepared disk with `image=`.

**Only the filesystem carries over.** Docker volumes and runtime settings
such as the entrypoint, command, environment, user and working directory
are absent. Start programs explicitly with guest commands, which run as
guest root. A small init runs the vsock agent and provides a shell,
networking and file tools under `/run/cnet`. Containernet uses those tools
for network setup and file transfers. Commands you run with `cmd()` or
`pexec()` still find the image's programs first. Init mounts the guest's own
`/dev`, `/proc`, `/sys` and `/run`. Images must leave these paths available
as directories. Serial output shows boot diagnostics. The bundle provides
no login service.

With the agent enabled, the first interface uses the requested address or
the usual automatic lab address. Use `ip=None` to leave it unconfigured.
The bundled init does not run a DHCP client. Additional addresses and
live interface changes use the [VM network API](#networking-and-access).

### Interactive consoles

In the foreground CLI, use `console vm1` for an interactive serial
terminal. Log in with guest credentials. Ctrl-C goes to the guest.
Press **Ctrl-]** to detach and return to the CLI. The guest session
can remain logged in, so log out first on a shared machine.

This requires a guest console on ttyS0 or COM1. Cloud images often
lock password login. Linux can use the terminal and guest agent together.
Windows with `agent=True` reserves COM1. For that combination use
QEMU with a graphical console. For Windows serial access, configure
the guest for serial administration and use `agent=False`.

From Python, connect with `with vm.serial(timeout=10) as port:` and use
`port.sendall(b'\r')` and `port.recv(4096)`. You can also connect a Unix
socket terminal to `vm.serialSocket` when the port is free.

### Graphical console

Use `net.addVM('vm1', image, backend='qemu', gui=True)` or pass
`--backend qemu --gui` to `examples/chvm.py`. At the CLI, run `vnc vm1`.
With the optional `ssvncviewer` in a desktop session, the CLI passes
a connected socket to the viewer running as the user who invoked sudo.
If it cannot open the viewer, it prints a command to run from that
user's desktop shell on the lab machine. The example also prints
`vm.vncSocket` for viewers with access to the root-only directory.
Treat access as physical console access. The socket has no separate
password and opens no TCP port. Stopping the VM removes it.

The display works independently of COM1, the guest agent and the
lab network. It shows the guest's console, including a text login
on a server image. Install a desktop inside the guest for a graphical
session. For a guest without an agent, set `agent=False` so startup
returns as soon as the hypervisor reports the guest running.

### Networking and access

With a generated Linux seed, the first NIC uses the address from
`addVM` or the usual automatic host address. Choose `ip=None`
for DHCP. Set more addresses with `params1={'ip': '10.1.0.2/24'}`
on the VM side of `addLink(vm, switch, ...)`, or `params2` when the VM
is second. Set `mtu` in the same dictionary. Use `addr1` or `addr2`
to specify a fixed MAC. Cloud-init matches NICs by MAC.

For a Linux guest, `net.addNAT()` and `defaultRoute='via 10.0.0.254'`
set an IPv4 default route. A generated seed contains the route only with
a managed static address on the gateway's subnet. Otherwise, Containernet
prints an error and starts the VM without the route, so a guest with DHCP
uses the route of its DHCP server. Other seeds and live changes require
the guest agent. If the guest refuses the route, Containernet prints its
message and goes on. If a required agent is missing or the guest runs
Windows, `net.addNAT()` prints an error with the name of the VM and sets
the route of the other hosts. Set the route of such a VM inside the guest.

Each veth redirects ingress to its tap and vice versa. The namespace
veth never needs the guest IP. Root queue disciplines remain available
for `TCLink`, including later changes. `configLinkStatus()` interrupts
and restores traffic. The guest may still report carrier while down.

On Windows or with a custom seed or no seed, a ready agent applies
only the static addresses and MTUs you specify at boot. Containernet
matches adapters by MAC and keeps their native names. It uses `ip` on
Linux and PowerShell on Windows. Setting a static address on Windows
can disable DHCP. Containernet waits for Windows to finish duplicate
address detection before reporting a new address as usable. On Linux,
it turns this check off with `accept_dad=0` for an interface that gets an
IPv6 address, so the guest uses the address at once, even if another host
has it. The setting stays and also covers later addresses of the interface.
With a generated seed, the guest sets its boot addresses itself and keeps
the check.
An MTU request without an IP address applies to IPv4
on Windows. Without an agent, configure these guests yourself.
For slow Windows guests under nested KVM, allow time for PowerShell
and adapter setup. The Windows checks started within 150 seconds and used
`commandTimeout=60` for live changes.

Use `vm.guestInterfaces()` to read the guest's current interface names,
MACs and addresses, including DHCP leases. Each call asks the agent.
`vm.IP()` returns the topology address, which can differ from the
current lease. The agent may answer before DHCP completes. Query again
after the lease arrives. For example, with a second switch named `s2` in a
running lab and a guest that supports ACPI hotplug, try the following.

```python
link = net.addLink(vm, s2, params1={'ip': '10.1.0.2/24', 'mtu': 1400})
print(vm.guestInterfaces(link.intf1))
vm.setIP('10.1.0.3/24', intf=link.intf1)
print(vm.guestInterfaces(link.intf1.name)['addresses'])
net.removeLink(link)
```

Live IP or MTU configuration needs an agent. Choose the MAC before
boot or when adding a link. Containernet verifies the requested address
before updating the topology. It replaces the address it previously
assigned. Use `overwrite=False` to keep it. If the old IPv4 address is the
primary one of its subnet, a Linux guest also drops the other addresses
of that subnet, unless its setting `promote_secondaries` is 1 (the default
of systemd), and only `vm.guestInterfaces()` shows this.
Guest network services can change these settings again. Leave DHCP on new
links to the guest.
If removal times out, let the guest release the device and retry the call.

For an appliance that manages its own networking, pass
`params1={'managed': False}` on the VM side. The generated seed skips
that NIC and Containernet leaves its guest settings alone. You can
still shape traffic and query the interface through the agent.

### Guest commands and files

`vm.cmd()` returns stdout followed by stderr. `vm.pexec()` returns
the streams separately with the exit code. Commands run in a new guest
shell each time. The CLI collects output on completion. Use
`console vm1` for interactive programs. Guest `popen()` is unsupported.
Namespace administration uses `vm.netCmd()` and `vm.netPexec()` explicitly.

The detached CLI returns the guest command's exit code and applies the
shorter of the CLI and guest deadlines. Ctrl-C asks the agent to stop
the command. The VM waits for the result, allowing up to two extra
seconds for the guest timeout helper to finish. If the agent cannot
interrupt the command, the helper still enforces its deadline.

`net.iperf()` needs a server that streams output. It rejects a VM as
the server. Use a Linux guest with Bash and iperf installed as the client.

Copy one file at a time over the guest agent, even without lab network
connectivity. Give the source first and use absolute paths inside the
guest. The destination directory must exist. Retrieve results before
`net.stop()` discards a disposable disk.

```python
vm.copyTo('experiment.conf', '/tmp/experiment.conf')
vm.copyFrom('/tmp/results.bin', 'results.bin', timeout=60)
```

Use `overwrite=True` to replace an existing file. The receiver stages
the contents beside the destination before publishing them. File
permissions and ownership are local to the receiver.
These calls use `commandTimeout` unless you pass `timeout=`. After a
failure, cleanup can take up to two extra seconds to close a guest file
and another two to remove a staged upload. If the agent stays unreachable,
the handle or temporary file can remain in the guest. Commands,
file transfer and discovery require the `ready` state. With
`agent=False`, `booted` only means the hypervisor started the guest.

### Windows guest commands

The helper requires Windows 10 or later, or Windows Server 2016 or later.
Prepare the image with the VirtIO block (`viostor`) boot driver and
VirtIO network (`NetKVM`) driver installed. Both backends use modern
VirtIO PCI devices for Windows. Keep COM1 free. Windows Emergency Management
Services (EMS) and its Special Administration Console (SAC) must be
off on that port. The Windows agent uses ISA serial. It needs no
SSH service, network adapter or vsock driver.

With `windows=True, agent=True`, QEMU advertises COM1 through ACPI at
I/O address `0x3e8` on IRQ 4. This keeps agent requests out of the
OVMF keyboard console. Keep the Windows service on `COM1`. Probing
starts as soon as QEMU reports the VM running. The agent must answer
within `bootTimeout`. With `agent=False`, COM1 retains its standard
console address. See the [firmware trace](vm-experiments.md#com1-during-uefi-boot).

Windows commands require `cnet-timeout.exe`, including on images prepared
with earlier versions of Containernet. On a build machine with the
MinGW-w64 x64 C compiler, build the [guest helper](../util/cnet-timeout.c)
from the repository root.

```bash
mkdir -p build
x86_64-w64-mingw32-gcc -std=c11 -Wall -Wextra -Werror -Os -municode -s \
    -Wl,--no-insert-timestamp -o build/cnet-timeout.exe util/cnet-timeout.c
```

Copy `build/cnet-timeout.exe` into `C:\Program Files\QGA` in the guest alongside
the x64 QEMU Guest Agent files from the virtio-win MSI, including its
DLLs and both spawn helpers. Keep this directory writable only by
administrators and SYSTEM. An existing agent on COM1 needs no service
changes. Otherwise, configure the stopped `qemu-ga` service from an
elevated Command Prompt. For a new service, replace `config` with `create`.

```bat
sc.exe config qemu-ga start= auto binPath= "\"C:\Program Files\QGA\qemu-ga.exe\" -d -m isa-serial -p COM1 -t \"C:\Program Files\QGA\""
sc.exe qc qemu-ga
```

Check that the binary path includes both `-m isa-serial` and `-p COM1`.
Shut down the image, then start it in a lab.

```python
try:
    vm = net.addVM('w1', image='windows.raw', windows=True, seed=False,
                   agent=True, memory=4096)
    net.start()
    print(vm.pexec('echo first&echo second&echo error>&2&exit /b 23'))
finally:
    net.stop()
```

Commands run with the service account's privileges, normally SYSTEM.
Strings run in a fresh `cmd.exe`. Pass a list with the full executable
path and arguments to run a program directly. Windows output retains
CRLF line endings. COM1 carries one command at a time.

Keep inline commands short. A large request can overflow the COM1
receive buffer and time out. For longer scripts, use `copyTo()` and
then run the file. Windows uploads use 2 KiB chunks. The timeout
covers the entire transfer, so increase `timeout=` for larger files.
For bulk data, use the lab network.

The timeout includes waiting for COM1. The helper gives the command
the remaining time in a Windows Job Object. On timeout, Windows ends
the command and its descendants even if the host has disconnected.
The host can raise `TimeoutError` before Windows finishes stopping them.
When the command exits normally, the helper also stops any children
still in the job. Use a Windows service for long-running background work.
The [Windows timeout check](vm-experiments.md#windows-command-timeouts)
verifies that both a parent and child process stop.

For console access instead, prepare the image with a serial console
and the agent disabled, and use `agent=False`.

#### Moving a Windows image from QEMU to Cloud Hypervisor

On the first boot, Windows may detect COM1 as a new device. If
`qemu-ga` fails to start before the port is ready, increasing
`bootTimeout` won't restart the service. We saw first-boot timeouts
on [Server Core and Desktop Experience](vm-experiments.md#windows-guest-agent).

If the agent times out after the switch, prepare a separate copy of the
disk. Disposable boots discard the new device settings.

1. Boot the copy with `backend='cloud-hypervisor'`, `windows=True`,
   `seed=False`, `agent=False` and `persistent=True`. Leave the Windows
   service on COM1.
2. Use existing Windows admin access to confirm device setup has finished
   and shut Windows down cleanly. Wait for power-off before calling
   `net.stop()`. The `booted` state alone doesn't mean Windows is ready.
3. Use that same copy as the Cloud Hypervisor base image with
   `agent=True` and the default `persistent=False`.

### Troubleshooting and cleanup

- For KVM errors check `/dev/kvm` on the lab machine. For a missing
  binary or firmware, rerun the beta playbook.
- If a guest times out at startup, Containernet prints the function of the
  host kernel in which each thread of the hypervisor waits. Then it prints
  what changed in 3 seconds, and the totals: the CPU time of each thread, the
  counters of KVM and, on Cloud Hypervisor, the counters of the devices.
  With a direct kernel boot, it also prints the size and the SHA-256 of the
  kernel and of the initramfs. If the guest reports a corrupt kernel and the
  file is intact, the memory of the guest was wrong. On
  Cloud Hypervisor, the end of the serial output follows, unless another
  connection has read it. With `earlyprintk=ttyS0` in `cmdline`, an x86
  Linux kernel that stops before its console starts leaves its reason there
  too. On QEMU, Containernet also prints the CPU time and the instruction
  pointer (`RIP`) of each CPU, twice. In a guest that is only slow, both
  change. If not, it hangs or waits.
  With `gui=True`, it also saves a picture of the screen in `/tmp` and
  prints the path. The file belongs to root and stays until you remove it.
- If a Linux guest times out at startup, retry with `agent=False` and inspect the
  serial console. Check the NoCloud datasource and assigned MACs.
  In QEMU check `systemctl status qemu-guest-agent.service` and
  `/dev/virtio-ports/org.qemu.guest_agent.0`. In Cloud Hypervisor check
  `systemctl status containernet-agent.service`. That service runs
  `qemu-ga -m vsock-listen -p 3:9000`. A guest waiting for DHCP can
  delay cloud-init.
- Always call `net.stop()` in a finally block. It requests ACPI power
  off, then terminates a guest that fails to exit within 30 seconds and
  prints the reason.
  A forced stop may require filesystem recovery on a persistent image.
  After interruption run `sudo env PATH="$PATH" mn -c`, adding `--lab`
  and the id for a named lab. Cleanup uses node namespaces and private ownership markers.
  It leaves the supplied source and seed disks in place.

Maintainers should review upstream security fixes, deprecations and
removals before running `util/update-cloud-hypervisor-pins`. The updater
selects the firmware from the tagged test manifest and checks both
release digests before replacing the four pins. Review the diff and
repeat the fresh installs and VM checks on every supported system.

## Externally managed VMs

Start and configure the guest in its usual manager. Pass the name of
its network device to [`net.addExternal()`](#the-method-addexternal).
For a libvirt network, use the bridge name shown by `virsh net-info <network>`.

The external attachment guide is a draft.
Each command block has the mark "tested" or "not tested".
A test ran each block with the mark "tested" in the same form, with other names and addresses.

## The method addExternal()

`net.addExternal( name, switch )` accepts three kinds of devices:

- A plain interface, for example a lab NIC of a VM or a tap device. The interface becomes a port of the switch.
- A Linux bridge, for example the bridge of a libvirt network. Containernet creates a veth pair `cnxv<n>a` and `cnxv<n>b`. The first end joins the bridge, and the second end becomes the switch port.
- A Docker network with the driver `bridge`. Containernet finds the bridge of the network and attaches it as above.

The switch must be an `OVSSwitch`, for example an `OVSBridge`.
A call after `net.start()` also adds the port to the running switch.
To detach a device at run time and allow re-attaching it later, call `net.removeExternal( name )` or `switch.detach( port )`.
`net.stop()` removes the veth pairs, and the device and the bridge stay.

The method refuses these cases with an error:

- A plain interface with an IPv4 address. This rule protects the management NIC.
- A plain interface that is already a port of a bridge or a bond. Attach the bridge in its place.
- A device that the lab already uses. A second attachment makes a loop.
- An Open vSwitch bridge.
- A Docker network with a driver other than `bridge`.

## The example vmnet.py

Each argument `NAME=SWITCH` attaches the device `NAME` to the lab switch `SWITCH`.
Each switch is one segment with one container `h<n>`.
The router `r1` connects all segments.
The lab containers use `network_mode='none'`, so the lab links are their only network.

| Option | Effect |
|---|---|
| `NAME=SWITCH` | Attach the device `NAME` to the switch `SWITCH`. Give one or more. |
| `--addr SWITCH=ADDRESS/PREFIX` | Give `r1` this address on the segment. The default for segment n is `10.0.n.1/24`. |
| `--dhcp SWITCH,...` | Serve DHCP on these segments from a `dnsmasq` container. It also answers DNS queries for the names `h<n>.lab`. |

On each segment, `h<n>` takes the address after `r1`, and the DHCP server takes the next address.
The DHCP server gives addresses from the upper half of each subnet, with `r1` as the router.

Not tested.

```
sudo venv/bin/python3 examples/vmnet.py --dhcp s1 enp2s0=s1 enp3s0=s1
```

## Situation 1: Containernet inside a VM

The Containernet VM has one management NIC and one lab NIC for each hypervisor network of the lab.
The management NIC keeps its configuration and the default route of the VM.

1. Add one NIC for each lab network to the Containernet VM.
2. Find the name of each lab NIC from its MAC address with `ip -br link`.
3. Remove the lab NICs from the network manager of the VM.
4. Make sure that the lab NICs have no IPv4 address.
5. Attach each lab NIC to a lab switch in the topology script, or use `examples/vmnet.py`.

Two lab NICs on one switch:

Tested.

```python
net.addExternal( 'enp2s0', s1 )
net.addExternal( 'enp3s0', s1 )
```

How to remove a NIC from the network manager:

| Network stack | Setting |
|---|---|
| NetworkManager | `nmcli device set enp2s0 managed no` until the next boot, or `unmanaged-devices+=interface-name:enp2s0` under `[keyfile]` in a file of your own in `/etc/NetworkManager/conf.d/` |
| systemd-networkd with netplan | A `.network` file in `/etc/systemd/network/` with the MAC addresses of the lab NICs under `[Match]` and `Unmanaged=yes` under `[Link]` |
| ifupdown | No `auto` line and no `iface` stanza for the NIC |

If the package `network-manager` is installed, the playbook writes `/etc/NetworkManager/conf.d/99-containernet.conf` and reloads NetworkManager.
The file adds these rules to `unmanaged-devices`:

- `interface-name:*-eth*`: the links of the lab nodes, for example `h1-eth0` and `s1-eth1`.
- `interface-name:cnxv*`: the veth pairs `cnxv<n>a` and `cnxv<n>b` of `addExternal()`.
- `driver:openvswitch`: all Open vSwitch bridges and internal ports, regardless of name (including `ovs-system`, `s1`, `s100`, `sw-lab0`, etc.).
- `interface-name:ovs-system`, `interface-name:s?` and `interface-name:s??`: fallback patterns for `ovs-system` and `LinuxBridge` switches `s1` to `s99`.
- `interface-name:??.*`: each device of a lab with an id, for example the switch `ab.s1` of the lab `ab`.

The file does not cover a device that you give to `addExternal()`, for example a lab NIC.
The playbook cannot know its name, so step 3 stays necessary for each lab NIC.

The patterns have these limits:

- In a lab without an id, a `LinuxBridge` switch with a name outside `s1` to `s99` does not match. Add its name to the file of your own, as for a lab NIC.
- `driver:openvswitch` makes all Open vSwitch bridges unmanaged by NetworkManager, including bridges outside of a lab.
- Each device with `-eth` in its name is unmanaged, also a device outside of a lab.
- Each device with a dot as the third character of its name is unmanaged, also a device outside of a lab, for example the VLAN device `br.100`.
- The playbook replaces its file at each run. Put your own names into another file with `unmanaged-devices+=`, as in the table above.
- If you install NetworkManager after the playbook, run the playbook again.

The VM sends and receives frames with the MAC addresses of the lab nodes.
The hypervisor must pass these frames on each lab NIC:

| Hypervisor | Setting |
|---|---|
| libvirt with KVM | Use a libvirt network or a Linux bridge, not macvtap. Do not set `macTableManager='libvirt'`. Do not add the filter `clean-traffic`. |
| VMware Workstation on Linux | Give the user who starts Workstation read and write access to `/dev/vmnet<n>`. |
| VirtualBox | Set "Promiscuous Mode" of the adapter to "Allow All". |

## Situation 2: Containernet on the hypervisor host

The host has the network devices of each VM, so the same method works.

### libvirt: a tap device with a fixed name

Give the VM NIC a tap device with a fixed name.
libvirt creates the tap device and connects it to nothing.

Tested.

```xml
<interface type='ethernet'>
  <target dev='cn-vma0'/>
  <model type='virtio'/>
</interface>
```

Tested.

```python
net.addExternal( 'cn-vma0', s1 )
```

Rules for the name of the tap device:

- Do not start the name with `vnet`, `vif`, `macvtap` or `macvlan`. libvirt replaces such a name with a name of its own.
- Do not use the form `<text>-eth<number>`. `mn -c` deletes such interfaces.
- Use at most 15 characters.

### libvirt: the bridge of a network

The line `Bridge:` of `virsh net-info <network>` names the bridge of a libvirt network.
The lab adds a veth pair to that bridge.

Tested.

```python
net.addExternal( 'virbr5', s1 )
```

### VMware Workstation and VirtualBox

A host-only adapter such as `vmnet1` or `vboxnet0` has an address on the host.
Remove the address before the attachment.
The hypervisor can set the address again, for example at the start of a VM.

Not tested.

```
sudo ip addr flush dev vboxnet0
sudo venv/bin/python3 examples/vmnet.py vboxnet0=s1
```

### A VM that starts after the lab

A tap device that appears after `net.start()` needs its own attachment.
Call the method on the running lab.
It adds the port to the running switch.

Tested.

```python
net.start()
# start the VM, then wait for its tap device
net.addExternal( 'cn-vma0', s1 )
```

When the lab stops, the tap device stays, and the VM sees a link with no traffic.

## Lab services

Follow these rules for DHCP, routes and the management network:

- Use one DHCP server for each segment. For lab DHCP on a libvirt network, use an isolated network with no `<ip>` element.
- Never put the lab DHCP server on the management network or on a bridged network. It answers each DHCP request on that network.
- A VM with the DHCP and the NAT of its hypervisor needs a route to the lab subnets through `r1`.
- Give `r1` an address outside the DHCP range of the hypervisor.

## Firewall rules on a shared host

Docker, libvirt and Containernet all change the firewall of the host.

- When Docker turns on IP forwarding, it sets the policy of the iptables chain `FORWARD` to `DROP`. This policy also drops routed traffic of VMs.
- The Docker daemon option `"ip-forward-no-drop": true` keeps the policy.
- libvirt also adds rules for a network with no `<ip>` element. They reject routed traffic of that bridge and accept the traffic inside it.
- Frames through Open vSwitch do not pass iptables. These rules do not touch a tap device or a plain NIC on a lab switch.
- Frames through a Linux bridge pass iptables when the kernel has the module `br_netfilter` and `net.bridge.bridge-nf-call-iptables` is 1.

For a Linux bridge with `br_netfilter`, this rule accepts the frames inside the bridge:

Not tested.

```
sudo iptables -I DOCKER-USER -i virbr5 -o virbr5 -j ACCEPT
```

## What mn -c removes

`mn -c` removes the lab without an id, `mn -c --lab <id>` the lab with that id, and `mn -c --all` each lab. [Clean up a stopped lab](../README-beta.md#clean-up-a-stopped-lab) has the details. For the lab without an id, the cleanup removes these objects:

- The Open vSwitch bridges with the mark of Containernet.
- The interfaces with names of the form `<text>-eth<number>`.
- The veth pairs `cnxv<n>a` and `cnxv<n>b`.
- The containers with the label `com.containernet`, with their anonymous volumes.
- The marked workload cgroups, including integrated VM processes, and the temporary VM files.

For a lab with an id, it removes the Open vSwitch bridges and containers with the mark of that lab, and each interface in the device group of the lab, also the veth pairs `<id>.cnxv<n>a` and `<id>.cnxv<n>b`.

`mn -c` keeps tap devices, other Open vSwitch bridges, libvirt networks and the devices `vmnet<n>` and `vboxnet<n>`. The device that `addExternal()` attaches never gets the device group of a lab, so it stays too.

## Limits

- The example `vmnet.py` uses IPv4 only. [internetinabox.md](internetinabox.md) describes a lab with IPv4 and IPv6 on three libvirt networks.
- `addExternal()` provides network access only. For a guest that boots with the lab, use [`addVM()`](#native-vm-nodes).
