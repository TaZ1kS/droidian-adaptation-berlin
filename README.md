# Droidian on Motorola Edge 20 (berlin)

An experimental RAM-only Droidian port for the Motorola Edge 20 (berlin, SM7325). The PC boots a temporary image and sends the root filesystem over USB. Android partitions are not flashed. A forced restart returns to Android; changes made during the RAM session do not persist.

## Status

The V30 reference boot showed the Phosh display, Wi-Fi and real battery percentage. Touch and the power button worked in earlier sessions, but were not rechecked in that cold boot. Volume buttons, sound, calls and mobile data, Bluetooth, camera and sensors are work in progress or unverified.

The saved 144 Hz mode can initially appear as 48 Hz to Phoc after a cold boot. Reapplying the setting and restarting Phosh reported 144 Hz in the reference test. The stripped public image has not yet had a cold boot; it should be tested before relying on it.

## Run a release

Use an unlocked berlin and a Linux PC with `adb`, `fastboot`, Bash, Python 3 and `sha256sum`. Extract the release package and run from its directory:

```sh
sha256sum -c *.sha256
adb reboot bootloader
chmod +x start.sh
sudo ./start.sh
```

The default PIN is `1234`. Connect Wi-Fi manually in Settings. Configure USB permissions if the PC cannot open fastboot or the serial gadget. `./start.sh --dry-run` verifies the package without contacting a device.

Release packages, when published, will be listed on the [releases page](https://github.com/TaZ1kS/droidian-adaptation-berlin/releases). No download is published by this repository update.

## Display refresh

`rate-set list` lists available rates; `rate-set status` shows the saved and Phoc-reported rates. Use `rate-set 144 --apply` to save 144 Hz and restart Phosh. Supported values are `48`, `60`, `90`, `120`, and `144`; `rate-set reset --apply` returns to the default.

## Build from source

The kernel source is [droidian-kernel-berlin](https://github.com/TaZ1kS/droidian-kernel-berlin), branch `berlin`, commit `8e2cde396d481e95bc101a2d7282ca360b4b75fc`. This tree uses Linux 5.4.302 and `configs/berlin.config`. With an Android-compatible LLVM toolchain:

```sh
git clone --branch berlin https://github.com/TaZ1kS/droidian-kernel-berlin.git kernel-berlin
KERNEL_SRC="$PWD/kernel-berlin" ./scripts/build-kernel.sh
```

The repository excludes vendor firmware, Android components, the rootfs, modules and build outputs. Supply the compatible assets from sources you are authorized to use: static AArch64 BusyBox and the dmsetup runtime under `berlin/probe`, GPU firmware under `berlin/probe/lib/firmware`, the API 33 rootfs, and a matching WLAN module and Wi-Fi configuration. The firmware and WLAN files are checked against the hashes used by the tested setup. The vendor mapping and slot layout are device-specific.

With `mkbootimg`, `cpio`, `gzip`, `modinfo` and an AArch64 glibc cross-compiler installed:

```sh
WLAN_MODULE=/path/to/wlan.ko WCNSS_QCOM_CFG=/path/to/WCNSS_qcom_cfg.ini \
  bash droidian/package-droidian-init.sh
```

The build produces a new source-built image under `berlin/images`; its result is not identical to the stripped public release and requires its own device test. Wi-Fi initialization copies the EFS partitions into RAM-backed loop devices and checks that the Android container cannot write to the physical devices before starting the modem.

The adaptation scripts are GPL-2.0-only. Kernel licensing is described in the [kernel repository](https://github.com/TaZ1kS/droidian-kernel-berlin).
