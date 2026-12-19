#!/bin/bash
# Two labs with an id open xterms on one TCP display: the start and the stop of the xterms of the second lab keep the X11 tunnels, the cookie files and the window of the first lab, and the stop of the first lab leaves none of them
. "$CHECKS/lib.sh"

apt_helper xvfb xauth x11-utils
dpy=:95 XA=$HOME/.Xauthority
[ -e "$XA" ] && cp -p "$XA" "$CHECK_DIR/xa.bak"
cleanup() { touch "$CHECK_DIR/stop-ab" "$CHECK_DIR/stop-cd"; clean_mn; kill "${XP:-}" 2>/dev/null; if [ -e "$CHECK_DIR/xa.bak" ]; then cp -p "$CHECK_DIR/xa.bak" "$XA"; else rm -f "$XA"; fi; }
trap cleanup EXIT

# An X server on TCP with a cookie, as in check 54: each host with
# privatePids gets an X11 tunnel and a cookie file
cookie=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
xauth -q -f "$CHECK_DIR/server.auth" add $dpy . "$cookie"
Xvfb $dpy -auth "$CHECK_DIR/server.auth" -listen tcp -noreset > "$CHECK_DIR/xvfb.log" 2>&1 & XP=$!
for _ in $(seq 50); do [ -e /tmp/.X11-unix/X${dpy#:} ] && break; sleep 0.2; done
xauth -q -f "$XA" add "unix$dpy" . "$cookie"
export DISPLAY=localhost$dpy; unset XAUTHORITY
xwininfo -root > /dev/null 2>&1 || fail "precondition: the user cannot connect to $DISPLAY"

# lab.py <id>: the lab starts the xterm of h1, writes ready-<id> and stops
# when stop-<id> exists
cat > "$CHECK_DIR/lab.py" << 'EOF'
import os, sys, time
from pathlib import Path
from mininet.net import Mininet
from mininet.log import setLogLevel
setLogLevel( 'warning' )
lab, d = sys.argv[ 1 ], os.path.dirname( sys.argv[ 0 ] )
net = Mininet( controller=None, lab=lab, xterms=True )
net.addHost( 'h1', privatePids=True )
net.start()
open( '%s/ready-%s' % ( d, lab ), 'w' ).close()
while not os.path.exists( '%s/stop-%s' % ( d, lab ) ):
    time.sleep( 0.2 )
host = net[ 'h1' ]
group = Path( '/proc/%s/cgroup' % host.pid ).read_text()
assert len( net.terms ) == 2, net.terms
for proc in net.terms:
    actual = Path( '/proc/%s/cgroup' % proc.pid ).read_text()
    print( lab, proc.pid, actual.strip() )
    assert actual == group, ( actual, group )
net.stop()
EOF
# start <id>: start the lab, wait until it is ready
declare -A LP
start() {
    root python3 "$CHECK_DIR/lab.py" "$1" > "$CHECK_DIR/lab-$1.log" 2>&1 &
    LP[$1]=$!
    for _ in $(seq 120); do [ -e "$CHECK_DIR/ready-$1" ] && return; sleep 0.5; done
    cat "$CHECK_DIR/lab-$1.log"; fail "the lab $1 did not start"
}
# stop <id>: stop the lab and wait for its end
stop() {
    touch "$CHECK_DIR/stop-$1"
    wait "${LP[$1]}"
    ! grep -q Traceback "$CHECK_DIR/lab-$1.log" || { cat "$CHECK_DIR/lab-$1.log"; fail "the lab $1 failed"; }
}
tunnels() { pgrep -f '^socat (-lp[^ ]+ )?TCP-LISTEN:6095,' | sort | tr '\n' ' '; }
cookies() { ls /tmp/mn-xauth-* /tmp/??.mn-xauth-* 2> /dev/null | tr '\n' ' '; }
windows() { xwininfo -root -tree 2> /dev/null | grep -c '"host: h1"'; }
# wait_windows <n>: wait until the display shows n windows of h1
wait_windows() { for _ in $(seq 50); do [ "$(windows)" = "$1" ] && return; sleep 0.2; done; }

bad=()
echo "== the lab ab starts its xterm"
start ab
wait_windows 1
ta=$(tunnels) ca=$(cookies)
echo "tunnels: ${ta:-none}, cookie files: ${ca:-none}, windows of h1: $(windows)"
[ -n "$ta" ] && [ -n "$ca" ] && [ "$(windows)" = 1 ] || fail "precondition: the lab ab has no tunnel, cookie file or window"

echo "== the lab cd starts its xterm and stops"
start cd
wait_windows 2
echo "with cd: tunnels: $(tunnels), cookie files: $(cookies), windows of h1: $(windows)"
stop cd
wait_windows 1
echo "after the stop of cd: tunnels: $(tunnels), cookie files: $(cookies), windows of h1: $(windows)"
for p in $ta; do [ -e /proc/$p ] || bad+=( "the tunnel $p of the lab ab is gone" ); done
for f in $ca; do [ -e "$f" ] || bad+=( "the cookie file $f of the lab ab is gone" ); done
[ "$(windows)" = 1 ] || bad+=( "the display shows $(windows) windows of h1, expected the one of the lab ab" )

echo "== the lab ab stops"
stop ab
wait_windows 0
l=$(tunnels) c=$(cookies)
echo "after the stop of ab: tunnels: ${l:-none}, cookie files: ${c:-none}, windows of h1: $(windows)"
[ -z "$l" ] || bad+=( "tunnels left: $l" )
[ -z "$c" ] || bad+=( "cookie files left: $c" )

for b in "${bad[@]}"; do echo "BAD: $b"; done
[ ${#bad[@]} = 0 ] || fail "${#bad[@]} faults (BAD lines above)"
pass "the xterms of the lab cd kept the tunnel, the cookie file and the window of the lab ab, and the stop of ab left none"
