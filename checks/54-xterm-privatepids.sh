#!/bin/bash
# "xterm h1" and "x h1 <client>" of the CLI open their windows for a host with privatePids=True on a TCP display whose cookie is filed under the host name of the machine, as "ssh -X" files it: the host name in h1 is h1
. "$CHECKS/lib.sh"

apt_helper xvfb xauth x11-utils
dpy=:96 XA=$HOME/.Xauthority
[ -e "$XA" ] && cp -p "$XA" "$CHECK_DIR/xa.bak"
cleanup() { clean_mn; kill "${XP:-}" 2>/dev/null; if [ -e "$CHECK_DIR/xa.bak" ]; then cp -p "$CHECK_DIR/xa.bak" "$XA"; else rm -f "$XA"; fi; }
trap cleanup EXIT

# An X server on TCP that accepts only clients with its cookie. sshd files
# the cookie of its display as "unix:<n>", which xauth stores under the
# host name of the machine. A client of a TCP display on localhost looks
# it up by the host name of its own UTS namespace.
cookie=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
xauth -q -f "$CHECK_DIR/server.auth" add $dpy . "$cookie"
Xvfb $dpy -auth "$CHECK_DIR/server.auth" -listen tcp -noreset > "$CHECK_DIR/xvfb.log" 2>&1 & XP=$!
for _ in $(seq 50); do [ -e /tmp/.X11-unix/X${dpy#:} ] && break; sleep 0.2; done
xauth -q -f "$XA" add "unix$dpy" . "$cookie"
export DISPLAY=localhost$dpy; unset XAUTHORITY
echo "DISPLAY=$DISPLAY, the cookies of $XA: $(xauth list | tr '\n' ' ')"
xwininfo -root > /dev/null 2>&1 || fail "precondition: the user cannot connect to $DISPLAY"
o=$(sudo env -u XAUTHORITY HOME=/root DISPLAY=$DISPLAY xwininfo -root 2>&1); echo "root without the cookie: $o" | head -n 2
! grep -q 'Root window' <<< "$o" || fail "precondition: the X server accepts a client without the cookie, the check would prove nothing"

cat > "$CHECK_DIR/lab.py" << 'EOF'
import sys
from pathlib import Path
from time import sleep
from mininet.cli import CLI
from mininet.net import Mininet
net = Mininet( controller=None )
net.addHost( 'h1', privatePids=True )
net.start()
print( 'host name in h1:', net[ 'h1' ].cmd( 'hostname' ).strip() )
CLI( net, script=sys.argv[ 1 ] )
group = Path( net[ 'h1' ].cgroupPath )
# The windows show before the terminals run their commands. Until then, the
# fork of a terminal is one more xterm: wait for the bash and the sleep.
for _ in range( 50 ):
    names = []
    for pid in ( group / 'cgroup.procs' ).read_text().split():
        try:
            names.append( Path( '/proc', pid, 'comm' ).read_text().strip() )
        except ( FileNotFoundError, ProcessLookupError ):
            pass  # The second tunnel can exit when its port is already in use.
    # The other bash is the shell of h1
    ready = ( names.count( 'xterm' ) == 2 and names.count( 'bash' ) >= 2 and
              'sleep' in names and 'socat' in names )
    if ready:
        break
    sleep( .2 )
print( group, names )
assert ready, names
net.stop()
EOF
# The CLI waits until the watcher looked for the windows, at most 30 s.
# The client of "x h1" runs no shell: the prompt of a shell of root can
# replace the title x-h1 between two looks of the watcher.
printf 'xterm h1\nx h1 xterm -title x-h1 -e sleep 60\nsh for i in $(seq 60); do [ -e %s/done ] && break; sleep 0.5; done\n' "$CHECK_DIR" > "$CHECK_DIR/cli.txt"
( for _ in $(seq 50); do t=$(xwininfo -root -tree 2>/dev/null); grep -q '"Node: h1"' <<< "$t" && grep -q '"x-h1"' <<< "$t" && break; sleep 0.5; done
  grep -o '"Node: h1"\|"x-h1"' <<< "$t" | sort -u > "$CHECK_DIR/found"; touch "$CHECK_DIR/done" ) & WP=$!
root python3 "$CHECK_DIR/lab.py" "$CHECK_DIR/cli.txt" > "$CHECK_DIR/mn.log" 2>&1; rc=$?
wait $WP
grep -v '^\s*$' "$CHECK_DIR/mn.log" | tail -n 12; echo "lab exit code $rc"
! grep -q 'Traceback' "$CHECK_DIR/mn.log" || fail "the lab failed"
[ "$rc" = 0 ] || fail "the lab exit code is $rc"
grep -q 'host name in h1: h1$' "$CHECK_DIR/mn.log" || fail "precondition: the host name in h1 is not h1"
w=$(tr '\n' ' ' < "$CHECK_DIR/found"); echo "windows on the display: ${w:-none}"
grep -q '"Node: h1"' "$CHECK_DIR/found" || fail "no window of 'xterm h1' on the display"
grep -q '"x-h1"' "$CHECK_DIR/found" || fail "no window of 'x h1 xterm' on the display"
left=$(ls -d /tmp/mn-xauth-* 2> /dev/null); [ -z "$left" ] || fail "the stop of the lab left the cookie files $left"
pass "xterm h1 and x h1 xterm opened their windows on the TCP display $DISPLAY in a host with privatePids"
