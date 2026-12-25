#!/usr/bin/env python3
"""Minimal org.freedesktop.ModemManager1 bridge over direct QMI-QRTR for Berlin.

Exposes the working direct QMI-over-QRTR LTE stack to Phosh (libmm-glib) and
NetworkManager (libnm-device-plugin-wwan) without qcrilNrd, oFono, or VINTF edits.

Privacy: OperatorCode, OperatorName, IPv4, and DNS are served ONLY over D-Bus
runtime properties for Phosh/NetworkManager UI. Logs NEVER print IMSI, IMEI,
ICCID, AID, MSISDN, PLMN, operator name, cell IDs, or unmasked IPv4/DNS values.
"""
import asyncio
from datetime import datetime, timezone
import ipaddress
import math
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from dbus_next import BusType, Variant
from dbus_next.aio import MessageBus
from dbus_next.constants import PropertyAccess
from dbus_next.service import ServiceInterface, dbus_property, method, signal as dbus_signal

AF_QIPCRTR = 42
SOCK_DGRAM = 2

EP_TYPE = 4
IFACE_ID = 1
MUX_ID = 1
DATA_IFACE = "rmnet_data0"
PROFILE_IDX = 1

MM_ROOT = "/org/freedesktop/ModemManager1"
MODEM_PATH = f"{MM_ROOT}/Modem/0"
# Keep SIM and Bearer outside MM_ROOT (matching Droidian's ofono2mm) so
# ObjectManager.GetManagedObjects only lists Modem objects to libmm-glib/Phosh.
SIM_PATH = "/org/freedesktop/ModemManager/SIM/0"
BEARER_PATH = "/org/freedesktop/ModemManager/Bearer/0"
CALL_PREFIX = "/org/freedesktop/ModemManager/Call/"
SMS_PREFIX = "/org/freedesktop/ModemManager/SMS/"

# ModemManager SMS enums
MM_SMS_STATE_UNKNOWN = 0
MM_SMS_STATE_STORED = 1
MM_SMS_STATE_RECEIVING = 2
MM_SMS_STATE_RECEIVED = 3
MM_SMS_STATE_SENDING = 4
MM_SMS_STATE_SENT = 5

MM_SMS_PDU_TYPE_UNKNOWN = 0
MM_SMS_PDU_TYPE_DELIVER = 1
MM_SMS_PDU_TYPE_SUBMIT = 2
MM_SMS_PDU_TYPE_STATUS_REPORT = 3

MM_SMS_STORAGE_UNKNOWN = 0
MM_SMS_STORAGE_SM = 1
MM_SMS_STORAGE_ME = 2
MM_SMS_STORAGE_MT = 3

MM_SMS_DELIVERY_STATE_UNKNOWN = 0x100

# QMI WMS (svc=5) enums
QMI_SVC_WMS = 5
QMI_WMS_SET_EVENT_REPORT = 0x0001
QMI_WMS_EVENT_REPORT_IND = 0x0001
QMI_WMS_RAW_SEND = 0x0020
QMI_WMS_RAW_READ = 0x0022
QMI_WMS_DELETE = 0x0024
QMI_WMS_LIST_MESSAGES = 0x0031
QMI_WMS_SEND_ACK = 0x0040

QMI_WMS_STORAGE_UIM = 0x00
QMI_WMS_STORAGE_NV = 0x01
QMI_WMS_MODE_GW = 0x01
QMI_WMS_FORMAT_GW_PP = 0x06

GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM7_EXT = {
    0x0A: "\f",
    0x14: "^",
    0x28: "{",
    0x29: "}",
    0x2F: "\\",
    0x3C: "[",
    0x3D: "~",
    0x3E: "]",
    0x40: "|",
    0x65: "€",
}
_GSM7_BASIC_MAP = {ch: idx for idx, ch in enumerate(GSM7_BASIC) if ch != "\x1b"}
_GSM7_EXT_MAP = {ch: code for code, ch in GSM7_EXT.items()}


def _pack_septets(septets, fill_bits=0):
    bits = 0
    nbits = fill_bits
    for s in septets:
        bits |= (s & 0x7F) << nbits
        nbits += 7
    nbytes = (nbits + 7) // 8
    return bits.to_bytes(nbytes, "little") if nbytes > 0 else b""


def _unpack_septets(data, count, bit_offset=0):
    total_bits = len(data) * 8
    out = []
    for i in range(count):
        pos = bit_offset + i * 7
        if pos + 7 > total_bits:
            break
        byte_idx = pos // 8
        shift = pos % 8
        val = data[byte_idx] >> shift
        if shift > 1 and byte_idx + 1 < len(data):
            val |= data[byte_idx + 1] << (8 - shift)
        out.append(val & 0x7F)
    return out


def _gsm7_decode(septets):
    chars = []
    esc = False
    for s in septets:
        if esc:
            chars.append(GSM7_EXT.get(s, ""))
            esc = False
        elif s == 0x1B:
            esc = True
        else:
            chars.append(GSM7_BASIC[s] if s < len(GSM7_BASIC) else "?")
    return "".join(chars)


def _gsm7_encode(text):
    septets = []
    for ch in text:
        if ch in _GSM7_BASIC_MAP:
            septets.append(_GSM7_BASIC_MAP[ch])
        elif ch in _GSM7_EXT_MAP:
            septets.append(0x1B)
            septets.append(_GSM7_EXT_MAP[ch])
        else:
            return None
    return septets


def _decode_semi_octets(raw):
    out = []
    for b in raw:
        lo = b & 0x0F
        hi = (b >> 4) & 0x0F
        if lo < 10:
            out.append(str(lo))
        if hi < 10:
            out.append(str(hi))
    return "".join(out)


def _encode_semi_octets(digits):
    out = bytearray()
    for i in range(0, len(digits), 2):
        lo = int(digits[i]) & 0x0F
        hi = int(digits[i + 1]) & 0x0F if i + 1 < len(digits) else 0x0F
        out.append(lo | (hi << 4))
    return bytes(out)


def _decode_address(pdu, pos, digits_mode=True):
    if pos >= len(pdu):
        return "", pos
    if not digits_mode:
        # SMSC address: length is in octets including TOA
        oct_len = pdu[pos]
        pos += 1
        if oct_len == 0 or pos + oct_len > len(pdu):
            return "", pos + min(oct_len, max(0, len(pdu) - pos))
        toa = pdu[pos]
        raw = pdu[pos + 1 : pos + oct_len]
        digits = _decode_semi_octets(raw)
        if (toa & 0x70) == 0x10 and digits:
            digits = "+" + digits
        return digits, pos + oct_len
    # OA/DA: length is in semi-octets (digits/nibbles), excluding TOA
    addr_len = pdu[pos]
    pos += 1
    if addr_len == 0 or pos >= len(pdu):
        return "", pos
    toa = pdu[pos]
    pos += 1
    nbytes = (addr_len + 1) // 2
    raw = pdu[pos : pos + nbytes]
    pos += nbytes
    if (toa & 0x70) == 0x50:
        # Alphanumeric GSM-7 sender ID (e.g. Kyivstar)
        n_septets = (addr_len * 4) // 7
        return _gsm7_decode(_unpack_septets(raw, n_septets)), pos
    digits = _decode_semi_octets(raw)[:addr_len]
    if (toa & 0x70) == 0x10 and digits:
        digits = "+" + digits
    return digits, pos


def _decode_scts(raw):
    if len(raw) < 7:
        return ""

    def bcd(b):
        return (b & 0x0F) * 10 + ((b >> 4) & 0x0F)

    yy, mm, dd, hh, mi, ss = (bcd(raw[i]) for i in range(6))
    tz_byte = raw[6]
    neg = bool(tz_byte & 0x08)
    tz_q = ((tz_byte & 0x07) * 10) + ((tz_byte >> 4) & 0x0F)
    tz_min = tz_q * 15
    tz_h, tz_m = divmod(tz_min, 60)
    sign = "-" if neg else "+"
    year = 2000 + yy if yy < 70 else 1900 + yy
    return f"{year:04d}-{mm:02d}-{dd:02d}T{hh:02d}:{mi:02d}:{ss:02d}{sign}{tz_h:02d}:{tz_m:02d}"


def _parse_udh_concat(udh):
    pos = 0
    while pos + 2 <= len(udh):
        iei = udh[pos]
        iel = udh[pos + 1]
        pos += 2
        val = udh[pos : pos + iel]
        pos += iel
        if iei == 0x00 and len(val) == 3:
            return (val[0], val[1], val[2])
        if iei == 0x08 and len(val) == 4:
            ref = (val[0] << 8) | val[1]
            return (ref, val[2], val[3])
    return None


def decode_sms_deliver(pdu):
    if not pdu or len(pdu) < 2:
        raise ValueError("Empty SMS PDU")
    smsc, pos = _decode_address(pdu, 0, digits_mode=False)
    if pos >= len(pdu):
        raise ValueError("Truncated SMS PDU after SMSC")
    first = pdu[pos]
    pos += 1
    tp_mti = first & 0x03
    tp_udhi = bool(first & 0x40)

    if tp_mti == 0x01:
        # SMS-SUBMIT (stored sent/draft message)
        pdu_type = MM_SMS_PDU_TYPE_SUBMIT
        if pos < len(pdu):
            pos += 1  # TP-MR
        number, pos = _decode_address(pdu, pos, digits_mode=True)
        if pos + 2 > len(pdu):
            raise ValueError("Truncated SMS-SUBMIT PDU")
        pos += 1  # TP-PID
        dcs = pdu[pos]
        pos += 1
        vpf = (first >> 3) & 0x03
        if vpf == 0x02:
            pos += 1
        elif vpf in (0x01, 0x03):
            pos += 7
        timestamp = ""
    else:
        pdu_type = MM_SMS_PDU_TYPE_DELIVER
        number, pos = _decode_address(pdu, pos, digits_mode=True)
        if pos + 9 > len(pdu):
            raise ValueError("Truncated SMS-DELIVER PDU")
        pos += 1  # TP-PID
        dcs = pdu[pos]
        pos += 1
        timestamp = _decode_scts(pdu[pos : pos + 7])
        pos += 7

    if pos >= len(pdu):
        return {
            "number": number,
            "smsc": smsc,
            "text": "",
            "data": b"",
            "timestamp": timestamp,
            "pdu_type": pdu_type,
            "concat": None,
        }

    udl = pdu[pos]
    pos += 1
    ud = pdu[pos:]
    concat = None
    udh_total = 0
    if tp_udhi and len(ud) >= 1:
        udhl = ud[0]
        udh_total = min(len(ud), 1 + udhl)
        concat = _parse_udh_concat(ud[1:udh_total])

    coding = dcs & 0x0C
    text = ""
    data = b""
    if coding == 0x08:
        payload = ud[udh_total:udl] if udl <= len(ud) else ud[udh_total:]
        text = payload.decode("utf-16-be", errors="replace")
    elif coding == 0x04:
        data = bytes(ud[udh_total:udl] if udl <= len(ud) else ud[udh_total:])
    else:
        if tp_udhi and udh_total > 0:
            header_septets = (udh_total * 8 + 6) // 7
            payload_septets = max(0, udl - header_septets)
            text = _gsm7_decode(_unpack_septets(ud, payload_septets, bit_offset=header_septets * 7))
        else:
            text = _gsm7_decode(_unpack_septets(ud, udl, bit_offset=0))

    return {
        "number": number,
        "smsc": smsc,
        "text": text,
        "data": data,
        "timestamp": timestamp,
        "pdu_type": pdu_type,
        "concat": concat,
    }


def _split_gsm7_septets(septets, limit):
    chunks = []
    i = 0
    n = len(septets)
    while i < n:
        end = min(n, i + limit)
        # Never split an escape byte (0x1B) from its following extended char
        if end < n and septets[end - 1] == 0x1B and end - 1 > i:
            end -= 1
        chunks.append(septets[i:end])
        i = end
    return chunks or [[]]


def encode_sms_submit(number, text, data=b"", ref_base=1):
    cleaned = "".join(ch for ch in str(number) if ch.isdigit() or ch == "+")
    if cleaned.startswith("+"):
        toa = 0x91
        digits = cleaned[1:]
    else:
        toa = 0x81
        digits = cleaned
    if not digits or not digits.isdigit():
        raise ValueError("Invalid destination number")
    da = struct.pack("BB", len(digits), toa) + _encode_semi_octets(digits)
    ref = int(ref_base) & 0xFF
    pdus = []

    if data and not text:
        raw = bytes(data)
        dcs = 0x04
        if len(raw) <= 140:
            pdus.append(b"\x00\x01\x00" + da + struct.pack("BBB", 0x00, dcs, len(raw)) + raw)
        else:
            chunks = [raw[i : i + 134] for i in range(0, len(raw), 134)]
            total = len(chunks)
            for idx, ch in enumerate(chunks, 1):
                udh = struct.pack("BBBBBB", 5, 0, 3, ref, total, idx)
                ud = udh + ch
                pdus.append(b"\x00\x41\x00" + da + struct.pack("BBB", 0x00, dcs, len(ud)) + ud)
        return pdus

    septets = _gsm7_encode(str(text))
    if septets is not None:
        dcs = 0x00
        if len(septets) <= 160:
            ud = _pack_septets(septets, fill_bits=0)
            pdus.append(b"\x00\x01\x00" + da + struct.pack("BBB", 0x00, dcs, len(septets)) + ud)
        else:
            chunks = _split_gsm7_septets(septets, 153)
            total = len(chunks)
            for idx, ch in enumerate(chunks, 1):
                udh = struct.pack("BBBBBB", 5, 0, 3, ref, total, idx)
                fill_bits = (7 - (len(udh) * 8) % 7) % 7
                hdr_septets = (len(udh) * 8 + fill_bits) // 7
                udl = hdr_septets + len(ch)
                ud = udh + _pack_septets(ch, fill_bits=fill_bits)
                pdus.append(b"\x00\x41\x00" + da + struct.pack("BBB", 0x00, dcs, udl) + ud)
        return pdus

    # UCS-2 (Cyrillic / emoji / non-GSM-7)
    dcs = 0x08
    raw = str(text).encode("utf-16-be")
    if len(raw) <= 140:
        pdus.append(b"\x00\x01\x00" + da + struct.pack("BBB", 0x00, dcs, len(raw)) + raw)
    else:
        chunks = [raw[i : i + 134] for i in range(0, len(raw), 134)]
        total = len(chunks)
        for idx, ch in enumerate(chunks, 1):
            udh = struct.pack("BBBBBB", 5, 0, 3, ref, total, idx)
            ud = udh + ch
            pdus.append(b"\x00\x41\x00" + da + struct.pack("BBB", 0x00, dcs, len(ud)) + ud)
    return pdus

# ModemManager Call enums
MM_CALL_STATE_UNKNOWN = 0
MM_CALL_STATE_DIALING = 1
MM_CALL_STATE_RINGING_OUT = 2
MM_CALL_STATE_RINGING_IN = 3
MM_CALL_STATE_ACTIVE = 4
MM_CALL_STATE_HELD = 5
MM_CALL_STATE_WAITING = 6
MM_CALL_STATE_TERMINATED = 7

MM_CALL_REASON_UNKNOWN = 0
MM_CALL_REASON_OUTGOING_STARTED = 1
MM_CALL_REASON_INCOMING_NEW = 2
MM_CALL_REASON_ACCEPTED = 3
MM_CALL_REASON_TERMINATED = 4
MM_CALL_REASON_REFUSED_OR_BUSY = 5
MM_CALL_REASON_ERROR = 6

MM_CALL_DIR_UNKNOWN = 0
MM_CALL_DIR_INCOMING = 1
MM_CALL_DIR_OUTGOING = 2

# QMI VOICE (svc=9) enums
QMI_SVC_VOICE = 9
QMI_VOICE_IND_REGISTER = 0x0003
QMI_VOICE_DIAL_CALL = 0x0020
QMI_VOICE_END_CALL = 0x0021
QMI_VOICE_ANSWER_CALL = 0x0022
QMI_VOICE_BURST_DTMF = 0x0028
QMI_VOICE_START_CONT_DTMF = 0x0029
QMI_VOICE_STOP_CONT_DTMF = 0x002A
QMI_VOICE_ALL_CALL_STATUS_IND = 0x002E
QMI_VOICE_GET_ALL_CALL_INFO = 0x002F
QMI_VOICE_MANAGE_CALLS = 0x0031

QMI_SUPS_END_ALL = 0x08
QMI_SUPS_RELEASE_SPECIFIED = 0x09

QMI_CALL_DIR_MO = 0x01
QMI_CALL_DIR_MT = 0x02

# ModemManager Location enums
MM_LOC_SOURCE_NONE = 0
MM_LOC_SOURCE_3GPP_LAC_CI = 1 << 0
MM_LOC_SOURCE_GPS_RAW = 1 << 1
MM_LOC_SOURCE_GPS_NMEA = 1 << 2
MM_LOC_CAPS = MM_LOC_SOURCE_GPS_RAW | MM_LOC_SOURCE_GPS_NMEA

