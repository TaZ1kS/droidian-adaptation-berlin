#!/bin/sh
set -eu

RTC_SYS="/sys/class/rtc/rtc0/since_epoch"
OFFSET_DIR="/var/lib/berlin-rtc"
OFFSET_FILE="${OFFSET_DIR}/offset"
MIN_VALID_EPOCH=1700000000

is_int() {
    case "${1:-}" in
        ""|-) return 1 ;;
        -*)
            rest="${1#-}"
            case "$rest" in
                *[!0-9]*) return 1 ;;
                *) return 0 ;;
            esac
            ;;
        *[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}

log() {
    if command -v logger >/dev/null 2>&1; then
        logger -t berlin-rtc "$*"
    fi
    echo "berlin-rtc: $*"
}

cmd_restore() {
    [ -r "$RTC_SYS" ] || { log "rtc sysfs not readable: $RTC_SYS"; exit 0; }
    [ -r "$OFFSET_FILE" ] || { log "no saved offset yet: $OFFSET_FILE"; exit 0; }

    rtc="$(tr -d '[:space:]' < "$RTC_SYS")"
    offset="$(tr -d '[:space:]' < "$OFFSET_FILE")"
    now="$(date -u +%s)"

    if ! is_int "$rtc" || ! is_int "$offset" || ! is_int "$now"; then
        log "invalid integer value (rtc=$rtc offset=$offset now=$now)"
        exit 0
    fi

    target=$((rtc + offset))
    if [ "$target" -ge "$MIN_VALID_EPOCH" ] && { [ "$now" -lt "$MIN_VALID_EPOCH" ] || [ "$now" -lt "$target" ]; }; then
        date -u -s "@$target" >/dev/null
        log "restored UTC time from rtc0 + offset (target=$target)"
    fi
}

cmd_save() {
    [ -r "$RTC_SYS" ] || { log "rtc sysfs not readable: $RTC_SYS"; exit 0; }

    rtc="$(tr -d '[:space:]' < "$RTC_SYS")"
    now="$(date -u +%s)"

    if ! is_int "$rtc" || ! is_int "$now"; then
        log "invalid integer value (rtc=$rtc now=$now)"
        exit 0
    fi

    if [ "$now" -lt "$MIN_VALID_EPOCH" ]; then
        log "system clock not yet valid (now=$now), skipping save"
        exit 0
    fi

    offset=$((now - rtc))
    mkdir -p "$OFFSET_DIR"
    tmp="${OFFSET_FILE}.tmp.$$"
    printf '%s\n' "$offset" > "$tmp"
    sync "$tmp" 2>/dev/null || true
    mv -f "$tmp" "$OFFSET_FILE"
    log "saved offset ($offset)"
}

case "${1:-}" in
    restore) cmd_restore ;;
    save) cmd_save ;;
    *)
        echo "Usage: $0 {restore|save}" >&2
        exit 1
        ;;
esac
