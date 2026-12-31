#!/bin/bash
# When the environment names a mirror of Docker Hub (REGISTRY_MIRROR), Docker or Podman uses it, also after the checks that install the engine again
. "$CHECKS/lib.sh"

[ -n "${REGISTRY_MIRROR:-}" ] || skip "REGISTRY_MIRROR names no mirror of Docker Hub"
sudo docker info 2>&1 | grep -F "${REGISTRY_MIRROR#https://}" || fail "$ENGINE does not use the mirror $REGISTRY_MIRROR"
pass "$ENGINE uses the mirror $REGISTRY_MIRROR"
