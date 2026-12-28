# Quick start

Build a lab with two Docker containers, ping between them and then make your own topology in Python.

Use a fresh VM running Ubuntu 24.04 or 26.04, Debian 13 or Kali Linux.
On Rocky Linux 10, follow [its own install steps](README-beta.md#install-on-rocky-linux-10).
You need internet access, Git and a regular account with `sudo` rights.
If Git is missing, run `sudo apt-get update && sudo apt-get install git`.
These examples work without nested virtualization.

## Install Containernet

Setup installs system packages, Docker CE and Open vSwitch, configures NetworkManager if present and builds the example image.
If you already have another Docker package or use Podman, read the [installation options](README-beta.md#option-1-direct-installation) first.

```bash
git clone -b 4.x-beta https://github.com/MeatBunny/containernet.git
cd containernet
./setup.sh
```

Run setup as your regular user. It asks for `sudo` when needed.
Stay in the clone for the commands below. They use the Python environment in `venv/` directly, even in a new shell.

## Check connectivity

```bash
sudo venv/bin/mn --test pingall
```

Two hosts ping each other. Look for `0% dropped`. The lab then stops.
To check the installation again without starting a lab, run `./setup.sh --check`.

## Run a Docker lab

```bash
sudo venv/bin/python3 examples/containernet_example.py
```

The example connects two containers through two switches.
At the `containernet>` prompt, try these commands one at a time.

```text
nodes
d1 ping -c 3 d2
exit
```

The first command lists the nodes. The second runs `ping` inside container `d1`.
The link between the switches adds 100 ms each way, so expect about 200 ms per round trip.
`exit` stops the lab and removes its containers.

## Make your own topology

Save this as `lab.py` in the clone. Both containers share one switch, so the pings no longer cross the delayed link.

```python
from mininet.net import Containernet
from mininet.node import OVSBridge

net = Containernet(controller=None, switch=OVSBridge, dockerNetMode='none')
try:
    switch = net.addSwitch('s1')
    for name in ('d1', 'd2'):
        host = net.addDocker(name, dimage='containernet_example:debian13')
        net.addLink(host, switch)
    net.start()
    net.pingAll()
finally:
    net.stop()
```

```bash
sudo venv/bin/python3 lab.py
```

Look for `2/2 received`. Add `'d3'` to the list of names and run it again. All three containers should reach each other, giving `6/6 received`.

## Next steps

- [Add a VM or connect an existing VM network](doc/vm-integration.md)
- [Connect a Docker Compose network](README-beta.md#docker-compose-networks-in-a-lab)
- [Automate a lab](doc/automation.md)
- [Installation options and full manual](README-beta.md#installation)
