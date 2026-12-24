#!/bin/sh
set -eu

# 1. Lower kernel firmware_class sysfs fallback timeout from 60s to 5s so no missing
#    optional firmware can stall audio or modem bring-up for a minute.
if [ -w /sys/class/firmware/timeout ]; then
    echo 5 > /sys/class/firmware/timeout || true
fi

# 2. Abort any stalled early-boot sysfs fallback requests (e.g. yupik_ipa_fws.mdt,
#    regulatory.db) queued before /vendor/firmware_mnt was mounted.
for f in /sys/class/firmware/*/loading; do
    [ -w "$f" ] || continue
    echo -1 > "$f" 2>/dev/null || true
done

# 3. Symlink cs35l41 speaker amp firmware into /lib/firmware so kernel direct load
#    succeeds immediately instead of blocking pulseaudio for 60s.
mkdir -p /lib/firmware
for src_dir in /android/vendor/firmware /var/lib/lxc/android/rootfs/vendor/firmware; do
    [ -d "$src_dir" ] || continue
    for fw in "$src_dir"/cs35l41-dsp1-spk-*.wmfw "$src_dir"/cs35l41-dsp1-spk-*.bin; do
        [ -f "$fw" ] || continue
        dst="/lib/firmware/${fw##*/}"
        if [ ! -e "$dst" ]; then
            ln -sf "$fw" "$dst"
        fi
    done
done
