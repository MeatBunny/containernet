#! /bin/bash -e

# The image has no kernel modules. Load the one of OVS with the modprobe of the machine.
[ -e /sys/module/openvswitch ] || nsenter --target 1 --mount modprobe openvswitch

# start OVS
service openvswitch-switch start

echo "Welcome to Containernet running within a Docker container ..."

source /opt/venv/bin/activate

if [[ $# -eq 0 ]]; then
    exec /bin/bash
else
    exec "$@"
fi
