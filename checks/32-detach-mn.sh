#!/bin/bash
# mn --detach starts mn as a systemd unit and returns when the lab serves; mn --cmd gives the output and the exit code of a line, its time limit and the state as JSON; two detached labs run at once, one with a CPULimitedHost; a second start names the stop; systemctl stop ends the lab with its own stop and leaves nothing; the commands of the docs run as written
. "$CHECKS/lib.sh"
finish() { sudo systemctl stop containernet-lab-ab containernet-lab-cd 2> /dev/null; clean_mn; }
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
# expect <rc> <text>: the last command gave the exit code rc
expect() { [ "$rc" = "$1" ] || bad+=( "$2: exit code $rc, not $1" ); }
# gone <id>: nothing of the lab is left: no mark of the lab on the machine, no socket
gone() {
    local l
    l=$(root python3 -c 'from mininet.clean import labs; print( " ".join( labs() ) )')
    echo "  labs with marks on the machine: ${l:-none}"
    ! grep -qw "$1" <<< "$l" || bad+=( "$2: objects of the lab $1 left" )
    ! sudo test -e /run/containernet/lab-$1.sock || bad+=( "$2: the socket of the lab $1 is left" )
}
cmd() { bash -c "sudo venv/bin/mn --lab $1 --cmd '$2'" 2>&1; }

echo "== start the lab ab"
since=$(date +%s)
run 'sudo venv/bin/mn --lab ab --topo single,2 --detach'
expect 0 "the start of the lab ab"
grep -q 'The lab ab runs as containernet-lab-ab.service' <<< "$out" || bad+=( "the start did not name the unit" )
st=$(systemctl is-active containernet-lab-ab); echo "  the unit: $st"
[ "$st" = active ] || bad+=( "the unit of the lab ab is $st" )

echo "== lines of the CLI"
run "sudo venv/bin/mn --lab ab --cmd 'h1 ping -c1 h2'"
expect 0 "h1 ping -c1 h2"
grep -q '1 received' <<< "$out" || bad+=( "h1 ping -c1 h2 gave no reply" )
run "sudo venv/bin/mn --lab ab --cmd 'h1 false'"
expect 1 "h1 false"
run "sudo venv/bin/mn --lab ab --cmd pingall"
grep -q 'Results: 0% dropped' <<< "$out" || bad+=( "pingall lost packets" )
run 'sudo venv/bin/mn --lab ab --cmd state'
expect 0 "state"
ip=$(python3 -c 'import json, sys; print( json.load( sys.stdin )[ "nodes" ][ "h1" ][ "intfs" ][ 0 ][ "ip" ] )' <<< "$out")
echo "  the address of h1 in the state: $ip"
[ "$ip" = 10.0.0.1 ] || bad+=( "the state does not parse or has not the address of h1" )
t=$SECONDS
run "sudo venv/bin/mn --lab ab --timeout 2 --cmd 'h1 sleep 60'"
expect 124 "the line over its time limit"
echo "  after $((SECONDS - t)) s"
[ $((SECONDS - t)) -lt 15 ] || bad+=( "the line over its time limit took $((SECONDS - t)) s" )
o=$(cmd ab 'h1 echo ok'); echo "  h1 echo ok: $o"
[ "$o" = ok ] || bad+=( "the lab did not answer after the time limit: $o" )

echo "== a second start of the lab ab"
out=$(bash -c 'sudo venv/bin/mn --lab ab --topo single,2 --detach' 2>&1); rc=$?
echo "  $(tail -n 1 <<< "$out"), exit code $rc"
expect 1 "the second start"
grep -q 'the lab ab runs detached. Stop it with systemctl stop containernet-lab-ab' <<< "$out" || bad+=( "the second start did not name the stop" )

echo "== the lab cd with a CPULimitedHost, at the same time"
n=$(grep -c ^processor /proc/cpuinfo)
out=$(bash -c 'sudo venv/bin/mn --lab cd --host cfs,cpu=.5 --topo single,2 --detach' 2>&1); rc=$?
echo "  exit code $rc"; expect 0 "the start of the lab cd"
o=$(cmd cd nodes | tail -n 1); echo "  nodes: $o"
[ "$o" = 'c0 h1 h2 s1' ] || bad+=( "the lab cd has the nodes $o" )
path=$(cmd cd 'py h1.cgroupPath')
[[ $path == /sys/fs/cgroup/system.slice/containernet-lab-cd.service/cn-cd-*/h1 ]] || bad+=( "unexpected group $path" )
o=$(cmd cd 'py open(h1.cgroupPath + "/cpu.max").read().strip()'); echo "  cpu.max of h1: $o"
[ "$o" = "$((50000 * n)) 100000" ] || bad+=( "cpu.max of h1 of the lab cd is $o" )
o=$(cmd cd 'h1 cat /proc/self/cgroup'); echo "  the cgroup of the shell of h1: $o"
[ "$o" = "0::${path#/sys/fs/cgroup}" ] || bad+=( "the shell of h1 of the lab cd is in the cgroup $o" )
cmd cd 'h1 ping -c1 h2' > /dev/null || bad+=( "the lab cd does not ping" )

echo "== stop the lab ab"
run 'sudo systemctl stop containernet-lab-ab'
expect 0 "systemctl stop"
st=$(systemctl is-active containernet-lab-ab); echo "  the unit: $st"
[ "$st" = inactive ] || bad+=( "the unit of the lab ab is $st after its stop" )
gone ab "the stop"
cmd cd 'h1 ping -c1 h2' > /dev/null && echo "  the lab cd pings" || bad+=( "the lab cd does not ping after the stop of ab" )
run 'sudo journalctl -u containernet-lab-ab'
# The journal also has the earlier labs ab of the machine
out=$(sudo journalctl -u containernet-lab-ab -o cat --since @$since)
grep -q 'Serving the CLI on /run/containernet/lab-ab.sock' <<< "$out" || bad+=( "the log of the unit has no start" )
# The lab stopped itself: mn ended, and the cleanup step had nothing to do
grep -q '^completed in ' <<< "$out" || bad+=( "the log of the unit has not the end of mn" )
! grep -q 'The lab process ended' <<< "$out" || bad+=( "the cleanup step of the unit ran after a clean stop" )
sudo systemctl stop containernet-lab-cd
gone cd "the stop of cd"

for b in "${bad[@]}"; do echo "BAD: $b"; done
[ ${#bad[@]} = 0 ] || fail "${#bad[@]} faults (BAD lines above)"
pass "mn --detach returned when the lab served, mn --cmd gave the output and the exit codes 0, 1 and 124 and the state, two labs ran at once with a CPULimitedHost, a second start named the stop, systemctl stop ended the lab with its own stop and left nothing"
