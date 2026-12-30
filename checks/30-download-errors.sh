#!/bin/bash
# dl_error finds the apt messages of a mirror in sync, of a pool file that the mirror lacks and of failed index files, also inside a docker build or an Ansible task, and the HTTP errors that pip names, and finds no download error in a wrong package name, a wrong suite, an unsigned repository or a failed task; download makes no try that does not fit in the time limit of the check and ends a try that hangs at that limit, with INFRA only when apt was in a download; show_cause prints the first error line of a long build log and cuts long lines; apt_helper tries a failed download again and ends with INFRA, not with a skip
. "$CHECKS/lib.sh"

mirror=(
    '#7 4.512 E: Some index files failed to download. They have been ignored, or old ones used instead.'
    'E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/noble-updates/main/binary-amd64/by-hash/SHA256/0f1e  File has unexpected size (1849230 != 1849102). Mirror sync in progress? [IP: 185.125.190.81 80]'
    'E: Failed to fetch http://deb.debian.org/debian/dists/trixie/main/binary-amd64/by-hash/SHA256/9a3c  Hash Sum mismatch'
    'E: Failed to fetch http://security.ubuntu.com/ubuntu/pool/main/libh/libheif/libheif1_1.17.6-1ubuntu4.11_amd64.deb 404 Not Found [IP: 91.189.91.82 80]'
    '#9 301.2 fatal: [localhost]: FAILED! => {"changed": false, "msg": "'\''/usr/bin/apt-get -y install libheif1'\'' failed: E: Failed to fetch http://security.ubuntu.com/ubuntu/pool/main/libh/libheif/libheif1_1.17.6-1ubuntu4.11_amd64.deb  404  Not Found [IP: 91.189.91.82 80]\nE: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?\n"}'
    'ERROR: HTTP error 429 while getting https://files.pythonhosted.org/packages/six-1.17.0-py2.py3-none-any.whl (from https://pypi.org/simple/six/)'
    'Could not fetch URL https://pypi.org/simple/six/: 429 Client Error: Too Many Requests for url: https://pypi.org/simple/six/ - skipping'
    'Could not fetch URL https://pypi.org/simple/six/: connection error: HTTPSConnectionPool(host='\''pypi.org'\'', port=443): Max retries exceeded with url: /simple/six/ (Caused by ResponseError('\''too many 503 error responses'\'')) - skipping'
)
product=(
    'E: Unable to locate package foo'
    'E: Version '\''9.9'\'' for '\''iproute2'\'' was not found'
    'E: The repository '\''http://archive.ubuntu.com/ubuntu nosuch Release'\'' does not have a Release file.'
    'E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/nosuch/InRelease  404  Not Found [IP: 185.125.190.81 80]'
    'E: The repository '\''https://download.docker.com/linux/ubuntu noble InRelease'\'' is not signed.'
    'fatal: [localhost]: FAILED! => {"changed": false, "msg": "No package matching '\''foo'\'' is available"}'
    'Could not fetch URL https://pypi.org/simple/foo/: 404 Client Error: Not Found for url: https://pypi.org/simple/foo/ - skipping'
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
    failed_fetch() { SECONDS=$((SECONDS + 2)); echo "Fetched 73.9 MB in 2s (37.0 MB/s)"; echo "${mirror[2]}"; return 100; }
    SECONDS=0 CHECK_LIMIT=40
    download "$CHECK_DIR/dl.log" failed_fetch
); rc=$?
echo "$out"; echo "exit code $rc"
[ "$(grep '^retry delay ' <<< "$out")" = "retry delay 30" ] || fail "wrong retry delay"
grep -q '^download try 2 of 3: exit code 100 after [2-9] s: ' <<< "$out" || fail "download does not print the time of a try"
[ "$(grep -cxF 'Fetched 73.9 MB in 2s (37.0 MB/s)' <<< "$out")" = 2 ] || fail "download does not print the download rate of apt"
[ $rc = 75 ] && grep -q '^INFRA: download failed after 2 tries' <<< "$out" || fail "download does not fit its tries in the time limit of the check"

