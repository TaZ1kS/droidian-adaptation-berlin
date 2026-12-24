#!/usr/bin/env python3
"""Berlin (SM7325) Spectra Camera HAL & Droidian Bridge Supervisor.

Idempotently prepares firmware symlinks, kernel modules, Android /dev nodes,
runtime directories, the 6-symbol libberlin_cam_shim.so, and supervises:
  - mediaswcodec (without LD_PRELOAD)
  - android.hardware.camera.provider@2.4-service_64 (with LD_PRELOAD shim)
  - minimediaservice
  - camera_service

Automatically respawns any daemon that exits (handles transient Scudo startup
race and abrupt client HidlStatus disconnects) and cleans up all child process
groups on SIGTERM/SIGINT.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time

VENDOR_FW_HOST = Path("/var/lib/lxc/android/rootfs/vendor/firmware")
HOST_FW_DIR = Path("/lib/firmware")
FW_FILES = ("CAMERA_ICP.elf", "CAMERA_ICP_170.elf")

MODULES = ("camera", "wl2864c", "cci_intf")
MOD_SEARCH_DIRS = (Path("/usr/local/lib/berlin-camera"), Path("/run"))
SHIM_CANDIDATES = (
    Path("/usr/local/lib/berlin-camera/libberlin_cam_shim.so"),
    Path("/run/berlin-cam-shim.so"),
)

_stop = False


def log(msg: str) -> None:
    print(f"berlin-camera: {msg}", flush=True)


def handle_signal(signum: int, _frame: object) -> None:
    global _stop
    log(f"received signal {signum}, shutting down children")
    _stop = True


def find_android_pid(timeout: float = 30.0) -> int:
    deadline = time.monotonic() + timeout
    while not _stop and time.monotonic() < deadline:
        res = subprocess.run(
            ["pgrep", "-f", "init second_stage"],
            capture_output=True,
            text=True,
        )
        for line in res.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        time.sleep(0.5)
    raise RuntimeError("Android init second_stage PID not found")


def nsenter_cmd(apid: int, *args: str) -> list[str]:
    return [
        "nsenter",
        "-t",
        str(apid),
        "-m",
        "-p",
        "-u",
        "-i",
        "-n",
        "-r",
        *args,
    ]


def ensure_firmware(android_root: Path) -> None:
    HOST_FW_DIR.mkdir(parents=True, exist_ok=True)
    android_fw = android_root / "lib/firmware"
    android_fw.mkdir(parents=True, exist_ok=True)
    for fw in FW_FILES:
        host_dst = HOST_FW_DIR / fw
        host_src = VENDOR_FW_HOST / fw
        if not host_dst.exists() and host_src.exists():
            if host_dst.is_symlink():
                host_dst.unlink()
            host_dst.symlink_to(host_src)
            log(f"linked host firmware {host_dst} -> {host_src}")
        and_dst = android_fw / fw
        and_src = Path("/vendor/firmware") / fw
        if not and_dst.is_symlink() or os.readlink(and_dst) != str(and_src):
            if and_dst.exists() or and_dst.is_symlink():
                and_dst.unlink()
            and_dst.symlink_to(and_src)
            log(f"linked android firmware {and_dst} -> {and_src}")


def loaded_modules() -> set[str]:
    mods: set[str] = set()
    proc_mods = Path("/proc/modules")
    if proc_mods.is_file():
        for line in proc_mods.read_text().splitlines():
            if line:
                mods.add(line.split()[0])
    return mods


def ensure_modules() -> None:
    have = loaded_modules()
    for mod in MODULES:
        if mod in have:
            continue
        ko_path: Path | None = None
        for d in MOD_SEARCH_DIRS:
            for name in (f"{mod}.ko", f"berlin-{mod}.ko"):
                cand = d / name
                if cand.is_file():
                    ko_path = cand
                    break
            if ko_path is not None:
                break
        if ko_path is None:
            raise FileNotFoundError(f"Kernel module {mod}.ko not found")
        log(f"loading {ko_path}")
        res = subprocess.run(["/sbin/insmod", str(ko_path)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"insmod {ko_path} failed ({res.returncode}): {res.stderr.strip()}")
        have.add(mod)

    deadline = time.monotonic() + 10.0
    last_count = -1
    stable_ticks = 0
    while not _stop and time.monotonic() < deadline:
        if Path("/sys/class/video4linux/video0").exists() and Path("/sys/bus/media/devices/media0").exists():
            count = len(list(Path("/sys/class/video4linux").glob("*/dev"))) + len(
                list(Path("/sys/bus/media/devices").glob("*/dev"))
            )
            if count >= 20 and count == last_count:
                stable_ticks += 1
                if stable_ticks >= 3:
                    return
            else:
                stable_ticks = 0
                last_count = count
        time.sleep(0.25)
    if Path("/sys/class/video4linux/video0").exists() and Path("/sys/bus/media/devices/media0").exists():
        log(f"warn: camera nodes still settling at count={last_count}, continuing")
        return
    raise RuntimeError("video0/media0 did not appear within 10s")


def make_char_node(target: Path, maj: int, minor: int) -> None:
    devnum = os.makedev(maj, minor)
    if target.exists():
        st = target.lstat()
        if stat.S_ISCHR(st.st_mode) and st.st_rdev == devnum:
            os.chmod(target, 0o666)
            return
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    os.mknod(target, stat.S_IFCHR | 0o666, devnum)
    os.chmod(target, 0o666)


def ensure_dev_nodes_and_dirs(android_root: Path) -> None:
    dev_root = android_root / "dev"
    globs = (
        Path("/sys/class/video4linux").glob("*/dev"),
        Path("/sys/bus/media/devices").glob("*/dev"),
        Path("/sys/class/misc").glob("cci_intf/dev"),
        Path("/sys/class/fastrpc").glob("*/dev"),
        Path("/sys/class/misc").glob("adsprpc-smd*/dev"),
    )
    count = 0
    for it in globs:
        for dev_file in it:
            try:
                mm = dev_file.read_text().strip()
                maj_s, min_s = mm.split(":", 1)
                make_char_node(dev_root / dev_file.parent.name, int(maj_s), int(min_s))
                count += 1
            except OSError as exc:
                log(f"warn: skipping {dev_file}: {exc}")
    log(f"ensured {count} camera/fastrpc device nodes in Android /dev")

    for rel in (
        "data/vendor/camera",
        "data/vendor/misc/imager",
        "dev/socket/camera_service",
        "mnt/vendor/persist/camera",
    ):
        d = android_root / rel
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o775)


def ensure_shim(android_root: Path) -> None:
    dst = android_root / "data/vendor/camera/libberlin_cam_shim.so"
    src: Path | None = None
    for cand in SHIM_CANDIDATES:
        if cand.is_file():
            src = cand
            break
    if src is None:
        if dst.is_file():
            os.chmod(dst, 0o644)
            return
        raise FileNotFoundError("libberlin_cam_shim.so not found")
    shutil.copyfile(src, dst)
    os.chmod(dst, 0o644)
    log(f"installed shim {src} -> {dst} ({dst.stat().st_size} B)")


def prepare_android(apid: int) -> None:
    subprocess.run(
        nsenter_cmd(apid, "/system/bin/setprop", "ctl.stop", "test-swcodec"),
        capture_output=True,
    )
    subprocess.run(
        nsenter_cmd(apid, "/system/bin/sh", "/system/bin/micshm.sh"),
        capture_output=True,
    )


def count_cameras(apid: int) -> int:
    try:
        res = subprocess.run(
            nsenter_cmd(apid, "/system/bin/dumpsys", "media.camera"),
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return -1
    for line in res.stdout.splitlines():
        if "Number of camera devices:" in line:
            parts = line.rsplit(":", 1)
            if len(parts) == 2 and parts[1].strip().isdigit():
                return int(parts[1].strip())
    return 0


class ManagedDaemon:
    def __init__(self, name: str, cmd: list[str], log_path: Path) -> None:
        self.name = name
        self.cmd = cmd
        self.log_path = log_path
        self.proc: subprocess.Popen[bytes] | None = None
        self.started_at = 0.0
        self.next_start = 0.0
        self.backoff = 1.0
        self.restarts = 0

    def start(self) -> None:
        lf = open(self.log_path, "ab", buffering=0)
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            lf.close()
        self.started_at = time.monotonic()
        log(f"started {self.name} pid={self.proc.pid}")

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return
            time.sleep(0.1)
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass

    def check(self, now: float) -> bool:
        """Return True if process was (re)started."""
        if self.proc is None:
            if now >= self.next_start:
                self.start()
                return True
            return False
        rc = self.proc.poll()
        if rc is None:
            if self.backoff > 1.0 and (now - self.started_at) > 15.0:
                self.backoff = 1.0
            return False
        alive = now - self.started_at
        self.restarts += 1
        log(f"{self.name} exited rc={rc} after {alive:.1f}s (restarts={self.restarts}, backoff={self.backoff:.1f}s)")
        self.proc = None
        self.next_start = now + self.backoff
        self.backoff = min(5.0, self.backoff * 1.5) if alive < 15.0 else 1.0
        return False


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    apid = find_android_pid()
    android_root = Path(f"/proc/{apid}/root")
    log(f"using Android init PID={apid}")

    ensure_firmware(android_root)
    ensure_modules()
    ensure_dev_nodes_and_dirs(android_root)
    ensure_shim(android_root)
    prepare_android(apid)

    daemons = [
        ManagedDaemon(
            "mediaswcodec",
            nsenter_cmd(
                apid,
                "/system/bin/env",
                "PATH=/apex/com.android.media.swcodec/bin:/system/bin:/vendor/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "/apex/com.android.media.swcodec/bin/mediaswcodec",
            ),
            Path("/run/berlin-swcodec.log"),
        ),
        ManagedDaemon(
            "camera_provider",
            nsenter_cmd(
                apid,
                "/system/bin/env",
                "PATH=/vendor/bin:/system/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "LD_PRELOAD=/data/vendor/camera/libberlin_cam_shim.so",
                "/vendor/bin/hw/android.hardware.camera.provider@2.4-service_64",
            ),
            Path("/run/berlin-camera-provider.log"),
        ),
        ManagedDaemon(
            "minimediaservice",
            nsenter_cmd(
                apid,
                "/system/bin/env",
                "PATH=/vendor/bin:/system/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "/system/bin/minimediaservice",
            ),
            Path("/run/berlin-minimedia.log"),
        ),
        ManagedDaemon(
            "camera_service",
            nsenter_cmd(
                apid,
                "/system/bin/env",
                "PATH=/vendor/bin:/system/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "/system/bin/camera_service",
            ),
            Path("/run/berlin-camera-service.log"),
        ),
    ]

    need_ready_check = True
    ready_logged = False
    try:
        while not _stop:
            now = time.monotonic()
            for d in daemons:
                if d.name == "camera_provider" and d.proc is None and d.restarts > 0 and now >= d.next_start:
                    ensure_dev_nodes_and_dirs(android_root)
                restarted = d.check(now)
                if restarted and d.name in ("camera_provider", "camera_service"):
                    need_ready_check = True
                    ready_logged = False
            if need_ready_check and not ready_logged:
                cp = daemons[1].proc
                cs = daemons[3].proc
                if cp is not None and cp.poll() is None and cs is not None and cs.poll() is None:
                    nc = count_cameras(apid)
                    if nc >= 2:
                        log(f"BERLIN_CAMERA_READY devices={nc}")
                        ready_logged = True
                        need_ready_check = False
            time.sleep(1.0)
    finally:
        for d in reversed(daemons):
            d.stop()
        log("stopped all camera daemons cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
