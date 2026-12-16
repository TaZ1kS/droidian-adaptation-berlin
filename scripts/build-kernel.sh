#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
: "${KERNEL_SRC:?Set KERNEL_SRC to the Berlin kernel checkout}"
out="$PWD/berlin/halium-kernel"
mkdir -p "$out"
cp configs/berlin.config "$out/.config"
make -C "$KERNEL_SRC" O="$out" ARCH=arm64 LLVM=1 olddefconfig
make -C "$KERNEL_SRC" O="$out" ARCH=arm64 LLVM=1 -j"${JOBS:-$(nproc)}" Image modules
