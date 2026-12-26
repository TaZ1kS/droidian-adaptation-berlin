#!/bin/sh
set -eu
umask 0022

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

# Expose Qualcomm Venus V4L2 decoder/encoder nodes (video32=dec, video33=enc)
# with 0666 so Waydroid's mediacodec (UID 1046) can open them.
for v in video32 video33; do
    if [ ! -e "/dev/${v}" ] && [ -r "/sys/class/video4linux/${v}/dev" ]; then
        IFS=: read -r maj min < "/sys/class/video4linux/${v}/dev"
        mknod -m 0666 "/dev/${v}" c "$maj" "$min"
    fi
done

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
        mkdir -p -m 0755 /run/berlin-waydroid-vendor/qc2_lib
        mount -o remount,ro /run/berlin-waydroid-vendor 2>/dev/null || true
    fi
fi

# Sync Qualcomm Codec2 runtime configs from host /vendor/etc into Waydroid's
# vendor overlay (avoids committing proprietary Qualcomm files) and merge
# Waydroid's software codec <Include> lines so audio/sw video codecs keep working.
if [ -d /var/lib/waydroid/overlay ] && [ -f /vendor/etc/media_codecs_yupik_v1.xml ]; then
    WD_VETC="/var/lib/waydroid/overlay/vendor/etc"
    mkdir -p -m 0755 "$WD_VETC/seccomp_policy" "$WD_VETC/media_yupik_v1" /var/lib/waydroid/overlay/vendor/firmware_mnt
    for f in \
        seccomp_policy/codec2.vendor.base-arm.policy \
        seccomp_policy/codec2.vendor.ext-arm.policy \
        video_system_specs.json \
        media_yupik_v1/video_system_specs.json \
        media_codecs_performance_yupik_v1.xml
    do
        src="/vendor/etc/${f}"
        dst="${WD_VETC}/${f}"
        if [ -f "$src" ] && ! cmp -s "$src" "$dst" 2>/dev/null; then
            cp "$src" "$dst"
            chmod 0644 "$dst"
        fi
    done
    # Only generate media_codecs_yupik_v1.xml if missing or host XML is newer
    dst_xml="$WD_VETC/media_codecs_yupik_v1.xml"
    if [ ! -f "$dst_xml" ] || [ /vendor/etc/media_codecs_yupik_v1.xml -nt "$dst_xml" ]; then
        python3 - <<'PY'
with open("/vendor/etc/media_codecs_yupik_v1.xml", "r", encoding="utf-8") as f:
    src = f.read()
includes = (
    '    <Include href="media_codecs_google_audio.xml" />\n'
    '    <Include href="media_codecs_google_telephony.xml" />\n'
    '    <Include href="media_codecs_google_video.xml" />\n'
    '    <Include href="media_codecs_ffmpeg.xml" />\n'
)
out = src.replace("</MediaCodecs>", includes + "</MediaCodecs>", 1) if "media_codecs_google_audio.xml" not in src else src
with open("/var/lib/waydroid/overlay/vendor/etc/media_codecs_yupik_v1.xml", "w", encoding="utf-8") as f:
    f.write(out)
PY
        chmod 0644 "$dst_xml"
    fi
    # Ensure host libhidlbase inside media.hwcodec can locate QTI mapper@{3,4}.0
    # via /vendor/lib/hw/ while pointing to /vendor_extra/lib/hw/ (allowed by sphal).
    mkdir -p -m 0755 /var/lib/waydroid/overlay/vendor/lib/hw
    for ver in 3.0 4.0; do
        target="/vendor_extra/lib/hw/android.hardware.graphics.mapper@${ver}-impl-qti-display.so"
        link="/var/lib/waydroid/overlay/vendor/lib/hw/android.hardware.graphics.mapper@${ver}-impl-qti-display.so"
        if [ -f "/vendor/lib/hw/android.hardware.graphics.mapper@${ver}-impl-qti-display.so" ] && [ "$(readlink "$link" 2>/dev/null || true)" != "$target" ]; then
            ln -sf "$target" "$link"
        fi
    done
fi

if [ -f /var/lib/waydroid/waydroid_base.prop ]; then
    for prop in \
        "vendor.media.target_variant=_yupik_v1" \
        "ro.media.xml_variant.codecs=_yupik_v1" \
        "ro.media.xml_variant.codecs_performance=_yupik_v1" \
        "vendor.media.system.build_codename=13"
    do
        key="${prop%%=*}"
        grep -q "^${key}=" /var/lib/waydroid/waydroid_base.prop || echo "$prop" >> /var/lib/waydroid/waydroid_base.prop
    done
fi
