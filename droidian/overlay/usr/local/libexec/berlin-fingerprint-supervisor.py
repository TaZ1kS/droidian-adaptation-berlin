#!/usr/bin/env python3
"""Supervisor for Motorola Edge 20 (berlin) Goodix fingerprint stack.

Loads the matching goodix_fod_mmi.ko driver, stages QSEECom stubs and
persistent Goodix/TZ storage into lxc@android, creates dynamic device nodes
reading major:minor from sysfs, and supervises qseecomd, gatekeeper@1.0, and
android.hardware.biometrics.fingerprint@2.1 via nsenter (host device cgroup).
"""

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

MODULE_NAME = "goodix_fod_mmi"
MODULE_PATH = Path("/usr/local/lib/modules/goodix_fod_mmi.ko")
STUB_SRC_DIR = Path("/usr/local/lib/berlin-qsee-stubs")
STUB_DST_DIR = Path("/android/data/vendor/qsee-stubs")
PERSIST_ROOT = Path("/var/lib/berlin-fingerprint")

STATE_DIRS = [
    (PERSIST_ROOT / "tzstorage", Path("/android/data/vendor/tzstorage"), 0o700),
    (PERSIST_ROOT / "gf_data", Path("/android/data/vendor/gf_data"), 0o700),
    (PERSIST_ROOT / "fps", Path("/android/data/vendor/.fps"), 0o700),
    (PERSIST_ROOT / "qsee", Path("/android/data/misc/qsee"), 0o700),
    (PERSIST_ROOT / "vendor_de", Path("/android/data/vendor_de"), 0o770),
]

DEV_NODES = [
    ("/dev/qseecom", Path("/sys/class/qseecom/qseecom/dev"), 0o660),
    ("/dev/smcinvoke", Path("/sys/class/smcinvoke/smcinvoke/dev"), 0o660),
    ("/dev/ufs-bsg", Path("/sys/class/bsg/ufs-bsg0/dev"), 0o660),
    ("/dev/0:0:0:49476", Path("/sys/class/bsg/0:0:0:49476/dev"), 0o660),
    ("/dev/goodix_fp", Path("/sys/class/goodix_fp/goodix_fp/dev"), 0o660),
    ("/dev/uinput", Path("/sys/class/misc/uinput/dev"), 0o660),
]

STOP_REQUESTED = False
CHILDREN = []


def log(msg: str) -> None:
    print(f"[berlin-fp] {msg}", flush=True)


def sd_notify(msg: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode("utf-8"))
    except OSError as exc:
        log(f"sd_notify failed: {exc}")


def handle_signal(signum, _frame) -> None:
    global STOP_REQUESTED
    log(f"signal {signum} received, shutting down")
    STOP_REQUESTED = True


def ensure_kernel_module() -> None:
    modules = Path("/proc/modules").read_text(encoding="utf-8", errors="ignore")
    if any(line.startswith(MODULE_NAME + " ") for line in modules.splitlines()):
        log(f"{MODULE_NAME} already loaded")
        return
    if not MODULE_PATH.is_file():
        raise FileNotFoundError(f"missing {MODULE_PATH}")
    subprocess.run(["/sbin/insmod", str(MODULE_PATH)], check=True)
    log(f"loaded {MODULE_PATH}")


