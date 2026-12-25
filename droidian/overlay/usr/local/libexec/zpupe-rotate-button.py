#!/usr/bin/env python3
"""Android-style floating rotation suggestion button for Phosh on berlin.

Shows a small circular rotate icon in the bottom-left corner for 2 seconds when
auto-rotate is locked and the accelerometer reports a different orientation.
Tapping the button applies the suggested transform via Mutter DisplayConfig.
"""
import signal
import sys

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, Gio, GLib, Gtk, GtkLayerShell  # noqa: E402

SENSOR_BUS_NAME = "net.hadess.SensorProxy"
SENSOR_OBJ_PATH = "/net/hadess/SensorProxy"
SENSOR_IFACE = "net.hadess.SensorProxy"

DISPLAY_BUS_NAME = "org.gnome.Mutter.DisplayConfig"
DISPLAY_OBJ_PATH = "/org/gnome/Mutter/DisplayConfig"
DISPLAY_IFACE = "org.gnome.Mutter.DisplayConfig"

SCREENSAVER_BUS_NAME = "org.gnome.ScreenSaver"
SCREENSAVER_OBJ_PATH = "/org/gnome/ScreenSaver"
SCREENSAVER_IFACE = "org.gnome.ScreenSaver"

TOUCHSCREEN_SCHEMA = "org.gnome.settings-daemon.peripherals.touchscreen"
ORIENT_LOCK_KEY = "orientation-lock"

ORIENT_TO_TRANSFORM = {
    "normal": 0,
    "right-up": 1,
    "bottom-up": 2,
    "left-up": 3,
}

SHOW_DURATION_MS = 2000

CSS = b"""
window.zpupe-rotate-win,
window.zpupe-rotate-win * {
    background-color: transparent;
}
button.zpupe-rotate-btn {
    min-width: 48px;
    min-height: 48px;
    padding: 0;
    margin: 0;
    border-radius: 24px;
    border: 1px solid rgba(255, 255, 255, 0.22);
    background-color: rgba(24, 24, 28, 0.86);
    background-image: none;
    color: #ffffff;
    box-shadow: 0 3px 10px rgba(0, 0, 0, 0.45);
}
button.zpupe-rotate-btn:hover,
button.zpupe-rotate-btn:active {
    background-color: rgba(48, 48, 56, 0.94);
}
button.zpupe-rotate-btn image {
    color: #ffffff;
}
"""


