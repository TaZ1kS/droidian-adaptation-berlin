#!/usr/bin/env python3
"""Android-style floating rotation suggestion button for Phosh on berlin.

Shows a small circular rotate icon in the bottom-left corner for 2 seconds when
auto-rotate is locked and the accelerometer reports a different orientation.
Tapping the button applies the suggested transform via wlr-randr.
"""
import signal
import subprocess
import sys
import time

try:
    import cairo
except ImportError:
    cairo = None

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, Gio, GLib, Gtk, GtkLayerShell  # noqa: E402

SENSOR_BUS_NAME = "net.hadess.SensorProxy"
SENSOR_OBJ_PATH = "/net/hadess/SensorProxy"
SENSOR_IFACE = "net.hadess.SensorProxy"

SCREENSAVER_BUS_NAME = "org.gnome.ScreenSaver"
SCREENSAVER_OBJ_PATH = "/org/gnome/ScreenSaver"
SCREENSAVER_IFACE = "org.gnome.ScreenSaver"

FEEDBACK_BUS_NAME = "org.sigxcpu.Feedback"
FEEDBACK_OBJ_PATH = "/org/sigxcpu/Feedback"
FEEDBACK_IFACE = "org.sigxcpu.Feedback"

TOUCHSCREEN_SCHEMA = "org.gnome.settings-daemon.peripherals.touchscreen"
ORIENT_LOCK_KEY = "orientation-lock"

ORIENT_TO_TRANSFORM = {
    "normal": "normal",
    "left-up": "90",
    "bottom-up": "180",
    "right-up": "270",
}

PHYSICAL_BOTTOM_LEFT_ANCHORS = {
    "normal": (
        {"BOTTOM": True, "LEFT": True, "TOP": False, "RIGHT": False},
        {"BOTTOM": 24, "LEFT": 20, "TOP": 0, "RIGHT": 0},
    ),
    "90": (
        {"TOP": True, "LEFT": True, "BOTTOM": False, "RIGHT": False},
        {"TOP": 20, "LEFT": 24, "BOTTOM": 0, "RIGHT": 0},
    ),
    "180": (
        {"TOP": True, "RIGHT": True, "BOTTOM": False, "LEFT": False},
        {"TOP": 24, "RIGHT": 20, "BOTTOM": 0, "LEFT": 0},
    ),
    "270": (
        {"BOTTOM": True, "RIGHT": True, "TOP": False, "LEFT": False},
        {"BOTTOM": 20, "RIGHT": 24, "TOP": 0, "LEFT": 0},
    ),
}

SHOW_DURATION_MS = 2000
FADE_DURATION_S = 0.25
FADE_TICK_MS = 16

