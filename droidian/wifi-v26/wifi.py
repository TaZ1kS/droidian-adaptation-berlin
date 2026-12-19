"""One boot, one modem holder and one WLAN command. Run under Droidian systemd."""
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import time

os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
RAM = Path("/run/berlin-efs")
CG = Path("/sys/fs/cgroup/lxc.payload.android")
BASE = Path("/usr/lib/berlin")
FW = Path("/vendor/firmware_mnt/image")
SSR = Path("/sys/bus/msm_subsys/devices")
# Linux partition, GPT label, SCSI minor, bytes, dedicated RAM loop, Android aliases.
EFS = (
    ("sdd14", "fsg_a", 62, 134217728, 8, ("fsg_a",)),
    ("sde12", "modemst1", 76, 3145728, 9, ("modemst1", "modemst1_a")),
    ("sde13", "modemst2", 77, 3145728, 10, ("modemst2", "modemst2_a")),
    ("sde14", "fsc", 78, 131072, 11, ("fsc", "fsc_a")),
)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return Path(path).read_text().strip()


def run(*args, **options):
    result = subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, errors="replace",
                            timeout=30, **options)
    return result.stdout.strip()


def wait_for(description, test, seconds=45):
    for _ in range(seconds):
        if test():
            print(time.monotonic(), description)
            return
        time.sleep(1)
    raise TimeoutError(description)


def device(path, kind, number):
    if not os.path.lexists(path):
        os.mknod(path, kind | 0o600, number)
    info = path.lstat()
    check(stat.S_IFMT(info.st_mode) == kind and info.st_rdev == number, str(path))


def devnum(path):
    major, minor = read(path).split(":")
    return os.makedev(int(major), int(minor))


def verify_stats(values):
    check(len(values) >= 11 and not any(values[4:7] + values[11:14]),
          "physical EFS write/discard activity")


def counters():
    for name, label, minor, size, _, _ in EFS:
        part = Path("/sys/block") / name[:3] / name
        check("PARTNAME=" + label in read(part / "uevent").splitlines(), label)
        check(read(part / "dev") == f"8:{minor}" and int(read(part / "size")) * 512 == size, name)
        values = list(map(int, read(part / "stat").split()))
        print(name, "stat", values)
        verify_stats(values)


def mount_check(pid, target):
    lines = read(f"/proc/{pid}/mountinfo").splitlines()
    matches = [line for line in lines if line.split()[4] == target]
    check(len(matches) == 1, target)
    fields = matches[0].split()
    print(matches[0])
    check(fields[2] == "8:63" and fields[3] == "/" and "ro" in fields[5].split(",")
          and fields[-3] == "ext4" and {"ro", "norecovery"} <= set(fields[-1].split(",")), target)


def expected_loops(sys_block=Path("/sys/block")):
    indices = {row[4] for row in EFS}
    loops = {}
    for index in sorted(indices):
        value = read(sys_block / f"loop{index}" / "dev")
        check(re.fullmatch(r"7:[0-9]+", value) is not None, value)
        number = devnum(sys_block / f"loop{index}" / "dev")
        check(os.major(number) == 7 and os.minor(number) > 0
              and number not in loops.values(), value)
        loops[index] = number
    for loop in sys_block.glob("loop[0-9]*"):
        if re.fullmatch(r"loop[0-9]+", loop.name) and int(loop.name[4:]) not in indices:
            check(devnum(loop / "dev") not in loops.values(), f"loop overlaps {loop.name}")
    return loops


def check_loop_rules(config, loops):
    allowed = set()
    for line in config.splitlines():
        key, _, value = line.partition("=")
        if key.strip() != "lxc.cgroup2.devices.allow":
            continue
        fields = value.split("#", 1)[0].split()
        if fields and (fields[0] == "a" or
                       (fields[0] == "b" and len(fields) >= 2 and
                        fields[1].split(":")[0] in ("7", "*"))):
            allowed.add(" ".join(fields))
    expected = {f"b 7:{os.minor(number)} rw" for number in loops.values()}
    check(allowed == expected, f"unexpected LXC loop rules: {allowed}")


def verify_ram(loops):
    check(run("findmnt", "-n", "-o", "FSTYPE", "-M", RAM) == "tmpfs", "EFS tmpfs")
    for name, _, _, size, index, _ in EFS:
        loop = Path(f"/sys/block/loop{index}")
        image = RAM / name
        check(image.lstat().st_size == size and image.stat().st_dev == RAM.stat().st_dev
              and stat.S_ISREG(image.lstat().st_mode), name)
        check(read(loop / "loop/backing_file") == str(image)
              and int(read(loop / "size")) * 512 == size and read(loop / "ro") == "0"
              and devnum(loop / "dev") == loops[index], f"loop{index}")


