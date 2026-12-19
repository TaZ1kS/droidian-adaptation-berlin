#!/bin/busybox sh
set -eu
umask 022
export PATH=/bin
trap 'status=$?; echo "Berlin init exited with status $status"; exit "$status"' EXIT
set -x
mount --make-rprivate /
mkdir -p /droidian/lower /droidian/upper /droidian/work /droidian/root /droidian/android-lower /droidian/android-upper /droidian/android-work /vendor-test
rm -rf /droidian/upper/* /droidian/work/* /droidian/android-upper/* /droidian/android-work/*
/vendor-readonly keep
losetup -d /dev/loop0 2>/dev/null || :
losetup -d /dev/loop1 2>/dev/null || :
rm -f /dev/loop0 /dev/loop1
IFS=: read -r loop_major loop_minor < /sys/block/loop0/dev
mknod /dev/loop0 b "$loop_major" "$loop_minor"
IFS=: read -r loop_major loop_minor < /sys/block/loop1/dev
mknod /dev/loop1 b "$loop_major" "$loop_minor"
losetup -r /dev/loop0 /dev/zram0
mount -t ext4 -o ro,noload /dev/loop0 /droidian/lower
mount -t overlay overlay -o lowerdir=/droidian/lower,upperdir=/droidian/upper,workdir=/droidian/work /droidian/root
root=/droidian/root
android_image=$root/var/lib/lxc/android/android-rootfs.img
mkdir -p "$root/var/lib/lxc/android/rootfs" "$root/android/system" "$root/android/vendor" "$root/android/apex" "$root/android/product" "$root/android/system_ext" "$root/android/data" "$root/android/cache" "$root/android/metadata" "$root/android/odm" "$root/android/vendor_dlkm"
mount -t tmpfs -o mode=0771,nosuid,nodev tmpfs "$root/android/data"
losetup -r /dev/loop1 "$android_image"
mount -t ext4 -o ro,noload /dev/loop1 /droidian/android-lower
mount -t overlay overlay -o lowerdir=/droidian/android-lower,upperdir=/droidian/android-upper,workdir=/droidian/android-work "$root/var/lib/lxc/android/rootfs"
android=$root/var/lib/lxc/android/rootfs
# Keep the upstream armhf personality: on this kernel the aarch64 personality
# makes Android init fault before its second-stage services stay alive.
sed -i 's@mount -t tmpfs tmpfs /apex@: # APEX directories are mounted from Android system@' \
    "$root/var/lib/lxc/android/pre-start.sh"
printf 'lxc.mount.entry = /dev/null dev/null none bind,create=file 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
# The test kernel points Android init at this minimal RC. It must exist inside
# the Android container or init has no service definitions to start.
cp /graphics-init.rc "$android/graphics-init.rc"
cp /berlin-display-log.sh "$android/berlin-display-log.sh"
sed -i 's/test-composer/vendor.qti.hardware.display.composer/g' "$android/graphics-init.rc"
sed -i '/^[[:space:]]*start test-droidian$/d' "$android/graphics-init.rc"
# Some bootloaders do not expose androidboot.init_rc to second-stage init.
# Supply the test script at init's default location as well.
mkdir -p "$root/var/lib/lxc/android/berlin-system-init/hw" \
    "$root/var/lib/lxc/android/berlin-empty-init"
cp "$android/graphics-init.rc" "$root/var/lib/lxc/android/berlin-system-init/hw/init.rc"
printf 'lxc.mount.entry = /var/lib/lxc/android/berlin-system-init system/etc/init none bind,create=dir 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
for part in vendor system_ext product; do
    if [ -d "$android/$part/etc/init" ]; then
        printf 'lxc.mount.entry = /var/lib/lxc/android/berlin-empty-init %s/etc/init none bind,create=dir 0 0\n' "$part" >> \
            "$root/var/lib/lxc/android/config"
    fi
done
sed -i 's@/apex apex bind bind,optional@/apex apex bind rbind,optional@' \
    "$root/var/lib/lxc/android/config"
sed -i 's@^lxc.init.cmd = .*@lxc.init.cmd = /system/bin/init second_stage@' \
    "$root/var/lib/lxc/android/config"
printf 'lxc.environment = INIT_STARTED_AT=0\n' >> "$root/var/lib/lxc/android/config"
for device in binder hwbinder vndbinder; do
    printf 'lxc.mount.entry = /dev/binderfs/%s dev/%s none bind,create=file 0 0\n' "$device" "$device" >> \
        "$root/var/lib/lxc/android/config"
done
for device in kmsg zero random urandom; do
    printf 'lxc.mount.entry = /dev/%s dev/%s none bind,create=file 0 0\n' "$device" "$device" >> \
        "$root/var/lib/lxc/android/config"
done
printf 'lxc.mount.entry = /dev/__properties__ dev/__properties__ none bind,create=dir 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
printf 'lxc.mount.entry = /dev/kmsg dev/kmsg_debug none bind,create=file 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
mkdir -p "$android/android/system" "$android/android/vendor" "$android/android/apex" "$android/android/data" "$android/android/product" "$android/android/system_ext"
mount --bind "$android/system" "$root/android/system"
mount --bind "$android/system" "$android/android/system"
mount --bind /vendor-test "$root/android/vendor"
mount --bind "$android/system/lib64/libbinder.so" "$root/android/vendor/lib64/libbinder.so"
mount --bind /vendor-test/lib64/libc++.so "$android/system/lib64/libc++.so"
mount --bind /vendor-test/lib64/libc++.so "$root/android/system/lib64/libc++.so"
printf 'lxc.mount.entry = /android/vendor/lib64/libc++.so system/lib64/libc++.so none bind,create=file 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
mount --bind /vendor-test "$android/vendor"
mount --bind /vendor-test "$android/android/vendor"
# The vendor Binder depends on libapexsupport, absent from this Android 13
# userspace. Use its matching system Binder for the temporary container.
printf 'lxc.mount.entry = /var/lib/lxc/android/rootfs/system/lib64/libbinder.so vendor/lib64/libbinder.so none bind,create=file 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
if [ -d /vendor-test/odm ]; then
    mkdir -p "$android/odm" "$android/android/odm" "$root/android/odm"
    mount --bind /vendor-test/odm "$android/odm"
    mount --bind /vendor-test/odm "$android/android/odm"
    mount --bind /vendor-test/odm "$root/android/odm"
fi
for part in product system_ext; do
    [ ! -d "$android/$part" ] || mount --bind "$android/$part" "$root/android/$part"
done
mkdir -p "$android/apex" "$root/android/apex" "$android/android/apex"
for apex_dir in "$android/system/apex/"*; do
    [ -d "$apex_dir" ] || continue
    apex_name=${apex_dir##*/}
    [ "$apex_name" != com.android.vndk.current ] || apex_name=com.android.vndk.v33
    for apex_target in "$android/apex/$apex_name" \
        "$root/android/apex/$apex_name" "$android/android/apex/$apex_name"; do
        mkdir -p "$apex_target"
        mount --bind "$apex_dir" "$apex_target"
    done
