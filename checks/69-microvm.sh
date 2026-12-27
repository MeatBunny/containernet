#!/bin/bash
# Convert a local Docker image and boot two microVMs with private disk overlays.
. "$CHECKS/lib.sh"
[ "$(uname -m)" = x86_64 ] || skip "microVMs need x86-64"
[ "$ENGINE" = docker ] || skip "the image converter uses Docker"
assets=/usr/local/share/containernet/microvm
root test -d "$assets" || skip "converted guests require the microvm=true playbook option"
pin=$(sed -n 's/^    microvm_sha256: //p' ansible/install.yml)
echo "$pin  $assets/SHA256SUMS" | root sha256sum -c - || fail "wrong microVM manifest"
root sh -ec 'cd "$1"; sha256sum -c SHA256SUMS' sh "$assets" || fail "installed microVM assets"
trap clean_mn EXIT

echo "== Convert one local image without running it"
image="$CHECK_DIR/guest.raw"
convert() { root util/prepare-microvm containernet_example:debian13 "$image"; }
convert || fail "ext4 conversion"
convert && fail "replaced an existing image"
[ -c /dev/kvm ] || skip "microVM boot needs nested KVM"

echo "== Boot two guests, exchange traffic and check private writes"
root python3 -u - "$image" <<'PY' || fail "converted microVM"
import hashlib
from pathlib import Path
import shutil
import sys
from time import monotonic
from unittest.mock import patch

from mininet.net import Containernet
from mininet.node import OVSBridge
from mininet.vm import MicroVM

image = Path(sys.argv[1])


def digest():
    with image.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').digest()


before = digest()
net = Containernet(controller=None, switch=OVSBridge, dockerNetMode='none')
try:
    switch = net.addSwitch('s1')
    first = net.addMicroVM('m1', rootfs=image)
    # No link reaches this gateway: the guest refuses the route and still starts
    other = net.addMicroVM('m2', rootfs=image, defaultRoute='via 192.0.2.1')
    peer = net.addDocker('d1', dimage='containernet_example:debian13')
    net.addLink(first, switch, params1={'mtu': 1400})
    net.addLink(other, switch)
    net.addLink(peer, switch)
    net.addLink(other, net.addHost('h6', ip='2001:db8::2/64'), params1={'ip': '2001:db8::1/64'})
    start = monotonic()
    net.start()
    # The last guest just got its IPv6 address
    result = other.pexec('ping -n -c1 -W2 2001:db8::2')
    print('IPv6', result)
    assert result[2] == 0
    assert not other.cmd('ip route show default').strip()
    folders = [node.directory for node in (first, other)]
    for node in (first, other):
        print(node.name, node.guestInterfaces(), node.cmd('cat /etc/os-release'))
        assert node.cmd('hostname').strip() == node.name
        assert node.pexec('curl --version')[2] == 0
        assert node.cmd('command -v ip').strip() in ('/usr/sbin/ip', '/usr/bin/ip', '/sbin/ip', '/bin/ip')
        assert node.pexec('ip -br address')[2] == 0
        assert node.disk.overlay and node.disk.kind == 'qcow2'
        assert node.IP() + '/8' in node.guestInterfaces(node.defaultIntf())['addresses']
        assert node.pexec('ping -n -c1 -W2 ' + peer.IP())[2] == 0
    print('Two guests responding after', monotonic() - start, 'seconds')
    assert first.pexec('ping -n -c1 -W2 ' + other.IP())[2] == 0
    assert first.cmd('cat /sys/class/net/eth0/mtu').strip() == '1400'
    # Image commands still take precedence for users, even when unsuitable for lab setup.
    assert first.pexec('for tool in sh ip mv rm ln; do /bin/ln -s /bin/false /usr/local/bin/$tool || exit 1; done')[2] == 0
    assert first.pexec('ip -br address')[2] == 1
    source = image.parent / 'input'
    source.write_bytes(bytes(range(256)) * 2048)
    first.copyTo(source, '/private')
    assert other.pexec('test ! -e /private')[2] == 0
    first.copyFrom('/private', image.parent / 'result')
    assert source.read_bytes() == (image.parent / 'result').read_bytes()
    extra = net.addLink(first, net.addHost('h1'), params1={'ip': '10.1.1.1/24'})
    print('Hotplug', first.guestInterfaces())
    assert '10.1.1.1/24' in first.guestInterfaces(extra.intf1)['addresses']
    net.removeLink(extra)
    assert len(first.guestInterfaces()) == 1
    # The guest must power itself off: no forced stop.
    with patch.object(first.process, 'terminate', side_effect=AssertionError('forced stop')):
        assert net.removeVM(first) and not folders[0].exists()
    assert other.pexec('ping -n -c1 -W2 ' + peer.IP())[2] == 0
finally:
    net.stop()
assert all(not folder.exists() for folder in folders)
assert before == digest()

# A damaged kernel halts the CPU before its console starts: the boot timeout shows the reason
assets = image.parent / 'assets'
shutil.copytree(MicroVM.assets, assets)
with (assets / 'kernel').open('r+b') as kernel:
    kernel.seek(kernel.seek(0, 2) // 2)
    kernel.write(bytes(4096))
net = Containernet(controller=None)
with patch.object(MicroVM, 'assets', assets), patch('mininet.vm.error') as error:
    try:
        net.addMicroVM('m3', rootfs=image, bootTimeout=20)
        net.start()
        raise AssertionError('the damaged kernel started')
    except TimeoutError:
        shown = ''.join(call.args[0] for call in error.mock_calls)
    finally:
        net.stop()
print(shown)
assert 'System halted' in shown and 'KVM halt_exits' in shown
# The size and the hash tell a damaged file from damaged memory of the guest
data = (assets / 'kernel').read_bytes()
assert '%d bytes, SHA-256 %s' % (len(data), hashlib.sha256(data).hexdigest()) in shown
PY
pass "ext4 conversion, microVM boot, traffic, hotplug, files and disk isolation"
