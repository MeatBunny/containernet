#!/bin/bash
# A detached lab that ends without its stop leaves nothing: a script that fails after net.start() fails the start of mn --detach with its error, a kill -9 of a lab with a Docker host and a NAT cleans up and frees the id, a start over its time limit fails and cleans up; mn --detach of an id that runs in a terminal is refused and leaves that lab alone
. "$CHECKS/lib.sh"
finish() { touch "$CHECK_DIR/stop"; sudo systemctl stop containernet-lab-ab 2> /dev/null; [ -z "${mp:-}" ] || wait "$mp"; clean_mn; }
trap finish EXIT
bad=()
# gone <id> <text>: nothing of the lab is left: no mark of the lab on the machine, no socket
gone() {
    local l
    l=$(root python3 -c 'from mininet.clean import labs; print( " ".join( labs() ) )')
    echo "  labs with marks on the machine: ${l:-none}"
    ! grep -qw "$1" <<< "$l" || bad+=( "$2: objects of the lab $1 left" )
    ! sudo test -e /run/containernet/lab-$1.sock || bad+=( "$2: the socket of the lab $1 is left" )
}
# inactive <text>: the unit of the lab ab ends within 60 s
inactive() {
    local st
    for _ in $(seq 120); do st=$(systemctl is-active containernet-lab-ab); [ "$st" = inactive ] && break; sleep 0.5; done
    echo "  the unit: $st"; [ "$st" = inactive ] || bad+=( "$1: the unit is $st" )
}
# detach <script> [mn options]: mn --lab ab --detach of a script in CHECK_DIR: output in $out, exit code in $rc
detach() { local s=$1; shift; since=$(date +%s); out=$(cd "$CHECK_DIR" && sudo "$D/venv/bin/mn" --lab ab "$@" --detach "$s" 2>&1); rc=$?; }
# lab.py <python line>: a lab with h1 on s1, the line after net.start()
lab() {
    cat <<EOF
from mininet.cli import CLI
from mininet.net import Containernet
from mininet.node import OVSBridge
net = Containernet( controller=None, switch=OVSBridge )
net.addLink( net.addHost( 'h1' ), net.addSwitch( 's1' ) )
net.start()
$1
CLI( net )
net.stop()
EOF
}

echo "== a script that fails after net.start()"
lab "raise Exception( 'CHK the script fails' )" > "$CHECK_DIR/bad.py"
detach bad.py
echo "$out" | tail -n 3 | sed 's/^/  /'; echo "  exit code $rc"
[ "$rc" = 1 ] || bad+=( "the failed start: exit code $rc" )
grep -q 'The lab did not start' <<< "$out" && grep -q 'CHK the script fails' <<< "$out" || bad+=( "the failed start did not show the error of the script" )
inactive "the failed start"
gone ab "the failed start"
l=$(sudo journalctl -u containernet-lab-ab -o cat --since @$since | grep 'The lab process ended'); echo "  the log: $l"
grep -q 'exited 1' <<< "$l" || bad+=( "the cleanup step did not run with the exit status 1" )

echo "== kill -9 of a lab with a Docker host and a NAT"
cat > "$CHECK_DIR/nat.py" <<'EOF'
from mininet.cli import CLI
from mininet.net import Containernet
from mininet.node import OVSBridge
net = Containernet( controller=None, switch=OVSBridge, ipBase='198.18.34.0/24' )
s1 = net.addSwitch( 's1' )
net.addLink( net.addDocker( 'd1', dimage='containernet_example:debian13' ), s1 )
net.addNAT().configDefault()
net.start()
CLI( net )
net.stop()
EOF
detach nat.py
echo "  the start: exit code $rc"
[ "$rc" = 0 ] || { echo "$out" | tail -n 10; bad+=( "the start of nat.py: exit code $rc" ); }
c=$(sudo docker ps -q --filter name=mn.ab.d1); r=$(sudo iptables -t nat -S | grep -c 'mininet-nat:ab.nat0')
echo "  the container: ${c:-none}, NAT rules: $r"
[ -n "$c" ] && [ "$r" -gt 0 ] || bad+=( "the lab of nat.py has no container or no NAT rules" )
pid=$(systemctl show -P MainPID containernet-lab-ab); echo "  kill -9 $pid"
sudo kill -9 "$pid"
inactive "the kill"
gone ab "the kill"
r=$(sudo iptables -t nat -S | grep -c 'mininet-nat:ab.nat0'); echo "  NAT rules: $r"
[ "$r" = 0 ] || bad+=( "the kill: the NAT rules are left" )
l=$(sudo journalctl -u containernet-lab-ab -o cat --since @$since | grep 'The lab process ended'); echo "  the log: $l"
grep -q 'killed KILL' <<< "$l" || bad+=( "the cleanup step did not run after the kill" )
detach nat.py
echo "  a new start: exit code $rc"
[ "$rc" = 0 ] || { echo "$out" | tail -n 10; bad+=( "the new start after the kill: exit code $rc" ); }
sudo venv/bin/mn --lab ab --cmd 'd1 ping -c1 nat0' > /dev/null 2>&1 && echo "  d1 pings nat0" || bad+=( "the new lab does not ping" )
sudo systemctl stop containernet-lab-ab
gone ab "the stop"

echo "== a start over its time limit"
lab "import time; time.sleep( 120 )" > "$CHECK_DIR/slow.py"
t=$SECONDS
detach slow.py --timeout 5
echo "  exit code $rc after $((SECONDS - t)) s"
[ "$rc" = 1 ] || bad+=( "the start over its time limit: exit code $rc" )
[ $((SECONDS - t)) -lt 30 ] || bad+=( "the start over its time limit took $((SECONDS - t)) s" )
inactive "the time limit"
gone ab "the time limit"

echo "== the lab ab runs in a terminal"
printf 'sh while [ ! -e %s/stop ]; do sleep 0.2; done\nexit\n' "$CHECK_DIR" > "$CHECK_DIR/cli.txt"
root mn --lab ab --topo single,2 < "$CHECK_DIR/cli.txt" > "$CHECK_DIR/mn.log" 2>&1 & mp=$!
for _ in $(seq 60); do util/m ab.h1 ping -c1 -W1 10.0.0.2 > /dev/null 2>&1 && break; sleep 0.5; done
out=$(bash -c 'sudo venv/bin/mn --lab ab --topo single,2 --detach' 2>&1); rc=$?
echo "  mn --lab ab --detach: $(tail -n 1 <<< "$out"), exit code $rc"
[ "$rc" = 1 ] && grep -q 'a lab with the id ab runs already' <<< "$out" || bad+=( "mn --detach was not refused with the id in use" )
util/m ab.h1 ping -c1 -W1 10.0.0.2 > /dev/null 2>&1 && echo "  the lab in the terminal pings" || bad+=( "the lab in the terminal does not ping after the refused start" )
touch "$CHECK_DIR/stop"; wait "$mp"; mp=
gone ab "the stop of the lab in the terminal"

for b in "${bad[@]}"; do echo "BAD: $b"; done
[ ${#bad[@]} = 0 ] || fail "${#bad[@]} faults (BAD lines above)"
pass "a failed start showed its error, a kill -9 and a start over its time limit left nothing and freed the id, and a refused start left the lab in the terminal alone"