done
# APEXes are mounted directly for this RAM-only test. Supply the activation
# list required by Android's linkerconfig generator.
apex_list=$android/apex/apex-info-list.xml
echo '<?xml version="1.0" encoding="utf-8"?><apex-info-list>' > "$apex_list"
for part in system product system_ext vendor odm; do
    for directory in "$android/$part/apex/"*; do
        [ -d "$directory" ] || continue
        name=${directory##*/}
        source_name=$name
        [ "$name" != com.android.vndk.current ] || name=com.android.vndk.v33
        partition=$(echo "$part" | tr '[:lower:]' '[:upper:]')
        printf '<apex-info moduleName="%s" modulePath="/%s/apex/%s" preinstalledModulePath="/%s/apex/%s" partition="%s" isFactory="true" isActive="true" />\n' \
            "$name" "$part" "$source_name" "$part" "$source_name" "$partition" >> "$apex_list"
    done
done
echo '</apex-info-list>' >> "$apex_list"
for target in "$root/android/apex" "$android/android/apex"; do
    cp "$apex_list" "$target/apex-info-list.xml"
done
printf 'lxc.mount.entry = /var/lib/lxc/android/rootfs/apex apex none rbind,create=dir 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
# Limit the temporary VINTF overlay to the graphics services tested here.
vintf=$root/var/lib/lxc/android/berlin-vintf
odm_vintf=$root/var/lib/lxc/android/berlin-odm-vintf
mkdir -p "$vintf/manifest" "$odm_vintf"
cat > "$vintf/manifest.xml" <<'EOF'
<manifest version="5.0" type="device" target-level="7"></manifest>
EOF
for name in vendor.qti.hardware.display.composer-service.xml \
    vendor.qti.hardware.display.allocator-service.xml android.hardware.graphics.mapper-impl-qti-display.xml; do
    sed -E 's/(<manifest version=)"[0-9.]+"/\1"5.0"/' \
        "$android/vendor/etc/vintf/manifest/$name" > "$vintf/manifest/$name"
done
mount --bind "$vintf" "$android/vendor/etc/vintf"
printf 'lxc.mount.entry = /var/lib/lxc/android/berlin-vintf vendor/etc/vintf none bind,create=dir 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
if [ -d "$android/odm/etc/vintf" ]; then
    mount --bind "$odm_vintf" "$android/odm/etc/vintf"
    printf 'lxc.mount.entry = /var/lib/lxc/android/berlin-odm-vintf odm/etc/vintf none bind,create=dir 0 0\n' >> \
        "$root/var/lib/lxc/android/config"
fi
mkdir -p "$root/dev" "$root/proc" "$root/sys" "$root/run" "$root/tmp" "$root/run/lock" "$root/run/udev" "$root/run/credentials"
chmod 1777 "$root/tmp"
mount -t proc proc "$root/proc"
mount -t sysfs sysfs "$root/sys"
mount -t tmpfs -o mode=0755,nosuid tmpfs "$root/dev"
for item in 'null 1 3 666' 'zero 1 5 666' 'random 1 8 666' 'urandom 1 9 666' 'kmsg 1 11 600'; do set -- $item; mknod -m "$4" "$root/dev/$1" c "$2" "$3"; done
# ashmem is a misc device with a dynamically assigned minor.
if [ -r /sys/class/misc/ashmem/dev ]; then
    IFS=: read -r ash_major ash_minor < /sys/class/misc/ashmem/dev
    mknod -m 666 "$root/dev/ashmem" c "$ash_major" "$ash_minor"
else
    echo BERLIN_ASHMEM_MISSING > /dev/kmsg
fi
mkdir -p "$root/dev/input" "$root/dev/dri" "$root/dev/socket" "$root/dev/__properties__" "$root/dev/binderfs" "$root/dev/pts" "$root/dev/shm" "$root/sys/fs/cgroup"
mount -t binder binder "$root/dev/binderfs" || :
for device in binder hwbinder vndbinder; do
    chmod 0666 "$root/dev/binderfs/$device"
    ln -s "binderfs/$device" "$root/dev/$device"
done
# DRM devices appear only after the kernel module has registered them.
mkdir -p "$root/lib/firmware"
mount -o bind /lib/firmware "$root/lib/firmware"
if [ ! -e /wifi-v26/ready ]; then
    echo /lib/firmware > /sys/module/firmware_class/parameters/path
fi
insmod /msm_drm.ko || :
for i in 1 2 3 4 5 6 7 8; do [ -r /sys/class/drm/card0/dev ] && break; sleep 1; done
for module in sensors_class mmi_relay touchscreen_mmi stmicro_mmi; do insmod "/modules/$module.ko" 2>/dev/kmsg || :; done
for i in 1 2 3 4 5; do
    [ -r /sys/class/input/event0/dev ] && break
    sleep 1
done
for input_node in /sys/class/input/event*; do [ -r "$input_node/dev" ] || continue; IFS=: read -r major minor < "$input_node/dev"; mknod -m 666 "$root/dev/input/${input_node##*/}" c "$major" "$minor"; done
# Give the wake service access to the input devices before udev starts.
for node in "$root"/dev/input/event*; do
    [ -c "$node" ] || continue
    chgrp 995 "$node"
    chmod 0660 "$node"
done
mkdir -p "$root/etc/udev/rules.d"
echo 'KERNEL=="event*", SUBSYSTEM=="input", GROUP="input", MODE="0660"' > "$root/etc/udev/rules.d/99-input-wake.rules"

for node in /sys/class/drm/card0 /sys/class/drm/renderD128 /sys/class/misc/kgsl-3d0 /sys/class/kgsl/kgsl-3d0 /sys/class/misc/ion; do [ -r "$node/dev" ] || continue; IFS=: read -r major minor < "$node/dev"; name=${node##*/}; case "$name" in card*|render*) name=dri/$name;; esac; mknod -m 666 "$root/dev/$name" c "$major" "$minor" 2>/dev/null || :; done
if [ -c "$root/dev/ashmem" ]; then
    printf 'lxc.mount.entry = /dev/ashmem dev/ashmem none bind,create=file 0 0\n' >> "$root/var/lib/lxc/android/config"
    # Android libcutils checks a boot-ID-qualified ashmem path.
    boot_id=$(cat /proc/sys/kernel/random/boot_id)
    case "$boot_id" in
        *[!a-f0-9-]*|'') echo "Invalid boot ID" >&2; exit 1 ;;
    esac
    ln -s ashmem "$root/dev/ashmem$boot_id"
    printf 'lxc.mount.entry = /dev/ashmem dev/ashmem%s none bind,create=file 0 0\n' "$boot_id" >> "$root/var/lib/lxc/android/config"
fi
mount -t devpts devpts "$root/dev/pts" -o gid=5,mode=620,ptmxmode=666
# libc openpty() opens /dev/ptmx. Use this devpts instance.
[ -e "$root/dev/ptmx" ] || ln -s pts/ptmx "$root/dev/ptmx"
mount -t tmpfs tmpfs "$root/dev/shm"
mount -t tmpfs tmpfs "$root/run"
mount -t cgroup2 cgroup2 "$root/sys/fs/cgroup" 2>/dev/null || :
for node in dri kgsl-3d0 ion; do
    [ -e "$root/dev/$node" ] || continue
    case "$node" in dri) kind=dir ;; *) kind=file ;; esac
    printf 'lxc.mount.entry = /dev/%s dev/%s none bind,create=%s,optional 0 0\n' "$node" "$node" "$kind" >> \
        "$root/var/lib/lxc/android/config"
