#!/bin/bash
# Boot two native guests, exercise traffic and hotplug, then recover an interrupted lab.
. "$CHECKS/lib.sh"
[ "$(uname -m)" = x86_64 ] || skip "native VMs need x86-64"
[ -c /dev/kvm ] || skip "native VM check needs nested KVM"
trap clean_mn EXIT

echo "== Download and verify the guest image and the guest-only package"
fetch() {
    download "$CHECK_DIR/fetch" python3 -c 'from urllib.request import urlretrieve
import socket
import sys
socket.setdefaulttimeout(60)
urlretrieve(sys.argv[1], sys.argv[2])' "$1" "$CHECK_DIR/$2" ||
        { cat "$CHECK_DIR/fetch"; fail "download of $2"; }
    echo "$3  $CHECK_DIR/$2" | "$4" -c - || fail "checksum of $2"
}
fetch https://cloud.debian.org/images/cloud/trixie/20261209-2687/debian-13-generic-amd64-20261209-2687.qcow2 base \
    57c43b80ddfa1d097bbc97d4cade1b13e6804bbd292e529354a5abe492e43a4f9b215f38ec6229cd517621caa2970fba7905a3df5b7869de26faa42e5ad77795 sha512sum
# qemu-guest-agent for Debian 13 amd64
fetch https://snapshot.debian.org/file/fae9bf7300dda2f58f7b7e59941f20bfb25d324f agent.deb \
    7d7d6be6a52d6ea21eabdb78f686e4bb886f933171d33f5f3cf3cf2390343abd sha256sum

cat > "$CHECK_DIR/guest.py" <<'PY'
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from mininet.cli import CLI
from mininet.control import run
from mininet.link import TCLink
from mininet.net import Containernet
from mininet.vm import seedFiles, vmLabs, writeFatDisk

work = Path(__file__).parent
image = work / 'base'
mac = '02:00:00:00:00:01'
# test_checks.py keeps the picture of the screen after a boot timeout.
tempfile.tempdir = str(work)


def checksum():
    with image.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def lab():
    return Containernet(controller=None, dockerNetMode='none')


def prepare():
    # Install the agent inside a persistent test guest without Internet access.
    # Keep the vsock service out of the shared base so each Cloud Hypervisor seed must start it.
    files = seedFiles('prep', [dict(id='nic0', mac=mac, ip='10.0.0.1/24', mtu=1400)], backend='qemu')
    config = json.loads(files['user-data'].split(b'\n', 1)[1])
    config['runcmd'].insert(0, 'mount -o ro /dev/vdb /mnt && dpkg-deb -x /mnt/agent.deb / && umount /mnt')
    files['user-data'] = b'#cloud-config\n' + json.dumps(config).encode()
    files['agent.deb'] = (work / 'agent.deb').read_bytes()
    seed = work / 'seed'
    writeFatDisk(seed, files)
    net = lab()
    try:
        vm = net.addVM('prep', image, backend='qemu', persistent=True, seed=seed, agent=True, mac=mac)
        assert vm.backend == 'qemu'
        net.addLink(vm, net.addHost('h0'))
        net.start()
        print(vm.cmd('uname -a'))
        assert vm.pexec('touch /persistent')[2] == 0
    finally:
        net.stop()


