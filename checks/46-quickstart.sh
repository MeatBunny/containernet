#!/bin/bash
# The quick start installs from a clone with ./setup.sh, checks an install, runs a Docker lab and pings every pair in the Python example.
. "$CHECKS/lib.sh"
trap clean_mn EXIT

. /etc/os-release
guide=$D/QUICKSTART.md
for cmd in './setup.sh' 'sudo venv/bin/mn --test pingall' 'sudo venv/bin/python3 examples/containernet_example.py' 'sudo venv/bin/python3 lab.py'; do
    grep -Fxq "$cmd" "$guide" || fail "missing quick start command: $cmd"
done

echo "== setup options and installed services"
./setup.sh --help || fail "setup help"
./setup.sh --unknown && fail "accepted unknown option"
./setup.sh --check --dev && fail "mixed install and check"
copy=$CHECK_DIR/${D##*/}
mkdir -p "$copy/ansible" || fail "copy directory"
touch "$copy/ansible/install.yml" || fail "empty playbook"
cp setup.sh "$copy/" || fail "setup copy"
( cd "$D/.." && CDPATH="$CHECK_DIR" "${D##*/}/setup.sh" --check ) || fail "check with another checkout on CDPATH"
/usr/bin/python3 -m venv --without-pip "$copy/venv" || fail "venv without pip"
out=$("$copy/setup.sh" 2>&1) && fail "accepted a venv without pip"
grep -F 'pip is missing' <<< "$out" || fail "$out"

# setup.sh installs only on the supported systems with apt, not Docker of the distribution
case $ID:${VERSION_ID:-}:$DOCKER_SOURCE in
    ubuntu:24.04:docker|ubuntu:26.04:docker|debian:13:docker|kali:*:docker)
        echo "== ./setup.sh in a copy of the tree"
        n=$CHECK_DIR/clone; mkdir "$n"
        tar -C "$D" --exclude=./venv --exclude=./build --exclude='./*.egg-info' --exclude=./mnexec --exclude=./mn.1 \
            --exclude=./mnexec.1 -cf - . | tar -C "$n" -xf - || fail "no copy of the tree in $n"
        # setup.sh has no option for a mirror
        sed -i "s|^\( *docker_repo_mirror: *\).*|\1$DOCKER_REPO_MIRROR|" "$n/ansible/install.yml"
        o=(); [ "$ENGINE" = docker ] || o=(--podman)
        download "$CHECK_DIR/setup.log" "$n/setup.sh" "${o[@]}" || { show_cause "$CHECK_DIR/setup.log"; fail "./setup.sh ${o[*]}"; }
        tail -n 2 "$CHECK_DIR/setup.log"
        v=$(cd / && "$n/venv/bin/python3" -c 'import mininet; print(mininet.__file__)'); echo "mininet from $v"
        [[ $v == "$n"/venv/lib/* ]] || fail "./setup.sh did not install the package into its venv"
        # The labs below run from this install
        cd "$n" || fail "no $n" ;;
    *) echo "NOTE: no install with setup.sh on $PRETTY_NAME, docker_source $DOCKER_SOURCE" ;;
esac

echo "== first lab and Docker example"
out=$(sudo venv/bin/mn --test pingall 2>&1) || fail "$out"
grep 'Results: 0% dropped' <<< "$out" || fail "$out"
out=$(printf 'nodes\nd1 ping -c 3 d2\nexit\n' | sudo venv/bin/python3 examples/containernet_example.py 2>&1) || fail "$out"
grep '3 packets transmitted, 3 received' <<< "$out" || fail "$out"

echo "== Python example in QUICKSTART.md"
awk '/^```python$/ { code=1; next } /^```$/ { code=0 } code' "$guide" > "$CHECK_DIR/lab.py"
for count in 2 6; do
    out=$(sudo venv/bin/python3 "$CHECK_DIR/lab.py" 2>&1) || fail "$out"
    grep -F "0% dropped ($count/$count received)" <<< "$out" || fail "$out"
    if [ "$count" = 2 ]; then
        sed -i "s/('d1', 'd2')/('d1', 'd2', 'd3')/" "$CHECK_DIR/lab.py"
    fi
done
pass "setup.sh, its health check, pingall, Docker CLI and both Python topologies"