done
# Build Android linker namespaces with the same APEX and vendor mounts
# that the container and libhybris will see.
mkdir -p "$android/proc" "$android/sys" "$android/dev" "$android/linkerconfig" "$root/linkerconfig"
mount --bind "$root/proc" "$android/proc"
mount --bind "$root/sys" "$android/sys"
mount --bind "$root/dev" "$android/dev"
# Android init must load properties before linkerconfig can resolve VNDK.
umount "$android/dev"
umount "$android/sys"
umount "$android/proc"
mount --bind "$android/linkerconfig" "$root/linkerconfig"
printf 'lxc.mount.entry = /var/lib/lxc/android/rootfs/linkerconfig linkerconfig none bind,create=dir 0 0\n' >> \
    "$root/var/lib/lxc/android/config"
IFS=: read -r tty_major tty_minor < /sys/class/tty/ttyGS0/dev
mknod -m 600 "$root/dev/test-console" c "$tty_major" "$tty_minor"
mount --bind "$root/dev/test-console" /dev/test-console 2>/dev/null || :
mkdir -p "$root/etc/systemd/system/phosh.service.d"
cat > "$root/etc/systemd/system/phosh.service.d/90-no-vt.conf" <<'EOF'
[Unit]
ConditionPathExists=

[Service]
TTYPath=
TTYReset=no
TTYVHangup=no
TTYVTDisallocate=no
StandardInput=null
ExecStartPost=
EOF
cat > "$root/etc/systemd/system/phosh.service.d/60-berlin-hybris.conf" <<'EOF'
[Unit]
StartLimitIntervalSec=120
StartLimitBurst=2

