#!/usr/bin/env python3
"""Screen-off fingerprint unlock daemon for Droidian/Phosh (Motorola Edge 20).

Combines flicker-free wake-first unlocking with responsive, reliable arming:
1. Single authoritative lock state: org.freedesktop.login1.Session.LockedHint
   (IdleHint is explicitly ignored so turning the screen off never aborts).
2. Single authoritative screen power check: /sys/class/backlight/panel0-backlight/bl_power
   (0 = on, 4 = off; matches berlin-moto-gestures, berlin-assistant-key, berlin-hwkeys).
3. Wake-first unlock sequence on Identified:
   - If bl_power == 0 (already on): unlock immediately, never touch PowerSaveMode.
   - If bl_power != 0 (off): set PowerSaveMode=0 once, poll bl_power every 20ms,
     wait 100ms settle after bl_power==0, then call UnlockSession.
     Never touch PowerSaveMode after UnlockSession.
     Only perform a single 1->0 cached-property refresh if bl_power is still != 0
     at 320ms (and never after bl_power becomes 0).
4. Power-key aware smart lock cooldown (reads KEY_POWER from berlin-hwkeys-uinput,
   fallback qpnp_pon) so arming happens right after releasing the power button
   instead of leaving a 1.3s+ dead window.
5. Fast 40ms re-arm on droidian-fpd's 30s timeout and fast (150/300/600ms) retry
   on transient busy (rc=3).
6. Refresh Identify() when the display transitions ON -> OFF while already locked
   so Goodix FDT switches cleanly to screen-off detection.
7. AcquisitionInfo logging with rate-limited mismatch feedback.
"""

from __future__ import annotations

import argparse
import array
import datetime as dt
import errno
import glob
import os
import signal
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Any, Callable

# Lock cooldowns (power-key aware)
POWER_RELEASE_COOLDOWN_MS = int(os.environ.get("FPD_POWER_RELEASE_COOLDOWN_MS", "650"))
MIN_LOCK_COOLDOWN_MS = int(os.environ.get("FPD_MIN_LOCK_COOLDOWN_MS", "600"))
IDLE_LOCK_COOLDOWN_MS = int(os.environ.get("FPD_IDLE_LOCK_COOLDOWN_MS", "300"))
FALLBACK_LOCK_COOLDOWN_MS = int(os.environ.get("FPD_FALLBACK_LOCK_COOLDOWN_MS", "800"))
POWER_HOLD_MAX_WAIT_MS = int(os.environ.get("FPD_POWER_HOLD_MAX_WAIT_MS", "1500"))
MIN_OFF_BEFORE_WAKE_MS = int(os.environ.get("FPD_MIN_OFF_BEFORE_WAKE_MS", "800"))
RECENT_POWER_WINDOW_S = 1.5

# Rearm / retry / backoff
STARTUP_LOCK_DELAY_MS = int(os.environ.get("FPD_STARTUP_LOCK_DELAY_MS", "200"))
REARM_DELAY_MS = int(os.environ.get("FPD_REARM_DELAY_MS", "60"))
BUSY_RETRY_DELAYS_MS = (150, 300, 600)
LOCKOUT_BACKOFF_MS = int(os.environ.get("FPD_LOCKOUT_BACKOFF_MS", "30000"))
ERROR_BACKOFF_BASE_MS = int(os.environ.get("FPD_ERROR_BACKOFF_BASE_MS", "3000"))
ERROR_BACKOFF_MAX_MS = int(os.environ.get("FPD_ERROR_BACKOFF_MAX_MS", "15000"))

# Screen-off refresh while locked
SCREEN_OFF_REFRESH_DELAY_MS = int(os.environ.get("FPD_SCREEN_OFF_REFRESH_DELAY_MS", "300"))
SCREEN_OFF_REARM_MS = int(os.environ.get("FPD_SCREEN_OFF_REARM_MS", "60"))

# Wake-first timing
WAKE_POLL_MS = int(os.environ.get("FPD_WAKE_POLL_MS", "40"))
WAKE_FALLBACK_MS = int(os.environ.get("FPD_WAKE_FALLBACK_MS", "400"))
WAKE_SETTLE_MS = int(os.environ.get("FPD_WAKE_SETTLE_MS", "180"))
SCREEN_ON_IDLE_SETTLE_MS = int(os.environ.get("FPD_SCREEN_ON_IDLE_SETTLE_MS", "40"))
WAKE_TIMEOUT_MS = int(os.environ.get("FPD_WAKE_TIMEOUT_MS", "1000"))

KEY_WAKEUP = 143
MINIMAL_WAKEUP_KEYMAP = (
    b'xkb_keymap {\n'
    b'  xkb_keycodes "evdev_wakeup" {\n'
    b'    minimum = 8;\n'
    b'    maximum = 255;\n'
    b'    <I151> = 151;\n'
    b'  };\n'
    b'  xkb_types "minimal" {\n'
    b'    type "ONE_LEVEL" {\n'
    b'      modifiers = none;\n'
    b'      level_name[Level1] = "Any";\n'
    b'    };\n'
    b'  };\n'
    b'  xkb_compatibility "minimal" {\n'
    b'    interpret Any+AnyOf(all) { action = SetMods(modifiers=modMapMods); };\n'
    b'  };\n'
    b'  xkb_symbols "minimal" {\n'
    b'    name[Group1] = "English (US)";\n'
    b'    key <I151> { [ XF86WakeUp ] };\n'
    b'  };\n'
    b'};\n\x00'
)

# Grace / watchdog / feedback
POST_IDENTIFY_GRACE_S = float(os.environ.get("FPD_POST_IDENTIFY_GRACE_S", "3.0"))
MISMATCH_FEEDBACK_COOLDOWN_S = 1.0
WATCHDOG_INTERVAL_S = int(os.environ.get("FPD_WATCHDOG_INTERVAL_S", "10"))
SESSION_RETRY_MS = int(os.environ.get("FPD_SESSION_RETRY_MS", "2000"))

MAX_LOG_BYTES = 256 * 1024
BACKLIGHT_POWER_PATH = Path("/sys/class/backlight/panel0-backlight/bl_power")

# Linux input constants (aarch64)
EV_KEY = 0x01
KEY_POWER = 116
INPUT_EVENT_STRUCT = struct.Struct("@llHHi")  # 24 bytes on aarch64
POWER_DEVICE_NAMES = ("berlin-hwkeys-uinput", "qpnp_pon")

BUSY_FP_STATES = frozenset(
    {
        "FPSTATE_ENROLLING",
        "FPSTATE_VERIFYING",
        "FPSTATE_REMOVING",
        "FPSTATE_ENUMERATING",
    }
)

LOGIND_BUS = "org.freedesktop.login1"
LOGIND_MANAGER_PATH = "/org/freedesktop/login1"
LOGIND_MANAGER_IFACE = "org.freedesktop.login1.Manager"
LOGIND_SESSION_IFACE = "org.freedesktop.login1.Session"

FPD_BUS = "org.droidian.fingerprint"
FPD_PATH = "/org/droidian/fingerprint"
FPD_IFACE = "org.droidian.fingerprint"

DISPLAY_BUS = "org.gnome.Mutter.DisplayConfig"
DISPLAY_PATH = "/org/gnome/Mutter/DisplayConfig"
DISPLAY_IFACE = "org.gnome.Mutter.DisplayConfig"

FEEDBACK_BUS = "org.sigxcpu.Feedback"
FEEDBACK_PATH = "/org/sigxcpu/Feedback"
FEEDBACK_IFACE = "org.sigxcpu.Feedback"
FEEDBACK_APP_ID = "org.droidian.FpdUnlock"

DBUS_PROPS_IFACE = "org.freedesktop.DBus.Properties"


