#!/bin/bash
# Labs with the same node names run at the same time with mn --lab: each pings, NetworkManager leaves the devices of the labs with an id alone, a failed or refused mn leaves the other labs alone, mn -c keeps the labs with an id, mn -c --lab removes one lab, mn -c --all removes all, and the commands of README-beta.md run as written
. "$CHECKS/lib.sh"
declare -A LP
# ended <pid>: wait at most 60 s for the end of the process
ended() { local _; for _ in $(seq 120); do [ -e /proc/$1 ] || return 0; sleep 0.5; done; return 1; }
finish() {
    local l
    for l in 99 98 ab ac cd - mn rab rcd; do touch "$CHECK_DIR/stop-$l"; done
    for l in "${!LP[@]}"; do ended "${LP[$l]}" || sudo kill -9 "${LP[$l]}"; done
    clean_mn
    for l in "${DUMMIES[@]}"; do sudo ip link del "$l"; done
}
DUMMIES=()
trap finish EXIT

# lab.py <id or -> <ipBase> [lxbr]: a lab that stays up until stop-<id or ->
# exists, with LinuxBridge for lxbr. The longest names: a switch name of 12
# characters, a switch of 7 characters with port 9 in the namespace of the
# machine, a NAT of 7 characters.
cat > "$CHECK_DIR/lab.py" <<'EOF'
import os, sys, time
from mininet.net import Containernet
from mininet.node import Controller, OVSSwitch
from mininet.nodelib import LinuxBridge
from mininet.log import setLogLevel
setLogLevel( 'warning' )
lab, d = sys.argv[ 1 ].strip( '-' ), os.path.dirname( sys.argv[ 0 ] )
net = Containernet( controller=Controller, lab=lab, ipBase=sys.argv[ 2 ],
                    waitConnected=True, switch=LinuxBridge
                    if sys.argv[ 3: ] == [ 'lxbr' ] else OVSSwitch )
net.addController( 'c0' )
sa, sb = net.addSwitch( 'sw0123456789' ), net.addSwitch( 'sw01234' )
net.addLink( sa, sb )
net.addLink( net.addHost( 'h1' ), sa )
net.addLink( net.addHost( 'h2' ), sb, port2=9 )
net.addNAT( 'nat0123', connect=sa )
net.start()
with open( '%s/up-%s' % ( d, sys.argv[ 1 ] ), 'w' ) as f:
    f.write( net[ 'h2' ].IP() )
while not os.path.exists( '%s/stop-%s' % ( d, sys.argv[ 1 ] ) ):
    time.sleep( 0.2 )
