# Native VM design experiments

The experiments used fresh x86-64 VMs with CPU passthrough and nested
KVM. Each ran Cloud Hypervisor v55.0 with CLOUDHV.fd ch-1e1b96f126,
two vCPUs and 1024 MiB per guest. The guest disk was an independent
copy of the Debian 13 generic amd64 cloud image (20261209-2687).
The separate serial check used the Ubuntu 24.04 server cloud image.

| Outer system | Kernel | Guest boot | Forwarding | Guest agent | NIC removal |
| --- | --- | --- | --- | --- | --- |
| Ubuntu 24.04 | 6.8 | pass | pass | pass | pass |
| Ubuntu 26.04 | 7.0 | pass | pass | pass | pass |
| Debian 13 | 6.12 | pass | pass | pass | pass |
| Kali Linux | 7.2 | pass | pass | pass | pass |

## Procedure and observations

1. Check access to KVM in each outer VM. Boot two copies concurrently
   in separate network namespaces. Verify the process with
   `ip netns identify` and inspect both tap devices with `ip link`.
   A multiqueue tap failed with the default virtio queue count.
   Use a single queue pair and a regular tap.
2. Put the veth peer in a Docker network namespace. On the VM end and
   its tap set MTU 1400, add clsact and redirect all ingress frames
   with matchall and mirred to the other device's egress. Ping worked
   both ways. A guest client sent a payload to a container echo server
   and received the same bytes over both TCP and UDP.
3. Apply netem on the VM veth root with 100 ms delay and 1 Mbit/s
   rate. The mean round trip for a 1300-byte ping rose from under
   1 ms to 111–112 ms. A burst of 40 replies took about 0.41 s.
   Replacing the root with 100% loss stopped replies. After deleting
   the root, taking the veth down and up stopped and restored replies
   with the same filters.
4. Connect to the serial socket and send a carriage return. Debian
   presented a login prompt. Ubuntu with a configured NIC accepted a
   login name and prompted for a password. The Ubuntu run without
   a NIC timed out after 100 seconds. On Debian, use cloud-init to start
   qemu-ga 10.0.13 with vsock-listen on 3:9000. Send CONNECT 9000
   on the host socket, then guest-ping, guest-exec and guest-exec-status.
   Both guests returned kernel and address output and exit code 23.
   The agent can answer before the login prompt appears.
5. Write a marker to the first disk. The second guest could not see
   it. Use vm.add-net with a second tap and a known MAC, then
   vm.remove-device with its id. The address appeared and disappeared
   in the guest's link list. The device also left the API device tree.
6. Write and read a nonvolatile UEFI test variable. Send the ACPI power
   button request and start a fresh hypervisor with the same writable
   disk and a new NoCloud instance id. The disk marker survived and the
   variable disappeared. The original image retained its SHA-512.

## Windows guest agent