# The time limit ends a try that hangs, also a root process: INFRA only in a
# download of apt, not for an older download error in the log
for x in '75 Get:5 http://archive.ubuntu.com/ubuntu resolute/universe amd64 docker.io amd64 29.1.3 [33.0 MB]' \
    '124 Unpacking docker.io (29.1.3) ...'; do
    out=$(SECONDS=0 CHECK_LIMIT=2; download "$CHECK_DIR/dl.log" sudo sh -c "echo '${mirror[2]}'; echo '${x#* }'; sleep 30.303"); rc=$?
    echo "$out"; echo "exit code $rc"
    [ $rc = ${x%% *} ] && grep -qxF "${x#* }" <<< "$out" || fail "download does not end a try at the time limit with exit code ${x%% *} and its last line"
    ! pgrep -a -f '^sleep 30[.]303' || fail "the process of the ended try lives on"
done

# fetch <seconds> <line>: a download of apt that takes so long, on the clock of the subshell
fetch() { SECONDS=$((SECONDS + $1)); echo 'Get:7 http://archive.ubuntu.com/ubuntu resolute/universe amd64 docker.io amd64 29.1.3 [33.0 MB]'; echo "$2"; }
slow='Fetched 73.9 MB in 14min 20s (85.9 kB/s)'
# A slow download does not take the time of the next one
out=$(SECONDS=0 CHECK_LIMIT=10; download "$CHECK_DIR/dl.log" fetch 9 "$slow" && download "$CHECK_DIR/dl.log" sudo sleep 3); rc=$?
echo "$out"; echo "exit code $rc"
[ $rc = 0 ] || fail "a slow download takes the time of the next one"
# Near the end of the check no download starts. INFRA only if a slow download of apt used up the time.
# apt writes a decimal below 100 kB/s, and B/s below 10 kB/s. With 0 B/s no server sent anything.
for x in "75 860 $slow" '75 860 Fetched 384 kB in 1min 17s (4984 B/s)' '75 860 Fetched 73.9 MB in 6min 26s (191 kB/s)' \
    '1 860 Fetched 0 B in 14min 20s (0 B/s)' '1 860 Fetched 1000 MB in 14min 20s (1163 kB/s)' \
    '1 860 Fetched 73.9 MB in 7s (10.6 MB/s)' '1 960 Fetched 5000 kB in 1min 5s (76.9 kB/s)'; do
    read -r want t line <<< "$x"
    out=$(SECONDS=0 CHECK_LIMIT=900 CHECK_END=1000; download "$CHECK_DIR/dl.log" fetch "$t" "$line" && download "$CHECK_DIR/dl.log" sudo touch "$CHECK_DIR/late"); rc=$?
    echo "$out"; echo "exit code $rc"
    [ $rc = "$want" ] && [ ! -e "$CHECK_DIR/late" ] || fail "download near the end of the check: exit code $rc, not $want, after: $line"
    [ $rc = 1 ] || grep -qxF "INFRA: a slow download left no time for the next step: $line from http://archive.ubuntu.com/ubuntu" <<< "$out" ||
        fail "INFRA does not name the slow download"
done

# sudo stands for the package manager behind a dead mirror
out=$(sleep() { :; }; sudo() { echo "${mirror[2]}"; return 100; }; apt_helper cn-no-such-package); rc=$?
echo "$out"; echo "exit code $rc"
[ $rc = 75 ] && grep -q '^INFRA: download failed after 3 tries' <<< "$out" || fail "apt_helper does not end with INFRA after a failed download"

{ echo "${mirror[0]}"; printf 'fatal: %03000d\n' 0; seq 1 40; } > "$CHECK_DIR/build.log"
out=$(show_cause "$CHECK_DIR/build.log"); echo "$out" | cut -c 1-100
grep -qxF "${mirror[0]}" <<< "$out" || fail "show_cause does not print the first error line of a long log"
[ "$(wc -L <<< "$out")" -le 2000 ] || fail "show_cause prints a line longer than 2000 characters"
pass "dl_error tells the faults of a mirror from the faults of the product, download fits its tries in the time limit and ends one that hangs, show_cause prints the cause of a long log, apt_helper ends with INFRA after a failed download"
