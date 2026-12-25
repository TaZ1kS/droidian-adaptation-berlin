#!/usr/bin/env python3
"""Lightweight net.hadess.SensorProxy daemon backed by ADSP QMI SNS_CLIENT_SVC (svc=400).

Used on Motorola Edge 20 (berlin, SM7325) where Motorola's stock sensors HAL is AIDL
(incompatible with HIDL-only sensorfwd), while ADSP SSC exposes calibrated stk3a5x
ambient_light (lux), accel (x, y, z), and proximity (near/far) directly over
AF_QIPCRTR / QMI svc=400 once sscrpcd is running.
"""
import math
import signal
import socket
import struct
import sys
import time

from gi.repository import GLib, Gio

AF_QIPCRTR = 42
QRTR_NODE_BCAST = 1
QRTR_PORT_CTRL = 0xFFFFFFFE
QRTR_TYPE_NEW_LOOKUP = 10

SNS_CLIENT_SVC = 400
QMI_SNS_CLIENT_REQ = 0x0020
QMI_SNS_CLIENT_IND = 0x0021

SNS_SUID_LOW = 0xABABABABABABABAB
SNS_SUID_HIGH = 0xABABABABABABABAB
SNS_MSG_SUID_REQ = 512
SNS_MSG_SUID_EVENT = 768
SNS_MSG_STD_SENSOR_CONFIG = 513
SNS_MSG_ON_CHANGE_CONFIG = 514
SNS_MSG_PROXIMITY_EVENT = 769
SNS_MSG_STD_SENSOR_EVENT = 1025
SNS_PROXIMITY_EVENT_TYPE_NEAR = 1
SNS_PROC_APSS = 1

ACCEL_SAMPLE_RATE_HZ = 5.0
ACCEL_EVAL_INTERVAL_S = 0.10
ACCEL_DEBOUNCE_S = 0.25

DBUS_NAME = "net.hadess.SensorProxy"
DBUS_PATH = "/net/hadess/SensorProxy"
DBUS_IFACE = "net.hadess.SensorProxy"

INTROSPECTION_XML = """
<node>
  <interface name="net.hadess.SensorProxy">
    <property name="HasAccelerometer" type="b" access="read"/>
    <property name="AccelerometerOrientation" type="s" access="read"/>
    <property name="HasAmbientLight" type="b" access="read"/>
    <property name="LightLevelUnit" type="s" access="read"/>
    <property name="LightLevel" type="d" access="read"/>
    <property name="HasProximity" type="b" access="read"/>
    <property name="ProximityNear" type="b" access="read"/>
    <property name="HasCompass" type="b" access="read"/>
    <property name="CompassHeading" type="d" access="read"/>
    <method name="ClaimAccelerometer"/>
    <method name="ReleaseAccelerometer"/>
    <method name="ClaimLight"/>
    <method name="ReleaseLight"/>
    <method name="ClaimProximity"/>
    <method name="ReleaseProximity"/>
    <method name="ClaimCompass"/>
    <method name="ReleaseCompass"/>
  </interface>
</node>
"""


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
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _vi((field << 3) | 2) + _vi(len(data)) + data


def _pb_varint(field: int, val: int) -> bytes:
    return _vi((field << 3) | 0) + _vi(val)


def _pb_fixed64(field: int, val: int) -> bytes:
    return _vi((field << 3) | 1) + struct.pack("<Q", val & 0xFFFFFFFFFFFFFFFF)


def _pb_fixed32(field: int, val: int) -> bytes:
    return _vi((field << 3) | 5) + struct.pack("<I", val & 0xFFFFFFFF)


def _pb_float(field: int, val: float) -> bytes:
    return _vi((field << 3) | 5) + struct.pack("<f", val)


