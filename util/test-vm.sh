#!/bin/bash
# The part of util/test-vm that runs in the test VM, as a normal user with sudo
# rights: the install of README-beta.md, then the whole suite. The argument is the
# path of the clone. The output goes to out/log. Each step adds a line
# "name exit-code seconds" to out/status.
set -u
tree=$1
# In /opt, root owns the clone and works in a login shell. The checks run as the user.
case $tree in /opt/*) shell='sudo bash -lc' ;; *) shell='bash -c' ;; esac
exec > out/log 2>&1

step() {   # <name> <time limit> <commands>
    local rc=0 begin=$SECONDS
    echo "--- $(date +%T) $1"
    timeout -k 30 "$2" bash -exo pipefail -c "$3" < /dev/null || rc=$?
    # timeout runs as the user and cannot end the tests that run as root.
    if [ $rc = 124 ] || [ $rc = 137 ]; then sudo pkill -KILL -f '[p]ytest'; fi
    echo "--- $(date +%T) $1: exit code $rc"
    echo "$1 $rc $((SECONDS - begin))" >> out/status
    return $rc
}

suite() {   # <part of the suite> <time limit>
    step "$1" "$2" "$shell '
        set -ex
        cd $tree
        source venv/bin/activate
        make testall SUITE=$1 PYTEST_ARGS=\"--junitxml=$PWD/out/$1.xml -o junit_logging=all\"'"
}

if command -v dnf; then
    ansible='sudo dnf install -y ansible-core git' option=containernet_engine=podman
    # The SELinux rules of doc/podman.md for the labs with an id and listenPort
    rules='sudo semanage port -a -t openflow_port_t -p tcp 16653-17948
        sudo semanage port -a -t openvswitch_port_t -p tcp 6654-6663'
else
    ansible='sudo apt-get update; sudo apt-get install -y ansible git' option=microvm=true rules=
fi
step install 40m "
    $ansible
    sudo ansible-playbook -i localhost, -c local $tree/ansible/install.yml -e $option
    $rules
    $shell '
        set -ex
        cd $tree
        python3 -m venv venv
        source venv/bin/activate
        pip install \".[test]\"'" || exit
# Each part also runs after a failure of the one before it.
suite unit 45m
suite examples 60m
shell='bash -c'
suite checks 100m
