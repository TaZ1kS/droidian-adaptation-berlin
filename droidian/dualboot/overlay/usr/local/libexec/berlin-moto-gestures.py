#!/usr/bin/python3
"""Motorola Edge 20 (berlin) ADSP Moto Gestures daemon.

Subscribes directly to Motorola's native Qualcomm SSC (ADSP) gesture sensors
over AF_QIPCRTR / QMI SNS_CLIENT_SVC (svc=400) as a non-root user daemon:
  - mot_chopchop (Chop-Chop): double haptic pulse + toggle rear flashlight
  - mot_camgest  (Double Twist): double haptic pulse + wake display + open camera
  - mot_ltv      (Lift to View): silently wake display when screen is off
"""

from __future__ import annotations

import fcntl
import glob
import os
import re
import selectors
import signal
import socket
import struct
import subprocess
import sys
import time
from typing import Callable, Optional

# AF_QIPCRTR / QMI SSC constants
AF_QIPCRTR = 42
QRTR_NODE_BCAST = 1
QRTR_PORT_CTRL = 0xFFFFFFFE
QRTR_TYPE_NEW_LOOKUP = 10

SNS_CLIENT_SVC = 400
QMI_CTL_REQ = 0x00
QMI_CTL_RESP = 0x02
QMI_CTL_IND = 0x04

QMI_SNS_CLIENT_REQ = 0x0020
QMI_SNS_CLIENT_RESP = 0x0020
QMI_SNS_CLIENT_IND = 0x0021

SNS_SUID_LOW = 0xABABABABABABABAB
SNS_SUID_HIGH = 0xABABABABABABABAB
SNS_MSG_SUID_REQ = 512
SNS_MSG_SUID_EVENT = 768
SNS_MSG_ON_CHANGE_CONFIG = 514
SNS_MSG_GESTURE_EVENT = 0x304  # 772 for mot_chopchop, mot_camgest, mot_ltv
SNS_MSG_ERROR_EVENT = 1024

SNS_PROC_APSS = 1
SNS_CLIENT_DELIVERY_WAKEUP = 0

SENSOR_CHOPCHOP = "mot_chopchop"
SENSOR_CAMGEST = "mot_camgest"
SENSOR_LTV = "mot_ltv"
TARGET_SENSORS = (SENSOR_CHOPCHOP, SENSOR_CAMGEST, SENSOR_LTV)

# mot_ltv_trig_type values (verified from libsnsapi.so)
LTV_TRIG_NONE = 0
LTV_TRIG_LIFTED = 1
LTV_TRIG_RECALL = 2

# Cooldowns (seconds)
COOLDOWN_BY_SENSOR = {
    SENSOR_CHOPCHOP: 1.0,
    SENSOR_CAMGEST: 1.5,
    SENSOR_LTV: 1.5,
}

# Reconnect backoff
RECONNECT_DELAY = 2.0
LOOKUP_RETRY_MIN = 2.0
LOOKUP_RETRY_MAX = 10.0

# Haptics (berlin-haptics-ff uinput force-feedback device)
HAPTICS_DEVICE_NAME = "berlin-haptics-ff"
EV_FF = 0x15
FF_RUMBLE = 0x50
EVIOCSFF = 0x40304580  # _IOW('E', 0x80, struct ff_effect[48])
INPUT_EVENT_STRUCT = struct.Struct("@llHHi")
# LP64 ff_effect (48 bytes):
# type(2), id(2), direction(2), trigger(4), replay.length(2), replay.delay(2),
# 2-byte pad (offset 14..15), u.rumble(4), 28-byte pad (offset 20..47)
FF_EFFECT_STRUCT = struct.Struct("=HhHHHHH2xHH28x")

HAPTICS_CHOPCHOP = [(45, 75), (45, 0)]
HAPTICS_CAMGEST = [(55, 85), (55, 0)]

