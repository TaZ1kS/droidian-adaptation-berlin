#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
DRY=0; CHECK=1
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY=1 ;;
        --skip-checksum) CHECK=0 ;;
        --help) printf 'Usage: ./start.sh [--dry-run] [--skip-checksum]\n'; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
    esac
done
for tool in python3 sha256sum fastboot; do
    command -v "$tool" >/dev/null || { printf 'Missing required command: %s\n' "$tool" >&2; exit 1; }
done
if [ "$CHECK" -eq 1 ]; then sha256sum -c droidian-berlin-v30.sha256; else echo 'Checksum verification skipped.'; fi
if [ "$DRY" -eq 1 ]; then echo 'Dry run passed. No device was contacted.'; exit 0; fi
exec python3 - "$SCRIPT_DIR" <<'PY'
import hashlib, os, select, subprocess, sys, time, tty
from pathlib import Path
here = Path(sys.argv[1]); image = here / 'droidian-berlin-v30-public.img'; rootfs = here / 'rootfs-api33.zip'
newline = b'\n'; buf = bytearray(); ROOTFS_BYTES = 4_220_518_400

def wait_marker(fd, marker, timeout):
    global buf
    deadline = time.monotonic() + timeout
    while marker not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise TimeoutError('Timed out waiting for device marker: ' + marker.decode(errors='replace').strip())
        if select.select([fd], [], [], remaining)[0]:
            chunk = os.read(fd, 65536)
            if not chunk: raise OSError('USB serial device disconnected')
            buf.extend(chunk)
            if len(buf) > 2_000_000: del buf[:-1_000_000]
    i = buf.index(marker) + len(marker); del buf[:i]

def send_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0: raise OSError('USB serial write failed')
        view = view[n:]

def main():
    lines = subprocess.run(['fastboot','devices'], check=True, capture_output=True, text=True, timeout=20).stdout.splitlines()
    devices = [line for line in lines if len(line.split()) >= 2 and line.split()[1] == 'fastboot']
    if len(devices) != 1:
        raise RuntimeError('Connect exactly one device in fastboot. From Android run: adb reboot bootloader. Check USB/udev permissions if it is missing.')
    proc = subprocess.run(['fastboot','getvar','max-download-size'], capture_output=True, text=True, timeout=20)
    text = proc.stdout + proc.stderr
    for line in text.splitlines():
        if 'max-download-size:' in line:
            try: limit = int(line.split('max-download-size:',1)[1].strip(), 0)
            except ValueError: raise RuntimeError('Could not parse the fastboot download limit.')
            if limit < image.stat().st_size: raise RuntimeError('Image exceeds the device fastboot download limit.')
            break
    else: raise RuntimeError('Device did not report max-download-size.')
    print('Starting RAM boot...', flush=True)
    subprocess.run(['fastboot','boot',str(image)], check=True, timeout=120)
    port = None; deadline = time.monotonic() + 60
    while time.monotonic() < deadline and port is None:
        for pattern in ('ttyACM*','ttyUSB*'):
            for entry in Path('/sys/class/tty').glob(pattern):
                for parent in entry.resolve().parents:
                    serial = parent / 'serial'
                    try:
                        if serial.is_file() and serial.read_text().strip() == 'berlin-ram-probe': port = '/dev/' + entry.name; break
                    except (OSError, UnicodeError): pass
                if port: break
            if port: break
        if port is None: time.sleep(.25)
    if not port: raise RuntimeError('Berlin USB serial gadget did not appear. Check the cable and USB permissions.')
    try: fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
    except PermissionError as e: raise RuntimeError('Cannot open USB serial port. Check udev rules and dialout/uucp group membership.') from e
    try:
        tty.setraw(fd); time.sleep(.5); send_all(fd, b'BERLIN_CONNECT\n'); time.sleep(.3)
        cmd = (f'mkdir -p /droidian-zip; stty -F /dev/ttyGS0 raw -echo; echo ROOTFS_RX_READY; '
               f'head -c {rootfs.stat().st_size} > /droidian-zip/rootfs-api33.zip; '
               f'sha256sum /droidian-zip/rootfs-api33.zip; echo ROOTFS_RX_DONE').encode()+newline
        send_all(fd,cmd); wait_marker(fd,b'ROOTFS_RX_READY\n',30)
        digest = hashlib.file_digest(rootfs.open('rb'),'sha256').hexdigest().encode()
        total=rootfs.stat().st_size; done=0; last=-1
        with rootfs.open('rb') as src:
            while chunk := src.read(65536):
                send_all(fd,chunk); done += len(chunk); percent=done*100//total
                if percent//10 != last:
                    last=percent//10; print(f'Rootfs transfer: {percent}%',flush=True)
        wait_marker(fd,digest,240); wait_marker(fd,b'ROOTFS_RX_DONE\n',30)
        setup = ('insmod /zram.ko && echo zstd > /sys/block/zram0/comp_algorithm && '
                 f'echo {ROOTFS_BYTES} > /sys/block/zram0/disksize && '
                 'IFS=: read -r zmajor zminor < /sys/block/zram0/dev && '
                 'mknod -m 600 /dev/zram0 b $zmajor $zminor && '
                 'unzip -p /droidian-zip/rootfs-api33.zip data/rootfs.img > /dev/zram0 && '
                 "rm -f /droidian-zip/rootfs-api33.zip && printf 'ZRAM_ROOTFS_%s\\n' READY").encode()+newline
        send_all(fd,setup); print('Preparing rootfs in RAM...',flush=True); wait_marker(fd,b'ZRAM_ROOTFS_READY\n',300)
        launch = (b'mkdir -p /droidian; if mkdir /droidian/launch-lock 2>/dev/null; then '
                  b'unshare -m -i -p -f /test-droidian-init.sh > /droidian/systemd.log 2>&1 & '
                  b"printf 'DROIDIAN_%s\\n' BG_READY; else printf 'DROIDIAN_%s\\n' BG_READY; fi\n")
        send_all(fd,launch); wait_marker(fd,b'DROIDIAN_BG_READY\n',30)
        print('Droidian launch requested. Wait for Phosh. Default PIN: 1234. Connect Wi-Fi manually in Settings. Hold Power to return to Android.',flush=True)
    finally: os.close(fd)
try:
    main()
except KeyboardInterrupt:
    print('\nInterrupted. The phone may need a forced restart to return to Android.',file=sys.stderr); sys.exit(130)
except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as exc:
    print('Error:',exc,file=sys.stderr); sys.exit(1)
PY
