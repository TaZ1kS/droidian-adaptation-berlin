#!/bin/sh
set -eu
pid=$(pgrep -f '^/system/bin/init second_stage$' | head -n 1)
[ -n "$pid" ]
/usr/bin/nsenter -t "$pid" -m -p -r -w -- /system/bin/setprop persist.vendor.service.bdroid.sibs false
exec /usr/bin/nsenter -t "$pid" -m -p -r -w -- /system/bin/env soc=moselle /vendor/bin/hw/android.hardware.bluetooth@1.0-service-qti
