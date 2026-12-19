#!/bin/bash

#############################################
#                                           #
#  Containernet setup                       #
#  Run ./setup.sh as your regular user.     #
#                                           #
#############################################

usage () {
    echo -e "\e[94m$0 [--dev] [--mcp] [--podman] | --check\e[0m"
    echo -e "\t--dev     Install in edit mode with the test tools and MCP."
    echo -e "\t--mcp     Include the MCP server dependencies."
    echo -e "\t--podman  Use Podman instead of Docker CE (best effort)."
    echo -e "\t--check   Check the existing installation without installing anything."
    echo -e "\t-h, --help  Show this message."
}

debug () {
    printf '\e[92m%s\e[0m\n' "$1"
}

warn () {
    printf '\e[93mWARNING:  %s\e[0m\n' "$1" >&2
    if [[ $2 == exitnow ]]; then
        exit 1
    fi
}

check_install () {
    local version
    version=$(venv/bin/mn --version 2>&1) || warn "Cannot run venv/bin/mn. Run ./setup.sh first." exitnow
    [[ $(mnexec -v) == "$version" ]] || warn "mnexec is missing or has a different version." exitnow
    debug "Containernet $version"
    sudo ovs-vsctl --timeout=5 show >/dev/null || warn "Open vSwitch did not answer." exitnow
    sudo ovs-appctl -T 5 -t ovs-vswitchd version >/dev/null || warn "ovs-vswitchd did not answer." exitnow
    debug "Open vSwitch is running."
    sudo venv/bin/python3 -I -c 'import docker; print("Container engine", docker.from_env().version()["Version"])' ||
        warn "The Docker API did not answer. Check Docker or the Podman socket." exitnow
    sudo docker image inspect containernet_example:debian13 >/dev/null ||
        warn "The example image is missing. Run setup.sh again with the same options." exitnow
    if [[ -c /dev/kvm ]]; then
        debug "KVM device present."
        command -v qemu-system-x86_64 || warn "QEMU is missing."
        command -v cloud-hypervisor || warn "Cloud Hypervisor is missing."
    else
        warn "No /dev/kvm. You can still run labs without VM nodes."
    fi
}

dev=0
check=0
package=.
ansibleargs=()
for option in "$@"; do
    case $option in
        --dev) dev=1 ;;
        --mcp) package='.[mcp]' ;;
        --podman) ansibleargs=(-e containernet_engine=podman) ;;
        --check) check=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; warn "Unknown option: $option" exitnow ;;
    esac
done

CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" || exit 1
[[ -f ansible/install.yml ]] || warn "Run the copy of setup.sh in the Containernet clone." exitnow
[[ $EUID -ne 0 ]] || warn "Run ./setup.sh without sudo. It asks for sudo when needed." exitnow
if (( check )); then
    [[ $# == 1 ]] || warn "Use --check on its own." exitnow
    check_install
    exit 0
fi

[[ -w . ]] || warn "Use a clone you can write to." exitnow
if [[ -e venv || -L venv ]]; then
    [[ -f venv/pyvenv.cfg && -x venv/bin/python3 && -w venv ]] ||
        warn "venv exists but is not a writable Python virtual environment." exitnow
    venv/bin/python3 -I -m pip --version >/dev/null ||
        warn "pip is missing from venv. Repair the environment or move it aside and rerun setup." exitnow
fi
# shellcheck source=/dev/null
. /etc/os-release || exit 1
case $ID:${VERSION_ID:-} in
    ubuntu:24.04|ubuntu:26.04|debian:13|kali:*) ;;
    *) warn "See README-beta.md for installation on $PRETTY_NAME." exitnow ;;
esac
command -v sudo >/dev/null || warn "You need sudo to install Containernet." exitnow

if [[ ! -x /usr/bin/ansible-playbook ]]; then
    debug "Installing Ansible."
    sudo apt-get update || warn "Could not update the package lists." exitnow
    sudo apt-get -y install ansible || warn "Could not install Ansible." exitnow
fi

debug "Running the Containernet playbook."
sudo ansible-playbook -i "localhost," -c local "${ansibleargs[@]}" ansible/install.yml ||
    warn "The playbook failed. Fix the error above and run setup.sh again." exitnow

debug "Installing Containernet in venv/."
if [[ ! -d venv ]]; then
    /usr/bin/python3 -m venv venv || warn "Could not create the virtual environment." exitnow
fi
if (( dev )); then
    pipargs=(-e '.[test]')
else
    pipargs=("$package")
fi
venv/bin/python3 -m pip install "${pipargs[@]}" || warn "The Python install failed." exitnow
sudo make install-manpages PYTHON=venv/bin/python3 || warn "Could not install the man pages." exitnow

check_install
debug "Ready. Try this from the Containernet directory:"
echo "sudo venv/bin/mn --test pingall"
