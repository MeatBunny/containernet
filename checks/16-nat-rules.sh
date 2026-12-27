#!/bin/bash
# mn --nat and addNAT(): each NAT rule once while the net runs, none after the stop, an own identical rule stays, /etc/network/interfaces unchanged
. "$CHECKS/lib.sh"
NET=198.18.16.0/24
OWN=(-t nat POSTROUTING -s "$NET" '!' -d "$NET" -j MASQUERADE)
trap 'root iptables "${OWN[@]:0:2}" -D "${OWN[@]:2}" 2>/dev/null; clean_mn; root sh -c "ip netns del chk16; ip link del chk16" 2>/dev/null' EXIT
# A host outside of the lab, behind this machine. It answers only the address of this machine, not one of the lab.
OUTSIDE=198.18.17.2
root sh -ec "ip netns add chk16
ip link add chk16 type veth peer name chk16p netns chk16
ip address add 198.18.17.1/30 dev chk16
ip link set chk16 up
ip -n chk16 address add $OUTSIDE/30 dev chk16p
ip -n chk16 link set chk16p up
ip netns exec chk16 iptables -A INPUT ! -s 198.18.17.1 -j DROP" || fail "cannot make the host outside"
ifsum() { if [ -e /etc/network/interfaces ]; then sha256sum < /etc/network/interfaces; else echo absent; fi; }
natrules() { root iptables-save | grep -c "mininet-nat:$1"; }
before=$(ifsum)
echo "/etc/network/interfaces before: $before"
# An own rule of the user with the same text as the MASQUERADE rule of nat0
root iptables "${OWN[@]:0:2}" -A "${OWN[@]:2}" || fail "cannot add the own rule"

out=$(root timeout 180 mn --nat --ipbase $NET --wait <<EOF 2>&1
sh echo CHK rules \$(iptables-save | grep -c mininet-nat:nat0)
h1 ping -c2 -W2 $OUTSIDE
exit
EOF
)
echo "$out" | grep -E 'CHK|packet loss|Adding|interfaces|rror'
running=$(echo "$out" | sed -n 's/^.*CHK rules //p')
[ "$running" = 5 ] || fail "while mn --nat runs: $running NAT rules of nat0, want 5"
echo "$out" | grep -q ' 0% packet loss' || fail "h1 did not reach the host $OUTSIDE outside through the NAT"
[ "$(natrules nat0)" = 0 ] || fail "NAT rules of nat0 left after mn --nat"
root iptables "${OWN[@]:0:2}" -C "${OWN[@]:2}" || fail "mn --nat deleted the own MASQUERADE rule"
echo "own MASQUERADE rule still there after mn --nat"

# Build after configDefault() (config() runs twice), two NAT nodes, delHost of one
cat > "$CHECK_DIR/nat.py" <<'EOF'
import subprocess
from mininet.net import Mininet
from mininet.node import OVSBridge
from mininet.log import setLogLevel
setLogLevel( 'warning' )
def count( name ):
    return subprocess.run( 'iptables-save | grep -c mininet-nat:%s' % name, shell=True,
                           stdout=subprocess.PIPE, universal_newlines=True ).stdout.strip()
net = Mininet( controller=None, switch=OVSBridge )
s1 = net.addSwitch( 's1' )
for h in 'h1', 'h2':
    net.addLink( net.addHost( h ), s1 )
nat0 = net.addNAT( 'nat0' )
nat0.configDefault()
nat1 = net.addNAT( 'nat1' )
nat1.configDefault()
net.start()
print( 'CHK started %s %s' % ( count( 'nat0' ), count( 'nat1' ) ) )
net.delHost( nat0 )
print( 'CHK delhost %s %s' % ( count( 'nat0' ), count( 'nat1' ) ) )
net.stop()
print( 'CHK stopped %s %s' % ( count( 'nat0' ), count( 'nat1' ) ) )
EOF
out=$(root timeout 180 python3 "$CHECK_DIR/nat.py" 2>&1)
echo "$out" | grep CHK
v() { echo "$out" | sed -n "s/^CHK $1 //p"; }
[ "$(v started)" = "5 5" ] || fail "after start (config() twice): rules of nat0 nat1 '$(v started)', want '5 5'"
[ "$(v delhost)" = "0 5" ] || fail "after delHost(nat0): '$(v delhost)', want '0 5'"
[ "$(v stopped)" = "0 0" ] || fail "after stop: '$(v stopped)', want '0 0'"
after=$(ifsum)
echo "/etc/network/interfaces after: $after"
[ "$after" = "$before" ] || fail "/etc/network/interfaces changed"
pass "5 rules per NAT node while running, own rule kept, none after stop, interfaces file unchanged"
