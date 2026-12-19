#!/bin/busybox sh
set -eu
root=$1
units=$root/etc/systemd/system
for suffix in path service; do
    ln -sf /dev/null "$units/droidian-boot-wlan.$suffix"
done
[ -f /wifi-v26/ready ] || exit 0
mount --bind /vendor/firmware_mnt "$root/android/vendor/firmware_mnt"
mkdir -p "$root/usr/lib/berlin" "$units/multi-user.target.wants"
cp /modules/wlan.ko /wifi-v26/wifi.py /wifi-v26/android-helpers.sh "$root/usr/lib/berlin/"
cp /wifi-v26/berlin-wifi.service "$units/"
ln -s ../berlin-wifi.service "$units/multi-user.target.wants/"
cat >>"$root/var/lib/lxc/android/config" <<'CONFIG'
lxc.mount.entry = /android/vendor/firmware_mnt vendor/firmware_mnt none bind,ro 0 0
lxc.cgroup2.devices.deny = a
lxc.cgroup2.devices.allow = c 1:3 rwm
lxc.cgroup2.devices.allow = c 1:5 rwm
lxc.cgroup2.devices.allow = c 1:8 rwm
lxc.cgroup2.devices.allow = c 1:9 rwm
lxc.cgroup2.devices.allow = c 1:11 rwm
lxc.cgroup2.devices.allow = c 5:* rwm
lxc.cgroup2.devices.allow = c 136:* rwm
lxc.cgroup2.devices.allow = c 226:* rwm
CONFIG

loop_rules() {
    sys_block=$1
    used_devs=" "
    for i in 0 1 2 3 4 5 6 7; do
        [ -d "$sys_block/loop$i" ] || continue
        dev=$(cat "$sys_block/loop$i/dev") || return 1
        used_devs="$used_devs$dev "
    done
    for i in 8 9 10 11; do
        loop_dir="$sys_block/loop$i"
        dev=$(cat "$loop_dir/dev") || return 1
        case "$dev" in 7:*) ;; *) return 1 ;; esac
        minor=${dev#7:}
        case "$minor" in ""|*[!0-9]*) return 1 ;; esac
        [ "$minor" -gt 0 ] || return 1
        case "$used_devs" in *" $dev "*) return 1 ;; esac
        [ ! -e "$loop_dir/loop/backing_file" ] || return 1
        sectors=$(cat "$loop_dir/size") || return 1
        [ "$sectors" = 0 ] || return 1
        used_devs="$used_devs$dev "
        printf 'lxc.cgroup2.devices.allow = b %s rw\n' "$dev"
    done
}

rules=$(loop_rules /sys/block) || exit 1
printf '%s\n' "$rules" >>"$root/var/lib/lxc/android/config"

# Match only the bound graphics, binder, ashmem and RMT character devices.
for node in "$root"/dev/binderfs/*binder "$root"/dev/kgsl-3d0 "$root"/dev/ion "$root"/dev/ashmem; do
    [ -c "$node" ] || continue
    major=$(stat -Lc %t "$node")
    minor=$(stat -Lc %T "$node")
    printf 'lxc.cgroup2.devices.allow = c %d:%d rwm\n' "0x$major" "0x$minor"
done >>"$root/var/lib/lxc/android/config"
if [ -r /sys/class/uio/uio0/dev ]; then
    printf 'lxc.cgroup2.devices.allow = c %s rwm\n' "$(cat /sys/class/uio/uio0/dev)" >>"$root/var/lib/lxc/android/config"
fi