[Service]
Environment=HYBRIS_LD_LIBRARY_PATH=/vendor/lib64/egl:/system/lib64:/vendor/lib64:/apex/com.android.runtime/lib64/bionic
Environment=__EGL_VENDOR_LIBRARY_FILENAMES=/usr/share/glvnd/egl_vendor.d/10_libhybris.json
Environment=HYBRIS_EGLPLATFORM=null
Environment=SEATD_VTBOUND=0
RestartSec=10
LimitCORE=128M
WorkingDirectory=/tmp
ExecStart=
ExecStart=/usr/local/sbin/berlin-phosh-session
EOF
# Preserve early compositor output even if the graphical session crashes.
mkdir -p "$root/usr/local/sbin"
cat > "$root/usr/local/sbin/berlin-phosh-session" <<'EOF'
#!/bin/sh
exec >> /tmp/berlin-phoc.log 2>&1
ulimit -c 131072
export G_MESSAGES_DEBUG=all
ini=/usr/share/phosh/phoc.ini
[ ! -f /etc/phosh/phoc.ini ] || ini=/etc/phosh/phoc.ini
echo "Starting Phoc with $ini"
exec /usr/bin/phoc -v -S -C "$ini" -E "bash -lc 'exec gnome-session --disable-acceleration-check --session=phosh'"
EOF
chmod 0755 "$root/usr/local/sbin/berlin-phosh-session"
# The generic wrapper uses Android getprop/setprop, which can abort while
# unloading Bionic TLS on this kernel. Wait for the init-managed process.
mkdir -p "$root/usr/local/sbin" "$root/etc/systemd/system/android-service@hwcomposer.service.d"
cat > "$root/usr/local/sbin/berlin-wait-hwc" <<'EOF'
#!/bin/sh
for attempt in $(seq 1 45); do
    for proc in /proc/[0-9]*; do
        [ -r "$proc/cmdline" ] || continue
        if [ "$proc/exe" -ef /var/lib/lxc/android/rootfs/vendor/bin/hw/vendor.qti.hardware.display.composer-service ]; then
            sleep 10
            [ -d "$proc" ] && exit 0
        fi
    done
    sleep 1
