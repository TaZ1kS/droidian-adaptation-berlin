#!/usr/bin/env python3
"""Ephemerally boot Droidian on Berlin and stream its rootfs over USB ACM."""
import hashlib
import os
import sys
from pathlib import Path
import select
import subprocess
import sys
import time
import tty

HERE = Path(__file__).resolve().parent
IMAGE = HERE.parent / "berlin" / "images" / "droidian-test.img"
ROOTFS_ZIP = HERE / "rootfs-api33.zip"
ROOTFS_BYTES = 4_220_518_400
NEWLINE = bytes([10])
buffer = bytearray()
resume_transfer = "--resume-transfer" in sys.argv[1:]
resume_launch = "--resume-launch" in sys.argv[1:]
monitor_only = "--monitor" in sys.argv[1:]


def wait_marker(fd, marker, timeout=30):
    deadline = time.monotonic() + timeout
    while marker not in buffer:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(buffer.decode(errors="replace") or f"timeout waiting for {marker!r}")
        if select.select([fd], [], [], remaining)[0]:
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError("USB console disconnected")
            buffer.extend(chunk)
    end = buffer.index(marker) + len(marker)
    result = bytes(buffer[:end])
    del buffer[:end]
    return result


def connected_devices(command):
    result = subprocess.run(command, check=True, text=True, capture_output=True).stdout
    return [fields[0] for line in result.splitlines()
            if len(fields := line.split()) >= 2 and fields[1] in {"device", "fastboot"}]


def wait_fastboot(timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if connected_devices(["fastboot", "devices"]):
            return
        time.sleep(.5)
    raise RuntimeError("No device appeared in fastboot mode")


def launch_droidian(fd):
    # Split the marker so an echoed command cannot be mistaken for readiness.
    launch = (b"mkdir -p /droidian; if mkdir /droidian/launch-lock 2>/dev/null; then "
              b"unshare -m -i -p -f /test-droidian-init.sh > /droidian/systemd.log 2>&1 & "
              b"printf 'DROIDIAN_%s\\n' BG_READY; else printf 'DROIDIAN_%s\\n' BG_READY; fi" + NEWLINE)
    os.write(fd, launch)
    print(wait_marker(fd, b"DROIDIAN_BG_READY", 45).decode(errors="replace"), flush=True)


def monitor(fd):
    import datetime
    logs = HERE / "logs"
    logs.mkdir(exist_ok=True)
    path = logs / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".log")
    print(f"Logging Droidian snapshots to {path}", flush=True)
    with path.open("wb") as log:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], 5)[0]:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            log.write(chunk)
            log.flush()
        print(f"Passive boot log saved to {path}", flush=True)
        return


if not IMAGE.is_file() or not ROOTFS_ZIP.is_file():
    raise SystemExit(f"Build image and place official rootfs ZIP first: {IMAGE}")

if not resume_transfer and not resume_launch and not monitor_only:
    adb_devices = connected_devices(["adb", "devices"])
    if adb_devices:
        print("Rebooting Android to fastboot (no partitions are written).", flush=True)
        subprocess.run(["adb", "reboot", "bootloader"], check=True)
    wait_fastboot()
    print(f"Starting temporary image: {IMAGE}", flush=True)
    subprocess.run(["fastboot", "boot", str(IMAGE)], check=True)

port = None
for _ in range(240):
    for entry in Path("/sys/class/tty").glob("ttyACM*"):
        if any((parent / "serial").is_file() and (parent / "serial").read_text().strip() == "berlin-ram-probe"
               for parent in entry.resolve().parents):
            port = "/dev/" + entry.name
            break
    if port:
        break
    time.sleep(.25)
if not port:
    raise SystemExit("No Berlin USB console appeared after fastboot boot")

if resume_launch or monitor_only:
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
    try:
        tty.setraw(fd)
        os.write(fd, NEWLINE)
        time.sleep(.2)
        if resume_launch:
            launch_droidian(fd)
        monitor(fd)
    finally:
        os.close(fd)
    raise SystemExit(0)

digest = hashlib.file_digest(ROOTFS_ZIP.open("rb"), "sha256").hexdigest()
fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
try:
    tty.setraw(fd)
    if resume_transfer:
        print(f"Resuming pending transfer on {port}.", flush=True)
    else:
        time.sleep(.5)
        os.write(fd, b"BERLIN_CONNECT" + NEWLINE)
        time.sleep(.3)
        command = (
            f"mkdir -p /droidian-zip; stty -F /dev/ttyGS0 raw -echo; echo ROOTFS_RX_READY; "
            f"head -c {ROOTFS_ZIP.stat().st_size} > /droidian-zip/rootfs-api33.zip; "
            f"sha256sum /droidian-zip/rootfs-api33.zip; echo ROOTFS_RX_DONE"
        ).encode() + NEWLINE
        os.write(fd, command)
        print(wait_marker(fd, b"ROOTFS_RX_READY" + NEWLINE, 20).decode(errors="replace"), flush=True)
    with ROOTFS_ZIP.open("rb") as source:
        while chunk := source.read(65536):
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view):]
    report = wait_marker(fd, digest.encode(), 180).decode(errors="replace")
    print(report, flush=True)
    if digest not in report:
        raise RuntimeError("Rootfs ZIP checksum mismatch on phone")
    print(wait_marker(fd, b"ROOTFS_RX_DONE" + NEWLINE, 30).decode(errors="replace"), flush=True)

    setup = (
        "insmod /zram.ko && echo zstd > /sys/block/zram0/comp_algorithm && "
        f"echo {ROOTFS_BYTES} > /sys/block/zram0/disksize && "
        "IFS=: read -r zmajor zminor < /sys/block/zram0/dev && "
        "mknod -m 600 /dev/zram0 b $zmajor $zminor && "
        "unzip -p /droidian-zip/rootfs-api33.zip data/rootfs.img > /dev/zram0 && "
        "rm -f /droidian-zip/rootfs-api33.zip && "
        "printf 'ZRAM_ROOTFS_%s\\n' READY"
    ).encode() + NEWLINE
    os.write(fd, setup)
    print(wait_marker(fd, b"ZRAM_ROOTFS_READY" + NEWLINE, 240).decode(errors="replace"), flush=True)
    launch_droidian(fd)
    monitor(fd)
finally:
    os.close(fd)
