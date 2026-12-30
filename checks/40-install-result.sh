#!/bin/bash
# The README playbook install left OVS active and enabled at boot, the OVS test controller stopped and disabled, the Mininet packages (iproute2, xhost, pycodestyle), the OVS test controller program (on Rocky Linux built by the playbook from the source of the installed OVS, and not again by a second run), mnexec with its version and man page, the Docker repository of docker_repo_mirror (DOCKER_REPO_MIRROR) and of the distribution rule (with -e docker_source=distribution none, docker.io and the Docker Compose of the distribution), Docker and containerd active and enabled at boot (with Podman: the Podman packages, its API socket, podman-compose of podman_compose_version and its dependencies of podman_compose_requirements from PyPI, and nothing else, in the venv /opt/podman-compose with a link on the PATH, the drop-in of containers.conf that names it as the provider of docker compose and podman compose, no other Compose program and nothing of the Docker repository), NetworkManager (if active) with the unmanaged devices of the playbook and the lab devices unmanaged; the playbook also runs from a clone with another name, refuses before it changes anything the other engine (with Docker on a distribution without Podman 5.7.0 or later for its Podman), a wrong docker_source, stand-ins of moby-engine (not on Rocky Linux) and of the Docker snap (with Podman also a regular file /usr/local/bin/podman-compose, with Docker also a Docker of another source), with Podman ignores -e docker_source=distribution, with Docker CE keeps the source docker.list of an older Docker guide with another key file and apt works, writes its own source again without it, over docker.io of the distribution installs with -e docker_source=distribution and then Docker CE again, and mn --test pingall works
. "$CHECKS/lib.sh"
# undo: takes back the current change of the system, also when the check ends inside it. Its output
# shows that the check still works, and the result of the check comes again as the last line.
undo=: RESULT=
trap 'clean_mn
    if [ "$undo" != : ]; then
        eval "$undo" 2>&1 | sed -u "s/^/way back: /"
        [ ${PIPESTATUS[0]} = 0 ] || echo "NOTE: the check did not take back its change of the system: $undo"
        echo "$RESULT"
    fi' EXIT
take_back() { eval "$undo" && undo=:; }

. /etc/os-release
echo "system: $PRETTY_NAME (ID=$ID ID_LIKE=${ID_LIKE:-} VERSION_CODENAME=${VERSION_CODENAME:-} UBUNTU_CODENAME=${UBUNTU_CODENAME:-})"

# The names of Rocky Linux: the unit of Open vSwitch, the packages, the path of ip
ovs=openvswitch-switch pkgs="iproute2 x11-xserver-utils pycodestyle" ip=/usr/bin/ip
[ "$ID" != rocky ] || ovs=openvswitch pkgs="iproute xhost python3-pycodestyle" ip=/usr/sbin/ip

# Open vSwitch: the playbook enables and starts it
e=$(systemctl is-enabled $ovs 2>&1); a=$(systemctl is-active $ovs 2>&1)
echo "$ovs: is-enabled=$e is-active=$a"
[ "$e" = enabled ] || fail "$ovs is not enabled at boot ($e)"
[ "$a" = active ] || fail "$ovs is not active ($a)"
root ovs-vsctl show > /dev/null || fail "ovs-vsctl show fails"
# The test controller of OVS listens on the port of the Mininet controller
# systemctl writes notes for a SysV service to stderr: only the state counts
e=$(systemctl is-enabled openvswitch-testcontroller 2> /dev/null); a=$(systemctl is-active openvswitch-testcontroller 2>&1)
echo "openvswitch-testcontroller: is-enabled=$e is-active=$a"
[ "$e" != enabled ] || fail "openvswitch-testcontroller is enabled at boot"
[ "$a" != active ] || fail "openvswitch-testcontroller is active"

# Mininet packages
for p in $pkgs; do
    pkg_installed "$p" || fail "package $p is not installed"
done
for f in $ip /usr/sbin/bridge /usr/bin/xhost /usr/bin/pycodestyle; do
    ls -l "$f" || fail "$f is missing"
