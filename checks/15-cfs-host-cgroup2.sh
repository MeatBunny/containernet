#!/bin/bash
# mn --host cfs,cpu=.5 --pin on cgroup v2: cpu.max, pinned cores, shell/popen/util/m in the host cgroup; setCPUs lists; sched=rt refused without a stale shell
. "$CHECKS/lib.sh"
trap clean_mn EXIT
grep -q '^cgroup2 /sys/fs/cgroup ' /proc/mounts || skip "/sys/fs/cgroup is not a cgroup2 mount"
n=$(grep -c ^processor /proc/cpuinfo)   # not the model name "Common KVM processor"
want_max="$((50000 * n)) 100000"
out=$(root timeout 180 mn --host cfs,cpu=.5 --pin <<EOF 2>&1
py 'CHK path ' + h1.cgroupPath
py 'CHK h1max ' + open(h1.cgroupPath + '/cpu.max').read().strip()
py 'CHK allowed ' + open(h1.cgroupPath + '/../cpuset.cpus.effective').read().strip()
py 'CHK cpus ' + ' '.join(open(h.cgroupPath + '/cpuset.cpus').read().strip() for h in (h1,h2))
h1 echo CHK h1shell \$(cat /proc/self/cgroup) \$(grep Cpus_allowed_list /proc/self/status)
h2 echo CHK h2shell \$(grep Cpus_allowed_list /proc/self/status)
py 'CHK popen ' + h1.popen( 'cat /proc/self/cgroup' ).communicate()[ 0 ].decode()
sh echo CHK utilm \$(bash $D/util/m h1 cat /proc/self/cgroup)
pingall
exit
EOF
)
echo "$out" | grep -E 'CHK|\(cfs|dropped|rror|xception'
v() { echo "$out" | sed -n "s/^.*CHK $1 //p" | head -n 1 | tr -d '\r'; }
IFS=, read -r first second _ <<< "$(v allowed)"
want_h1=${first%-*}
want_h2=${second%-*}
if [[ $first == *-* ]]; then want_h2=$((want_h1 + 1)); fi
want_h2=${want_h2:-$want_h1}
echo "cores $n: want h1 cpu.max '$want_max', h1 pinned to $want_h1, h2 pinned to $want_h2"
[ "$(v h1max)" = "$want_max" ] || fail "h1 cpu.max is '$(v h1max)'"
[ "$(v cpus)" = "$want_h1 $want_h2" ] || fail "cpuset.cpus of h1 h2 is '$(v cpus)'"
path=$(v path)
[[ $path == /sys/fs/cgroup/*/* ]] || fail "missing delegated host group: '$path'"
group=0::${path#/sys/fs/cgroup}
[ "$(v h1shell)" = "$group Cpus_allowed_list: $want_h1" ] || fail "h1 shell: '$(v h1shell)'"
[ "$(v h2shell)" = "Cpus_allowed_list: $want_h2" ] || fail "h2 shell: '$(v h2shell)'"
[ "$(v popen)" = "$group" ] || fail "h1.popen() runs in '$(v popen)'"
[ "$(v utilm)" = "$group" ] || fail "util/m h1 runs in '$(v utilm)'"
[ ! -e "$path" ] || fail "h1 cgroup survived stop"
echo "$out" | grep -q 'Results: 0% dropped' || fail "pingall of the cfs hosts"

cat > "$CHECK_DIR/cg.py" <<'EOF'
import os
import re
import time
from pathlib import Path
from mininet.net import Mininet
from mininet.node import CPULimitedHost
from mininet.log import setLogLevel
from mininet.util import quietRun
setLogLevel( 'warning' )
try:
    CPULimitedHost( 'h9', sched='rt' )
    print( 'CHK rt no exception' )
except Exception as e:  # pylint: disable=broad-except
    print( 'CHK rt %s' % str( e ).strip() )
time.sleep( .5 )
# the pattern is split so that the text of this file does not hold it
print( 'CHK rtshells %r' % quietRun( [ 'pgrep', '-f', 'mini' + 'net:h9$' ] ).strip() )
net = Mininet( host=CPULimitedHost, controller=None )
h1 = net.addHost( 'h1' )
net.start()
allowed = sorted( os.sched_getaffinity( h1.pid ) )
first = allowed[ :2 ]
cores = ','.join( map( str, first ) )
if len( first ) == 2 and first[ 1 ] == first[ 0 ] + 1:
    cores = '%d-%d' % tuple( first )
h1.setCPUs( first )
print( 'CHK list %s %s' % ( quietRun( 'cat ' + h1.cgroupPath + '/cpuset.cpus' ).strip(),
                            h1.cmd( 'grep Cpus_allowed_list /proc/self/status' ).split()[ -1 ] ) )
print( 'CHK want %s' % cores, flush=True )
possible = Path( '/sys/devices/system/cpu/possible' ).read_text()
invalid = int( re.findall( r'\d+', possible )[ -1 ] ) + 1
print( 'CHK invalid', invalid )
try:
    h1.setCPUs( invalid )
except ValueError as exc:
    print( exc )
else:
    raise AssertionError( 'invalid cores accepted' )
finally:
    net.stop()
EOF
out=$(root timeout 120 python3 "$CHECK_DIR/cg.py" 2>&1); rc=$?
echo "$out"
[ "$rc" = 0 ] || fail "setCPUs test"
echo "$(v rt)" | grep -q "CPULimitedHost has only sched='cfs'" || fail "sched=rt: '$(v rt)'"
[ "$(v rtshells)" = "''" ] || fail "sched=rt left the shell $(v rtshells)"
[ "$(v list)" = "$(v want) $(v want)" ] || fail "setCPUs list: cpuset.cpus and shell '$(v list)', want '$(v want)'"
echo "$out" | grep -Fq "error: setCPUs: cpuset.cpus=$(v invalid):" || fail "no error for CPU $(v invalid)"
pass "cpu.max, --pin cores, cgroup of shell/popen/util/m, setCPUs list and error, sched=rt refused"
