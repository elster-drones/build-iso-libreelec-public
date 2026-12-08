#!/bin/sh
# Host prerequisites for this TV-box image adapter.
set -eu
check() {
    for tool in python3 git gzip mtype mcopy mdir sfdisk mke2fs e2fsck dumpe2fs unsquashfs qemu-img; do
        command -v "$tool" >/dev/null 2>&1 || return 1
    done
}
if check; then exit 0; fi
if [ "${1:-}" = --check ] || [ "$(id -u)" != 0 ]; then
    echo 'TV-box image prerequisites are missing (mtools, e2fsprogs, util-linux, squashfs-tools, qemu-img). Run install-dependencies.sh as root.' >&2
    exit 1
fi
if command -v dnf >/dev/null 2>&1; then
    dnf install -y python3 git gzip mtools util-linux e2fsprogs squashfs-tools qemu-img
elif command -v apt-get >/dev/null 2>&1; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 git gzip mtools fdisk e2fsprogs squashfs-tools qemu-utils ca-certificates
else
    echo 'Install mtools, e2fsprogs, util-linux (sfdisk), squashfs-tools and qemu-img for this host distribution.' >&2
    exit 1
fi
check
