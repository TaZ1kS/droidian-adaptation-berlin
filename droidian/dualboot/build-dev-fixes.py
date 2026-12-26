#!/usr/bin/env python3
"""Assemble verified Berlin development artifacts as a Debian package."""
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile

BERLIN = Path(os.environ.get("BERLIN_WORK_DIR", str(Path(__file__).resolve().parents[2])))
OUTPUT = Path(os.environ.get("OUT_DEB", str(Path(__file__).with_name("berlin-fix_0.1_arm64.deb"))))
SOURCES = {
    "camera/mods/camera.ko": "usr/local/lib/berlin-camera/camera.ko",
    "camera/mods/wl2864c.ko": "usr/local/lib/berlin-camera/wl2864c.ko",
    "camera/mods/cci_intf.ko": "usr/local/lib/berlin-camera/cci_intf.ko",
    "camera/libberlin_cam_shim.so": "usr/local/lib/berlin-camera/libberlin_cam_shim.so",
    "camera/usr/local/libexec/berlin-camera-supervisor.py": "usr/local/libexec/berlin-camera-supervisor.py",
    "camera/etc/systemd/system/berlin-camera.service": "etc/systemd/system/berlin-camera.service",
    "camera/etc/systemd/system/phosh.service.d/99-berlin-camera-hybris.conf": "etc/systemd/system/phosh.service.d/99-berlin-camera-hybris.conf",
    "camera/var/lib/lxc/android/berlin-vintf/manifest/android.hardware.camera.provider@2.4-service_64.xml": "usr/share/berlin-fix/vintf/android.hardware.camera.provider@2.4-service_64.xml",
    "camera/var/lib/lxc/android/berlin-vintf/manifest/vendor.qti.hardware.camera.postproc@1.0.xml": "usr/share/berlin-fix/vintf/vendor.qti.hardware.camera.postproc@1.0.xml",
    "bt/mods/hci_vhci.ko": "usr/lib/berlin-bt/hci_vhci.ko",
    "bt/mods/btpower.ko": "usr/lib/berlin-bt/btpower.ko",
    "gps/berlin-mm-gps.py": "usr/local/libexec/berlin-mm-gps.py",
    "gps/etc/systemd/system/ModemManager.service.d/99-berlin-gps.conf": "etc/systemd/system/ModemManager.service.d/99-berlin-zz-gps.conf",
    "gps/etc/geoclue/conf.d/99-berlin-gps.conf": "etc/geoclue/conf.d/99-berlin-gps.conf",
    "voice/etc/systemd/system/berlin-audio-persist.service.d/99-berlin-no-35mm.conf": "etc/systemd/system/berlin-audio-persist.service.d/99-berlin-no-35mm.conf",
    "voice/usr/local/share/berlin-voice/audio_policy_configuration.xml": "usr/local/share/berlin-voice/audio_policy_configuration.xml",
}

SYMLINKS = {
    "etc/systemd/system/multi-user.target.wants/berlin-camera.service": "/etc/systemd/system/berlin-camera.service",
}

PREINST = b"""#!/bin/sh
set -e
mkdir -p \\
    /usr/local/lib/berlin-camera \\
    /usr/local/libexec \\
    /usr/local/share/berlin-voice \\
    /usr/lib/berlin-bt \\
    /usr/share/berlin-fix/vintf \\
    /etc/systemd/system/ModemManager.service.d \\
    /etc/systemd/system/phosh.service.d \\
    /etc/systemd/system/berlin-audio-persist.service.d \\
    /etc/systemd/system/multi-user.target.wants \\
    /etc/geoclue/conf.d
"""

POSTINST = b"""#!/bin/sh
set -e
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi
"""

POSTRM = b"""#!/bin/sh
set -e
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi
"""


def check_manifest(group):
    base = BERLIN / group
    entries = {}
    for line in (base / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        entries[name] = digest
    for source in SOURCES:
        if source.startswith(group + "/"):
            relative = source[len(group) + 1:]
            digest = hashlib.sha256((base / relative).read_bytes()).hexdigest()
            if entries.get(relative) != digest:
                raise ValueError(f"Checksum mismatch: {source}")


def make_archive(path, files, symlinks=None):
    with tarfile.open(path, "w:gz", format=tarfile.GNU_FORMAT) as archive:
        for name, data, mode in files:
            info = tarfile.TarInfo("./" + name)
            info.mode = mode
            info.uid = info.gid = 0
            info.mtime = 0
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for link_name, target in (symlinks or {}).items():
            info = tarfile.TarInfo("./" + link_name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            info.mode = 0o777
            info.uid = info.gid = 0
            info.mtime = 0
            archive.addfile(info)


def main():
    for group in ("camera", "bt", "gps", "voice"):
        check_manifest(group)
    control = b"""Package: berlin-fix
Version: 0.1
Architecture: arm64
Maintainer: Berlin Droidian development
Description: Berlin development drivers, systemd units and configuration assets
 Staged camera, Bluetooth, GPS and voice assets for Berlin Droidian.
"""
    files = []
    for source, target in SOURCES.items():
        mode = 0o755 if target.endswith(".py") else 0o644
        data = (BERLIN / source).read_bytes()
        if source == "gps/berlin-mm-gps.py":
            old_disks = b'PROTECTED_DISKS = ("sdd", "sde")'
            old_luns = b'ALL_LUNS = ("sda", "sdb", "sdc", "sdd", "sde", "sdf")'
            if old_disks not in data or old_luns not in data:
                raise ValueError("Expected RW-userdata invariant constants in berlin-mm-gps.py")
            data = data.replace(old_disks, b'PROTECTED_DISKS = ("sdd",)', 1)
            data = data.replace(old_luns, b'ALL_LUNS = ("sda", "sdb", "sdc", "sdd", "sdf")', 1)
        files.append((target, data, mode))
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        (tmp / "debian-binary").write_bytes(b"2.0\n")
        make_archive(
            tmp / "control.tar.gz",
            [
                ("control", control, 0o644),
                ("preinst", PREINST, 0o755),
                ("postinst", POSTINST, 0o755),
                ("postrm", POSTRM, 0o755),
            ],
        )
        make_archive(tmp / "data.tar.gz", files, symlinks=SYMLINKS)
        if OUTPUT.exists():
            OUTPUT.unlink()
        subprocess.run(["ar", "rc", str(OUTPUT), "debian-binary", "control.tar.gz", "data.tar.gz"], cwd=tmp, check=True)
    print(f"{OUTPUT.name} SHA256 {hashlib.sha256(OUTPUT.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