done
echo 'Android display composer did not start' >&2
exit 1
EOF
chmod 0755 "$root/usr/local/sbin/berlin-wait-hwc"
cat > "$root/etc/systemd/system/android-service@hwcomposer.service.d/90-berlin.conf" <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/local/sbin/berlin-wait-hwc
ExecStop=
TimeoutStartSec=55
EOF
ln -sf /usr/lib/systemd/system/phosh.service "$root/etc/systemd/system/display-manager.service"
mkdir -p "$root/etc/systemd/system/lxc@android.service.d"
cat > "$root/etc/systemd/system/lxc@android.service.d/90-test-ready.conf" <<'EOF'
[Service]
Type=simple
ExecStartPre=
ExecStart=
ExecStart=/usr/bin/lxc-start -F -n android -o /tmp/berlin-lxc.log -l DEBUG
ExecStop=
ExecStop=/usr/bin/lxc-stop -n android
StandardOutput=append:/tmp/berlin-lxc-console.log
StandardError=append:/tmp/berlin-lxc-console.log
EOF
cat > "$root/usr/local/sbin/berlin-power-wake" <<'EOF'
#!/usr/bin/python3
import glob, os, re, selectors, struct, subprocess, time

event = struct.Struct('@llHHi')
sel = selectors.DefaultSelector()
for path in glob.glob('/dev/input/event*'):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        sel.register(fd, selectors.EVENT_READ, path)
    except OSError as e:
        print(path, e, flush=True)
address = 'unix:path=/run/user/32011/bus'
def set_mode(mode):
    result = subprocess.run(
        ['/usr/bin/busctl', '--address=' + address, 'set-property',
         'org.gnome.Mutter.DisplayConfig', '/org/gnome/Mutter/DisplayConfig',
         'org.gnome.Mutter.DisplayConfig', 'PowerSaveMode', 'i', str(mode)],
        capture_output=True, text=True, timeout=3)
    print('PowerSaveMode', mode, result.returncode, result.stderr, flush=True)
    return result.returncode == 0