def prepare_ram(root):
    loops = expected_loops()
    check_loop_rules(read("/var/lib/lxc/android/config"), loops)
    counters()
    RAM.mkdir(mode=0o700)
    run("mount", "-t", "tmpfs", "-o", "size=150M,mode=0700,nodev,nosuid,noexec", "tmpfs", RAM)
    check(run("findmnt", "-n", "-o", "FSTYPE", "-M", RAM) == "tmpfs", "RAM mount")
    block = root / "dev/block"
    links = block / "bootdevice/by-name"
    links.mkdir(parents=True, exist_ok=True)
    for name, _, minor, size, index, aliases in EFS:
        source = Path("/dev") / name
        device(source, stat.S_IFBLK, os.makedev(8, minor))
        image = RAM / name
        with source.open("rb") as src, image.open("xb") as dest:
            shutil.copyfileobj(src, dest, 1024 * 1024)
        check(image.stat().st_size == size, name)
        loop = Path(f"/dev/loop{index}")
        number = loops[index]
        device(loop, stat.S_IFBLK, number)
        sys_loop = Path(f"/sys/block/loop{index}")
        check(devnum(sys_loop / "dev") == number and read(sys_loop / "size") == "0"
              and not (sys_loop / "loop/backing_file").exists(), "loop busy or changed")
        run("losetup", loop, image)
        device(block / name, stat.S_IFBLK, number)
        for alias in aliases:
            (links / alias).symlink_to("../../" + name)
    verify_ram(loops)
    counters()
    return loops


def join_android():
    (CG / "cgroup.procs").write_text(str(os.getpid()))
    check(read("/proc/self/cgroup") == "0::/lxc.payload.android", "cgroup")


def check_access(root, loops):
    # Only this child enters the container device cgroup. No writes to tested nodes.
    pid = os.fork()
    if pid == 0:
        try:
            join_android()
            for name, _, _, _, index, _ in EFS:
                try:
                    fd = os.open("/dev/" + name, os.O_RDWR | os.O_NOFOLLOW)
                except OSError as exc:
                    check(exc.errno == errno.EPERM, "unexpected device error")
                else:
                    os.close(fd)
                    raise RuntimeError("physical access allowed")
                fd = os.open(root / "dev/block" / name, os.O_RDWR | os.O_NOFOLLOW)
                check(os.fstat(fd).st_rdev == loops[index], name)
                os.close(fd)
                print(name, "physical EPERM, RAM loop accessible")
        except BaseException as exc:
            print(exc)
            os._exit(1)
        os._exit(0)
    check(os.waitpid(pid, 0)[1] == 0, "device isolation failed")


def validate_blocks(blocks, expected):
    check(set(blocks) == expected, "RMT block descriptors differ from RAM loops")


def inspect_rmt(expected):
    pids = [pid for pid in read(CG / "cgroup.procs").split()
            if Path(f"/proc/{pid}/comm").exists() and read(f"/proc/{pid}/comm") == "rmt_storage"]
    check(len(pids) == 1, "RMT PID")
    blocks = []
    for fd in sorted(Path(f"/proc/{pids[0]}/fd").iterdir()):
        info = fd.stat()
        number = run("stat", "-Lc", "%t:%T", fd)
        print(fd, number, os.readlink(fd))
        check(number == f"{os.major(info.st_rdev):x}:{os.minor(info.st_rdev):x}", "fd changed")
        check(os.major(info.st_rdev) != 8, "SCSI fd")
        if stat.S_ISBLK(info.st_mode):
            check(os.major(info.st_rdev) == 7, "unexpected physical block")
            blocks.append(info.st_rdev)
    validate_blocks(blocks, expected)


def related(index, name):
    directory = SSR / f"subsys{index}"
    check(read(directory / "name") == name, name)
    level = directory / "restart_level"
    if read(level) == "SYSTEM":
        level.write_text("related\n")
    check(read(level) == "RELATED", name)
    return directory / "state"


