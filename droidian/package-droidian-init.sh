#!/usr/bin/env bash
set -euo pipefail
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
stage=$(mktemp -d "${TMPDIR:-/tmp}/berlin-v30.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
: "${WLAN_MODULE:?Set WLAN_MODULE to the compatible wlan.ko}"
: "${WCNSS_QCOM_CFG:?Set WCNSS_QCOM_CFG to the device Wi-Fi configuration}"
kernel_out="${KERNEL_OUT:-$repo/berlin/halium-kernel}"
image_dir="${IMAGE_DIR:-$repo/berlin/images}"
mkdir -p "$image_dir" "$stage/modules" "$stage/wifi-v26" "$stage/berlin-v29-overlay/usr/local/lib" "$stage/lib/firmware/wlan/qca_cld/qca6750"
image="$image_dir/droidian-wifi-v30-source.img"
ramdisk="$image_dir/droidian-wifi-v30-source.cpio.gz"
[ ! -e "$image" ] && [ ! -e "$ramdisk" ] || { echo 'Output already exists; choose a clean build directory.' >&2; exit 1; }
cp -a "$repo/berlin/probe/." "$stage/"
cp -a "$repo/droidian/overlay/." "$stage/berlin-v29-overlay/"
cp "$repo/droidian/test-droidian-init.sh" "$stage/"
cp "$repo/droidian/wifi-v26/"*.sh "$repo/droidian/wifi-v26/wifi.py" "$repo/droidian/wifi-v26/berlin-wifi.service" "$stage/wifi-v26/"
chmod 755 "$stage/test-droidian-init.sh" "$stage/wifi-v26/"*.sh "$stage/wifi-v26/wifi.py"
install -m 644 "$repo/droidian/wifi-v26/WCNSS_mot_cfg.ini" "$stage/lib/firmware/wlan/qca_cld/qca6750/"
install -m 644 "$WCNSS_QCOM_CFG" "$stage/lib/firmware/wlan/qca_cld/qca6750/WCNSS_qcom_cfg.ini"
install -m 644 "$WLAN_MODULE" "$stage/modules/wlan.ko"
(cd "$stage" && sha256sum -c <<'SUMS'
963ffd62ea9cb9a9cb956c4c5d0c30db89c82e582d19a305500ab03e333579e7  modules/wlan.ko
48e550ff5ced316ccccfcd135e810c3b1a65abd6c11428a0308d2d434d0180e3  lib/firmware/wlan/qca_cld/qca6750/WCNSS_qcom_cfg.ini
SUMS
)
[[ $(modinfo -F vermagic "$stage/modules/wlan.ko") == '5.4.302-moto+ '* ]]
"${CC_AARCH64:-aarch64-linux-gnu-gcc}" -shared -fPIC -O2 "$repo/droidian/berlin_rate.c" -ldl -o "$stage/berlin-v29-overlay/usr/local/lib/libberlin_rate.so"
for pair in 'zram:zram.ko' 'msm_drm:msm_drm.ko'; do
    name=${pair%%:*}; target=${pair#*:}; module=$(find "$kernel_out" -name "$name.ko" -print -quit); test -s "$module"; cp "$module" "$stage/$target"
done
for name in mmi_annotate mmi_info bm_adsp_ulog mmi_charger qti_glink_charger sensors_class mmi_relay touchscreen_mmi stmicro_mmi; do
    module=$(find "$kernel_out" -name "$name.ko" -print -quit); test -s "$module"; cp "$module" "$stage/modules/"
done
(printf '\000\000\000\000'; cd "$stage"; find . -print0 | cpio --null -o --format=newc --owner=0:0 --quiet | gzip -n) > "$ramdisk"
test "$(stat -c %s "$ramdisk")" -lt 67108864
mkbootimg --header_version 3 --os_version 17.0.0 --os_patch_level 2026-11 \
    --kernel "$kernel_out/arch/arm64/boot/Image" --ramdisk "$ramdisk" \
    --cmdline 'rdinit=/berlin-init androidboot.init_rc=/graphics-init.rc msm_drm.dsi_display0=qcom,mdss_dsi_mot_csot_nt37701_667_1080x2400_dsc_cmd_v2:timing1' -o "$image"
sha256sum "$image"
