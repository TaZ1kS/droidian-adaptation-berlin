#!/system/bin/sh
mkdir -p /data/berlin-diag
{
    echo '=== Android properties ==='
    echo 'sys.use_memfd:'
    /system/bin/getprop sys.use_memfd
    /system/bin/getprop ro.build.version.sdk
    /system/bin/getprop ro.vendor.build.version.sdk
    /system/bin/getprop ro.boot.selinux
    echo '=== Android device nodes ==='
    boot_id=$(cat /proc/sys/kernel/random/boot_id)
    /system/bin/ls -l "/dev/ashmem$boot_id" /dev/ashmem /dev/binder /dev/hwbinder /dev/vndbinder /dev/binderfs
    echo '=== Android process status ==='
    /system/bin/ps -A
} > /data/berlin-diag/android-state.txt 2>&1
exec /system/bin/logcat -b all -v threadtime -f /data/berlin-diag/logcat.txt
