#!/bin/bash
# mn --switch lxbr builds Linux bridges with ip and bridge of iproute2, and the hosts ping each other,
# also with br_netfilter and the iptables FORWARD policy DROP of Docker, and with firewalld if it runs
. "$CHECKS/lib.sh"
NF=/proc/sys/net/bridge/bridge-nf-call-iptables
had_nf=$([ -e $NF ] && cat $NF)
policy=$(sudo iptables -S FORWARD | sed -n 's/^-P FORWARD //p')
restore() {
    clean_mn
    sudo iptables -P FORWARD "$policy"
    # Not modprobe -r: it also unloads bridge with all bridges
    if [ -n "$had_nf" ]; then echo "$had_nf" | sudo tee $NF > /dev/null; else sudo rmmod br_netfilter; fi
}
trap restore EXIT

# pingall <log>: mn --switch lxbr --test pingall, 0% dropped
pingall() {
    root mn --switch lxbr --test pingall > "$1" 2>&1; rc=$?
    cat "$1"; echo "mn exit code $rc"
    ! grep -q 'Cannot find required executable' "$1" || fail "mn does not find a program"
    [ "$rc" = 0 ] || fail "mn --switch lxbr exit code $rc"
    grep -q 'Results: 0% dropped' "$1" || fail "pingall over the Linux bridge lost packets ($2)"
}

echo "ip: $(command -v ip), bridge: $(command -v bridge)"
echo "== as the machine is: bridge-nf-call-iptables=${had_nf:-(no br_netfilter)}, FORWARD policy $policy"
pingall "$CHECK_DIR/mn.log" "as the machine is"

echo "== br_netfilter, bridge-nf-call-iptables=1, FORWARD policy DROP"
need "modprobe br_netfilter fails" sudo modprobe br_netfilter
echo 1 | sudo tee $NF > /dev/null
need "iptables -P FORWARD DROP fails" sudo iptables -P FORWARD DROP
pingall "$CHECK_DIR/mn-nf.log" "br_netfilter"
left=$(sudo iptables-save | grep -c mininet-lxbr:); echo "rules mininet-lxbr: after the stop: $left"
[ "$left" = 0 ] || fail "the stop leaves $left rules mininet-lxbr:"
if systemctl -q is-active firewalld; then
    zone=$(sudo firewall-cmd --zone=trusted --list-interfaces); echo "firewalld zone trusted after the stop: ${zone:-empty}"
    ! grep -qw s1 <<< "$zone" || fail "the stop leaves the bridge in the firewalld zone trusted"
fi
pass "Linux bridge switch: pingall 0% dropped, also with br_netfilter and FORWARD policy DROP"