done
c=$(command -v ovs-testcontroller) && ls -l "$c" || fail "the OVS test controller ovs-testcontroller is not on the PATH"
# Rocky Linux: the playbook builds ovs-testcontroller from the source release
# of the installed Open vSwitch and installs only this program. No package
# owns it, it has the version and the run directory of ovs-vswitchd, it links
# no library of the build, it has the SELinux label of its path, and the build
# directory is gone.
if [ "$ID" = rocky ]; then
    [ "$c" = /usr/bin/ovs-testcontroller ] || fail "ovs-testcontroller is $c, not /usr/bin/ovs-testcontroller"
    # "ovs-vswitchd (Open vSwitch) 3.5.3-5.el10s": the release of the package follows the version
    want=$(ovs-vswitchd --version | head -n 1 | awk '{print $NF}'); want=${want%%-*}
    have=$(ovs-testcontroller --version | head -n 1); echo "ovs-vswitchd $want, $have"
    [ "$have" = "ovs-testcontroller (Open vSwitch) $want" ] || fail "ovs-testcontroller is not of the version $want of ovs-vswitchd"
    unowned=$(for f in /usr/bin/ovs-* /usr/sbin/ovs-*; do rpm -qf "$f" > /dev/null 2>&1 || echo "$f"; done)
    echo "programs of Open vSwitch that no package owns: $unowned"
    [ "$unowned" = "$c" ] || fail "the programs of Open vSwitch that no package owns are not only $c: $unowned"
    l=$(ldd "$c"); echo "$l"
    ! grep -i openvswitch <<< "$l" || fail "$c links a library of the build"
    r=$(strings "$c" | grep -x '/var/run/openvswitch'); echo "run directory in $c: $r"
    [ -n "$r" ] || fail "$c does not use the run directory /var/run/openvswitch of ovs-vswitchd"
    ls -Z "$c"; l=$(sudo restorecon -nv "$c")
    [ -z "$l" ] || fail "the SELinux label of $c is not the label of its path: $l"
    b=$(ls -d /tmp/*.ovs-testcontroller 2> /dev/null); [ -z "$b" ] || fail "the build directory is left: $b"
fi

# mnexec: version from mininet/net.py, man page of mnexec
v=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' mininet/net.py)
mv_=$(mnexec -v 2>&1); echo "mininet/net.py VERSION=$v, $(command -v mnexec) -v: '$mv_'"
[ -n "$v" ] && [ "$mv_" = "$v" ] || fail "mnexec -v ('$mv_') is not the VERSION of mininet/net.py ('$v')"
m=/usr/share/man/man1/mnexec.1
grep -m 1 '^\.TH' "$m" || fail "$m is missing"
grep -q "$v" "$m" || fail "$m does not name version $v"
! grep -q Traceback "$m" || fail "$m holds a Python traceback"

src=/etc/apt/sources.list.d/docker.sources
if [ "$ENGINE" = podman ]; then
    # Podman: the packages of the distribution, podman-compose of PyPI in its
    # own venv as the Compose of Podman, nothing of the Docker repository, the
    # Docker API of Podman for root, which the Python code uses
    for p in podman podman-docker; do
        pkg_installed "$p" || fail "package $p is not installed"
    done
    for p in docker-compose docker-compose-v2 docker-compose-plugin podman-compose; do
        ! pkg_installed "$p" || fail "package $p is installed"
    done
    for f in "$src" /etc/apt/keyrings/docker.asc /etc/yum.repos.d/docker-ce-stable.repo; do
        [ ! -e "$f" ] || fail "the playbook wrote $f for Podman"
    done
    # The rpm key of Docker has the key ID 621e9f35
    [ "$ID" != rocky ] || ! rpm -q gpg-pubkey-621e9f35 || fail "the rpm key of Docker is imported"
    pcv=$(sed -n 's/^ *podman_compose_version: *//p' ansible/install.yml)
    [ -n "$pcv" ] || fail "no podman_compose_version in ansible/install.yml"
    pc=/opt/podman-compose/bin/podman-compose
    iv=$(/opt/podman-compose/bin/pip show podman-compose 2>&1 | sed -n 's/^Version: //p')
    echo "podman-compose $iv in /opt/podman-compose, podman_compose_version $pcv"
    [ "$iv" = "$pcv" ] || fail "the venv /opt/podman-compose has podman-compose '$iv', not $pcv"
    # Its dependencies too have the releases of the playbook, and nothing else is in the venv
    want=$(printf '%s\n' "podman-compose==$pcv" $(sed -n '/^ *podman_compose_requirements:/,/^ *[a-z_]*:/s/^ *- //p' ansible/install.yml) | sort -f)
    have=$(/opt/podman-compose/bin/pip freeze 2>&1 | sort -f)
    echo "the venv /opt/podman-compose:" $have
    [ "${have,,}" = "${want,,}" ] || fail "the venv /opt/podman-compose does not hold exactly the releases of the playbook:" $want
    l=$(readlink /usr/local/bin/podman-compose); echo "/usr/local/bin/podman-compose -> $l"
    [ "$l" = "$pc" ] || fail "/usr/local/bin/podman-compose is no link to $pc"
    # Podman runs podman-compose of the venv without a note
    d=/etc/containers/containers.conf.d/50-containernet.conf; cat "$d" || fail "the playbook did not write $d"
    grep -qx "compose_providers = \[\"$pc\"\]" "$d" || fail "$d does not name $pc"
    grep -qx 'compose_warning_logs = false' "$d" || fail "$d does not turn off the note of the provider"
    for c in docker podman; do
        cv=$(sudo $c compose version 2>&1); echo "$c compose version: $cv"
        ! grep -q 'Executing external compose provider' <<< "$cv" || fail "$c compose prints the note of the provider"
        grep -qx "podman-compose version $pcv" <<< "$cv" || fail "$c compose does not run podman-compose $pcv"
    done
    e=$(systemctl is-enabled podman.socket 2>&1); a=$(systemctl is-active podman.socket 2>&1)
    echo "podman.socket: is-enabled=$e is-active=$a"
    [ "$e" = enabled ] && [ "$a" = active ] || fail "podman.socket is not enabled and active"
    dv=$(root python3 -c 'import docker; print(docker.from_env().version()["Version"])' 2>&1); echo "Podman API: $dv"
    [[ $dv =~ ^[0-9]+\. ]] || fail "the Docker API of Podman does not answer"
    eng="Podman $dv"
else
    # Docker repository: Ubuntu and Debian their own; others the Ubuntu one of
    # UBUNTU_CODENAME, else Debian docker_fallback_release. Debian Testing has
    # no VERSION_ID and no Docker repository.
    fb=$(sed -n 's/^ *docker_fallback_release: *//p' ansible/install.yml)
    case $ID in
        ubuntu) os=ubuntu suite=${VERSION_CODENAME:-} ;;
        debian) os=debian; if [ -n "${VERSION_ID:-}" ]; then suite=$VERSION_CODENAME; else suite=$fb; fi ;;
        *) if [ -n "${UBUNTU_CODENAME:-}" ]; then os=ubuntu suite=$UBUNTU_CODENAME; else os=debian suite=$fb; fi ;;
    esac
    # Docker of the distribution: docker.io and its Docker Compose, nothing of
    # the Docker repository. Else Docker CE from the Docker repository.
    cp=docker-compose; [ -z "${UBUNTU_CODENAME:-}" ] || cp=docker-compose-v2
    echo "docker_source: $DOCKER_SOURCE"
    if [ "$DOCKER_SOURCE" = distribution ]; then
        for p in docker.io $cp; do
            pkg_installed "$p" || fail "package $p is not installed"
        done
        ! pkg_installed docker-ce || fail "package docker-ce is installed"
        for f in "$src" /etc/apt/keyrings/docker.asc; do
            [ ! -e "$f" ] || fail "the playbook wrote $f for Docker of the distribution"
        done
        sudo docker compose version || fail "docker compose of $cp does not run"
        eng="docker.io and $cp of the distribution"
    else
        echo "expected Docker repository: $DOCKER_REPO_MIRROR/$os $suite"; cat "$src" || fail "the playbook did not write $src"
        grep -qxF "URIs: $DOCKER_REPO_MIRROR/$os" "$src" || fail "$src does not use $DOCKER_REPO_MIRROR/$os"
        grep -qx "Suites: $suite" "$src" || fail "$src does not use suite $suite"
        apt-cache policy docker-ce | sed -n '1,8p'
        apt-cache policy docker-ce | grep -qF " $DOCKER_REPO_MIRROR/$os $suite/" || fail "docker-ce does not come from $DOCKER_REPO_MIRROR/$os $suite"
        eng="Docker $DOCKER_REPO_MIRROR/$os $suite"
    fi
    dv=$(sudo docker version --format '{{.Server.Version}}' 2>&1); echo "Docker server: $dv"
    [[ $dv =~ ^[0-9]+\. ]] || fail "the Docker server does not answer"
    # The package starts Docker, a system preset (Kali) can leave it off at boot
    for u in docker containerd; do
        e=$(systemctl is-enabled $u 2>&1); a=$(systemctl is-active $u 2>&1)
        echo "$u: is-enabled=$e is-active=$a"
        [ "$e" = enabled ] && [ "$a" = active ] || fail "$u is not enabled at boot and active"
    done
