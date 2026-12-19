#!/bin/busybox sh
set -eu
export PATH=/bin
grep -qw 'androidboot.slot_suffix=_a' /proc/cmdline
for i in $(seq 1 30); do
    [ ! -e /sys/class/block/sdd15/dev ] || break
    sleep 1
done
grep -qx PARTNAME=modem_a /sys/class/block/sdd15/uevent
[ "$(cat /sys/class/block/sdd15/dev)" = 8:63 ]
mknod -m 400 /dev/sdd15 b 8 63
mkdir -p /vendor/firmware_mnt /lib/firmware/qca6750
mount -t ext4 -o ro,noload /dev/sdd15 /vendor/firmware_mnt
grep -E ' 8:63 / /vendor/firmware_mnt ro,.* - ext4 .* ro,.*norecovery' /proc/1/mountinfo
base=/vendor/firmware_mnt/image
test -s "$base/modem.mdt"
src=$base/qdss_trace_config.cfg
dst=/lib/firmware/qca6750/qdss_trace_config.cfg
[ "$(wc -c < "$src")" -eq 1804 ]
cp "$src" "$dst"
cmp "$src" "$dst"
printf %s "$base" > /sys/module/firmware_class/parameters/path
[ "$(cat /sys/module/firmware_class/parameters/path)" = "$base" ]
