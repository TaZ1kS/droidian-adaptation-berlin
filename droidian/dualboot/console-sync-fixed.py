#!/usr/bin/env python3
"""Run bounded, framed commands on Berlin's temporary Droidian console."""

import argparse
import base64
import fcntl
import hashlib
import io
import os
from pathlib import Path
import secrets
import select
import shlex
import sys
import tempfile
import termios
import time
import tty


EFS_GATE = r"""awk '
FNR == 1 {
    split(FILENAME, path, "/")
    printf "%s writes=%s sectors=%s\n", path[5], $5, $7
    if (NF < 7 || $5 != "0" || $7 != "0") failed=1
    seen++
}
END {exit (failed || seen != 4)}
' /sys/block/sdd/sdd14/stat /sys/block/sde/sde12/stat \
  /sys/block/sde/sde13/stat /sys/block/sde/sde14/stat || exit 90
"""

SYSTEMD_LOOKUP = (
    'p=; for d in /proc/[0-9]*; do '
    'read -r c 2>/dev/null < "$d/comm" || continue; '
    '[ "$c" = systemd ] && { p=${d##*/}; break; }; done; '
)


def berlin_port():
    ports = [
        Path("/dev") / entry.name
        for entry in Path("/sys/class/tty").glob("ttyACM*")
        if any((parent / "serial").is_file()
               and (parent / "serial").read_text().strip() == "berlin-ram-probe"
               for parent in entry.resolve().parents)
    ]
    if len(ports) != 1:
        raise RuntimeError(f"Expected one Berlin ACM port, found {len(ports)}")
    return ports[0]