fi

# NetworkManager: the file of the playbook is in its configuration, and it
# leaves the devices of a lab alone
nm="NetworkManager not active"
if systemctl -q is-active NetworkManager; then
    want=$(sed -n 's/^ *unmanaged-devices+=//p' ansible/install.yml)
    have=$(sudo NetworkManager --print-config | sed -n '/^\[keyfile\]/,/^\[/s/^unmanaged-devices=//p')
    echo "playbook: $want"; echo "NetworkManager unmanaged-devices: $have"
    [ -n "$want" ] || fail "no unmanaged-devices+= in ansible/install.yml"
    IFS=';' read -ra specs <<< "$want"
    for s in "${specs[@]}"; do
        [[ ";${have//,/;};" == *";$s;"* ]] || fail "unmanaged-devices of NetworkManager lacks $s"
    done
    sudo ip link add cnetck0 type bridge || fail "no bridge cnetck0"
    cat > "$CHECK_DIR/nm.py" <<'EOF'
import subprocess, time
from mininet.net import Containernet
from mininet.node import OVSSwitch
net = Containernet()
s1 = net.addSwitch( 's1', cls=OVSSwitch, failMode='standalone' )
sw = net.addSwitch( 'sw-nm0', cls=OVSSwitch, failMode='standalone' )
net.addLink( net.addHost( 'h1' ), s1 )
net.addLink( net.addHost( 'h2' ), sw )
net.addExternal( 'cnetck0', s1 )
net.start()
time.sleep( 5 )
print( subprocess.run( [ 'nmcli', '-t', '-f', 'DEVICE,STATE', 'device' ],
                       capture_output=True, text=True ).stdout )
