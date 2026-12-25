#!/usr/bin/env python3
"""Berlin Double-Tap to Wake (DT2W) controller and org.droidian.MobileSettings backend.

Uses Motorola touchscreen_mmi sysfs `/sys/class/touchscreen/primary/gesture`:
- `gesture_store` parses decimal `%d`, with idx = (val >> 4) - 1, enable = val & 1,
  table = [0x01 (zero-tap), 0x02 (single-tap), 0x04 (double-tap)].
- Writing `49` (0x31) enables true double-tap (`0x04`).
- Writing `48` (0x30) disables double-tap (`0x04`).
Do NOT use `double_tap_enabled` on this driver: it controls bit 1 (single-tap).
"""

import logging
import os
import signal
import sys
import tempfile
import time

from gi.repository import Gio, GLib

GESTURE_SYSFS = "/sys/class/touchscreen/primary/gesture"
STATE_DIR = "/var/lib/berlin-dt2w"
STATE_FILE = os.path.join(STATE_DIR, "enabled")

BUS_NAME = "org.droidian.MobileSettings"
OBJECT_PATH = "/org/adishatz/MobileSettings"

# Decimal values for gesture_store (%d): 0x31=49 (double-tap on), 0x30=48 (off).
GESTURE_DT2W_ENABLE = "49\n"
GESTURE_DT2W_DISABLE = "48\n"

INTERFACE_XML = """
<node>
  <interface name='org.droidian.MobileSettings'>
    <method name='Set'>
      <arg direction='in' name='setting' type='s'/>
      <arg direction='in' name='value' type='v'/>
    </method>
  </interface>
</node>
"""

LOG = logging.getLogger("berlin-dt2w")


def read_saved_state() -> bool:
    try:
        with open(STATE_FILE, "r", encoding="ascii") as f:
            raw = f.read().strip().lower()
        if raw in ("0", "false", "no", "off"):
            return False
        if raw in ("1", "true", "yes", "on"):
            return True
    except OSError:
        pass
    return True


def save_state(enabled: bool) -> None:
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".enabled.", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write("1\n" if enabled else "0\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def apply_dt2w(enabled: bool) -> bool:
    val = GESTURE_DT2W_ENABLE if enabled else GESTURE_DT2W_DISABLE
    try:
        with open(GESTURE_SYSFS, "w", encoding="ascii") as f:
            f.write(val)
        readback = ""
        try:
            with open(GESTURE_SYSFS, "r", encoding="ascii") as f:
                readback = f.read().strip()
        except OSError:
            pass
        LOG.info(
            "DT2W set enabled=%s (wrote %s to %s, sysfs readback=%r)",
            enabled,
            val.strip(),
            GESTURE_SYSFS,
            readback,
        )
        return True
    except OSError as exc:
        LOG.error("Failed writing %s to %s: %s", val.strip(), GESTURE_SYSFS, exc)
        return False


def wait_for_sysfs(timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if os.path.exists(GESTURE_SYSFS):
            return True
        time.sleep(0.25)
    return os.path.exists(GESTURE_SYSFS)


def unpack_variant(var: GLib.Variant):
    while var is not None and var.get_type_string() == "v":
        var = var.get_variant()
    return var.unpack() if var is not None else None


class MobileSettingsService:
    def __init__(self, loop: GLib.MainLoop) -> None:
        self.loop = loop
        self.node_info = Gio.DBusNodeInfo.new_for_xml(INTERFACE_XML)
        self.iface_info = self.node_info.lookup_interface(BUS_NAME)
        self.reg_id = 0
        self.owner_id = 0

    def start(self) -> None:
        flags = (
            Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT
            | Gio.BusNameOwnerFlags.REPLACE
        )
        self.owner_id = Gio.bus_own_name(
            Gio.BusType.SYSTEM,
            BUS_NAME,
            flags,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )

    def stop(self) -> None:
        if self.owner_id:
            Gio.bus_unown_name(self.owner_id)
            self.owner_id = 0

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        self.reg_id = conn.register_object(
            OBJECT_PATH,
            self.iface_info,
            self._handle_method_call,
            None,
            None,
        )
        LOG.info("Registered %s at %s (id=%d)", BUS_NAME, OBJECT_PATH, self.reg_id)

    def _on_name_acquired(self, _conn: Gio.DBusConnection, name: str) -> None:
        LOG.info("Acquired system bus name %s", name)

    def _on_name_lost(self, _conn: Gio.DBusConnection, name: str) -> None:
        LOG.warning("Lost system bus name %s", name)

    def _handle_method_call(
        self,
        _conn: Gio.DBusConnection,
        sender: str,
        _obj_path: str,
        _iface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method_name != "Set":
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown method: {method_name}",
            )
            return

        setting_name = parameters.get_child_value(0).get_string()
        raw_val = parameters.get_child_value(1)
        val = unpack_variant(raw_val)

        if setting_name == "touchpanel-double-tap":
            enabled = bool(val)
            LOG.info("D-Bus Set from %s: %s=%s", sender, setting_name, enabled)
            if not apply_dt2w(enabled):
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.Failed",
                    f"Failed to write {GESTURE_SYSFS}",
                )
                return
            try:
                save_state(enabled)
            except OSError as exc:
                LOG.warning("Failed to persist state to %s: %s", STATE_FILE, exc)
            invocation.return_value(None)
            return

        LOG.info("Ignoring unsupported setting from %s: %s=%r", sender, setting_name, val)
        invocation.return_value(None)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(name)s: %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if not wait_for_sysfs(15.0):
        LOG.warning("%s not present after 15s; continuing without initial write", GESTURE_SYSFS)
    else:
        enabled = read_saved_state()
        apply_dt2w(enabled)

    loop = GLib.MainLoop()
    service = MobileSettingsService(loop)

    def _on_signal(signum: int) -> bool:
        LOG.info("Received signal %d, shutting down", signum)
        service.stop()
        loop.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal, signal.SIGTERM)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal, signal.SIGINT)

    service.start()
    loop.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