class ZpupeRotateButton:
    def __init__(self) -> None:
        self.sys_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.sess_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.settings = Gio.Settings.new(TOUCHSCREEN_SCHEMA)

        self.orientation_locked = self.settings.get_boolean(ORIENT_LOCK_KEY)
        self.screen_locked = self._query_screen_locked()
        self.accel_claimed = False
        self.last_orientation = "undefined"
        self.pending_transform: int | None = None
        self.hide_timer_id = 0
        self.subs_sys: list[int] = []
        self.subs_sess: list[int] = []

        self._build_window()
        self._connect_signals()
        self._update_claim()

    def _build_window(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title("zPuPe Rotate")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.set_app_paintable(True)
        win.get_style_context().add_class("zpupe-rotate-win")

        if screen is not None:
            visual = screen.get_rgba_visual()
            if visual is not None:
                win.set_visual(visual)

        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_namespace(win, "zpupe-rotate-button")
        GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.BOTTOM, True)
        GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.LEFT, True)
        GtkLayerShell.set_margin(win, GtkLayerShell.Edge.BOTTOM, 24)
        GtkLayerShell.set_margin(win, GtkLayerShell.Edge.LEFT, 20)
        GtkLayerShell.set_exclusive_zone(win, -1)
        GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.NONE)

        btn = Gtk.Button()
        btn.set_relief(Gtk.ReliefStyle.NONE)
        btn.set_can_focus(False)
        btn.set_size_request(48, 48)
        btn.get_style_context().add_class("zpupe-rotate-btn")

        icon = Gtk.Image.new_from_icon_name(
            "object-rotate-right-symbolic", Gtk.IconSize.LARGE_TOOLBAR
        )
        icon.set_pixel_size(24)
        btn.add(icon)
        btn.connect("clicked", self._on_button_clicked)

        win.add(btn)
        btn.show_all()
        self.win = win
        self.btn = btn

    def _connect_signals(self) -> None:
        self.settings.connect(f"changed::{ORIENT_LOCK_KEY}", self._on_orient_lock_changed)

        self.subs_sess.append(
            self.sess_bus.signal_subscribe(
                SCREENSAVER_BUS_NAME,
                SCREENSAVER_IFACE,
                "ActiveChanged",
                SCREENSAVER_OBJ_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_screensaver_changed,
            )
        )
        self.subs_sess.append(
            self.sess_bus.signal_subscribe(
                DISPLAY_BUS_NAME,
                DISPLAY_IFACE,
                "MonitorsChanged",
                DISPLAY_OBJ_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_monitors_changed,
            )
        )

        self.subs_sys.append(
            self.sys_bus.signal_subscribe(
                SENSOR_BUS_NAME,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                SENSOR_OBJ_PATH,
                SENSOR_IFACE,
                Gio.DBusSignalFlags.NONE,
                self._on_sensor_props_changed,
            )
        )
        self.subs_sys.append(
            self.sys_bus.signal_subscribe(
                "org.freedesktop.DBus",
                "org.freedesktop.DBus",
                "NameOwnerChanged",
                "/org/freedesktop/DBus",
                SENSOR_BUS_NAME,
                Gio.DBusSignalFlags.NONE,
                self._on_sensor_owner_changed,
            )
        )

    def _query_screen_locked(self) -> bool:
        try:
            res = self.sess_bus.call_sync(
                SCREENSAVER_BUS_NAME,
                SCREENSAVER_OBJ_PATH,
                SCREENSAVER_IFACE,
                "GetActive",
                None,
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            return bool(res.unpack()[0])
        except GLib.Error:
            return False

    def _call_sensor_method(self, method: str) -> bool:
        try:
            self.sys_bus.call_sync(
                SENSOR_BUS_NAME,
                SENSOR_OBJ_PATH,
                SENSOR_IFACE,
                method,
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            return True
        except GLib.Error as exc:
            print(f"zpupe-rotate-button: {method} failed: {exc}", flush=True)
            return False

    def _update_claim(self) -> None:
        want = self.orientation_locked and not self.screen_locked
        if want and not self.accel_claimed:
            if self._call_sensor_method("ClaimAccelerometer"):
                self.accel_claimed = True
                print("zpupe-rotate-button: ClaimAccelerometer", flush=True)
        elif not want and self.accel_claimed:
            self._call_sensor_method("ReleaseAccelerometer")
            self.accel_claimed = False
            print("zpupe-rotate-button: ReleaseAccelerometer", flush=True)
            self._hide_button()
        elif not want:
            self._hide_button()

    def _get_display_state(self):
        try:
            res = self.sess_bus.call_sync(
                DISPLAY_BUS_NAME,
                DISPLAY_OBJ_PATH,
                DISPLAY_IFACE,
                "GetCurrentState",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            serial, monitors, logical_monitors, _props = res.unpack()
        except GLib.Error as exc:
            print(f"zpupe-rotate-button: GetCurrentState failed: {exc}", flush=True)
            return None

        if not logical_monitors:
            return None

        builtin_connector = None
        builtin_mode = None
        first_connector = None
        first_mode = None

        for mon in monitors:
            (connector, _vendor, _product, _serial_s), modes, mprops = mon
            current_mode = None
            for mode in modes:
                mode_id = mode[0]
                mode_props = mode[6] if len(mode) > 6 else {}
                if mode_props.get("is-current"):
                    current_mode = mode_id
                    break
            if current_mode is None and modes:
                current_mode = modes[0][0]
            if first_connector is None:
                first_connector, first_mode = connector, current_mode
            if mprops.get("is-builtin"):
                builtin_connector, builtin_mode = connector, current_mode
                break

        connector = builtin_connector or first_connector
        mode_id = builtin_mode or first_mode
        if not connector or not mode_id:
            return None

        target_lm = None
        for lm in logical_monitors:
            lx, ly, scale, transform, primary, lm_mons, _lm_props = lm
            for lm_c, _lm_v, _lm_p, _lm_s in lm_mons:
                if lm_c == connector:
                    target_lm = (lx, ly, scale, transform, primary)
                    break
            if target_lm is not None:
                break

        if target_lm is None:
            lx, ly, scale, transform, primary, _lm_mons, _lm_props = logical_monitors[0]
            target_lm = (lx, ly, scale, transform, primary)

        return (serial, connector, mode_id, *target_lm)

    def _apply_transform(self, transform: int) -> None:
        state = self._get_display_state()
        if state is None:
            return
        serial, connector, mode_id, lx, ly, scale, _cur_tf, _primary = state
        params = GLib.Variant(
            "(uua(iiduba(ssa{sv}))a{sv})",
            (
                int(serial),
                1,
                [
                    (
                        int(lx),
                        int(ly),
                        float(scale),
                        int(transform),
                        True,
                        [(str(connector), str(mode_id), {})],
                    )
                ],
                {},
            ),
        )
        try:
            self.sess_bus.call_sync(
                DISPLAY_BUS_NAME,
                DISPLAY_OBJ_PATH,
                DISPLAY_IFACE,
                "ApplyMonitorsConfig",
                params,
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            print(f"zpupe-rotate-button: applied transform={transform}", flush=True)
        except GLib.Error as exc:
            print(f"zpupe-rotate-button: ApplyMonitorsConfig failed: {exc}", flush=True)

    def _cancel_hide_timer(self) -> None:
        if self.hide_timer_id:
            GLib.source_remove(self.hide_timer_id)
            self.hide_timer_id = 0

    def _hide_button(self) -> bool:
        self._cancel_hide_timer()
        self.pending_transform = None
        if self.win.get_visible():
            self.win.hide()
        return False

    def _show_button(self, target_transform: int) -> None:
        self.pending_transform = target_transform
        self._cancel_hide_timer()
        if not self.win.get_visible():
            self.win.show()
        self.hide_timer_id = GLib.timeout_add(SHOW_DURATION_MS, self._hide_button)

    def _consider_orientation(self, orient: str) -> None:
        if not self.orientation_locked or self.screen_locked:
            return
        target = ORIENT_TO_TRANSFORM.get(orient)
        if target is None:
            return
        state = self._get_display_state()
        if state is None:
            return
        _serial, _conn, _mode, _lx, _ly, _scale, cur_tf, _primary = state
        if target == cur_tf:
            self._hide_button()
            return
        self._show_button(target)

    def _on_button_clicked(self, _btn: Gtk.Button) -> None:
        target = self.pending_transform
        self._hide_button()
        if target is not None:
            self._apply_transform(target)

    def _on_orient_lock_changed(self, settings: Gio.Settings, key: str) -> None:
        self.orientation_locked = settings.get_boolean(key)
        print(f"zpupe-rotate-button: orientation-lock={self.orientation_locked}", flush=True)
        self._update_claim()

    def _on_screensaver_changed(
        self, _conn, _sender, _path, _iface, _signal, params: GLib.Variant
    ) -> None:
        self.screen_locked = bool(params.unpack()[0])
        self._update_claim()

    def _on_monitors_changed(
        self, _conn, _sender, _path, _iface, _signal, _params: GLib.Variant
    ) -> None:
        if self.pending_transform is None or not self.win.get_visible():
            return
        state = self._get_display_state()
        if state is not None and state[6] == self.pending_transform:
            self._hide_button()

    def _on_sensor_props_changed(
        self, _conn, _sender, _path, _iface, _signal, params: GLib.Variant
    ) -> None:
        _iface_name, changed, _invalidated = params.unpack()
        if "HasAccelerometer" in changed and changed["HasAccelerometer"]:
            self._update_claim()
        if "AccelerometerOrientation" in changed:
            orient = str(changed["AccelerometerOrientation"])
            if orient != self.last_orientation:
                self.last_orientation = orient
                self._consider_orientation(orient)

    def _on_sensor_owner_changed(
        self, _conn, _sender, _path, _iface, _signal, params: GLib.Variant
    ) -> None:
        _name, _old_owner, new_owner = params.unpack()
        self.accel_claimed = False
        if new_owner:
            self._update_claim()
        else:
            self._hide_button()

    def shutdown(self) -> None:
        self._hide_button()
        if self.accel_claimed:
            self._call_sensor_method("ReleaseAccelerometer")
            self.accel_claimed = False
        for sid in self.subs_sys:
            self.sys_bus.signal_unsubscribe(sid)
        for sid in self.subs_sess:
            self.sess_bus.signal_unsubscribe(sid)
        self.subs_sys.clear()
        self.subs_sess.clear()


def main() -> int:
    app = ZpupeRotateButton()

    def _on_signal(*_args) -> bool:
        app.shutdown()
        Gtk.main_quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal)
    print("zpupe-rotate-button: started", flush=True)
    try:
        Gtk.main()
    finally:
        app.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