# QMI LOC (svc=16) enums
QMI_SVC_LOC = 16
QMI_LOC_REG_EVENTS = 0x0021
QMI_LOC_START = 0x0022
QMI_LOC_STOP = 0x0023
QMI_LOC_EVENT_POSITION_REPORT_IND = 0x0024
QMI_LOC_EVENT_GNSS_SV_INFO_IND = 0x0025
QMI_LOC_EVENT_NMEA_IND = 0x0026
QMI_LOC_EVENT_ENGINE_STATE_IND = 0x0027
QMI_LOC_INJECT_UTC_TIME = 0x0038
QMI_LOC_SET_NMEA_TYPES = 0x003E
QMI_LOC_SET_OPERATION_MODE = 0x004A

QMI_LOC_EVENT_MASK = 0x0107  # POS | SV_INFO | NMEA | ENGINE_STATE
QMI_LOC_NMEA_TYPES_ALL_STD = 0x0000001F  # GGA | RMC | GSV | GSA | VTG
QMI_LOC_SESSION_ID = 1

def qmi_voice_state_to_mm(qstate, qdir):
    if qstate in (0x01, 0x04):  # ORIGINATION, CC_IN_PROGRESS
        return MM_CALL_STATE_DIALING
    if qstate == 0x05:  # ALERTING
        return MM_CALL_STATE_RINGING_OUT if qdir == QMI_CALL_DIR_MO else MM_CALL_STATE_RINGING_IN
    if qstate in (0x02, 0x0A, 0x0B):  # INCOMING, SETUP, PRE_ALERTING
        return MM_CALL_STATE_RINGING_IN
    if qstate == 0x03:  # CONVERSATION
        return MM_CALL_STATE_ACTIVE
    if qstate == 0x06:  # HOLD
        return MM_CALL_STATE_HELD
    if qstate == 0x07:  # WAITING
        return MM_CALL_STATE_WAITING
    if qstate in (0x08, 0x09):  # DISCONNECTING, END
        return MM_CALL_STATE_TERMINATED
    return MM_CALL_STATE_UNKNOWN

def qmi_voice_dir_to_mm(qdir):
    if qdir == QMI_CALL_DIR_MO:
        return MM_CALL_DIR_OUTGOING
    if qdir == QMI_CALL_DIR_MT:
        return MM_CALL_DIR_INCOMING
    return MM_CALL_DIR_UNKNOWN

PROTECTED_PARTS = ("sdd14", "sde12", "sde13", "sde14", "sde2")
PROTECTED_RO_ZERO_PARTS = ("sdf14",)
PROTECTED_DISKS = ("sdd",)
ALL_LUNS = ("sda", "sdb", "sdc", "sdd", "sdf")
_LUN_BASELINE = None

# ModemManager enums
MM_STATE_DISABLED = 3
MM_STATE_ENABLED = 6
MM_STATE_SEARCHING = 7
MM_STATE_REGISTERED = 8
MM_STATE_DISCONNECTING = 9
MM_STATE_CONNECTING = 10
MM_STATE_CONNECTED = 11

MM_STATE_REASON_UNKNOWN = 0
MM_STATE_REASON_USER_REQUESTED = 1

MM_LOCK_NONE = 1
MM_POWER_ON = 3

MM_CAP_GSM_UMTS = 1 << 2
MM_CAP_LTE = 1 << 3
MM_CAPS = MM_CAP_GSM_UMTS | MM_CAP_LTE

MM_MODE_2G = 1 << 1
MM_MODE_3G = 1 << 2
MM_MODE_4G = 1 << 3

MM_TECH_UNKNOWN = 0
MM_TECH_GSM = 1 << 1
MM_TECH_UMTS = 1 << 5
MM_TECH_LTE = 1 << 14
MM_TECH_5GNR = 1 << 15

MM_REG_IDLE = 0
MM_REG_HOME = 1
MM_REG_SEARCHING = 2
MM_REG_DENIED = 3
MM_REG_UNKNOWN = 4
MM_REG_ROAMING = 5

MM_PS_UNKNOWN = 0
MM_PS_DETACHED = 1
MM_PS_ATTACHED = 2

MM_PORT_NET = 2
MM_PORT_QMI = 6

MM_IP_METHOD_UNKNOWN = 0
MM_IP_METHOD_STATIC = 2
MM_IP_FAMILY_IPV4 = 1

MM_SIM_TYPE_PHYSICAL = 1
MM_SIM_ESIM_UNKNOWN = 0
MM_SIM_REMOVABLE = 1

MM_BEARER_TYPE_DEFAULT = 1

RADIO_IF_TO_MM_TECH = {
    4: MM_TECH_GSM,
    5: MM_TECH_UMTS,
    8: MM_TECH_LTE,
    12: MM_TECH_5GNR,
}


def mask_ip(ip_str):
    if not ip_str:
        return None
    parts = ip_str.split(".")
    return ".".join(parts[:3] + ["x"]) if len(parts) == 4 else "<ip>"


def ipv4_le(raw):
    val = struct.unpack_from("<I", raw)[0]
    return socket.inet_ntoa(struct.pack(">I", val))


def run_cmd(args, timeout=15):
    p = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    return p.stdout.strip(), p.stderr.strip(), p.returncode


def check_invariants():
    global _LUN_BASELINE
    for d in PROTECTED_PARTS:
        ro = Path(f"/sys/class/block/{d}/ro").read_text().strip()
        sp = Path(f"/sys/class/block/{d}/stat").read_text().split()
        if ro != "1" or sp[4] != "0" or sp[6] != "0":
            raise RuntimeError(f"Invariant failed on {d}: ro={ro} w={sp[4]} sec={sp[6]}")
    for d in PROTECTED_RO_ZERO_PARTS:
        sp = Path(f"/sys/class/block/{d}/stat").read_text().split()
        if sp[4] != "0" or sp[6] != "0":
            raise RuntimeError(f"Invariant failed on {d}: w={sp[4]} sec={sp[6]}")
    for d in PROTECTED_DISKS:
        ro = Path(f"/sys/class/block/{d}/ro").read_text().strip()
        if ro != "1":
            raise RuntimeError(f"Invariant failed on {d}: ro={ro}")
    cur = {}
    for d in ALL_LUNS:
        sp = Path(f"/sys/block/{d}/stat").read_text().split()
        cur[d] = (int(sp[4]), int(sp[6]))
    if _LUN_BASELINE is None:
        _LUN_BASELINE = cur
    else:
        for d in ALL_LUNS:
            bw, bs = _LUN_BASELINE[d]
            cw, cs = cur[d]
            if cw != bw or cs != bs:
                raise RuntimeError(f"Invariant failed on {d}: delta w={cw - bw} sec={cs - bs}")


def rsrp_to_percent(rsrp):
    if rsrp is None:
        return 0
    pct = int(round((rsrp + 120) * 95 / 40 + 5))
    return max(5, min(100, pct))