net.stop()
EOF
    root python3 "$CHECK_DIR/nm.py" > "$CHECK_DIR/nm.log" 2>&1; rc=$?
    sudo ip link del cnetck0
    lab=$(grep -E '^(s1|sw-nm0|s1-eth[0-9]+|sw-nm0-eth[0-9]+|cnxv[0-9]+[ab]|ovs-system):' "$CHECK_DIR/nm.log"); echo "nmcli in a lab:" $lab
    [ "$rc" = 0 ] && [ "$(wc -l <<< "$lab")" -ge 7 ] || { tail -n 5 "$CHECK_DIR/nm.log"; fail "the lab for NetworkManager failed (exit code $rc)"; }
    ! grep -v ':unmanaged$' <<< "$lab" || fail "NetworkManager manages a lab device"
    nm="NetworkManager leaves the lab alone"
fi

# The README playbook command on a copy of the tree with another name
n=$CHECK_DIR/my-net; mkdir "$n" && tar -C "$D" --exclude=./venv -cf - . | tar -C "$n" -xf - || fail "no copy of the tree in $n"
echo "== ${PLAY[*]} $n/ansible/install.yml"
download "$CHECK_DIR/play.log" "${PLAY[@]}" "$n/ansible/install.yml"; rc=$?
grep -A1 'PLAY RECAP' "$CHECK_DIR/play.log"; echo "exit code $rc"
[ "$rc" = 0 ] && grep -q 'failed=0' "$CHECK_DIR/play.log" || { grep -A3 -m 3 'fatal:' "$CHECK_DIR/play.log"; fail "the playbook failed in a clone named my-net"; }
# Rocky Linux: the second run keeps the controller of the right version
if [ "$ID" = rocky ]; then
    t=$(grep -A1 -F 'TASK [Build ovs-testcontroller]' "$CHECK_DIR/play.log"); echo "$t"
    grep -q '^skipping:' <<< "$t" || fail "the second run of the playbook built ovs-testcontroller again"
