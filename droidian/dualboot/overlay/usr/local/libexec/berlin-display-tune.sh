#!/bin/sh
set -eu

# Tune big (policy4) and prime (policy7) schedutil responsiveness so
# compositor and UI frames meet the 6.94 ms (144 Hz) deadline. Leave policy0,
# scaling_min_freq, and the schedutil governor untouched so idle drops back
# to 300/691.2/806.4 MHz.
tune_policy() {
    dir="/sys/devices/system/cpu/cpufreq/$1/schedutil"
    [ -d "$dir" ] || return 0
    echo 500 > "$dir/up_rate_limit_us"
    echo 20000 > "$dir/down_rate_limit_us"
    echo 65 > "$dir/hispeed_load"
    echo "$2" > "$dir/hispeed_freq"
}

tune_policy policy4 1651200
tune_policy policy7 1766400

# Wait briefly for phoc after phosh.service starts, then pin all phoc threads
# to A78 cores 4-7 so the compositor does not stall on A55 little cores.
i=0
while [ "$i" -lt 40 ]; do
    pids=$(pidof phoc 2>/dev/null || true)
    if [ -n "$pids" ]; then
        for pid in $pids; do
            taskset -acp 4-7 "$pid" >/dev/null 2>&1 || true
        done
        exit 0
    fi
    i=$((i + 1))
    sleep 0.25
done
exit 0
