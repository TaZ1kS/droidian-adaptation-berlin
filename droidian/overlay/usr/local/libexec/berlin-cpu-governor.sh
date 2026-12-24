#!/bin/sh
set -eu
for policy in /sys/devices/system/cpu/cpufreq/policy*; do
    [ -r "$policy/scaling_available_governors" ] || continue
    [ -w "$policy/scaling_governor" ] || continue
    if grep -qw schedutil "$policy/scaling_available_governors"; then
        echo schedutil > "$policy/scaling_governor"
    fi
done