fi
# refuse <message> <option...>: the playbook with the options stops with the
# message before it changes anything: only the update of the apt cache may
# change, no task of the install runs
nr=0
refuse() {
    local m=$1 l t rc
    shift
    nr=$((nr + 1)) l=$CHECK_DIR/refuse$nr.log
    r=(sudo ansible-playbook -i "localhost," -c local "$@" ansible/install.yml)
    echo "== ${r[*]}"
    download "$l" "${r[@]}"; rc=$?
    grep -A1 'PLAY RECAP' "$l"; grep -m 1 'fatal:' "$l"; echo "exit code $rc"
    [ "$rc" != 0 ] && grep -q -E "\"msg\": \"($m)" "$l" || fail "the playbook did not refuse $*"
    t=$(awk '/^TASK \[/ { t = $0; sub(/^TASK \[/, "", t); sub(/\] \**$/, "", t) } /^changed:/ { print t }' "$l" | grep -vx 'Update the apt cache') &&
        fail "the playbook changed the system before it refused $*: $t"
    t=$(grep -E '^TASK \[(Install|Add|Download)' "$l") && fail "the playbook ran tasks of the install before it refused $*: $t"
}
# play <log> <option...>: the playbook of the tree with the options passes
play() {
    local l=$CHECK_DIR/$1 rc
    shift
    echo "== ${PLAY[*]} $* ansible/install.yml"
    download "$l" "${PLAY[@]}" "$@" ansible/install.yml; rc=$?
    grep -A1 'PLAY RECAP' "$l"; echo "exit code $rc"
    [ "$rc" = 0 ] && grep -q 'failed=0' "$l" || { grep -A3 -m 3 'fatal:' "$l"; fail "the playbook failed with the options: $*"; }
}
# The other engine. Docker: a distribution without Podman 5.7.0 or later
# is refused for its Podman first.
o=podman; [ "$ENGINE" = docker ] || o=docker
m='Podman is installed|On Rocky Linux, Containernet works only with Podman'
if [ "$ENGINE" = docker ]; then
    pv=$(apt-cache policy podman | sed -n 's/^ *Candidate: //p'); echo "podman of the distribution: ${pv:-(none)}"
    m='Docker is installed: docker-ce\. '; [ "$DOCKER_SOURCE" = docker ] || m='Docker is installed: docker\.io\. '
    [ -n "$pv" ] && [ "$pv" != '(none)' ] && ! dpkg --compare-versions "${pv#*:}" lt 5.7.0 ||
        m='Containernet needs Podman 5\.7\.0 or later\. This distribution offers podman '
fi
refuse "$m" -e containernet_engine=$o
refuse 'docker_source must be docker or distribution, not foo' -e docker_source=foo
# rf: the refusals for the PASS line
if [ "$ENGINE" = docker ]; then
    rf="$o, docker_source=foo and Docker of another source"