def echo(peer, vm, kind):
    # A Python server in the Docker host's network namespace.
    server = f'import socket;s=socket.socket(2,socket.SOCK_{kind});s.bind(("10.0.0.3",8111));'
    if kind == 'STREAM':
        server += 's.listen();print("ready");c,a=s.accept();c.sendall(c.recv(5))'
    else:
        server += 'print("ready");b,a=s.recvfrom(5);s.sendto(b,a)'
    proc = subprocess.Popen(['nsenter', '-t', str(peer.pid), '-n', sys.executable, '-u', '-c', server],
                            stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline().strip() == b'ready'
        client = f'import socket;s=socket.socket(2,socket.SOCK_{kind});s.settimeout(5);'
        client += 's.connect(("10.0.0.3",8111));s.sendall(b"hello");print(s.recv(5).decode())'
        result = vm.pexec(['python3', '-c', client])
        print(kind, result)
        assert result == ('hello\n', '', 0) and proc.wait(timeout=5) == 0
    finally:
        proc.kill()
        proc.wait()


def guestFiles(vm):
    print('== Binary file transfer', vm.backend)
    source = work / 'input file'
    destination = work / ('output ' + vm.backend)
    guest = '/tmp/test file'
    source.write_bytes(bytes(range(256)) * 1025)
    vm.copyTo(source, guest)
    vm.copyFrom(guest, destination)
    assert destination.read_bytes() == source.read_bytes()
    source.write_bytes(b'')
    try:
        vm.copyTo(source, guest)
        raise AssertionError('replaced an existing guest file')
    except RuntimeError:
        pass
    vm.copyFrom(guest, destination, overwrite=True)
    assert destination.read_bytes() == bytes(range(256)) * 1025
    vm.copyTo(source, guest, overwrite=True)
    vm.copyFrom(guest, destination, overwrite=True)
    assert destination.read_bytes() == b''


def guestLinks(net, vm, spare, host):
    print('== Guest addressing and rollback', vm.backend)
    settings = dict(ip='10.1.0.1/24', mtu=1350)
    with patch.object(vm, '_configureNIC', side_effect=RuntimeError('guest refusal')):
        try:
            net.addLink(vm, spare, params1=settings)
            raise AssertionError('ignored guest configuration failure')
        except RuntimeError as exc:
            assert 'guest refusal' in str(exc)
    assert not net.linksBetween(vm, spare) and 'tap1' not in vm.netCmd('ip link')
    peer = net.addLink(host, spare, params1={'ip': '10.1.0.2/24'})
    for _ in range(2):
        extra = net.addLink(spare, vm, params2=settings)
        intf = extra.intf2
        assert '10.1.0.1/24' in vm.guestInterfaces(intf)['addresses']
        assert host.pexec('ping -c1 -W2 10.1.0.1')[2] == 0
        vm.setIP('10.1.0.3/24', intf=intf)
        addresses = vm.guestInterfaces(intf.name)['addresses']
        assert '10.1.0.3/24' in addresses and '10.1.0.1/24' not in addresses
        assert host.pexec('ping -c1 -W2 10.1.0.3')[2] == 0
        net.removeLink(extra)
        assert intf.name not in vm.guestInterfaces()
    print('== IPv6 addresses ready at once', vm.backend)
    peer.intf1.setIP('2001:db8::2/64', overwrite=False)
    extra = net.addLink(spare, vm, params2={'ip': '2001:db8::1/64'})
    # The host has the last address too
    for address in '2001:db8::1', '2001:db8::3', '2001:db8::2':
        vm.setIP(address + '/64', intf=extra.intf2)
        result = vm.pexec(f'ping -n -I {address} -c1 -W2 2001:db8::2')
        print(address, result)
        assert result[2] == 0
    net.removeLink(extra)
    net.removeLink(peer)
    first = vm.guestInterfaces(vm.defaultIntf())
    assert first['mac'] == mac and '10.0.0.1/24' in first['addresses']


def exercise(backend, second):
    before = checksum()
    net = lab()
    try:
        vm = net.addVM('vm1', image, ip='10.0.0.1/24', mac=mac, backend=backend, gui=backend == 'qemu')
        options = {} if second == 'cloud-hypervisor' else dict(backend=second)
        other = net.addVM('vm2', image, ip='10.0.0.2/24', defaultRoute='via 10.0.0.4', **options)
        assert other.backend == second
        peer = net.addDocker('d1', dimage='containernet_example:debian13', ip='10.0.0.3/24')
        host = net.addHost('h1', ip='10.0.0.4/24')
        switch = net.addSwitch('s1', failMode='standalone')
        spare = net.addSwitch('s2', failMode='standalone')
        link = net.addLink(vm, switch, cls=TCLink, params1={'mtu': 1400})
        for node in (other, peer, host):
            net.addLink(switch, node)
        nat = net.addNAT(inNamespace=True, ip='10.0.0.5/24')
        net.start()
        assert f'default via {nat.IP()} ' in vm.cmd('ip route show default')
        assert 'default via 10.0.0.4 ' in other.cmd('ip route show default')
        vm.setDefaultRoute('via 10.0.0.4')
        assert 'default via 10.0.0.4 ' in vm.cmd('ip route show default')
        assert not vm.netCmd('ip route show default')
        folders = [vm.directory, other.directory]
        groups = {Path(node.cgroupPath) for node in (vm, other, host)}
        assert len(groups) == 3 and peer.cgroupPath is switch.cgroupPath is None
        for node in vm, other:
            expected = '0::/' + str(Path(node.cgroupPath).relative_to('/sys/fs/cgroup'))
            # The launcher waits outside the guest's PID namespace.
            pid = str(node.process.pid)
            launcher = Path('/proc', pid)
            assert (launcher / 'cgroup').read_text().strip() == expected
            child, = (launcher / 'task' / pid / 'children').read_text().split()
            hypervisor = Path('/proc', child)
            assert (hypervisor / 'exe').samefile(node.executable)
            for task in (hypervisor / 'task').iterdir():
                try:
                    assert (task / 'cgroup').read_text().strip() == expected
                except (FileNotFoundError, ProcessLookupError):
                    assert not task.exists()
        if backend == 'qemu':
            with socket.socket(socket.AF_UNIX) as viewer:
                viewer.settimeout(3)
                viewer.connect(str(vm.vncSocket))
                assert viewer.recv(12, socket.MSG_WAITALL).startswith(b'RFB ')
        assert other.vncSocket is None
        print('VM namespaces', vm.pid, other.pid, vm.netCmd('ip -br link'))
        assert vm.netCmd('readlink /proc/self/ns/net') != other.netCmd('readlink /proc/self/ns/net')
        assert '10.0.0.1' not in link.intf1.ipAddr()
        assert vm.pexec('test -f /persistent && touch /private')[2] == 0
        assert other.pexec('test -f /persistent && test ! -e /private')[2] == 0
        guestFiles(vm)
        assert vm.pexec('echo first; echo second; echo error >&2; exit 23') == ('first\nsecond\n', 'error\n', 23)
        vm.sendCmd('uname -s')
        assert vm.waitOutput() == 'Linux\n'
        vm.sendCmd('sleep 3 && touch /late-interrupt')
        time.sleep(.3)
        vm.sendInt()
        vm.waitOutput()
        assert vm.lastExitCode != 0
        reader, writer = socket.socketpair()
        with reader, writer, reader.makefile() as stdin:
            cli = CLI(net, stdin=stdin, script='/dev/null')
            cli.serving = True
            assert run(cli, 'vm1 sleep 2 && touch /late-timeout', 1)[1] == 124
            assert run(cli, 'vm1 exit 7', 2)[1] == 7
        time.sleep(2)
        assert vm.pexec('test ! -e /late-interrupt && test ! -e /late-timeout')[2] == 0
        try:
            vm.cmd('sleep 10', timeout=.3)
            raise AssertionError('missing command timeout')
        except TimeoutError:
            pass
        print(vm.cmd('ip addr'))
        assert 'mtu 1400' in vm.cmd('ip link')
        assert net.ping([vm, peer, host, other], timeout=2) == 0
        for kind in ('STREAM', 'DGRAM'):
            echo(peer, vm, kind)
        for state in ('down', 'up'):
            net.configLinkStatus('vm1', 's1', state)
            assert (vm.pexec('ping -c2 -W1 10.0.0.3')[2] == 0) == (state == 'up')
        link.intf1.config(loss=100)
        assert vm.pexec('ping -c2 -W1 10.0.0.3')[2] != 0
        link.intf1.config(bw=1, delay='60ms')
        start = time.monotonic()
        out, err, code = vm.pexec('ping -n -c40 -i .002 -W2 -s 1300 10.0.0.3')
        elapsed = time.monotonic() - start
        print(out, err, elapsed)
        assert code == 0 and elapsed >= .35 and float(out.split('min/avg/max/')[1].split('=')[1].split('/')[0]) >= 50

        print('== Hotplug and rollback')
        for _ in range(2):
            extra = net.addLink(spare, vm)
            address = extra.intf2.mac
            for _ in range(30):
                if address in vm.cmd('ip link'):
                    break
                time.sleep(.1)
            assert address in vm.cmd('ip link')
            net.removeLink(extra)
            assert address not in vm.cmd('ip link')
        method = '_qmp' if backend == 'qemu' else '_api'
        api = getattr(vm, method)

        def failed(operation, *args, **kwargs):
            if operation in ('add-net', 'device_add'):
                raise RuntimeError('test refusal')
            return api(operation, *args, **kwargs)

        with patch.object(vm, method, failed):
            try:
                net.addLink(vm, spare)
                raise AssertionError('accepted failed hotplug')
            except RuntimeError as exc:
                assert 'test refusal' in str(exc)
        assert not net.linksBetween(vm, spare) and 'tap1' not in vm.netCmd('ip link')
        assert not subprocess.check_output(['ovs-vsctl', 'list-ports', 's2']).strip()
        net.removeLink(net.addLink(vm, spare))
        guestLinks(net, vm, spare, host)
        # The guest must power itself off: no forced stop.
        start = time.monotonic()
        with patch.object(other.process, 'terminate', side_effect=AssertionError('forced stop')):
            assert net.removeVM(other) and 'vm2' not in net
        print('Removal of vm2 with its power-off took %.1f s' % (time.monotonic() - start))
        assert not Path(other.cgroupPath).exists() and Path(vm.cgroupPath).exists()
        vm.process.kill()
        vm.process.wait(timeout=5)
        try:
            vm.cmd('hostname')
            raise AssertionError('guest crash ignored')
        except RuntimeError as exc:
            assert 'exited' in str(exc)
        print('== Boot the crashed guest again on the same link')
        vm.shutdown()
        vm.start()
        folders.append(vm.directory)
        assert net.ping([vm, host], timeout=2) == 0
    finally:
        net.stop()
        net.stop()
    assert not any(group.exists() for group in groups)
    assert not any(folder.exists() for folder in folders)
    assert checksum() == before


def externalCleanup(backend):
    print('== External cleanup with a live manager', backend)
    before = checksum()
    net = Containernet(controller=None, lab='vm')
    try:
        vm = net.addVM('vm1', image, seed=False, backend=backend)
        net.addLink(vm, net.addHost('h1'))
        net.start()
        folder, group = vm.directory, Path(vm.cgroupPath)
        assert folder.exists() and group.exists()
        subprocess.run(['mn', '-c', '--lab', net.lab], check=True)
        assert not folder.exists() and not group.exists()
        if backend == 'qemu':
            assert net.removeVM(vm) and not vm.taps
    finally:
        net.stop()
    net.stop()
    assert vm.shell is vm.process is vm.directory is None
    assert checksum() == before
    Containernet(controller=None, lab=net.lab).stop()


def interrupt(backend):
    net = lab()
    vm = net.addVM('vm3', image, seed=False, backend=backend)
    net.start()
    with vm.serial(timeout=3):
        print('Serial socket connected')
    try:
        vm.cmd('hostname')
        raise AssertionError('prepared guest unexpectedly accepted commands')
    except RuntimeError as exc:
        assert 'qemu-ga' in str(exc)
    (work / 'group').write_text(vm.cgroupPath)
    (work / 'left').write_text(str(vm.directory))
    os._exit(0)


if len(sys.argv) > 1:
    interrupt(sys.argv[1])
print('== Prepare a persistent guest')
prepare()
base = image
raw = work / 'base.raw'
subprocess.run(['qemu-img', 'convert', '-f', 'qcow2', '-O', 'raw', base, raw], check=True)
for image, first, second in [(base, 'qemu', 'cloud-hypervisor'), (raw, 'cloud-hypervisor', 'qemu')]:
    print('== Boot two overlays', image, first, second)
    exercise(first, second)
    externalCleanup(first)
print('== Recover a stopped lab driver without disturbing another hypervisor')
with subprocess.Popen(['/usr/local/bin/cloud-hypervisor', '--api-socket', 'path=' + str(work / 'foreign'),
                       '--firmware', '/usr/local/share/cloud-hypervisor/CLOUDHV.fd',
                       '--console', 'off'], stdin=subprocess.DEVNULL) as foreign:
    try:
        for backend in ('qemu', 'cloud-hypervisor'):
            subprocess.run([sys.executable, __file__, backend], check=True)
            assert foreign.poll() is None and (work / 'foreign').is_socket()
            with base.open('rb') as disk:
                try:
                    fcntl.flock(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    raise AssertionError('lost base lock when the lab driver exited')
                except BlockingIOError:
                    pass
                subprocess.run(['mn', '-c'], check=True)
                fcntl.flock(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert foreign.poll() is None
            assert not Path((work / 'group').read_text()).exists()
            assert not Path((work / 'left').read_text()).exists() and '' not in vmLabs()
    finally:
        foreign.kill()
PY
root python3 -u "$CHECK_DIR/guest.py" || fail "native VM node"
pass "VM boot, disk isolation, commands, traffic, hotplug and cleanup"
