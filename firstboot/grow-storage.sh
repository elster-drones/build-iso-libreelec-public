#!/bin/sh
# Grow STORAGE to the end of the card, online, once.
# LibreELEC's own first-boot resize (.please_resize_me) recreates an empty
# filesystem, which would erase the files this image ships, so it is not used.
set -eu
part=$(awk '$2 == "/storage" {print $1}' /proc/mounts)
case $part in
    /dev/mmcblk*p2|/dev/nvme*p2) disk=${part%p2} ;;
    /dev/*2) disk=${part%2} ;;
    *) echo "STORAGE is not the second partition of a disk: $part" >&2; exit 1 ;;
esac
parted -s -f "$disk" print >/dev/null  # moves a GPT backup header to the end of a larger disk
printf 'Yes\n' | parted ---pretend-input-tty "$disk" resizepart 2 100%
resize2fs "$part"
touch /storage/.config/openfactory/storage.grown