else
    # docker_source has no effect with Podman
    play leftover.log -e docker_source=distribution
    rf="$o and docker_source=foo"
fi
# The playbook finds moby-engine by its package name and the Docker snap by
# /snap/bin/docker: stand-ins of both. The real moby-engine (a repository of
# Microsoft) and the real snap would fight the installed engine for its
# socket. No stand-in package on Rocky Linux: it has no tool to build one.
if [ "$ENGINE" = docker ]; then
    e=(-e docker_source=$DOCKER_SOURCE) m='A Docker of another source is installed: '
else
    e=(-e containernet_engine=podman) m='Docker is installed: '
fi
if [ "$ID" != rocky ]; then
    d=$CHECK_DIR/moby-engine; mkdir -p "$d/DEBIAN"
    printf '%s\n' 'Package: moby-engine' 'Version: 0.0' 'Architecture: all' 'Maintainer: nobody <nobody@localhost>' \
        'Description: stand-in of check 40' > "$d/DEBIAN/control"
    need "no stand-in package moby-engine" dpkg-deb -b "$d" "$d.deb"
    undo='sudo dpkg -r moby-engine'
    need "no install of the stand-in moby-engine" sudo dpkg -i "$d.deb"
    refuse "${m}moby-engine\\. " "${e[@]}"
    need "no removal of the stand-in moby-engine" take_back
    rf="$rf, moby-engine"
fi
# n: the directories that the stand-in makes, the deepest first
n=(); [ -d /snap/bin ] || n+=(/snap/bin); [ -d /snap ] || n+=(/snap)
undo="sudo rm -f /snap/bin/docker${n:+ && sudo rmdir ${n[*]}}"
sudo mkdir -p /snap/bin && sudo touch /snap/bin/docker || fail "no stand-in /snap/bin/docker"
refuse "${m}the docker snap\\. " "${e[@]}"
need "no removal of the stand-in /snap/bin/docker" take_back
rf="$rf, the docker snap"
if [ "$ENGINE" = podman ]; then
    # podman-compose of pip install in place of the link of the playbook
    l=/usr/local/bin/podman-compose
    undo="sudo ln -sfn /opt/podman-compose/bin/podman-compose $l"
    sudo rm "$l" && sudo install -m 755 /dev/null "$l" || fail "no regular file $l"
    refuse "$l is not the link of the playbook" -e containernet_engine=podman
    need "no link $l" take_back
    rf="$rf, a podman-compose of pip"
fi
other='A Docker of another source is installed'
if [ "$DOCKER_SOURCE" = distribution ]; then
    refuse "$other: docker.io\\. .* -e docker_source=distribution" -e docker_source=docker
