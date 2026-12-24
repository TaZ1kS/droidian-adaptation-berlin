#!/usr/bin/env python3
"""Patch a Berlin dualboot image to mount /data/linux/rootfs.img (or root_image.img) RW without RAM overlay,
make LXC/initramfs edits idempotent across reboots, inject pre-systemd VINTF XMLs, and silence boot-status console spam.
"""
import argparse
import gzip
import hashlib
import struct
from pathlib import Path

PAGE = 4096

MOUNT_BLOCK_OLD = b"""    case "${BERLIN_USERDATA_FS:-}" in
        f2fs) mount -t f2fs -o ro,norecovery,nodev,nosuid,noexec "$BERLIN_USERDATA_DEVICE" /droidian/userdata ;;
        ext4) mount -t ext4 -o ro,noload,nodev,nosuid,noexec "$BERLIN_USERDATA_DEVICE" /droidian/userdata ;;
        *) exit 1 ;;
    esac
    backing=/droidian/userdata/linux/rootfs.img
    [ -f "$backing" ] && [ -r "$backing" ] || exit 1
    [ "$(readlink -f "$backing")" = "$backing" ] || exit 1
fi
losetup -r /dev/loop0 "$backing"
mount -t ext4 -o ro,noload /dev/loop0 /droidian/lower
mount -t overlay overlay -o lowerdir=/droidian/lower,upperdir=/droidian/upper,workdir=/droidian/work /droidian/root"""

MOUNT_BLOCK_NEW = b"""    case "${BERLIN_USERDATA_FS:-}" in
        f2fs) mount -t f2fs -o rw,nodev,nosuid,noexec "$BERLIN_USERDATA_DEVICE" /droidian/userdata ;;
        ext4) mount -t ext4 -o rw,nodev,nosuid,noexec "$BERLIN_USERDATA_DEVICE" /droidian/userdata ;;
        *) exit 1 ;;
    esac
    backing=
    for cand in /droidian/userdata/linux/root_image.img /droidian/userdata/linux/rootfs.img; do
        if [ -f "$cand" ] && [ -r "$cand" ] && [ "$(readlink -f "$cand")" = "$cand" ]; then
            backing=$cand
            break
        fi
    done
    [ -n "$backing" ] || exit 1
fi
if [ "$backing" = /dev/zram0 ]; then
    losetup -r /dev/loop0 "$backing"
    mount -t ext4 -o ro,noload /dev/loop0 /droidian/lower
    mount -t overlay overlay -o lowerdir=/droidian/lower,upperdir=/droidian/upper,workdir=/droidian/work /droidian/root
else
    losetup /dev/loop0 "$backing"
    mount -t ext4 -o rw,noatime /dev/loop0 /droidian/root
fi"""

LXC_PATCH_OLD = b"""sed -i 's@mount -t tmpfs tmpfs /apex@: # APEX directories are mounted from Android system@' \\
    "$root/var/lib/lxc/android/pre-start.sh"
printf 'lxc.mount.entry = /dev/null dev/null none bind,create=file 0 0\\n' >> \\
    "$root/var/lib/lxc/android/config\""""

LXC_PATCH_NEW = b"""if [ ! -f "$root/var/lib/lxc/android/config.berlin-orig" ]; then
    cp -a "$root/var/lib/lxc/android/config" "$root/var/lib/lxc/android/config.berlin-orig"
else
    cp -a "$root/var/lib/lxc/android/config.berlin-orig" "$root/var/lib/lxc/android/config"
fi
sed -i 's@mount -t tmpfs tmpfs /apex@: # APEX directories are mounted from Android system@' \\
    "$root/var/lib/lxc/android/pre-start.sh"
printf 'lxc.mount.entry = /dev/null dev/null none bind,create=file 0 0\\n' >> \\
    "$root/var/lib/lxc/android/config\""""

VINTF_OLD = b"""if [ -d "$android/odm/etc/vintf" ]; then
    mount --bind "$odm_vintf" "$android/odm/etc/vintf"
    printf 'lxc.mount.entry = /var/lib/lxc/android/berlin-odm-vintf odm/etc/vintf none bind,create=dir 0 0\\n' >> \\
        "$root/var/lib/lxc/android/config"
fi"""

