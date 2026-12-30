# Droidian adaptation for Motorola Edge 20 (berlin)

Adaptation files, initramfs scripts, systemd units, overlays, and build helpers for running Droidian (Debian / Phosh / Halium 13) on the Motorola Edge 20 (`berlin`, model `XT2143-1`, Qualcomm SM7325).

Current release: `v35` (persistent A/B dual-boot, kernel `5.4.302-moto+`).

- Slot A: Android on unencrypted `/data` (tested with RisingOS Revived A17 + DFE NEO v2)
- Slot B: Droidian booting from a read-write loop-mounted `/data/linux/root_image.img`

## Status (v35)

Working on hardware:
- Persistent A/B dual-boot (Slot A Android, Slot B Droidian) with automatic boot-success marking (`berlin-boot-success.service`)
- Display and touch, refresh rate switching (`48 / 60 / 90 / 120 / 144 Hz`)
- Auto-brightness, auto-rotation, and proximity sensor via ADSP QMI (`berlin-sensors-proxy.py`)
- Floating rotation suggestion button and Double-Tap to Wake (DT2W)
- ADSP Moto Gestures (`berlin-moto-gestures.py`): Chop-Chop flashlight, Double Twist camera, and Lift to Wake
- Goodix fingerprint scanner with Gatekeeper RPMB UID isolation (`gk_handle_fix.c`) and screen-off unlock (`berlin-fpd-unlockd.py`)
- Speaker, earpiece, and Bluetooth HFP headset microphone audio (SLIMbus SCO bridge)
- Wi-Fi, LTE mobile data, SMS, voice calls, and GPS
- Waydroid (Android 13 container) with Adreno 642L GPU, Qualcomm Venus hardware video decoding, and auto-freeze on idle/lock
- Composite USB gadget: ACM debug console, MTP (`umtprd`), and Waydroid ADB FunctionFS bridge
- `Settings -> zPuPe special` panel: A/B slot switcher, rotation button toggle, and early-boot factory reset
- Clean power off and reboot via SysRq handler (`berlin-power-action`) and shortened `lxc@android.service` stop timeout
- Read-only EFS protection for `sdd14`, `sde12`, `sde13`, `sde14`, and `persist` (`sde2`)

Notes and caveats:
- Fingerprint dual-boot order: disable Android PIN/password and delete Android fingerprints before enrolling fingerprints in Droidian, then re-enable PIN/password and fingerprints in Android. Slot A and Slot B share Qualcomm Gatekeeper RPMB state.
- For mobile data (LTE), select your carrier APN once under `Settings -> Mobile Network -> Access Point Names`.
- Default Droidian PIN/password is `1234`.
- `droidian/dualboot/guide.md` is kept as an internal Ukrainian bring-up log from earlier sessions.

## Building & GPLv2 Info

### Kernel source and toolchain

- Kernel repository: `https://github.com/TaZ1kS/droidian-kernel-berlin`
- Branch: `berlin`
- Tag: `v35`
- Defconfig: `arch/arm64/configs/droidian_berlin_defconfig` (in kernel repo)
- Full `.config` snapshot: `configs/berlin.config` (in this repo)
- Toolchain: AOSP Clang `r596125` (`clang 22.0.2`, `LLD 22.0.2`, build `15071444`, LLVM commit `de03d430485c884861198b25459851f429cbdbad`)
- Toolchain source: `https://android.googlesource.com/platform/prebuilts/clang/host/linux-x86/`

Build the kernel using `scripts/build-kernel.sh`:

```sh
git clone --branch berlin https://github.com/TaZ1kS/droidian-kernel-berlin.git kernel-berlin
export TOOLCHAIN_DIR=/path/to/clang-r596125
export KERNEL_SRC="$PWD/kernel-berlin"
export OUT_DIR="$PWD/out/kernel"

./scripts/build-kernel.sh
```

Environment variables supported by `scripts/build-kernel.sh`:
- `KERNEL_SRC`: path to the kernel checkout (required)
- `OUT_DIR`: build output directory (default: `./berlin/halium-kernel`)
- `ARCH` / `SUBARCH`: target architecture (default: `arm64`)
- `DEFCONFIG`: defconfig target in the kernel tree (if set, overrides `KERNEL_CONFIG`)
- `KERNEL_CONFIG`: full `.config` path (default: `./configs/berlin.config`)
- `TOOLCHAIN_DIR`: clang directory (`bin/` is prepended to `PATH`)
- `LLVM`: LLVM flag for `make` (default: `1`)
- `CC`: C compiler (default: `clang`)
- `CROSS_COMPILE` / `CROSS_COMPILE_ARM32`: optional GNU cross prefixes
- `JOBS`: parallel jobs (default: `nproc`)
- `TARGETS`: make targets (default: `Image modules`)

To only validate the config:

```sh
./scripts/build-kernel.sh --config-only
```