elif [ "$ENGINE" = docker ]; then
    refuse "$other: docker-ce\\. Uninstall it and run the playbook again\\.\"" -e docker_source=distribution
    # Docker CE of an older guide of Docker: its source in docker.list with
    # another key file. The playbook keeps that source and apt works. Without
    # it, the playbook writes its own source again.
    echo "== Docker CE with the source of an older guide of Docker"
    k=/etc/apt/keyrings/docker.gpg l=/etc/apt/sources.list.d/docker.list
    undo="sudo rm -f $l $k; play own-source.log"
    sed '1,/^$/d; /^=/,$d' /etc/apt/keyrings/docker.asc | base64 -d | sudo tee "$k" > /dev/null || fail "no key $k"
    echo "deb [arch=$(dpkg --print-architecture) signed-by=$k] $DOCKER_REPO_MIRROR/$os $suite stable" | sudo tee "$l" || fail "no $l"
    sudo rm "$src"
    play old-guide.log
    grep -A1 'Keep the source of the Docker apt repository' "$CHECK_DIR/old-guide.log"
    [ ! -e "$src" ] || fail "the playbook wrote $src next to $l"
    download "$CHECK_DIR/apt-old-guide.log" sudo apt-get update -q || { tail -n 5 "$CHECK_DIR/apt-old-guide.log"; fail "apt-get update fails after the playbook with $l"; }
    apt-cache policy docker-ce | grep -qF " $DOCKER_REPO_MIRROR/$os $suite/" || fail "docker-ce does not come from $DOCKER_REPO_MIRROR/$os $suite of $l"
    take_back
    grep -qxF "URIs: $DOCKER_REPO_MIRROR/$os" "$src" || fail "the playbook did not write $src again"
    eng="$eng, keeps docker.list of an older guide"
    # docker.io of the distribution in place of Docker CE: the default stops,
    # -e docker_source=distribution installs. Then Docker CE again.
    echo "== docker.io of the distribution in place of Docker CE"
    docker_ce() {   # Docker CE again, with empty image stores
        echo "== Docker CE again"
        sudo systemctl stop docker docker.socket containerd
        # A dpkg of an ended apt-get can still run: wait for its lock, then repair what it left
        download "$CHECK_DIR/apt-remove-io.log" sudo sh -c 'apt-get check -q -o DPkg::Lock::Timeout=60; dpkg --configure -a; apt-get remove -y -q --autoremove "$@"' sh docker.io $cp ||
            { tail -n 5 "$CHECK_DIR/apt-remove-io.log"; fail "no removal of docker.io"; }
        sudo rm -rf /var/lib/docker /var/lib/containerd
        play docker-ce.log
    }
    # The downloads of the swap end 300 seconds early, time for the way back.
    # The swap takes up to 2 minutes: do not start it without that time.
    enough_time $((150 + 300))
    undo="CHECK_END=$CHECK_END docker_ce"
    CHECK_END=$((CHECK_END - 300))
    sudo systemctl stop docker docker.socket containerd
    download "$CHECK_DIR/apt-remove.log" sudo apt-get remove -y -q docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin docker-ce-rootless-extras ||
        { tail -n 5 "$CHECK_DIR/apt-remove.log"; fail "no removal of Docker CE"; }
    # Docker CE and docker.io keep images in other stores: start both empty
    sudo rm -rf /var/lib/docker /var/lib/containerd "$src" /etc/apt/keyrings/docker.asc
    download "$CHECK_DIR/apt-io.log" sudo sh -c 'apt-get update -q && apt-get install -y -q docker.io' ||
        { tail -n 5 "$CHECK_DIR/apt-io.log"; fail "no install of docker.io"; }
    pkg_installed docker.io || fail "package docker.io is not installed"
    refuse "$other: docker.io\\. .* -e docker_source=distribution"
    play distribution.log -e docker_source=distribution
    for p in docker.io $cp; do
        pkg_installed "$p" || fail "package $p is not installed by -e docker_source=distribution"
    done
    [ ! -e "$src" ] || fail "-e docker_source=distribution wrote $src"
    sudo docker compose version || fail "docker compose of $cp does not run"
    take_back
    apt-cache policy docker-ce | grep -qF " $DOCKER_REPO_MIRROR/$os $suite/" || fail "docker-ce does not come from $DOCKER_REPO_MIRROR/$os $suite after the new install"
    ! pkg_installed docker.io || fail "package docker.io is installed after the new install of Docker CE"
    sudo docker image inspect -f '{{.Id}}' containernet_example:debian13 || fail "no image containernet_example:debian13 after the new install of Docker CE"
fi
# The installed system runs a network (on other Debian-based distributions, mn works only if OVS runs)
root mn --test pingall > "$CHECK_DIR/mn.log" 2>&1; rc=$?
grep 'Results' "$CHECK_DIR/mn.log"; echo "mn --test pingall exit code $rc"
[ "$rc" = 0 ] && grep -q 'Results: 0% dropped' "$CHECK_DIR/mn.log" || { tail -n 5 "$CHECK_DIR/mn.log"; fail "mn --test pingall after the install"; }
pass "install results: pingall 0% dropped, OVS enabled+active, test controller off, packages, controller, mnexec $v, $eng, playbook in a clone named my-net, refuses $rf, $nm"