VINTF_NEW = b"""if [ -d "$android/odm/etc/vintf" ]; then
    mount --bind "$odm_vintf" "$android/odm/etc/vintf"
    printf 'lxc.mount.entry = /var/lib/lxc/android/berlin-odm-vintf odm/etc/vintf none bind,create=dir 0 0\\n' >> \\
        "$root/var/lib/lxc/android/config"
fi
if [ -d "$root/usr/share/berlin-fix/vintf" ]; then
    for xml in "$root"/usr/share/berlin-fix/vintf/*.xml; do
        [ -f "$xml" ] || continue
        cp -f "$xml" "$vintf/manifest/${xml##*/}"
    done
fi"""

BOOT_STATUS_OLD = b"""ln -sf /etc/systemd/system/berlin-boot-status.service \\
    "$root/etc/systemd/system/multi-user.target.wants/berlin-boot-status.service\""""

BOOT_STATUS_NEW = b"""rm -f "$root/etc/systemd/system/multi-user.target.wants/berlin-boot-status.service" \\
    "$root/etc/systemd/system/multi-user.target.wants/berlin-graphics-diagnostics.service" \\
    "$root/etc/systemd/system/multi-user.target.wants/berlin-power-diagnostics.service\""""

WAIT_HWC_OLD = b"""        if [ "$proc/exe" -ef /var/lib/lxc/android/rootfs/vendor/bin/hw/vendor.qti.hardware.display.composer-service ]; then"""
WAIT_HWC_NEW = b"""        if tr '\\0' ' ' < "$proc/cmdline" 2>/dev/null | grep -q '/vendor/bin/hw/vendor.qti.hardware.display.composer-service'; then"""

WIFI_LN_OLD = b"""ln -s ../berlin-wifi.service "$units/multi-user.target.wants/\""""
WIFI_LN_NEW = b"""ln -sf ../berlin-wifi.service "$units/multi-user.target.wants/berlin-wifi.service\""""

V29_CP_OLD = b"""cp -a /berlin-v29-overlay/. "$root/\""""
V29_CP_NEW = b"""cp -af /berlin-v29-overlay/. "$root/\""""

VENDOR_SLOT_OLD = b"""grep -Eq '(^| )androidboot.slot_suffix=_a( |$)' /proc/cmdline"""
VENDOR_SLOT_NEW = b"""grep -Eq '(^| )androidboot.slot_suffix=_[ab]( |$)' /proc/cmdline"""

WIFI_FW_SLOT_OLD = b"""grep -qw 'androidboot.slot_suffix=_a' /proc/cmdline"""
WIFI_FW_SLOT_NEW = b"""grep -Eq '(^| )androidboot.slot_suffix=_[ab]( |$)' /proc/cmdline"""

EARLY_UPPER_OLD = b"""mkdir -p /droidian/upper/opt/berlin-audio-early /droidian/upper/etc/systemd/system/lxc@android.service.wants
cp -a /berlin-audio-early/. /droidian/upper/opt/berlin-audio-early/
cp /berlin-audio-early/berlin-audio-early.service /droidian/upper/etc/systemd/system/
mkdir -p /droidian/upper/etc/udev/rules.d
cp /berlin-audio-early/99-berlin-snd-nodes.rules /droidian/upper/etc/udev/rules.d/
chmod 644 /droidian/upper/etc/udev/rules.d/99-berlin-snd-nodes.rules
ln -s /etc/systemd/system/berlin-audio-early.service /droidian/upper/etc/systemd/system/lxc@android.service.wants/berlin-audio-early.service"""

EARLY_UPPER_NEW = b""": # berlin-audio-early is installed after rootfs mount"""

EARLY_AFTER_MOUNT_OLD = b"""root=/droidian/root"""
EARLY_AFTER_MOUNT_NEW = b"""root=/droidian/root
mkdir -p "$root/opt/berlin-audio-early" "$root/etc/systemd/system/lxc@android.service.wants" "$root/etc/udev/rules.d"
cp -a /berlin-audio-early/. "$root/opt/berlin-audio-early/"
cp /berlin-audio-early/berlin-audio-early.service "$root/etc/systemd/system/"
cp /berlin-audio-early/99-berlin-snd-nodes.rules "$root/etc/udev/rules.d/"
chmod 644 "$root/etc/udev/rules.d/99-berlin-snd-nodes.rules"
ln -sf /etc/systemd/system/berlin-audio-early.service "$root/etc/systemd/system/lxc@android.service.wants/berlin-audio-early.service\""""


