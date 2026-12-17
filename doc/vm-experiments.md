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