# System utilities & paths
BACKLIGHT_POWER_PATH = "/sys/class/backlight/panel0-backlight/bl_power"
BUSCTL = "/usr/bin/busctl"
GIO = "/usr/bin/gio"
PGREP = "/usr/bin/pgrep"
SYSTEMD_RUN = "/usr/bin/systemd-run"
CAMERA_LOG_PATH = "/tmp/berlin-assistant-camera.log"

# PM8350C rear torch LEDs (verified from /proc/device-tree/soc/qcom,camera-flash@0)
TORCH_LEDS = ("led:torch_0", "led:torch_1")
TORCH_SWITCH = "led:switch_2"
TORCH_BRIGHTNESS = 125  # per LED out of 500 mA max

LOGIN1_DEST = "org.freedesktop.login1"
LOGIN1_USER_PATH = "/org/freedesktop/login1/user/self"
LOGIN1_USER_IFACE = "org.freedesktop.login1.User"
LOGIN1_SESSION_IFACE = "org.freedesktop.login1.Session"
LOGIN1_AUTO_SESSION_PATH = "/org/freedesktop/login1/session/auto"

DISPLAY_DEST = "org.gnome.Mutter.DisplayConfig"
DISPLAY_PATH = "/org/gnome/Mutter/DisplayConfig"
DISPLAY_IFACE = "org.gnome.Mutter.DisplayConfig"

CAMERA_DESKTOP = "/usr/share/applications/droidian-camera.desktop"
CAMERA_BIN = "/usr/bin/droidian-camera"

running = True


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} berlin-moto-gestures: {msg}", flush=True)


def handle_signal(signum: int, _frame: object) -> None:
    global running
    log(f"received signal {signum}, shutting down")
    running = False


def sleep_interruptible(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while running:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.2, remaining))


# --- Minimal Protobuf / QMI helpers ---


