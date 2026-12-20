#!/bin/bash
# dl_error finds the apt messages of a mirror in sync, of a pool file that the mirror lacks and of failed index files, also inside a docker build or an Ansible task, and finds no download error in a wrong package name, a wrong suite, an unsigned repository or a failed task; download makes no try that does not fit in the time limit of the check; show_cause prints the first error line of a long build log and cuts long lines
. "$CHECKS/lib.sh"

mirror=(
    '#7 4.512 E: Some index files failed to download. They have been ignored, or old ones used instead.'
    'E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/noble-updates/main/binary-amd64/by-hash/SHA256/0f1e  File has unexpected size (1849230 != 1849102). Mirror sync in progress? [IP: 185.125.190.81 80]'
    'E: Failed to fetch http://deb.debian.org/debian/dists/trixie/main/binary-amd64/by-hash/SHA256/9a3c  Hash Sum mismatch'
    'E: Failed to fetch http://security.ubuntu.com/ubuntu/pool/main/libh/libheif/libheif1_1.17.6-1ubuntu4.11_amd64.deb 404 Not Found [IP: 91.189.91.82 80]'
    '#9 301.2 fatal: [localhost]: FAILED! => {"changed": false, "msg": "'\''/usr/bin/apt-get -y install libheif1'\'' failed: E: Failed to fetch http://security.ubuntu.com/ubuntu/pool/main/libh/libheif/libheif1_1.17.6-1ubuntu4.11_amd64.deb  404  Not Found [IP: 91.189.91.82 80]\nE: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?\n"}'
)
product=(
    'E: Unable to locate package foo'
    'E: Version '\''9.9'\'' for '\''iproute2'\'' was not found'
    'E: The repository '\''http://archive.ubuntu.com/ubuntu nosuch Release'\'' does not have a Release file.'
    'E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/nosuch/InRelease  404  Not Found [IP: 185.125.190.81 80]'
    'E: The repository '\''https://download.docker.com/linux/ubuntu noble InRelease'\'' is not signed.'
    'fatal: [localhost]: FAILED! => {"changed": false, "msg": "No package matching '\''foo'\'' is available"}'
)
r=0
for l in "${mirror[@]}"; do
    printf '%s\n' "$l" > "$CHECK_DIR/line"
    if dl_error "$CHECK_DIR/line" > /dev/null; then echo "download error: $l"; else echo "MISSED, no download error: $l"; r=1; fi
done
for l in "${product[@]}"; do
    printf '%s\n' "$l" > "$CHECK_DIR/line"
    if dl_error "$CHECK_DIR/line" > /dev/null; then echo "WRONG, a download error: $l"; r=1; else echo "fault of the product: $l"; fi
done
[ $r = 0 ] || fail "download-errors.txt does not tell the faults of a mirror from the faults of the product"

# Advance the clock only in this subshell. A second try fits, a third does not.
out=$(
    sleep() { echo "retry delay $1"; SECONDS=$((SECONDS + $1)); }
    failed_fetch() { SECONDS=$((SECONDS + 2)); echo "${mirror[2]}"; return 100; }
    CHECK_LIMIT=$((SECONDS + 40))
    download "$CHECK_DIR/dl.log" failed_fetch
); rc=$?
echo "$out"; echo "exit code $rc"
[ "$(grep '^retry delay ' <<< "$out")" = "retry delay 30" ] || fail "wrong retry delay"
[ $rc = 75 ] && grep -q '^INFRA: download failed after 2 tries' <<< "$out" || fail "download does not fit its tries in the time limit of the check"

{ echo "${mirror[0]}"; printf 'fatal: %03000d\n' 0; seq 1 40; } > "$CHECK_DIR/build.log"
out=$(show_cause "$CHECK_DIR/build.log"); echo "$out" | cut -c 1-100
grep -qxF "${mirror[0]}" <<< "$out" || fail "show_cause does not print the first error line of a long log"
[ "$(wc -L <<< "$out")" -le 2000 ] || fail "show_cause prints a line longer than 2000 characters"
pass "dl_error tells the faults of a mirror from the faults of the product, download fits its tries in the time limit, show_cause prints the cause of a long log"
