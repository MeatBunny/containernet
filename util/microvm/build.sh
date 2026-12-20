#!/bin/bash
# Assemble only the drivers and guest programs used by the microVM.
set -euo pipefail
umask 022
export LC_ALL=C
mkdir -p /out/converter /ram/{bin,dev,etc,guest,proc,sys,toolkit/bin,toolkit/lib,modules}
cp /boot/vmlinuz-* /out/kernel
release=$(basename /lib/modules/*)
depmod "$release"
for module in virtio_pci virtio_blk virtio_net vmw_vsock_virtio_transport; do
    modprobe -S "$release" --show-depends "$module"
done | awk '$1 == "insmod" && !seen[$2]++ {print $2}' | while read -r path; do
    file=/modules/$(basename "$path" .xz)
    xz -dc "$path" > "/ram$file"
    echo "insmod $file" >> /ram/drivers
done

# Older host mke2fs builds cannot import a tar stream.
cp /usr/sbin/mke2fs /etc/mke2fs.conf /usr/lib/x86_64-linux-gnu/libarchive.so.13 /out/converter
libraries() {
    ldd "$1" | awk '/=> \// { print $3 } /^[[:space:]]*\// { print $1 }' | xargs -r cp -L -t "$2"
}
libraries /usr/sbin/mke2fs /out/converter
libraries /usr/lib/x86_64-linux-gnu/libarchive.so.13 /out/converter

# The guest can have a different libc, or none. Keep the loader private.
cd /ram
install -m 0755 /init init
cp /bin/busybox bin/
ln bin/busybox toolkit/bin/busybox
# BusyBox sh prefers built-in applets to the image's own programs.
ln -s dash toolkit/bin/sh
for tool in ping hostname cat sleep; do ln -s busybox "toolkit/bin/$tool"; done
for tool in /usr/sbin/qemu-ga /usr/bin/ip /usr/bin/{dash,ln,mv,rm,timeout}; do
    libraries "$tool" toolkit/lib
    cp "$tool" toolkit/bin/
    patchelf --set-interpreter /run/cnet/lib/ld-linux-x86-64.so.2 \
             --force-rpath --set-rpath /run/cnet/lib "toolkit/bin/${tool##*/}"
done
test -x toolkit/lib/ld-linux-x86-64.so.2
# BusyBox init resets PATH before starting the agent.
cat > agent <<'EOF'
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/run/cnet/bin
exec /bin/chroot /guest /run/cnet/bin/qemu-ga -m vsock-listen -p 3:9000 -t /run -f /run/qemu-ga.pid
EOF
echo '::respawn:/bin/sh /agent' > etc/inittab
# cpio --reproducible normalizes inode numbers but keeps modification times.
find . -exec touch -h -d @0 {} +
find . -print0 | sort -z | cpio -o --null --reproducible -H newc | gzip -n > /out/initramfs
cd /out
sha256sum kernel initramfs converter/* > SHA256SUMS
