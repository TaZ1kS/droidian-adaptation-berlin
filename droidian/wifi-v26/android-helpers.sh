#!/system/bin/sh
set -eu
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/system/bin:/vendor/bin
[ "$(id -u)" = 0 ]
grep -qx '0::/lxc.payload.android' /proc/self/cgroup
mkdir /dev/.berlin-v26
launch() {
    name=$1
    shift
    if pidof "$name"; then exit 1; fi
    nohup "/vendor/bin/$name" "$@" </dev/null >"/dev/.berlin-v26/$name.log" 2>&1 &
    sleep 1
    pidof "$name"
}
launch qrtr-ns -f
launch pd-mapper
launch pm-service
launch tftp_server
launch rmt_storage
sleep 2
for name in qrtr-ns pd-mapper pm-service tftp_server rmt_storage; do
    pidof "$name"
done
logcat -d -v threadtime --pid="$(pidof rmt_storage)" | grep -E 'Shared memory|GPT partitions|Registering |denied|permitted'