net.stop()
EOF
# start <id or -> <ipBase> [lxbr]: start lab.py and wait until it runs
start() {
    root python3 "$CHECK_DIR/lab.py" "$@" > "$CHECK_DIR/lab-$1.log" 2>&1 &
    LP[$1]=$!
    for _ in $(seq 120); do [ -s "$CHECK_DIR/up-$1" ] && return; sleep 0.5; done
    cat "$CHECK_DIR/lab-$1.log"; fail "the lab $1 did not start"
}
# pings <id or -> [address]: h1 of the lab pings h2 through util/m
pings() {
    local p=${1#-}; p=${p:+$p.}
    util/m "${p}h1" ping -c1 -W2 "${2:-$(cat "$CHECK_DIR/up-$1")}" > /dev/null 2>&1
}
# left <id or -> [logs]: the objects of the lab that are left, by their
# marks. A stop keeps the log files, mn -c removes them: with logs also them.
left() {
    local id=${1#-} g n
    if [ -n "$id" ]; then
        g=$(( (0x63 << 24) | (0x6e << 16) | ($(printf %d "'${id:0:1}") << 8) | $(printf %d "'${id:1:1}") ))
        pgrep -af "^bash --norc --noediting -is mininet:$id\\." | sed 's/^/shell: /'
        ip -o link show group $g | awk -F': ' '{print "device: " $2}'
        [ -z "${2:-}" ] || sudo ls /var/log/mininet 2> /dev/null | grep "^$id\\." | sed 's/^/log: /'
    else
        pgrep -af '^bash --norc --noediting -is mininet:[^.]+$' | sed 's/^/shell: /'
        ip -o link show group default | grep -o '[^ ]*-eth[0-9]*' | sed 's/^/device: /'
        [ -z "${2:-}" ] || sudo ls /var/log/mininet 2> /dev/null | grep -Ev '^[a-z0-9]{2}\..+\.log$' | sed 's/^/log: /'
    fi
    for n in $(sudo ovs-vsctl list-br); do
        [ -n "$(sudo ovs-vsctl br-get-external-id "$n" containernet)" ] &&
            [ "$(sudo ovs-vsctl br-get-external-id "$n" containernet-lab)" = "$id" ] && echo "bridge: $n"
    done
}
bad=()
# gone <id or -> <text> [logs]: nothing of the lab is left
gone() { local l; l=$(left "$1" "${3:-}"); [ -z "$l" ] || { echo "$l" | sed 's/^/  /'; bad+=( "$2: objects of the lab $1 left" ); }; }
# up <text> <id or ->...: each lab pings
up() { local t=$1 l; shift; for l; do pings "$l" && echo "  the lab $l pings" || bad+=( "$t: the lab $l does not ping" ); done; }

# NetworkManager: the state of a device, and the devices of the machine that
# must keep their state. A device with an address and without a rule for
# unmanaged devices is "connected (externally)".
NM=$(systemctl is-active NetworkManager 2> /dev/null)
nmstate() { nmcli -g GENERAL.STATE device show "$1" 2> /dev/null; }
if [ "$NM" = active ]; then
    n=200
    for d in ens3 eth0.100; do
        ip link show "$d" > /dev/null 2>&1 && continue
        sudo ip link add "$d" type dummy && DUMMIES+=( "$d" )
        sudo ip address add 192.0.2.$((n++))/32 dev "$d"; sudo ip link set "$d" up
    done
    sleep 5
    declare -A NMBEFORE
    for d in ens3 eth0.100; do NMBEFORE[$d]=$(nmstate "$d"); done
fi

echo "== 1: the labs 99 and ab and a lab without an id with the longest names"
start 99 198.18.20.0/24; start ab 198.18.21.0/24; start - 198.18.22.0/24
ip -o link show | grep -o ' 99\.[^:@]*' | tr '\n' ' '; echo
up "phase 1" 99 ab -
for n in 99.sw0123456789 99.sw01234-eth9 99.nat0123-eth0 sw0123456789 nat0123-eth0; do
    ip link show "$n" > /dev/null 2>&1 || bad+=( "phase 1: no device $n" )
done
if [ "$NM" = active ]; then
    echo "== 1: NetworkManager, also with the LinuxBridge labs 98 and ac"
    start 98 198.18.24.0/24 lxbr; start ac 198.18.25.0/24 lxbr
    up "phase 1" 98 ac
    # A bridge with an address, as a user gives it to reach the lab
    sudo ip address add 192.0.2.98/32 dev 98.sw0123456789
    sudo ip address add 192.0.2.99/32 dev ac.sw0123456789
    sleep 5
    for id in 99 ab 98 ac; do
        g=$(( (0x63 << 24) | (0x6e << 16) | ($(printf %d "'${id:0:1}") << 8) | $(printf %d "'${id:1:1}") ))
        for d in $(ip -o link show group $g | awk -F': ' '{print $2}' | cut -d@ -f1); do
            st=$(nmstate "$d"); echo "  $d: $st"
            case $st in *unmanaged*) ;; *) bad+=( "phase 1: NetworkManager shows $d as $st, not unmanaged" ) ;; esac
        done
    done
    for d in ens3 eth0.100; do
        st=$(nmstate "$d"); echo "  $d: $st (before the labs: ${NMBEFORE[$d]})"
        [ "$st" = "${NMBEFORE[$d]}" ] || bad+=( "phase 1: $d changed from ${NMBEFORE[$d]} to $st" )
    done
    touch "$CHECK_DIR/stop-98" "$CHECK_DIR/stop-ac"
    ended "${LP[98]}" && ended "${LP[ac]}" || bad+=( "phase 1: the labs 98 and ac did not stop" )
    gone 98 "phase 1"; gone ac "phase 1"
