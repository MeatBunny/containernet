#!/bin/bash
# The README nested Docker deployment: "sudo docker build" runs the playbook (no systemd), pip install with the extra test and make install-manpages of the final tree, the image has mnexec, both man pages, the Mininet tools and the extra test (pytest, pexpect), and the default "sudo docker run" example pings on a machine without Open vSwitch and its kernel module. Takes about 7.5 minutes.
. "$CHECKS/lib.sh"
img=containernet/containernet
images_note
ovs=openvswitch-switch; [ -e /usr/lib/systemd/system/$ovs.service ] || ovs=openvswitch
trap 'sudo systemctl start $ovs; clean_mn; sudo docker rm -f containernet > /dev/null 2>&1; images_restore' EXIT
v=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' mininet/net.py)

b='sudo docker build -t containernet/containernet .'
r="sudo docker run --name containernet -it --rm --privileged --pid='host' --net='host' -v /var/run/docker.sock:/var/run/docker.sock containernet/containernet"
for c in "$b" "$r"; do grep -Fxq "$c" README-beta.md || fail "the README has no line: $c"; done
echo "== \$ $b"
t=$SECONDS; download "$CHECK_DIR/build.log" sudo docker build -t $img .; rc=$?
grep -A1 'PLAY RECAP' "$CHECK_DIR/build.log"; tail -n 3 "$CHECK_DIR/build.log"; echo "exit code $rc in $((SECONDS - t)) s"
[ "$rc" = 0 ] || { show_cause "$CHECK_DIR/build.log"; fail "the README docker build failed"; }
grep -q 'failed=0' "$CHECK_DIR/build.log" || fail "the playbook in the image build failed"

echo "== content of the image"
sudo docker run --rm --entrypoint /bin/bash $img -c '. /opt/venv/bin/activate
    echo "mnexec -v: $(mnexec -v)"; mn --version
    for p in mn mnexec; do f=/usr/share/man/man1/$p.1; [ -e $f ] && echo "$f: $(grep -m 1 "^\.TH" $f), tracebacks: $(grep -c Traceback $f)"; done
    for x in ip bridge xhost pycodestyle ovs-testcontroller ovs-vsctl pytest sshd; do echo "$x: $(command -v $x)"; done
    echo "import pexpect: $(python3 -c "import pexpect" 2>&1 && echo ok)"
    find /etc/systemd/system -name "ssh*" -printf "enabled SSH unit: %p\n"' > "$CHECK_DIR/img.log" 2>&1
cat "$CHECK_DIR/img.log"
grep -qx "mnexec -v: $v" "$CHECK_DIR/img.log" || fail "mnexec -v in the image is not $v"
[ "$(grep -c 'tracebacks: 0$' "$CHECK_DIR/img.log")" = 2 ] || fail "a man page is missing or holds a traceback"
! grep -qE '^[a-z-]+: $' "$CHECK_DIR/img.log" || fail "a tool is missing in the image"
grep -qx "import pexpect: ok" "$CHECK_DIR/img.log" || fail "the image lacks the Python packages of the extra test"
! grep '^enabled SSH unit' "$CHECK_DIR/img.log" || fail "the image enables the SSH server"

echo "== entrypoint arguments, without the Docker socket, which only a Docker host needs"
sudo docker run --rm --privileged "$img" \
    printf '<%s>' 'two words' '' '*' > "$CHECK_DIR/args.log" || fail "entrypoint command failed"
grep -Fxq '<two words><><*>' "$CHECK_DIR/args.log" || fail "entrypoint changed the arguments"
sudo docker run --rm --privileged -v /var/run/docker.sock:/var/run/docker.sock "$img" \
    ss -Hltn 'sport = :22' > "$CHECK_DIR/ss.log" || fail "ss failed in the image"
! grep LISTEN "$CHECK_DIR/ss.log" || fail "the image listens on port 22"

echo "== the machine has only Docker: no Open vSwitch runs and its kernel module is not loaded"
sudo systemctl stop $ovs
sudo ovs-dpctl show > "$CHECK_DIR/dp.log" || fail "ovs-dpctl show failed"
for dp in $(sed -n 's/^\([^ ].*\):$/\1/p' "$CHECK_DIR/dp.log"); do need "the datapath $dp stays" sudo ovs-dpctl del-dp "$dp"; done
need "the kernel module openvswitch stays loaded" sudo rmmod openvswitch

echo "== \$ ${r/ -it / -i } (input pingall, exit; -i: the check has no terminal)"
printf 'py "controller-group " + c0.cgroupPath + " " + open("/proc/"+str(c0.pid)+"/cgroup").read().strip()\npingall\nexit\n' | eval "timeout 300 ${r/ -it / -i }" > "$CHECK_DIR/run.log" 2>&1; rc=$?
grep -E 'Results|rror' "$CHECK_DIR/run.log"; echo "exit code $rc"
[ "$rc" = 0 ] || { tail -n 5 "$CHECK_DIR/run.log"; fail "docker run of the default example failed"; }
grep -Eq 'controller-group /sys/fs/cgroup(/cn-default-[a-f0-9]+/c0) 0::\1' "$CHECK_DIR/run.log" || fail "controller outside its group"
[ "$(grep -c 'Results: 0% dropped' "$CHECK_DIR/run.log")" = 2 ] || fail "the default example or its pingall lost packets"
pass "README docker build ($((SECONDS / 60)) min), image content, default example 0% dropped"
