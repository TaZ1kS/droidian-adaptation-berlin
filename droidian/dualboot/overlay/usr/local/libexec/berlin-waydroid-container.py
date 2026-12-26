#!/usr/bin/python3
# Wrapper for waydroid-container.service on berlin dualboot.
# Redirect Waydroid's vendor_extra bind-mount to /run/berlin-waydroid-vendor
# (RAM-backed overlayfs of host Android 17 /vendor with overlapping VNDK v33
# and /system libraries whited out).
import os
import sys

sys.path.insert(0, "/usr/lib/waydroid")

import tools
import tools.config
import tools.helpers.images as _images

_FILTERED_VENDOR = "/run/berlin-waydroid-vendor"
_orig_mount_rootfs = _images.mount_rootfs


def _rewrite_vendor_extra():
    cfg_path = tools.config.defaults["lxc"] + "/waydroid/config_nodes"
    if not os.path.isfile(cfg_path) or not os.path.isdir(_FILTERED_VENDOR):
        return
    with open(cfg_path, "r", encoding="utf-8") as f:
        text = f.read()
    old = "lxc.mount.entry = /vendor vendor_extra "
    new = f"lxc.mount.entry = {_FILTERED_VENDOR} vendor_extra "
    updated = text.replace(old, new)
    for node in ("video32", "video33"):
        entry = f"lxc.mount.entry = /dev/{node} dev/{node} none bind,create=file,optional 0 0"
        if f"/dev/{node} " not in updated and os.path.exists(f"/dev/{node}"):
            if updated and not updated.endswith("\n"):
                updated += "\n"
            updated += entry + "\n"
    qc2_entry = "lxc.mount.entry = /vendor/lib vendor_extra/qc2_lib none rbind,ro,optional 0 0"
    if "vendor_extra/qc2_lib" not in updated and os.path.isdir("/vendor/lib"):
        if updated and not updated.endswith("\n"):
            updated += "\n"
        updated += qc2_entry + "\n"
    fw_entry = "lxc.mount.entry = /android/vendor/firmware_mnt vendor/firmware_mnt none rbind,ro,optional 0 0"
    if "vendor/firmware_mnt" not in updated and os.path.isdir("/android/vendor/firmware_mnt"):
        if updated and not updated.endswith("\n"):
            updated += "\n"
        updated += fw_entry + "\n"
    if updated != text:
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(updated)


def _berlin_mount_rootfs(args, images_dir, session):
    _orig_mount_rootfs(args, images_dir, session)
    _rewrite_vendor_extra()


_images.mount_rootfs = _berlin_mount_rootfs

if __name__ == "__main__":
    os.umask(0o0022)
    sys.exit(tools.main())
