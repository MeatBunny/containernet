#!/bin/bash
# mnexec -g <group> on cgroup v2 runs the command in /sys/fs/cgroup/<group>, a group that does not exist gives an error, mnexec -a names a failed setns, and the old option -r for real-time scheduling is gone
. "$CHECKS/lib.sh"
grep -q '^cgroup2 /sys/fs/cgroup ' /proc/mounts || skip "/sys/fs/cgroup is not a cgroup2 mount"
g=mnexeccheck
trap 'sudo rmdir /sys/fs/cgroup/$g 2> /dev/null' EXIT
echo "mnexec: $(root sh -c 'command -v mnexec'), version $(root mnexec -v)"
sudo mkdir /sys/fs/cgroup/$g || fail "cannot make the cgroup $g"
o=$(root mnexec -g $g cat /proc/self/cgroup 2>&1); rc=$?
echo "mnexec -g $g cat /proc/self/cgroup: exit code $rc, '$o'"
[ "$rc" = 0 ] && [ "$o" = "0::/$g" ] || fail "mnexec -g $g did not run the command in the cgroup $g"
o=$(root mnexec -g nogroup$$ true 2>&1); rc=$?
echo "mnexec -g nogroup$$ true: exit code $rc, '$o'"
[ "$rc" != 0 ] && grep -q 'could not add to cgroup' <<< "$o" || fail "mnexec -g with a group that does not exist gave no error"
# setns() into a mount namespace needs CAP_SYS_CHROOT
o=$(root setpriv --bounding-set=-sys_chroot mnexec -a $$ true 2>&1); rc=$?
echo "mnexec -a without CAP_SYS_CHROOT: exit code $rc, '$o'"
[ "$rc" != 0 ] && grep -q '^setns: ' <<< "$o" || fail "mnexec -a does not name the failed setns"
o=$(root mnexec -r 1 true 2>&1); rc=$?
echo "mnexec -r 1 true: exit code $rc, $(head -n 1 <<< "$o")"
[ "$rc" != 0 ] || fail "mnexec still accepts -r"
# Even a descriptor above a subsequently lowered soft limit must close.
root bash -c 'exec 200</dev/null; ulimit -Sn 100; exec mnexec -c test ! -e /proc/self/fd/200' || fail "mnexec -c leaked descriptor 200"
pass "mnexec -g puts the command into the cgroup v2 group, an unknown group and a failed setns give an error, -r is gone"
