#!/usr/bin/env python3
"""Minimal HFP Audio Gateway daemon for PulseAudio 14.2 on Droidian (berlin).

Registers BlueZ Profile1 for HFP AG (0000111f) and exposes
org.ofono.HandsfreeAudioManager / org.ofono.HandsfreeAudioCard on the system
D-Bus so PulseAudio's backend-ofono.c can use HFP microphones (CVSD 8 kHz)
without enabling full oFono (which conflicts with berlin-mm-gps.py).
"""

import errno
import os
import select
import socket
import subprocess
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

HFP_AG_UUID = "0000111f-0000-1000-8000-00805f9b34fb"
PROFILE_PATH = "/org/berlin/hfp_ag"

OFONO_BUS_NAME = "org.ofono"
OFONO_MGR_IFACE = "org.ofono.HandsfreeAudioManager"
OFONO_CARD_IFACE = "org.ofono.HandsfreeAudioCard"
OFONO_AGENT_IFACE = "org.ofono.HandsfreeAudioAgent"

BLUEZ_SERVICE = "org.bluez"
BLUEZ_PROFILE_MGR_IFACE = "org.bluez.ProfileManager1"
BLUEZ_PROFILE_IFACE = "org.bluez.Profile1"
BLUEZ_PROPS_IFACE = "org.freedesktop.DBus.Properties"

CODEC_CVSD = 1
SCO_FRAME_BYTES = 48
SOL_BLUETOOTH = 274
BT_DEFER_SETUP = 7


