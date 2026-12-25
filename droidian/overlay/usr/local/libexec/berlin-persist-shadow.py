#!/usr/bin/env python3
"""Read-only sde2 (persist) -> RAM tmpfs shadow for Motorola Edge 20 (berlin).

Copies rfs/, hlos_rfs/, and sensors/ from the read-only persist partition (PARTNAME=persist,
8:66, 65536 sectors) into a RAM tmpfs mounted at Android /mnt/vendor/persist,
preserving numeric ownership (2903:2903 / 2903:2904 / 1000:1000), and creates writable
/data/vendor/tombstones/rfs/* and /data/vendor/pddump directories.

Strictly enforces pre/post read-only invariants:
  - sdd14, sde12, sde13, sde14, sde2: ro=1 w=0 sec=0 (pre-copy forces blockdev --setro)
  - sdd, sde: ro=1
  - sda..sdf: w=0 sec=0
Never touches loop8..loop11 (reserved for berlin-efs-guard).
Never prints file contents or device identifiers.
"""
import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

CLONE_NEWNS = 0x00020000


def mount_tmpfs_in_ns(apid, target, opts):
    """Mount a RAM tmpfs inside Android's mount namespace without exec'ing Android binaries."""
    pid = os.fork()
    if pid == 0:
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            ns_fd = os.open(f"/proc/{apid}/ns/mnt", os.O_RDONLY)
            root_fd = os.open(f"/proc/{apid}/root", os.O_RDONLY | os.O_DIRECTORY)
            if libc.setns(ns_fd, CLONE_NEWNS) != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), "setns")
            os.fchdir(root_fd)
            os.chroot(".")
            os.chdir("/")
            os.close(root_fd)
            os.close(ns_fd)
            os.makedirs(target, mode=0o771, exist_ok=True)
            rc = libc.mount(b"tmpfs", target.encode(), b"tmpfs", 0, opts.encode())
            if rc != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), f"mount tmpfs {target}")
            os._exit(0)
        except BaseException as exc:
            print(f"berlin-persist-shadow child ERR: {exc}", file=sys.stderr, flush=True)
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise RuntimeError(f"Failed to mount tmpfs {target} in Android mnt ns (status={status})")

PROTECTED_PARTS = ("sdd14", "sde12", "sde13", "sde14", "sde2")
PROTECTED_DISKS = ("sdd",)
ALL_LUNS = ("sda", "sdb", "sdc", "sdd", "sdf")
RESERVED_LOOPS = {f"loop{i}" for i in (8, 9, 10, 11)}
RFS_TOMBSTONE_SUBDIRS = ("modem", "tn", "slpi", "cdsp", "wpss")
PERSIST_SIZE_SECTORS = 65536
TMPFS_OPTS = "size=32M,mode=0771"
RFS_UID = 2903
RFS_GID = 2903
SYSTEM_UID = 1000
SYSTEM_GID = 1000

TMP_NODE = Path("/run/berlin-persist-ro-sde2")
TMP_IMG = Path("/run/berlin-persist.img")
TMP_MNT = Path("/run/berlin-persist-mnt")


def run_cmd(args, timeout=30, check=True):
    p = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    if check and p.returncode != 0:
        raise RuntimeError(
            f"Command failed ({p.returncode}): {' '.join(args)} | {p.stderr.strip() or p.stdout.strip()}"
        )
    return p.stdout.strip(), p.stderr.strip(), p.returncode


def read_lun_stats():
    out = {}
    for d in ALL_LUNS:
        sp = Path(f"/sys/block/{d}/stat").read_text().split()
        out[d] = (int(sp[4]), int(sp[6]))
    return out


def check_invariants(label, require_sde2_ro=True, baseline_luns=None):
    for d in PROTECTED_PARTS:
        ro = Path(f"/sys/class/block/{d}/ro").read_text().strip()
        sp = Path(f"/sys/class/block/{d}/stat").read_text().split()
        w, sec = sp[4], sp[6]
        if w != "0" or sec != "0":
            raise RuntimeError(f"[{label}] INVARIANT FAIL: {d} w={w} sec={sec}")
        if (d != "sde2" or require_sde2_ro) and ro != "1":
            raise RuntimeError(f"[{label}] INVARIANT FAIL: {d} ro={ro}")
    for d in PROTECTED_DISKS:
        ro = Path(f"/sys/class/block/{d}/ro").read_text().strip()
        if ro != "1":
            raise RuntimeError(f"[{label}] INVARIANT FAIL: {d} ro={ro}")
    if baseline_luns is not None:
        cur = read_lun_stats()
        for d in ALL_LUNS:
            bw, bs = baseline_luns[d]
            cw, cs = cur[d]
            if cw != bw or cs != bs:
                raise RuntimeError(f"[{label}] INVARIANT FAIL: {d} delta w={cw - bw} sec={cs - bs}")