On Ubuntu 24.04, boot a prepared Windows Server 2025 Standard Evaluation
Core disk with two vCPUs, 4096 MiB RAM and the default UEFI boot path.
The virtio-win QEMU Guest Agent 110.2.3 rejected `vsock-listen`.
With [the service on COM1](vm-integration.md#windows-guest-commands),
fresh Cloud Hypervisor processes reached `ready` in 11–16 seconds
without a guest NIC. The service ran as SYSTEM.

The agent returned two stdout lines, separate stderr and status 23.
A longer command returned 18,000 bytes. After an incomplete request,
20 consecutive reconnects synchronized and answered guest-ping.
Three concurrent calls returned their own output.

On the first Cloud Hypervisor boot of a QEMU-prepared Server Core disk,
Service Control Manager logged events 7009 and 7000 for `qemu-ga`.
Just afterward, `C:\Windows\INF\setupapi.dev.log` recorded the start
of installation for `ACPI\PNP0501\0`. QEMU had exposed `ACPI\PNP0501\1`.
Windows called both ports COM1. After a
[clean shutdown and restart on the same disk](vm-integration.md#moving-a-windows-image-from-qemu-to-cloud-hypervisor),
the agent answered in 13 seconds.

On Windows Server 2025 Standard Evaluation with Desktop Experience,
the first boot after moving the disk from QEMU to Cloud Hypervisor
did not answer on COM1 within 135 seconds. After a clean shutdown
and restart, the agent answered in 15 seconds. Explorer and the
taskbar started, and a signed-in user could open a window on the
640 × 480 desktop. A virtio adapter reached a Mininet host.

To test COM1 recovery, disconnect after sending `{"execute":"guest-pi`
without a newline. With the reset byte immediately followed by the sync
request, the first reconnect timed out. Putting the reset byte on its
own line let the first reconnect complete.

### Windows file transfers over COM1

On Server Core, both backends timed out on a 64 KiB `guest-file-write`.
A padded `guest-sync` also failed. QEMU's UART trace showed the entire
5,560-byte request, but the agent received only the first 4,096 bytes.
On Cloud Hypervisor, Windows recorded 79,442 receive buffer overruns
during the large write. The file position stayed at zero.

The failure depends on the size of a burst. A 2 KiB write expands to
2,732 bytes of base64 plus the JSON envelope. Both backends transferred
262,400 bytes in 129 writes and returned identical data on download.
The test allowed 240 seconds per direction. A separate Cloud Hypervisor
test verified 300 two-byte writes to a single open file.

### COM1 during UEFI boot

QEMU can report the VM running while OVMF still accepts keyboard
input on the serial port. To isolate the firmware, start QEMU with
OVMF under nested KVM, with VGA, one ISA serial socket, no disks and
`-trace enable=serial_read`. Send repeated `guest-sync-delimited`
requests on the socket. Inspect reads of UART register zero.

On Ubuntu 24.04 and 26.04, Debian 13 and Kali, the trace contained
the request bytes at the default address, `0x3f8`. Repeating with
`-global isa-serial.iobase=0x3e8` produced no UART reads. OVMF looks
for its two ISA consoles at `0x3f8` and `0x2f8`. QEMU publishes the
actual address through ACPI independently of the port number.

On a Server Core disk, pause the vCPUs when OVMF reports loading
the boot entry. With the default address, sending the first probe
eight seconds later and resuming the vCPUs left Windows Boot Manager
waiting for keyboard input. The trace showed the sync requests and
the guest agent could not start.

With the relocated UART, Windows reported COM1 at `0x3e8–0x3ef` on
IRQ 4. Pausing the vCPUs for twelve seconds while the host probed the
port still allowed unattended boot. The unchanged agent service
answered ten reconnects and returned command output and exit code 23.

## Windows command timeouts

Before the guest helper was added, a command and its child both wrote
files after the host timed out. With `cnet-timeout.exe`, both started
and neither completed its delayed write. This held for shell commands
and argument lists on Windows Server 2025 Core and Desktop Experience.

To repeat the check, use a running [prepared Windows guest](vm-integration.md#windows-guest-commands)
named `vm`. Each process writes a file immediately and would append a
second line about six seconds later. The timeout is three seconds.

```python
from time import sleep
from uuid import uuid4

prefix = 'C:\\Windows\\Temp\\' + uuid4().hex

def delayed(name):
    file = prefix + name
    return f'echo started>{file}&ping -n 7 127.0.0.1 >nul&echo late>>{file}'

child = 'start "" /b cmd.exe /d /s /c "' + delayed('child') + '"'
try:
    try:
        vm.pexec(child + '\r\n' + delayed('parent'), timeout=3)
    except TimeoutError:
        pass
    else:
        raise AssertionError('Expected a timeout')
    sleep(7)
    for name in ('parent', 'child'):
        assert vm.cmd('type ' + prefix + name).strip() == 'started'
finally:
    vm.cmd('del ' + prefix + 'parent ' + prefix + 'child')
```

## QEMU/KVM and Cloud Hypervisor resource use

Headless QEMU used 30 to 33 MiB more memory per VM outside the guest
RAM mappings than Cloud Hypervisor. Adding the display and VNC server
cost another 7 to 8 MiB without a connected viewer. Cloud Hypervisor
reached the Windows agent sooner. QEMU had higher median TCP throughput
on all three guest images.

The table gives medians of three launches through `net.addVM()` on
Ubuntu 24.04 under nested KVM. Each guest used two vCPUs, one VirtIO
NIC and a disposable copy of the same prepared image for its OS.
These measurements predate the switch to qcow2 overlays.
Debian 13.8 used 1 GiB RAM and qcow2. Windows Server 2025 Standard
Evaluation used 4 GiB RAM and raw disks. Both Windows editions stayed
at the sign-in screen. QEMU 8.2.2 ran directly with OVMF. Cloud
Hypervisor v55.0 used CLOUDHV.fd. For each guest the three rounds
rotated which configuration ran first. The VNC runs enabled the
display, checked the RFB greeting and disconnected before sampling.

| Guest | Provider | VMM only (MiB) | Total PSS (MiB) | Boot (s) | Start (s) | CPU (%) | SHA-256 (s) | TCP (Mbit/s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Debian | Cloud Hypervisor | 7.5 | 453 | 19.4 | 19.9 | 1.6 | 2.53 | 1429 |
| Debian | QEMU | 40.7 | 487 | 19.9 | 20.4 | 2.2 | 2.53 | 10592 |
| Debian | QEMU with VNC | 47.7 | 507 | 19.2 | 19.7 | 2.5 | 2.53 | 9751 |
| Server Core | Cloud Hypervisor | 6.4 | 4094 | 15.3 | 28.3 | 135.4 | 4.13 | 770 |
| Server Core | QEMU | 35.9 | 4072 | 20.8 | 32.7 | 179.5 | 5.77 | 895 |
| Server Core | QEMU with VNC | 43.6 | 3927 | 27.1 | 39.8 | 180.3 | 9.65 | 911 |
| Desktop Experience | Cloud Hypervisor | 6.3 | 4091 | 21.6 | 49.7 | 137.6 | 3.69 | 775 |
| Desktop Experience | QEMU | 36.0 | 4104 | 23.2 | 50.3 | 179.2 | 4.74 | 1057 |
| Desktop Experience | QEMU with VNC | 43.7 | 3918 | 32.1 | 57.3 | 172.1 | 9.89 | 886 |

- **VMM only** is the hypervisor process's proportional set size
  (PSS) minus the PSS of its guest RAM mappings. We read `/proc/PID/smaps`
  after the CPU sample. The writable mappings of at least 256 MiB
  summed to the configured guest RAM in every run. The VMMs reported zero swap use.
  **Total PSS** includes resident guest pages, which vary with guest
  activity. Neither number includes all kernel, cache or lab costs.
- **Boot** runs from hypervisor launch to guest-agent readiness.
  **Start** begins at `net.start()` and includes copying the disk.
  These measurements predate the [COM1 change](#com1-during-uefi-boot).
  At the time QEMU delayed the first Windows probe by eight seconds,
  overlapping boot. Linux used virtio-serial on QEMU and vsock on Cloud
  Hypervisor.
- **CPU** measures process CPU time over ten seconds, beginning 15 seconds
  after readiness on Linux and 65 seconds on Windows. One full core
  is 100%. Windows was still busy with background work. These values
  include guest activity and cannot establish steady-state idle overhead.
- **SHA-256** times hashing 1 GiB of zeros in memory inside the guest.
  **TCP** times a single 64 MiB transfer to a directly linked Mininet
  host at the receiver. Compare within an OS. Linux used Python and
  Windows used PowerShell with .NET. Short transfers and post-boot
  activity make these throughput samples sensitive to scheduling.
