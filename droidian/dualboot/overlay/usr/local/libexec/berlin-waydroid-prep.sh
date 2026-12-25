#!/bin/sh
set -eu

# /dev is a plain tmpfs (not devtmpfs) on berlin dualboot.
# Create loop-control, free loop nodes (skipping loop0, loop1, loop8..11),
# /dev/fuse, and separate binderfs nodes (anbox-*) so Waydroid does not
# collide with Halium's /dev/binder, /dev/hwbinder, /dev/vndbinder.

if [ ! -e /dev/loop-control ] && [ -r /sys/class/misc/loop-control/dev ]; then
    IFS=: read -r maj min < /sys/class/misc/loop-control/dev
    mknod -m 0660 /dev/loop-control c "$maj" "$min"
    chown root:disk /dev/loop-control 2>/dev/null || true
fi

for n in 2 3 4 5 6 7 12 13 14 15; do
    if [ ! -e "/dev/loop${n}" ] && [ -r "/sys/block/loop${n}/dev" ]; then
        IFS=: read -r maj min < "/sys/block/loop${n}/dev"
        mknod -m 0660 "/dev/loop${n}" b "$maj" "$min"
        chown root:disk "/dev/loop${n}" 2>/dev/null || true
    fi
done

if [ ! -e /dev/fuse ] && [ -r /sys/class/misc/fuse/dev ]; then
    IFS=: read -r maj min < /sys/class/misc/fuse/dev
    mknod -m 0666 /dev/fuse c "$maj" "$min"
fi

if [ -e /dev/binderfs/binder-control ]; then
    python3 - <<'PY'
import fcntl, os, struct

BINDER_CTL_ADD = (3 << 30) | (264 << 16) | (98 << 8) | 1  # _IOWR('b', 1, 264)
NODES = ("anbox-binder", "anbox-hwbinder", "anbox-vndbinder")

with open("/dev/binderfs/binder-control", "rb") as fd:
    for name in NODES:
        path = f"/dev/binderfs/{name}"
        if not os.path.exists(path):
            buf = struct.pack("256sII", name.encode("utf-8"), 0, 0)
            try:
                fcntl.ioctl(fd.fileno(), BINDER_CTL_ADD, buf)
            except FileExistsError:
                pass
        os.chmod(path, 0o666)
        link = f"/dev/{name}"
        if not os.path.lexists(link):
            os.symlink(f"binderfs/{name}", link)
PY
fi

# Host /vendor is Android 17 (API 36), which bundles VNDK libraries directly
# in /vendor/lib{,64}. Create a RAM-backed overlayfs at /run/berlin-waydroid-vendor
# with overlapping VNDK v33 / system libraries whited out so Waydroid HALIUM_13
# keeps all proprietary Adreno 642L GPU & QTI mapper4 libs without ABI collisions.
if [ -f /etc/berlin-waydroid/vndk-whiteout-lib64.list ] && [ -d /vendor/lib64 ]; then
    if ! mountpoint -q /run/berlin-waydroid-vendor 2>/dev/null; then
        mkdir -p /run/berlin-waydroid-vendor /run/berlin-waydroid-vendor-upper /run/berlin-waydroid-vendor-work
        mount -t overlay overlay -o lowerdir=/vendor,upperdir=/run/berlin-waydroid-vendor-upper,workdir=/run/berlin-waydroid-vendor-work /run/berlin-waydroid-vendor
        for arch in lib64 lib; do
            list="/etc/berlin-waydroid/vndk-whiteout-${arch}.list"
            [ -f "$list" ] || continue
            while IFS= read -r f; do
                [ -n "$f" ] && rm -f "/run/berlin-waydroid-vendor/${arch}/${f}"
            done < "$list"
        done
        mount -o remount,ro /run/berlin-waydroid-vendor 2>/dev/null || true
    fi
fi
