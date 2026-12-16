# Droidian adaptation for Motorola Berlin

Experimental RAM-only Droidian boot for Motorola Edge 20 (berlin, SM7325).
The test uses fastboot boot and streams the root filesystem over USB.
It does not flash partitions or erase userdata.

## Kernel

Use [droidian-kernel-berlin](https://github.com/TaZ1kS/droidian-kernel-berlin),
branch `berlin`, commit `8e2cde396d481e95bc101a2d7282ca360b4b75fc`.
The fork preserves the upstream kernel history. The build configuration is
`configs/berlin.config`.

With an Android-compatible LLVM toolchain and kernel build dependencies on PATH:

```sh
git clone --branch berlin https://github.com/TaZ1kS/droidian-kernel-berlin.git kernel-berlin
KERNEL_SRC="$PWD/kernel-berlin" ./scripts/build-kernel.sh
```

## External assets

The repository excludes proprietary firmware, vendor binaries, root filesystems
and build outputs. Supply the following from sources you are authorized to use.

- Static AArch64 BusyBox at `berlin/probe/bin/busybox`.
- Device GPU firmware under `berlin/probe/lib/firmware/`.
- AArch64 dmsetup and its runtime under `berlin/probe/ut/usr/`, including
  `sbin/dmsetup` and `lib/aarch64-linux-gnu/ld-linux-aarch64.so.1`.
- The compatible Droidian API 33 rootfs ZIP at `droidian/rootfs-api33.zip`,
  containing `data/rootfs.img` of 4220518400 bytes.
- Compatible Android system/LXC rootfs inside that image and the device vendor
  partition. The vendor mapping in `berlin/probe/vendor-readonly` is specific
  to the tested slot and partition layout. Verify it before booting any device.

## Build and test

Install `mkbootimg`, `cpio`, `gzip`, Python 3.11+, `adb` and `fastboot`.
After building the kernel and supplying the assets:

```sh
bash droidian/package-droidian-init.sh
python3 droidian/boot-droidian.py
```

The launcher reboots connected Android to fastboot, boots the image temporarily,
and transfers the rootfs into RAM. The boot may take several minutes. Use only
with an unlocked Berlin and a verified backup. A forced restart returns to the
installed system. Logs are written under `droidian/logs/`.

## Status

The adaptation includes Phoc/HWC setup, Android LXC integration, ashmem
boot-ID mounting and a power-key wake service using the input group and
Droidian session bus at `/run/user/32011/bus`. Wake was confirmed in the
running RAM session. The rebuilt image containing the fix has not yet been
boot-tested.

The scripts are provided under GPL-2.0-only. Upstream kernel licensing remains
as specified in the kernel repository.
