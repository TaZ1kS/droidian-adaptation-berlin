#!/bin/sh
set -eu

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

MOD_DIR="${BERLIN_LTE_MOD_DIR:-/usr/local/lib/berlin-lte}"
MOD_CTL="${MOD_DIR}/rmnet_ctl.ko"
MOD_CORE="${MOD_DIR}/rmnet_core.ko"
RADIO_GID=1001

# 0. Let berlin-wifi.service finish modem, WPSS, and wlan0 bring-up undisturbed
i=0
while [ "$i" -lt 120 ]; do
    s5="$(cat /sys/bus/msm_subsys/devices/subsys5/state 2>/dev/null || true)"
    if [ "$s5" = "ONLINE" ] && { [ -d /sys/class/net/wlan0 ] || [ "$i" -ge 90 ]; }; then
        echo "berlin-netmgrd: modem ONLINE (wlan0=$([ -d /sys/class/net/wlan0 ] && echo yes || echo no)) at t=${i}s"
        break
    fi
    sleep 1
    i=$((i + 1))
done
sleep 0.5

# 1. Load rmnet_ctl / rmnet_core idempotently
if ! grep -q '^rmnet_ctl ' /proc/modules; then
    [ -f "$MOD_CTL" ] || { echo "berlin-netmgrd: missing $MOD_CTL" >&2; exit 1; }
    insmod "$MOD_CTL"
fi
if ! grep -q '^rmnet_core ' /proc/modules; then
    [ -f "$MOD_CORE" ] || { echo "berlin-netmgrd: missing $MOD_CORE" >&2; exit 1; }
    insmod "$MOD_CORE"
fi

# 2. Locate Android container init PID (second_stage)
APID=""
i=0
while [ "$i" -lt 60 ]; do
    for p in /proc/[0-9]*; do
        [ -r "$p/cmdline" ] || continue
        if tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q '/system/bin/init second_stage'; then
            APID="${p##*/}"
            break
        fi
    done
    [ -n "$APID" ] && break
    sleep 0.5
    i=$((i + 1))
done
[ -n "$APID" ] || { echo "berlin-netmgrd: Android init (second_stage) PID not found" >&2; exit 1; }

AR="/proc/${APID}/root"

# 3. Wait up to 15s for dynamic IPA char nodes, then create them in Android /dev (0660 root:radio)
for cls in ipa ipaNatTable ipaIpv6CTTable ipa_adpl ipa_odl_ctl ipa_tethering_bridge; do
    devfile="/sys/class/${cls}/${cls}/dev"
    w=0
    while [ ! -r "$devfile" ] && [ "$w" -lt 30 ]; do
        sleep 0.5
        w=$((w + 1))
    done
    [ -r "$devfile" ] || { echo "berlin-netmgrd: missing $devfile" >&2; exit 1; }
    majmin="$(cat "$devfile")"
    maj="${majmin%%:*}"
    min="${majmin##*:}"
    node="${AR}/dev/${cls}"
    if [ ! -c "$node" ]; then
        rm -f "$node"
        mknod -m 0660 "$node" c "$maj" "$min"
    fi
    chown "0:${RADIO_GID}" "$node"
    chmod 0660 "$node"
done

# 4. Prepare netmgrd socket & recovery directories inside Android root
mkdir -p "${AR}/dev/socket/netmgr" "${AR}/data/vendor/netmgr/recovery"
chown "${RADIO_GID}:${RADIO_GID}" "${AR}/dev/socket/netmgr" "${AR}/data/vendor/netmgr/recovery"
chmod 0750 "${AR}/dev/socket/netmgr"
chmod 0770 "${AR}/data/vendor/netmgr/recovery"
if [ ! -f "${AR}/data/vendor/netmgr/recovery/recovery_info" ]; then
    : > "${AR}/data/vendor/netmgr/recovery/recovery_info"
fi
chown "${RADIO_GID}:${RADIO_GID}" "${AR}/data/vendor/netmgr/recovery/recovery_info"
chmod 0660 "${AR}/data/vendor/netmgr/recovery/recovery_info"

# 5. Tune socket buffers expected by netmgrd / QMAPv5
sysctl -w net.core.rmem_max=16777216 >/dev/null
sysctl -w net.core.wmem_max=8388608 >/dev/null

# 5b. Ensure Android system_suspend AIDL/HIDL service is running (netmgrd waits for it)
SUSP_BIN="/system/bin/hw/android.system.suspend@1.0-service"
if [ -x "${AR}${SUSP_BIN}" ] && ! grep -al 'android\.system\.suspend' /proc/[0-9]*/cmdline >/dev/null 2>&1; then
    nsenter -t "$APID" -m -p -u -i -n -r \
        /system/bin/env PATH=/vendor/bin:/system/bin ANDROID_ROOT=/system ANDROID_DATA=/data \
        "$SUSP_BIN" >/run/berlin-suspend.log 2>&1 </dev/null &
    sleep 0.3
fi

# 6. Exec netmgrd in Android namespaces (with -p so /proc/self/exe resolves properly)
exec nsenter -t "$APID" -m -p -u -i -n -r \
    /system/bin/env PATH=/vendor/bin:/system/bin ANDROID_ROOT=/system ANDROID_DATA=/data \
    /vendor/bin/netmgrd
