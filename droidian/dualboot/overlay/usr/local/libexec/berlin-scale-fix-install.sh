#!/bin/sh
set -eu
src=/usr/local/lib/libberlin_rate.scale-fix.so
dst=/usr/local/lib/libberlin_rate.so
[ -f "$src" ] || exit 0
if ! cmp -s "$src" "$dst" 2>/dev/null; then
    tmp="${dst}.tmp.$$"
    cp -f "$src" "$tmp"
    chmod 0755 "$tmp"
    mv -f "$tmp" "$dst"
fi