def pad(data, size):
    return data + bytes(-len(data) % size)


def replace_once(data, old, new):
    if data.count(old) != 1:
        raise ValueError(f"Expected 1 occurrence of {old[:60]!r}, got {data.count(old)}")
    return data.replace(old, new, 1)


def patch_cpio(archive, rate_so=None):
    pos = 0
    output = bytearray()
    found = False
    while pos < len(archive):
        header = archive[pos : pos + 110]
        if not header.strip(b"\0"):
            output.extend(archive[pos:])
            break
        if header[:6] != b"070701":
            raise ValueError("Expected newc ramdisk")
        size = int(header[54:62], 16)
        namesize = int(header[94:102], 16)
        name = archive[pos + 110 : pos + 110 + namesize]
        data_start = (pos + 110 + namesize + 3) & ~3
        end = (data_start + size + 3) & ~3
        data = archive[data_start : data_start + size]
        clean_name = name.removeprefix(b"./").rstrip(b"\0")
        if clean_name == b"test-droidian-init.sh":
            data = replace_once(data, EARLY_UPPER_OLD, EARLY_UPPER_NEW)
            data = replace_once(data, MOUNT_BLOCK_OLD, MOUNT_BLOCK_NEW)
            data = replace_once(data, EARLY_AFTER_MOUNT_OLD, EARLY_AFTER_MOUNT_NEW)
            data = replace_once(data, LXC_PATCH_OLD, LXC_PATCH_NEW)
            data = replace_once(data, VINTF_OLD, VINTF_NEW)
            data = replace_once(data, BOOT_STATUS_OLD, BOOT_STATUS_NEW)
            data = replace_once(data, WAIT_HWC_OLD, WAIT_HWC_NEW)
            data = replace_once(data, V29_CP_OLD, V29_CP_NEW)
            found = True
        elif clean_name == b"wifi-v26/setup.sh":
            data = replace_once(data, WIFI_LN_OLD, WIFI_LN_NEW)
        elif clean_name == b"vendor-readonly":
            data = replace_once(data, VENDOR_SLOT_OLD, VENDOR_SLOT_NEW)
        elif clean_name == b"wifi-v26/firmware.sh":
            data = replace_once(data, WIFI_FW_SLOT_OLD, WIFI_FW_SLOT_NEW)
        elif rate_so is not None and clean_name == b"berlin-v29-overlay/usr/local/lib/libberlin_rate.so":
            data = rate_so
        header = header[:54] + f"{len(data):08x}".encode() + header[62:]
        output.extend(pad(header + name, 4))
        output.extend(pad(data, 4))
        pos = end
    if not found:
        raise ValueError("test-droidian-init.sh not found in ramdisk")
    return bytes(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    image = args.source.read_bytes()
    version = struct.unpack_from("<I", image, 40)[0]
    if image[:8] != b"ANDROID!" or version != 3:
        raise ValueError("Expected Android boot header v3")
    kernel_size, ramdisk_size = struct.unpack_from("<II", image, 8)
    offset = PAGE + (kernel_size + PAGE - 1) // PAGE * PAGE
    ramdisk = image[offset : offset + ramdisk_size]
    if ramdisk[:4] != bytes(4) or ramdisk[4:7] != b"\x1f\x8b\x08":
        raise ValueError("Unexpected Berlin ramdisk preamble")
    if any(image[offset + ramdisk_size :]):
        raise ValueError("Unexpected trailing data after ramdisk")

    rate_path = Path(__file__).with_name("rate-fix") / "libberlin_rate.so"
    rate_so = rate_path.read_bytes() if rate_path.is_file() else None
    if rate_so is not None:
        print(f"Embedding {rate_path.name} ({len(rate_so)} B)")
    rebuilt = ramdisk[:4] + gzip.compress(patch_cpio(gzip.decompress(ramdisk[4:]), rate_so=rate_so), mtime=0)
    prefix = bytearray(image[:offset])
    struct.pack_into("<I", prefix, 12, len(rebuilt))
    args.output.write_bytes(bytes(prefix) + pad(rebuilt, PAGE))
    digest = hashlib.sha256(args.output.read_bytes()).hexdigest()
    print(f"{args.output.name} SHA256 {digest}")


if __name__ == "__main__":
    main()
