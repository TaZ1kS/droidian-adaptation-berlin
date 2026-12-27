#!/usr/bin/python3
# Wrapper for waydroid-container.service on berlin dualboot.
# Redirect Waydroid's vendor_extra bind-mount to /run/berlin-waydroid-vendor
# (RAM-backed overlayfs of host Android 17 /vendor with overlapping VNDK v33
# and /system libraries whited out).
import os
import subprocess
import sys
import time

sys.path.insert(0, "/usr/lib/waydroid")

import dbus.service
import tools
import tools.actions.container_manager as _container_manager
import tools.config
import tools.helpers.images as _images
import tools.helpers.lxc as _lxc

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


class _BerlinDbusContainerManager(_container_manager.DbusContainerManager):
    _boot_pid = None
    _boot_completed_at = None
    _display_asleep = False

    @dbus.service.method("id.waydro.ContainerManager", in_signature='', out_signature='')
    def Unfreeze(self):
        super().Unfreeze()
        if self._display_asleep:
            self.SetDisplayAwake(True)

    @dbus.service.method("id.waydro.ContainerManager", in_signature='', out_signature='b')
    def CanAutoFreeze(self):
        if _lxc.status(self.args) != "RUNNING":
            return False
        try:
            pid = subprocess.check_output(
                ["lxc-info", "-P", tools.config.defaults["lxc"], "-n", "waydroid", "-p", "-H"],
                text=True,
                timeout=2,
            ).strip()
            if not pid:
                return False
            if pid != self._boot_pid:
                self._boot_pid = pid
                self._boot_completed_at = None
                self._display_asleep = False
            if self._boot_completed_at is None:
                out = subprocess.check_output(
                    [
                        "nsenter", "-t", pid, "-m", "-u", "-i", "-n", "-p", "-r", "--",
                        "/system/bin/getprop", "sys.boot_completed",
                    ],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                ).strip()
                if out != "1":
                    return False
                self._boot_completed_at = time.monotonic()
            return (time.monotonic() - self._boot_completed_at) >= 30.0
        except Exception:
            return False

    @dbus.service.method("id.waydro.ContainerManager", in_signature='b', out_signature='b')
    def SetDisplayAwake(self, awake):
        if _lxc.status(self.args) != "RUNNING":
            return False
        try:
            pid = subprocess.check_output(
                ["lxc-info", "-P", tools.config.defaults["lxc"], "-n", "waydroid", "-p", "-H"],
                text=True,
                timeout=2,
            ).strip()
            if not pid:
                return False
            keycode = "224" if awake else "223"
            rc = subprocess.call(
                [
                    "nsenter", "-t", pid, "-m", "-u", "-i", "-n", "-p", "-r", "--",
                    "/system/bin/cmd", "input", "keyevent", keycode,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            if rc == 0:
                self._display_asleep = (not bool(awake))
            return rc == 0
        except Exception:
            return False


_container_manager.DbusContainerManager = _BerlinDbusContainerManager

if __name__ == "__main__":
    os.umask(0o0022)
    sys.exit(tools.main())
