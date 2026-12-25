#!/usr/bin/env python3
"""Lightweight net.hadess.SensorProxy daemon backed by ADSP QMI SNS_CLIENT_SVC (svc=400).

Used on Motorola Edge 20 (berlin, SM7325) where Motorola's stock sensors HAL is AIDL
(incompatible with HIDL-only sensorfwd), while ADSP SSC exposes calibrated stk3a5x
ambient_light (lux) directly over AF_QIPCRTR / QMI svc=400 once sscrpcd is running.
"""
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
SNS_MSG_ON_CHANGE_CONFIG = 514
SNS_MSG_STD_SENSOR_EVENT = 1025
SNS_PROC_APSS = 1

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


def _extract_als_samples(qmi_data: bytes) -> list[float]:
    if len(qmi_data) < 7:
        return []
    _ctrl, _tx, mid, _mlen = struct.unpack_from("<BHHH", qmi_data, 0)
    if mid != QMI_SNS_CLIENT_IND:
        return []
    tlvs = _parse_tlvs(qmi_data)
    if 2 not in tlvs:
        return []
    raw = _unpack_ind_payload(tlvs[2])
    samples: list[float] = []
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
        for pfn, pwt, pv in _parse_pb(ep):
            if pfn != 1:
                continue
            if pwt == 5:
                samples.append(struct.unpack("<f", pv)[0])
            elif pwt == 2 and len(pv) >= 4:
                samples.append(struct.unpack_from("<f", pv, 0)[0])
            break
    return samples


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

    def _resolve_als(self) -> bool:
        addr = _find_qmi_svc(SNS_CLIENT_SVC)
        if not addr:
            return False
        s = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
        try:
            s.settimeout(2.5)
            suid_req = _pb_bytes(1, b"ambient_light") + _pb_varint(2, 0) + _pb_varint(3, 1)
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
                                self.svc_addr = addr
                                self.als_suid = (lo, hi)
                                print(
                                    f"berlin-sensors-proxy: resolved ambient_light SUID=({lo:#x},{hi:#x}) at {addr}",
                                    flush=True,
                                )
                                return True
        except OSError:
            return False
        finally:
            s.close()
        return False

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

    def _retry_tick(self) -> bool:
        self.retry_timer_id = 0
        if self._resolve_als():
            self.has_als = True
            self._emit_props({"HasAmbientLight": GLib.Variant("b", True)})
            if self.light_claimers:
                self._start_stream()
            else:
                self._prime_initial_lux()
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
                f"berlin-sensors-proxy: claimer exited, remaining={len(self.light_claimers)}",
                flush=True,
            )
            if not self.light_claimers:
                self._stop_stream()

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
        elif method in (
            "ClaimAccelerometer",
            "ReleaseAccelerometer",
            "ClaimProximity",
            "ReleaseProximity",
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
        if prop in ("HasAccelerometer", "HasProximity", "ProximityNear", "HasCompass"):
            return GLib.Variant("b", False)
        if prop == "AccelerometerOrientation":
            return GLib.Variant("s", "undefined")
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
