#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/../berlin"
stage=$(mktemp -d "$PWD/droidian-probe.XXXXXX")
trap 'rm -rf -- "$stage"' EXIT
cp -a probe/. "$stage/"
mkdir -p "$stage/modules"
cp ../droidian/test-droidian-init.sh "$stage/"
chmod 0755 "$stage/test-droidian-init.sh"
cp halium-kernel/drivers/block/zram/zram.ko "$stage/zram.ko"
drm_module=$(find halium-kernel -name msm_drm.ko -print -quit)
test -s "$drm_module"
cp "$drm_module" "$stage/msm_drm.ko"
for name in mmi_annotate mmi_info bm_adsp_ulog mmi_charger qti_glink_charger sensors_class mmi_relay touchscreen_mmi stmicro_mmi; do
    module=$(find halium-kernel -name "$name.ko" -print -quit)
    test -s "$module"
    cp "$module" "$stage/modules/"
done
sed -i 's@/lib/modules/\$module.ko@/modules/$module.ko@' "$stage/berlin-init"
(
  printf '\000\000\000\000'
  cd "$stage"
  find . -print0 | cpio --null -o --format=newc --owner=0:0 | gzip -n
) > images/droidian-ramdisk.cpio.gz
ramdisk_size=$(stat -c '%s' images/droidian-ramdisk.cpio.gz)
test "$ramdisk_size" -lt 67108864
mkbootimg --header_version 3 --os_version 17.0.0 --os_patch_level 2026-11 \
  --kernel halium-kernel/arch/arm64/boot/Image --ramdisk images/droidian-ramdisk.cpio.gz \
  --cmdline 'rdinit=/berlin-init androidboot.init_rc=/graphics-init.rc msm_drm.dsi_display0=qcom,mdss_dsi_mot_csot_nt37701_667_1080x2400_dsc_cmd_v2:timing1' \
  -o images/droidian-test.img
stat -c 'Droidian test image: %n (%s bytes)' images/droidian-test.img
(cd images && sha256sum droidian-test.img > droidian-test.img.sha256sum)