fi
touch "$CHECK_DIR/stop-99" "$CHECK_DIR/stop--"
ended "${LP[99]}" && ended "${LP[-]}" || bad+=( "phase 1: the labs 99 and - did not stop" )
gone 99 "phase 1"; gone - "phase 1"
start cd 198.18.23.0/24

echo "== 2: four mn --lab at once"
mp=()
for id in ef gh 12 x9; do
    root mn --lab $id --topo linear,3 --test pingall > "$CHECK_DIR/mn-$id.log" 2>&1 &
    mp+=( $! )
done
wait "${mp[@]}"
for id in ef gh 12 x9; do
    r=$(grep -o 'Results: [0-9]*% dropped' "$CHECK_DIR/mn-$id.log"); echo "  mn --lab $id: ${r:-no result}"
    [ "$r" = 'Results: 0% dropped' ] || { tail -n 5 "$CHECK_DIR/mn-$id.log"; bad+=( "phase 2: mn --lab $id did not ping" ); }
    gone $id "phase 2"
done

echo "== 3: mn --lab ab again"
root mn --lab ab --test none > "$CHECK_DIR/mn-ab.log" 2>&1; rc=$?
echo "  exit code $rc: $(grep -i 'lab' "$CHECK_DIR/mn-ab.log" | head -n 1)"
[ $rc = 1 ] && grep -q 'a lab with the id ab runs already' "$CHECK_DIR/mn-ab.log" || bad+=( "phase 3: the second mn --lab ab was not refused with LabInUse" )
up "phase 3" ab

echo "== 4: mn --lab ef with a foreign listener on its controller port"
port=$((16653 + 36 * 14 + 15))
socat TCP-LISTEN:$port,fork,reuseaddr EXEC:true & sp=$!
sleep 0.5
root mn --lab ef --test none > "$CHECK_DIR/mn-ef.log" 2>&1; rc=$?
kill $sp
echo "  exit code $rc: $(grep -m 1 'port' "$CHECK_DIR/mn-ef.log")"
[ $rc = 1 ] || bad+=( "phase 4: mn --lab ef did not fail, exit code $rc" )
up "phase 4" ab cd
gone ef "phase 4" logs

echo "== 5: two mn without --lab"
printf 'sh while [ ! -e %s/stop-mn ]; do sleep 0.2; done\nexit\n' "$CHECK_DIR" > "$CHECK_DIR/cli.txt"
root mn --topo single,2 < "$CHECK_DIR/cli.txt" > "$CHECK_DIR/mn-1.log" 2>&1 & mp=$!
# Up when h1 pings: the switch waits for the controller
for _ in $(seq 60); do pings - 10.0.0.2 && break; sleep 0.5; done
root mn --test none > "$CHECK_DIR/mn-2.log" 2>&1; rc=$?
echo "  exit code $rc: $(grep -i 'lab' "$CHECK_DIR/mn-2.log" | head -n 1)"
[ $rc = 1 ] && grep -q 'a lab without an id runs already' "$CHECK_DIR/mn-2.log" || bad+=( "phase 5: the second mn was not refused with LabInUse" )
pings - 10.0.0.2 && echo "  the first mn pings" || bad+=( "phase 5: the first mn does not ping" )