def wait_for_init_pid(timeout: float = 60.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not STOP_REQUESTED:
        res = subprocess.run(
            ["/usr/bin/pgrep", "-f", "^/system/bin/init second_stage$"],
            capture_output=True,
            text=True,
        )
        pids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        if pids:
            return pids[0]
        time.sleep(0.5)
    raise TimeoutError("lxc@android init second_stage PID not found")


def nsenter_cmd(pid: str, *args: str) -> list[str]:
    return ["/usr/bin/nsenter", "-t", pid, "-m", "-p", "-r", "-w", "--", *args]


def check_efs_guard() -> None:
    for dev in ("sdd14", "sde12", "sde13", "sde14", "sde2"):
        ro_path = Path(f"/sys/class/block/{dev}/ro")
        if ro_path.is_file() and ro_path.read_text().strip() != "1":
            raise RuntimeError(f"EFS guard violation: {dev} is not read-only")


def copy_tree_contents(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = dst / item.name
        st = item.stat()
        if item.is_dir():
            if not target.exists():
                target.mkdir(parents=True, exist_ok=True)
                os.chown(target, st.st_uid, st.st_gid)
                os.chmod(target, st.st_mode & 0o7777)
            copy_tree_contents(item, target)
        else:
            if not target.exists() or st.st_mtime > target.stat().st_mtime or st.st_size != target.stat().st_size:
                shutil.copy2(item, target)
                os.chown(target, st.st_uid, st.st_gid)
                os.chmod(target, st.st_mode & 0o7777)


def restore_persistent_state() -> None:
    for persist_dir, runtime_dir, mode in STATE_DIRS:
        persist_dir.mkdir(parents=True, exist_ok=True)
        os.chown(persist_dir, 1000, 1000)
        os.chmod(persist_dir, mode)
        runtime_dir.mkdir(parents=True, exist_ok=True)
        os.chown(runtime_dir, 1000, 1000)
        os.chmod(runtime_dir, mode)
        copy_tree_contents(persist_dir, runtime_dir)
    # Ensure goodix subdir and tqs exist with system ownership
    for extra in (
        Path("/android/data/vendor/tzstorage/goodix"),
        Path("/android/data/vendor/tqs"),
    ):
        extra.mkdir(parents=True, exist_ok=True)
        os.chown(extra, 1000, 1000)
        os.chmod(extra, 0o700)
    STUB_DST_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("libssd.so", "libberlin_rpmb_bootdev.so", "libberlin_km_init.so", "libberlin_gk_fix.so"):
        src = STUB_SRC_DIR / name
        dst = STUB_DST_DIR / name
        if not src.is_file():
            raise FileNotFoundError(f"missing stub {src}")
        shutil.copy2(src, dst)
        os.chmod(dst, 0o755)
    log("restored stubs and persistent Goodix/TZ state")


def save_persistent_state() -> None:
    for persist_dir, runtime_dir, _mode in STATE_DIRS:
        if runtime_dir.is_dir():
            try:
                copy_tree_contents(runtime_dir, persist_dir)
            except OSError as exc:
                log(f"save warning for {runtime_dir}: {exc}")


def setup_container_devices(pid: str) -> None:
    cmds = []
    for dev_path, sysdev, mode in DEV_NODES:
        deadline = time.monotonic() + 30.0
        while not sysdev.is_file() and time.monotonic() < deadline and not STOP_REQUESTED:
            time.sleep(0.5)
        if not sysdev.is_file():
            raise FileNotFoundError(f"missing sysfs device file {sysdev}")
        major_str, minor_str = sysdev.read_text(encoding="utf-8").strip().split(":", 1)
        major, minor = int(major_str), int(minor_str)
        cmds.append(
            f"rm -f '{dev_path}' && mknod -m {oct(mode)[2:]} '{dev_path}' c {major} {minor} "
            f"&& chown 1000:1000 '{dev_path}' && chmod 0660 '{dev_path}'"
        )
    cmds.append(
        "mkdir -p /mnt/vendor/persist/data && chown 1000:1000 /mnt/vendor/persist/data"
    )
    script = "export PATH=/vendor/bin:/system/bin; " + " && ".join(cmds)
    subprocess.run(nsenter_cmd(pid, "/system/bin/sh", "-c", script), check=True)
    log("prepared container device nodes")


def wait_for_listeners(pid: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not STOP_REQUESTED:
        res = subprocess.run(
            nsenter_cmd(pid, "/system/bin/getprop", "vendor.sys.listeners.registered"),
            capture_output=True,
            text=True,
        )
        if res.stdout.strip() == "true":
            log("QSEECom listeners registered")
            return
        time.sleep(0.3)
    raise TimeoutError("vendor.sys.listeners.registered did not become true")


def init_keymaster_hmac(pid: str) -> None:
    log("initializing Keymaster 4.1 shared HMAC key")
    res = subprocess.run(
        nsenter_cmd(
            pid,
            "/system/bin/env",
            "PATH=/vendor/bin:/system/bin",
            "ANDROID_ROOT=/system",
            "ANDROID_DATA=/data",
            "LD_LIBRARY_PATH=/vendor/lib64:/vendor/lib64/hw:/system/lib64",
            "LD_PRELOAD=/data/vendor/qsee-stubs/libberlin_km_init.so",
            "/vendor/bin/hw/android.hardware.keymaster@4.1-service-qti",
        ),
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Keymaster HMAC init failed with exit code {res.returncode}")
    log("Keymaster 4.1 shared HMAC initialized")


def wait_for_binder_service(fqname: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not STOP_REQUESTED:
        res = subprocess.run(
            ["/usr/bin/binder-wait", fqname],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            log(f"binder service ready: {fqname}")
            return
        time.sleep(0.5)
    raise TimeoutError(f"binder service not ready: {fqname}")


def start_daemon(name: str, cmd: list[str]) -> subprocess.Popen:
    log(f"starting {name}")
    proc = subprocess.Popen(cmd, start_new_session=True)
    CHILDREN.append((name, proc))
    return proc


def stop_children() -> None:
    for name, proc in reversed(CHILDREN):
        if proc.poll() is None:
            log(f"stopping {name} (pgid={proc.pid})")
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 5.0
    for _name, proc in reversed(CHILDREN):
        if proc.poll() is None:
            rem = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2.0)
    CHILDREN.clear()


def cleanup_stale_daemons() -> None:
    for pattern in (
        "/vendor/bin/hw/android.hardware.biometrics.fingerprint@2.1-service.berlin",
        "/vendor/bin/hw/android.hardware.gatekeeper@1.0-service-qti",
        "/vendor/bin/qseecomd",
    ):
        subprocess.run(["/usr/bin/pkill", "-f", pattern], capture_output=True)
    time.sleep(0.5)


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        check_efs_guard()
        ensure_kernel_module()
        pid = wait_for_init_pid()
        log(f"lxc@android init PID={pid}")
        restore_persistent_state()
        setup_container_devices(pid)
        cleanup_stale_daemons()

        # 1. qseecomd (with libssd stub + bootdevice readlink shim; real librpmb!)
        start_daemon(
            "qseecomd",
            nsenter_cmd(
                pid,
                "/system/bin/env",
                "PATH=/vendor/bin:/system/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "LD_LIBRARY_PATH=/vendor/lib64:/system/lib64",
                "LD_PRELOAD=/data/vendor/qsee-stubs/libssd.so:/data/vendor/qsee-stubs/libberlin_rpmb_bootdev.so",
                "/vendor/bin/qseecomd",
            ),
        )
        wait_for_listeners(pid)

        # 1b. Initialize Keymaster 4.1 TA shared HMAC key (required by gatekeeper@1.0)
        init_keymaster_hmac(pid)

        # 2. gatekeeper@1.0-service-qti
        start_daemon(
            "gatekeeper@1.0",
            nsenter_cmd(
                pid,
                "/system/bin/env",
                "PATH=/vendor/bin:/system/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "LD_LIBRARY_PATH=/vendor/lib64:/vendor/lib64/hw:/system/lib64",
                "LD_PRELOAD=/data/vendor/qsee-stubs/libberlin_gk_fix.so",
                "/vendor/bin/hw/android.hardware.gatekeeper@1.0-service-qti",
            ),
        )
        wait_for_binder_service("android.hardware.gatekeeper@1.0::IGatekeeper/default")

        # 3. android.hardware.biometrics.fingerprint@2.1-service.berlin
        start_daemon(
            "fingerprint@2.1",
            nsenter_cmd(
                pid,
                "/system/bin/env",
                "PATH=/vendor/bin:/system/bin",
                "ANDROID_ROOT=/system",
                "ANDROID_DATA=/data",
                "LD_LIBRARY_PATH=/vendor/lib64:/vendor/lib64/hw:/system/lib64",
                "/vendor/bin/hw/android.hardware.biometrics.fingerprint@2.1-service.berlin",
            ),
        )
        wait_for_binder_service(
            "android.hardware.biometrics.fingerprint@2.1::IBiometricsFingerprint/default"
        )

        save_persistent_state()
        sd_notify("READY=1")
        log("all fingerprint services ready")

        last_save = time.monotonic()
        while not STOP_REQUESTED:
            for name, proc in CHILDREN:
                rc = proc.poll()
                if rc is not None:
                    log(f"{name} exited unexpectedly with code {rc}")
                    return 1
            if time.monotonic() - last_save >= 15.0:
                save_persistent_state()
                last_save = time.monotonic()
            time.sleep(1.0)
        return 0
    except Exception as exc:
        log(f"ERROR: {exc}")
        return 1
    finally:
        save_persistent_state()
        stop_children()


if __name__ == "__main__":
    sys.exit(main())