class Console:
    def __init__(self, fd):
        self.fd = fd
        self.pending = bytearray()

    def reset_input(self):
        termios.tcflush(self.fd, termios.TCIFLUSH)
        self.pending.clear()

    def send(self, line, deadline):
        remaining = memoryview(line)
        while remaining:
            if not select.select([], [self.fd], [], max(0, deadline - time.monotonic()))[1]:
                raise TimeoutError("USB write timed out")
            try:
                written = os.write(self.fd, remaining[:128])
                remaining = remaining[written:]
                if remaining:
                    time.sleep(0.005)
            except BlockingIOError:
                continue

    def lines(self, deadline):
        while time.monotonic() < deadline:
            while (end := self.pending.find(b"\n")) >= 0:
                line = bytes(self.pending[:end]).rstrip(b"\r")
                del self.pending[:end + 1]
                yield line
                if time.monotonic() >= deadline:
                    return
            if len(self.pending) > 64 * 1024:
                self.pending.clear()
            if not select.select([self.fd], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            if not data:
                raise EOFError("Berlin USB disconnected")
            self.pending.extend(data)

    def sync(self, *, interrupt=False, reconnect=False):
        self.reset_input()
        nonce = secrets.token_hex(12)
        deadline = time.monotonic() + 12
        # Wake initramfs handshake first; an existing shell treats the
        # marker as a harmless unknown command.
        if interrupt:
            self.send(b"\x03\n", deadline)
            time.sleep(0.25)
        self.send(b"BERLIN_CONNECT\n", deadline)
        time.sleep(1.25)
        # Restore signal processing on the phone: USB file transfer uses raw mode.
        # Split the marker so an echoed command cannot satisfy synchronization.
        line = (
            "if [ -c /dev/ttyGS0 ]; then "
            "stty -F /dev/ttyGS0 icanon isig -echo -ixon -ixoff eof '^D' intr '^C'; fi; "
            f"printf '\\n%s%s\\n' BR_SYNC_ {nonce}\n"
        )
        self.send(line.encode(), deadline)
        if any(line == f"BR_SYNC_{nonce}".encode() for line in self.lines(deadline)):
            return
        raise TimeoutError("Berlin shell did not acknowledge synchronization")

    def run(self, script, timeout, output):
        self.sync()
        nonce = secrets.token_hex(12)
        encoded = base64.b64encode(
            ("export PAGER=cat SYSTEMD_PAGER=cat SYSTEMD_COLORS=0 TERM=dumb\n"
             + EFS_GATE + "\n" + script).encode()
        ).decode()
        runner = (
            "umask 077; t=$(mktemp /dev/.berlin-console.XXXXXX) || exit 1; "
            "trap 'rm -- \"$t\"' EXIT; "
            + SYSTEMD_LOOKUP
            + f"if [ -n \"$p\" ]; then printf %s {shlex.quote(encoded)} | base64 -d | "
            '/bin/busybox nsenter -t "$p" -m -p /bin/busybox chroot "/proc/$p/root" '
            "/bin/sh >\"$t\" 2>&1; rc=$?; "
            "else echo 'Droidian systemd unavailable' >\"$t\"; rc=91; fi; "
            f"printf '\\n%s%s\\n' BR_DATA_ {nonce}; "
            f"base64 \"$t\" | while IFS= read -r row; do "
            f"printf '%s%s %s\\n' BR_ROW_ {nonce} \"$row\"; done; "
            'digest=$(sha256sum "$t"); '
            f"printf '\\n%s%s=%s %s\\n' BR_DONE_ {nonce} \"$rc\" \"${{digest%% *}}\""
        )
        line = f"/bin/sh -c {shlex.quote(runner)} </dev/null\n".encode()
        if len(line) > 3900:
            raise ValueError("Command exceeds the serial terminal line limit")
        deadline = time.monotonic() + timeout
        start = f"BR_DATA_{nonce}".encode()
        done = f"BR_DONE_{nonce}=".encode()
        row = f"BR_ROW_{nonce} ".encode()
        inside = False
        self.send(line, deadline)
        digest = hashlib.sha256()
        with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as captured:
            for response in self.lines(deadline):
                if response == start:
                    inside = True
                elif inside and response.startswith(row):
                    payload = base64.b64decode(response[len(row):], validate=True)
                    digest.update(payload)
                    captured.write(payload)
                elif inside and response.startswith(done):
                    rc, expected_digest = response[len(done):].split()
                    if digest.hexdigest().encode() != expected_digest:
                        raise RuntimeError("USB command output failed its integrity check")
                    captured.seek(0)
                    while chunk := captured.read(65536):
                        output.write(chunk)
                    output.flush()
                    return int(rc)
        raise TimeoutError("Command result unknown after timeout")


def upload(console, source, destination, timeout):
    """Upload one file into /run using the same EFS-gated command protocol."""
    target = Path(destination)
    if target.parent != Path("/run") or not target.name.startswith("berlin-"):
        raise ValueError("Upload destination must be /run/berlin-<name>")
    pending = shlex.quote(f"/run/.berlin-upload-{secrets.token_hex(8)}")
    target = shlex.quote(str(target))

    def checked(command, output):
        status = console.run(command, timeout, output)
        if status and isinstance(output, io.BytesIO):
            sys.stdout.buffer.write(output.getvalue())
            sys.stdout.buffer.flush()
        return status

    with Path(source).open("rb") as stream:
        status = checked(f"(umask 077; set -C; : > {pending})", sys.stdout.buffer)
        if status:
            return status
        digest = hashlib.sha256()
        for index, block in enumerate(iter(lambda: stream.read(1100), b""), 1):
            digest.update(block)
            payload = base64.b64encode(block).decode()
            status = checked(f"printf %s {shlex.quote(payload)} | base64 -d >> {pending}",
                             io.BytesIO())
            if status:
                return status
            if index % 50 == 0:
                print(f"Uploaded {index} chunks", file=sys.stderr)
    return checked(f"printf '%s  %s\\n' {digest.hexdigest()} {pending} | sha256sum -c && "
                   f"mv -- {pending} {target}", sys.stdout.buffer)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("-c", "--command", action="append")
    actions.add_argument("--upload", nargs=2, metavar=("SOURCE", "DESTINATION"))
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--reconnect", action="store_true",
                        help="try the initramfs handshake if initial synchronization fails")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        fd = os.open(berlin_port(), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.ioctl(fd, termios.TIOCEXCL)
            original = termios.tcgetattr(fd)
            tty.setraw(fd)
            console = Console(fd)
            if args.reconnect:
                try:
                    console.sync()
                except TimeoutError:
                    console.sync(interrupt=True, reconnect=True)
            if args.upload:
                return upload(console, *args.upload, args.timeout)
            for command in args.command:
                try:
                    rc = console.run(command, args.timeout, sys.stdout.buffer)
                except TimeoutError as failure:
                    try:
                        console.sync(interrupt=True)
                    except (TimeoutError, EOFError, OSError):
                        print("USB console resynchronization failed", file=sys.stderr)
                    else:
                        print("USB console resynchronized", file=sys.stderr)
                    raise failure
                if rc:
                    return rc
        finally:
            if "original" in locals():
                try:
                    termios.tcsetattr(fd, termios.TCSANOW, original)
                    fcntl.ioctl(fd, termios.TIOCNXCL)
                except OSError:
                    pass
            os.close(fd)
    except (OSError, ValueError, RuntimeError, EOFError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
