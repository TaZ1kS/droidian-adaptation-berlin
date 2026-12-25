#!/bin/sh
set -eu

pid=""
for _ in $(seq 1 30); do
    pid=$(pgrep -f '^/system/bin/init second_stage$' | head -n 1 || true)
    if [ -n "$pid" ] && [ -d "/proc/$pid/root/mnt/vendor/persist/sensors" ]; then
        break
    fi
    sleep 0.5
done
[ -n "$pid" ]

# Expose FastRPC character devices inside Android LXC /dev dynamically
for devname in adsprpc-smd adsprpc-smd-secure; do
    sysdev="/sys/class/fastrpc/$devname/dev"
    [ -r "$sysdev" ] || continue
    IFS=: read -r maj min < "$sysdev"
    node="/proc/$pid/root/dev/$devname"
    if [ ! -c "$node" ]; then
        mknod -m 0666 "$node" c "$maj" "$min"
    else
        chmod 0666 "$node"
    fi
done

# Ensure writable sensor runtime directory exists inside Android /data/vendor/sensors
sdir="/proc/$pid/root/data/vendor/sensors"
mkdir -p "$sdir/scripts"
chown -R 1000:1000 "$sdir"
chmod 0775 "$sdir"

exec /usr/bin/nsenter -t "$pid" -m -p -r -w -- /vendor/bin/sscrpcd sensorspd
