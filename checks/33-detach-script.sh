#!/bin/bash
# mn --detach of a topology script: two labs of examples/containernet_example.py run at once with their Docker hosts; a script without a lab id takes the id of --lab and gets the environment and the working directory of the caller, also with a relative path from another directory; mn --cmd exit stops the lab and ends the unit; a lab in the background with CONTAINERNET_SERVE serves without --detach; the commands of the docs run as written
. "$CHECKS/lib.sh"
finish() {
    sudo systemctl stop containernet-lab-ab containernet-lab-cd containernet-lab-ef 2> /dev/null
    sudo pkill -f '^venv/bin/python3 examples/containernet_example.py'; rm -f /tmp/lab-ab.log; clean_mn
}
trap finish EXIT
docs=( "$D/README-beta.md" "$D/doc/automation.md" )
bad=()
# run <command>: run a command of the docs as written: its output in $out, its exit code in $rc
run() {
    echo "\$ $1"
    grep -Fq -- "$1" "${docs[@]}" || bad+=( "the docs have no line: $1" )
    out=$(bash -c "$1" 2>&1); rc=$?
    echo "$out" | tail -n 4 | sed 's/^/  /'; echo "  exit code $rc"
}
# gone <id> <text>: nothing of the lab is left: no mark of the lab on the machine, no socket
gone() {
    local l
    l=$(root python3 -c 'from mininet.clean import labs; print( " ".join( labs() ) )')
    echo "  labs with marks on the machine: ${l:-none}"
    ! grep -qw "$1" <<< "$l" || bad+=( "$2: objects of the lab $1 left" )
    ! sudo test -e /run/containernet/lab-$1.sock || bad+=( "$2: the socket of the lab $1 is left" )
}
# state <id>: the state of the unit of the lab
state() { systemctl is-active containernet-lab-$1; }

echo "== two labs of containernet_example.py"
run 'sudo venv/bin/mn --lab ab --detach examples/containernet_example.py'
[ "$rc" = 0 ] || bad+=( "the start of the lab ab: exit code $rc" )
out=$(bash -c 'sudo venv/bin/mn --lab cd --detach examples/containernet_example.py' 2>&1); rc=$?
echo "  the lab cd: exit code $rc"
[ "$rc" = 0 ] || { echo "$out" | tail -n 10; bad+=( "the start of the lab cd: exit code $rc" ); }
c=$(sudo docker ps --format '{{.Names}}' | grep -E '^mn\.(ab|cd)\.d[12]$' | sort | tr '\n' ' '); echo "  containers: $c"
[ "$c" = 'mn.ab.d1 mn.ab.d2 mn.cd.d1 mn.cd.d2 ' ] || bad+=( "the containers of the labs are $c" )
run "sudo venv/bin/mn --lab ab --cmd 'd1 ping -c1 d2'"
[ "$rc" = 0 ] || bad+=( "d1 ping -c1 d2 in the lab ab: exit code $rc" )
bash -c "sudo venv/bin/mn --lab cd --cmd 'd1 ping -c1 d2'" > /dev/null 2>&1 && echo "  the lab cd pings" || bad+=( "d1 ping -c1 d2 in the lab cd failed" )

echo "== the environment and the directory of the caller"
cat > "$CHECK_DIR/env.py" <<'EOF'
from mininet.cli import CLI
from mininet.net import Containernet
from mininet.node import OVSBridge
net = Containernet( controller=None, switch=OVSBridge )
net.addLink( net.addHost( 'h1' ), net.addSwitch( 's1' ) )
net.start()
CLI( net )
net.stop()
EOF
want=$(cd "$CHECK_DIR" && sudo "$D/venv/bin/python3" -c 'import os; print( ( os.environ.get( "SHELL" ), os.environ.get( "HOME" ), os.environ.get( "USER" ), os.environ.get( "SUDO_USER" ), os.getcwd(), "ef", 0 ) )')
out=$(cd "$CHECK_DIR" && sudo "$D/venv/bin/mn" --lab ef --detach env.py 2>&1); rc=$?
echo "  in $CHECK_DIR: mn --lab ef --detach env.py: exit code $rc"
[ "$rc" = 0 ] || { echo "$out" | tail -n 10; bad+=( "the start of env.py: exit code $rc" ); }
got=$(sudo venv/bin/mn --lab ef --cmd 'py ( os.environ.get( "SHELL" ), os.environ.get( "HOME" ), os.environ.get( "USER" ), os.environ.get( "SUDO_USER" ), os.getcwd(), net.lab, h1.popen( "true", shell=True ).wait() )' 2>&1)
echo "  the caller: $want"; echo "  the lab:    $got"
[ "$got" = "$want" ] || bad+=( "the lab process has another environment or directory than the caller" )
grep -q "'/" <<< "$want" || bad+=( "the caller has no SHELL or HOME" )

echo "== mn --cmd exit"
run 'sudo venv/bin/mn --lab ab --cmd exit'
[ "$rc" = 0 ] || bad+=( "exit: exit code $rc" )
for _ in $(seq 120); do [ "$(state ab)" = inactive ] && break; sleep 0.5; done
echo "  the unit: $(state ab)"
[ "$(state ab)" = inactive ] || bad+=( "the unit of the lab ab is $(state ab) 60 s after exit" )
gone ab "exit"
bash -c "sudo venv/bin/mn --lab cd --cmd 'd1 ping -c1 d2'" > /dev/null 2>&1 && echo "  the lab cd pings" || bad+=( "the lab cd does not ping after the exit of ab" )
sudo systemctl stop containernet-lab-cd containernet-lab-ef
gone cd "the stop of cd"; gone ef "the stop of ef"

echo "== a lab in the background without --detach"
c='sudo env CONTAINERNET_SERVE=1 CONTAINERNET_LAB=ab venv/bin/python3 examples/containernet_example.py > /tmp/lab-ab.log 2>&1 &'
echo "\$ $c"
grep -Fq -- "$c" "${docs[@]}" || bad+=( "the docs have no line: $c" )
bash -c "$c"
for _ in $(seq 120); do sudo test -S /run/containernet/lab-ab.sock && break; sleep 0.5; done
o=$(sudo venv/bin/mn --lab ab --cmd 'd1 ping -c1 d2' 2>&1); rc=$?
echo "  d1 ping -c1 d2: exit code $rc"
[ "$rc" = 0 ] || { tail -n 10 /tmp/lab-ab.log; bad+=( "the lab without --detach: d1 ping -c1 d2 gave exit code $rc" ); }
sudo venv/bin/mn --lab ab --cmd exit > /dev/null 2>&1
for _ in $(seq 120); do pgrep -f '^venv/bin/python3 examples/containernet_example.py' > /dev/null || break; sleep 0.5; done
grep -q '^\*\*\* Stopping network' /tmp/lab-ab.log || bad+=( "the lab without --detach did not stop after exit" )
gone ab "the exit of the lab without --detach"

for b in "${bad[@]}"; do echo "BAD: $b"; done
[ ${#bad[@]} = 0 ] || fail "${#bad[@]} faults (BAD lines above)"
pass "two detached labs of containernet_example.py pinged, a script got the lab id, the environment and the directory of the caller, mn --cmd exit stopped the lab and ended the unit, and a lab in the background without --detach served"