class QmiClient:
    def __init__(self):
        self._lock = threading.Lock()
        self._txid = 1
        self._wds_sock = None
        self._wds_ep = None
        self._wds_handle = None
        self._voice_sock = None
        self._voice_ep = None
        self._voice_stop = threading.Event()
        self._voice_thread = None
        self._voice_tx_lock = threading.Lock()
        self._voice_pending = {}
        self._loc_sock = None
        self._loc_ep = None
        self._loc_stop = threading.Event()
        self._loc_thread = None
        self._loc_tx_lock = threading.Lock()
        self._loc_pending = {}
        self._loc_active = False
        self._wms_sock = None
        self._wms_ep = None
        self._wms_stop = threading.Event()
        self._wms_thread = None
        self._wms_tx_lock = threading.Lock()
        self._wms_pending = {}

    def _next_tx(self):
        self._txid = (self._txid % 65000) + 1
        return self._txid

    @staticmethod
    def qrtr_lookup(svc):
        s = socket.socket(AF_QIPCRTR, SOCK_DGRAM)
        s.settimeout(2.0)
        try:
            s.sendto(struct.pack("<IIIIII", 10, svc, 0, 0, 0, 0), (1, 0xFFFFFFFE))
            res = []
            while True:
                try:
                    d, _ = s.recvfrom(4096)
                except socket.timeout:
                    break
                if len(d) < 20:
                    continue
                t, sv, _, n, p = struct.unpack_from("<IIIII", d)
                if t == 4 and sv == 0 and n == 0 and p == 0:
                    break
                if t == 4 and sv == svc:
                    res.append((n, p))
            return res
        finally:
            s.close()

    @staticmethod
    def _qmi_on_sock(s, node, port, msg_id, tlvs=b"", txid=1, timeout=15.0):
        s.sendto(struct.pack("<BHHH", 0x00, txid, msg_id, len(tlvs)) + tlvs, (node, port))
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"QMI 0x{msg_id:04x} timeout")
            s.settimeout(rem)
            d, _ = s.recvfrom(4096)
            if len(d) < 7:
                continue
            ctl, rtx, rmid, rl = struct.unpack_from("<BHHH", d)
            if ctl != 0x02 or rtx != txid or rmid != msg_id:
                continue
            pos = 7
            out = {}
            while pos + 3 <= 7 + rl and pos + 3 <= len(d):
                tt, tl = struct.unpack_from("<BH", d, pos)
                out[tt] = d[pos + 3 : pos + 3 + tl]
                pos += 3 + tl
            return out

    @staticmethod
    def _res_of(out):
        return struct.unpack_from("<HH", out[0x02]) if 0x02 in out and len(out[0x02]) >= 4 else None

    def _qmi_once(self, svc, msg_id, tlvs=b"", timeout=6.0):
        eps = self.qrtr_lookup(svc)
        if not eps:
            raise RuntimeError(f"QRTR service {svc} unavailable")
        node, port = eps[0]
        s = socket.socket(AF_QIPCRTR, SOCK_DGRAM)
        try:
            return self._qmi_on_sock(s, node, port, msg_id, tlvs=tlvs, txid=self._next_tx(), timeout=timeout)
        finally:
            s.close()

    def ensure_ready(self):
        # Wait up to 60s for modem QRTR endpoints (DMS, NAS, UIM, WDS)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if all(self.qrtr_lookup(svc) for svc in (2, 3, 11, 1)):
                break
            time.sleep(0.2)
        else:
            missing = [svc for svc in (2, 3, 11, 1) if not self.qrtr_lookup(svc)]
            raise RuntimeError(f"QRTR services missing after 60s: {missing}")

        with self._lock:
            # 1. DMS mode == ONLINE (0)
            o = self._qmi_once(2, 0x002D)
            mode = o[0x01][0] if 0x01 in o and o[0x01] else None
            if mode != 0:
                self._qmi_once(2, 0x002E, struct.pack("<BHB", 0x01, 1, 0))
                dms_deadline = time.monotonic() + 6.0
                while time.monotonic() < dms_deadline:
                    time.sleep(0.2)
                    o = self._qmi_once(2, 0x002D)
                    mode = o[0x01][0] if 0x01 in o and o[0x01] else None
                    if mode == 0:
                        break
            print(f"berlin-mm: DMS mode={mode}", flush=True)

            # 2. UIM PRIMARY_GW_PROVISIONING ready (state=7)
            uim_deadline = time.monotonic() + 15.0
            uim_activated = False
            gwp = None
            st0 = None
            while True:
                o = self._qmi_once(11, 0x002F)
                gwp, st0, aid0 = self._parse_uim(o)
                if gwp == 0x0000 and st0 == 7:
                    break
                if not uim_activated and gwp == 0xFFFF and st0 != 7 and aid0:
                    t01 = struct.pack("<BHBB", 0x01, 2, 0, 1)
                    t10_val = struct.pack("<BB", 1, len(aid0)) + aid0
                    t10 = struct.pack("<BH", 0x10, len(t10_val)) + t10_val
                    r = self._qmi_once(11, 0x0038, t01 + t10)
                    if self._res_of(r) == (0, 0):
                        uim_activated = True
                if time.monotonic() >= uim_deadline:
                    break
                time.sleep(0.2)
            print(
                f"berlin-mm: UIM gwp={f'0x{gwp:04x}' if gwp is not None else None} app0_state={st0}",
                flush=True,
            )

    @staticmethod
    def _parse_uim(o):
        if 0x10 not in o:
            return None, None, None
        b = o[0x10]
        gwp, _, _, _, nc = struct.unpack_from("<HHHHB", b)
        off = 9
        st0 = None
        aid0 = None
        for ci in range(nc):
            _, _, _, _, _, na = struct.unpack_from("<BBBBBB", b, off)
            off += 6
            for ai in range(na):
                _, ast, _, _, _, _, al = struct.unpack_from("<BBBBBBB", b, off)
                off += 7
                aid = b[off : off + al]
                off += al + 7
                if ci == 0 and ai == 0:
                    st0 = ast
                    aid0 = aid
        return gwp, st0, aid0

    def poll_nas(self):
        with self._lock:
            state = {
                "reg_state": MM_REG_UNKNOWN,
                "ps_state": MM_PS_UNKNOWN,
                "tech": MM_TECH_UNKNOWN,
                "op_code": "",
                "op_name": "",
                "sig_pct": 0,
                "lte_sig": {},
                "registered": False,
                "searching": False,
            }
            try:
                ss = self._qmi_once(3, 0x0024, timeout=4.0)
                if 0x01 in ss and len(ss[0x01]) >= 5:
                    reg, _cs, ps, _ran, nif = struct.unpack_from("<BBBBB", ss[0x01])
                    ifs = list(ss[0x01][5 : 5 + nif])
                    roam = ss[0x10][0] if 0x10 in ss and len(ss[0x10]) >= 1 else 1
                    state["ps_state"] = MM_PS_ATTACHED if ps == 1 else MM_PS_DETACHED
                    if reg == 1:
                        state["registered"] = True
                        state["reg_state"] = MM_REG_HOME if roam == 1 else MM_REG_ROAMING
                    elif reg == 2:
                        state["searching"] = True
                        state["reg_state"] = MM_REG_SEARCHING
                    elif reg == 3:
                        state["reg_state"] = MM_REG_DENIED
                    elif reg == 0:
                        state["reg_state"] = MM_REG_IDLE
                    else:
                        state["reg_state"] = MM_REG_UNKNOWN

                    tech = MM_TECH_UNKNOWN
                    for rif in ifs:
                        tech |= RADIO_IF_TO_MM_TECH.get(rif, 0)
                    state["tech"] = tech

                if 0x12 in ss and len(ss[0x12]) >= 5:
                    mcc, mnc, dlen = struct.unpack_from("<HHB", ss[0x12])
                    raw_name = ss[0x12][5 : 5 + dlen]
                    mnc_fmt = f"{mnc:03d}" if mnc >= 100 else f"{mnc:02d}"
                    if mcc:
                        state["op_code"] = f"{mcc:03d}{mnc_fmt}"
                    if raw_name:
                        state["op_name"] = raw_name.decode("utf-8", errors="replace").strip()

                if not state["op_name"]:
                    try:
                        hn = self._qmi_once(3, 0x0025, timeout=3.0)
                        if 0x01 in hn and len(hn[0x01]) >= 5:
                            hmcc, hmnc, hdlen = struct.unpack_from("<HHB", hn[0x01])
                            hraw = hn[0x01][5 : 5 + hdlen]
                            if not state["op_code"] and hmcc:
                                hmnc_fmt = f"{hmnc:03d}" if hmnc >= 100 else f"{hmnc:02d}"
                                state["op_code"] = f"{hmcc:03d}{hmnc_fmt}"
                            if hraw:
                                state["op_name"] = hraw.decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
            except Exception as exc:
                print(f"berlin-mm: NAS serving sys poll err: {exc}", flush=True)

            try:
                si = self._qmi_once(3, 0x004F, timeout=4.0)
                if 0x14 in si and len(si[0x14]) >= 6:
                    rssi, rsrq, rsrp, snr_x10 = struct.unpack_from("<bbhh", si[0x14])
                    state["sig_pct"] = rsrp_to_percent(rsrp)
                    state["lte_sig"] = {
                        "rssi": Variant("d", float(rssi)),
                        "rsrq": Variant("d", float(rsrq)),
                        "rsrp": Variant("d", float(rsrp)),
                        "snr": Variant("d", round(snr_x10 / 10.0, 1)),
                    }
            except Exception as exc:
                print(f"berlin-mm: NAS sig info poll err: {exc}", flush=True)

            return state

    def start_pdn(self):
        with self._lock:
            if self._wds_handle is not None:
                return self._get_current_settings_locked()

            eps = self.qrtr_lookup(1)
            if not eps:
                raise RuntimeError("WDS QRTR endpoint missing")
            wn, wp = eps[0]
            s = socket.socket(AF_QIPCRTR, SOCK_DGRAM)
            handle = None
            try:
                # 1. Bind mux data port
                t10 = struct.pack("<BHII", 0x10, 8, EP_TYPE, IFACE_ID)
                t11 = struct.pack("<BHB", 0x11, 1, MUX_ID)
                o = self._qmi_on_sock(s, wn, wp, 0x00A2, t10 + t11, txid=self._next_tx())
                r = self._res_of(o)
                if r != (0, 0):
                    raise RuntimeError(f"WDS BIND_MUX_DATA_PORT failed: {r}")

                # 2. IPv4 family preference
                o = self._qmi_on_sock(s, wn, wp, 0x004D, struct.pack("<BHB", 0x01, 1, 4), txid=self._next_tx())
                r = self._res_of(o)
                if r != (0, 0):
                    raise RuntimeError(f"WDS SET_CLIENT_IP_FAMILY_PREF failed: {r}")

                # 3. Start network interface
                for label, tlvs in (
                    (f"profile_idx={PROFILE_IDX}", struct.pack("<BHB", 0x31, 1, PROFILE_IDX)),
                    ("default_ipv4", struct.pack("<BHB", 0x19, 1, 4)),
                ):
                    o = self._qmi_on_sock(s, wn, wp, 0x0020, tlvs, txid=self._next_tx(), timeout=20.0)
                    r = self._res_of(o)
                    if r == (0, 0) and 0x01 in o and len(o[0x01]) >= 4:
                        handle = struct.unpack_from("<I", o[0x01])[0]
                        print(f"berlin-mm: WDS START({label}) OK handle=0x{handle:08x}", flush=True)
                        break
                    ce10 = struct.unpack_from("<H", o[0x10])[0] if 0x10 in o and len(o[0x10]) >= 2 else None
                    print(f"berlin-mm: WDS START({label}) res={r} call_end={ce10}", flush=True)
                if handle is None:
                    raise RuntimeError("WDS START_NETWORK_INTERFACE failed")

                self._wds_sock = s
                self._wds_ep = (wn, wp)
                self._wds_handle = handle
                # Allow Android netmgrd (~120 ms) to finish resetting rmnet_data0 after WDS START
                time.sleep(0.8)
                cfg = {}
                cfg_deadline = time.monotonic() + 4.0
                while time.monotonic() < cfg_deadline:
                    try:
                        cfg = self._get_current_settings_locked()
                        if cfg.get("address"):
                            break
                    except Exception:
                        pass
                    time.sleep(0.15)
                if not cfg.get("address"):
                    raise RuntimeError("WDS GET_CURRENT_SETTINGS returned no IPv4 address")

                # Bring interface up with MTU; NetworkManager applies IPv4/route/DNS from Bearer.Ip4Config
                run_cmd(["ip", "link", "set", "dev", DATA_IFACE, "mtu", str(cfg["mtu"]), "up"])
                print(
                    f"berlin-mm: PDN ready on {DATA_IFACE} addr={mask_ip(cfg['address'])}/{cfg['prefix']} "
                    f"dns_count={len(cfg['dns'])} mtu={cfg['mtu']}",
                    flush=True,
                )
                return cfg
            except Exception:
                if handle is not None:
                    try:
                        self._qmi_on_sock(
                            s, wn, wp, 0x0021, struct.pack("<BHI", 0x01, 4, handle), txid=self._next_tx(), timeout=4.0
                        )
                    except Exception:
                        pass
                s.close()
                self._wds_sock = None
                self._wds_ep = None
                self._wds_handle = None
                raise

    def _get_current_settings_locked(self):
        wn, wp = self._wds_ep
        o = self._qmi_on_sock(
            self._wds_sock,
            wn,
            wp,
            0x002D,
            struct.pack("<BHI", 0x10, 4, 0x0000FFFF),
            txid=self._next_tx(),
        )
        r = self._res_of(o)
        if r != (0, 0):
            raise RuntimeError(f"WDS GET_CURRENT_SETTINGS failed: {r}")
        addr = ipv4_le(o[0x1E]) if 0x1E in o and len(o[0x1E]) >= 4 else ""
        gw = ipv4_le(o[0x20]) if 0x20 in o and len(o[0x20]) >= 4 else ""
        mask = ipv4_le(o[0x21]) if 0x21 in o and len(o[0x21]) >= 4 else ""
        prefix = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen if mask else 32
        dns = []
        if 0x15 in o and len(o[0x15]) >= 4:
            dns.append(ipv4_le(o[0x15]))
        if 0x16 in o and len(o[0x16]) >= 4:
            dns.append(ipv4_le(o[0x16]))
        mtu = struct.unpack_from("<I", o[0x29])[0] if 0x29 in o and len(o[0x29]) >= 4 else 1400
        return {
            "address": addr,
            "prefix": prefix,
            "gateway": gw,
            "dns": dns,
            "mtu": mtu,
        }

    def stop_pdn(self):
        with self._lock:
            if self._wds_sock is None or self._wds_handle is None:
                return
            wn, wp = self._wds_ep
            handle = self._wds_handle
            try:
                o = self._qmi_on_sock(
                    self._wds_sock,
                    wn,
                    wp,
                    0x0021,
                    struct.pack("<BHI", 0x01, 4, handle),
                    txid=self._next_tx(),
                    timeout=5.0,
                )
                print(f"berlin-mm: WDS STOP res={self._res_of(o)}", flush=True)
            except Exception as exc:
                print(f"berlin-mm: WDS STOP err: {exc}", flush=True)
            finally:
                try:
                    self._wds_sock.close()
                except OSError:
                    pass
                self._wds_sock = None
                self._wds_ep = None
                self._wds_handle = None
                run_cmd(["ip", "link", "set", "dev", DATA_IFACE, "down"])


    @staticmethod
    def _parse_voice_tlvs(tlvs, info_tag, num_tag):
        """Parse QMI VOICE 0x002E (0x01/0x10) or 0x002F (0x10/0x11) call info."""
        calls = {}
        if info_tag in tlvs and len(tlvs[info_tag]) >= 1:
            b = tlvs[info_tag]
            count = b[0]
            off = 1
            for _ in range(count):
                if off + 7 > len(b):
                    break
                cid, st, ctype, qdir, mode, mp, als = struct.unpack_from("<BBBBBBB", b, off)
                off += 7
                calls[cid] = {
                    "call_id": cid,
                    "qstate": st,
                    "ctype": ctype,
                    "qdir": qdir,
                    "mode": mode,
                    "multiparty": bool(mp),
                    "als": als,
                    "number": "",
                }
        if num_tag in tlvs and len(tlvs[num_tag]) >= 1:
            b = tlvs[num_tag]
            count = b[0]
            off = 1
            for _ in range(count):
                if off + 3 > len(b):
                    break
                cid, _pi, nlen = struct.unpack_from("<BBB", b, off)
                off += 3
                if off + nlen > len(b):
                    break
                num = b[off : off + nlen].decode("ascii", errors="ignore")
                off += nlen
                if cid in calls:
                    calls[cid]["number"] = num
        return list(calls.values())

    @staticmethod
    def _parse_tlvs_raw(d):
        if len(d) < 7:
            return None, None, None, {}
        ctl, rtx, rmid, rl = struct.unpack_from("<BHHH", d)
        pos = 7
        out = {}
        while pos + 3 <= 7 + rl and pos + 3 <= len(d):
            tt, tl = struct.unpack_from("<BH", d, pos)
            out[tt] = d[pos + 3 : pos + 3 + tl]
            pos += 3 + tl
        return ctl, rtx, rmid, out

    def _voice_qmi(self, msg_id, tlvs=b"", timeout=8.0):
        s = self._voice_sock
        ep = self._voice_ep
        if s is None or ep is None:
            raise RuntimeError("Persistent VOICE QRTR socket not initialized")
        with self._voice_tx_lock:
            txid = self._next_tx()
            ev = threading.Event()
            box = [None]
            self._voice_pending[txid] = (ev, box)
        try:
            s.sendto(struct.pack("<BHHH", 0x00, txid, msg_id, len(tlvs)) + tlvs, ep)
            if not ev.wait(timeout):
                raise TimeoutError(f"QMI VOICE 0x{msg_id:04x} timeout")
            return box[0]
        finally:
            with self._voice_tx_lock:
                self._voice_pending.pop(txid, None)

    def start_voice_indications(self, callback):
        eps = self.qrtr_lookup(QMI_SVC_VOICE)
        if not eps:
            print("berlin-mm: VOICE QRTR endpoint unavailable", flush=True)
            return None
        node, port = eps[0]
        s = socket.socket(AF_QIPCRTR, SOCK_DGRAM)
        self._voice_sock = s
        self._voice_ep = (node, port)
        self._voice_stop.clear()

        def _reader():
            s.settimeout(1.0)
            while not self._voice_stop.is_set():
                try:
                    d, _ = s.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                ctl, rtx, rmid, out = self._parse_tlvs_raw(d)
                if ctl == 0x02:
                    with self._voice_tx_lock:
                        waiter = self._voice_pending.get(rtx)
                    if waiter is not None:
                        ev, box = waiter
                        box[0] = out
                        ev.set()
                elif ctl == 0x04 and rmid == QMI_VOICE_ALL_CALL_STATUS_IND:
                    calls = self._parse_voice_tlvs(out, 0x01, 0x10)
                    for c in calls:
                        print(
                            f"berlin-mm: VOICE IND call_id={c['call_id']} qstate={c['qstate']} "
                            f"dir={c['qdir']} mode={c['mode']} num_len={len(c['number'])}",
                            flush=True,
                        )
                    try:
                        callback(calls)
                    except Exception as exc:
                        print(f"berlin-mm: VOICE IND callback err: {exc}", flush=True)

        th = threading.Thread(target=_reader, name="qmi-voice-ind", daemon=True)
        th.start()
        self._voice_thread = th

        tlvs = b"".join(struct.pack("<BHB", t, 1, 1) for t in (0x10, 0x13, 0x15))
        res = None
        try:
            out = self._voice_qmi(QMI_VOICE_IND_REGISTER, tlvs=tlvs, timeout=5.0)
            res = self._res_of(out)
        except Exception as exc:
            print(f"berlin-mm: VOICE indication register err: {exc}", flush=True)
        print(f"berlin-mm: VOICE indication register res={res}", flush=True)
        return res

    def stop_voice_indications(self):
        self._voice_stop.set()
        if self._voice_sock is not None:
            try:
                self._voice_sock.close()
            except OSError:
                pass
            self._voice_sock = None
            self._voice_ep = None
        with self._voice_tx_lock:
            for ev, _box in self._voice_pending.values():
                ev.set()
            self._voice_pending.clear()
        if self._voice_thread is not None:
            self._voice_thread.join(timeout=2.0)
            self._voice_thread = None

    def _wms_qmi(self, msg_id, tlvs=b"", timeout=15.0):
        s = self._wms_sock
        ep = self._wms_ep
        if s is None or ep is None:
            return self._qmi_once(QMI_SVC_WMS, msg_id, tlvs=tlvs, timeout=timeout)
        with self._wms_tx_lock:
            txid = self._next_tx()
            ev = threading.Event()
            box = [None]
            self._wms_pending[txid] = (ev, box)
        try:
            s.sendto(struct.pack("<BHHH", 0x00, txid, msg_id, len(tlvs)) + tlvs, ep)
            if not ev.wait(timeout):
                raise TimeoutError(f"QMI WMS 0x{msg_id:04x} timeout")
            return box[0]
        finally:
            with self._wms_tx_lock:
                self._wms_pending.pop(txid, None)

    def start_wms_indications(self, callback):
        eps = self.qrtr_lookup(QMI_SVC_WMS)
        if not eps:
            print("berlin-mm: WMS QRTR endpoint unavailable", flush=True)
            return None
        node, port = eps[0]
        s = socket.socket(AF_QIPCRTR, SOCK_DGRAM)
        self._wms_sock = s
        self._wms_ep = (node, port)
        self._wms_stop.clear()

        def _reader():
            s.settimeout(1.0)
            while not self._wms_stop.is_set():
                try:
                    d, _ = s.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                ctl, rtx, rmid, out = self._parse_tlvs_raw(d)
                if ctl == 0x02:
                    with self._wms_tx_lock:
                        waiter = self._wms_pending.get(rtx)
                    if waiter is not None:
                        ev, box = waiter
                        box[0] = out
                        ev.set()
                elif ctl == 0x04 and rmid == QMI_WMS_EVENT_REPORT_IND:
                    if 0x11 in out and len(out[0x11]) >= 8:
                        ack_ind, tx_id, fmt, raw_len = struct.unpack_from("<BIBH", out[0x11], 0)
                        raw_pdu = out[0x11][8 : 8 + raw_len]
                        print(
                            f"berlin-mm: WMS transfer IND fmt={fmt} pdu_len={len(raw_pdu)} ack={ack_ind}",
                            flush=True,
                        )
                        if ack_ind == 0:
                            def _ack(tid=tx_id):
                                try:
                                    self.wms_send_ack(tid)
                                except Exception as exc:
                                    print(f"berlin-mm: WMS SEND_ACK err: {exc}", flush=True)
                            threading.Thread(target=_ack, daemon=True).start()
                        if fmt == QMI_WMS_FORMAT_GW_PP and raw_pdu:
                            try:
                                callback("transfer", None, None, raw_pdu)
                            except Exception as exc:
                                print(f"berlin-mm: WMS transfer callback err: {exc}", flush=True)
                    elif 0x10 in out and len(out[0x10]) >= 5:
                        storage_type, mem_idx = struct.unpack_from("<BI", out[0x10], 0)
                        print(
                            f"berlin-mm: WMS stored IND storage={storage_type} idx={mem_idx}",
                            flush=True,
                        )
                        try:
                            callback("stored", storage_type, mem_idx, None)
                        except Exception as exc:
                            print(f"berlin-mm: WMS stored callback err: {exc}", flush=True)

        th = threading.Thread(target=_reader, name="qmi-wms-ind", daemon=True)
        th.start()
        self._wms_thread = th

        tlvs = struct.pack("<BHB", 0x10, 1, 1)
        res = None
        try:
            out = self._wms_qmi(QMI_WMS_SET_EVENT_REPORT, tlvs=tlvs, timeout=5.0)
            res = self._res_of(out)
        except Exception as exc:
            print(f"berlin-mm: WMS event report register err: {exc}", flush=True)
        print(f"berlin-mm: WMS event report register res={res}", flush=True)
        return res

    def stop_wms_indications(self):
        self._wms_stop.set()
        if self._wms_sock is not None:
            try:
                self._wms_sock.close()
            except OSError:
                pass
            self._wms_sock = None
            self._wms_ep = None
        with self._wms_tx_lock:
            for ev, _box in self._wms_pending.values():
                ev.set()
            self._wms_pending.clear()
        if self._wms_thread is not None:
            self._wms_thread.join(timeout=2.0)
            self._wms_thread = None

    def wms_send_ack(self, tx_id):
        tlvs = struct.pack("<BHIBB", 0x01, 6, int(tx_id) & 0xFFFFFFFF, 0x01, 0x01)
        o = self._wms_qmi(QMI_WMS_SEND_ACK, tlvs=tlvs, timeout=5.0)
        return self._res_of(o)

    def wms_list_messages(self, storage_type):
        tlvs = struct.pack("<BHB", 0x01, 1, int(storage_type)) + struct.pack("<BHB", 0x11, 1, QMI_WMS_MODE_GW)
        o = self._wms_qmi(QMI_WMS_LIST_MESSAGES, tlvs=tlvs, timeout=8.0)
        r = self._res_of(o)
        if r != (0, 0) or 0x01 not in o or len(o[0x01]) < 4:
            return []
        raw = o[0x01]
        (cnt,) = struct.unpack_from("<I", raw, 0)
        items = []
        pos = 4
        for _ in range(cnt):
            if pos + 5 > len(raw):
                break
            mem_idx, tag = struct.unpack_from("<IB", raw, pos)
            items.append((mem_idx, tag))
            pos += 5
        return items

    def wms_raw_read(self, storage_type, mem_idx):
        tlvs = (
            struct.pack("<BHBI", 0x01, 5, int(storage_type), int(mem_idx))
            + struct.pack("<BHB", 0x10, 1, QMI_WMS_MODE_GW)
        )
        o = self._wms_qmi(QMI_WMS_RAW_READ, tlvs=tlvs, timeout=8.0)
        r = self._res_of(o)
        if r != (0, 0) or 0x01 not in o or len(o[0x01]) < 4:
            raise RuntimeError(f"QMI WMS RAW_READ failed: {r}")
        raw = o[0x01]
        tag, fmt, raw_len = struct.unpack_from("<BBH", raw, 0)
        return tag, fmt, raw[4 : 4 + raw_len]

    def wms_raw_send(self, pdu):
        tlvs = struct.pack("<BHBH", 0x01, 3 + len(pdu), QMI_WMS_FORMAT_GW_PP, len(pdu)) + pdu
        o = self._wms_qmi(QMI_WMS_RAW_SEND, tlvs=tlvs, timeout=25.0)
        r = self._res_of(o)
        if r != (0, 0):
            raise RuntimeError(f"QMI WMS RAW_SEND failed: {r}")
        msg_id = struct.unpack_from("<H", o[0x01], 0)[0] if 0x01 in o and len(o[0x01]) >= 2 else 0
        print(f"berlin-mm: WMS RAW_SEND OK pdu_len={len(pdu)} ref={msg_id}", flush=True)
        return msg_id

    def wms_delete(self, storage_type, mem_idx):
        tlvs = (
            struct.pack("<BHB", 0x01, 1, int(storage_type))
            + struct.pack("<BHI", 0x10, 4, int(mem_idx))
            + struct.pack("<BHB", 0x12, 1, QMI_WMS_MODE_GW)
        )
        o = self._wms_qmi(QMI_WMS_DELETE, tlvs=tlvs, timeout=8.0)
        return self._res_of(o)

    def voice_get_all_calls(self):
        o = self._voice_qmi(QMI_VOICE_GET_ALL_CALL_INFO, timeout=4.0)
        r = self._res_of(o)
        if r != (0, 0):
            return []
        return self._parse_voice_tlvs(o, 0x10, 0x11)

    def voice_dial(self, number):
        b = number.encode("ascii")
        tlvs = struct.pack("<BH", 0x01, len(b)) + b
        o = self._voice_qmi(QMI_VOICE_DIAL_CALL, tlvs=tlvs, timeout=10.0)
        r = self._res_of(o)
        cid = o[0x10][0] if 0x10 in o and o[0x10] else None
        print(f"berlin-mm: VOICE DIAL num_len={len(b)} res={r} call_id={cid}", flush=True)
        if r != (0, 0):
            raise RuntimeError(f"QMI VOICE DIAL failed: {r}")
        return cid

    def voice_end(self, call_id):
        cid = int(call_id) & 0xFF
        # 1. Standard END_CALL (0x0021) on the SAME persistent socket that owns the call
        o = self._voice_qmi(QMI_VOICE_END_CALL, tlvs=struct.pack("<BHB", 0x01, 1, cid), timeout=8.0)
        r = self._res_of(o)
        print(f"berlin-mm: VOICE END(0x0021) call_id={cid} res={r}", flush=True)
        if r == (0, 0):
            return r
        # 2. Fallback: MANAGE_CALLS RELEASE_SPECIFIED_CALL (0x0031, svc=0x09)
        tlvs_rel = struct.pack("<BHBBHB", 0x01, 1, QMI_SUPS_RELEASE_SPECIFIED, 0x10, 1, cid)
        o2 = self._voice_qmi(QMI_VOICE_MANAGE_CALLS, tlvs=tlvs_rel, timeout=8.0)
        r2 = self._res_of(o2)
        print(f"berlin-mm: VOICE MANAGE(RELEASE_SPECIFIED) call_id={cid} res={r2}", flush=True)
        if r2 == (0, 0):
            return r2
        # 3. Fallback: MANAGE_CALLS END_ALL_CALLS (0x0031, svc=0x08)
        o3 = self._voice_qmi(QMI_VOICE_MANAGE_CALLS, tlvs=struct.pack("<BHB", 0x01, 1, QMI_SUPS_END_ALL), timeout=8.0)
        r3 = self._res_of(o3)
        print(f"berlin-mm: VOICE MANAGE(END_ALL) call_id={cid} res={r3}", flush=True)
        return r3

    def voice_answer(self, call_id):
        tlvs = struct.pack("<BHB", 0x01, 1, int(call_id) & 0xFF)
        o = self._voice_qmi(QMI_VOICE_ANSWER_CALL, tlvs=tlvs, timeout=8.0)
        r = self._res_of(o)
        print(f"berlin-mm: VOICE ANSWER call_id={call_id} res={r}", flush=True)
        return r

    def voice_burst_dtmf(self, call_id, digits):
        cid = int(call_id) & 0xFF
        valid = [ch for ch in str(digits).upper() if ch in "0123456789*#ABCD"]
        last_res = None
        for ch in valid:
            tlvs_start = struct.pack("<BHBB", 0x01, 2, cid, ord(ch))
            o_start = self._voice_qmi(QMI_VOICE_START_CONT_DTMF, tlvs=tlvs_start, timeout=5.0)
            r_start = self._res_of(o_start)
            time.sleep(0.20)
            tlvs_stop = struct.pack("<BHB", 0x01, 1, cid)
            o_stop = self._voice_qmi(QMI_VOICE_STOP_CONT_DTMF, tlvs=tlvs_stop, timeout=5.0)
            r_stop = self._res_of(o_stop)
            last_res = r_start if r_start != (0, 0) else r_stop
        print(f"berlin-mm: VOICE DTMF(cont) call_id={cid} count={len(valid)} res={last_res}", flush=True)
        return last_res

    def _loc_qmi(self, msg_id, tlvs=b"", timeout=5.0):
        s = self._loc_sock
        ep = self._loc_ep
        if s is None or ep is None:
            raise RuntimeError("LOC QRTR socket not initialized")
        with self._loc_tx_lock:
            txid = self._next_tx()
            ev = threading.Event()
            box = [None]
            self._loc_pending[txid] = (ev, box)
        try:
            s.sendto(struct.pack("<BHHH", 0x00, txid, msg_id, len(tlvs)) + tlvs, ep)
            if not ev.wait(timeout):
                raise TimeoutError(f"QMI LOC 0x{msg_id:04x} timeout")
            return box[0]
        finally:
            with self._loc_tx_lock:
                self._loc_pending.pop(txid, None)

    def loc_start(self, callback, interval_ms=1000):
        if self._loc_active:
            return True
        eps = self.qrtr_lookup(QMI_SVC_LOC)
        if not eps:
            raise RuntimeError("LOC QRTR endpoint unavailable")
        node, port = eps[0]
        s = socket.socket(AF_QIPCRTR, SOCK_DGRAM)
        self._loc_sock = s
        self._loc_ep = (node, port)
        self._loc_stop.clear()
        interval_ms = max(1000, int(interval_ms))

        def _reader():
            s.settimeout(1.0)
            nmea_latest = {}
            nmea_gsv = {}
            nmea_pending = 0
            last_nmea_log = 0.0
            last_sv_log = 0.0
            last_pos_log = 0.0
            last_pos_status = None
            last_gga_qual = None
            last_gga_sats = None

            while not self._loc_stop.is_set():
                try:
                    d, _ = s.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                ctl, rtx, rmid, out = self._parse_tlvs_raw(d)
                if ctl == 0x02:
                    with self._loc_tx_lock:
                        waiter = self._loc_pending.get(rtx)
                    if waiter is not None:
                        ev, box = waiter
                        box[0] = out
                        ev.set()
                    continue
                if ctl != 0x04:
                    continue

                now = time.monotonic()
                if rmid == QMI_LOC_EVENT_NMEA_IND:
                    raw_nmea = out.get(0x01, b"")
                    line = raw_nmea.decode("ascii", errors="ignore").strip()
                    if not line.startswith("$"):
                        continue
                    parts = line.split(",")
                    hdr = parts[0]
                    if hdr.endswith("GSV"):
                        if len(parts) >= 3 and parts[2] == "1":
                            nmea_gsv[hdr] = []
                        nmea_gsv.setdefault(hdr, []).append(line)
                    else:
                        nmea_latest[hdr] = line
                        if hdr.endswith("GGA") and len(parts) >= 8:
                            last_gga_qual = parts[6] or "0"
                            last_gga_sats = parts[7] or "0"
                    nmea_pending += 1
                    if hdr.endswith("RMC") or nmea_pending >= 5:
                        lines = list(nmea_latest.values())
                        for gsv_list in nmea_gsv.values():
                            lines.extend(gsv_list)
                        blob = "\r\n".join(lines) + "\r\n"
                        hdrs = sorted(set(nmea_latest.keys()) | set(nmea_gsv.keys()))
                        nmea_pending = 0
                        if now - last_nmea_log >= 10.0:
                            last_nmea_log = now
                            print(
                                f"berlin-mm: LOC NMEA lines={len(lines)} hdrs={hdrs} "
                                f"gga_fix={last_gga_qual} gga_sats={last_gga_sats}",
                                flush=True,
                            )
                        try:
                            callback("nmea", blob)
                        except Exception as exc:
                            print(f"berlin-mm: LOC NMEA cb err: {exc}", flush=True)

                elif rmid == QMI_LOC_EVENT_POSITION_REPORT_IND:
                    status = out[0x01][0] if 0x01 in out and len(out[0x01]) >= 1 else None
                    hor_unc = (
                        struct.unpack_from("<f", out[0x12])[0]
                        if 0x12 in out and len(out[0x12]) >= 4
                        else None
                    )
                    has_lat_lon = (
                        0x10 in out and len(out[0x10]) >= 8
                        and 0x11 in out and len(out[0x11]) >= 8
                    )
                    valid = False
                    if has_lat_lon and (
                        status == 0
                        or (status == 1 and hor_unc is not None and math.isfinite(hor_unc) and hor_unc < 500.0)
                    ):
                        lat = struct.unpack_from("<d", out[0x10])[0]
                        lon = struct.unpack_from("<d", out[0x11])[0]
                        if math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                            valid = True
                            raw = {
                                "latitude": Variant("d", float(lat)),
                                "longitude": Variant("d", float(lon)),
                            }
                            if 0x16 in out and len(out[0x16]) >= 4:
                                alt = struct.unpack_from("<f", out[0x16])[0]
                                if math.isfinite(alt):
                                    raw["altitude"] = Variant("d", float(alt))
                            if 0x22 in out and len(out[0x22]) >= 8:
                                ts_ms = struct.unpack_from("<Q", out[0x22])[0]
                                if ts_ms > 0:
                                    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
                                    raw["utc-time"] = Variant("s", dt.strftime("%H%M%S.%f")[:-4])
                            try:
                                callback("raw", raw)
                            except Exception as exc:
                                print(f"berlin-mm: LOC POS cb err: {exc}", flush=True)
                    if status != last_pos_status or now - last_pos_log >= 10.0:
                        last_pos_log = now
                        last_pos_status = status
                        unc_s = f"{int(round(hor_unc))}" if hor_unc is not None and math.isfinite(hor_unc) else "none"
                        print(
                            f"berlin-mm: LOC POS status={status} hor_unc_m={unc_s} valid={valid}",
                            flush=True,
                        )

                elif rmid == QMI_LOC_EVENT_GNSS_SV_INFO_IND:
                    if now - last_sv_log >= 10.0:
                        last_sv_log = now
                        sv_cnt = out[0x11][0] if 0x11 in out and len(out[0x11]) >= 1 else 0
                        print(f"berlin-mm: LOC SV count={sv_cnt}", flush=True)

                elif rmid == QMI_LOC_EVENT_ENGINE_STATE_IND:
                    st = struct.unpack_from("<I", out[0x01])[0] if 0x01 in out and len(out[0x01]) >= 4 else None
                    print(f"berlin-mm: LOC ENGINE state={st}", flush=True)

        th = threading.Thread(target=_reader, name="qmi-loc-ind", daemon=True)
        th.start()
        self._loc_thread = th

        try:
            r_reg = self._res_of(self._loc_qmi(QMI_LOC_REG_EVENTS, struct.pack("<BHQ", 0x01, 8, QMI_LOC_EVENT_MASK)))
            r_nmea = self._res_of(self._loc_qmi(QMI_LOC_SET_NMEA_TYPES, struct.pack("<BHI", 0x01, 4, QMI_LOC_NMEA_TYPES_ALL_STD)))
            r_mode = self._res_of(self._loc_qmi(QMI_LOC_SET_OPERATION_MODE, struct.pack("<BHI", 0x01, 4, 1)))
            utc_ms = int(time.time() * 1000)
            r_utc = self._res_of(
                self._loc_qmi(
                    QMI_LOC_INJECT_UTC_TIME,
                    struct.pack("<BHQ", 0x01, 8, utc_ms) + struct.pack("<BHI", 0x02, 4, 5000),
                )
            )
            start_tlvs = (
                struct.pack("<BHB", 0x01, 1, QMI_LOC_SESSION_ID)
                + struct.pack("<BHI", 0x10, 4, 1)
                + struct.pack("<BHI", 0x11, 4, 3)
                + struct.pack("<BHI", 0x12, 4, 1)
                + struct.pack("<BHI", 0x13, 4, interval_ms)
            )
            r_start = self._res_of(self._loc_qmi(QMI_LOC_START, start_tlvs))
            print(
                f"berlin-mm: LOC START interval_ms={interval_ms} reg={r_reg} nmea={r_nmea} "
                f"mode={r_mode} utc={r_utc} start={r_start}",
                flush=True,
            )
            if r_start != (0, 0):
                raise RuntimeError(f"QMI LOC START failed: {r_start}")
            self._loc_active = True
            return True
        except Exception:
            self.loc_stop()
            raise

    def loc_stop(self):
        was_active = self._loc_active
        self._loc_active = False
        if was_active and self._loc_sock is not None and self._loc_ep is not None:
            try:
                r = self._res_of(self._loc_qmi(QMI_LOC_STOP, struct.pack("<BHB", 0x01, 1, QMI_LOC_SESSION_ID), timeout=4.0))
                print(f"berlin-mm: LOC STOP res={r}", flush=True)
            except Exception as exc:
                print(f"berlin-mm: LOC STOP err: {exc}", flush=True)
        self._loc_stop.set()
        if self._loc_sock is not None:
            try:
                self._loc_sock.close()
            except OSError:
                pass
            self._loc_sock = None
            self._loc_ep = None
        with self._loc_tx_lock:
            for ev, _box in self._loc_pending.values():
                ev.set()
            self._loc_pending.clear()
        if self._loc_thread is not None:
            self._loc_thread.join(timeout=2.0)
            self._loc_thread = None

