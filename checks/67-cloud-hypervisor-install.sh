#!/bin/bash
# Check the installed binary and firmware, repeated installation and checksum rejection.
. "$CHECKS/lib.sh"
[ "$(uname -m)" = x86_64 ] || skip "Cloud Hypervisor needs x86-64"
play=("${PLAY[@]}" ansible/install.yml --tags cloud-hypervisor)
pin() { sed -n "s/^    $1: //p" ansible/install.yml; }
verify() {
    echo "$(pin cloud_hypervisor_sha256)  /usr/local/bin/cloud-hypervisor
$(pin cloudhv_sha256)  /usr/local/share/cloud-hypervisor/CLOUDHV.fd" | sha256sum -c - || fail "wrong VM assets"
    cloud-hypervisor --version | grep -F "$(pin cloud_hypervisor_version)" || fail "wrong version"
}
verify
"${play[@]}" > "$CHECK_DIR/repeat" 2>&1 || { cat "$CHECK_DIR/repeat"; fail "repeat install"; }
grep -E 'changed=0\b' "$CHECK_DIR/repeat" || fail "repeat install changed files"
if [ ! -c /dev/kvm ]; then
    grep -F 'WARNING: addVM' "$CHECK_DIR/repeat" || fail "missing KVM warning"
fi
for key in cloud_hypervisor_sha256 cloudhv_sha256; do
    download "$CHECK_DIR/bad" "${play[@]}" -e "$key=$(printf '%064d' 1)" && fail "accepted wrong $key"
    grep -i 'checksum.*match' "$CHECK_DIR/bad" || { cat "$CHECK_DIR/bad"; fail "no checksum diagnostic"; }
    verify
done
pass "both VM assets verified and unchanged"