def _vi(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _rvi(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("truncated varint")


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _vi((field << 3) | 2) + _vi(len(data)) + data


def _pb_varint(field: int, val: int) -> bytes:
    return _vi((field << 3) | 0) + _vi(val)


def _pb_fixed64(field: int, val: int) -> bytes:
    return _vi((field << 3) | 1) + struct.pack("<Q", val & 0xFFFFFFFFFFFFFFFF)


def _pb_fixed32(field: int, val: int) -> bytes:
    return _vi((field << 3) | 5) + struct.pack("<I", val & 0xFFFFFFFF)


def _encode_suid(lo: int, hi: int) -> bytes:
    return _pb_fixed64(1, lo) + _pb_fixed64(2, hi)


def _parse_pb(buf: bytes) -> list[tuple[int, int, object]]:
    pos = 0
    out: list[tuple[int, int, object]] = []
    n = len(buf)
    while pos < n:
        try:
            tag, pos = _rvi(buf, pos)
        except ValueError:
            break
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            try:
                v, pos = _rvi(buf, pos)
            except ValueError:
                break
        elif wt == 1:
            if pos + 8 > n:
                break
            v = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
        elif wt == 2:
            try:
                length, pos = _rvi(buf, pos)
            except ValueError:
                break
            if pos + length > n:
                break
            v = buf[pos : pos + length]
            pos += length
        elif wt == 5:
            if pos + 4 > n:
                break
            v = buf[pos : pos + 4]
            pos += 4
        else:
            break
        out.append((fn, wt, v))
    return out


def _parse_tlvs(data: bytes) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    pos = 7
    n = len(data)
    while pos + 3 <= n:
        t, l = struct.unpack_from("<BH", data, pos)
        if pos + 3 + l > n:
            break
        out[t] = data[pos + 3 : pos + 3 + l]
        pos += 3 + l
    return out


def parse_qmi_ind_events(raw: bytes) -> list[tuple[int, bytes]]:
    """Extract (event_msg_id, event_payload) pairs from a raw QMI_SNS_CLIENT_IND packet."""
    if len(raw) < 7:
        return []
    ctl, _tx, mid, _plen = struct.unpack_from("<BHHH", raw, 0)
    if ctl != QMI_CTL_IND or mid != QMI_SNS_CLIENT_IND:
        return []
    tlvs = _parse_tlvs(raw)
    if 0x02 not in tlvs or len(tlvs[0x02]) < 2:
        return []
    payload = tlvs[0x02][2:]
    events: list[tuple[int, bytes]] = []
    for fn, wt, val in _parse_pb(payload):
        if fn == 2 and wt == 2 and isinstance(val, (bytes, bytearray)):
            eid = 0
            ep = b""
            for efn, ewt, eval_ in _parse_pb(val):
                if efn == 1 and ewt == 5 and isinstance(eval_, (bytes, bytearray)):
                    eid = struct.unpack("<I", eval_)[0]
                elif efn == 3 and ewt == 2 and isinstance(eval_, (bytes, bytearray)):
                    ep = bytes(eval_)
            events.append((eid, ep))
    return events


def decode_ltv_event(payload: bytes) -> dict[str, int]:
    """Decode mot_ltv_event protobuf fields."""
    out = {"trig_type": 0, "conf": 0, "landing_del_ms": 0}
    for fn, wt, val in _parse_pb(payload):
        if wt != 0 or not isinstance(val, int):
            continue
        if fn == 1:
            out["trig_type"] = val
        elif fn == 2:
            out["conf"] = val
        elif fn == 3:
            out["landing_del_ms"] = val
    return out


def find_qmi_svc(svc_id: int) -> Optional[tuple[int, int]]:
    try:
        ns = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
    except OSError as e:
        log(f"failed to open AF_QIPCRTR lookup socket: {e}")
        return None
    try:
        ns.settimeout(1.0)
        pkt = struct.pack("<IIIII", QRTR_TYPE_NEW_LOOKUP, svc_id, 0, 0, 0)
        ns.sendto(pkt, (QRTR_NODE_BCAST, QRTR_PORT_CTRL))
        while True:
            try:
                data, _ = ns.recvfrom(4096)
            except socket.timeout:
                return None
            if len(data) < 20:
                continue
            _cmd, svc, _inst, node, port = struct.unpack_from("<IIIII", data, 0)
            if svc == 0:
                return None
            if svc == svc_id:
                return (node, port)
    except OSError as e:
        log(f"QRTR lookup error: {e}")
        return None
    finally:
        ns.close()


def send_sns_client_req(
    sock: socket.socket,
    addr: tuple[int, int],
    tx_id: int,
    suid: tuple[int, int],
    msg_id: int,
    payload: bytes = b"",
    delivery_type: int = SNS_CLIENT_DELIVERY_WAKEUP,
) -> None:
    suspend_cfg = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, delivery_type)
    req_pb = (
        _pb_bytes(1, _encode_suid(suid[0], suid[1]))
        + _pb_fixed32(2, msg_id)
        + _pb_bytes(3, suspend_cfg)
        + _pb_bytes(4, _pb_bytes(2, payload))
    )
    tlv = struct.pack("<BHH", 0x01, len(req_pb) + 2, len(req_pb)) + req_pb
    pkt = struct.pack("<BHHH", QMI_CTL_REQ, tx_id & 0xFFFF, QMI_SNS_CLIENT_REQ, len(tlv)) + tlv
    sock.sendto(pkt, addr)


# --- Device actions (haptics, flashlight, display wake, camera) ---


def find_input_device(target_name: str) -> Optional[str]:
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            with open(name_path, "r", encoding="utf-8", errors="ignore") as f:
                name = f.read().strip()
        except OSError:
            continue
        if name == target_name:
            event_name = name_path.split("/")[4]
            return f"/dev/input/{event_name}"
    return None


def vibrate_pattern(pulses_ms: list[tuple[int, int]]) -> bool:
    """Play a list of (duration_ms, gap_after_ms) pulses via berlin-haptics-ff."""
    if not pulses_ms:
        return True
    dev_path = find_input_device(HAPTICS_DEVICE_NAME)
    if not dev_path:
        log(f"haptics device {HAPTICS_DEVICE_NAME!r} not found")
        return False

    fd = -1
    try:
        fd = os.open(dev_path, os.O_RDWR)
        uploaded: dict[int, int] = {}
        for dur_ms, _gap_ms in pulses_ms:
            dur = min(5000, max(20, int(dur_ms)))
            if dur in uploaded:
                continue
            buf = bytearray(
                FF_EFFECT_STRUCT.pack(FF_RUMBLE, -1, 0, 0, 0, dur, 0, 0xFFFF, 0xFFFF)
            )
            fcntl.ioctl(fd, EVIOCSFF, buf, True)
            effect_id = struct.unpack_from("=h", buf, 2)[0]
            if effect_id < 0:
                raise OSError(f"invalid effect id {effect_id}")
            uploaded[dur] = effect_id

        for idx, (dur_ms, gap_ms) in enumerate(pulses_ms):
            dur = min(5000, max(20, int(dur_ms)))
            gap = max(0, int(gap_ms))
            effect_id = uploaded[dur]
            os.write(fd, INPUT_EVENT_STRUCT.pack(0, 0, EV_FF, effect_id, 1))
            # Keep fd open until the pulse finishes so closing doesn't cancel it
            if idx < len(pulses_ms) - 1 or gap > 0:
                time.sleep((dur + gap) / 1000.0)
            else:
                time.sleep(dur / 1000.0 + 0.03)
        return True
    except OSError as e:
        log(f"haptics error on {dev_path}: {e}")
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def get_logind_session_path() -> str:
    try:
        res = subprocess.run(
            [
                BUSCTL,
                "--system",
                "get-property",
                LOGIN1_DEST,
                LOGIN1_USER_PATH,
                LOGIN1_USER_IFACE,
                "Display",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"error querying logind Display session: {e}")
        return LOGIN1_AUTO_SESSION_PATH

    if res.returncode == 0:
        quoted = re.findall(r'"([^"]+)"', res.stdout)
        if len(quoted) >= 2 and quoted[1].startswith("/org/freedesktop/login1/session/"):
            return quoted[1]
        log(f"unexpected logind Display output: {res.stdout.strip()!r}")
    else:
        log(f"failed to query logind Display (rc={res.returncode}): {res.stderr.strip()}")

    return LOGIN1_AUTO_SESSION_PATH


def read_led_brightness(name: str) -> int:
    path = f"/sys/class/leds/{name}/brightness"
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def is_flashlight_on() -> bool:
    return read_led_brightness(TORCH_SWITCH) > 0 or any(
        read_led_brightness(led) > 0 for led in TORCH_LEDS
    )


def set_led_brightness(session_path: str, name: str, value: int) -> bool:
    try:
        res = subprocess.run(
            [
                BUSCTL,
                "--system",
                "call",
                LOGIN1_DEST,
                session_path,
                LOGIN1_SESSION_IFACE,
                "SetBrightness",
                "ssu",
                "leds",
                name,
                str(value),
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"error setting LED {name}={value}: {e}")
        return False

    if res.returncode != 0:
        log(f"failed to set LED {name}={value} (rc={res.returncode}): {res.stderr.strip()}")
        return False

    return True


def set_flashlight(on: bool) -> bool:
    session_path = get_logind_session_path()
    if on:
        steps = [(led, TORCH_BRIGHTNESS) for led in TORCH_LEDS] + [(TORCH_SWITCH, 1)]
    else:
        steps = [(TORCH_SWITCH, 0)] + [(led, 0) for led in TORCH_LEDS]

    ok = True
    for name, value in steps:
        if not set_led_brightness(session_path, name, value):
            ok = False
    return ok


def toggle_flashlight() -> None:
    currently_on = is_flashlight_on()
    target = not currently_on
    ok = set_flashlight(target)
    log(
        f"chopchop -> flashlight {'on' if currently_on else 'off'} -> "
        f"{'on' if target else 'off'} ({'ok' if ok else 'failed'})"
    )


def screen_is_on() -> bool:
    try:
        with open(BACKLIGHT_POWER_PATH, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip() == "0"
    except OSError:
        return True


def _set_power_save_mode(mode: int) -> bool:
    try:
        res = subprocess.run(
            [
                BUSCTL,
                "--user",
                "set-property",
                DISPLAY_DEST,
                DISPLAY_PATH,
                DISPLAY_IFACE,
                "PowerSaveMode",
                "i",
                str(mode),
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"error setting PowerSaveMode={mode}: {e}")
        return False

    if res.returncode != 0:
        log(f"failed to set PowerSaveMode={mode} (rc={res.returncode}): {res.stderr.strip()}")
        return False

    return True


def wake_display_if_off() -> None:
    if screen_is_on():
        return
    log("display is off, waking display")
    if _set_power_save_mode(0):
        time.sleep(0.25)
        if not screen_is_on():
            if _set_power_save_mode(1):
                time.sleep(0.15)
                _set_power_save_mode(0)


def ensure_no_hung_camera_and_check_running() -> bool:
    try:
        res = subprocess.run(
            [PGREP, "-x", "droidian-camera"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    if res.returncode != 0:
        return False

    killed_any = False
    healthy_running = False
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line.isdigit():
            continue
        pid = int(line)
        wchan = ""
        try:
            with open(f"/proc/{pid}/wchan", "r", encoding="utf-8", errors="ignore") as f:
                wchan = f.read().strip()
        except OSError:
            continue

        if wchan == "binder_thread_read":
            log(f"killing hung droidian-camera pid={pid} (wchan={wchan})")
            try:
                os.kill(pid, signal.SIGKILL)
                killed_any = True
            except OSError as e:
                log(f"failed to kill hung pid={pid}: {e}")
        else:
            healthy_running = True

    if killed_any:
        time.sleep(0.2)

    return healthy_running


def _spawn_camera(cmd: list[str]) -> bool:
    log_f = None
    try:
        log_f = open(CAMERA_LOG_PATH, "wb")
        out_target = log_f
    except OSError:
        out_target = subprocess.DEVNULL

    try:
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=out_target,
            stderr=out_target,
        )
        log(f"launched camera via {' '.join(cmd)}")
        return True
    except OSError as e:
        log(f"failed to launch camera via {cmd}: {e}")
        return False
    finally:
        if log_f is not None:
            log_f.close()


def open_camera() -> None:
    log("camgest -> opening camera")
    wake_display_if_off()

    if is_flashlight_on():
        log("turning off flashlight before opening camera")
        set_flashlight(False)
        time.sleep(0.25)

    if ensure_no_hung_camera_and_check_running():
        log("droidian-camera is already running; skipping duplicate launch")
        return

    candidates: list[list[str]] = []
    if os.path.exists(SYSTEMD_RUN):
        candidates.append(
            [SYSTEMD_RUN, "--user", "--scope", "--collect", "--quiet", CAMERA_BIN]
        )
    if os.path.exists(GIO) and os.path.exists(CAMERA_DESKTOP):
        candidates.append([GIO, "launch", CAMERA_DESKTOP])
    candidates.append([CAMERA_BIN])

    for cmd in candidates:
        if _spawn_camera(cmd):
            return


# --- Gesture Dispatcher ---


class MotoGestureDispatcher:
    def __init__(
        self,
        on_chopchop: Callable[[], None],
        on_camgest: Callable[[], None],
        on_lift_wake: Callable[[], None],
        is_screen_on: Callable[[], bool] = screen_is_on,
        cooldowns: Optional[dict[str, float]] = None,
    ) -> None:
        self.on_chopchop = on_chopchop
        self.on_camgest = on_camgest
        self.on_lift_wake = on_lift_wake
        self.is_screen_on = is_screen_on
        self.cooldowns = dict(COOLDOWN_BY_SENSOR if cooldowns is None else cooldowns)
        self.last_action_ts: dict[str, float] = {}

    def _check_cooldown(self, sensor_name: str, now: float) -> bool:
        cd = self.cooldowns.get(sensor_name, 1.0)
        last = self.last_action_ts.get(sensor_name)
        if last is not None and (now - last) < cd:
            return False
        self.last_action_ts[sensor_name] = now
        return True

    def handle_event(self, sensor_name: str, eid: int, payload: bytes, now: float) -> Optional[str]:
        if eid != SNS_MSG_GESTURE_EVENT:
            return None

        if sensor_name == SENSOR_CHOPCHOP:
            if not self._check_cooldown(sensor_name, now):
                log(f"event {sensor_name} eid={eid:#x} ignored (cooldown)")
                return "cooldown"
            log(f"event {sensor_name} eid={eid:#x} -> triggering flashlight toggle")
            self.on_chopchop()
            return "chopchop"

        if sensor_name == SENSOR_CAMGEST:
            if not self._check_cooldown(sensor_name, now):
                log(f"event {sensor_name} eid={eid:#x} ignored (cooldown)")
                return "cooldown"
            log(f"event {sensor_name} eid={eid:#x} -> triggering camera open")
            self.on_camgest()
            return "camgest"

        if sensor_name == SENSOR_LTV:
            fields = decode_ltv_event(payload)
            trig = fields["trig_type"]
            conf = fields["conf"]
            landing = fields["landing_del_ms"]
            if trig not in (LTV_TRIG_LIFTED, LTV_TRIG_RECALL):
                log(
                    f"event {sensor_name} eid={eid:#x} trig_type={trig} conf={conf} "
                    f"landing_del_ms={landing} -> ignored"
                )
                return "ignored_trig"
            if self.is_screen_on():
                log(
                    f"event {sensor_name} eid={eid:#x} trig_type={trig} conf={conf} "
                    f"landing_del_ms={landing} -> screen already on"
                )
                return "screen_on"
            if not self._check_cooldown(sensor_name, now):
                log(
                    f"event {sensor_name} eid={eid:#x} trig_type={trig} conf={conf} "
                    f"landing_del_ms={landing} -> ignored (cooldown)"
                )
                return "cooldown"
            log(
                f"event {sensor_name} eid={eid:#x} trig_type={trig} conf={conf} "
                f"landing_del_ms={landing} -> waking display"
            )
            self.on_lift_wake()
            return "lift_wake"

        return None


# --- QMI SSC Subscription Client ---


class SscGestureClient:
    def __init__(self, dispatcher: MotoGestureDispatcher) -> None:
        self.dispatcher = dispatcher
        self._tx = 1

    def _next_tx(self) -> int:
        tx = self._tx
        self._tx = (self._tx + 1) & 0xFFFF
        if self._tx == 0:
            self._tx = 1
        return tx

    def _resolve_suid(
        self, sock: socket.socket, addr: tuple[int, int], sensor_name: str
    ) -> Optional[tuple[int, int]]:
        sock.settimeout(1.0)
        suid_req = _pb_bytes(1, sensor_name.encode("utf-8")) + _pb_varint(2, 0) + _pb_varint(3, 1)
        tx = self._next_tx()
        send_sns_client_req(
            sock,
            addr,
            tx,
            (SNS_SUID_LOW, SNS_SUID_HIGH),
            SNS_MSG_SUID_REQ,
            suid_req,
        )
        deadline = time.monotonic() + 2.0
        while running and time.monotonic() < deadline:
            try:
                raw, _ = sock.recvfrom(65536)
            except socket.timeout:
                continue
            if len(raw) < 7:
                continue
            ctl, rtx, mid, _plen = struct.unpack_from("<BHHH", raw, 0)
            if ctl == QMI_CTL_RESP and rtx == tx and mid == QMI_SNS_CLIENT_RESP:
                tlvs = _parse_tlvs(raw)
                res_err = tlvs.get(0x02, b"")
                if len(res_err) >= 4:
                    res, err = struct.unpack_from("<HH", res_err, 0)
                    if res != 0 or err != 0:
                        log(f"SUID lookup failed for {sensor_name}: res={res}, err={err}")
                        return None
                continue
            for eid, ep in parse_qmi_ind_events(raw):
                if eid == SNS_MSG_SUID_EVENT:
                    for sfn, swt, sval in _parse_pb(ep):
                        if sfn == 2 and swt == 2 and isinstance(sval, (bytes, bytearray)):
                            lo = hi = 0
                            for ufn, uwt, uv in _parse_pb(sval):
                                if ufn == 1 and uwt == 1 and isinstance(uv, int):
                                    lo = uv
                                elif ufn == 2 and uwt == 1 and isinstance(uv, int):
                                    hi = uv
                            if lo or hi:
                                return (lo, hi)
        return None

    def _subscribe_on_change(
        self, sock: socket.socket, addr: tuple[int, int], sensor_name: str, suid: tuple[int, int]
    ) -> bool:
        sock.settimeout(1.0)
        tx = self._next_tx()
        send_sns_client_req(
            sock,
            addr,
            tx,
            suid,
            SNS_MSG_ON_CHANGE_CONFIG,
            b"",
            delivery_type=SNS_CLIENT_DELIVERY_WAKEUP,
        )
        deadline = time.monotonic() + 2.0
        while running and time.monotonic() < deadline:
            try:
                raw, _ = sock.recvfrom(65536)
            except socket.timeout:
                continue
            if len(raw) < 7:
                continue
            ctl, rtx, mid, _plen = struct.unpack_from("<BHHH", raw, 0)
            if ctl == QMI_CTL_RESP and rtx == tx and mid == QMI_SNS_CLIENT_RESP:
                tlvs = _parse_tlvs(raw)
                res_err = tlvs.get(0x02, b"")
                if len(res_err) >= 4:
                    res, err = struct.unpack_from("<HH", res_err, 0)
                    log(
                        f"subscribed {sensor_name} SUID=({suid[0]:#x},{suid[1]:#x}) "
                        f"RESP(res={res}, err={err})"
                    )
                    return res == 0 and err == 0
                log(f"subscribe {sensor_name}: missing result TLV")
                return False
            for eid, ep in parse_qmi_ind_events(raw):
                if eid == SNS_MSG_ERROR_EVENT:
                    log(f"error indication during subscribe for {sensor_name}: {ep.hex()}")
                    return False
                log(f"early indication for {sensor_name}: eid={eid:#x} payload={ep.hex()}")
        log(f"subscribe {sensor_name}: timed out waiting for RESP")
        return False

    def _close_all(
        self, sel: Optional[selectors.BaseSelector], sockets: list[socket.socket]
    ) -> None:
        if sel is not None:
            for s in list(sockets):
                try:
                    sel.unregister(s)
                except (KeyError, ValueError):
                    pass
            try:
                sel.close()
            except OSError:
                pass
        for s in sockets:
            try:
                s.close()
            except OSError:
                pass

    def run_forever(self) -> int:
        lookup_delay = LOOKUP_RETRY_MIN
        while running:
            addr = find_qmi_svc(SNS_CLIENT_SVC)
            if not addr:
                log(f"SNS_CLIENT_SVC ({SNS_CLIENT_SVC}) not found; retrying in {lookup_delay:.1f}s")
                sleep_interruptible(lookup_delay)
                lookup_delay = min(LOOKUP_RETRY_MAX, lookup_delay * 1.5)
                continue

            lookup_delay = LOOKUP_RETRY_MIN
            log(f"discovered SNS_CLIENT_SVC ({SNS_CLIENT_SVC}) at {addr}")

            sockets: list[socket.socket] = []
            sel = selectors.DefaultSelector()
            ok = True

            try:
                for sensor_name in TARGET_SENSORS:
                    if not running:
                        ok = False
                        break
                    s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
                    sockets.append(s)
                    suid = self._resolve_suid(s, addr, sensor_name)
                    if not suid:
                        log(f"failed to resolve SUID for {sensor_name}")
                        ok = False
                        break
                    log(f"resolved {sensor_name} SUID=({suid[0]:#x},{suid[1]:#x})")
                    if not self._subscribe_on_change(s, addr, sensor_name, suid):
                        ok = False
                        break
                    s.setblocking(False)
                    sel.register(s, selectors.EVENT_READ, sensor_name)

                if not ok:
                    self._close_all(sel, sockets)
                    if running:
                        sleep_interruptible(RECONNECT_DELAY)
                    continue

                log("all Moto gesture sensors active; waiting for events")
                need_reconnect = False
                while running and not need_reconnect:
                    events = sel.select(timeout=1.0)
                    for key, _mask in events:
                        sensor_name = key.data
                        sock: socket.socket = key.fileobj  # type: ignore[assignment]
                        try:
                            raw, _ = sock.recvfrom(65536)
                        except BlockingIOError:
                            continue
                        except OSError as e:
                            log(f"socket error on {sensor_name}: {e}; reconnecting")
                            need_reconnect = True
                            break

                        if len(raw) < 7:
                            continue
                        ctl, rtx, mid, _plen = struct.unpack_from("<BHHH", raw, 0)
                        if ctl == QMI_CTL_RESP:
                            tlvs = _parse_tlvs(raw)
                            res_err = tlvs.get(0x02, b"")
                            if len(res_err) >= 4:
                                res, err = struct.unpack_from("<HH", res_err, 0)
                                log(f"late RESP for {sensor_name} tx={rtx} mid={mid:#x}: res={res}, err={err}")
                            continue
                        if ctl != QMI_CTL_IND:
                            continue

                        for eid, ep in parse_qmi_ind_events(raw):
                            if eid == SNS_MSG_ERROR_EVENT:
                                log(
                                    f"SNS_STD_ERROR_EVENT on {sensor_name}: payload={ep.hex()}; reconnecting"
                                )
                                need_reconnect = True
                                break
                            if eid == SNS_MSG_GESTURE_EVENT:
                                self.dispatcher.handle_event(
                                    sensor_name, eid, ep, time.monotonic()
                                )
                            else:
                                log(
                                    f"event {sensor_name} eid={eid:#x} payload={ep.hex()}"
                                )
                        if need_reconnect:
                            break
            except OSError as e:
                log(f"QMI loop error: {e}")
            finally:
                self._close_all(sel, sockets)

            if running:
                log(f"reconnecting in {RECONNECT_DELAY:.1f}s")
                sleep_interruptible(RECONNECT_DELAY)

        log("stopped cleanly")
        return 0


def action_chopchop() -> None:
    vibrate_pattern(HAPTICS_CHOPCHOP)
    toggle_flashlight()


def action_camgest() -> None:
    vibrate_pattern(HAPTICS_CAMGEST)
    open_camera()


def action_lift_wake() -> None:
    wake_display_if_off()


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    log(f"starting (sensors={', '.join(TARGET_SENSORS)})")
    dispatcher = MotoGestureDispatcher(
        on_chopchop=action_chopchop,
        on_camgest=action_camgest,
        on_lift_wake=action_lift_wake,
        is_screen_on=screen_is_on,
    )
    client = SscGestureClient(dispatcher)
    return client.run_forever()


if __name__ == "__main__":
    sys.exit(main())
