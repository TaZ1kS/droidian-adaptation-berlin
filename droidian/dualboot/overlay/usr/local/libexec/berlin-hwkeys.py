#!/usr/bin/python3
"""Hardware key chord handler for Motorola Edge 20 (berlin).

Grabs qpnp_pon (Power + Volume Down), re-emits normal key events through a
virtual uinput device (berlin-hwkeys-uinput), and converts a simultaneous
Vol- + Power press while the screen is on into LeftShift + SysRq (Print) to
trigger Phosh's native screenshot handler without turning off the display or
changing the volume.
"""

import errno
import fcntl
import glob
import grp
import os
import select
import signal
import stat
import struct
import subprocess
import sys
import time

# Linux input constants (aarch64)
EV_SYN = 0x00
EV_KEY = 0x01
SYN_REPORT = 0

KEY_LEFTSHIFT = 42
KEY_SYSRQ = 99
KEY_VOLUMEDOWN = 114
KEY_POWER = 116

BUS_VIRTUAL = 0x06
VENDOR_ID = 0x1D6B
PRODUCT_ID = 0x0002
VERSION = 1
DEVICE_NAME = b"berlin-hwkeys-uinput"

# ioctl numbers on aarch64 Linux
EVIOCGRAB = 0x40044590
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_SETUP = 0x405C5503
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

EVENT_STRUCT = struct.Struct("@llHHi")  # 24 bytes on aarch64
UINPUT_SETUP_STRUCT = struct.Struct("<HHHH80sI")  # 92 bytes
UINPUT_USER_DEV_STRUCT = struct.Struct("<80sHHHHI" + "i" * 64 * 4)

CHORD_KEYS = (KEY_VOLUMEDOWN, KEY_POWER)
CHORD_WINDOW = 0.15
SHOT_DEBOUNCE = 0.5
BACKLIGHT_POWER_PATH = "/sys/class/backlight/panel0-backlight/bl_power"

running = True


def handle_signal(signum, _frame):
    global running
    print(f"Received signal {signum}, shutting down", flush=True)
    running = False


def find_input_event_by_name(target_name, timeout=10.0):
    deadline = time.monotonic() + timeout
    while running:
        for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
            try:
                with open(name_path, "r", encoding="utf-8", errors="ignore") as f:
                    name = f.read().strip()
            except OSError:
                continue
            if name == target_name:
                event_name = name_path.split("/")[4]
                return event_name, f"/dev/input/{event_name}"
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return None, None


def find_qpnp_pon(timeout=10.0):
    _, path = find_input_event_by_name("qpnp_pon", timeout=timeout)
    return path