echo "== 6: mn -c"
root mn -c > "$CHECK_DIR/clean.log" 2>&1 || bad+=( "phase 6: mn -c failed" )
tail -n 2 "$CHECK_DIR/clean.log" | sed 's/^/  /'
gone - "phase 6" logs
touch "$CHECK_DIR/stop-mn"
ended $mp || bad+=( "phase 6: the first mn did not end after mn -c" )
up "phase 6" ab cd
grep -q 'left: ab cd\.' "$CHECK_DIR/clean.log" || bad+=( "phase 6: mn -c did not name the labs ab and cd" )

echo "== 7: mn -c --lab ab"
root mn -c --lab ab > "$CHECK_DIR/clean.log" 2>&1 || bad+=( "phase 7: mn -c --lab ab failed" )
tail -n 2 "$CHECK_DIR/clean.log" | sed 's/^/  /'
gone ab "phase 7" logs
up "phase 7" cd

echo "== 8: mn -c --all"
root mn -c --all > "$CHECK_DIR/clean.log" 2>&1 || bad+=( "phase 8: mn -c --all failed" )
for l in ab cd -; do gone $l "phase 8" logs; done

echo "== 9: the commands of README-beta.md, as written"
# The processes of the labs ab and cd hold their ids until they end
touch "$CHECK_DIR/stop-ab" "$CHECK_DIR/stop-cd"
ended "${LP[ab]}" && ended "${LP[cd]}" || bad+=( "phase 9: the labs ab and cd of lab.py did not stop" )
doc=$D/README-beta.md
# readme <command>: the README has the command as written
readme() { grep -Fq "$1" "$doc" || bad+=( "phase 9: README-beta.md has no line: $1" ); }
for id in ab cd; do
    c="sudo venv/bin/mn --lab $id --topo single,2"
    echo "  $c"; readme "$c"
    printf 'sh while [ ! -e %s/stop-r%s ]; do sleep 0.2; done\nexit\n' "$CHECK_DIR" $id |
        bash -c "$c" > "$CHECK_DIR/readme-$id.log" 2>&1 &
    LP[r$id]=$!
done
for id in ab cd; do
    c="util/m $id.h1 ping -c1 10.0.0.2"
    [ $id = cd ] || { echo "  $c"; readme "$c"; }
    # Up when h1 pings: the switch waits for the controller
    for _ in $(seq 60); do bash -c "$c" > /dev/null 2>&1 && break; sleep 0.5; done
    bash -c "$c" > /dev/null 2>&1 && echo "  the lab $id pings" || { tail -n 5 "$CHECK_DIR/readme-$id.log"; bad+=( "phase 9: the lab $id of mn --lab $id does not ping" ); }
done
c="sudo venv/bin/mn -c --lab ab"
echo "  $c"; readme "$c"
bash -c "$c" > "$CHECK_DIR/clean.log" 2>&1 || bad+=( "phase 9: $c failed" )
tail -n 2 "$CHECK_DIR/clean.log" | sed 's/^/  /'
gone ab "phase 9" logs
pings cd 10.0.0.2 && echo "  the lab cd pings" || bad+=( "phase 9: the lab cd does not ping after $c" )
grep -q 'left: cd\.' "$CHECK_DIR/clean.log" || bad+=( "phase 9: $c did not name the lab cd" )
touch "$CHECK_DIR/stop-rab" "$CHECK_DIR/stop-rcd"
ended "${LP[rab]}" && ended "${LP[rcd]}" || bad+=( "phase 9: the mn of the labs ab and cd did not end" )
gone cd "phase 9"

for b in "${bad[@]}"; do echo "BAD: $b"; done
[ ${#bad[@]} = 0 ] || fail "${#bad[@]} faults (BAD lines above)"
pass "the labs ran at once and pinged, a failed or refused mn left the other labs alone, mn -c kept the labs with an id, mn -c --lab ab removed only ab, mn -c --all removed all, and the commands of README-beta.md ran as written"