def _update_props(iface, updates):
    changed = {}
    for k, v in updates.items():
        old = iface.props.get(k)
        if old is None or old.signature != v.signature or old.value != v.value:
            iface.props[k] = v
            changed[k] = v.value
    if changed:
        iface.emit_properties_changed(changed)


class MMSimInterface(ServiceInterface):
    def __init__(self):
        super().__init__("org.freedesktop.ModemManager1.Sim")
        self.props = {
            "Active": Variant("b", True),
            "SimIdentifier": Variant("s", "berlin-sim0"),
            "Imsi": Variant("s", ""),
            "Eid": Variant("s", ""),
            "OperatorIdentifier": Variant("s", ""),
            "OperatorName": Variant("s", ""),
            "EmergencyNumbers": Variant("as", ["112", "911"]),
            "PreferredNetworks": Variant("a(su)", []),
            "Gid1": Variant("ay", b""),
            "Gid2": Variant("ay", b""),
            "SimType": Variant("u", MM_SIM_TYPE_PHYSICAL),
            "EsimStatus": Variant("u", MM_SIM_ESIM_UNKNOWN),
            "Removability": Variant("u", MM_SIM_REMOVABLE),
        }

    @dbus_property(access=PropertyAccess.READ)
    def Active(self) -> "b":
        return self.props["Active"].value

    @dbus_property(access=PropertyAccess.READ)
    def SimIdentifier(self) -> "s":
        return self.props["SimIdentifier"].value

    @dbus_property(access=PropertyAccess.READ)
    def Imsi(self) -> "s":
        return self.props["Imsi"].value

    @dbus_property(access=PropertyAccess.READ)
    def Eid(self) -> "s":
        return self.props["Eid"].value

    @dbus_property(access=PropertyAccess.READ)
    def OperatorIdentifier(self) -> "s":
        return self.props["OperatorIdentifier"].value

    @dbus_property(access=PropertyAccess.READ)
    def OperatorName(self) -> "s":
        return self.props["OperatorName"].value

    @dbus_property(access=PropertyAccess.READ)
    def EmergencyNumbers(self) -> "as":
        return self.props["EmergencyNumbers"].value

    @dbus_property(access=PropertyAccess.READ)
    def PreferredNetworks(self) -> "a(su)":
        return self.props["PreferredNetworks"].value

    @dbus_property(access=PropertyAccess.READ)
    def Gid1(self) -> "ay":
        return self.props["Gid1"].value

    @dbus_property(access=PropertyAccess.READ)
    def Gid2(self) -> "ay":
        return self.props["Gid2"].value

    @dbus_property(access=PropertyAccess.READ)
    def SimType(self) -> "u":
        return self.props["SimType"].value

    @dbus_property(access=PropertyAccess.READ)
    def EsimStatus(self) -> "u":
        return self.props["EsimStatus"].value

    @dbus_property(access=PropertyAccess.READ)
    def Removability(self) -> "u":
        return self.props["Removability"].value

    @method()
    def SendPin(self, pin: "s"):
        pass

    @method()
    def SendPuk(self, puk: "s", pin: "s"):
        pass

    @method()
    def EnablePin(self, pin: "s", enabled: "b"):
        pass

    @method()
    def ChangePin(self, old_pin: "s", new_pin: "s"):
        pass

    @method()
    def SetPreferredNetworks(self, preferred_networks: "a(su)"):
        pass


class MMBearerInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1.Bearer")
        self.manager = manager
        self.props = {
            "Interface": Variant("s", DATA_IFACE),
            "Connected": Variant("b", False),
            "Suspended": Variant("b", False),
            "Multiplexed": Variant("b", False),
            "Ip4Config": Variant("a{sv}", {"method": Variant("u", MM_IP_METHOD_UNKNOWN)}),
            "Ip6Config": Variant("a{sv}", {"method": Variant("u", MM_IP_METHOD_UNKNOWN)}),
            "ReloadStatsSupported": Variant("b", False),
            "IpTimeout": Variant("u", 20),
            "BearerType": Variant("u", MM_BEARER_TYPE_DEFAULT),
            "Properties": Variant(
                "a{sv}",
                {
                    "apn": Variant("s", ""),
                    "ip-type": Variant("u", MM_IP_FAMILY_IPV4),
                },
            ),
        }

    @dbus_property(access=PropertyAccess.READ)
    def Interface(self) -> "s":
        return self.props["Interface"].value

    @dbus_property(access=PropertyAccess.READ)
    def Connected(self) -> "b":
        return self.props["Connected"].value

    @dbus_property(access=PropertyAccess.READ)
    def Suspended(self) -> "b":
        return self.props["Suspended"].value

    @dbus_property(access=PropertyAccess.READ)
    def Multiplexed(self) -> "b":
        return self.props["Multiplexed"].value

    @dbus_property(access=PropertyAccess.READ)
    def Ip4Config(self) -> "a{sv}":
        return self.props["Ip4Config"].value

    @dbus_property(access=PropertyAccess.READ)
    def Ip6Config(self) -> "a{sv}":
        return self.props["Ip6Config"].value

    @dbus_property(access=PropertyAccess.READ)
    def ReloadStatsSupported(self) -> "b":
        return self.props["ReloadStatsSupported"].value

    @dbus_property(access=PropertyAccess.READ)
    def IpTimeout(self) -> "u":
        return self.props["IpTimeout"].value

    @dbus_property(access=PropertyAccess.READ)
    def BearerType(self) -> "u":
        return self.props["BearerType"].value

    @dbus_property(access=PropertyAccess.READ)
    def Properties(self) -> "a{sv}":
        return self.props["Properties"].value

    @method()
    async def Connect(self):
        await self.manager.connect_bearer(None)

    @method()
    async def Disconnect(self):
        await self.manager.disconnect_bearer()


class MMModemInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1.Modem")
        self.manager = manager
        self.props = {
            "Sim": Variant("o", SIM_PATH),
            "SimSlots": Variant("ao", [SIM_PATH]),
            "PrimarySimSlot": Variant("u", 1),
            "Bearers": Variant("ao", []),
            "SupportedCapabilities": Variant("au", [MM_CAPS]),
            "CurrentCapabilities": Variant("u", MM_CAPS),
            "MaxBearers": Variant("u", 1),
            "MaxActiveBearers": Variant("u", 1),
            "MaxActiveMultiplexedBearers": Variant("u", 1),
            "Manufacturer": Variant("s", "Motorola"),
            "Model": Variant("s", "Edge 20 (berlin)"),
            "Revision": Variant("s", "QMI-QRTR"),
            "CarrierConfiguration": Variant("s", ""),
            "CarrierConfigurationRevision": Variant("s", ""),
            "HardwareRevision": Variant("s", "SM7325"),
            "DeviceIdentifier": Variant("s", "berlin-qmi-0"),
            "Device": Variant("s", "berlin-qmi-0"),
            "Physdev": Variant("s", "/sys/class/net/rmnet_ipa0"),
            "Drivers": Variant("as", ["rmnet_ipa"]),
            "Plugin": Variant("s", "berlin-qmi"),
            "PrimaryPort": Variant("s", "qrtr0"),
            "Ports": Variant("a(su)", [["qrtr0", MM_PORT_QMI], [DATA_IFACE, MM_PORT_NET]]),
            "EquipmentIdentifier": Variant("s", ""),
            "UnlockRequired": Variant("u", MM_LOCK_NONE),
            "UnlockRetries": Variant("a{uu}", {}),
            "State": Variant("i", MM_STATE_ENABLED),
            "StateFailedReason": Variant("u", 0),
            "AccessTechnologies": Variant("u", MM_TECH_UNKNOWN),
            "SignalQuality": Variant("(ub)", [0, False]),
            "OwnNumbers": Variant("as", []),
            "PowerState": Variant("u", MM_POWER_ON),
            "SupportedModes": Variant(
                "a(uu)",
                [
                    [MM_MODE_2G | MM_MODE_3G | MM_MODE_4G, 0],
                    [MM_MODE_2G | MM_MODE_3G | MM_MODE_4G, MM_MODE_4G],
                    [MM_MODE_2G | MM_MODE_3G, MM_MODE_3G],
                    [MM_MODE_2G, 0],
                ],
            ),
            "CurrentModes": Variant("(uu)", [MM_MODE_2G | MM_MODE_3G | MM_MODE_4G, MM_MODE_4G]),
            "SupportedBands": Variant("au", []),
            "CurrentBands": Variant("au", []),
            "SupportedIpFamilies": Variant("u", MM_IP_FAMILY_IPV4),
        }

    def set_state(self, new_state, reason=MM_STATE_REASON_UNKNOWN):
        old_state = self.props["State"].value
        if old_state != new_state:
            self.props["State"] = Variant("i", new_state)
            self.emit_properties_changed({"State": new_state})
            self.StateChanged(old_state, new_state, reason)

    @dbus_signal()
    def StateChanged(self, old, new, reason) -> "iiu":
        return [int(old), int(new), int(reason)]

    @method()
    async def Enable(self, enable: "b"):
        await self.manager.set_enabled(bool(enable))

    @method()
    def ListBearers(self) -> "ao":
        return list(self.props["Bearers"].value)

    @method()
    async def CreateBearer(self, properties: "a{sv}") -> "o":
        return await self.manager.ensure_bearer(properties)

    @method()
    async def DeleteBearer(self, path: "o"):
        if path == BEARER_PATH:
            await self.manager.delete_bearer()

    @method()
    def Reset(self):
        pass

    @method()
    def FactoryReset(self, code: "s"):
        pass

    @method()
    def SetPowerState(self, state: "u"):
        pass

    @method()
    def SetCurrentCapabilities(self, capabilities: "u"):
        pass

    @method()
    def SetCurrentModes(self, modes: "(uu)"):
        pass

    @method()
    def SetCurrentBands(self, bands: "au"):
        pass

    @method()
    def SetPrimarySimSlot(self, sim_slot: "u"):
        pass

    @method()
    def GetCellInfo(self) -> "aa{sv}":
        return []

    @method()
    def Command(self, cmd: "s", timeout: "u") -> "s":
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def Sim(self) -> "o":
        return self.props["Sim"].value

    @dbus_property(access=PropertyAccess.READ)
    def SimSlots(self) -> "ao":
        return self.props["SimSlots"].value

    @dbus_property(access=PropertyAccess.READ)
    def PrimarySimSlot(self) -> "u":
        return self.props["PrimarySimSlot"].value

    @dbus_property(access=PropertyAccess.READ)
    def Bearers(self) -> "ao":
        return self.props["Bearers"].value

    @dbus_property(access=PropertyAccess.READ)
    def SupportedCapabilities(self) -> "au":
        return self.props["SupportedCapabilities"].value

    @dbus_property(access=PropertyAccess.READ)
    def CurrentCapabilities(self) -> "u":
        return self.props["CurrentCapabilities"].value

    @dbus_property(access=PropertyAccess.READ)
    def MaxBearers(self) -> "u":
        return self.props["MaxBearers"].value

    @dbus_property(access=PropertyAccess.READ)
    def MaxActiveBearers(self) -> "u":
        return self.props["MaxActiveBearers"].value

    @dbus_property(access=PropertyAccess.READ)
    def MaxActiveMultiplexedBearers(self) -> "u":
        return self.props["MaxActiveMultiplexedBearers"].value

    @dbus_property(access=PropertyAccess.READ)
    def Manufacturer(self) -> "s":
        return self.props["Manufacturer"].value

    @dbus_property(access=PropertyAccess.READ)
    def Model(self) -> "s":
        return self.props["Model"].value

    @dbus_property(access=PropertyAccess.READ)
    def Revision(self) -> "s":
        return self.props["Revision"].value

    @dbus_property(access=PropertyAccess.READ)
    def CarrierConfiguration(self) -> "s":
        return self.props["CarrierConfiguration"].value

    @dbus_property(access=PropertyAccess.READ)
    def CarrierConfigurationRevision(self) -> "s":
        return self.props["CarrierConfigurationRevision"].value

    @dbus_property(access=PropertyAccess.READ)
    def HardwareRevision(self) -> "s":
        return self.props["HardwareRevision"].value

    @dbus_property(access=PropertyAccess.READ)
    def DeviceIdentifier(self) -> "s":
        return self.props["DeviceIdentifier"].value

    @dbus_property(access=PropertyAccess.READ)
    def Device(self) -> "s":
        return self.props["Device"].value

    @dbus_property(access=PropertyAccess.READ)
    def Physdev(self) -> "s":
        return self.props["Physdev"].value

    @dbus_property(access=PropertyAccess.READ)
    def Drivers(self) -> "as":
        return self.props["Drivers"].value

    @dbus_property(access=PropertyAccess.READ)
    def Plugin(self) -> "s":
        return self.props["Plugin"].value

    @dbus_property(access=PropertyAccess.READ)
    def PrimaryPort(self) -> "s":
        return self.props["PrimaryPort"].value

    @dbus_property(access=PropertyAccess.READ)
    def Ports(self) -> "a(su)":
        return self.props["Ports"].value

    @dbus_property(access=PropertyAccess.READ)
    def EquipmentIdentifier(self) -> "s":
        return self.props["EquipmentIdentifier"].value

    @dbus_property(access=PropertyAccess.READ)
    def UnlockRequired(self) -> "u":
        return self.props["UnlockRequired"].value

    @dbus_property(access=PropertyAccess.READ)
    def UnlockRetries(self) -> "a{uu}":
        return self.props["UnlockRetries"].value

    @dbus_property(access=PropertyAccess.READ)
    def State(self) -> "i":
        return self.props["State"].value

    @dbus_property(access=PropertyAccess.READ)
    def StateFailedReason(self) -> "u":
        return self.props["StateFailedReason"].value

    @dbus_property(access=PropertyAccess.READ)
    def AccessTechnologies(self) -> "u":
        return self.props["AccessTechnologies"].value

    @dbus_property(access=PropertyAccess.READ)
    def SignalQuality(self) -> "(ub)":
        return self.props["SignalQuality"].value

    @dbus_property(access=PropertyAccess.READ)
    def OwnNumbers(self) -> "as":
        return self.props["OwnNumbers"].value

    @dbus_property(access=PropertyAccess.READ)
    def PowerState(self) -> "u":
        return self.props["PowerState"].value

    @dbus_property(access=PropertyAccess.READ)
    def SupportedModes(self) -> "a(uu)":
        return self.props["SupportedModes"].value

    @dbus_property(access=PropertyAccess.READ)
    def CurrentModes(self) -> "(uu)":
        return self.props["CurrentModes"].value

    @dbus_property(access=PropertyAccess.READ)
    def SupportedBands(self) -> "au":
        return self.props["SupportedBands"].value

    @dbus_property(access=PropertyAccess.READ)
    def CurrentBands(self) -> "au":
        return self.props["CurrentBands"].value

    @dbus_property(access=PropertyAccess.READ)
    def SupportedIpFamilies(self) -> "u":
        return self.props["SupportedIpFamilies"].value


class MMModem3gppInterface(ServiceInterface):
    def __init__(self):
        super().__init__("org.freedesktop.ModemManager1.Modem.Modem3gpp")
        self.props = {
            "Imei": Variant("s", ""),
            "RegistrationState": Variant("u", MM_REG_UNKNOWN),
            "OperatorCode": Variant("s", ""),
            "OperatorName": Variant("s", ""),
            "EnabledFacilityLocks": Variant("u", 0),
            "SubscriptionState": Variant("u", 0),
            "EpsUeModeOperation": Variant("u", 0),
            "Pco": Variant("a(ubay)", []),
            "InitialEpsBearer": Variant("o", "/"),
            "InitialEpsBearerSettings": Variant("a{sv}", {}),
            "PacketServiceState": Variant("u", MM_PS_UNKNOWN),
            "Nr5gRegistrationSettings": Variant(
                "a{sv}",
                {
                    "mico-mode": Variant("u", 0),
                    "dtx-cycle": Variant("u", 0),
                },
            ),
        }

    @method()
    def Register(self, operator_id: "s"):
        pass

    @method()
    def Scan(self) -> "aa{sv}":
        return []

    @method()
    def SetEpsUeModeOperation(self, mode: "u"):
        pass

    @method()
    def SetInitialEpsBearerSettings(self, settings: "a{sv}"):
        pass

    @method()
    def SetNr5gRegistrationSettings(self, settings: "a{sv}"):
        pass

    @method()
    def DisableFacilityLock(self, properties: "(us)"):
        pass

    @method()
    def SetCarrierLock(self, data: "ay"):
        pass

    @method()
    def SetPacketServiceState(self, state: "u"):
        pass

    @dbus_property(access=PropertyAccess.READ)
    def Imei(self) -> "s":
        return self.props["Imei"].value

    @dbus_property(access=PropertyAccess.READ)
    def RegistrationState(self) -> "u":
        return self.props["RegistrationState"].value

    @dbus_property(access=PropertyAccess.READ)
    def OperatorCode(self) -> "s":
        return self.props["OperatorCode"].value

    @dbus_property(access=PropertyAccess.READ)
    def OperatorName(self) -> "s":
        return self.props["OperatorName"].value

    @dbus_property(access=PropertyAccess.READ)
    def EnabledFacilityLocks(self) -> "u":
        return self.props["EnabledFacilityLocks"].value

    @dbus_property(access=PropertyAccess.READ)
    def SubscriptionState(self) -> "u":
        return self.props["SubscriptionState"].value

    @dbus_property(access=PropertyAccess.READ)
    def EpsUeModeOperation(self) -> "u":
        return self.props["EpsUeModeOperation"].value

    @dbus_property(access=PropertyAccess.READ)
    def Pco(self) -> "a(ubay)":
        return self.props["Pco"].value

    @dbus_property(access=PropertyAccess.READ)
    def InitialEpsBearer(self) -> "o":
        return self.props["InitialEpsBearer"].value

    @dbus_property(access=PropertyAccess.READ)
    def InitialEpsBearerSettings(self) -> "a{sv}":
        return self.props["InitialEpsBearerSettings"].value

    @dbus_property(access=PropertyAccess.READ)
    def PacketServiceState(self) -> "u":
        return self.props["PacketServiceState"].value

    @dbus_property(access=PropertyAccess.READ)
    def Nr5gRegistrationSettings(self) -> "a{sv}":
        return self.props["Nr5gRegistrationSettings"].value


class MMModemSimpleInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1.Modem.Simple")
        self.manager = manager

    @method()
    async def Connect(self, properties: "a{sv}") -> "o":
        await self.manager.ensure_bearer(properties)
        await self.manager.connect_bearer(properties)
        return BEARER_PATH

    @method()
    async def Disconnect(self, bearer: "o"):
        if bearer in ("/", BEARER_PATH):
            await self.manager.disconnect_bearer()

    @method()
    def GetStatus(self) -> "a{sv}":
        return self.manager.simple_status()


class MMModemSignalInterface(ServiceInterface):
    def __init__(self):
        super().__init__("org.freedesktop.ModemManager1.Modem.Signal")
        self.props = {
            "Rate": Variant("u", 5),
            "RssiThreshold": Variant("u", 0),
            "ErrorRateThreshold": Variant("b", False),
            "Cdma": Variant("a{sv}", {}),
            "Evdo": Variant("a{sv}", {}),
            "Gsm": Variant("a{sv}", {}),
            "Umts": Variant("a{sv}", {}),
            "Lte": Variant("a{sv}", {}),
            "Nr5g": Variant("a{sv}", {}),
        }

    @method()
    def Setup(self, rate: "u"):
        _update_props(self, {"Rate": Variant("u", int(rate))})

    @method()
    def SetupThresholds(self, settings: "a{sv}"):
        pass

    @dbus_property(access=PropertyAccess.READ)
    def Rate(self) -> "u":
        return self.props["Rate"].value

    @dbus_property(access=PropertyAccess.READ)
    def RssiThreshold(self) -> "u":
        return self.props["RssiThreshold"].value

    @dbus_property(access=PropertyAccess.READ)
    def ErrorRateThreshold(self) -> "b":
        return self.props["ErrorRateThreshold"].value

    @dbus_property(access=PropertyAccess.READ)
    def Cdma(self) -> "a{sv}":
        return self.props["Cdma"].value

    @dbus_property(access=PropertyAccess.READ)
    def Evdo(self) -> "a{sv}":
        return self.props["Evdo"].value

    @dbus_property(access=PropertyAccess.READ)
    def Gsm(self) -> "a{sv}":
        return self.props["Gsm"].value

    @dbus_property(access=PropertyAccess.READ)
    def Umts(self) -> "a{sv}":
        return self.props["Umts"].value

    @dbus_property(access=PropertyAccess.READ)
    def Lte(self) -> "a{sv}":
        return self.props["Lte"].value

    @dbus_property(access=PropertyAccess.READ)
    def Nr5g(self) -> "a{sv}":
        return self.props["Nr5g"].value