class Logger:
    def __init__(self, log_path: Path | None) -> None:
        self.log_path = log_path

    def log(self, level: str, msg: str) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        line = f"{ts} [{level}] {msg}\n"
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except OSError:
            pass
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > MAX_LOG_BYTES:
                data = self.log_path.read_bytes()[-(MAX_LOG_BYTES // 2) :]
                nl = data.find(b"\n")
                if nl != -1:
                    data = data[nl + 1 :]
                self.log_path.write_bytes(data)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass

    def info(self, msg: str) -> None:
        self.log("INFO", msg)

    def warning(self, msg: str) -> None:
        self.log("WARN", msg)

    def error(self, msg: str) -> None:
        self.log("ERROR", msg)


class Scheduler:
    """Thin abstraction over GLib timers so the controller is unit-testable."""

    def add_ms(self, delay_ms: int, callback: Callable[[], bool]) -> Any:
        raise NotImplementedError

    def remove(self, source_id: Any) -> None:
        raise NotImplementedError

    def now(self) -> float:
        return time.monotonic()


class Backend:
    """Abstract system/session interface for D-Bus and sysfs operations."""

    def get_fp_state(self) -> str | None:
        raise NotImplementedError

    def has_enrolled_fingers(self) -> bool:
        raise NotImplementedError

    def start_identify(self) -> tuple[bool, int | None]:
        """Returns (ok, status_code). status_code=0 means accepted."""
        raise NotImplementedError

    def abort_identify(self) -> bool:
        raise NotImplementedError

    def unlock_session(self) -> bool:
        raise NotImplementedError

    def trigger_feedback(self, event: str) -> None:
        raise NotImplementedError

    def read_bl_power(self) -> str | None:
        raise NotImplementedError

    def screen_is_on(self) -> bool:
        """True if bl_power == '0' (or unreadable, to avoid blind toggles)."""
        raise NotImplementedError

    def get_power_save_mode(self) -> int | None:
        raise NotImplementedError

    def set_power_save_mode(self, mode: int) -> bool:
        raise NotImplementedError

    def emit_wakeup_key(self) -> bool:
        raise NotImplementedError


class WaylandWakeupEmitter:
    """Pure-Python Wayland zwp_virtual_keyboard_v1 emitter for KEY_WAKEUP (143)."""

    @staticmethod
    def _wl_str(s: str) -> bytes:
        b = s.encode("utf-8") + b"\x00"
        pad = (4 - (len(b) % 4)) % 4
        return struct.pack("<I", len(b)) + b + (b"\x00" * pad)

    @staticmethod
    def _wl_msg(obj_id: int, opcode: int, payload: bytes = b"") -> bytes:
        size = 8 + len(payload)
        return struct.pack("<II", obj_id, (size << 16) | opcode) + payload

    @classmethod
    def emit_wakeup(cls, logger: Logger) -> bool:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        display = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        sock_path = os.path.join(runtime_dir, display)

        sock: socket.socket | None = None
        memfd: int | None = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(sock_path)

            next_id = 2
            def alloc_id() -> int:
                nonlocal next_id
                oid = next_id
                next_id += 1
                return oid

            reg_id = alloc_id()  # 2
            sock.sendall(cls._wl_msg(1, 1, struct.pack("<I", reg_id)))

            buf = bytearray()
            globals_map: dict[str, tuple[int, int]] = {}

            def sync_roundtrip() -> None:
                cb_id = alloc_id()
                sock.sendall(cls._wl_msg(1, 0, struct.pack("<I", cb_id)))
                while True:
                    while len(buf) >= 8:
                        obj, size_op = struct.unpack_from("<II", buf, 0)
                        size = size_op >> 16
                        op = size_op & 0xFFFF
                        if len(buf) < size:
                            break
                        payload = bytes(buf[8:size])
                        del buf[:size]
                        if obj == 1 and op == 0:
                            err_obj, err_code, slen = struct.unpack_from("<III", payload, 0)
                            msg = payload[12 : 12 + max(0, slen - 1)].decode("utf-8", "replace")
                            raise RuntimeError(
                                f"Wayland protocol error obj={err_obj} code={err_code}: {msg}"
                            )
                        if obj == reg_id and op == 0:
                            name, slen = struct.unpack_from("<II", payload, 0)
                            iface = payload[8 : 8 + max(0, slen - 1)].decode("utf-8", "replace")
                            off = 8 + ((slen + 3) & ~3)
                            (ver,) = struct.unpack_from("<I", payload, off)
                            globals_map[iface] = (name, ver)
                        elif obj == cb_id and op == 0:
                            return
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionError("Wayland socket closed unexpectedly")
                    buf.extend(chunk)

            sync_roundtrip()

            if "wl_seat" not in globals_map:
                raise RuntimeError("Wayland global wl_seat not advertised")
            if "zwp_virtual_keyboard_manager_v1" not in globals_map:
                raise RuntimeError("Wayland global zwp_virtual_keyboard_manager_v1 not advertised")

            seat_name, seat_ver = globals_map["wl_seat"]
            vk_mgr_name, vk_mgr_ver = globals_map["zwp_virtual_keyboard_manager_v1"]

            seat_id = alloc_id()
            sock.sendall(
                cls._wl_msg(
                    reg_id,
                    0,
                    struct.pack("<I", seat_name)
                    + cls._wl_str("wl_seat")
                    + struct.pack("<II", min(seat_ver, 7), seat_id),
                )
            )
            vk_mgr_id = alloc_id()
            sock.sendall(
                cls._wl_msg(
                    reg_id,
                    0,
                    struct.pack("<I", vk_mgr_name)
                    + cls._wl_str("zwp_virtual_keyboard_manager_v1")
                    + struct.pack("<II", min(vk_mgr_ver, 1), vk_mgr_id),
                )
            )
            vk_id = alloc_id()
            sock.sendall(cls._wl_msg(vk_mgr_id, 0, struct.pack("<II", seat_id, vk_id)))

            # Upload minimal XKB keymap containing <I151> = XF86WakeUp via memfd + SCM_RIGHTS
            memfd = os.memfd_create("fpd-wakeup-keymap", os.MFD_CLOEXEC)
            os.write(memfd, MINIMAL_WAKEUP_KEYMAP)
            os.lseek(memfd, 0, os.SEEK_SET)
            keymap_msg = cls._wl_msg(vk_id, 0, struct.pack("<II", 1, len(MINIMAL_WAKEUP_KEYMAP)))
            fds = array.array("i", [memfd])
            sock.sendmsg([keymap_msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds.tobytes())])
            os.close(memfd)
            memfd = None

            t_ms = int(time.monotonic() * 1000) & 0xFFFFFFFF
            sock.sendall(cls._wl_msg(vk_id, 1, struct.pack("<III", t_ms, KEY_WAKEUP, 1)))
            sync_roundtrip()

            time.sleep(0.015)

            t_ms = int(time.monotonic() * 1000) & 0xFFFFFFFF
            sock.sendall(cls._wl_msg(vk_id, 1, struct.pack("<III", t_ms, KEY_WAKEUP, 0)))
            sync_roundtrip()

            sock.sendall(cls._wl_msg(vk_id, 3))
            logger.info(f"Emitted Wayland virtual KEY_WAKEUP ({KEY_WAKEUP}) on {display}")
            return True
        except Exception as exc:
            logger.warning(f"Wayland KEY_WAKEUP failed ({sock_path}): {exc}")
            return False
        finally:
            if memfd is not None:
                try:
                    os.close(memfd)
                except OSError:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


class FingerprintUnlockController:
    """State machine managing wake-first screen-off fingerprint unlock."""

    def __init__(
        self,
        backend: Backend,
        scheduler: Scheduler,
        logger: Logger,
        *,
        power_key_available: bool = False,
    ) -> None:
        self.backend = backend
        self.scheduler = scheduler
        self.logger = logger

        self.locked = False
        self.fp_state: str | None = None
        self.identifying = False
        self.unlock_in_progress = False

        # Power-key tracking for smart lock cooldown
        self.power_key_available = power_key_available
        self.power_key_down = False
        self.last_power_release_mono: float | None = None
        self._waiting_power_release = False

        # Timers & backoff
        self._last_locked_mono: float | None = None
        self._arm_timer: Any = None
        self._arm_due_mono: float = 0.0
        self._arm_is_lockout = False
        self._busy_retry_idx = 0
        self._error_backoff_ms = 0
        self._post_identify_until: float = 0.0

        # Wake-first timers
        self._wake_timer: Any = None
        self._wake_started_mono: float = 0.0
        self._wake_fallback_done = False

        # Screen-off refresh tracking (when display blanks while already locked)
        self.last_power_save_mode: int | None = None
        self._screen_off_refresh_timer: Any = None

        # Rate-limit mismatch feedback
        self._last_mismatch_feedback_mono: float = -1e9

    def _cancel_arm_timer(self) -> None:
        if self._arm_timer is not None:
            self.scheduler.remove(self._arm_timer)
            self._arm_timer = None
            self._arm_due_mono = 0.0
            self._arm_is_lockout = False

    def _cancel_wake_timer(self) -> None:
        if self._wake_timer is not None:
            self.scheduler.remove(self._wake_timer)
            self._wake_timer = None

    def _cancel_screen_off_refresh_timer(self) -> None:
        if self._screen_off_refresh_timer is not None:
            self.scheduler.remove(self._screen_off_refresh_timer)
            self._screen_off_refresh_timer = None

    def _reset_retries(self) -> None:
        self._busy_retry_idx = 0
        self._error_backoff_ms = 0

    def _trigger_mismatch_feedback(self, source: str) -> None:
        now = self.scheduler.now()
        if now - self._last_mismatch_feedback_mono < MISMATCH_FEEDBACK_COOLDOWN_S:
            return
        self._last_mismatch_feedback_mono = now
        self.logger.info(f"Mismatch feedback ({source})")
        self.backend.trigger_feedback("bell-terminal")

    def _schedule_arm(self, delay_ms: int, reason: str, *, is_lockout: bool = False) -> None:
        if not self.locked or self.unlock_in_progress:
            return
        delay_ms = max(1, int(delay_ms))
        now = self.scheduler.now()
        new_due = now + (delay_ms / 1000.0)
        if self._arm_timer is not None:
            if self._arm_is_lockout and not is_lockout and now < self._arm_due_mono:
                self.logger.info(
                    f"Skipping re-arm ({reason}); lockout backoff active for "
                    f"{self._arm_due_mono - now:.1f}s"
                )
                return
            if is_lockout or new_due < self._arm_due_mono:
                self._cancel_arm_timer()
            else:
                return

        self._arm_due_mono = new_due
        self._arm_is_lockout = is_lockout
        self.logger.info(f"Scheduling Identify in {delay_ms}ms ({reason})")

        def _fire() -> bool:
            self._arm_timer = None
            self._arm_due_mono = 0.0
            self._arm_is_lockout = False
            self._waiting_power_release = False
            self._attempt_start_identify(reason)
            return False

        self._arm_timer = self.scheduler.add_ms(delay_ms, _fire)

    def _next_error_backoff_ms(self) -> int:
        if self._error_backoff_ms <= 0:
            self._error_backoff_ms = ERROR_BACKOFF_BASE_MS
        else:
            self._error_backoff_ms = min(self._error_backoff_ms * 2, ERROR_BACKOFF_MAX_MS)
        return self._error_backoff_ms

    def _next_busy_retry_ms(self) -> int:
        if self._busy_retry_idx < len(BUSY_RETRY_DELAYS_MS):
            delay = BUSY_RETRY_DELAYS_MS[self._busy_retry_idx]
            self._busy_retry_idx += 1
            return delay
        return self._next_error_backoff_ms()

    def _attempt_start_identify(self, reason: str) -> None:
        if not self.locked or self.unlock_in_progress:
            return
        now = self.scheduler.now()
        if now < self._post_identify_until:
            wait_ms = max(REARM_DELAY_MS, int((self._post_identify_until - now) * 1000))
            self._schedule_arm(wait_ms, "post-identify grace")
            return

        state = self.backend.get_fp_state()
        if state is not None:
            self.fp_state = state

        if self.fp_state == "FPSTATE_IDENTIFYING":
            self.identifying = True
            self._reset_retries()
            return

        if self.fp_state in BUSY_FP_STATES:
            self.logger.info(f"Scanner busy ({self.fp_state}); not interrupting")
            return

        if not self.backend.has_enrolled_fingers():
            self.logger.info("No enrolled fingerprints; skipping Identify")
            return

        ok, rc = self.backend.start_identify()
        if ok and (rc is None or rc == 0):
            self.identifying = True
            self._reset_retries()
            self.logger.info(f"Identify started ({reason})")
        else:
            self.identifying = False
            if ok and rc == 3:
                backoff = self._next_busy_retry_ms()
                self.logger.warning(
                    f"Identify busy (rc=3); fast retry in {backoff}ms"
                )
            else:
                backoff = self._next_error_backoff_ms()
                self.logger.warning(
                    f"Identify failed/rejected (ok={ok}, rc={rc}); retrying in {backoff}ms"
                )
            self._schedule_arm(backoff, f"retry after rc={rc}")

    def _stop_identify(self, reason: str) -> None:
        self._cancel_arm_timer()
        self._cancel_screen_off_refresh_timer()
        self._waiting_power_release = False
        self._reset_retries()
        state = self.backend.get_fp_state()
        if state is not None:
            self.fp_state = state
        if self.identifying or self.fp_state == "FPSTATE_IDENTIFYING":
            ok = self.backend.abort_identify()
            self.logger.info(f"Abort called ({reason}, ok={ok})")
        self.identifying = False

    def _finish_unlock(self, reason: str) -> None:
        self._cancel_wake_timer()
        bl = self.backend.read_bl_power()
        psm = self.backend.get_power_save_mode()
        self.logger.info(
            f"Calling UnlockSession ({reason}, bl_power={bl}, PowerSaveMode={psm})"
        )
        self.backend.unlock_session()
        self.unlock_in_progress = False

    def _schedule_wake_poll(self) -> None:
        self._cancel_wake_timer()
        self._wake_timer = self.scheduler.add_ms(WAKE_POLL_MS, self._on_wake_poll)

    def _on_wake_poll(self) -> bool:
        self._wake_timer = None
        if not self.unlock_in_progress:
            return False

        elapsed_ms = (self.scheduler.now() - self._wake_started_mono) * 1000.0
        if self.backend.screen_is_on():
            bl = self.backend.read_bl_power()
            self.logger.info(
                f"Screen is ON (bl_power={bl}) after {elapsed_ms:.0f}ms; "
                f"settling {WAKE_SETTLE_MS}ms before UnlockSession"
            )

            def _settle_done() -> bool:
                self._wake_timer = None
                if self.unlock_in_progress:
                    self._finish_unlock("wake settled")
                return False

            self._wake_timer = self.scheduler.add_ms(WAKE_SETTLE_MS, _settle_done)
            return False

        if elapsed_ms + 0.01 >= WAKE_TIMEOUT_MS:
            bl = self.backend.read_bl_power()
            self.logger.warning(
                f"Wake timed out after {elapsed_ms:.0f}ms (bl_power={bl}); "
                "unlocking anyway"
            )
            self._finish_unlock("wake timeout")
            return False

        if not self._wake_fallback_done and elapsed_ms + 0.01 >= WAKE_FALLBACK_MS:
            self._wake_fallback_done = True
            bl = self.backend.read_bl_power()
            psm = self.backend.get_power_save_mode()
            self.logger.info(
                f"Still off after {elapsed_ms:.0f}ms (bl_power={bl}, PowerSaveMode={psm}); "
                "retrying KEY_WAKEUP + PowerSaveMode=0 once"
            )
            self.backend.emit_wakeup_key()
            self.backend.set_power_save_mode(0)

        self._schedule_wake_poll()
        return False

    def apply_initial_lock_state(self, locked_hint: bool) -> None:
        self.locked = bool(locked_hint)
        bl = self.backend.read_bl_power()
        psm = self.backend.get_power_save_mode()
        self.last_power_save_mode = psm
        self.logger.info(
            f"Initial lock state: LockedHint={self.locked}, bl_power={bl}, "
            f"PowerSaveMode={psm}, power_key_tracking={self.power_key_available}"
        )
        if self.locked:
            self._schedule_arm(STARTUP_LOCK_DELAY_MS, "startup while locked")

    def on_power_key_event(self, pressed: bool) -> None:
        now = self.scheduler.now()
        if pressed:
            self.power_key_down = True
            return
        self.power_key_down = False
        self.last_power_release_mono = now
        if self.locked and self._waiting_power_release:
            self._waiting_power_release = False
            self._cancel_arm_timer()
            self._schedule_arm(POWER_RELEASE_COOLDOWN_MS, "power key released")

    def on_power_save_mode_changed(self, mode: int) -> None:
        prev = self.last_power_save_mode
        self.last_power_save_mode = mode

        if mode == 0:
            self._cancel_screen_off_refresh_timer()
            return

        if (
            prev == 0
            and mode != 0
            and self.locked
            and not self.unlock_in_progress
            and self.identifying
            and self.scheduler.now() >= self._post_identify_until
        ):
            self._cancel_screen_off_refresh_timer()

            def _do_screen_off_refresh() -> bool:
                self._screen_off_refresh_timer = None
                if (
                    not self.locked
                    or self.unlock_in_progress
                    or not self.identifying
                    or self.backend.screen_is_on()
                    or self.scheduler.now() < self._post_identify_until
                ):
                    return False
                self.logger.info(
                    "Display blanked while locked; refreshing Identify for screen-off FDT"
                )
                self.backend.abort_identify()
                self.identifying = False
                self._schedule_arm(SCREEN_OFF_REARM_MS, "screen-off refresh")
                return False

            self._screen_off_refresh_timer = self.scheduler.add_ms(
                SCREEN_OFF_REFRESH_DELAY_MS, _do_screen_off_refresh
            )

    def _schedule_arm_on_lock(self) -> None:
        if not self.power_key_available:
            self._schedule_arm(FALLBACK_LOCK_COOLDOWN_MS, "session locked (fallback)")
            return

        if self.power_key_down:
            self._waiting_power_release = True
            self._schedule_arm(POWER_HOLD_MAX_WAIT_MS, "power hold safety")
            return

        now = self.scheduler.now()
        if (
            self.last_power_release_mono is not None
            and (now - self.last_power_release_mono) < RECENT_POWER_WINDOW_S
        ):
            rem_ms = int(
                (self.last_power_release_mono + POWER_RELEASE_COOLDOWN_MS / 1000.0 - now)
                * 1000.0
            )
            delay_ms = max(MIN_LOCK_COOLDOWN_MS, rem_ms)
            self._schedule_arm(delay_ms, "session locked (post-power-release)")
            return

        self._schedule_arm(IDLE_LOCK_COOLDOWN_MS, "session locked (idle)")

    def on_locked_hint_changed(self, value: bool) -> None:
        new_locked = bool(value)
        if new_locked == self.locked:
            return
        self.locked = new_locked
        bl = self.backend.read_bl_power()
        psm = self.backend.get_power_save_mode()
        self.last_power_save_mode = psm
        self.logger.info(
            f"LockedHint -> {self.locked} (bl_power={bl}, PowerSaveMode={psm}, "
            f"unlock_in_progress={self.unlock_in_progress}, power_down={self.power_key_down})"
        )
        if self.locked:
            self._last_locked_mono = self.scheduler.now()
            self._cancel_wake_timer()
            self._cancel_screen_off_refresh_timer()
            self.unlock_in_progress = False
            self._post_identify_until = 0.0
            self._waiting_power_release = False
            self._cancel_arm_timer()
            self._schedule_arm_on_lock()
        else:
            if not self.unlock_in_progress:
                self._post_identify_until = 0.0
            self._stop_identify("session unlocked")

    def on_session_changed(self, locked_hint: bool) -> None:
        self.on_locked_hint_changed(locked_hint)

    def on_identified(self, finger: str) -> None:
        bl = self.backend.read_bl_power()
        psm = self.backend.get_power_save_mode()
        self.logger.info(
            f"Identified finger: {finger} (LockedHint={self.locked}, "
            f"bl_power={bl}, PowerSaveMode={psm})"
        )
        self._cancel_arm_timer()
        self._cancel_wake_timer()
        self._cancel_screen_off_refresh_timer()
        self._waiting_power_release = False
        self.identifying = False
        self._reset_retries()
        self.unlock_in_progress = True
        self._post_identify_until = self.scheduler.now() + POST_IDENTIFY_GRACE_S

        # Immediate tactile confirmation
        self.backend.trigger_feedback("button-released")

        # If screen is already on (bl_power == 0), still emit KEY_WAKEUP so
        # ext_idle_notifier_v1 / gsd-power reset idle, settle briefly, then unlock.
        if self.backend.screen_is_on():
            self.backend.emit_wakeup_key()

            def _screen_on_unlock() -> bool:
                self._wake_timer = None
                if self.unlock_in_progress:
                    self._finish_unlock("screen already on")
                return False

            self._wake_timer = self.scheduler.add_ms(
                SCREEN_ON_IDLE_SETTLE_MS, _screen_on_unlock
            )
            return

        # Screen is off: ensure hwcomposer2 had at least MIN_OFF_BEFORE_WAKE_MS since lock,
        # then wake natively via Wayland KEY_WAKEUP (resets idle timer too!), wait for
        # bl_power==0 + settle, THEN UnlockSession. Never call PowerSaveMode=1.
        def _begin_wake() -> None:
            self._wake_started_mono = self.scheduler.now()
            self._wake_fallback_done = False
            cur_bl = self.backend.read_bl_power()
            cur_psm = self.backend.get_power_save_mode()
            self.logger.info(
                f"Screen is off (bl_power={cur_bl}, PowerSaveMode={cur_psm}); "
                "emitting KEY_WAKEUP before UnlockSession"
            )
            vk_ok = self.backend.emit_wakeup_key()
            if not vk_ok:
                self.logger.warning(
                    "KEY_WAKEUP unavailable; falling back to PowerSaveMode=0"
                )
                self.backend.set_power_save_mode(0)
            self._schedule_wake_poll()

        now = self.scheduler.now()
        if self._last_locked_mono is not None:
            since_lock_ms = (now - self._last_locked_mono) * 1000.0
            if since_lock_ms < MIN_OFF_BEFORE_WAKE_MS:
                delay_ms = max(1, int(MIN_OFF_BEFORE_WAKE_MS - since_lock_ms))
                self.logger.info(
                    f"Delaying wake by {delay_ms}ms (only {since_lock_ms:.0f}ms since lock)"
                )

                def _delayed_wake() -> bool:
                    self._wake_timer = None
                    if not self.unlock_in_progress:
                        return False
                    if self.backend.screen_is_on():
                        self.backend.emit_wakeup_key()

                        def _screen_on_unlock() -> bool:
                            self._wake_timer = None
                            if self.unlock_in_progress:
                                self._finish_unlock("screen came on during wake guard")
                            return False

                        self._wake_timer = self.scheduler.add_ms(
                            SCREEN_ON_IDLE_SETTLE_MS, _screen_on_unlock
                        )
                        return False
                    _begin_wake()
                    return False

                self._wake_timer = self.scheduler.add_ms(delay_ms, _delayed_wake)
                return

        _begin_wake()

    def on_acquisition_info(self, info: str) -> None:
        bl = self.backend.read_bl_power()
        self.logger.info(f"AcquisitionInfo: {info} (locked={self.locked}, bl_power={bl})")

    def on_error_info(self, err: str) -> None:
        self.logger.info(f"ErrorInfo: {err}")
        if err == "FINGER_NOT_RECOGNIZED":
            if self.locked:
                self._trigger_mismatch_feedback(err)
            return
        if "LOCKOUT" in err:
            self.identifying = False
            self._cancel_screen_off_refresh_timer()
            if self.locked:
                self._trigger_mismatch_feedback(err)
            self._schedule_arm(LOCKOUT_BACKOFF_MS, f"lockout ({err})", is_lockout=True)
            return
        if err in ("ERROR_HW_UNAVAILABLE", "ERROR_UNABLE_TO_PROCESS"):
            self.identifying = False
            backoff = self._next_error_backoff_ms()
            self._schedule_arm(backoff, f"error ({err})")
            return
        if err in ("ERROR_TIMEOUT", "ERROR_CANCELED"):
            self.identifying = False
            if (
                self.locked
                and not self.unlock_in_progress
                and self.scheduler.now() >= self._post_identify_until
            ):
                self._schedule_arm(REARM_DELAY_MS, f"error ({err})")

    def on_aborted(self) -> None:
        self.logger.info("Signal: Aborted")
        self.identifying = False
        if (
            self.locked
            and not self.unlock_in_progress
            and self.scheduler.now() >= self._post_identify_until
        ):
            self._schedule_arm(REARM_DELAY_MS, "aborted")

    def on_failed(self) -> None:
        self.logger.info("Signal: Failed")
        self.identifying = False
        if (
            self.locked
            and not self.unlock_in_progress
            and self.scheduler.now() >= self._post_identify_until
        ):
            self._schedule_arm(REARM_DELAY_MS, "failed")

    def on_state_changed(self, state: str) -> None:
        self.fp_state = state
        self.logger.info(f"StateChanged: {state}")
        if state == "FPSTATE_IDENTIFYING":
            self.identifying = True
            self._reset_retries()
        elif state == "FPSTATE_IDLE":
            self.identifying = False
            if (
                self.locked
                and not self.unlock_in_progress
                and self._arm_timer is None
                and self.scheduler.now() >= self._post_identify_until
            ):
                self._schedule_arm(REARM_DELAY_MS, "state idle while locked")

    def on_fpd_owner_changed(self, has_owner: bool) -> None:
        if not has_owner:
            self.logger.warning("org.droidian.fingerprint disappeared")
            self.identifying = False
            self.fp_state = None
            return
        self.logger.info("org.droidian.fingerprint appeared")
        if self.locked and not self.unlock_in_progress:
            self._schedule_arm(REARM_DELAY_MS, "fpd restarted")

    def on_watchdog(self) -> bool:
        if not self.locked or self.unlock_in_progress:
            return True
        if self._arm_timer is not None:
            return True
        if self.scheduler.now() < self._post_identify_until:
            return True
        state = self.backend.get_fp_state()
        if state is not None:
            self.fp_state = state
        if self.fp_state == "FPSTATE_IDENTIFYING":
            self.identifying = True
            return True
        if self.fp_state in BUSY_FP_STATES:
            return True
        self.identifying = False
        self.logger.info(f"Watchdog: locked with fp_state={self.fp_state}; re-arming")
        self._schedule_arm(REARM_DELAY_MS, "watchdog")
        return True

    def shutdown(self) -> None:
        self._cancel_wake_timer()
        self._cancel_screen_off_refresh_timer()
        self.unlock_in_progress = False
        self._stop_identify("shutdown")


class GLibScheduler(Scheduler):
    def __init__(self, glib_mod: Any) -> None:
        self._glib = glib_mod

    def add_ms(self, delay_ms: int, callback: Callable[[], bool]) -> int:
        return int(self._glib.timeout_add(max(1, int(delay_ms)), callback))

    def remove(self, source_id: Any) -> None:
        if source_id:
            try:
                self._glib.source_remove(int(source_id))
            except Exception:
                pass


class DBusBackend(Backend):
    def __init__(self, gio: Any, glib: Any, logger: Logger) -> None:
        self._gio = gio
        self._glib = glib
        self.logger = logger

        self.sys_bus = gio.bus_get_sync(gio.BusType.SYSTEM, None)
        self.sess_bus = gio.bus_get_sync(gio.BusType.SESSION, None)

        self.session_id: str | None = None
        self.session_path: str | None = None
        self.uid = os.getuid()

        self.logind_mgr = gio.DBusProxy.new_sync(
            self.sys_bus,
            gio.DBusProxyFlags.NONE,
            None,
            LOGIND_BUS,
            LOGIND_MANAGER_PATH,
            LOGIND_MANAGER_IFACE,
            None,
        )
        self.fpd_proxy = gio.DBusProxy.new_sync(
            self.sys_bus,
            gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None,
            FPD_BUS,
            FPD_PATH,
            FPD_IFACE,
            None,
        )
        self.display_props_proxy = gio.DBusProxy.new_sync(
            self.sess_bus,
            gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None,
            DISPLAY_BUS,
            DISPLAY_PATH,
            DBUS_PROPS_IFACE,
            None,
        )
        self.feedback_proxy = gio.DBusProxy.new_sync(
            self.sess_bus,
            gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None,
            FEEDBACK_BUS,
            FEEDBACK_PATH,
            FEEDBACK_IFACE,
            None,
        )
        self.session_props_proxy: Any = None

    def resolve_session(self) -> bool:
        try:
            res = self.logind_mgr.call_sync(
                "ListSessions",
                None,
                self._gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            sessions = res.unpack()[0]
        except Exception as exc:
            self.logger.warning(f"ListSessions failed: {exc}")
            return False

        chosen = None
        fallback = None
        for sid, uid, _user, seat, path in sessions:
            if uid != self.uid:
                continue
            if seat == "seat0":
                chosen = (sid, path)
                break
            if fallback is None:
                try:
                    info = self.sys_bus.call_sync(
                        LOGIND_BUS,
                        path,
                        DBUS_PROPS_IFACE,
                        "Get",
                        self._glib.Variant("(ss)", (LOGIND_SESSION_IFACE, "Class")),
                        self._glib.VariantType("(v)"),
                        self._gio.DBusCallFlags.NONE,
                        2000,
                        None,
                    )
                    if info.unpack()[0] == "user":
                        fallback = (sid, path)
                except Exception:
                    pass

        pick = chosen or fallback
        if pick is None:
            return False

        sid, path = pick
        if sid == self.session_id and path == self.session_path:
            return True

        self.session_id = sid
        self.session_path = path
        self.session_props_proxy = self._gio.DBusProxy.new_sync(
            self.sys_bus,
            self._gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None,
            LOGIND_BUS,
            path,
            DBUS_PROPS_IFACE,
            None,
        )
        self.logger.info(f"Resolved logind session: {sid} ({path})")
        return True

    def get_locked_hint(self) -> bool | None:
        if self.session_props_proxy is None:
            return None
        try:
            res = self.session_props_proxy.call_sync(
                "Get",
                self._glib.Variant("(ss)", (LOGIND_SESSION_IFACE, "LockedHint")),
                self._gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return bool(res.unpack()[0])
        except Exception as exc:
            self.logger.warning(f"Failed reading LockedHint: {exc}")
            return None

    def get_fp_state(self) -> str | None:
        try:
            res = self.sys_bus.call_sync(
                FPD_BUS,
                FPD_PATH,
                FPD_IFACE,
                "GetState",
                None,
                self._glib.VariantType("(s)"),
                self._gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return str(res.unpack()[0])
        except Exception as exc:
            self.logger.warning(f"GetState failed: {exc}")
            return None

    def has_enrolled_fingers(self) -> bool:
        try:
            res = self.sys_bus.call_sync(
                FPD_BUS,
                FPD_PATH,
                FPD_IFACE,
                "GetAll",
                None,
                self._glib.VariantType("(as)"),
                self._gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return len(res.unpack()[0]) > 0
        except Exception as exc:
            self.logger.warning(f"GetAll failed: {exc}")
            return False

    def start_identify(self) -> tuple[bool, int | None]:
        try:
            res = self.sys_bus.call_sync(
                FPD_BUS,
                FPD_PATH,
                FPD_IFACE,
                "Identify",
                None,
                None,
                self._gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            unpacked = res.unpack() if res is not None else ()
            if unpacked:
                return True, int(unpacked[0])
            return True, 0
        except Exception as exc:
            self.logger.warning(f"Identify call failed: {exc}")
            return False, None

    def abort_identify(self) -> bool:
        try:
            self.sys_bus.call_sync(
                FPD_BUS,
                FPD_PATH,
                FPD_IFACE,
                "Abort",
                None,
                None,
                self._gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            return True
        except Exception as exc:
            self.logger.warning(f"Abort call failed: {exc}")
            return False

    def unlock_session(self) -> bool:
        if not self.session_id:
            self.logger.warning("Cannot unlock: no session_id")
            return False
        try:
            self.logind_mgr.call_sync(
                "UnlockSession",
                self._glib.Variant("(s)", (self.session_id,)),
                self._gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            self.logger.info(f"Unlocked session {self.session_id}")
            return True
        except Exception as exc:
            self.logger.error(f"UnlockSession failed: {exc}")
            return False

    def trigger_feedback(self, event: str) -> None:
        try:
            params = self._glib.Variant(
                "(ssa{sv}i)", (FEEDBACK_APP_ID, event, {}, -1)
            )
            self.feedback_proxy.call_sync(
                "TriggerFeedback",
                params,
                self._gio.DBusCallFlags.NONE,
                2000,
                None,
            )
        except Exception as exc:
            self.logger.warning(f"TriggerFeedback({event}) failed: {exc}")

    def read_bl_power(self) -> str | None:
        try:
            return BACKLIGHT_POWER_PATH.read_text(encoding="ascii").strip()
        except OSError:
            return None

    def screen_is_on(self) -> bool:
        bl = self.read_bl_power()
        if bl is None:
            return True
        return bl == "0"

    def get_power_save_mode(self) -> int | None:
        try:
            res = self.display_props_proxy.call_sync(
                "Get",
                self._glib.Variant("(ss)", (DISPLAY_IFACE, "PowerSaveMode")),
                self._gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return int(res.unpack()[0])
        except Exception as exc:
            self.logger.warning(f"Get PowerSaveMode failed: {exc}")
            return None

    def set_power_save_mode(self, mode: int) -> bool:
        try:
            self.display_props_proxy.call_sync(
                "Set",
                self._glib.Variant(
                    "(ssv)",
                    (DISPLAY_IFACE, "PowerSaveMode", self._glib.Variant("i", int(mode))),
                ),
                self._gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            self.logger.info(f"Set PowerSaveMode={mode}")
            return True
        except Exception as exc:
            self.logger.warning(f"Set PowerSaveMode={mode} failed: {exc}")
            return False

    def emit_wakeup_key(self) -> bool:
        return WaylandWakeupEmitter.emit_wakeup(self.logger)


def find_power_key_device() -> tuple[str | None, str | None]:
    by_name: dict[str, str] = {}
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            name = Path(name_path).read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        event_name = name_path.split("/")[4]
        by_name.setdefault(name, f"/dev/input/{event_name}")
    for target in POWER_DEVICE_NAMES:
        if target in by_name:
            return target, by_name[target]
    return None, None


def open_power_key_watch(
    glib: Any,
    controller: FingerprintUnlockController,
    logger: Logger,
) -> int | None:
    dev_name, dev_path = find_power_key_device()
    if not dev_path:
        logger.warning(
            f"Power key device not found ({POWER_DEVICE_NAMES}); "
            f"using fallback cooldown {FALLBACK_LOCK_COOLDOWN_MS}ms"
        )
        return None
    try:
        fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        logger.warning(
            f"Failed opening {dev_path} ({dev_name}): {exc}; "
            f"using fallback cooldown {FALLBACK_LOCK_COOLDOWN_MS}ms"
        )
        return None

    controller.power_key_available = True
    logger.info(f"Tracking KEY_POWER on {dev_path} ({dev_name})")

    def _on_input(source_fd: int, condition: int) -> bool:
        if condition & (glib.IOCondition.HUP | glib.IOCondition.ERR):
            logger.warning(f"Power key device {dev_path} closed/error; disabling tracking")
            controller.power_key_available = False
            controller.power_key_down = False
            try:
                os.close(source_fd)
            except OSError:
                pass
            return False
        try:
            data = os.read(source_fd, INPUT_EVENT_STRUCT.size * 64)
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                return True
            logger.warning(f"Read error on {dev_path}: {exc}; disabling tracking")
            controller.power_key_available = False
            controller.power_key_down = False
            try:
                os.close(source_fd)
            except OSError:
                pass
            return False

        if not data:
            logger.warning(f"EOF on {dev_path}; disabling tracking")
            controller.power_key_available = False
            controller.power_key_down = False
            try:
                os.close(source_fd)
            except OSError:
                pass
            return False

        for offset in range(0, len(data) - INPUT_EVENT_STRUCT.size + 1, INPUT_EVENT_STRUCT.size):
            _, _, typ, code, value = INPUT_EVENT_STRUCT.unpack_from(data, offset)
            if typ == EV_KEY and code == KEY_POWER:
                if value == 1:
                    controller.on_power_key_event(pressed=True)
                elif value == 0:
                    controller.on_power_key_event(pressed=False)
        return True

    glib.io_add_watch(
        fd,
        glib.IOCondition.IN | glib.IOCondition.HUP | glib.IOCondition.ERR,
        _on_input,
    )
    return fd


def run_daemon() -> int:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    log_path = Path.home() / ".cache" / "fpd-unlockd-screenoff.log"
    logger = Logger(log_path)
    logger.info(
        f"Starting fpd-unlockd-screenoff (pid={os.getpid()}, "
        f"power_rel_cd={POWER_RELEASE_COOLDOWN_MS}ms, min_cd={MIN_LOCK_COOLDOWN_MS}ms, "
        f"idle_cd={IDLE_LOCK_COOLDOWN_MS}ms, min_off_wake={MIN_OFF_BEFORE_WAKE_MS}ms, "
        f"rearm={REARM_DELAY_MS}ms, wake_poll={WAKE_POLL_MS}ms, "
        f"wake_settle={WAKE_SETTLE_MS}ms, wake_fallback={WAKE_FALLBACK_MS}ms)"
    )

    scheduler = GLibScheduler(GLib)
    backend = DBusBackend(Gio, GLib, logger)
    controller = FingerprintUnlockController(backend, scheduler, logger)

    power_fd = open_power_key_watch(GLib, controller, logger)

    session_sub_id = 0

    def _subscribe_session() -> None:
        nonlocal session_sub_id
        if session_sub_id:
            backend.sys_bus.signal_unsubscribe(session_sub_id)
            session_sub_id = 0
        if not backend.session_path:
            return

        def _on_session_props(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _signal: str,
            params: Any,
        ) -> None:
            iface_name, changed, _invalidated = params.unpack()
            if iface_name != LOGIND_SESSION_IFACE:
                return
            # Explicitly ignore IdleHint so screen-off never aborts Identify.
            if "LockedHint" in changed:
                controller.on_locked_hint_changed(bool(changed["LockedHint"]))

        session_sub_id = backend.sys_bus.signal_subscribe(
            LOGIND_BUS,
            DBUS_PROPS_IFACE,
            "PropertiesChanged",
            backend.session_path,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_session_props,
        )

    # Read-only watch on DisplayConfig.PowerSaveMode to refresh Identify on ON->OFF while locked
    def _on_display_props(
        _conn: Any,
        _sender: str,
        _path: str,
        _iface: str,
        _signal: str,
        params: Any,
    ) -> None:
        iface_name, changed, _invalidated = params.unpack()
        if iface_name != DISPLAY_IFACE:
            return
        if "PowerSaveMode" in changed:
            controller.on_power_save_mode_changed(int(changed["PowerSaveMode"]))

    backend.sess_bus.signal_subscribe(
        DISPLAY_BUS,
        DBUS_PROPS_IFACE,
        "PropertiesChanged",
        DISPLAY_PATH,
        None,
        Gio.DBusSignalFlags.NONE,
        _on_display_props,
    )

    def _on_fpd_signal(
        _conn: Any,
        _sender: str,
        _path: str,
        _iface: str,
        signal_name: str,
        params: Any,
    ) -> None:
        if signal_name == "Identified":
            controller.on_identified(str(params.unpack()[0]))
        elif signal_name == "AcquisitionInfo":
            controller.on_acquisition_info(str(params.unpack()[0]))
        elif signal_name == "ErrorInfo":
            controller.on_error_info(str(params.unpack()[0]))
        elif signal_name == "Aborted":
            controller.on_aborted()
        elif signal_name == "Failed":
            controller.on_failed()
        elif signal_name == "StateChanged":
            controller.on_state_changed(str(params.unpack()[0]))

    backend.sys_bus.signal_subscribe(
        FPD_BUS,
        FPD_IFACE,
        None,
        FPD_PATH,
        None,
        Gio.DBusSignalFlags.NONE,
        _on_fpd_signal,
    )

    def _on_fpd_owner(_proxy: Any, _pspec: Any) -> None:
        controller.on_fpd_owner_changed(backend.fpd_proxy.get_name_owner() is not None)

    backend.fpd_proxy.connect("notify::g-name-owner", _on_fpd_owner)

    def _on_logind_mgr_signal(
        _conn: Any,
        _sender: str,
        _path: str,
        _iface: str,
        signal_name: str,
        params: Any,
    ) -> None:
        sid, path = params.unpack()
        if signal_name == "SessionRemoved" and path == backend.session_path:
            logger.warning(f"Session {sid} removed; re-resolving")
            backend.session_id = None
            backend.session_path = None
            if backend.resolve_session():
                _subscribe_session()
                lh = backend.get_locked_hint()
                if lh is not None:
                    controller.on_session_changed(lh)
        elif signal_name == "SessionNew" and backend.session_id is None:
            if backend.resolve_session():
                _subscribe_session()
                lh = backend.get_locked_hint()
                if lh is not None:
                    controller.on_session_changed(lh)

    backend.sys_bus.signal_subscribe(
        LOGIND_BUS,
        LOGIND_MANAGER_IFACE,
        None,
        LOGIND_MANAGER_PATH,
        None,
        Gio.DBusSignalFlags.NONE,
        _on_logind_mgr_signal,
    )

    initialized = False

    def _try_init_session() -> bool:
        nonlocal initialized
        if not backend.resolve_session():
            logger.info(f"Session not ready yet; retrying in {SESSION_RETRY_MS}ms")
            return True
        _subscribe_session()
        lh = backend.get_locked_hint()
        fp_state = backend.get_fp_state()
        has_fingers = backend.has_enrolled_fingers()
        bl = backend.read_bl_power()
        psm = backend.get_power_save_mode()
        logger.info(
            f"Connected: session={backend.session_id}, fp_state={fp_state}, "
            f"has_fingers={has_fingers}, LockedHint={lh}, bl_power={bl}, "
            f"PowerSaveMode={psm}, power_key_tracking={controller.power_key_available}"
        )
        controller.fp_state = fp_state
        controller.apply_initial_lock_state(bool(lh))
        initialized = True
        return False

    if _try_init_session():
        GLib.timeout_add(SESSION_RETRY_MS, _try_init_session)

    def _watchdog() -> bool:
        if not initialized:
            return True
        return controller.on_watchdog()

    GLib.timeout_add_seconds(WATCHDOG_INTERVAL_S, _watchdog)

    loop = GLib.MainLoop()

    def _on_signal(signum: int) -> bool:
        logger.info(f"Received signal {signum}, shutting down")
        controller.shutdown()
        if power_fd is not None:
            try:
                os.close(power_fd)
            except OSError:
                pass
        loop.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal, signal.SIGTERM)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal, signal.SIGINT)

    loop.run()
    return 0


def run_self_test() -> int:
    """Deterministic unit tests for FingerprintUnlockController."""

    class FakeScheduler(Scheduler):
        def __init__(self) -> None:
            self.time_s = 100.0
            self.next_id = 1
            self.tasks: dict[int, tuple[float, Callable[[], bool]]] = {}

        def now(self) -> float:
            return self.time_s

        def add_ms(self, delay_ms: int, callback: Callable[[], bool]) -> int:
            tid = self.next_id
            self.next_id += 1
            self.tasks[tid] = (self.time_s + delay_ms / 1000.0, callback)
            return tid

        def remove(self, source_id: Any) -> None:
            self.tasks.pop(source_id, None)

        def advance_ms(self, delta_ms: int) -> None:
            target = self.time_s + delta_ms / 1000.0
            while True:
                due = [(t, tid) for tid, (t, _) in self.tasks.items() if t <= target + 1e-9]
                if not due:
                    break
                due.sort()
                t, tid = due[0]
                self.time_s = t
                _, cb = self.tasks.pop(tid)
                cb()
            self.time_s = target

    class FakeBackend(Backend):
        def __init__(self) -> None:
            self.fp_state = "FPSTATE_IDLE"
            self.enrolled = True
            self.bl_power: str | None = "4"
            self.psm = 3
            self.events: list[tuple[str, Any]] = []
            self.power_modes: list[int] = []
            self.wakeup_key_calls = 0
            self.identify_calls = 0
            self.abort_calls = 0
            self.unlock_calls = 0
            self.feedbacks: list[str] = []
            self.identify_rc = 0
            self.wake_delay_ms: int | None = None
            self.ignore_wakeup_key = False
            self._pending_wake_at: float | None = None
            self._sched: FakeScheduler | None = None

        def _maybe_finish_wake(self) -> None:
            if (
                self._pending_wake_at is not None
                and self._sched is not None
                and self._sched.now() >= self._pending_wake_at - 1e-9
            ):
                self._pending_wake_at = None
                self.bl_power = "0"
                self.psm = 0

        def get_fp_state(self) -> str | None:
            return self.fp_state

        def has_enrolled_fingers(self) -> bool:
            return self.enrolled

        def start_identify(self) -> tuple[bool, int | None]:
            self.identify_calls += 1
            if self.identify_rc == 0:
                self.fp_state = "FPSTATE_IDENTIFYING"
            return True, self.identify_rc

        def abort_identify(self) -> bool:
            self.abort_calls += 1
            self.fp_state = "FPSTATE_IDLE"
            return True

        def unlock_session(self) -> bool:
            self.unlock_calls += 1
            self.events.append(("unlock", self.bl_power))
            return True

        def trigger_feedback(self, event: str) -> None:
            self.feedbacks.append(event)
            self.events.append(("feedback", event))

        def read_bl_power(self) -> str | None:
            self._maybe_finish_wake()
            return self.bl_power

        def screen_is_on(self) -> bool:
            bl = self.read_bl_power()
            if bl is None:
                return True
            return bl == "0"

        def get_power_save_mode(self) -> int | None:
            return self.psm

        def set_power_save_mode(self, mode: int) -> bool:
            self.psm = mode
            self.power_modes.append(mode)
            self.events.append(("psm", mode))
            if mode == 0:
                if self.wake_delay_ms is not None and self._sched is not None:
                    self._pending_wake_at = self._sched.now() + self.wake_delay_ms / 1000.0
                else:
                    self.bl_power = "0"
            elif mode == 1:
                self._pending_wake_at = None
                self.bl_power = "4"
            return True

        def emit_wakeup_key(self) -> bool:
            self.wakeup_key_calls += 1
            self.events.append(("wakeup_key", self.bl_power))
            if self.bl_power != "0" and not self.ignore_wakeup_key:
                if self.wake_delay_ms is not None and self._sched is not None:
                    self._pending_wake_at = self._sched.now() + self.wake_delay_ms / 1000.0
                else:
                    self.bl_power = "0"
                    self.psm = 0
            return True

    def make(
        *, power_key_available: bool = False
    ) -> tuple[FakeBackend, FakeScheduler, FingerprintUnlockController]:
        b = FakeBackend()
        s = FakeScheduler()
        b._sched = s
        c = FingerprintUnlockController(
            b, s, Logger(None), power_key_available=power_key_available
        )
        return b, s, c

    # 1. Fallback lock cooldown (450ms) when power key tracking unavailable
    b, s, c = make(power_key_available=False)
    c.apply_initial_lock_state(False)
    c.on_locked_hint_changed(True)
    assert b.identify_calls == 0
    s.advance_ms(FALLBACK_LOCK_COOLDOWN_MS - 1)
    assert b.identify_calls == 0
    s.advance_ms(1)
    assert b.identify_calls == 1

    # 2. Aborted + StateChanged(FPSTATE_IDLE) re-arms in 40ms (30s fpd timeout)
    b.fp_state = "FPSTATE_IDLE"
    c.on_aborted()
    c.on_state_changed("FPSTATE_IDLE")
    assert b.identify_calls == 1
    s.advance_ms(REARM_DELAY_MS - 1)
    assert b.identify_calls == 1
    s.advance_ms(1)
    assert b.identify_calls == 2

    # 3. Screen-off Identified: Wayland KEY_WAKEUP FIRST -> wait bl_power==0 -> settle -> UnlockSession
    #    ZERO PowerSaveMode writes!
    b.bl_power = "4"
    b.psm = 3
    b.wake_delay_ms = 120
    c.on_identified("main_1")
    assert b.wakeup_key_calls == 1
    assert b.power_modes == []
    assert b.unlock_calls == 0
    b.fp_state = "FPSTATE_IDLE"
    c.on_state_changed("FPSTATE_IDLE")
    s.advance_ms(120)
    assert b.bl_power == "0"
    assert b.unlock_calls == 0
    s.advance_ms(WAKE_SETTLE_MS + WAKE_POLL_MS)
    assert b.unlock_calls == 1
    assert b.power_modes == []
    assert b.events == [("feedback", "button-released"), ("wakeup_key", "4"), ("unlock", "0")]
    assert b.identify_calls == 2
    s.advance_ms(1500)
    assert b.power_modes == []
    c.on_locked_hint_changed(False)
    assert b.abort_calls == 0

    # 4. If KEY_WAKEUP doesn't wake display within WAKE_FALLBACK_MS (400ms),
    #    fallback emits KEY_WAKEUP + PowerSaveMode=0 ONCE (NEVER PowerSaveMode=1!)
    b, s, c = make()
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    b.bl_power = "4"
    b.psm = 0
    b.ignore_wakeup_key = True
    b.wake_delay_ms = 80
    c.on_identified("main_2")
    assert b.wakeup_key_calls == 1
    assert b.power_modes == []
    s.advance_ms(WAKE_FALLBACK_MS - WAKE_POLL_MS)
    assert b.power_modes == []
    s.advance_ms(WAKE_POLL_MS)
    assert b.wakeup_key_calls == 2
    assert b.power_modes == [0], f"Expected [0], got {b.power_modes}"
    assert b.unlock_calls == 0
    s.advance_ms(80 + WAKE_SETTLE_MS + WAKE_POLL_MS)
    assert b.unlock_calls == 1
    assert b.bl_power == "0"
    assert b.power_modes == [0], "Must NEVER call PowerSaveMode=1"

    # 5. Screen-on Identified still emits KEY_WAKEUP to reset idle, settles 40ms, then unlocks
    b, s, c = make()
    c.apply_initial_lock_state(True)
    b.bl_power = "0"
    b.psm = 0
    c.on_identified("main_1")
    assert b.wakeup_key_calls == 1
    assert b.power_modes == []
    assert b.unlock_calls == 0
    s.advance_ms(SCREEN_ON_IDLE_SETTLE_MS - 1)
    assert b.unlock_calls == 0
    s.advance_ms(1)
    assert b.unlock_calls == 1
    assert b.power_modes == []
    assert b.feedbacks == ["button-released"]

    # 6. FINGER_NOT_RECOGNIZED -> bell-terminal, no wake, no unlock
    b, s, c = make()
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    b.bl_power = "4"
    c.on_error_info("FINGER_NOT_RECOGNIZED")
    assert b.feedbacks == ["bell-terminal"]
    assert b.power_modes == []
    assert b.unlock_calls == 0

    # 7. ERROR_LOCKOUT holds 30s backoff across Aborted/FPSTATE_IDLE
    b, s, c = make()
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    assert b.identify_calls == 1
    b.fp_state = "FPSTATE_IDLE"
    c.on_error_info("ERROR_LOCKOUT")
    c.on_aborted()
    c.on_state_changed("FPSTATE_IDLE")
    s.advance_ms(LOCKOUT_BACKOFF_MS - 1)
    assert b.identify_calls == 1
    s.advance_ms(1)
    assert b.identify_calls == 2

    # 8. Unlock while identifying cancels timers and calls Abort
    b, s, c = make()
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    assert b.identify_calls == 1
    assert b.fp_state == "FPSTATE_IDENTIFYING"
    c.on_locked_hint_changed(False)
    assert b.abort_calls == 1
    assert b.fp_state == "FPSTATE_IDLE"

    # 9. Active enrolling is never interrupted or aborted
    b, s, c = make()
    b.fp_state = "FPSTATE_ENROLLING"
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    assert b.identify_calls == 0
    assert b.abort_calls == 0
    c.on_watchdog()
    assert b.identify_calls == 0
    c.on_locked_hint_changed(False)
    assert b.abort_calls == 0

    # 10. Wake timeout still calls UnlockSession so user is never stuck;
    #     NEVER calls PowerSaveMode=1!
    b, s, c = make()
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    b.bl_power = "4"
    b.psm = 3
    b.ignore_wakeup_key = True
    b.wake_delay_ms = 5000
    c.on_identified("main_1")
    s.advance_ms(WAKE_TIMEOUT_MS + WAKE_POLL_MS)
    assert b.unlock_calls == 1
    assert b.wakeup_key_calls == 2
    assert b.power_modes == [0], f"Expected single fallback [0], got {b.power_modes}"
    assert not c.unlock_in_progress

    # 11. Power key held during lock waits until release + POWER_RELEASE_COOLDOWN_MS
    b, s, c = make(power_key_available=True)
    c.apply_initial_lock_state(False)
    c.on_power_key_event(pressed=True)
    c.on_locked_hint_changed(True)
    s.advance_ms(600)
    assert b.identify_calls == 0, "Must wait while KEY_POWER is still held"
    c.on_power_key_event(pressed=False)
    s.advance_ms(POWER_RELEASE_COOLDOWN_MS - 1)
    assert b.identify_calls == 0
    s.advance_ms(1)
    assert b.identify_calls == 1

    # 12. Power key released 150ms before LockedHint -> arms in MIN_LOCK_COOLDOWN_MS (600ms)
    b, s, c = make(power_key_available=True)
    c.apply_initial_lock_state(False)
    c.on_power_key_event(pressed=True)
    s.advance_ms(50)
    c.on_power_key_event(pressed=False)
    s.advance_ms(150)
    c.on_locked_hint_changed(True)
    s.advance_ms(MIN_LOCK_COOLDOWN_MS - 1)
    assert b.identify_calls == 0
    s.advance_ms(1)
    assert b.identify_calls == 1

    # 13. Idle lock (no recent power key) arms in IDLE_LOCK_COOLDOWN_MS (300ms)
    b, s, c = make(power_key_available=True)
    c.apply_initial_lock_state(False)
    c.on_locked_hint_changed(True)
    s.advance_ms(IDLE_LOCK_COOLDOWN_MS - 1)
    assert b.identify_calls == 0
    s.advance_ms(1)
    assert b.identify_calls == 1

    # 14. Transient rc=3 retries in 150 -> 300 -> 600ms (not 3000ms)
    b, s, c = make()
    b.identify_rc = 3
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    assert b.identify_calls == 1
    s.advance_ms(149)
    assert b.identify_calls == 1
    s.advance_ms(1)
    assert b.identify_calls == 2
    s.advance_ms(299)
    assert b.identify_calls == 2
    s.advance_ms(1)
    assert b.identify_calls == 3
    s.advance_ms(599)
    assert b.identify_calls == 3
    s.advance_ms(1)
    assert b.identify_calls == 4
    s.advance_ms(2999)
    assert b.identify_calls == 4
    s.advance_ms(1)
    assert b.identify_calls == 5

    # 15. PowerSaveMode 0 -> 3 while locked & identifying refreshes Identify after 300ms + 60ms
    b, s, c = make()
    b.psm = 0
    b.bl_power = "0"
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    assert b.identify_calls == 1
    assert c.identifying
    b.psm = 3
    b.bl_power = "4"
    c.on_power_save_mode_changed(3)
    s.advance_ms(SCREEN_OFF_REFRESH_DELAY_MS - 1)
    assert b.abort_calls == 0
    s.advance_ms(1)
    assert b.abort_calls == 1
    s.advance_ms(SCREEN_OFF_REARM_MS)
    assert b.identify_calls == 2
    b.psm = 0
    b.bl_power = "0"
    c.on_power_save_mode_changed(0)
    b.psm = 3
    b.bl_power = "4"
    c.on_power_save_mode_changed(3)
    s.advance_ms(100)
    b.psm = 0
    b.bl_power = "0"
    c.on_power_save_mode_changed(0)
    s.advance_ms(SCREEN_OFF_REFRESH_DELAY_MS)
    assert b.abort_calls == 1, "Refresh must be cancelled if screen wakes back up"

    # 16. AcquisitionInfo(FPACQUIRED_UNRECOGNIZED) logs ONLY (no buzz);
    #     ErrorInfo(FINGER_NOT_RECOGNIZED) buzzes while locked, NOT when unlocked
    b, s, c = make()
    c.apply_initial_lock_state(True)
    s.advance_ms(STARTUP_LOCK_DELAY_MS)
    b.bl_power = "4"
    c.on_acquisition_info("FPACQUIRED_PARTIAL")
    c.on_acquisition_info("FPACQUIRED_UNRECOGNIZED")
    assert b.feedbacks == [], "Must NOT buzz on FPACQUIRED_UNRECOGNIZED"
    c.on_error_info("FINGER_NOT_RECOGNIZED")
    assert b.feedbacks == ["bell-terminal"]
    c.on_error_info("FINGER_NOT_RECOGNIZED")
    assert b.feedbacks == ["bell-terminal"], "Must rate-limit mismatch feedback"
    assert b.power_modes == []
    s.advance_ms(1100)
    c.on_locked_hint_changed(False)
    c.on_error_info("FINGER_NOT_RECOGNIZED")
    assert b.feedbacks == ["bell-terminal"], "Must NOT buzz when unlocked"

    # 17. MIN_OFF_BEFORE_WAKE_MS delays KEY_WAKEUP when Identified < 800ms after lock
    b, s, c = make(power_key_available=True)
    c.apply_initial_lock_state(False)
    c.on_locked_hint_changed(True)
    s.advance_ms(IDLE_LOCK_COOLDOWN_MS)
    assert b.identify_calls == 1
    b.bl_power = "4"
    b.psm = 3
    b.wake_delay_ms = 120
    c.on_identified("main_1")
    # Only 300ms since lock -> must wait remaining 500ms before emitting KEY_WAKEUP
    assert b.wakeup_key_calls == 0
    assert b.power_modes == []
    s.advance_ms(MIN_OFF_BEFORE_WAKE_MS - IDLE_LOCK_COOLDOWN_MS - 1)
    assert b.wakeup_key_calls == 0
    s.advance_ms(1)
    assert b.wakeup_key_calls == 1
    assert b.power_modes == []
    s.advance_ms(120 + WAKE_SETTLE_MS + WAKE_POLL_MS)
    assert b.unlock_calls == 1

    print("SELF-TEST OK (17/17 scenarios passed)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Screen-off fingerprint unlock daemon")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run controller unit tests and exit",
    )
    parser.add_argument(
        "--test-wakeup",
        action="store_true",
        help="Emit a single Wayland virtual KEY_WAKEUP (143) and exit",
    )
    args = parser.parse_args()
    if args.self_test:
        return run_self_test()
    if args.test_wakeup:
        ok = WaylandWakeupEmitter.emit_wakeup(Logger(None))
        return 0 if ok else 1
    return run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
