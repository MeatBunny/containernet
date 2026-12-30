# Sourced by each check: . "$CHECKS/lib.sh". test_checks.py sets D (the
# project directory), OWNER (user or root: the owner of $D),
# CHECK_DIR (an empty work directory, removed after the check), CHECK_LIMIT
# (the seconds that one download gets), CHECK_END (the end of all downloads, in
# seconds from the start of the check) and CHECKS (this directory). The check
# runs as the normal user in $D with the venv active. README.md in this
# directory has the rules.
set -u
: "${CHECK_LIMIT:=999999}" "${CHECK_END:=999999}"

# CHECK_TS (optional, a test runner can set it): a directory. Each output
# line of the check also goes to <dir>/<name>.ts with its time, after
# "=== start" and before "=== end" (the end of the output). A line
# "== <text>" starts a phase.
# The time stamp loop reads a FIFO and is no job of the check: a "wait" of
# the check does not wait for it (bash 5.2 waits for a process substitution).
if [ -n "${CHECK_TS:-}" ] && _ts=$CHECK_DIR/ts && mkfifo "$_ts"; then
    (trap '' INT TERM HUP
        f=$CHECK_TS/$(basename "$0" .sh).ts
        printf '%s\t=== start\n' "$EPOCHREALTIME" > "$f"
        while IFS= read -r l || [ -n "$l" ]; do
            printf '%s\n' "$l"
            printf '%s\t%s\n' "$EPOCHREALTIME" "$l" >> "$f"
        done
        printf '%s\t=== end\n' "$EPOCHREALTIME" >> "$f") < "$_ts" &
    disown $!
    exec > "$_ts" 2>&1
    rm -f "$_ts"
fi

# root <command>: run a command as root with the venv first on PATH. A
# root-owned install runs as root in a login shell, which also puts
# /usr/local/bin on PATH where the secure_path of sudo lacks it.
if [ "$OWNER" = root ]; then
    root() { sudo bash -lc '. "$0/bin/activate" && cd "$1" && shift && "$@"' "$VIRTUAL_ENV" "$PWD" "$@"; }
else
    root() { sudo env PATH="$PATH" "$@"; }
fi
# ENGINE: the container engine behind the docker command, docker or podman
case $(sudo docker --version 2> /dev/null) in podman*) ENGINE=podman ;; *) ENGINE=docker ;; esac
# DOCKER_SOURCE: docker_source of the playbook: distribution for docker.io
# with the Docker Compose of the distribution, else docker
DOCKER_SOURCE=docker
if [ "$ENGINE" = docker ] && dpkg-query -W -f '${db:Status-Abbrev}\n' docker.io 2> /dev/null | grep -q '^ii' &&
    dpkg-query -W -f '${db:Status-Abbrev}\n' docker-compose docker-compose-v2 2> /dev/null | grep -q '^ii'; then
    DOCKER_SOURCE=distribution