class SLIMBusSCOBridge:
    """Bridges Qualcomm SLIMbus SLIM_7_TX capture into an AF_UNIX SEQPACKET fd
    for PulseAudio 14.2 while holding the BTPROTO_SCO socket open with ZERO
    HCI SCO writes (which would stall WCN6750 hci0 via bluebinder).
    """

    def __init__(self, card, sco_sock, bridge_sock):
        self.card = card
        self.sco_sock = sco_sock
        self.bridge_sock = bridge_sock
        self.stop_event = threading.Event()
        self.arecord = None
        self.aplay = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self._closed = False
        self._lock = threading.Lock()

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self.arecord
            self.arecord = None
            play_proc = self.aplay
            self.aplay = None
        for p in (proc, play_proc):
            if p is not None:
                try:
                    p.terminate()
                except OSError:
                    pass
        try:
            self.bridge_sock.close()
        except OSError:
            pass
        try:
            self.sco_sock.close()
        except OSError:
            pass

    @staticmethod
    def _amixer_set(name, value):
        try:
            subprocess.run(
                ["amixer", "-c", "0", "cset", f"name={name}", str(value)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception as e:
            log(f"warn: amixer {name}={value} failed: {e}")

    def _run(self):
        log(f"SLIMbus bridge starting ({mask_mac(self.card.remote_addr)})")
        self._amixer_set("BT SampleRate", "KHZ_8")
        self._amixer_set("BT SampleRate RX", "KHZ_8")
        self._amixer_set("BT SampleRate TX", "KHZ_8")
        self._amixer_set("MultiMedia1 Mixer SLIM_7_TX", "1")
        self._amixer_set("SLIMBUS_7_RX Audio Mixer MultiMedia2", "1")
        proc = None
        aplay_proc = None
        play_fd = None
        try:
            proc = subprocess.Popen(
                [
                    "arecord",
                    "-D",
                    "hw:0,0",
                    "-f",
                    "S16_LE",
                    "-r",
                    "8000",
                    "-c",
                    "1",
                    "-t",
                    "raw",
                    "-q",
                    "--buffer-time=40000",
                    "--period-time=10000",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            try:
                aplay_proc = subprocess.Popen(
                    [
                        "aplay",
                        "-D",
                        "hw:0,1",
                        "-f",
                        "S16_LE",
                        "-r",
                        "8000",
                        "-c",
                        "1",
                        "-t",
                        "raw",
                        "-q",
                        "--buffer-time=60000",
                        "--period-time=15000",
                    ],
                    stdin=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
                play_fd = aplay_proc.stdin.fileno()
                os.set_blocking(play_fd, False)
            except Exception as e:
                log(f"warn: aplay start failed (mic-only mode): {e}")
                aplay_proc = None
                play_fd = None
            with self._lock:
                if self._closed:
                    proc.terminate()
                    if aplay_proc is not None:
                        aplay_proc.terminate()
                    return
                self.arecord = proc
                self.aplay = aplay_proc

            cap_fd = proc.stdout.fileno()
            os.set_blocking(cap_fd, False)
            self.bridge_sock.setblocking(False)
            self.sco_sock.setblocking(False)

            pcm_buf = bytearray()
            total_tx = 0
            total_rx = 0
            while not self.stop_event.is_set():
                try:
                    rlist, _, xlist = select.select(
                        [cap_fd, self.bridge_sock, self.sco_sock],
                        [],
                        [self.bridge_sock, self.sco_sock],
                        0.2,
                    )
                except (OSError, ValueError):
                    break

                if self.sco_sock in xlist or self.sco_sock in rlist:
                    try:
                        # Check for hangup/error without ever writing SCO data
                        data = self.sco_sock.recv(128, socket.MSG_DONTWAIT)
                        if not data:
                            log("SCO socket closed by peer")
                            break
                    except BlockingIOError:
                        pass
                    except OSError as e:
                        log(f"SCO socket ended: {e}")
                        break

                if self.bridge_sock in xlist:
                    break

                if self.bridge_sock in rlist:
                    try:
                        rx = self.bridge_sock.recv(2048)
                        if not rx:
                            log("PA closed SCO bridge socket")
                            break
                        if play_fd is not None:
                            try:
                                written = os.write(play_fd, rx)
                                if written > 0:
                                    total_rx += written
                            except BlockingIOError:
                                pass
                            except OSError as e:
                                err = ""
                                if aplay_proc is not None and aplay_proc.stderr is not None:
                                    try:
                                        err = aplay_proc.stderr.read().decode("utf-8", errors="ignore").strip()
                                    except Exception:
                                        pass
                                log(f"warn: aplay write failed ({e}) {err}")
                                play_fd = None
                    except BlockingIOError:
                        pass
                    except OSError:
                        log("PA SCO bridge socket reset")
                        break

                if cap_fd in rlist:
                    try:
                        chunk = os.read(cap_fd, 1920)
                    except BlockingIOError:
                        chunk = b""
                    except OSError:
                        break
                    if not chunk:
                        if proc.poll() is not None:
                            err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                            log(f"arecord exited rc={proc.returncode} {err}")
                            break
                    else:
                        pcm_buf.extend(chunk)
                        while len(pcm_buf) >= SCO_FRAME_BYTES:
                            frame = bytes(pcm_buf[:SCO_FRAME_BYTES])
                            del pcm_buf[:SCO_FRAME_BYTES]
                            try:
                                self.bridge_sock.send(frame)
                                total_tx += len(frame)
                            except BlockingIOError:
                                break
                            except OSError as e:
                                if e.errno in (errno.EPIPE, errno.ECONNRESET, errno.ENOTCONN):
                                    log("PA closed SCO bridge during send")
                                    self.stop_event.set()
                                break
            log(f"SLIMbus bridge stopped ({mask_mac(self.card.remote_addr)}, tx_bytes={total_tx}, rx_bytes={total_rx})")
        except Exception as e:
            log(f"SLIMbus bridge error: {e}")
        finally:
            self._amixer_set("SLIMBUS_7_RX Audio Mixer MultiMedia2", "0")
            self._amixer_set("MultiMedia1 Mixer SLIM_7_TX", "0")
            self.stop()
            for p in (proc, aplay_proc):
                if p is not None:
                    try:
                        p.wait(timeout=1)
                    except Exception:
                        try:
                            p.kill()
                            p.wait(timeout=1)
                        except Exception:
                            pass
                    for stream in (p.stdin, p.stdout, p.stderr):
                        try:
                            if stream:
                                stream.close()
                        except Exception:
                            pass
            GLib.idle_add(self.card.on_bridge_stopped, self)


def log(msg):
    print(f"[berlin-hfp-ag] {msg}", flush=True)


def mask_mac(addr):
    if not addr or ":" not in addr:
        return "unknown"
    parts = addr.split(":")
    if len(parts) == 6:
        return f"{parts[0]}:{parts[1]}:**:**:{parts[4]}:{parts[5]}"
    return "masked"


def addr_from_dev_path(dev_path):
    base = dev_path.rsplit("/", 1)[-1]
    if base.startswith("dev_"):
        raw = base[4:].replace("_", ":")
        if len(raw) == 17:
            return raw.upper()
    return None


def card_path_for_addr(addr):
    return "/card_" + addr.replace(":", "").lower()


def get_adapter_and_device_addrs(bus, device_path):
    remote_addr = None
    local_addr = None
    adapter_path = device_path.rsplit("/", 1)[0]
    try:
        dev_props = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE, device_path), BLUEZ_PROPS_IFACE
        )
        remote_addr = str(dev_props.Get("org.bluez.Device1", "Address")).upper()
    except Exception as e:
        log(f"warn: failed to read Device1.Address: {e}")
        remote_addr = addr_from_dev_path(device_path)
    try:
        adp_props = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE, adapter_path), BLUEZ_PROPS_IFACE
        )
        local_addr = str(adp_props.Get("org.bluez.Adapter1", "Address")).upper()
    except Exception as e:
        log(f"warn: failed to read Adapter1.Address: {e}")
        local_addr = "00:00:00:00:00:00"
    return local_addr, remote_addr


class OFonoFailedError(dbus.DBusException):
    _dbus_error_name = "org.ofono.Error.Failed"


class OFonoInvalidArgsError(dbus.DBusException):
    _dbus_error_name = "org.ofono.Error.InvalidArguments"


class HandsfreeAudioCard(dbus.service.Object):
    def __init__(self, daemon, card_path, device_path, local_addr, remote_addr, rfcomm_fd):
        super().__init__(daemon.bus, card_path)
        self.daemon = daemon
        self.card_path = card_path
        self.device_path = device_path
        self.local_addr = local_addr
        self.remote_addr = remote_addr
        self.rfcomm_fd = rfcomm_fd
        self.watch_id = None
        self.slc_timer_id = None
        self.buf = b""
        self.exported = False
        self.closed = False
        self.connecting = False
        self.bridge = None

    def props_dict(self):
        return dbus.Dictionary(
            {
                "RemoteAddress": dbus.String(self.remote_addr),
                "LocalAddress": dbus.String(self.local_addr),
                "Type": dbus.String("gateway"),
            },
            signature="sv",
        )

    def start_rfcomm(self):
        os.set_blocking(self.rfcomm_fd, False)
        self.watch_id = GLib.io_add_watch(
            self.rfcomm_fd,
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL,
            self._on_rfcomm_io,
        )
        # Fallback: export card even if headset skips AT+CMER
        self.slc_timer_id = GLib.timeout_add(2000, self._on_slc_timeout)

    def _on_slc_timeout(self):
        self.slc_timer_id = None
        if not self.closed and not self.exported:
            log(f"SLC timeout fallback; exporting card {mask_mac(self.remote_addr)}")
            self.mark_exported()
        return False

    def mark_exported(self):
        if self.closed or self.exported:
            return
        if self.slc_timer_id is not None:
            GLib.source_remove(self.slc_timer_id)
            self.slc_timer_id = None
        self.exported = True
        self.daemon.on_card_ready(self)

    def _send_at(self, text):
        if self.closed or self.rfcomm_fd is None:
            return
        data = text.encode("ascii", errors="ignore")
        try:
            view = memoryview(data)
            while view:
                written = os.write(self.rfcomm_fd, view)
                view = view[written:]
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                log(f"RFCOMM write error ({mask_mac(self.remote_addr)}): {e}")
                self.close()

    def _handle_at_command(self, line):
        cmd = line.strip()
        if not cmd:
            return
        upper = cmd.upper()
        if upper.startswith("AT+BRSF="):
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\n+BRSF: 0\r\n\r\nOK\r\n")
        elif upper.startswith("AT+BAC="):
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\nOK\r\n")
        elif upper == "AT+CIND=?":
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at(
                '\r\n+CIND: ("service",(0-1)),("call",(0-1)),'
                '("callsetup",(0-3)),("callheld",(0-2)),'
                '("signal",(0-5)),("roam",(0-1)),("battchg",(0-5))\r\n'
                "\r\nOK\r\n"
            )
        elif upper == "AT+CIND?":
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\n+CIND: 1,0,0,0,5,0,5\r\n\r\nOK\r\n")
        elif upper.startswith("AT+CMER="):
            log(f"AT {upper} ({mask_mac(self.remote_addr)}) -> SLC complete")
            self._send_at("\r\nOK\r\n")
            self.mark_exported()
        elif upper == "AT+CHLD=?":
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\n+CHLD: (0,1,2,3)\r\n\r\nOK\r\n")
        elif upper == "AT+BIND=?":
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\n+BIND: (1,2)\r\n\r\nOK\r\n")
        elif upper == "AT+BIND?":
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\n+BIND: 1,1\r\n\r\n+BIND: 2,1\r\n\r\nOK\r\n")
        elif upper == "AT+BCS=1":
            log(f"AT {upper} ({mask_mac(self.remote_addr)})")
            self._send_at("\r\nOK\r\n")
        elif upper.startswith("AT+VGS=") or upper.startswith("AT+VGM="):
            self._send_at("\r\nOK\r\n")
        else:
            log(f"AT {upper} ({mask_mac(self.remote_addr)}) -> OK")
            self._send_at("\r\nOK\r\n")

    def _on_rfcomm_io(self, fd, condition):
        if self.closed:
            return False
        if condition & GLib.IO_IN:
            try:
                chunk = os.read(fd, 1024)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return True
                log(f"RFCOMM read error ({mask_mac(self.remote_addr)}): {e}")
                self.close()
                return False
            if not chunk:
                log(f"RFCOMM EOF ({mask_mac(self.remote_addr)})")
                self.close()
                return False
            self.buf += chunk
            while True:
                sep_idx = -1
                sep_len = 1
                cr = self.buf.find(b"\r")
                lf = self.buf.find(b"\n")
                if cr != -1 and (lf == -1 or cr < lf):
                    sep_idx = cr
                    sep_len = 2 if cr + 1 < len(self.buf) and self.buf[cr + 1 : cr + 2] == b"\n" else 1
                elif lf != -1:
                    sep_idx = lf
                    sep_len = 1
                if sep_idx == -1:
                    break
                raw_line = self.buf[:sep_idx]
                self.buf = self.buf[sep_idx + sep_len :]
                self._handle_at_command(raw_line.decode("ascii", errors="ignore"))
        if condition & (GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL):
            log(f"RFCOMM disconnected ({mask_mac(self.remote_addr)}, cond={condition})")
            self.close()
            return False
        return True

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.bridge is not None:
            b = self.bridge
            self.bridge = None
            b.stop()
        if self.slc_timer_id is not None:
            GLib.source_remove(self.slc_timer_id)
            self.slc_timer_id = None
        if self.watch_id is not None:
            GLib.source_remove(self.watch_id)
            self.watch_id = None
        if self.rfcomm_fd is not None:
            try:
                os.close(self.rfcomm_fd)
            except OSError:
                pass
            self.rfcomm_fd = None
        was_exported = self.exported
        self.exported = False
        try:
            self.remove_from_connection()
        except Exception:
            pass
        self.daemon.on_card_closed(self, was_exported)

    @dbus.service.method(OFONO_CARD_IFACE, in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        return self.props_dict()

    @dbus.service.method(
        OFONO_CARD_IFACE,
        in_signature="",
        out_signature="",
        async_callbacks=("reply_cb", "error_cb"),
    )
    def Connect(self, reply_cb, error_cb):
        if self.closed:
            error_cb(OFonoFailedError("Card is disconnected"))
            return
        if not self.daemon.agent:
            error_cb(OFonoFailedError("No HandsfreeAudioAgent registered"))
            return
        if self.connecting:
            error_cb(OFonoFailedError("SCO connect already in progress"))
            return
        self.connecting = True
        log(f"SCO Connect requested for {mask_mac(self.remote_addr)}")

        def _worker():
            sock = None
            try:
                sock = socket.socket(
                    socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_SCO
                )
                sock.settimeout(6.0)
                if self.local_addr and self.local_addr != "00:00:00:00:00:00":
                    sock.bind(self.local_addr)
                sock.connect(self.remote_addr)
                sock.setblocking(False)
                GLib.idle_add(self._deliver_sco, sock, reply_cb, error_cb)
            except Exception as e:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                err = e
                GLib.idle_add(self._connect_failed, err, error_cb)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

    def _connect_failed(self, err, error_cb):
        self.connecting = False
        log(f"SCO connect failed ({mask_mac(self.remote_addr)}): {err}")
        error_cb(OFonoFailedError(f"SCO connect failed: {err}"))
        return False

    def on_bridge_stopped(self, bridge):
        if self.bridge is bridge:
            self.bridge = None
        return False

    def _deliver_sco(self, sock, reply_cb, error_cb):
        self.connecting = False
        if self.closed or not self.daemon.agent:
            try:
                sock.close()
            except OSError:
                pass
            error_cb(OFonoFailedError("Card or agent disappeared"))
            return False
        if self.bridge is not None:
            self.bridge.stop()
            self.bridge = None
        bridge_sock, pa_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        bridge_sock.setblocking(False)
        pa_sock.setblocking(False)
        log(f"SCO connected ({mask_mac(self.remote_addr)}), starting SLIMbus bridge and delivering fd")
        reply_cb()
        self.daemon.send_new_connection(self.card_path, pa_sock, CODEC_CVSD)
        bridge = SLIMBusSCOBridge(self, sock, bridge_sock)
        self.bridge = bridge
        bridge.start()
        return False


class HFPProfile(dbus.service.Object):
    def __init__(self, daemon):
        super().__init__(daemon.bus, PROFILE_PATH)
        self.daemon = daemon

    @dbus.service.method(BLUEZ_PROFILE_IFACE, in_signature="", out_signature="")
    def Release(self):
        log("BlueZ Profile1.Release called")

    @dbus.service.method(BLUEZ_PROFILE_IFACE, in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, fd_properties):
        device_path = str(device)
        raw_fd = fd.take()
        local_addr, remote_addr = get_adapter_and_device_addrs(self.daemon.bus, device_path)
        if not remote_addr:
            log(f"warn: unable to determine remote address for {device_path}")
            os.close(raw_fd)
            return
        log(f"BlueZ Profile1.NewConnection ({mask_mac(remote_addr)}, fd={raw_fd})")
        self.daemon.add_connection(device_path, local_addr, remote_addr, raw_fd)

    @dbus.service.method(BLUEZ_PROFILE_IFACE, in_signature="o", out_signature="")
    def RequestDisconnection(self, device):
        device_path = str(device)
        log(f"BlueZ Profile1.RequestDisconnection ({device_path.rsplit('/', 1)[-1]})")
        self.daemon.remove_device(device_path)


class HandsfreeAudioManager(dbus.service.Object):
    def __init__(self, daemon):
        super().__init__(daemon.bus, "/")
        self.daemon = daemon

    @dbus.service.method(OFONO_MGR_IFACE, in_signature="", out_signature="a(oa{sv})")
    def GetCards(self):
        result = []
        for card in self.daemon.exported_cards():
            result.append((dbus.ObjectPath(card.card_path), card.props_dict()))
        return result

    @dbus.service.method(
        OFONO_MGR_IFACE, in_signature="oay", out_signature="", sender_keyword="sender"
    )
    def Register(self, agent_path, codecs, sender=None):
        codec_list = [int(c) for c in codecs]
        log(f"HandsfreeAudioAgent registered: {sender} {agent_path} codecs={codec_list}")
        self.daemon.set_agent(str(sender), str(agent_path), codec_list)

    @dbus.service.method(
        OFONO_MGR_IFACE, in_signature="o", out_signature="", sender_keyword="sender"
    )
    def Unregister(self, agent_path, sender=None):
        if self.daemon.agent and self.daemon.agent[0] == str(sender) and self.daemon.agent[1] == str(agent_path):
            log(f"HandsfreeAudioAgent unregistered: {sender} {agent_path}")
            self.daemon.set_agent(None, None, None)

    @dbus.service.signal(OFONO_MGR_IFACE, signature="oa{sv}")
    def CardAdded(self, card_path, properties):
        pass

    @dbus.service.signal(OFONO_MGR_IFACE, signature="o")
    def CardRemoved(self, card_path):
        pass


PA_CMD = [
    "sudo",
    "-u",
    "droidian",
    "env",
    "XDG_RUNTIME_DIR=/run/user/32011",
    "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/32011/bus",
]


class A2DPAutoRestore:
    """Watches PulseAudio server events and restores bluez_card.* from
    headset_head_unit (8 kHz mono) back to a2dp_sink (high-fidelity stereo)
    when the user switches the default microphone away from Bluetooth.
    """

    def __init__(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.last_default_source = None

    def start(self):
        self.thread.start()

    @staticmethod
    def _pactl(*args, timeout=3):
        try:
            r = subprocess.run(
                PA_CMD + ["pactl", *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout,
            )
            return r.stdout if r.returncode == 0 else ""
        except Exception:
            return ""

    def _get_default_source(self):
        out = self._pactl("info")
        for line in out.splitlines():
            if line.startswith("Default Source:"):
                return line.split(":", 1)[1].strip()
        return ""

    def _has_active_bluez_recording(self):
        sources_out = self._pactl("list", "short", "sources")
        bt_src_indices = set()
        for line in sources_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].startswith("bluez_source."):
                bt_src_indices.add(parts[0].strip())
        if not bt_src_indices:
            return False
        outputs = self._pactl("list", "short", "source-outputs")
        for line in outputs.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[2].strip() in bt_src_indices:
                return True
        return False

    def _find_cards_to_restore(self):
        out = self._pactl("list", "cards")
        cards = []
        name = None
        active = None
        a2dp_avail = False

        def _flush():
            if name == "droid_card.primary" and active in (
                "voicecall",
                "voicecall-record",
                "communication",
            ):
                return "ABORT"
            if (
                name
                and name.startswith("bluez_card.")
                and active == "headset_head_unit"
                and a2dp_avail
            ):
                cards.append(name)
            return None

        for raw in out.splitlines():
            line = raw.strip()
            if line.startswith("Name:"):
                if _flush() == "ABORT":
                    return []
                name = line.split(":", 1)[1].strip()
                active = None
                a2dp_avail = False
            elif line.startswith("Active Profile:"):
                active = line.split(":", 1)[1].strip()
            elif line.startswith("a2dp_sink:") and "available: yes" in line:
                a2dp_avail = True
        if _flush() == "ABORT":
            return []
        return cards

    def _maybe_restore_a2dp(self):
        time.sleep(0.3)
        current = self._get_default_source()
        if not current or current.startswith("bluez_source."):
            self.last_default_source = current or self.last_default_source
            return
        self.last_default_source = current
        if self._has_active_bluez_recording():
            return
        cards = self._find_cards_to_restore()
        for card in cards:
            self._pactl("set-card-profile", card, "a2dp_sink")
            log("auto-restored a2dp_sink after default source switched away from Bluetooth")

    def _run(self):
        while True:
            proc = None
            try:
                self.last_default_source = self._get_default_source()
                proc = subprocess.Popen(
                    PA_CMD + ["pactl", "subscribe"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
                for line in proc.stdout:
                    if "Event 'change' on server" not in line:
                        continue
                    current = self._get_default_source()
                    if not current or current == self.last_default_source:
                        continue
                    self.last_default_source = current
                    if not current.startswith("bluez_source."):
                        self._maybe_restore_a2dp()
            except Exception as e:
                log(f"warn: A2DPAutoRestore loop error: {e}")
            finally:
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1)
                    except Exception:
                        pass
                    if proc.stdout is not None:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass
            time.sleep(2.0)


class HFPAGDaemon:
    def __init__(self):
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        self.bus_name = dbus.service.BusName(OFONO_BUS_NAME, bus=self.bus)
        self.manager = HandsfreeAudioManager(self)
        self.profile = HFPProfile(self)
        self.cards_by_path = {}
        self.cards_by_device = {}
        self.agent = None  # (sender, path, codecs)
        self.sco_listen_sock = None
        self.sco_listen_watch = None
        self._refresh_timer_id = None

        self.bus.add_signal_receiver(
            self._on_name_owner_changed,
            dbus_interface="org.freedesktop.DBus",
            signal_name="NameOwnerChanged",
        )

    def start(self):
        self._register_bluez_profile()
        self._start_sco_listener()
        self.a2dp_restore = A2DPAutoRestore()
        self.a2dp_restore.start()
        log("daemon started and claimed org.ofono")

    def _register_bluez_profile(self):
        try:
            mgr = dbus.Interface(
                self.bus.get_object(BLUEZ_SERVICE, "/org/bluez"),
                BLUEZ_PROFILE_MGR_IFACE,
            )
            opts = dbus.Dictionary(
                {
                    "Role": dbus.String("server"),
                    "Name": dbus.String("Hands-Free Audio Gateway"),
                    "Version": dbus.UInt16(0x0107),
                    "Features": dbus.UInt16(0x0000),
                },
                signature="sv",
            )
            mgr.RegisterProfile(dbus.ObjectPath(PROFILE_PATH), HFP_AG_UUID, opts)
            log(f"registered BlueZ HFP AG profile ({HFP_AG_UUID})")
        except dbus.DBusException as e:
            if e.get_dbus_name() == "org.bluez.Error.AlreadyExists":
                log("BlueZ HFP AG profile already registered")
            else:
                log(f"warn: failed to register BlueZ profile: {e}")

    def _start_sco_listener(self):
        try:
            sock = socket.socket(
                socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_SCO
            )
            sock.bind("00:00:00:00:00:00")
            sock.setsockopt(SOL_BLUETOOTH, BT_DEFER_SETUP, 1)
            sock.listen(5)
            sock.setblocking(False)
            self.sco_listen_sock = sock
            self.sco_listen_watch = GLib.io_add_watch(
                sock.fileno(), GLib.IO_IN, self._on_sco_accept
            )
            log("listening for incoming SCO connections (BT_DEFER_SETUP=1)")
        except Exception as e:
            log(f"warn: incoming SCO listener unavailable: {e}")
            if self.sco_listen_sock is not None:
                try:
                    self.sco_listen_sock.close()
                except OSError:
                    pass
                self.sco_listen_sock = None

    def _on_sco_accept(self, _fd, _condition):
        try:
            client_sock, peer = self.sco_listen_sock.accept()
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                log(f"SCO accept error: {e}")
            return True
        peer_raw = peer[0] if isinstance(peer, (tuple, list)) else peer
        peer_addr = str(peer_raw).upper() if peer_raw else ""
        card_path = card_path_for_addr(peer_addr)
        card = self.cards_by_path.get(card_path)
        if not card or not card.exported or not self.agent:
            log(f"rejecting incoming SCO from unknown/unready {mask_mac(peer_addr)}")
            client_sock.close()
            return True
        log(f"incoming SCO connection from {mask_mac(peer_addr)}")
        client_sock.setblocking(False)
        self.send_new_connection(card_path, client_sock, CODEC_CVSD)
        return True

    def _on_name_owner_changed(self, name, old_owner, new_owner):
        name = str(name)
        old_owner = str(old_owner)
        new_owner = str(new_owner)
        if name == BLUEZ_SERVICE and new_owner:
            log("org.bluez reappeared; re-registering HFP AG profile")
            GLib.timeout_add(300, self._re_register_cb)
        elif self.agent and name == self.agent[0] and not new_owner:
            log(f"HandsfreeAudioAgent owner {old_owner} vanished; clearing agent")
            self.agent = None

    def _re_register_cb(self):
        self._register_bluez_profile()
        return False

    def set_agent(self, sender, path, codecs):
        if sender is None:
            self.agent = None
        else:
            self.agent = (sender, path, codecs)
            if self.exported_cards():
                self._schedule_card_refresh(delay_ms=200)

    def _schedule_card_refresh(self, delay_ms=200):
        if self._refresh_timer_id is not None:
            GLib.source_remove(self._refresh_timer_id)
        self._refresh_timer_id = GLib.timeout_add(delay_ms, self._do_card_refresh)

    def _do_card_refresh(self):
        self._refresh_timer_id = None
        if not self.agent:
            return False
        for card in self.exported_cards():
            if card.bridge is not None or card.connecting:
                continue
            log(f"re-announcing HFP card to PulseAudio agent ({mask_mac(card.remote_addr)})")
            self.manager.CardRemoved(dbus.ObjectPath(card.card_path))

            def _readd(c=card):
                if not c.closed and c.exported and self.cards_by_path.get(c.card_path) is c:
                    self.manager.CardAdded(dbus.ObjectPath(c.card_path), c.props_dict())
                return False

            GLib.timeout_add(100, _readd)
        return False

    def add_connection(self, device_path, local_addr, remote_addr, rfcomm_fd):
        card_path = card_path_for_addr(remote_addr)
        existing = self.cards_by_path.get(card_path)
        if existing:
            existing.close()
        existing_dev = self.cards_by_device.get(device_path)
        if existing_dev and existing_dev is not existing:
            existing_dev.close()

        card = HandsfreeAudioCard(
            self, card_path, device_path, local_addr, remote_addr, rfcomm_fd
        )
        self.cards_by_path[card_path] = card
        self.cards_by_device[device_path] = card
        card.start_rfcomm()

    def remove_device(self, device_path):
        card = self.cards_by_device.get(device_path)
        if card:
            card.close()

    def exported_cards(self):
        return [c for c in self.cards_by_path.values() if c.exported and not c.closed]

    def on_card_ready(self, card):
        def _emit():
            if not card.closed and card.exported and self.cards_by_path.get(card.card_path) is card:
                log(f"emitting CardAdded /card_**** ({mask_mac(card.remote_addr)})")
                self.manager.CardAdded(dbus.ObjectPath(card.card_path), card.props_dict())
            return False

        GLib.timeout_add(400, _emit)

    def on_card_closed(self, card, was_exported):
        if self.cards_by_path.get(card.card_path) is card:
            self.cards_by_path.pop(card.card_path, None)
        if self.cards_by_device.get(card.device_path) is card:
            self.cards_by_device.pop(card.device_path, None)
        if was_exported:
            log(f"emitting CardRemoved /card_**** ({mask_mac(card.remote_addr)})")
            self.manager.CardRemoved(dbus.ObjectPath(card.card_path))

    def send_new_connection(self, card_path, sock, codec, on_ok=None, on_err=None):
        if not self.agent:
            sock.close()
            if on_err:
                on_err(RuntimeError("No agent registered"))
            return
        sender, agent_path, _codecs = self.agent
        agent_proxy = dbus.Interface(
            self.bus.get_object(sender, agent_path, introspect=False),
            OFONO_AGENT_IFACE,
        )

        def _cleanup_sock():
            try:
                sock.close()
            except OSError:
                pass

        def _reply():
            _cleanup_sock()
            log("agent accepted NewConnection on /card_****")
            if on_ok:
                on_ok()

        def _error(err):
            _cleanup_sock()
            log(f"agent rejected NewConnection on /card_****: {err}")
            if on_err:
                on_err(err)

        try:
            agent_proxy.NewConnection(
                dbus.ObjectPath(card_path),
                dbus.types.UnixFd(sock.fileno()),
                dbus.Byte(codec),
                reply_handler=_reply,
                error_handler=_error,
            )
        except Exception as e:
            _cleanup_sock()
            log(f"failed to call NewConnection: {e}")
            if on_err:
                on_err(e)


def main():
    daemon = HFPAGDaemon()
    daemon.start()
    loop = GLib.MainLoop()
    try:
        loop.run()
    except KeyboardInterrupt:
        log("exiting on SIGINT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