VOICEMMODE1_VSID = 297816064  # 0x11C05000
DROIDIAN_UID = 32011
AUDIO_CGROUP_FREEZE = Path("/sys/fs/cgroup/system.slice/berlin-audio-persist.service/cgroup.freeze")


class VoiceAudioController:
    def __init__(self):
        self.voice_audio_active = False

    @staticmethod
    def _thaw_audio():
        try:
            if AUDIO_CGROUP_FREEZE.is_file() and AUDIO_CGROUP_FREEZE.read_text().strip() == "1":
                AUDIO_CGROUP_FREEZE.write_text("0")
                time.sleep(0.15)
                print("berlin-mm: thawed berlin-audio-persist cgroup", flush=True)
        except Exception as exc:
            print(f"berlin-mm: thaw audio err: {exc}", flush=True)

    @staticmethod
    def _run_as_droidian(args, timeout=6.0):
        env = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/home/droidian",
            "USER": "droidian",
            "LOGNAME": "droidian",
            "XDG_RUNTIME_DIR": f"/run/user/{DROIDIAN_UID}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{DROIDIAN_UID}/bus",
        }
        return subprocess.run(
            list(args),
            user=DROIDIAN_UID,
            group=DROIDIAN_UID,
            extra_groups=[29, 1005],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )

    @classmethod
    def _pulse_set_parameters(cls, param_str):
        # Peer-to-peer PulseAudio D-Bus socket (no Hello() handshake).
        # NEVER call get_parameters("all_call_states") — Qualcomm HAL FORTIFY crash!
        py_code = (
            "import sys, dbus;"
            f"c = dbus.connection.Connection('unix:path=/run/user/{DROIDIAN_UID}/pulse/dbus-socket');"
            "m = dbus.lowlevel.MethodCallMessage(destination=None, "
            "path='/org/sailfishos/audiosystempassthrough', "
            "interface='org.SailfishOS.AudioSystemPassthrough', "
            "method='set_parameters');"
            "m.append(sys.argv[1], signature='s');"
            "c.send_message_with_reply_and_block(m, 5.0)"
        )
        res = cls._run_as_droidian(["python3", "-c", py_code, param_str], timeout=7.0)
        if res.returncode != 0:
            print(f"berlin-mm: pulse set_parameters({param_str}) rc={res.returncode} err={res.stderr.strip()}", flush=True)
        else:
            print(f"berlin-mm: pulse set_parameters({param_str}) OK", flush=True)

    @classmethod
    def _active_port_for(cls, kind, target_name):
        res = cls._run_as_droidian(["pactl", "list", kind], timeout=5.0)
        if res.returncode != 0:
            return None
        in_target = False
        for line in res.stdout.splitlines():
            s = line.strip()
            if s.startswith("Name: "):
                in_target = (s.split("Name: ", 1)[1].strip() == target_name)
            elif in_target and s.startswith("Active Port: "):
                return s.split("Active Port: ", 1)[1].strip()
        return None

    @classmethod
    def _fix_phantom_headset(cls, target_sink_port):
        try:
            sink_port = cls._active_port_for("sinks", "sink.primary_output")
            if sink_port == "output-wired_headset":
                cls._run_as_droidian(["pactl", "set-sink-port", "sink.primary_output", target_sink_port], timeout=5.0)
                print(f"berlin-mm: audio sink route output-wired_headset -> {target_sink_port}", flush=True)
            src_port = cls._active_port_for("sources", "source.primary_input")
            if src_port == "input-wired_headset":
                cls._run_as_droidian(["pactl", "set-source-port", "source.primary_input", "input-builtin_mic"], timeout=5.0)
                print("berlin-mm: audio source route input-wired_headset -> input-builtin_mic", flush=True)
        except Exception as exc:
            print(f"berlin-mm: fix_phantom_headset err: {exc}", flush=True)

    @classmethod
    def _get_call_mode(cls):
        try:
            res = cls._run_as_droidian([
                "gdbus", "call", "--session",
                "--dest", "org.mobian_project.CallAudio",
                "--object-path", "/org/mobian_project/CallAudio",
                "--method", "org.freedesktop.DBus.Properties.Get",
                "org.mobian_project.CallAudio", "AudioMode",
            ], timeout=4.0)
            if res.returncode == 0:
                s = res.stdout
                if "uint32 1" in s:
                    return 1
                if "uint32 0" in s:
                    return 0
        except Exception:
            pass
        return None

    @classmethod
    def _select_call_mode(cls, mode):
        res = cls._run_as_droidian([
            "gdbus", "call", "--session",
            "--dest", "org.mobian_project.CallAudio",
            "--object-path", "/org/mobian_project/CallAudio",
            "--method", "org.mobian_project.CallAudio.SelectMode", str(int(mode)),
        ], timeout=8.0)
        if res.returncode != 0:
            print(f"berlin-mm: CallAudio.SelectMode({mode}) rc={res.returncode} err={res.stderr.strip()}", flush=True)
        else:
            print(f"berlin-mm: CallAudio.SelectMode({mode}) OK {res.stdout.strip()}", flush=True)

    def on_ringing(self):
        self._thaw_audio()

    def _wait_for_call_mode(self, target, timeout_s):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._get_call_mode() == target:
                return True
            time.sleep(0.2)
        return self._get_call_mode() == target

    def start_voice_audio(self):
        if self.voice_audio_active:
            return
        self._thaw_audio()
        # Let gnome-calls finish its own SelectMode(1) without racing callaudiod.
        if not self._wait_for_call_mode(1, 1.5):
            self._select_call_mode(1)
            time.sleep(0.25)
        self._fix_phantom_headset("output-earpiece")
        self._pulse_set_parameters(f"vsid={VOICEMMODE1_VSID};call_state=2")
        self.voice_audio_active = True
        print("berlin-mm: voice audio ON (VOICEMMODE1)", flush=True)

    def maintain_voice_audio(self):
        if not self.voice_audio_active:
            return
        self._thaw_audio()
        self._fix_phantom_headset("output-earpiece")

    def stop_voice_audio(self):
        if not self.voice_audio_active:
            return
        try:
            self._thaw_audio()
            try:
                self._pulse_set_parameters(f"vsid={VOICEMMODE1_VSID};call_state=1")
            except (FileNotFoundError, PermissionError, OSError, subprocess.SubprocessError) as exc:
                print(f"berlin-mm: stop_voice_audio set_parameters skipped: {exc}", flush=True)
            try:
                # Let gnome-calls finish its own SelectMode(0) without racing callaudiod.
                if not self._wait_for_call_mode(0, 0.8):
                    self._select_call_mode(0)
            except (FileNotFoundError, PermissionError, OSError, subprocess.SubprocessError) as exc:
                print(f"berlin-mm: stop_voice_audio SelectMode(0) skipped: {exc}", flush=True)
            try:
                self._fix_phantom_headset("output-speaker")
            except (FileNotFoundError, PermissionError, OSError, subprocess.SubprocessError) as exc:
                print(f"berlin-mm: stop_voice_audio route skipped: {exc}", flush=True)
        finally:
            self.voice_audio_active = False
            print("berlin-mm: voice audio OFF", flush=True)


class MMCallInterface(ServiceInterface):
    def __init__(self, manager, obj_path, number, direction, qmi_call_id=None):
        super().__init__("org.freedesktop.ModemManager1.Call")
        self.manager = manager
        self.obj_path = obj_path
        self.qmi_call_id = qmi_call_id
        self.props = {
            "State": Variant("i", MM_CALL_STATE_UNKNOWN),
            "StateReason": Variant("i", MM_CALL_REASON_UNKNOWN),
            "Direction": Variant("i", int(direction)),
            "Number": Variant("s", str(number or "")),
            "Multiparty": Variant("b", False),
            "AudioPort": Variant("s", ""),
            "AudioFormat": Variant("a{sv}", {}),
            "DtmfToneDuration": Variant("u", 0),
        }

    def set_state(self, new_state, reason=MM_CALL_REASON_UNKNOWN):
        old_state = self.props["State"].value
        old_reason = self.props["StateReason"].value
        if old_state != new_state or old_reason != reason:
            self.props["State"] = Variant("i", int(new_state))
            self.props["StateReason"] = Variant("i", int(reason))
            self.emit_properties_changed({"State": int(new_state), "StateReason": int(reason)})
            if old_state != new_state:
                self.StateChanged(int(old_state), int(new_state), int(reason))

    @dbus_signal()
    def DtmfReceived(self, dtmf) -> "s":
        return str(dtmf)

    @dbus_signal()
    def StateChanged(self, old, new, reason) -> "iiu":
        return [int(old), int(new), int(reason)]

    @method()
    async def Start(self):
        await self.manager.start_call(self.obj_path)

    @method()
    async def Accept(self):
        await self.manager.accept_call(self.obj_path)

    @method()
    def Deflect(self, number: "s"):
        pass

    @method()
    def JoinMultiparty(self):
        pass

    @method()
    def LeaveMultiparty(self):
        pass

    @method()
    async def Hangup(self):
        await self.manager.hangup_call(self.obj_path)

    @method()
    async def SendDtmf(self, dtmf: "s"):
        await self.manager.send_dtmf(self.obj_path, dtmf)

    @dbus_property(access=PropertyAccess.READ)
    def State(self) -> "i":
        return self.props["State"].value

    @dbus_property(access=PropertyAccess.READ)
    def StateReason(self) -> "i":
        return self.props["StateReason"].value

    @dbus_property(access=PropertyAccess.READ)
    def Direction(self) -> "i":
        return self.props["Direction"].value

    @dbus_property(access=PropertyAccess.READ)
    def Number(self) -> "s":
        return self.props["Number"].value

    @dbus_property(access=PropertyAccess.READ)
    def Multiparty(self) -> "b":
        return self.props["Multiparty"].value

    @dbus_property(access=PropertyAccess.READ)
    def AudioPort(self) -> "s":
        return self.props["AudioPort"].value

    @dbus_property(access=PropertyAccess.READ)
    def AudioFormat(self) -> "a{sv}":
        return self.props["AudioFormat"].value

    @dbus_property(access=PropertyAccess.READ)
    def DtmfToneDuration(self) -> "u":
        return self.props["DtmfToneDuration"].value


class MMModemVoiceInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1.Modem.Voice")
        self.manager = manager
        self.props = {
            "Calls": Variant("ao", []),
            "EmergencyOnly": Variant("b", False),
        }

    @dbus_signal()
    def CallAdded(self, path) -> "o":
        return str(path)

    @dbus_signal()
    def CallDeleted(self, path) -> "o":
        return str(path)

    @method()
    def ListCalls(self) -> "ao":
        return list(self.props["Calls"].value)

    @method()
    async def DeleteCall(self, path: "o"):
        await self.manager.delete_call(path)

    @method()
    async def CreateCall(self, properties: "a{sv}") -> "o":
        return await self.manager.create_call(properties)

    @method()
    def HoldAndAccept(self):
        pass

    @method()
    async def HangupAndAccept(self):
        await self.manager.hangup_all_calls()

    @method()
    async def HangupAll(self):
        await self.manager.hangup_all_calls()

    @method()
    def Transfer(self):
        pass

    @method()
    def CallWaitingSetup(self, enable: "b"):
        pass

    @method()
    def CallWaitingQuery(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Calls(self) -> "ao":
        return self.props["Calls"].value

    @dbus_property(access=PropertyAccess.READ)
    def EmergencyOnly(self) -> "b":
        return self.props["EmergencyOnly"].value


class MMSmsInterface(ServiceInterface):
    def __init__(self, manager, obj_path, number="", text="", data=b"", smsc="", state=MM_SMS_STATE_UNKNOWN,
                 pdu_type=MM_SMS_PDU_TYPE_UNKNOWN, timestamp="", storage=MM_SMS_STORAGE_UNKNOWN,
                 delivery_report=False, msg_ref=0, storage_refs=None):
        super().__init__("org.freedesktop.ModemManager1.Sms")
        self.manager = manager
        self.obj_path = obj_path
        self.storage_refs = list(storage_refs or [])
        self.props = {
            "State": Variant("u", int(state)),
            "PduType": Variant("u", int(pdu_type)),
            "Number": Variant("s", str(number)),
            "Text": Variant("s", str(text)),
            "Data": Variant("ay", bytes(data)),
            "SMSC": Variant("s", str(smsc)),
            "Validity": Variant("(uv)", [0, Variant("u", 0)]),
            "Class": Variant("i", -1),
            "TeleserviceId": Variant("u", 0),
            "ServiceCategory": Variant("u", 0),
            "DeliveryReportRequest": Variant("b", bool(delivery_report)),
            "MessageReference": Variant("u", int(msg_ref)),
            "Timestamp": Variant("s", str(timestamp)),
            "DischargeTimestamp": Variant("s", ""),
            "DeliveryState": Variant("u", MM_SMS_DELIVERY_STATE_UNKNOWN),
            "Storage": Variant("u", int(storage)),
        }

    def set_state(self, state):
        _update_props(self, {"State": Variant("u", int(state))})

    @method()
    async def Send(self):
        await self.manager.send_sms(self)

    @method()
    def Store(self, storage: "u"):
        _update_props(self, {"Storage": Variant("u", int(storage)), "State": Variant("u", MM_SMS_STATE_STORED)})

    @dbus_property(access=PropertyAccess.READ)
    def State(self) -> "u":
        return self.props["State"].value

    @dbus_property(access=PropertyAccess.READ)
    def PduType(self) -> "u":
        return self.props["PduType"].value

    @dbus_property(access=PropertyAccess.READ)
    def Number(self) -> "s":
        return self.props["Number"].value

    @dbus_property(access=PropertyAccess.READ)
    def Text(self) -> "s":
        return self.props["Text"].value

    @dbus_property(access=PropertyAccess.READ)
    def Data(self) -> "ay":
        return self.props["Data"].value

    @dbus_property(access=PropertyAccess.READ)
    def SMSC(self) -> "s":
        return self.props["SMSC"].value

    @dbus_property(access=PropertyAccess.READ)
    def Validity(self) -> "(uv)":
        return self.props["Validity"].value

    @dbus_property(access=PropertyAccess.READ)
    def Class(self) -> "i":
        return self.props["Class"].value

    @dbus_property(access=PropertyAccess.READ)
    def TeleserviceId(self) -> "u":
        return self.props["TeleserviceId"].value

    @dbus_property(access=PropertyAccess.READ)
    def ServiceCategory(self) -> "u":
        return self.props["ServiceCategory"].value

    @dbus_property(access=PropertyAccess.READ)
    def DeliveryReportRequest(self) -> "b":
        return self.props["DeliveryReportRequest"].value

    @dbus_property(access=PropertyAccess.READ)
    def MessageReference(self) -> "u":
        return self.props["MessageReference"].value

    @dbus_property(access=PropertyAccess.READ)
    def Timestamp(self) -> "s":
        return self.props["Timestamp"].value

    @dbus_property(access=PropertyAccess.READ)
    def DischargeTimestamp(self) -> "s":
        return self.props["DischargeTimestamp"].value

    @dbus_property(access=PropertyAccess.READ)
    def DeliveryState(self) -> "u":
        return self.props["DeliveryState"].value

    @dbus_property(access=PropertyAccess.READ)
    def Storage(self) -> "u":
        return self.props["Storage"].value


class MMModemMessagingInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1.Modem.Messaging")
        self.manager = manager
        self.props = {
            "Messages": Variant("ao", []),
            "SupportedStorages": Variant("au", [MM_SMS_STORAGE_SM, MM_SMS_STORAGE_ME]),
            "DefaultStorage": Variant("u", MM_SMS_STORAGE_ME),
        }

    @dbus_signal()
    def Added(self, path, received) -> "ob":
        return [str(path), bool(received)]

    @dbus_signal()
    def Deleted(self, path) -> "o":
        return str(path)

    @method()
    def List(self) -> "ao":
        return list(self.props["Messages"].value)

    @method()
    async def Delete(self, path: "o"):
        await self.manager.delete_sms(str(path))

    @method()
    async def Create(self, properties: "a{sv}") -> "o":
        return await self.manager.create_sms(properties)

    @dbus_property(access=PropertyAccess.READ)
    def Messages(self) -> "ao":
        return self.props["Messages"].value

    @dbus_property(access=PropertyAccess.READ)
    def SupportedStorages(self) -> "au":
        return self.props["SupportedStorages"].value

    @dbus_property(access=PropertyAccess.READ)
    def DefaultStorage(self) -> "u":
        return self.props["DefaultStorage"].value


class MMModemLocationInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1.Modem.Location")
        self.manager = manager
        self.props = {
            "Capabilities": Variant("u", MM_LOC_CAPS),
            "SupportedAssistanceData": Variant("u", 0),
            "Enabled": Variant("u", MM_LOC_SOURCE_NONE),
            "SignalsLocation": Variant("b", False),
            "Location": Variant("a{uv}", {}),
            "SuplServer": Variant("s", ""),
            "AssistanceDataServers": Variant("as", []),
            "GpsRefreshRate": Variant("u", 1),
        }

    @method()
    async def Setup(self, sources: "u", signal_location: "b"):
        await self.manager.setup_location(int(sources), bool(signal_location))

    @method()
    def GetLocation(self) -> "a{uv}":
        return dict(self.props["Location"].value)

    @method()
    def SetSuplServer(self, supl: "s"):
        _update_props(self, {"SuplServer": Variant("s", str(supl))})

    @method()
    def InjectAssistanceData(self, data: "ay"):
        pass

    @method()
    async def SetGpsRefreshRate(self, rate: "u"):
        await self.manager.set_gps_refresh_rate(int(rate))

    @dbus_property(access=PropertyAccess.READ)
    def Capabilities(self) -> "u":
        return self.props["Capabilities"].value

    @dbus_property(access=PropertyAccess.READ)
    def SupportedAssistanceData(self) -> "u":
        return self.props["SupportedAssistanceData"].value

    @dbus_property(access=PropertyAccess.READ)
    def Enabled(self) -> "u":
        return self.props["Enabled"].value

    @dbus_property(access=PropertyAccess.READ)
    def SignalsLocation(self) -> "b":
        return self.props["SignalsLocation"].value

    @dbus_property(access=PropertyAccess.READ)
    def Location(self) -> "a{uv}":
        return self.props["Location"].value

    @dbus_property(access=PropertyAccess.READ)
    def SuplServer(self) -> "s":
        return self.props["SuplServer"].value

    @dbus_property(access=PropertyAccess.READ)
    def AssistanceDataServers(self) -> "as":
        return self.props["AssistanceDataServers"].value

    @dbus_property(access=PropertyAccess.READ)
    def GpsRefreshRate(self) -> "u":
        return self.props["GpsRefreshRate"].value


class MMRootInterface(ServiceInterface):
    def __init__(self, manager):
        super().__init__("org.freedesktop.ModemManager1")
        self.manager = manager

    @dbus_property(access=PropertyAccess.READ)
    def Version(self) -> "s":
        return "1.22.0"

    @method()
    def ScanDevices(self):
        pass

    @method()
    def SetLogging(self, level: "s"):
        pass

    @method()
    def ReportKernelEvent(self, properties: "a{sv}"):
        pass

    @method()
    def InhibitDevice(self, uid: "s", inhibit: "b"):
        pass


class BerlinMMManager:
    def __init__(self, bus):
        self.bus = bus
        self.qmi = QmiClient()
        self.enabled = True
        self.connected = False
        self.bearer_exported = False
        self.conn_lock = asyncio.Lock()
        self.last_nas = {
            "reg_state": MM_REG_UNKNOWN,
            "ps_state": MM_PS_UNKNOWN,
            "tech": MM_TECH_UNKNOWN,
            "op_code": "",
            "op_name": "",
            "sig_pct": 0,
            "lte_sig": {},
            "registered": False,
            "searching": False,
        }

        self.root_iface = MMRootInterface(self)
        self.sim_iface = MMSimInterface()
        self.modem_iface = MMModemInterface(self)
        self.m3gpp_iface = MMModem3gppInterface()
        self.simple_iface = MMModemSimpleInterface(self)
        self.signal_iface = MMModemSignalInterface()
        self.bearer_iface = MMBearerInterface(self)
        self.voice_iface = MMModemVoiceInterface(self)
        self.messaging_iface = MMModemMessagingInterface(self)
        self.location_iface = MMModemLocationInterface(self)
        self.sms_map = {}
        self._next_sms_idx = 0
        self._sms_ref = 1
        self._concat_buf = {}
        self.sms_lock = asyncio.Lock()
        self.loc_lock = asyncio.Lock()
        self._loc_loop = None
        self._loc_nmea = None
        self._loc_raw = None
        self.calls = {}  # obj_path -> MMCallInterface
        self._next_call_idx = 0
        self.voice_lock = asyncio.Lock()
        self.voice_audio = VoiceAudioController()
        self._audio_lock = asyncio.Lock()

    def export_all(self):
        self.bus.export(MM_ROOT, self.root_iface)
        self.bus.export(MODEM_PATH, self.modem_iface)
        self.bus.export(MODEM_PATH, self.m3gpp_iface)
        self.bus.export(MODEM_PATH, self.simple_iface)
        self.bus.export(MODEM_PATH, self.signal_iface)
        self.bus.export(MODEM_PATH, self.voice_iface)
        self.bus.export(MODEM_PATH, self.messaging_iface)
        self.bus.export(MODEM_PATH, self.location_iface)
        self.bus.export(SIM_PATH, self.sim_iface)

    def apply_nas(self, nas):
        self.last_nas = nas
        _update_props(
            self.sim_iface,
            {
                "OperatorIdentifier": Variant("s", nas["op_code"]),
                "OperatorName": Variant("s", nas["op_name"]),
            },
        )
        _update_props(
            self.m3gpp_iface,
            {
                "RegistrationState": Variant("u", nas["reg_state"]),
                "PacketServiceState": Variant("u", nas["ps_state"]),
                "OperatorCode": Variant("s", nas["op_code"]),
                "OperatorName": Variant("s", nas["op_name"]),
            },
        )
        _update_props(
            self.signal_iface,
            {
                "Lte": Variant("a{sv}", nas["lte_sig"]),
            },
        )
        _update_props(
            self.modem_iface,
            {
                "AccessTechnologies": Variant("u", nas["tech"]),
                "SignalQuality": Variant("(ub)", [nas["sig_pct"], nas["sig_pct"] > 0]),
            },
        )
        if not self.connected:
            if not self.enabled:
                self.modem_iface.set_state(MM_STATE_DISABLED)
            elif nas["registered"]:
                self.modem_iface.set_state(MM_STATE_REGISTERED)
            elif nas["searching"]:
                self.modem_iface.set_state(MM_STATE_SEARCHING)
            else:
                self.modem_iface.set_state(MM_STATE_ENABLED)

    def simple_status(self):
        nas = self.last_nas
        return {
            "state": Variant("u", max(0, self.modem_iface.props["State"].value)),
            "signal-quality": Variant("(ub)", [nas["sig_pct"], nas["sig_pct"] > 0]),
            "current-bands": Variant("au", []),
            "access-technologies": Variant("u", nas["tech"]),
            "m3gpp-registration-state": Variant("u", nas["reg_state"]),
            "m3gpp-operator-code": Variant("s", nas["op_code"]),
            "m3gpp-operator-name": Variant("s", nas["op_name"]),
        }

    async def ensure_bearer(self, properties=None):
        if properties is not None:
            merged = dict(self.bearer_iface.props["Properties"].value)
            for k, v in properties.items():
                if isinstance(v, Variant):
                    merged[k] = v
            merged.setdefault("ip-type", Variant("u", MM_IP_FAMILY_IPV4))
            _update_props(self.bearer_iface, {"Properties": Variant("a{sv}", merged)})
        if not self.bearer_exported:
            self.bus.export(BEARER_PATH, self.bearer_iface)
            self.bearer_exported = True
            _update_props(self.modem_iface, {"Bearers": Variant("ao", [BEARER_PATH])})
        return BEARER_PATH

    async def delete_bearer(self):
        if self.connected:
            await self.disconnect_bearer()
        if self.bearer_exported:
            self.bus.unexport(BEARER_PATH, self.bearer_iface)
            self.bearer_exported = False
            _update_props(self.modem_iface, {"Bearers": Variant("ao", [])})

    async def set_enabled(self, enable):
        async with self.conn_lock:
            self.enabled = enable
            if not enable:
                if self.connected:
                    self.modem_iface.set_state(MM_STATE_DISCONNECTING, MM_STATE_REASON_USER_REQUESTED)
                    await asyncio.to_thread(self.qmi.stop_pdn)
                    self.connected = False
                    _update_props(
                        self.bearer_iface,
                        {
                            "Connected": Variant("b", False),
                            "Ip4Config": Variant("a{sv}", {"method": Variant("u", MM_IP_METHOD_UNKNOWN)}),
                        },
                    )
                self.modem_iface.set_state(MM_STATE_DISABLED, MM_STATE_REASON_USER_REQUESTED)
                print("berlin-mm: modem disabled", flush=True)
            else:
                target = MM_STATE_REGISTERED if self.last_nas["registered"] else MM_STATE_ENABLED
                self.modem_iface.set_state(target, MM_STATE_REASON_USER_REQUESTED)
                print(f"berlin-mm: modem enabled (state={target})", flush=True)

    async def connect_bearer(self, properties=None):
        async with self.conn_lock:
            await self.ensure_bearer(properties)
            if self.connected:
                return
            self.enabled = True
            self.modem_iface.set_state(MM_STATE_CONNECTING, MM_STATE_REASON_USER_REQUESTED)
            try:
                cfg = await asyncio.to_thread(self.qmi.start_pdn)
            except Exception as exc:
                target = MM_STATE_REGISTERED if self.last_nas["registered"] else MM_STATE_ENABLED
                self.modem_iface.set_state(target, MM_STATE_REASON_UNKNOWN)
                print(f"berlin-mm: connect failed: {exc}", flush=True)
                raise

            ip4 = {
                "method": Variant("u", MM_IP_METHOD_STATIC),
                "address": Variant("s", cfg["address"]),
                "prefix": Variant("u", int(cfg["prefix"])),
                "mtu": Variant("u", int(cfg["mtu"])),
            }
            if cfg.get("gateway"):
                ip4["gateway"] = Variant("s", cfg["gateway"])
            if len(cfg["dns"]) >= 1:
                ip4["dns1"] = Variant("s", cfg["dns"][0])
            if len(cfg["dns"]) >= 2:
                ip4["dns2"] = Variant("s", cfg["dns"][1])

            _update_props(
                self.bearer_iface,
                {
                    "Interface": Variant("s", DATA_IFACE),
                    "Connected": Variant("b", True),
                    "Ip4Config": Variant("a{sv}", ip4),
                },
            )
            self.connected = True
            self.modem_iface.set_state(MM_STATE_CONNECTED, MM_STATE_REASON_USER_REQUESTED)
            print("berlin-mm: bearer connected", flush=True)

    async def disconnect_bearer(self):
        async with self.conn_lock:
            if not self.connected:
                return
            self.modem_iface.set_state(MM_STATE_DISCONNECTING, MM_STATE_REASON_USER_REQUESTED)
            await asyncio.to_thread(self.qmi.stop_pdn)
            self.connected = False
            _update_props(
                self.bearer_iface,
                {
                    "Connected": Variant("b", False),
                    "Ip4Config": Variant("a{sv}", {"method": Variant("u", MM_IP_METHOD_UNKNOWN)}),
                },
            )
            if not self.enabled:
                target = MM_STATE_DISABLED
            elif self.last_nas["registered"]:
                target = MM_STATE_REGISTERED
            else:
                target = MM_STATE_ENABLED
            self.modem_iface.set_state(target, MM_STATE_REASON_USER_REQUESTED)
            print("berlin-mm: bearer disconnected", flush=True)


    def _build_location_dict(self):
        enabled = self.location_iface.props["Enabled"].value
        out = {}
        if (enabled & MM_LOC_SOURCE_GPS_RAW) and self._loc_raw is not None:
            out[MM_LOC_SOURCE_GPS_RAW] = Variant("a{sv}", self._loc_raw)
        if (enabled & MM_LOC_SOURCE_GPS_NMEA) and self._loc_nmea:
            out[MM_LOC_SOURCE_GPS_NMEA] = Variant("s", self._loc_nmea)
        return out

    def apply_location_event(self, kind, payload):
        """Must run on the asyncio event loop thread."""
        if kind == "nmea":
            self._loc_nmea = payload
        elif kind == "raw":
            self._loc_raw = payload
        enabled = self.location_iface.props["Enabled"].value
        if (kind == "nmea" and not (enabled & MM_LOC_SOURCE_GPS_NMEA)) or (
            kind == "raw" and not (enabled & MM_LOC_SOURCE_GPS_RAW)
        ):
            return
        loc_dict = self._build_location_dict()
        self.location_iface.props["Location"] = Variant("a{uv}", loc_dict)
        if self.location_iface.props["SignalsLocation"].value:
            self.location_iface.emit_properties_changed({"Location": loc_dict})

    def _on_loc_ind(self, kind, payload):
        if self._loc_loop is not None:
            self._loc_loop.call_soon_threadsafe(self.apply_location_event, kind, payload)

    async def setup_location(self, sources, signal_location):
        async with self.loc_lock:
            eff = int(sources) & MM_LOC_CAPS
            print(
                f"berlin-mm: Location.Setup req=0x{int(sources):x} eff=0x{eff:x} signal={bool(signal_location)}",
                flush=True,
            )
            self._loc_loop = asyncio.get_running_loop()
            if eff == 0:
                await asyncio.to_thread(self.qmi.loc_stop)
                self._loc_nmea = None
                self._loc_raw = None
                self.location_iface.props["Location"] = Variant("a{uv}", {})
                _update_props(
                    self.location_iface,
                    {
                        "Enabled": Variant("u", MM_LOC_SOURCE_NONE),
                        "SignalsLocation": Variant("b", bool(signal_location)),
                    },
                )
                self.location_iface.emit_properties_changed({"Location": {}})
                return

            rate = max(1, int(self.location_iface.props["GpsRefreshRate"].value))
            if not self.qmi._loc_active:
                await asyncio.to_thread(self.qmi.loc_start, self._on_loc_ind, rate * 1000)

            _update_props(
                self.location_iface,
                {
                    "Enabled": Variant("u", eff),
                    "SignalsLocation": Variant("b", bool(signal_location)),
                },
            )
            loc_dict = self._build_location_dict()
            self.location_iface.props["Location"] = Variant("a{uv}", loc_dict)
            if signal_location and loc_dict:
                self.location_iface.emit_properties_changed({"Location": loc_dict})

    async def set_gps_refresh_rate(self, rate):
        async with self.loc_lock:
            new_rate = max(1, int(rate))
            old_rate = int(self.location_iface.props["GpsRefreshRate"].value)
            _update_props(self.location_iface, {"GpsRefreshRate": Variant("u", new_rate)})
            if self.qmi._loc_active and new_rate != old_rate:
                self._loc_loop = asyncio.get_running_loop()
                await asyncio.to_thread(self.qmi.loc_stop)
                await asyncio.to_thread(self.qmi.loc_start, self._on_loc_ind, new_rate * 1000)

    def _publish_calls_list(self):
        paths = list(self.calls.keys())
        _update_props(self.voice_iface, {"Calls": Variant("ao", paths)})

    async def create_call(self, properties):
        async with self.voice_lock:
            num_v = properties.get("number")
            number = num_v.value if isinstance(num_v, Variant) else str(num_v or "")
            path = f"{CALL_PREFIX}{self._next_call_idx}"
            self._next_call_idx += 1
            call = MMCallInterface(self, path, number, MM_CALL_DIR_OUTGOING, qmi_call_id=None)
            self.calls[path] = call
            self.bus.export(path, call)
            self._publish_calls_list()
            self.voice_iface.CallAdded(path)
            print(f"berlin-mm: CallAdded path={path} dir=OUT num_len={len(number)}", flush=True)
            return path

    async def start_call(self, path):
        async with self.voice_lock:
            call = self.calls.get(path)
            if not call:
                raise RuntimeError("Call not found")
            number = call.props["Number"].value
            call.set_state(MM_CALL_STATE_DIALING, MM_CALL_REASON_OUTGOING_STARTED)
            self._schedule_audio_sync()
            try:
                cid = await asyncio.to_thread(self.qmi.voice_dial, number)
                if cid is not None:
                    call.qmi_call_id = cid
            except Exception as exc:
                print(f"berlin-mm: start_call err: {exc}", flush=True)
                call.set_state(MM_CALL_STATE_TERMINATED, MM_CALL_REASON_ERROR)
                self._schedule_audio_sync()
                raise

    async def accept_call(self, path):
        async with self.voice_lock:
            call = self.calls.get(path)
            if not call or call.qmi_call_id is None:
                raise RuntimeError("Call not ready")
            await asyncio.to_thread(self.qmi.voice_answer, call.qmi_call_id)
            call.set_state(MM_CALL_STATE_ACTIVE, MM_CALL_REASON_ACCEPTED)
            self._schedule_audio_sync()

    async def hangup_call(self, path):
        async with self.voice_lock:
            call = self.calls.get(path)
            if not call:
                return
            if call.qmi_call_id is not None:
                res = await asyncio.to_thread(self.qmi.voice_end, call.qmi_call_id)
                if res != (0, 0):
                    print(f"berlin-mm: hangup_call failed on modem res={res}; keeping real state", flush=True)
                    return
            call.set_state(MM_CALL_STATE_TERMINATED, MM_CALL_REASON_TERMINATED)
            self._schedule_audio_sync()

    async def hangup_all_calls(self):
        for path in list(self.calls.keys()):
            call = self.calls.get(path)
            if call and call.props["State"].value != MM_CALL_STATE_TERMINATED:
                await self.hangup_call(path)

    async def delete_call(self, path):
        async with self.voice_lock:
            call = self.calls.pop(path, None)
            if call is None:
                return
            if call.props["State"].value not in (MM_CALL_STATE_UNKNOWN, MM_CALL_STATE_TERMINATED):
                if call.qmi_call_id is not None:
                    try:
                        await asyncio.to_thread(self.qmi.voice_end, call.qmi_call_id)
                    except Exception:
                        pass
                call.set_state(MM_CALL_STATE_TERMINATED, MM_CALL_REASON_TERMINATED)
            self.bus.unexport(path, call)
            self._publish_calls_list()
            self.voice_iface.CallDeleted(path)
            self._schedule_audio_sync()
            print(f"berlin-mm: CallDeleted path={path}", flush=True)

    async def send_dtmf(self, path, digits):
        call = self.calls.get(path)
        if not call or call.qmi_call_id is None:
            return
        await asyncio.to_thread(self.qmi.voice_burst_dtmf, call.qmi_call_id, digits)

    def apply_voice_calls(self, qmi_calls):
        """Must run on the asyncio event loop thread."""
        seen_cids = set()
        for c in qmi_calls:
            cid = c["call_id"]
            seen_cids.add(cid)
            mm_state = qmi_voice_state_to_mm(c["qstate"], c["qdir"])
            mm_dir = qmi_voice_dir_to_mm(c["qdir"])
            # Match by qmi_call_id first, then unbound outgoing call
            call = next((x for x in self.calls.values() if x.qmi_call_id == cid), None)
            if call is None and mm_dir == MM_CALL_DIR_OUTGOING:
                call = next(
                    (
                        x
                        for x in self.calls.values()
                        if x.qmi_call_id is None
                        and x.props["Direction"].value == MM_CALL_DIR_OUTGOING
                        and x.props["State"].value != MM_CALL_STATE_TERMINATED
                    ),
                    None,
                )
                if call is not None:
                    call.qmi_call_id = cid
            if call is None and mm_state != MM_CALL_STATE_TERMINATED:
                path = f"{CALL_PREFIX}{self._next_call_idx}"
                self._next_call_idx += 1
                call = MMCallInterface(self, path, c.get("number", ""), mm_dir, qmi_call_id=cid)
                self.calls[path] = call
                self.bus.export(path, call)
                self._publish_calls_list()
                self.voice_iface.CallAdded(path)
                print(
                    f"berlin-mm: CallAdded(modem) path={path} call_id={cid} dir={mm_dir} "
                    f"num_len={len(c.get('number', ''))}",
                    flush=True,
                )
            if call is not None:
                if c.get("number") and not call.props["Number"].value:
                    _update_props(call, {"Number": Variant("s", c["number"])})
                if call.props["Multiparty"].value != bool(c["multiparty"]):
                    _update_props(call, {"Multiparty": Variant("b", bool(c["multiparty"]))})
                reason = MM_CALL_REASON_UNKNOWN
                if mm_state == MM_CALL_STATE_RINGING_IN:
                    reason = MM_CALL_REASON_INCOMING_NEW
                elif mm_state == MM_CALL_STATE_ACTIVE:
                    reason = MM_CALL_REASON_ACCEPTED
                elif mm_state == MM_CALL_STATE_TERMINATED:
                    reason = MM_CALL_REASON_TERMINATED
                elif mm_state == MM_CALL_STATE_DIALING:
                    reason = MM_CALL_REASON_OUTGOING_STARTED
                call.set_state(mm_state, reason)

        # Any previously active call that vanished from the modem's full call list -> TERMINATED
        if qmi_calls is not None:
            for call in list(self.calls.values()):
                if (
                    call.qmi_call_id is not None
                    and call.qmi_call_id not in seen_cids
                    and call.props["State"].value not in (MM_CALL_STATE_UNKNOWN, MM_CALL_STATE_TERMINATED)
                ):
                    call.set_state(MM_CALL_STATE_TERMINATED, MM_CALL_REASON_TERMINATED)
        self._schedule_audio_sync()

    def has_active_call(self):
        return any(
            c.props["State"].value not in (MM_CALL_STATE_UNKNOWN, MM_CALL_STATE_TERMINATED)
            for c in self.calls.values()
        )

    def _desired_voice_audio_mode(self):
        states = {c.props["State"].value for c in self.calls.values()}
        if states & {MM_CALL_STATE_DIALING, MM_CALL_STATE_RINGING_OUT, MM_CALL_STATE_ACTIVE, MM_CALL_STATE_HELD}:
            return "call"
        if states & {MM_CALL_STATE_RINGING_IN, MM_CALL_STATE_WAITING}:
            return "ring"
        return "off"

    async def _sync_voice_audio(self):
        async with self._audio_lock:
            mode = self._desired_voice_audio_mode()
            try:
                if mode == "call":
                    await asyncio.to_thread(self.voice_audio.start_voice_audio)
                elif mode == "ring":
                    await asyncio.to_thread(self.voice_audio.on_ringing)
                else:
                    await asyncio.to_thread(self.voice_audio.stop_voice_audio)
            except Exception as exc:
                print(f"berlin-mm: voice audio sync({mode}) err: {exc}", flush=True)

    def _schedule_audio_sync(self):
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._sync_voice_audio())
        except RuntimeError:
            pass

    def _export_sms(self, sms_iface, received):
        self.sms_map[sms_iface.obj_path] = sms_iface
        self.bus.export(sms_iface.obj_path, sms_iface)
        _update_props(self.messaging_iface, {"Messages": Variant("ao", list(self.sms_map.keys()))})
        self.messaging_iface.Added(sms_iface.obj_path, bool(received))

    def _next_sms_path(self):
        path = f"{SMS_PREFIX}{self._next_sms_idx}"
        self._next_sms_idx += 1
        return path

    @staticmethod
    def _qmi_storage_to_mm(storage):
        if storage == QMI_WMS_STORAGE_UIM:
            return MM_SMS_STORAGE_SM
        if storage == QMI_WMS_STORAGE_NV:
            return MM_SMS_STORAGE_ME
        return MM_SMS_STORAGE_UNKNOWN

    def _ingest_pdu(self, pdu, storage=None, mem_idx=None, received=True, tag=None):
        info = decode_sms_deliver(pdu)
        mm_storage = self._qmi_storage_to_mm(storage) if storage is not None else MM_SMS_STORAGE_UNKNOWN
        ref_tuple = (storage, mem_idx) if (storage is not None and mem_idx is not None) else None

        if info["concat"] is not None:
            cref, total, seq = info["concat"]
            key = (info["number"], cref, total)
            entry = self._concat_buf.setdefault(key, {"parts": {}, "refs": [], "info": info, "tag": tag})
            entry["parts"][seq] = (info["text"], info["data"])
            if ref_tuple is not None:
                entry["refs"].append(ref_tuple)
            if len(entry["parts"]) < total:
                return None
            self._concat_buf.pop(key, None)
            ordered = [entry["parts"][k] for k in sorted(entry["parts"])]
            text = "".join(p[0] for p in ordered)
            data = b"".join(p[1] for p in ordered)
            storage_refs = entry["refs"]
            info = entry["info"]
            tag = entry["tag"]
        else:
            text = info["text"]
            data = info["data"]
            storage_refs = [ref_tuple] if ref_tuple is not None else []

        pdu_type = info["pdu_type"]
        if tag == 3:
            state = MM_SMS_STATE_SENT
            pdu_type = MM_SMS_PDU_TYPE_SUBMIT
        elif tag == 2:
            state = MM_SMS_STATE_STORED
            pdu_type = MM_SMS_PDU_TYPE_SUBMIT
        else:
            state = MM_SMS_STATE_RECEIVED

        sms = MMSmsInterface(
            self,
            self._next_sms_path(),
            number=info["number"],
            text=text,
            data=data,
            smsc=info["smsc"],
            state=state,
            pdu_type=pdu_type,
            timestamp=info["timestamp"],
            storage=mm_storage,
            storage_refs=storage_refs,
        )
        self._export_sms(sms, received=received)
        print(
            f"berlin-mm: SMS ingested path={sms.obj_path} storage={mm_storage} "
            f"text_len={len(text)} received={bool(received)}",
            flush=True,
        )
        return sms

    async def load_stored_sms(self):
        async with self.sms_lock:
            loaded = 0
            for st in (QMI_WMS_STORAGE_UIM, QMI_WMS_STORAGE_NV):
                try:
                    items = await asyncio.to_thread(self.qmi.wms_list_messages, st)
                except Exception as exc:
                    print(f"berlin-mm: WMS list storage={st} err: {exc}", flush=True)
                    continue
                for mem_idx, tag in items:
                    try:
                        rtag, fmt, raw_pdu = await asyncio.to_thread(self.qmi.wms_raw_read, st, mem_idx)
                        if fmt == QMI_WMS_FORMAT_GW_PP and raw_pdu:
                            if self._ingest_pdu(raw_pdu, storage=st, mem_idx=mem_idx, received=False, tag=rtag) is not None:
                                loaded += 1
                    except Exception as exc:
                        print(f"berlin-mm: WMS read storage={st} idx={mem_idx} err: {exc}", flush=True)
            print(f"berlin-mm: WMS loaded {loaded} stored SMS", flush=True)

    async def handle_wms_event(self, kind, storage, mem_idx, raw_pdu):
        async with self.sms_lock:
            try:
                if kind == "transfer" and raw_pdu:
                    self._ingest_pdu(raw_pdu, storage=None, mem_idx=None, received=True)
                elif kind == "stored" and storage is not None and mem_idx is not None:
                    rtag, fmt, pdu = await asyncio.to_thread(self.qmi.wms_raw_read, storage, mem_idx)
                    if fmt == QMI_WMS_FORMAT_GW_PP and pdu:
                        self._ingest_pdu(pdu, storage=storage, mem_idx=mem_idx, received=True, tag=rtag)
            except Exception as exc:
                print(f"berlin-mm: WMS event({kind}) err: {exc}", flush=True)

    async def create_sms(self, properties):
        def _val(key, default):
            v = properties.get(key)
            if v is None:
                return default
            return v.value if isinstance(v, Variant) else v

        number = str(_val("number", "")).strip()
        text = str(_val("text", ""))
        data = bytes(_val("data", b""))
        smsc = str(_val("smsc", ""))
        delivery_report = bool(_val("delivery-report-request", False))
        if not number:
            raise ValueError("SMS number is required")
        async with self.sms_lock:
            sms = MMSmsInterface(
                self,
                self._next_sms_path(),
                number=number,
                text=text,
                data=data,
                smsc=smsc,
                state=MM_SMS_STATE_UNKNOWN,
                pdu_type=MM_SMS_PDU_TYPE_SUBMIT,
                storage=MM_SMS_STORAGE_UNKNOWN,
                delivery_report=delivery_report,
            )
            self._export_sms(sms, received=False)
            print(f"berlin-mm: SMS created path={sms.obj_path} text_len={len(text)}", flush=True)
            return sms.obj_path

    async def send_sms(self, sms_iface):
        number = sms_iface.props["Number"].value
        text = sms_iface.props["Text"].value
        data = sms_iface.props["Data"].value
        ref_base = self._sms_ref
        self._sms_ref = (self._sms_ref % 255) + 1
        pdus = encode_sms_submit(number, text, data=data, ref_base=ref_base)
        sms_iface.set_state(MM_SMS_STATE_SENDING)
        try:
            last_ref = 0
            for pdu in pdus:
                last_ref = await asyncio.to_thread(self.qmi.wms_raw_send, pdu)
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            _update_props(
                sms_iface,
                {
                    "State": Variant("u", MM_SMS_STATE_SENT),
                    "MessageReference": Variant("u", int(last_ref)),
                    "Timestamp": Variant("s", ts),
                },
            )
            print(f"berlin-mm: SMS sent path={sms_iface.obj_path} parts={len(pdus)}", flush=True)
        except Exception:
            sms_iface.set_state(MM_SMS_STATE_UNKNOWN)
            raise

    async def delete_sms(self, path):
        async with self.sms_lock:
            sms = self.sms_map.pop(path, None)
            if sms is None:
                return
            for st, idx in sms.storage_refs:
                try:
                    await asyncio.to_thread(self.qmi.wms_delete, st, idx)
                except Exception as exc:
                    print(f"berlin-mm: WMS delete storage={st} idx={idx} err: {exc}", flush=True)
            try:
                self.bus.unexport(path)
            except Exception:
                pass
            _update_props(self.messaging_iface, {"Messages": Variant("ao", list(self.sms_map.keys()))})
            self.messaging_iface.Deleted(path)
            print(f"berlin-mm: SMS deleted path={path}", flush=True)

    async def poll_loop(self, stop_event):
        nas_tick = 0
        while not stop_event.is_set():
            try:
                if nas_tick == 0:
                    nas = await asyncio.to_thread(self.qmi.poll_nas)
                    self.apply_nas(nas)
                calls = await asyncio.to_thread(self.qmi.voice_get_all_calls)
                self.apply_voice_calls(calls)
                if self.voice_audio.voice_audio_active:
                    await asyncio.to_thread(self.voice_audio.maintain_voice_audio)
            except Exception as exc:
                print(f"berlin-mm: poll error: {exc}", flush=True)
            if self.enabled and not self.last_nas.get("registered"):
                wait_s = 0.5
                nas_tick = 0
            else:
                wait_s = 2.0 if self.has_active_call() else 5.0
                nas_tick = (nas_tick + 1) % (3 if self.has_active_call() else 1)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass


async def wait_for_iface(iface, timeout=180.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(f"/sys/class/net/{iface}").exists():
            return
        await asyncio.sleep(0.15)
    raise RuntimeError(f"Interface {iface} not present (is netmgrd running?)")


async def run_service():
    check_invariants()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    manager = BerlinMMManager(bus)

    await asyncio.gather(
        wait_for_iface(DATA_IFACE),
        asyncio.to_thread(manager.qmi.ensure_ready),
    )
    nas = await asyncio.to_thread(manager.qmi.poll_nas)
    nas_deadline = time.monotonic() + 6.0
    while (not nas["registered"] or nas["ps_state"] != MM_PS_ATTACHED) and time.monotonic() < nas_deadline:
        await asyncio.sleep(0.2)
        nas = await asyncio.to_thread(manager.qmi.poll_nas)

    # Export objects BEFORE claiming org.freedesktop.ModemManager1 name
    manager.export_all()
    manager.apply_nas(nas)
    await bus.request_name("org.freedesktop.ModemManager1")
    print(
        f"berlin-mm: serving org.freedesktop.ModemManager1 "
        f"(state={manager.modem_iface.props['State'].value}, "
        f"reg={nas['reg_state']}, ps={nas['ps_state']}, tech=0x{nas['tech']:x}, sig={nas['sig_pct']}%)",
        flush=True,
    )

    def _on_voice_ind(calls):
        loop.call_soon_threadsafe(manager.apply_voice_calls, calls)

    await asyncio.to_thread(manager.qmi.start_voice_indications, _on_voice_ind)

    def _on_wms_ind(kind, storage, mem_idx, raw_pdu):
        loop.call_soon_threadsafe(
            lambda: asyncio.create_task(manager.handle_wms_event(kind, storage, mem_idx, raw_pdu))
        )

    await asyncio.to_thread(manager.qmi.start_wms_indications, _on_wms_ind)
    try:
        await manager.load_stored_sms()
    except Exception as exc:
        print(f"berlin-mm: WMS initial load skipped: {exc}", flush=True)
    poll_task = asyncio.create_task(manager.poll_loop(stop_event))
    try:
        await stop_event.wait()
    finally:
        poll_task.cancel()
        try:
            await poll_task
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(manager.qmi.stop_voice_indications)
        await asyncio.to_thread(manager.qmi.stop_wms_indications)
        await asyncio.to_thread(manager.qmi.loc_stop)
        if manager.voice_audio.voice_audio_active:
            await asyncio.to_thread(manager.voice_audio.stop_voice_audio)
        if manager.connected:
            await asyncio.to_thread(manager.qmi.stop_pdn)
        bus.disconnect()
        print("berlin-mm: stopped cleanly", flush=True)


def main():
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        asyncio.run(run_service())
        return 0
    except Exception as exc:
        print(f"berlin-mm: ERR: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
