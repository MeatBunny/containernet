#!/bin/bash
# Check the installed binary and firmware, repeated installation, checksum rejection and the retries of both downloads.
. "$CHECKS/lib.sh"
[ "$(uname -m)" = x86_64 ] || skip "Cloud Hypervisor needs x86-64"
. /etc/os-release
qemu=qemu-system-x86_64 code=/usr/share/OVMF/OVMF_CODE_4M.fd
[ "$ID" != rocky ] || qemu=/usr/libexec/qemu-kvm code=/usr/share/edk2/ovmf/OVMF_CODE.fd
play=("${PLAY[@]}" ansible/install.yml --tags qemu,cloud-hypervisor)
pin() { sed -n "s/^    $1: //p" ansible/install.yml; }
verify() {
    qemu-img --version || fail "missing qemu-img for disposable disks"
    "$qemu" -accel help | grep -x kvm || fail "missing QEMU/KVM"
    for file in "$code" "${code/CODE/VARS}"; do
        test -s "$file" || fail "missing $file"
    done
    echo "$(pin cloud_hypervisor_sha256)  /usr/local/bin/cloud-hypervisor
$(pin cloudhv_sha256)  /usr/local/share/cloud-hypervisor/CLOUDHV.fd" | sha256sum -c - || fail "wrong VM assets"
    cloud-hypervisor --version | grep -F "$(pin cloud_hypervisor_version)" || fail "wrong version"
}
verify
"${play[@]}" > "$CHECK_DIR/repeat" 2>&1 || { cat "$CHECK_DIR/repeat"; fail "repeat install"; }
grep -E 'changed=0\b' "$CHECK_DIR/repeat" || fail "repeat install changed files"
for key in cloud_hypervisor_sha256 cloudhv_sha256; do
    download "$CHECK_DIR/bad" "${play[@]}" -e "$key=$(printf '%064d' 1)" && fail "accepted wrong $key"
    grep -i 'checksum.*match' "$CHECK_DIR/bad" || { cat "$CHECK_DIR/bad"; fail "no checksum diagnostic"; }
    grep 'Download.*(1 retries left)' "$CHECK_DIR/bad" || { cat "$CHECK_DIR/bad"; fail "no retry of the download"; }
    verify
done
pass "both VM assets verified and unchanged"