def enable_wlan():
    module = BASE / "wlan.ko"
    check(hashlib.sha256(module.read_bytes()).hexdigest() ==
          "963ffd62ea9cb9a9cb956c4c5d0c30db89c82e582d19a305500ab03e333579e7", "module hash")
    check(not Path("/sys/module/wlan").exists(), "wlan already loaded")
    run("insmod", module)
    sysdev = Path("/sys/class/wlan/wlan")
    wait_for("WLAN char", lambda: (sysdev / "dev").exists(), 10)
    number = devnum(sysdev / "dev")
    chars = read("/proc/devices").split("Block devices:")[0]
    check(re.search(rf"^\s*{os.major(number)}\s+qcwlanstate$", chars, re.M)
          and "DEVNAME=wlan" in read(sysdev / "uevent").splitlines(), "incorrect char registration")
    node = Path("/dev/wlan")
    created = False
    try:
        os.mknod(node, stat.S_IFCHR | 0o600, number)
        created = True
    except FileExistsError:
        check(stat.S_ISCHR(node.lstat().st_mode) and node.lstat().st_rdev == number, str(node))
    inode = node.lstat().st_ino
    try:
        fd = os.open(node, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            check(os.fstat(fd).st_rdev == number, "wrong ON fd")
            Path("/run/berlin-on.once").touch(exist_ok=False)
            start = time.monotonic()
            rc, error = -1, 0
            try:
                rc = os.write(fd, b"ON\n")
            except OSError as exc:
                error = exc.errno
            elapsed = time.monotonic() - start
            print("ON rc", rc, "errno", error, "seconds", elapsed)
            check(rc == 3 and elapsed < 10, "ON failed or slow")
        finally:
            os.close(fd)
    finally:
        if created and node.exists() and node.lstat().st_ino == inode:
            node.unlink()


def main():
    os.umask(0o077)
    check(os.getuid() == 0 and os.uname().release == "5.4.302-moto+", "runtime")
    Path("/run/berlin-wifi.once").touch(exist_ok=False)
    print(read("/proc/sys/kernel/random/boot_id"))
    wait_for("Android", lambda: (CG / "cgroup.procs").exists() and
             bool(read(CG / "cgroup.procs")))
    pid = int(run("lxc-info", "-n", "android", "-pH"))
    root = Path(f"/proc/{pid}/root")
    check(read(f"/proc/{pid}/cgroup") == "0::/lxc.payload.android", "LXC")
    wait_for("Android init", lambda: (root / "dev/socket/logdr").exists())
    mount_check("self", "/android/vendor/firmware_mnt")
    mount_check(pid, "/vendor/firmware_mnt")
    check(read("/sys/module/firmware_class/parameters/path") == str(FW), "firmware path")
    check((FW / "qdss_trace_config.cfg").read_bytes() ==
          Path("/lib/firmware/qca6750/qdss_trace_config.cfg").read_bytes(), "QDSS")
    for suffix in ("path", "service"):
        check(os.readlink("/etc/systemd/system/droidian-boot-wlan." + suffix) == "/dev/null", "mask")
    loops = prepare_ram(root)
    expected = set(loops.values())
    check_access(root, loops)
    check(read("/sys/class/uio/uio0/name") == "rmtfs", "wrong UIO")
    device(root / "dev/uio0", stat.S_IFCHR, devnum("/sys/class/uio/uio0/dev"))
    ns = ["nsenter", "-t", str(pid), "-m", "-p", "-r", "-w", "--"]
    logs = run(*ns, "/system/bin/sh", "-c", (BASE / "android-helpers.sh").read_text(),
               preexec_fn=join_android)
    print(logs)
    check("Shared memory initialised successfully" in logs and "4 GPT partitions found" in logs,
          "RMT initialization")
    modem = related(5, "modem")
    wpss = related(4, "wpss")
    node = Path("/dev/subsys_modem")
    device(node, stat.S_IFCHR, devnum("/sys/class/subsys/subsys_modem/dev"))
    verify_ram(loops)
    inspect_rmt(expected)
    counters()
    holder = os.open(node, os.O_RDONLY | os.O_NOFOLLOW)
    print("modem holder", os.getpid(), holder)

    def online(state, service):
        if read(state) != "ONLINE":
            return False
        table = run(*ns, "/vendor/bin/qrtr-lookup", preexec_fn=join_android)
        print(table)
        return re.search(rf"^\s*{service}\s+", table, re.M)

    wait_for("modem DMS", lambda: online(modem, 2))
    baseline = run("dmesg").count("WLAN FW is ready")
    check(baseline == 0, "unexpected prior WPSS start")
    print("WPSS", time.monotonic())
    Path("/sys/kernel/icnss/wpss_boot").write_text("1\n")
    wait_for("WPSS WLFW", lambda: online(wpss, 69))
    wait_for("FW ready", lambda: "WLAN FW is ready" in run("dmesg"), 90)
    check(read(modem) == read(wpss) == "ONLINE", "subsystems")
    inspect_rmt(expected)
    counters()
    enable_wlan()
    wait_for("wlan0", lambda: Path("/sys/class/net/wlan0").exists())
    print(run("ip", "-br", "link", "show", "wlan0"))
    counters()
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