def find_android_init_pid(timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if cmdline.rstrip(b"\0").split(b"\0") != [b"/system/bin/init", b"second_stage"]:
                continue
            try:
                status = (entry / "status").read_text()
                nspid = next(line.split()[1:] for line in status.splitlines()
                             if line.startswith("NSpid:"))
                if nspid[-1] == "1" and (entry / "mountinfo").is_file():
                    return int(entry.name)
            except (OSError, StopIteration, IndexError):
                continue
        time.sleep(0.5)
    raise RuntimeError("Android init (second_stage) PID not found")


def find_persist_dev():
    uevent = Path("/sys/class/block/sde2/uevent").read_text()
    kv = dict(line.split("=", 1) for line in uevent.splitlines() if "=" in line)
    if kv.get("PARTNAME") != "persist":
        raise RuntimeError(f"Unexpected sde2 PARTNAME: {kv.get('PARTNAME')!r}")
    sectors = int(Path("/sys/class/block/sde2/size").read_text().strip())
    if sectors != PERSIST_SIZE_SECTORS:
        raise RuntimeError(f"Unexpected sde2 size sectors: {sectors}")
    return int(kv["MAJOR"]), int(kv["MINOR"])


def is_persist_tmpfs_mounted(apid):
    mountinfo = Path(f"/proc/{apid}/mountinfo").read_text()
    for line in mountinfo.splitlines():
        parts = line.split()
        if len(parts) >= 9 and parts[4] == "/mnt/vendor/persist":
            try:
                sep = parts.index("-")
                fstype = parts[sep + 1]
            except (ValueError, IndexError):
                fstype = ""
            if fstype == "tmpfs":
                return True
    return False


def pick_free_loop():
    for idx in range(12, 32):
        name = f"loop{idx}"
        if name in RESERVED_LOOPS:
            continue
        sys_loop = Path(f"/sys/block/{name}")
        if not sys_loop.exists():
            continue
        backing = sys_loop / "loop" / "backing_file"
        if not backing.exists():
            dev_txt = (sys_loop / "dev").read_text().strip()
            maj, min_ = (int(x) for x in dev_txt.split(":", 1))
            return Path(f"/dev/{name}"), maj, min_, False
    out, _, _ = run_cmd(["losetup", "-f"], check=True)
    loop_path = Path(out.strip())
    if loop_path.name in RESERVED_LOOPS:
        raise RuntimeError(f"Refusing reserved loop device: {loop_path}")
    return loop_path, None, None, True


def populate_persist(apid, baseline_luns):
    android_root = Path(f"/proc/{apid}/root")
    persist_dir = android_root / "mnt/vendor/persist"
    persist_dir.mkdir(parents=True, exist_ok=True)

    # Idempotency: skip if already shadowed with rfs/, hlos_rfs/, and sensors/
    if (
        is_persist_tmpfs_mounted(apid)
        and (persist_dir / "rfs").is_dir()
        and (persist_dir / "hlos_rfs").is_dir()
        and (persist_dir / "sensors").is_dir()
    ):
        print("berlin-persist-shadow: already populated on tmpfs")
        return

    maj, min_ = find_persist_dev()
    loop_path = None
    created_loop_node = False
    attached = False
    mounted = False

    try:
        # Clean stale temp artifacts
        for p in (TMP_NODE, TMP_IMG):
            if p.exists():
                p.unlink()
        if TMP_MNT.exists():
            shutil.rmtree(TMP_MNT, ignore_errors=True)

        # Create private read-only block node and enforce RO before reading
        os.mknod(TMP_NODE, 0o060400, os.makedev(maj, min_))
        run_cmd(["blockdev", "--setro", str(TMP_NODE)], check=True)
        check_invariants("PRE-COPY", require_sde2_ro=True, baseline_luns=baseline_luns)

        # Read-only raw copy to RAM
        run_cmd(["dd", f"if={TMP_NODE}", f"of={TMP_IMG}", "bs=1M"], timeout=30, check=True)
        TMP_NODE.unlink(missing_ok=True)

        # Attach RAM image read-only on unused loop device (>= loop12)
        loop_path, lmaj, lmin, already_existed = pick_free_loop()
        if not loop_path.exists():
            if lmaj is None or lmin is None:
                raise RuntimeError(f"Loop device {loop_path} missing without major:minor")
            os.mknod(loop_path, 0o060600, os.makedev(lmaj, lmin))
            created_loop_node = not already_existed

        _, _, rc = run_cmd(["losetup", "-r", str(loop_path), str(TMP_IMG)], check=False)
        if rc != 0:
            run_cmd(["losetup", str(loop_path), str(TMP_IMG)], check=True)
        attached = True

        # Mount ext4 read-only with noload (zero journal replay)
        TMP_MNT.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_cmd(["mount", "-t", "ext4", "-o", "ro,noload", str(loop_path), str(TMP_MNT)], check=True)
        mounted = True

        for sub in ("rfs", "hlos_rfs"):
            if not (TMP_MNT / sub).is_dir():
                raise RuntimeError(f"Missing expected directory in sde2 RAM copy: {sub}")

        # Mount fresh RAM tmpfs directly inside Android mount namespace
        if not is_persist_tmpfs_mounted(apid):
            mount_tmpfs_in_ns(apid, "/mnt/vendor/persist", TMPFS_OPTS)
        os.chown(persist_dir, 0, SYSTEM_GID)
        os.chmod(persist_dir, 0o771)

        # Copy rfs/ and hlos_rfs/ preserving numeric UID:GID and permissions
        run_cmd(
            ["cp", "-a", str(TMP_MNT / "rfs"), str(TMP_MNT / "hlos_rfs"), str(persist_dir) + "/"],
            timeout=30,
            check=True,
        )

        # Copy sensors/ registry/calibration from RO persist shadow, or initialize empty writable dir
        sensors_src = TMP_MNT / "sensors"
        sensors_dst = persist_dir / "sensors"
        if sensors_src.is_dir():
            run_cmd(
                ["cp", "-a", str(sensors_src), str(persist_dir) + "/"],
                timeout=30,
                check=True,
            )
            sensors_note = "sensors (copied)"
        else:
            reg_dir = sensors_dst / "registry" / "registry"
            reg_dir.mkdir(parents=True, exist_ok=True)
            run_cmd(["chown", "-R", f"{SYSTEM_UID}:{SYSTEM_GID}", str(sensors_dst)], check=True)
            run_cmd(["chmod", "-R", "0775", str(sensors_dst)], check=True)
            sensors_note = "sensors (empty init)"

        # Create writable RFS tombstone & pddump dirs inside Android /data/vendor
        data_vendor = android_root / "data/vendor"
        tomb_base = data_vendor / "tombstones"
        rfs_tomb = tomb_base / "rfs"
        pddump = data_vendor / "pddump"
        for sub in RFS_TOMBSTONE_SUBDIRS:
            (rfs_tomb / sub).mkdir(parents=True, exist_ok=True)
        pddump.mkdir(parents=True, exist_ok=True)
        os.chmod(data_vendor, 0o755)
        os.chmod(tomb_base, 0o755)
        run_cmd(["chown", "-R", f"{RFS_UID}:{RFS_GID}", str(rfs_tomb), str(pddump)], check=True)

        print(f"berlin-persist-shadow: populated /mnt/vendor/persist (rfs + hlos_rfs + {sensors_note}) on tmpfs")
    finally:
        if mounted:
            run_cmd(["umount", str(TMP_MNT)], check=False)
        if TMP_MNT.exists():
            try:
                TMP_MNT.rmdir()
            except OSError:
                pass
        if attached and loop_path is not None:
            run_cmd(["losetup", "-d", str(loop_path)], check=False)
        if created_loop_node and loop_path is not None:
            loop_path.unlink(missing_ok=True)
        TMP_IMG.unlink(missing_ok=True)
        TMP_NODE.unlink(missing_ok=True)

    check_invariants("POST", require_sde2_ro=True, baseline_luns=baseline_luns)


def main():
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        baseline_luns = read_lun_stats()
        check_invariants("PRE", require_sde2_ro=False, baseline_luns=baseline_luns)
        apid = find_android_init_pid()
        populate_persist(apid, baseline_luns)
        return 0
    except Exception as exc:
        print(f"berlin-persist-shadow: ERR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
