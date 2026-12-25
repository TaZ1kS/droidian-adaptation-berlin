#!/bin/sh
# Wrapper installed via dpkg-divert because berlin's 5.4 kernel has
# CONFIG_NETFILTER_XT_TARGET_CHECKSUM unset.
ORIG="/usr/lib/waydroid/data/scripts/waydroid-net.sh.distrib"
TMP="$(mktemp /run/waydroid-net.XXXXXX)"
trap 'rm -f "$TMP"' EXIT HUP INT TERM
sed 's/\(-j CHECKSUM --checksum-fill\)$/\1 || true/' "$ORIG" > "$TMP"
sh "$TMP" "$@"
