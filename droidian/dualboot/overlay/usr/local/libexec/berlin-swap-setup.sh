#!/bin/sh
set -e

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

ZRAM_MOD="/usr/lib/berlin/zram.ko"
ZRAM_DEV="/dev/zram0"
ZRAM_SYS="/sys/block/zram0"
ZRAM_SIZE=4294967296
SWAPFILE="/swapfile"

if ! grep -q "^${ZRAM_DEV}[[:space:]]" /proc/swaps; then
    if [ ! -d "$ZRAM_SYS" ]; then
        if [ ! -f "$ZRAM_MOD" ]; then
            echo "missing zram module: $ZRAM_MOD" >&2
            exit 1
        fi
        /sbin/insmod "$ZRAM_MOD" num_devices=1
    fi

    i=0
    while [ "$i" -lt 20 ]; do
        if [ -r "${ZRAM_SYS}/dev" ] && [ -w "${ZRAM_SYS}/disksize" ]; then
            break
        fi
        sleep 0.1
        i=$((i + 1))
    done

    if [ ! -r "${ZRAM_SYS}/dev" ] || [ ! -w "${ZRAM_SYS}/disksize" ]; then
        echo "zram sysfs did not appear" >&2
        exit 1
    fi

    if [ ! -b "$ZRAM_DEV" ]; then
        devnum=$(cat "${ZRAM_SYS}/dev")
        major=${devnum%:*}
        minor=${devnum#*:}
        mknod -m 0660 "$ZRAM_DEV" b "$major" "$minor"
    fi

    echo 1 > "${ZRAM_SYS}/reset" 2>/dev/null || true

    if [ -r "${ZRAM_SYS}/comp_algorithm" ]; then
        algos=$(cat "${ZRAM_SYS}/comp_algorithm")
        case " $algos " in
            *" lz4 "*|*" [lz4] "*)
                echo lz4 > "${ZRAM_SYS}/comp_algorithm"
                ;;
            *" zstd "*|*" [zstd] "*)
                echo zstd > "${ZRAM_SYS}/comp_algorithm"
                ;;
        esac
    fi

    echo "$ZRAM_SIZE" > "${ZRAM_SYS}/disksize"
    /sbin/mkswap -L zram0 "$ZRAM_DEV"
    /sbin/swapon -p 100 "$ZRAM_DEV"
fi

if [ -f "$SWAPFILE" ] && ! grep -q "^${SWAPFILE}[[:space:]]" /proc/swaps; then
    chmod 0600 "$SWAPFILE"
    if ! /sbin/swapon -p 10 "$SWAPFILE" 2>/dev/null; then
        /sbin/mkswap -L swapfile "$SWAPFILE"
        /sbin/swapon -p 10 "$SWAPFILE"
    fi
fi

echo 80 > /proc/sys/vm/swappiness
echo 0 > /proc/sys/vm/page-cluster
