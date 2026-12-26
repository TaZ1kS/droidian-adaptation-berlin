#!/bin/sh
set -u

G="/sys/kernel/config/usb_gadget/berlin"
UDC_NAME="a600000.dwc3"
LOG_TAG="berlin-usb-gadget"

log() {
    logger -t "$LOG_TAG" "$*" 2>/dev/null || true
    echo "$LOG_TAG: $*" >&2
}

if ! mountpoint -q /sys/kernel/config 2>/dev/null; then
    mount -t configfs none /sys/kernel/config || {
        log "ERROR: failed to mount configfs"
        exit 1
    }
fi

if [ ! -d "$G" ]; then
    mkdir -p "$G/strings/0x409" "$G/configs/c.1/strings/0x409" "$G/functions/acm.console"
    printf 'berlin-ram-probe' > "$G/strings/0x409/serialnumber"
    printf 'Motorola' > "$G/strings/0x409/manufacturer"
    printf 'Edge 20 (Droidian + Waydroid)' > "$G/strings/0x409/product"
    printf 'ACM+MTP+ADB' > "$G/configs/c.1/strings/0x409/configuration"
    printf '500' > "$G/configs/c.1/MaxPower"
    [ -L "$G/configs/c.1/acm.console" ] || ln -s "$G/functions/acm.console" "$G/configs/c.1/acm.console"
fi

# Keep ACM console function present
mkdir -p "$G/functions/acm.console" "$G/configs/c.1/strings/0x409" "$G/strings/0x409"
[ -L "$G/configs/c.1/acm.console" ] || ln -s "$G/functions/acm.console" "$G/configs/c.1/acm.console"

DROIDIAN_UID="$(id -u droidian 2>/dev/null || echo 32011)"
DROIDIAN_GID="$(id -g droidian 2>/dev/null || echo 32011)"

# Create FunctionFS instances
mkdir -p "$G/functions/ffs.mtp" "$G/functions/ffs.adb"
mkdir -p /dev/usb-ffs/mtp /dev/usb-ffs/adb

# Mount FunctionFS endpoints
if ! mountpoint -q /dev/usb-ffs/mtp 2>/dev/null; then
    mount -t functionfs mtp /dev/usb-ffs/mtp -o "uid=${DROIDIAN_UID},gid=${DROIDIAN_GID},rmode=0770,fmode=0660" || \
        log "WARN: failed to mount /dev/usb-ffs/mtp"
fi
if ! mountpoint -q /dev/usb-ffs/adb 2>/dev/null; then
    mount -t functionfs adb /dev/usb-ffs/adb -o "rmode=0750,fmode=0660" || \
        log "WARN: failed to mount /dev/usb-ffs/adb"
fi

# Start daemons so FunctionFS descriptors are written before binding UDC
systemctl start berlin-mtp.service 2>/dev/null || log "WARN: failed to start berlin-mtp.service"
systemctl start berlin-waydroid-adb-ffs.service 2>/dev/null || log "WARN: failed to start berlin-waydroid-adb-ffs.service"

MTP_READY=0
ADB_READY=0
i=0
while [ "$i" -lt 40 ]; do
    if [ -e /dev/usb-ffs/mtp/ep1 ] && [ -e /dev/usb-ffs/mtp/ep2 ] && [ -e /dev/usb-ffs/mtp/ep3 ]; then
        MTP_READY=1
    fi
    if [ -e /dev/usb-ffs/adb/ep1 ] && [ -e /dev/usb-ffs/adb/ep2 ]; then
        ADB_READY=1
    fi
    if [ "$MTP_READY" -eq 1 ] && [ "$ADB_READY" -eq 1 ]; then
        break
    fi
    sleep 0.2
    i=$((i + 1))
done

log "FFS readiness: MTP_READY=$MTP_READY ADB_READY=$ADB_READY (waited $((i * 200))ms)"

# Unbind UDC briefly while reconfiguring composite gadget
printf '' > "$G/UDC" 2>/dev/null || true

# Set composite gadget IDs and descriptors (keep serialnumber = berlin-ram-probe)
printf '0x22b8' > "$G/idVendor"
printf '0x2e76' > "$G/idProduct"
printf '0x0201' > "$G/bcdUSB"
printf '0xef' > "$G/bDeviceClass"
printf '0x02' > "$G/bDeviceSubClass"
printf '0x01' > "$G/bDeviceProtocol"

printf 'berlin-ram-probe' > "$G/strings/0x409/serialnumber"
printf 'Motorola' > "$G/strings/0x409/manufacturer"
printf 'Edge 20 (Droidian + Waydroid)' > "$G/strings/0x409/product"
printf 'ACM+MTP+ADB' > "$G/configs/c.1/strings/0x409/configuration"
printf '500' > "$G/configs/c.1/MaxPower"

# Keep os_desc disabled by default on berlin dwc3 (composite bind is reliable without it;
# Linux GVFS/libmtp and Windows detect Imaging 06/01/01 + "MTP" interface string).
printf '0' > "$G/os_desc/use" 2>/dev/null || true
rm -f "$G/os_desc/c.1"

# Remove stale symlinks for FFS before relinking based on readiness.
# IMPORTANT: link ffs.adb BEFORE ffs.mtp. On berlin's dwc3, ffs.mtp before ffs.adb
# can fail UDC bind with -EIO.
rm -f "$G/configs/c.1/ffs.mtp" "$G/configs/c.1/ffs.adb"

# Keep ACM console linked
[ -L "$G/configs/c.1/acm.console" ] || ln -s "$G/functions/acm.console" "$G/configs/c.1/acm.console"

if [ "$ADB_READY" -eq 1 ]; then
    ln -s "$G/functions/ffs.adb" "$G/configs/c.1/ffs.adb" || log "WARN: failed to link ffs.adb"
fi
if [ "$MTP_READY" -eq 1 ]; then
    ln -s "$G/functions/ffs.mtp" "$G/configs/c.1/ffs.mtp" || log "WARN: failed to link ffs.mtp"
fi

# Attempt composite bind; fall back to ACM-only so console is never lost
if ! udc_err=$(printf '%s' "$UDC_NAME" 2>&1 > "$G/UDC"); then
    log "ERROR: composite UDC bind failed ($udc_err); falling back to acm.console only"
    rm -f "$G/configs/c.1/ffs.mtp" "$G/configs/c.1/ffs.adb" "$G/os_desc/c.1"
    printf '0' > "$G/os_desc/use" 2>/dev/null || true
    printf '0x0525' > "$G/idVendor"
    printf '0xa4a7' > "$G/idProduct"
    printf '0x00' > "$G/bDeviceClass"
    printf '0x00' > "$G/bDeviceSubClass"
    printf '0x00' > "$G/bDeviceProtocol"
    printf '%s' "$UDC_NAME" > "$G/UDC" || {
        log "FATAL: fallback ACM bind also failed"
        exit 1
    }
    exit 1
fi

log "Bound composite gadget on $UDC_NAME (ACM=1 MTP=$MTP_READY ADB=$ADB_READY)"
exit 0
