#!/usr/bin/env python3
"""Inject the RW-userdata EFS guard update and berlin-fix files into a 32G ext4 root_image.img via debugfs."""
import argparse
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile


def run_debugfs(img: Path, cmds: str) -> None:
    p = subprocess.run(
        ["debugfs", "-w", str(img)],
        input=cmds,
        text=True,
        capture_output=True,
        check=True,
    )
    for line in (p.stderr or "").splitlines():
        if "Ext2 directory corrupted" in line or "File not found" in line and "rm " not in line:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("deb", type=Path)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # 1. Extract and patch /usr/lib/berlin-guard/guard.py
        guard_tmp = tmp / "guard.py"
        subprocess.run(
            ["debugfs", "-R", f"dump /usr/lib/berlin-guard/guard.py {guard_tmp}", str(args.image)],
            check=True,
            capture_output=True,
            text=True,
        )
        txt = guard_tmp.read_text()
        old_v = (
            "def verify(w):\n"
            "    w['counters']()\n"
            "    for n in 'abcdef':\n"
            "        require(int(Path('/sys/block/sd'+n+'/stat').read_text().split()[4])==0)\n"
            "    for name in ['sdd','sde']+[x[0] for x in w['EFS']]:\n"
            "        require(Path('/sys/class/block',name,'ro').read_text().strip()=='1')\n"
            "def protect(w):\n"
            "    w['counters']()\n"
            "    for name in ['sdd','sde']+[x[0] for x in w['EFS']]:"
        )
        new_v = (
            "def verify(w):\n"
            "    w['counters']()\n"
            "    for n in 'abcf':\n"
            "        require(int(Path('/sys/block/sd'+n+'/stat').read_text().split()[4])==0)\n"
            "    for name in ['sdd','sde2']+[x[0] for x in w['EFS']]:\n"
            "        require(Path('/sys/class/block',name,'ro').read_text().strip()=='1')\n"
            "def protect(w):\n"
            "    w['counters']()\n"
            "    for name in ['sdd','sde2']+[x[0] for x in w['EFS']]:"
        )
        if new_v not in txt:
            if old_v not in txt:
                raise RuntimeError("Expected guard.py verify/protect block not found")
            txt = txt.replace(old_v, new_v, 1)
            guard_tmp.write_text(txt)

        # 2. Extract data.tar.gz from .deb
        data_gz = subprocess.check_output(["ar", "p", str(args.deb), "data.tar.gz"])
        cmds = [
            "rm /usr/lib/berlin-guard/guard.py",
            f"write {guard_tmp} /usr/lib/berlin-guard/guard.py",
            "sif /usr/lib/berlin-guard/guard.py mode 0100755",
            "rm /root/berlin-fix_0.1_arm64.deb",
            f"write {args.deb} /root/berlin-fix_0.1_arm64.deb",
            "sif /root/berlin-fix_0.1_arm64.deb mode 0100644",
        ]

        def exists_in_img(path: str) -> bool:
            p = subprocess.run(
                ["debugfs", "-R", f"stat {path}", str(args.image)],
                capture_output=True,
                text=True,
            )
            return "Inode:" in p.stdout

        made_dirs = set()
        with tarfile.open(fileobj=io.BytesIO(data_gz), mode="r:gz") as tf:
            for idx, m in enumerate(tf.getmembers()):
                rel = m.name.lstrip("./")
                if not rel:
                    continue
                abs_path = "/" + rel
                parent = os.path.dirname(abs_path)
                parts = [p for p in parent.split("/") if p]
                cur = ""
                for p in parts:
                    cur += "/" + p
                    if cur not in made_dirs:
                        made_dirs.add(cur)
                        if not exists_in_img(cur):
                            cmds.append(f"mkdir {cur}")
                if m.issym():
                    if exists_in_img(abs_path):
                        cmds.append(f"rm {abs_path}")
                    cmds.append(f"symlink {abs_path} {m.linkname}")
                elif m.isfile():
                    f_out = tmp / f"f_{idx}"
                    with tf.extractfile(m) as src:
                        f_out.write_bytes(src.read())
                    if exists_in_img(abs_path):
                        cmds.append(f"rm {abs_path}")
                    cmds.append(f"write {f_out} {abs_path}")
                    mode_oct = 0o100755 if (m.mode & 0o111) else 0o100644
                    cmds.append(f"sif {abs_path} mode {oct(mode_oct)}")

        run_debugfs(args.image, "\n".join(cmds) + "\n")

    subprocess.run(["e2fsck", "-fn", str(args.image)], check=True)
    print("INJECT_OK", args.image)


if __name__ == "__main__":
    main()