def display_is_off():
    try:
        with open('/tmp/berlin-phoc.log', 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 131072))
            matches = re.findall(rb'set_power_mode:.*?enable ([01])', f.read())
            return bool(matches and matches[-1] == b'0')
    except OSError:
        return False

last = 0
while True:
    for key, _ in sel.select(timeout=1):
        try:
            data = os.read(key.fd, event.size * 64)
        except OSError:
            sel.unregister(key.fd)
            os.close(key.fd)
            continue
        for offset in range(0, len(data) - event.size + 1, event.size):
            _, _, typ, code, value = event.unpack_from(data, offset)
            now = time.monotonic()
            if typ != 1 or code != 116 or value != 1 or now - last < 0.5:
                continue
            last = now
            print('KEY_POWER', key.data, 'display_off', display_is_off(), flush=True)
            if not display_is_off():
                continue
            try:
                if set_mode(0):
                    time.sleep(0.5)
                    if display_is_off():
                        # Refresh the property if its cached value was already zero.
                        if set_mode(1):
                            time.sleep(0.15)
                            set_mode(0)
            except (OSError, subprocess.TimeoutExpired) as e:
                print('Wake failed', e, flush=True)
EOF
chmod 0755 "$root/usr/local/sbin/berlin-power-wake"
cat > "$root/etc/systemd/system/berlin-power-wake.service" <<'EOF'
[Unit]
Description=Wake Berlin display on power key
After=phosh.service
[Service]
User=32011
SupplementaryGroups=input
Environment=XDG_RUNTIME_DIR=/run/user/32011
ExecStart=/usr/local/sbin/berlin-power-wake
StandardOutput=append:/tmp/berlin-power-wake.log
StandardError=inherit
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/berlin-power-wake.service "$root/etc/systemd/system/multi-user.target.wants/berlin-power-wake.service"
cat > "$root/usr/local/sbin/berlin-power-diagnostics" <<'EOF'
#!/usr/bin/python3
import glob, os, selectors, struct, time
from pathlib import Path

out = Path('/tmp/berlin-diag')
out.mkdir(exist_ok=True)
event = struct.Struct('@llHHi')
sel = selectors.DefaultSelector()
with (out / 'power-events.txt').open('w', buffering=1) as log:
    for path in glob.glob('/dev/input/event*'):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            sel.register(fd, selectors.EVENT_READ, path)
            print('Listening', path, file=log)
        except OSError as e:
            print(path, repr(e), file=log)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        for key, _ in sel.select(timeout=1):
            try:
                data = os.read(key.fd, event.size * 64)
                for offset in range(0, len(data) - event.size + 1, event.size):
                    sec, usec, typ, code, value = event.unpack_from(data, offset)
                    if typ == 1 and code in (114, 115, 116):
                        print(sec, usec, key.data, 'code', code, 'value', value, file=log)
            except OSError as e:
                print(key.data, repr(e), file=log)
                sel.unregister(key.fd)
                os.close(key.fd)