CSS = b"""
window.background.zpupe-rotate-win,
window.zpupe-rotate-win {
    background: none;
    background-color: rgba(0, 0, 0, 0);
    box-shadow: none;
    border: none;
}
button.zpupe-rotate-btn {
    min-width: 48px;
    min-height: 48px;
    padding: 0;
    margin: 0;
    border-radius: 9999px;
    border: 1.5px solid rgba(255, 255, 255, 0.28);
    background-color: rgba(24, 24, 28, 0.88);
    background-image: none;
    color: #ffffff;
    box-shadow: none;
}
button.zpupe-rotate-btn:hover,
button.zpupe-rotate-btn:active {
    background-color: rgba(48, 48, 56, 0.94);
}
button.zpupe-rotate-btn image {
    color: #ffffff;
    background: none;
    background-color: transparent;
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
        self.pending_transform: str | None = None
        self.last_cur_transform: str | None = None
        self.hide_timer_id = 0
        self.fade_timer_id = 0
        self.alpha = 0.0
        self.fade_start_alpha = 0.0
        self.fade_target_alpha = 0.0
        self.fade_start_ts = 0.0
        self.fade_hide_on_done = False
        self.subs_sys: list[int] = []
        self.subs_sess: list[int] = []

        self._build_window()
        self._connect_signals()
        self._update_claim()

    def _on_win_draw(self, _widget: Gtk.Widget, cr) -> bool:
        if cairo is not None:
            cr.save()
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.paint()
            cr.restore()
        return False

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
        win.set_border_width(0)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.set_app_paintable(True)
        win.get_style_context().add_class("zpupe-rotate-win")

        if screen is not None:
            visual = screen.get_rgba_visual()
            if visual is not None:
                win.set_visual(visual)

        win.connect("draw", self._on_win_draw)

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

    def _get_wlr_output_state(self) -> tuple[str, str] | None:
        try:
            proc = subprocess.run(
                ["wlr-randr"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"zpupe-rotate-button: wlr-randr failed: {exc}", flush=True)
            return None

        if proc.returncode != 0:
            err = (proc.stderr or "").strip()
            print(f"zpupe-rotate-button: wlr-randr exited {proc.returncode}: {err}", flush=True)
            return None

        outputs: list[tuple[str, bool, str]] = []
        cur_name: str | None = None
        cur_enabled = False
        cur_transform = "normal"

        for line in proc.stdout.splitlines():
            if not line:
                continue
            if not line[0].isspace():
                if cur_name is not None:
                    outputs.append((cur_name, cur_enabled, cur_transform))
                cur_name = line.split()[0]
                cur_enabled = False
                cur_transform = "normal"
            elif cur_name is not None:
                stripped = line.strip()
                if stripped.startswith("Enabled:"):
                    cur_enabled = stripped.split(":", 1)[1].strip().lower() == "yes"
                elif stripped.startswith("Transform:"):
                    cur_transform = stripped.split(":", 1)[1].strip().lower()

        if cur_name is not None:
            outputs.append((cur_name, cur_enabled, cur_transform))

        for name, enabled, transform in outputs:
            if name == "HWCOMPOSER-1" and enabled:
                return (name, transform)
        for name, enabled, transform in outputs:
            if enabled:
                return (name, transform)
        return None

    def _apply_transform(self, transform: str) -> None:
        state = self._get_wlr_output_state()
        if state is None:
            return
        output_name, _cur_tf = state
        try:
            proc = subprocess.run(
                ["wlr-randr", "--output", output_name, "--transform", transform],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                print(
                    f"zpupe-rotate-button: wlr-randr {output_name} -> transform={transform}",
                    flush=True,
                )
            else:
                err = (proc.stderr or proc.stdout or "").strip()
                print(
                    f"zpupe-rotate-button: wlr-randr set failed ({proc.returncode}): {err}",
                    flush=True,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"zpupe-rotate-button: wlr-randr apply error: {exc}", flush=True)

    def _cancel_hide_timer(self) -> None:
        if self.hide_timer_id:
            GLib.source_remove(self.hide_timer_id)
            self.hide_timer_id = 0

    def _cancel_fade(self) -> None:
        if self.fade_timer_id:
            GLib.source_remove(self.fade_timer_id)
            self.fade_timer_id = 0

    def _on_fade_tick(self) -> bool:
        elapsed = time.monotonic() - self.fade_start_ts
        t = min(1.0, max(0.0, elapsed / FADE_DURATION_S))
        s = t * t * (3.0 - 2.0 * t)
        self.alpha = self.fade_start_alpha + (self.fade_target_alpha - self.fade_start_alpha) * s
        self.btn.set_opacity(self.alpha)
        if t >= 1.0:
            self.alpha = self.fade_target_alpha
            self.btn.set_opacity(self.alpha)
            self.fade_timer_id = 0
            if self.fade_hide_on_done:
                self.pending_transform = None
                if self.win.get_visible():
                    self.win.hide()
            return False
        return True

    def _start_fade(self, target_alpha: float, hide_on_done: bool = False) -> None:
        self._cancel_fade()
        self.fade_start_alpha = self.alpha
        self.fade_target_alpha = target_alpha
        self.fade_start_ts = time.monotonic()
        self.fade_hide_on_done = hide_on_done
        self.fade_timer_id = GLib.timeout_add(FADE_TICK_MS, self._on_fade_tick)

    def _hide_button(self) -> bool:
        self._cancel_hide_timer()
        self._cancel_fade()
        self.alpha = 0.0
        self.btn.set_opacity(0.0)
        self.pending_transform = None
        if self.win.get_visible():
            self.win.hide()
        return False

    def _fade_out_button(self) -> bool:
        self._cancel_hide_timer()
        if self.win.get_visible():
            self._start_fade(0.0, hide_on_done=True)
        else:
            self._cancel_fade()
            self.alpha = 0.0
            self.btn.set_opacity(0.0)
            self.pending_transform = None
        return False

    def _set_physical_bottom_left_anchor(self, cur_transform: str) -> None:
        anchors, margins = PHYSICAL_BOTTOM_LEFT_ANCHORS.get(
            cur_transform, PHYSICAL_BOTTOM_LEFT_ANCHORS["normal"]
        )
        edge_map = {
            "TOP": GtkLayerShell.Edge.TOP,
            "BOTTOM": GtkLayerShell.Edge.BOTTOM,
            "LEFT": GtkLayerShell.Edge.LEFT,
            "RIGHT": GtkLayerShell.Edge.RIGHT,
        }
        for name, edge in edge_map.items():
            GtkLayerShell.set_anchor(self.win, edge, anchors[name])
            GtkLayerShell.set_margin(self.win, edge, margins[name])

    def _show_button(self, target_transform: str, cur_transform: str) -> None:
        self.pending_transform = target_transform
        self._cancel_hide_timer()
        self._cancel_fade()
        if self.win.get_visible() and cur_transform != self.last_cur_transform:
            self.win.hide()
        self._set_physical_bottom_left_anchor(cur_transform)
        self.last_cur_transform = cur_transform
        if not self.win.get_visible():
            self.alpha = 0.0
            self.btn.set_opacity(0.0)
            self.win.show()
        self._start_fade(1.0, hide_on_done=False)
        self.hide_timer_id = GLib.timeout_add(SHOW_DURATION_MS, self._fade_out_button)

    def _consider_orientation(self, orient: str) -> None:
        if not self.orientation_locked or self.screen_locked:
            return
        target = ORIENT_TO_TRANSFORM.get(orient)
        if target is None:
            return
        state = self._get_wlr_output_state()
        if state is None:
            return
        _name, cur_tf = state
        if target == cur_tf:
            self._fade_out_button()
            return
        self._show_button(target, cur_tf)

    def _trigger_haptic(self) -> None:
        try:
            self.sess_bus.call(
                FEEDBACK_BUS_NAME,
                FEEDBACK_OBJ_PATH,
                FEEDBACK_IFACE,
                "TriggerFeedback",
                GLib.Variant("(ssa{sv}i)", ("org.berlin.zpupe", "button-pressed", {}, -1)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
                None,
                None,
            )
        except GLib.Error as exc:
            print(f"zpupe-rotate-button: TriggerFeedback failed: {exc}", flush=True)

    def _on_button_clicked(self, _btn: Gtk.Button) -> None:
        self._trigger_haptic()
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
    print(f"zpupe-rotate-button: started (cairo={'yes' if cairo else 'no'})", flush=True)
    try:
        Gtk.main()
    finally:
        app.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