def _parse_pb(buf: bytes) -> list[tuple[int, int, object]]:
    pos = 0
    out = []
    n = len(buf)
    while pos < n:
        tag, pos = _rvi(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, pos = _rvi(buf, pos)
        elif wt == 1:
            if pos + 8 > n:
                break
            v = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
        elif wt == 2:
            length, pos = _rvi(buf, pos)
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
    out = {}
    pos = 7
    n = len(data)
    while pos + 3 <= n:
        t, l = struct.unpack_from("<BH", data, pos)
        if pos + 3 + l > n:
            break
        out[t] = data[pos + 3 : pos + 3 + l]
        pos += 3 + l
    return out


def _find_qmi_svc(svc_id: int) -> tuple[int, int] | None:
    try:
        ns = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
    except OSError:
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
    finally:
        ns.close()


def _qmi_send_client_req(sock: socket.socket, addr: tuple[int, int], tx_id: int, req_pb: bytes) -> None:
    tlv1_val = struct.pack("<H", len(req_pb)) + req_pb
    tlv1 = struct.pack("<BH", 0x01, len(tlv1_val)) + tlv1_val
    pkt = struct.pack("<BHHH", 0x00, tx_id & 0xFFFF, QMI_SNS_CLIENT_REQ, len(tlv1)) + tlv1
    sock.sendto(pkt, addr)


def _unpack_ind_payload(raw: bytes) -> bytes:
    if len(raw) > 2 and struct.unpack_from("<H", raw, 0)[0] == len(raw) - 2:
        return raw[2:]
    return raw


def _encode_suid(lo: int, hi: int) -> bytes:
    return _pb_fixed64(1, lo) + _pb_fixed64(2, hi)


def _extract_sensor_vectors(qmi_data: bytes) -> list[list[float]]:
    if len(qmi_data) < 7:
        return []
    _ctrl, _tx, mid, _mlen = struct.unpack_from("<BHHH", qmi_data, 0)
    if mid != QMI_SNS_CLIENT_IND:
        return []
    tlvs = _parse_tlvs(qmi_data)
    if 2 not in tlvs:
        return []
    raw = _unpack_ind_payload(tlvs[2])
    vectors: list[list[float]] = []
    for fn, wt, ev in _parse_pb(raw):
        if fn != 2 or wt != 2:
            continue
        eid = None
        ep = b""
        for efn, ewt, ee in _parse_pb(ev):
            if efn == 1:
                eid = struct.unpack("<I", ee)[0] if ewt == 5 else ee
            elif efn == 3 and ewt == 2:
                ep = ee
        if eid != SNS_MSG_STD_SENSOR_EVENT or not ep:
            continue
        vals: list[float] = []
        for pfn, pwt, pv in _parse_pb(ep):
            if pfn != 1:
                continue
            if pwt == 5:
                vals.append(struct.unpack("<f", pv)[0])
            elif pwt == 2:
                for off in range(0, len(pv) - 3, 4):
                    vals.append(struct.unpack_from("<f", pv, off)[0])
        if vals:
            vectors.append(vals)
    return vectors


def _extract_als_samples(qmi_data: bytes) -> list[float]:
    return [vec[0] for vec in _extract_sensor_vectors(qmi_data) if vec]


def _extract_proximity_events(qmi_data: bytes) -> list[bool]:
    if len(qmi_data) < 7:
        return []
    _ctrl, _tx, mid, _mlen = struct.unpack_from("<BHHH", qmi_data, 0)
    if mid != QMI_SNS_CLIENT_IND:
        return []
    tlvs = _parse_tlvs(qmi_data)
    if 2 not in tlvs:
        return []
    raw = _unpack_ind_payload(tlvs[2])
    events: list[bool] = []
    for fn, wt, ev in _parse_pb(raw):
        if fn != 2 or wt != 2:
            continue
        eid = None
        ep = b""
        for efn, ewt, ee in _parse_pb(ev):
            if efn == 1:
                eid = struct.unpack("<I", ee)[0] if ewt == 5 else ee
            elif efn == 3 and ewt == 2:
                ep = ee
        if eid != SNS_MSG_PROXIMITY_EVENT or not ep:
            continue
        ev_type = 0
        for pfn, pwt, pv in _parse_pb(ep):
            if pfn == 1 and pwt == 0:
                ev_type = int(pv)
        events.append(bool(ev_type == SNS_PROXIMITY_EVENT_TYPE_NEAR))
    return events


def _calc_orientation(x: float, y: float, z: float, current: str) -> str:
    horiz = math.hypot(x, y)
    if horiz < 4.5 or (horiz < 5.5 and abs(z) > 7.5):
        return current if current != "undefined" else "normal"
    if abs(y) > abs(x) * 1.35:
        return "normal" if y > 0 else "bottom-up"
    if abs(x) > abs(y) * 1.35:
        return "right-up" if x > 0 else "left-up"
    if current != "undefined":
        return current
    return "normal"


class BerlinSensorsProxy:
    def __init__(self) -> None:
        self.loop = GLib.MainLoop()
        self.conn: Gio.DBusConnection | None = None
        self.reg_id = 0
        self.own_id = 0
        self.node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        self.iface_info = self.node_info.lookup_interface(DBUS_IFACE)

        self.svc_addr: tuple[int, int] | None = None
        self.als_suid: tuple[int, int] | None = None
        self.has_als = False
        self.light_level = -1.0
        self.last_emit_ts = 0.0
        self.first_sample_sent = False

        self.light_claimers: set[str] = set()
        self.stream_sock: socket.socket | None = None
        self.stream_watch_id = 0

        self.accel_suid: tuple[int, int] | None = None
        self.has_accel = False
        self.orientation = "undefined"
        self.accel_claimers: set[str] = set()
        self.accel_sock: socket.socket | None = None
        self.accel_watch_id = 0
        self.accel_priming_done = False
        self.last_accel_eval_ts = 0.0
        self.pending_orient: str | None = None
        self.pending_orient_since = 0.0

        self.prox_suid: tuple[int, int] | None = None
        self.has_prox = False
        self.prox_near = False
        self.prox_claimers: set[str] = set()
        self.prox_sock: socket.socket | None = None
        self.prox_watch_id = 0

        self.tx_id = 1
        self.retry_timer_id = 0
        self.name_watch_id = 0
        self.priming_done = False

    def _emit_props(self, changed: dict[str, GLib.Variant]) -> None:
        if not self.conn or not changed:
            return
        params = GLib.Variant("(sa{sv}as)", (DBUS_IFACE, changed, []))
        try:
            self.conn.emit_signal(
                None,
                DBUS_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                params,
            )
        except GLib.Error as exc:
            print(f"PropertiesChanged error: {exc}", flush=True)

    def _resolve_suid(self, addr: tuple[int, int], sensor_name: str) -> tuple[int, int] | None:
        s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
        try:
            s.settimeout(2.5)
            suid_req = _pb_bytes(1, sensor_name.encode()) + _pb_varint(2, 0) + _pb_varint(3, 1)
            susp = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, 0)
            req = (
                _pb_bytes(1, _encode_suid(SNS_SUID_LOW, SNS_SUID_HIGH))
                + _pb_fixed32(2, SNS_MSG_SUID_REQ)
                + _pb_bytes(3, susp)
                + _pb_bytes(4, _pb_bytes(2, suid_req))
            )
            self.tx_id += 1
            _qmi_send_client_req(s, addr, self.tx_id, req)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    data, _ = s.recvfrom(65536)
                except socket.timeout:
                    break
                if len(data) < 7:
                    continue
                _c, _tx, mid, _ml = struct.unpack_from("<BHHH", data, 0)
                if mid != QMI_SNS_CLIENT_IND:
                    continue
                tlvs = _parse_tlvs(data)
                if 2 not in tlvs:
                    continue
                raw = _unpack_ind_payload(tlvs[2])
                for fn, wt, ev in _parse_pb(raw):
                    if fn != 2 or wt != 2:
                        continue
                    eid = None
                    ep = b""
                    for efn, ewt, ee in _parse_pb(ev):
                        if efn == 1:
                            eid = struct.unpack("<I", ee)[0] if ewt == 5 else ee
                        elif efn == 3 and ewt == 2:
                            ep = ee
                    if eid != SNS_MSG_SUID_EVENT or not ep:
                        continue
                    for pfn, pwt, pv in _parse_pb(ep):
                        if pfn == 2 and pwt == 2:
                            sm = {a: c for a, _b, c in _parse_pb(pv)}
                            lo, hi = sm.get(1, 0), sm.get(2, 0)
                            if lo or hi:
                                print(
                                    f"berlin-sensors-proxy: resolved {sensor_name} SUID=({lo:#x},{hi:#x}) at {addr}",
                                    flush=True,
                                )
                                return (lo, hi)
        except OSError:
            return None
        finally:
            s.close()
        return None

    def _prime_initial_lux(self) -> None:
        if self.priming_done or not self.svc_addr or not self.als_suid:
            return
        self.priming_done = True
        s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
        try:
            s.settimeout(2.0)
            susp = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, 0)
            req = (
                _pb_bytes(1, _encode_suid(*self.als_suid))
                + _pb_fixed32(2, SNS_MSG_ON_CHANGE_CONFIG)
                + _pb_bytes(3, susp)
                + _pb_bytes(4, _pb_bytes(2, b""))
            )
            self.tx_id += 1
            _qmi_send_client_req(s, self.svc_addr, self.tx_id, req)
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                try:
                    data, _ = s.recvfrom(65536)
                except socket.timeout:
                    break
                samples = _extract_als_samples(data)
                if samples:
                    self._handle_lux(samples[-1], force=True)
                    break
        except OSError:
            pass
        finally:
            s.close()

    def _handle_lux(self, raw_lux: float, force: bool = False) -> None:
        if raw_lux < 0.0:
            lux = 0.0
        else:
            lux = round(float(raw_lux), 2)
        now = time.monotonic()
        if not force and self.first_sample_sent:
            delta = abs(lux - self.light_level)
            thresh = max(0.5, self.light_level * 0.05)
            if delta < thresh:
                return
            if (now - self.last_emit_ts) < 0.30:
                return
        self.light_level = lux
        self.last_emit_ts = now
        self.first_sample_sent = True
        self._emit_props({"LightLevel": GLib.Variant("d", self.light_level)})

    def _on_stream_readable(self, _fd: int, _cond: int) -> bool:
        if not self.stream_sock:
            return False
        try:
            data, _ = self.stream_sock.recvfrom(65536)
        except BlockingIOError:
            return True
        except OSError as exc:
            print(f"berlin-sensors-proxy: ALS stream error: {exc}; restarting", flush=True)
            self._stop_stream()
            self.svc_addr = None
            self.als_suid = None
            self.has_als = False
            self._emit_props({"HasAmbientLight": GLib.Variant("b", False)})
            self._schedule_retry()
            return False
        samples = _extract_als_samples(data)
        if samples:
            self._handle_lux(samples[-1])
        return True

    def _start_stream(self) -> None:
        if self.stream_sock is not None:
            return
        if not self.svc_addr or not self.als_suid:
            self._schedule_retry()
            return
        try:
            s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
            s.setblocking(False)
            susp = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, 0)
            req = (
                _pb_bytes(1, _encode_suid(*self.als_suid))
                + _pb_fixed32(2, SNS_MSG_ON_CHANGE_CONFIG)
                + _pb_bytes(3, susp)
                + _pb_bytes(4, _pb_bytes(2, b""))
            )
            self.tx_id += 1
            _qmi_send_client_req(s, self.svc_addr, self.tx_id, req)
            self.stream_sock = s
            self.first_sample_sent = False
            self.stream_watch_id = GLib.io_add_watch(
                s.fileno(), GLib.IO_IN, self._on_stream_readable
            )
            print(
                f"berlin-sensors-proxy: ALS stream started (claimers={len(self.light_claimers)})",
                flush=True,
            )
        except OSError as exc:
            print(f"berlin-sensors-proxy: failed to start ALS stream: {exc}", flush=True)
            self._stop_stream()
            self._schedule_retry()

    def _stop_stream(self) -> None:
        if self.stream_watch_id:
            GLib.source_remove(self.stream_watch_id)
            self.stream_watch_id = 0
        if self.stream_sock is not None:
            try:
                self.stream_sock.close()
            except OSError:
                pass
            self.stream_sock = None
            print("berlin-sensors-proxy: ALS stream stopped", flush=True)

    def _prime_initial_accel(self) -> None:
        if self.accel_priming_done or not self.svc_addr or not self.accel_suid:
            return
        self.accel_priming_done = True
        s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
        got = False
        try:
            s.settimeout(2.0)
            susp = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, 0)
            cfg = _pb_float(1, ACCEL_SAMPLE_RATE_HZ)
            req = (
                _pb_bytes(1, _encode_suid(*self.accel_suid))
                + _pb_fixed32(2, SNS_MSG_STD_SENSOR_CONFIG)
                + _pb_bytes(3, susp)
                + _pb_bytes(4, _pb_bytes(2, cfg))
            )
            self.tx_id += 1
            _qmi_send_client_req(s, self.svc_addr, self.tx_id, req)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    data, _ = s.recvfrom(65536)
                except socket.timeout:
                    break
                for vec in _extract_sensor_vectors(data):
                    if len(vec) >= 3 and math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2) >= 8.5:
                        self._handle_accel(vec[0], vec[1], vec[2], force=True)
                        got = True
                        break
                if got:
                    break
        except OSError:
            pass
        finally:
            s.close()
        if not got and self.orientation == "undefined":
            self.orientation = "normal"
            self._emit_props({"AccelerometerOrientation": GLib.Variant("s", self.orientation)})

    def _handle_accel(self, x: float, y: float, z: float, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self.last_accel_eval_ts) < ACCEL_EVAL_INTERVAL_S:
            return
        self.last_accel_eval_ts = now
        cand = _calc_orientation(x, y, z, self.orientation)
        if force or self.orientation == "undefined":
            self.orientation = cand
            self.pending_orient = None
            self.pending_orient_since = 0.0
            print(f"berlin-sensors-proxy: orientation={self.orientation}", flush=True)
            self._emit_props({"AccelerometerOrientation": GLib.Variant("s", self.orientation)})
            return
        if cand == self.orientation:
            self.pending_orient = None
            self.pending_orient_since = 0.0
            return
        if cand != self.pending_orient:
            self.pending_orient = cand
            self.pending_orient_since = now
            return
        if (now - self.pending_orient_since) >= ACCEL_DEBOUNCE_S:
            prev = self.orientation
            self.orientation = cand
            self.pending_orient = None
            self.pending_orient_since = 0.0
            print(f"berlin-sensors-proxy: orientation {prev} -> {self.orientation}", flush=True)
            self._emit_props({"AccelerometerOrientation": GLib.Variant("s", self.orientation)})

    def _on_accel_readable(self, _fd: int, _cond: int) -> bool:
        if not self.accel_sock:
            return False
        try:
            data, _ = self.accel_sock.recvfrom(65536)
        except BlockingIOError:
            return True
        except OSError as exc:
            print(f"berlin-sensors-proxy: accel stream error: {exc}; restarting", flush=True)
            self._stop_accel_stream()
            self.accel_suid = None
            self.has_accel = False
            self._emit_props({"HasAccelerometer": GLib.Variant("b", False)})
            self._schedule_retry()
            return False
        vectors = [v for v in _extract_sensor_vectors(data) if len(v) >= 3]
        if vectors:
            v = vectors[-1]
            self._handle_accel(v[0], v[1], v[2])
        return True

    def _start_accel_stream(self) -> None:
        if self.accel_sock is not None:
            return
        if not self.svc_addr or not self.accel_suid:
            self._schedule_retry()
            return
        try:
            s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
            s.setblocking(False)
            susp = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, 0)
            cfg = _pb_float(1, ACCEL_SAMPLE_RATE_HZ)
            req = (
                _pb_bytes(1, _encode_suid(*self.accel_suid))
                + _pb_fixed32(2, SNS_MSG_STD_SENSOR_CONFIG)
                + _pb_bytes(3, susp)
                + _pb_bytes(4, _pb_bytes(2, cfg))
            )
            self.tx_id += 1
            _qmi_send_client_req(s, self.svc_addr, self.tx_id, req)
            self.accel_sock = s
            self.pending_orient = None
            self.pending_orient_since = 0.0
            self.last_accel_eval_ts = 0.0
            self.accel_watch_id = GLib.io_add_watch(
                s.fileno(), GLib.IO_IN, self._on_accel_readable
            )
            print(
                f"berlin-sensors-proxy: accel stream started (claimers={len(self.accel_claimers)})",
                flush=True,
            )
        except OSError as exc:
            print(f"berlin-sensors-proxy: failed to start accel stream: {exc}", flush=True)
            self._stop_accel_stream()
            self._schedule_retry()

    def _stop_accel_stream(self) -> None:
        if self.accel_watch_id:
            GLib.source_remove(self.accel_watch_id)
            self.accel_watch_id = 0
        if self.accel_sock is not None:
            try:
                self.accel_sock.close()
            except OSError:
                pass
            self.accel_sock = None
            print("berlin-sensors-proxy: accel stream stopped", flush=True)

    def _handle_prox(self, near: bool) -> None:
        if near == self.prox_near:
            return
        self.prox_near = near
        print(f"berlin-sensors-proxy: proximity={'near' if near else 'far'}", flush=True)
        self._emit_props({"ProximityNear": GLib.Variant("b", self.prox_near)})

    def _on_prox_readable(self, _fd: int, _cond: int) -> bool:
        if not self.prox_sock:
            return False
        try:
            data, _ = self.prox_sock.recvfrom(65536)
        except BlockingIOError:
            return True
        except OSError as exc:
            print(f"berlin-sensors-proxy: prox stream error: {exc}; restarting", flush=True)
            self._stop_prox_stream()
            self.prox_suid = None
            self.has_prox = False
            self._emit_props({"HasProximity": GLib.Variant("b", False)})
            self._schedule_retry()
            return False
        events = _extract_proximity_events(data)
        if events:
            self._handle_prox(events[-1])
        return True

    def _start_prox_stream(self) -> None:
        if self.prox_sock is not None:
            return
        if not self.svc_addr or not self.prox_suid:
            self._schedule_retry()
            return
        try:
            s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
            s.setblocking(False)
            susp = _pb_varint(1, SNS_PROC_APSS) + _pb_varint(2, 0)
            req = (
                _pb_bytes(1, _encode_suid(*self.prox_suid))
                + _pb_fixed32(2, SNS_MSG_ON_CHANGE_CONFIG)
                + _pb_bytes(3, susp)
                + _pb_bytes(4, _pb_bytes(2, b""))
            )
            self.tx_id += 1
            _qmi_send_client_req(s, self.svc_addr, self.tx_id, req)
            self.prox_sock = s
            self.prox_watch_id = GLib.io_add_watch(
                s.fileno(), GLib.IO_IN, self._on_prox_readable
            )
            print(
                f"berlin-sensors-proxy: prox stream started (claimers={len(self.prox_claimers)})",
                flush=True,
            )
        except OSError as exc:
            print(f"berlin-sensors-proxy: failed to start prox stream: {exc}", flush=True)
            self._stop_prox_stream()
            self._schedule_retry()

    def _stop_prox_stream(self) -> None:
        if self.prox_watch_id:
            GLib.source_remove(self.prox_watch_id)
            self.prox_watch_id = 0
        if self.prox_sock is not None:
            try:
                self.prox_sock.close()
            except OSError:
                pass
            self.prox_sock = None
            print("berlin-sensors-proxy: prox stream stopped", flush=True)
        if self.prox_near:
            self.prox_near = False
            self._emit_props({"ProximityNear": GLib.Variant("b", False)})

    def _retry_tick(self) -> bool:
        self.retry_timer_id = 0
        if not self.svc_addr:
            addr = _find_qmi_svc(SNS_CLIENT_SVC)
            if addr:
                self.svc_addr = addr
        if not self.svc_addr:
            self.retry_timer_id = GLib.timeout_add_seconds(2, self._retry_tick)
            return False

        changed: dict[str, GLib.Variant] = {}
        if not self.als_suid:
            als = self._resolve_suid(self.svc_addr, "ambient_light")
            if als:
                self.als_suid = als
                self.has_als = True
                changed["HasAmbientLight"] = GLib.Variant("b", True)
        if not self.accel_suid:
            accel = self._resolve_suid(self.svc_addr, "accel")
            if accel:
                self.accel_suid = accel
                self.has_accel = True
                changed["HasAccelerometer"] = GLib.Variant("b", True)
        if not self.prox_suid:
            prox = self._resolve_suid(self.svc_addr, "proximity")
            if prox:
                self.prox_suid = prox
                self.has_prox = True
                changed["HasProximity"] = GLib.Variant("b", True)

        if changed:
            self._emit_props(changed)

        if self.als_suid:
            if self.light_claimers:
                self._start_stream()
            else:
                self._prime_initial_lux()
        if self.accel_suid:
            if self.accel_claimers:
                self._start_accel_stream()
            else:
                self._prime_initial_accel()
        if self.prox_suid and self.prox_claimers:
            self._start_prox_stream()

        if self.als_suid and self.accel_suid and self.prox_suid:
            return False
        self.retry_timer_id = GLib.timeout_add_seconds(2, self._retry_tick)
        return False

    def _schedule_retry(self) -> None:
        if not self.retry_timer_id:
            self.retry_timer_id = GLib.timeout_add_seconds(2, self._retry_tick)

    def _on_name_owner_changed(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        _signal: str,
        params: GLib.Variant,
    ) -> None:
        name, _old_owner, new_owner = params.unpack()
        if not new_owner and name in self.light_claimers:
            self.light_claimers.discard(name)
            print(
                f"berlin-sensors-proxy: light claimer exited, remaining={len(self.light_claimers)}",
                flush=True,
            )
            if not self.light_claimers:
                self._stop_stream()
        if not new_owner and name in self.accel_claimers:
            self.accel_claimers.discard(name)
            print(
                f"berlin-sensors-proxy: accel claimer exited, remaining={len(self.accel_claimers)}",
                flush=True,
            )
            if not self.accel_claimers:
                self._stop_accel_stream()
        if not new_owner and name in self.prox_claimers:
            self.prox_claimers.discard(name)
            print(
                f"berlin-sensors-proxy: prox claimer exited, remaining={len(self.prox_claimers)}",
                flush=True,
            )
            if not self.prox_claimers:
                self._stop_prox_stream()

    def _on_method_call(
        self,
        _conn: Gio.DBusConnection,
        sender: str,
        _path: str,
        _iface: str,
        method: str,
        _params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "ClaimLight":
            self.light_claimers.add(sender)
            print(
                f"berlin-sensors-proxy: ClaimLight by {sender} (count={len(self.light_claimers)})",
                flush=True,
            )
            self._start_stream()
            invocation.return_value(None)
        elif method == "ReleaseLight":
            self.light_claimers.discard(sender)
            print(
                f"berlin-sensors-proxy: ReleaseLight by {sender} (count={len(self.light_claimers)})",
                flush=True,
            )
            if not self.light_claimers:
                self._stop_stream()
            invocation.return_value(None)
        elif method == "ClaimAccelerometer":
            self.accel_claimers.add(sender)
            print(
                f"berlin-sensors-proxy: ClaimAccelerometer by {sender} (count={len(self.accel_claimers)})",
                flush=True,
            )
            self._start_accel_stream()
            invocation.return_value(None)
        elif method == "ReleaseAccelerometer":
            self.accel_claimers.discard(sender)
            print(
                f"berlin-sensors-proxy: ReleaseAccelerometer by {sender} (count={len(self.accel_claimers)})",
                flush=True,
            )
            if not self.accel_claimers:
                self._stop_accel_stream()
            invocation.return_value(None)
        elif method == "ClaimProximity":
            self.prox_claimers.add(sender)
            print(
                f"berlin-sensors-proxy: ClaimProximity by {sender} (count={len(self.prox_claimers)})",
                flush=True,
            )
            self._start_prox_stream()
            invocation.return_value(None)
        elif method == "ReleaseProximity":
            self.prox_claimers.discard(sender)
            print(
                f"berlin-sensors-proxy: ReleaseProximity by {sender} (count={len(self.prox_claimers)})",
                flush=True,
            )
            if not self.prox_claimers:
                self._stop_prox_stream()
            invocation.return_value(None)
        elif method in (
            "ClaimCompass",
            "ReleaseCompass",
        ):
            invocation.return_value(None)
        else:
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown method: {method}",
            )

    def _on_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        if prop == "HasAmbientLight":
            return GLib.Variant("b", self.has_als)
        if prop == "LightLevelUnit":
            return GLib.Variant("s", "lux")
        if prop == "LightLevel":
            return GLib.Variant("d", self.light_level if self.light_level >= 0.0 else 0.0)
        if prop == "HasAccelerometer":
            return GLib.Variant("b", self.has_accel)
        if prop == "AccelerometerOrientation":
            return GLib.Variant("s", self.orientation)
        if prop == "HasProximity":
            return GLib.Variant("b", self.has_prox)
        if prop == "ProximityNear":
            return GLib.Variant("b", self.prox_near)
        if prop == "HasCompass":
            return GLib.Variant("b", False)
        if prop == "CompassHeading":
            return GLib.Variant("d", 0.0)
        return None

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        self.conn = conn
        self.reg_id = conn.register_object(
            DBUS_PATH,
            self.iface_info,
            self._on_method_call,
            self._on_get_property,
            None,
        )
        self.name_watch_id = conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            None,
            Gio.DBusSignalFlags.NONE,
            self._on_name_owner_changed,
        )
        self._retry_tick()

    def _on_name_acquired(self, _conn: Gio.DBusConnection, name: str) -> None:
        print(f"berlin-sensors-proxy: acquired {name}", flush=True)

    def _on_name_lost(self, _conn: Gio.DBusConnection | None, name: str) -> None:
        print(f"berlin-sensors-proxy: lost {name}", flush=True)
        self._stop_stream()
        self._stop_accel_stream()
        self._stop_prox_stream()
        self.loop.quit()

    def run(self) -> int:
        self.own_id = Gio.bus_own_name(
            Gio.BusType.SYSTEM,
            DBUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._quit)
        try:
            self.loop.run()
        finally:
            self._stop_stream()
            self._stop_accel_stream()
            self._stop_prox_stream()
            if self.retry_timer_id:
                GLib.source_remove(self.retry_timer_id)
            if self.name_watch_id and self.conn:
                self.conn.signal_unsubscribe(self.name_watch_id)
            if self.reg_id and self.conn:
                self.conn.unregister_object(self.reg_id)
            if self.own_id:
                Gio.bus_unown_name(self.own_id)
        return 0

    def _quit(self) -> bool:
        self.loop.quit()
        return False


if __name__ == "__main__":
    sys.exit(BerlinSensorsProxy().run())