EOF
chmod 0755 "$root/usr/local/sbin/berlin-power-diagnostics"
cat > "$root/etc/systemd/system/berlin-power-diagnostics.service" <<'EOF'
[Unit]
Description=Observe power and volume input events
[Service]
Type=simple
ExecStart=/usr/local/sbin/berlin-power-diagnostics
[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/berlin-power-diagnostics.service "$root/etc/systemd/system/multi-user.target.wants/berlin-power-diagnostics.service"
cat > "$root/usr/local/sbin/berlin-graphics-diagnostics" <<'EOF'
#!/usr/bin/python3
import base64, collections, fcntl, io, mmap, os, subprocess, tarfile, time
from pathlib import Path

out = Path('/tmp/berlin-diag')
out.mkdir(exist_ok=True)
def command(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=15).stdout
    except Exception as e:
        return repr(e)

with (out / 'linux-state.txt').open('w', buffering=1) as log:
    def record(value):
        print(value, file=log)
    record('=== Kernel config ===')
    record(command(['sh', '-c', "zcat /proc/config.gz | grep -E 'CONFIG_(ASHMEM|MEMFD_CREATE|ANDROID_BINDERFS|ANDROID_BINDER_IPC)='"]))
    record('=== Device nodes ===')
    record(command(['sh', '-c', 'ls -l /dev/ashmem /dev/binder /dev/hwbinder /dev/vndbinder /dev/binderfs/*; cat /sys/class/misc/ashmem/dev']))
    record('=== LXC configuration ===')
    record(Path('/var/lib/lxc/android/config').read_text())
    record('=== Linux memfd and seals ===')
    try:
        fd = os.memfd_create('berlin-diag', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            os.ftruncate(fd, 4096)
            with mmap.mmap(fd, 4096) as m:
                m[0] = 42
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, 0x10)
            record('memfd_create, ftruncate, mmap and F_SEAL_FUTURE_WRITE succeeded')
        finally:
            os.close(fd)
    except Exception as e:
        record(repr(e))
    for sample in range(4):
        record('=== FD snapshot %d time %s ===' % (sample, time.time()))
        for p in Path('/proc').glob('[0-9]*'):
            try:
                cmd = (p / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
                comm = (p / 'comm').read_text().strip()
                if comm != 'phoc' and 'vendor.qti.hardware.display.composer-service' not in cmd:
                    continue
                fds = list((p / 'fd').iterdir())
                targets = []
                for fd in fds:
                    try:
                        targets.append(os.readlink(fd))
                    except OSError as e:
                        targets.append(repr(e))
                record('%s %s count=%d' % (p.name, cmd, len(fds)))
                record(next((line for line in (p / 'limits').read_text().splitlines() if 'Max open files' in line), 'limits unavailable'))
                record(repr(collections.Counter(targets)))
                record('Libraries: ' + repr([line for line in (p / 'maps').read_text().splitlines() if any(x in line for x in ('libcutils', 'libfmq', 'libhwc2_compat', 'libbinder'))]))
            except (OSError, ProcessLookupError):
                continue
        if sample < 3:
            time.sleep(10)
(out / 'dmesg.txt').write_text(command(['dmesg']))
try:
    (out / 'power-wake.log').write_bytes(Path('/tmp/berlin-power-wake.log').read_bytes())
except OSError:
    pass
try:
    (out / 'phoc.log').write_bytes(Path('/tmp/berlin-phoc.log').read_bytes())
except OSError as e:
    (out / 'phoc.error').write_text(repr(e))
time.sleep(25)
android = Path('/android/data/berlin-diag')
for name in ('android-state.txt', 'logcat.txt'):
    try:
        (out / name).write_bytes((android / name).read_bytes())
    except OSError as e:
        (out / (name + '.error')).write_text(repr(e))
data = io.BytesIO()
with tarfile.open(fileobj=data, mode='w:gz') as archive:
    for f in out.iterdir():
        archive.add(f, arcname=f.name)
with open('/dev/test-console', 'w', buffering=1) as console:
    print('BERLIN_DIAG_BEGIN', file=console)
    for line in base64.encodebytes(data.getvalue()).decode().splitlines():
        print('BERLIN_DIAG_B64 ' + line, file=console)
    print('BERLIN_DIAG_END', file=console)
EOF
chmod 0755 "$root/usr/local/sbin/berlin-graphics-diagnostics"
cat > "$root/etc/systemd/system/berlin-graphics-diagnostics.service" <<'EOF'
[Unit]
Description=Collect temporary graphics diagnostics
After=phosh.service
[Service]
Type=oneshot
TimeoutStartSec=120
ExecStart=/usr/local/sbin/berlin-graphics-diagnostics
[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/berlin-graphics-diagnostics.service "$root/etc/systemd/system/multi-user.target.wants/berlin-graphics-diagnostics.service"
cat > "$root/usr/local/sbin/berlin-boot-status" <<'EOF'
#!/bin/sh
exec >> /tmp/berlin-boot-status.log 2>&1
for attempt in $(seq 1 12); do
    echo "BOOT_STATUS $attempt"
    {
        echo "BERLIN_TEST_STATUS $attempt"
        if [ "$attempt" -eq 8 ]; then
            echo BERLIN_DISPLAY_SYSFS
            ls -l /dev/ashmem /dev/binderfs/* 2>&1 || :
            for path in /sys/class/misc/ashmem/dev /sys/class/backlight/*/brightness /sys/class/backlight/*/actual_brightness /sys/class/backlight/*/max_brightness /sys/class/backlight/*/bl_power /sys/class/drm/card*-DSI-*/status /sys/class/drm/card*-DSI-*/enabled; do
                [ -r "$path" ] || continue
                echo "$path $(cat "$path")"
            done
            echo BERLIN_VALIDATE_COUNT
            grep -c 'validate failed for display' /tmp/berlin-phoc.log || :
        fi
        dmesg | grep -E -A 5 'CANNOT LINK EXECUTABLE|linkerconfig:|Abort message:' | tail -n 65
        dmesg | grep -E 'DEBUG:.*(Cmdline:|#[0-9][0-9] pc)' | tail -n 30
        [ "$attempt" -ne 10 ] || dmesg | grep 'BERLIN_DISPLAY_LOG' | tail -n 250
        systemctl --no-pager --plain is-active lxc@android.service android-service@hwcomposer.service phosh.service || :
        if [ -f /tmp/berlin-lxc.log ]; then
            grep -Ei 'ERROR|failed|failed to' /tmp/berlin-lxc.log | tail -n 12 || :
        fi
        ps -eo pid,stat,args | grep -E 'composer|phoc|phosh|lxc-start' | grep -v grep | tail -n 20
        if [ -f /tmp/berlin-phoc.log ]; then
            echo BERLIN_PHOC_INITIAL
            grep -v -E 'validate failed for display|wlr_renderer_swap_buffers failed' /tmp/berlin-phoc.log | head -n 180
            echo BERLIN_PHOC_ERRORS
            grep -Ei 'EGL|GLES|renderer|failed|error|critical' /tmp/berlin-phoc.log | grep -v -E 'validate failed for display|wlr_renderer_swap_buffers failed' | head -n 80
        fi
        echo BERLIN_TEST_STATUS_END
    } > /dev/test-console 2>&1
    timeout 5 systemctl --no-pager --full status lxc@android.service \
        android-service@hwcomposer.service phosh.service || :
    timeout 5 journalctl -b --no-pager -n 60 -u lxc@android.service \
        -u android-service@hwcomposer.service -u phosh.service || :
    tail -n 60 /tmp/berlin-lxc.log /tmp/berlin-lxc-console.log 2>/dev/null || :
    sleep 5
done
EOF
chmod 0755 "$root/usr/local/sbin/berlin-boot-status"
cat > "$root/etc/systemd/system/berlin-boot-status.service" <<'EOF'
[Unit]
Description=Record temporary Berlin test boot status
After=basic.target

[Service]
Type=simple
ExecStart=/usr/local/sbin/berlin-boot-status
EOF
mkdir -p "$root/etc/systemd/system/multi-user.target.wants"
ln -sf /etc/systemd/system/berlin-boot-status.service \
    "$root/etc/systemd/system/multi-user.target.wants/berlin-boot-status.service"
echo DROIDIAN_SYSTEMD_START > /dev/test-console
set +x
if [ -d /wifi-v26 ]; then
    /wifi-v26/setup.sh "$root"
fi
umask 022
# V29: install reviewed non-secret fixes into this RAM overlay only.
cp -a /berlin-v29-overlay/. "$root/"
[ -e "$root/dev/tty" ] || mknod -m 666 "$root/dev/tty" c 5 0
chroot "$root" /usr/bin/glib-compile-schemas --strict /usr/share/glib-2.0/schemas
chmod 755 "$root/android/apex" "$root/dev/__properties__" "$root/dev/socket" "$root/dev/input"
exec chroot "$root" /usr/bin/env -i PATH=/usr/bin:/usr/sbin:/bin:/sbin HOME=/root XDG_RUNTIME_DIR=/run/user/0 SYSTEMD_LOG_TARGET=console SYSTEMD_LOG_COLOR=0 SYSTEMD_LOG_LEVEL=info /usr/lib/systemd/systemd --system --unit=graphical.target