fi
# PLAY: the playbook command of README-beta.md. A Podman install needs the
# engine again, Docker of the distribution its source, an install from a
# mirror of the Docker apt repository (DOCKER_REPO_MIRROR in the
# environment) the mirror.
PLAY=(sudo ansible-playbook -i "localhost," -c local)
[ "$ENGINE" = docker ] || PLAY+=(-e containernet_engine=$ENGINE)
[ "$DOCKER_SOURCE" = docker ] || PLAY+=(-e docker_source=$DOCKER_SOURCE)
[ -z "${DOCKER_REPO_MIRROR:-}" ] || PLAY+=(-e docker_repo_mirror=$DOCKER_REPO_MIRROR)
# DOCKER_REPO_MIRROR: docker_repo_mirror of the playbook
DOCKER_REPO_MIRROR=${DOCKER_REPO_MIRROR:-$(sed -n 's/^ *docker_repo_mirror: *//p' ansible/install.yml)}
pass() { echo "PASS: $*"; exit 0; }
# RESULT: the line of fail and infra, for a trap that prints more after it
fail() { RESULT="FAIL: $*"; echo "$RESULT"; exit 1; }
skip() { echo "SKIP: $*"; exit 77; }
# need <condition text> <command...>: fail with the text if the command fails.
need() { local t=$1; shift; "$@" || fail "$t"; }
# clean_mn: remove each network that the check started, of each lab. Use it in a trap.
clean_mn() { root mn -c --all > /dev/null 2>&1 || true; }
# pkg_installed <package>: print the state and the version of an installed
# package. Exit code 1 if it is not installed. dpkg on the Debian family, rpm
# on Rocky Linux.
pkg_installed() {
    local s
    if command -v dpkg-query > /dev/null; then
        s=$(dpkg-query -W -f '${Status} ${Version}' "$1" 2>&1); echo "package $1: $s"
        case $s in *"ok installed"*) ;; *) return 1 ;; esac
    else
        s=$(rpm -q "$1" 2>&1); echo "package $1: $s"
        rpm -q "$1" > /dev/null 2>&1
    fi
}
# rpm_of <package>: the Rocky Linux name of a Debian package, "-" if Rocky
# Linux 10 has none.
rpm_of() { case $1 in xvfb | x11-utils) echo - ;; xauth) echo xorg-x11-xauth ;; *) echo "$1" ;; esac; }
# apt_helper <package...>: install helper packages that the check needs and
# that the install of Containernet does not give. Say so in the output. The
# names are the Debian names. On Rocky Linux, dnf installs them by rpm_of, and
# the check is skipped if Rocky Linux has no such package. A failed install is
# INFRA.
apt_helper() {
    local p r missing=()
    if ! command -v dpkg-query > /dev/null; then
        for p in "$@"; do
            r=$(rpm_of "$p")
            [ "$r" != - ] || skip "Rocky Linux 10 has no package for $p"
            rpm -q "$r" > /dev/null 2>&1 || missing+=("$r")
        done
        [ ${#missing[@]} = 0 ] && return
        echo "NOTE: the check installs the helper packages ${missing[*]}"
        download "$CHECK_DIR/apt.log" sudo dnf -q -y install "${missing[@]}" ||
            { tail -n 5 "$CHECK_DIR/apt.log"; infra "the helper packages ${missing[*]} do not install"; }
        return
    fi
    for p in "$@"; do dpkg-query -W -f '${Status}' "$p" 2>/dev/null | grep -q 'ok installed' || missing+=("$p"); done
    [ ${#missing[@]} = 0 ] && return
    echo "NOTE: the check installs the helper packages ${missing[*]}"
    download "$CHECK_DIR/apt.log" sudo DEBIAN_FRONTEND=noninteractive apt-get -q -y -o DPkg::Lock::Timeout=300 install "${missing[@]}" ||
        { tail -n 5 "$CHECK_DIR/apt.log"; infra "the helper packages ${missing[*]} do not install"; }
}
# infra <text>: the check cannot run, the cause is outside the product (a
# download failed). test_checks.py shows exit code 75 as INFRA, not as a
# fault of the product.
infra() { RESULT="INFRA: $*"; echo "$RESULT"; exit 75; }
# dl_error <file>: print the first line with a download error. The patterns are
# in download-errors.txt.
dl_error() { grep -m 1 -E -f "$CHECKS/download-errors.txt" "$1"; }
# SLOW: the seconds of the slow downloads of apt so far, each a minute or more
# with less than 1000 kB/s, which apt also writes as 85.9 kB/s and 4984 B/s. Not
# 0 B/s: nothing came. SLOWEST: the last one, with its server.
SLOW=0 SLOWEST=
# note_slow <log>: add the slow downloads in the output of apt
note_slow() {
    local l t from
    from=$(grep -oE '^Get:[0-9]+ https?://[^ ]+' "$1" | tail -n 1)
    while IFS= read -r l; do
        t=${l##* in }; t=${t% (*}; t=${t/h /*3600+}; t=${t/min /*60+}
        SLOW=$((SLOW + ${t%s})) SLOWEST="$l from ${from#* }"
    done < <(grep -E '^Fetched .* in ([0-9]+h )?[0-9]+min [0-9]+s \(([1-9][0-9]{0,2}(\.[0-9])? k|[1-9][0-9,]* )B/s\)$' "$1")
}
# enough_time <seconds>: end the check if CHECK_END is nearer: infra if the
# time is there without the slow downloads, else fail.
enough_time() {
    local missing=$((SECONDS + $1 - CHECK_END))
    [ $missing -gt 0 ] || return 0
    [ $missing -gt $SLOW ] || infra "a slow download left no time for the next step: $SLOWEST"
    fail "no time left for the next step after $SECONDS s"
}
# download <log> <command...>: run a command that downloads, its output in <log>.
# After a failure with a download error, wait and try again, 3 tries in all.
# Print each try with its time and the download rate of apt. After 3 tries
# with a download error: infra.
# All tries together get CHECK_LIMIT seconds, and end before CHECK_END. Infra
# also when the wait and a try as long as the longest one so far do not fit in
# them. The limit also ends a try of a sudo command: infra when apt was in a
# download, else return 124 or 137. See enough_time for a download that starts
# less than 150 seconds before CHECK_END. Else return the exit code of the
# command. A host name that does not exist (NXDOMAIN) is a fault of the product,
# not of the network: no retry.
download() {
    local log=$1 try rc line h t left end cmd long=0
    shift
    echo "download: $*"   # The silence of the check starts here
    enough_time 150
    end=$((SECONDS + CHECK_LIMIT)); [ $end -lt $CHECK_END ] || end=$CHECK_END
    for try in 1 2 3; do
        rc=0; t=$SECONDS; left=$((end - t)); cmd=("$@")
        [ $left -gt 0 ] || fail "no time left before the time limit for: $*"
        # timeout runs as root: a normal user cannot end the processes of root
        [[ "$*" != "sudo "[!-]* ]] || cmd=(sudo timeout -k 10 $left env "${@:2}")
        # pip names an HTTP error of the package index only in its debug output
        PIP_VERBOSE=2 "${cmd[@]}" > "$log" 2>&1 || rc=$?
        t=$((SECONDS - t)); [ $t -le $long ] || long=$t
        if [[ ( $rc = 124 || $rc = 137 ) && $t -ge $left ]]; then
            echo "download try $try of 3: ended by the time limit after $t s ($*), the last lines of $log:"; tail -n 5 "$log"
            # The last line of apt is one of these only while it downloads. An
            # older error line in the log is not the cause.
            h=$(tail -n 1 "$log" | grep -E '^(Get|Hit|Ign|Err):[0-9]+ |disk space will be used') &&
                infra "a download did not end before the time limit: $h"
            return $rc
        fi
        line=''
        [ $rc = 0 ] || line=$(dl_error "$log")
        echo "download try $try of 3: exit code $rc after $t s${line:+: $line} ($*)"
        grep '^Fetched ' "$log"
        note_slow "$log"
        [ -n "$line" ] || return $rc
        h=$(sed -n 's/.*Could not resolve host:* *\([A-Za-z0-9.-]*[A-Za-z0-9]\).*/\1/p' <<<"$line")
        if [ -n "$h" ] && python3 -c 'import socket, sys
try: socket.getaddrinfo(sys.argv[1], 80)
except socket.gaierror as e: sys.exit(e.errno != socket.EAI_NONAME)
sys.exit(1)' "$h"; then
            echo "the host name $h does not exist (NXDOMAIN): no retry"
            return $rc
        fi
        cp "$log" "$log.try$try"
        [ $try = 3 ] && break
        [ $((SECONDS + try * 30 + long)) -lt $end ] ||
            infra "download failed after $try tries, no time for one more before the time limit: $line"
        sleep $((try * 30))
    done
    infra "download failed after 3 tries: $line"
}
# show_cause <log>: after a failed build, print the lines of <log> that name
# the cause: its first 20 error lines of apt, Ansible, Docker and pip, then
# its last 10 lines, each line cut to 2000 characters
show_cause() {
    echo "== the first error lines of $1"
    grep -m 20 -E '(^| )E: |fatal:|ERROR|[Ee]rror:' "$1" | cut -c 1-2000
    echo "== the last lines of $1"
    tail -n 10 "$1" | cut -c 1-2000
}
# images_note: note the Docker images and their names before a check that
# builds or pulls images. images_restore in the trap of the check removes
# each name that the check added, each unnamed image that was not unnamed
# before and the build cache. A name from before the check stays, also when
# the check built it again. So the disk has its free space again.
images_list() { sudo docker images --no-trunc --format '{{.ID}} {{.Repository}}:{{.Tag}}' < /dev/null; }
images_note() { IMAGES_HAD=$(images_list) && IMAGES_NOTED=1; }
images_restore() {
    local id ref
    [ "${IMAGES_NOTED:-}" = 1 ] || { echo "NOTE: no list of the images before the check, the images stay"; return; }
    images_list | while read -r id ref; do
        if [ "$ref" = '<none>:<none>' ]; then
            awk -v i="$id" '$1 == i && $2 == "<none>:<none>" { f = 1 } END { exit !f }' <<< "$IMAGES_HAD" || sudo docker rmi -f "$id" < /dev/null > /dev/null
        else
            awk -v r="$ref" '$2 == r { f = 1 } END { exit !f }' <<< "$IMAGES_HAD" || sudo docker rmi -f "$ref" < /dev/null > /dev/null
        fi
    done
    # The builder prune of Podman removes each unused image, not only the
    # build cache. Its build cache is the unnamed images.
    if [ "$ENGINE" = podman ]; then sudo docker image prune -f; else sudo docker builder prune -af; fi > /dev/null
}
