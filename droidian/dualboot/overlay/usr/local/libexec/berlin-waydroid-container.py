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
