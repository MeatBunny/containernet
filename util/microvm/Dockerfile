FROM debian:13-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747 AS build

# Keep the guest kernel and its modules together. Do not install either on the host.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && \
    rm /etc/apt/sources.list.d/debian.sources && \
    echo 'deb https://snapshot.debian.org/archive/debian/20261217T000000Z/ trixie main' > /etc/apt/sources.list && \
    apt-get update && apt-get install -y --no-install-recommends \
        busybox-static cpio e2fsprogs iproute2 kmod libarchive13t64 patchelf qemu-guest-agent xz-utils

ADD --checksum=sha256:6eb2c0723f3f45efc42ffdc17b030d323927eeead36f9fde107d7b640fa3a27c \
    https://snapshot.debian.org/archive/debian-security/20261217T000000Z/pool/updates/main/l/linux-signed-amd64/linux-image-6.12.122+deb13-cloud-amd64_6.12.122-1_amd64.deb /kernel.deb
RUN dpkg-deb -x /kernel.deb /

COPY build.sh init /
RUN bash /build.sh

FROM scratch
COPY --from=build /out /
