#!/bin/sh
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
grep -q '^hci_vhci ' /proc/modules || /sbin/insmod /usr/lib/berlin-bt/hci_vhci.ko
for name in vhci rfkill; do
    if [ ! -e "/dev/$name" ]; then
        IFS=: read -r major minor < "/sys/class/misc/$name/dev"
        mknod -m 0666 "/dev/$name" c "$major" "$minor"
    fi
done
pid=
i=0
while [ -z "$pid" ] && [ "$i" -lt 60 ]; do
    pid=$(pgrep -f '^/system/bin/init second_stage$' | head -n 1 || true)
    [ -n "$pid" ] && break
    sleep 0.5
    i=$((i + 1))
done
[ -n "$pid" ]
for dev in sdd14 sde12 sde13 sde14 sde2; do
    read -r r < "/sys/class/block/$dev/ro"
    set -- $(cat "/sys/class/block/$dev/stat")
    [ "$r" = 1 ] && [ "$5" = 0 ] && [ "$7" = 0 ] || exit 1
done
[ "$(cat /sys/class/block/sdd/ro)" = 1 ]
[ "$(cat /sys/class/block/sdd16/uevent | grep '^PARTNAME=')" = PARTNAME=bluetooth_a ]
for name in btpower btfmslim ttyHS0; do
    case "$name" in
        btpower) info=/sys/class/bt-dev/btpower/dev ;;
        btfmslim) info=/sys/class/btfmslim-dev/btfmslim/dev ;;
        ttyHS0) info=/sys/class/tty/ttyHS0/dev ;;
    esac
    path="/proc/$pid/root/dev/$name"
    attempt=0
    while [ ! -r "$info" ] && [ "$attempt" -lt 60 ]; do
        sleep 1
        attempt=$((attempt + 1))
    done
    [ -r "$info" ] || { echo "Device $name did not appear" >&2; exit 1; }
    IFS=: read -r major minor < "$info"
    if [ ! -e "$path" ]; then mknod -m 0660 "$path" c "$major" "$minor"; fi
    chown 1002:1002 "$path"
    chmod 0660 "$path"
done
mkdir -p /run/berlin-bt-fw /run/berlin-bt-mount
IFS=: read -r major minor < /sys/class/block/sdd16/dev
if [ -e /run/berlin-bt-block ]; then
    [ "$(stat -c '%t:%T' /run/berlin-bt-block)" = "$(printf '%x:%x' "$major" "$minor")" ] || rm /run/berlin-bt-block
fi
[ -e /run/berlin-bt-block ] || mknod -m 0400 /run/berlin-bt-block b "$major" "$minor"
blockdev --setro /run/berlin-bt-block
mount -t ext4 -o ro,noload,nosuid,nodev,noexec /run/berlin-bt-block /run/berlin-bt-mount
trap 'umount /run/berlin-bt-mount 2>/dev/null || true' EXIT
for f in msbtfw10.tlv msbtfw11.mbn msbtfw11.tlv msbtfw11.ver msnv10.bin msnv11.bin; do
    [ -f "/run/berlin-bt-mount/image/$f" ] || { echo "missing $f" >&2; exit 1; }
    cp "/run/berlin-bt-mount/image/$f" "/run/berlin-bt-fw/$f"
done
umount /run/berlin-bt-mount
trap - EXIT
nsenter -t "$pid" -m -p -r -w -- /system/bin/mount -t tmpfs -o size=4m,mode=0755 tmpfs /vendor/bt_firmware
cp /run/berlin-bt-fw/* "/proc/$pid/root/vendor/bt_firmware/"
nsenter -t "$pid" -m -p -r -w -- /system/bin/mkdir -p /bt_firmware/image
nsenter -t "$pid" -m -p -r -w -- /system/bin/mount -o bind /vendor/bt_firmware /bt_firmware/image
printf '%s\n' '<manifest version="5.0" type="device"><hal format="hidl"><name>android.hardware.bluetooth</name><transport>hwbinder</transport><fqname>@1.0::IBluetoothHci/default</fqname></hal></manifest>' > /var/lib/lxc/android/berlin-vintf/manifest/berlin-bluetooth.xml
/sbin/rfkill unblock bluetooth
echo "BT_PREPARED pid=$pid"