### Boot image and initramfs packaging

The repository does not store vendor firmware, proprietary Android blobs, rootfs images, compiled `.ko` modules, or ELF binaries. Provide compatible assets (`wlan.ko`, `WCNSS_qcom_cfg.ini`, static BusyBox, GPU firmware, and the Halium 13 rootfs) from your own device or authorized sources.

With `mkbootimg`, `cpio`, `gzip`, `modinfo`, and `aarch64-linux-gnu-gcc` installed:

```sh
KERNEL_OUT="$PWD/out/kernel" \
IMAGE_DIR="$PWD/out/images" \
WLAN_MODULE=/path/to/wlan.ko \
WCNSS_QCOM_CFG=/path/to/WCNSS_qcom_cfg.ini \
  bash droidian/package-droidian-init.sh
```

To convert a base RAM-boot image into the RW dual-boot image used on Slot B, use `droidian/dualboot/patch-boot-rw-rootfs.py`.

To package the staged development assets (`camera`, `bt`, `gps`, `voice`) into `berlin-fix_0.1_arm64.deb`:

```sh
BERLIN_WORK_DIR=/path/to/work OUT_DEB="$PWD/out/berlin-fix_0.1_arm64.deb" \
  python3 droidian/dualboot/build-dev-fixes.py
```

### Userspace C helpers and external daemons

Small C helpers and patches live in source form under:
- `droidian/berlin_rate.c` (`libberlin_rate.so`)
- `droidian/overlay/usr/local/src/berlin-qsee-stubs/` (`gk_handle_fix.c`, `km_init.c`, `rpmb_bootdev_shim.c`, `ssd_stub.c`)
- `droidian/dualboot/overlay/usr/local/src/berlin-phosh-screenshot-delay/berlin-phosh-screenshot-delay.c`
- `droidian/dualboot/overlay/usr/local/src/berlin-waydroid/` (`berlin-hwc-inhibit-fix.c`, `berlin-qc2-apexsupport-stub.c`, `berlin-readlink-fix.c`, `berlin-waydroid-autofreeze.c`, `berlin-waydroid-adb-ffs.c`)
- `droidian/dualboot/zpupe-gnome-control-center.patch` (applies to `gnome-control-center`)

MTP support uses the external `umtprd` daemon built from upstream [viveris/uMTP-Responder](https://github.com/viveris/uMTP-Responder) (tag `umtprd-2.0.0`). Only the device config (`droidian/dualboot/overlay/etc/umtprd/umtprd.conf`) and systemd unit (`berlin-mtp.service`) are stored in this repository.

## Downloads

- Releases: `https://github.com/TaZ1kS/droidian-adaptation-berlin/releases`
- XDA thread: `https://xdaforums.com/t/unoffical-wip-droidian-early-bring-up.4813151/`

Older `v30` RAM-boot usage is preserved in the `v30` tag and `droidian/start.sh`.

## Support & Issues

Report bugs and build issues on:
- XDA thread: `https://xdaforums.com/t/unoffical-wip-droidian-early-bring-up.4813151/`
- GitHub Issues: `https://github.com/TaZ1kS/droidian-adaptation-berlin/issues`

Attach `dmesg` or `journalctl` output when reporting hardware issues.

## Credits

- Motorola Mobility / Lenovo for the SM7325 kernel base
- LineageOS (`LineageOS/android_kernel_motorola_sm7325`) maintainers and contributors, including Nolen Johnson, Andrew Hexen, Tashfin Shakeer Rhythm, and Wiktor Jozwiak
- Droidian Project (Debian mobile base, Phosh packaging, `droidian-fpd`, Halium integration)
- Halium Project (`libhybris`, `libbiometry_fp_api`, Android LXC container base)
- GNOME, Phosh, Phoc, and wlroots developers (including Ilia Bozhinov for `wlr-foreign-toplevel-management-unstable-v1.xml`)
- Waydroid Project (Android 13 container runtime)
- Jean-Francois DEL NERO / Viveris (`uMTP-Responder` v2.0.0)
- RisingOS Revived (`berlin` Android 17 base used for Slot A testing) and DFE NEO v2 (`leegarchat`)

## License

- Adaptation scripts, systemd units, configuration files, and original C helpers in this repository: GPL-2.0-only (see `LICENSE`).
- `droidian/dualboot/zpupe-gnome-control-center.patch`: GPL-2.0-or-later (matching upstream `gnome-control-center`).
- `droidian/dualboot/overlay/usr/local/src/berlin-waydroid/wlr-foreign-toplevel-management-unstable-v1.xml`: MIT (Copyright 2018 Ilia Bozhinov, original header preserved).
- External `umtprd` daemon (`https://github.com/viveris/uMTP-Responder`): GPL-3.0-or-later (not vendored in this repository).
- Kernel source: GPL-2.0 (`https://github.com/TaZ1kS/droidian-kernel-berlin`).