def ensure_uinput_devnode(target_name):
    event_name, dev_path = find_input_event_by_name(target_name, timeout=5.0)
    if not event_name:
        raise RuntimeError(f"sysfs entry for {target_name} not found")

    dev_sysfs = f"/sys/class/input/{event_name}/dev"
    with open(dev_sysfs, "r", encoding="utf-8") as f:
        major, minor = map(int, f.read().strip().split(":"))
    device = os.makedev(major, minor)
    input_gid = grp.getgrnam("input").gr_gid

    created = False
    try:
        st = os.lstat(dev_path)
        if not stat.S_ISCHR(st.st_mode) or st.st_rdev != device:
            os.unlink(dev_path)
            raise FileNotFoundError
    except FileNotFoundError:
        os.mknod(dev_path, stat.S_IFCHR | 0o660, device)
        created = True

    os.chown(dev_path, 0, input_gid)
    os.chmod(dev_path, 0o660)

    subprocess.run(
        ["udevadm", "trigger", "--action=add", f"/sys/class/input/{event_name}"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["udevadm", "settle", "--timeout=3"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return dev_path, (device if created else None)


def create_uinput():
    fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        for key in (KEY_POWER, KEY_VOLUMEDOWN, KEY_LEFTSHIFT, KEY_SYSRQ):
            fcntl.ioctl(fd, UI_SET_KEYBIT, key)

        try:
            setup = UINPUT_SETUP_STRUCT.pack(
                BUS_VIRTUAL,
                VENDOR_ID,
                PRODUCT_ID,
                VERSION,
                DEVICE_NAME,
                0,
            )
            fcntl.ioctl(fd, UI_DEV_SETUP, setup)
        except OSError as e:
            if e.errno not in (errno.EINVAL, errno.ENOTTY):
                raise
            # Legacy uinput_user_dev fallback
            zeros = (0,) * (64 * 4)
            user_dev = UINPUT_USER_DEV_STRUCT.pack(
                DEVICE_NAME,
                BUS_VIRTUAL,
                VENDOR_ID,
                PRODUCT_ID,
                VERSION,
                0,
                *zeros,
            )
            os.write(fd, user_dev)

        fcntl.ioctl(fd, UI_DEV_CREATE)
        return fd
    except Exception:
        os.close(fd)
        raise


def emit_raw(uinput_fd, typ, code, value):
    now = time.time()
    sec = int(now)
    usec = int((now - sec) * 1_000_000)
    os.write(uinput_fd, EVENT_STRUCT.pack(sec, usec, typ, code, value))


def emit_key(uinput_fd, code, value):
    emit_raw(uinput_fd, EV_KEY, code, value)
    emit_raw(uinput_fd, EV_SYN, SYN_REPORT, 0)


def screen_is_on():
    try:
        with open(BACKLIGHT_POWER_PATH, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip() == "0"
    except OSError:
        return False


def main():
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    ev_path = find_qpnp_pon(timeout=10.0)
    if not ev_path:
        print("ERROR: qpnp_pon input device not found", file=sys.stderr, flush=True)
        return 1

    print(f"Using input device {ev_path} (qpnp_pon)", flush=True)

    uinput_fd = create_uinput()
    uinput_node = None
    created_rdev = None
    in_fd = -1
    grabbed = False

    try:
        uinput_node, created_rdev = ensure_uinput_devnode(DEVICE_NAME.decode())
        print(f"Created virtual node {uinput_node} ({DEVICE_NAME.decode()})", flush=True)

        in_fd = os.open(ev_path, os.O_RDONLY | os.O_NONBLOCK)
        fcntl.ioctl(in_fd, EVIOCGRAB, 1)
        grabbed = True
        print(f"Grabbed {ev_path} and ready", flush=True)

        phys_down = set()
        forwarded_down = set()
        pending_key = None
        pending_deadline = 0.0
        chord_active = False
        last_shot = 0.0

        def trigger_screenshot(now):
            nonlocal last_shot
            if not screen_is_on():
                print("Chord Vol-+Power ignored (display off)", flush=True)
                return
            if now - last_shot < SHOT_DEBOUNCE:
                print("Chord Vol-+Power ignored (debounced)", flush=True)
                return
            last_shot = now
            print("Chord Vol-+Power detected -> emitting Shift+SysRq", flush=True)
            emit_key(uinput_fd, KEY_LEFTSHIFT, 1)
            emit_key(uinput_fd, KEY_SYSRQ, 1)
            time.sleep(0.025)
            emit_key(uinput_fd, KEY_SYSRQ, 0)
            emit_key(uinput_fd, KEY_LEFTSHIFT, 0)

        def flush_pending():
            nonlocal pending_key, pending_deadline
            if pending_key is None:
                return
            code = pending_key
            pending_key = None
            pending_deadline = 0.0
            if code in phys_down and code not in forwarded_down:
                emit_key(uinput_fd, code, 1)
                forwarded_down.add(code)

        def process_event(typ, code, value):
            nonlocal pending_key, pending_deadline, chord_active
            now = time.monotonic()

            if typ != EV_KEY:
                return

            if code not in CHORD_KEYS:
                emit_key(uinput_fd, code, value)
                return

            other = KEY_POWER if code == KEY_VOLUMEDOWN else KEY_VOLUMEDOWN

            if value == 1:  # key down
                phys_down.add(code)

                if chord_active:
                    return

                if other in phys_down:
                    # Chord detected!
                    if pending_key is not None:
                        pending_key = None
                        pending_deadline = 0.0
                    if other in forwarded_down:
                        emit_key(uinput_fd, other, 0)
                        forwarded_down.discard(other)
                    chord_active = True
                    trigger_screenshot(now)
                    return

                # Wait briefly to see if the other chord key arrives
                pending_key = code
                pending_deadline = now + CHORD_WINDOW
                return

            if value == 2:  # key repeat
                if chord_active:
                    return
                if code in forwarded_down:
                    emit_key(uinput_fd, code, 2)
                return

            if value == 0:  # key up
                phys_down.discard(code)

                if chord_active:
                    if code in forwarded_down:
                        emit_key(uinput_fd, code, 0)
                        forwarded_down.discard(code)
                    if not (phys_down & set(CHORD_KEYS)):
                        chord_active = False
                    return

                if pending_key == code:
                    # Single key tapped and released within chord window
                    pending_key = None
                    pending_deadline = 0.0
                    emit_key(uinput_fd, code, 1)
                    time.sleep(0.005)
                    emit_key(uinput_fd, code, 0)
                    return

                if code in forwarded_down:
                    emit_key(uinput_fd, code, 0)
                    forwarded_down.discard(code)

        while running:
            timeout = None
            if pending_key is not None:
                remaining = pending_deadline - time.monotonic()
                if remaining <= 0:
                    flush_pending()
                    continue
                timeout = remaining
            else:
                timeout = 1.0

            try:
                rlist, _, _ = select.select([in_fd], [], [], timeout)
            except InterruptedError:
                continue
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                raise

            if pending_key is not None and time.monotonic() >= pending_deadline:
                flush_pending()

            if not rlist:
                continue

            try:
                data = os.read(in_fd, EVENT_STRUCT.size * 64)
            except BlockingIOError:
                continue
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                raise

            if not data:
                print("EOF on input device", flush=True)
                return 1

            for offset in range(0, len(data) - EVENT_STRUCT.size + 1, EVENT_STRUCT.size):
                _, _, typ, code, value = EVENT_STRUCT.unpack_from(data, offset)
                process_event(typ, code, value)

    finally:
        if in_fd >= 0:
            if grabbed:
                try:
                    fcntl.ioctl(in_fd, EVIOCGRAB, 0)
                except OSError:
                    pass
            try:
                os.close(in_fd)
            except OSError:
                pass
        try:
            fcntl.ioctl(uinput_fd, UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(uinput_fd)
        except OSError:
            pass
        if uinput_node and created_rdev is not None:
            try:
                st = os.lstat(uinput_node)
                if stat.S_ISCHR(st.st_mode) and st.st_rdev == created_rdev:
                    os.unlink(uinput_node)
            except OSError:
                pass
        print("Cleaned up grab and uinput device", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
