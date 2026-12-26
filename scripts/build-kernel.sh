#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

usage() {
    cat <<'EOF'
Usage: build-kernel.sh [--config-only] [--help]

Environment variables:
  KERNEL_SRC           Path to droidian-kernel-berlin checkout (required)
  OUT_DIR              Build output directory (default: ./berlin/halium-kernel)
  ARCH                 Target architecture (default: arm64)
  SUBARCH              Target sub-architecture (default: arm64)
  DEFCONFIG            Kernel defconfig target (optional; overrides KERNEL_CONFIG)
  KERNEL_CONFIG        Full .config snapshot (default: ./configs/berlin.config)
  TOOLCHAIN_DIR        Optional clang toolchain directory (bin/ is added to PATH)
  LLVM                 LLVM flag for make (default: 1)
  CC                   C compiler (default: clang)
  CROSS_COMPILE        Optional cross-compiler prefix
  CROSS_COMPILE_ARM32  Optional 32-bit compat cross-compiler prefix
  JOBS                 Parallel make jobs (default: nproc)
  TARGETS              Make targets (default: "Image modules")
EOF
}

CONFIG_ONLY=0
for arg in "$@"; do
    case "$arg" in
        --config-only) CONFIG_ONLY=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
    esac
done

: "${KERNEL_SRC:?Set KERNEL_SRC to the Berlin kernel checkout}"
[ -f "$KERNEL_SRC/Makefile" ] || { echo "Invalid KERNEL_SRC (Makefile missing): $KERNEL_SRC" >&2; exit 1; }

ARCH="${ARCH:-arm64}"
SUBARCH="${SUBARCH:-arm64}"
OUT_DIR="${OUT_DIR:-$PWD/berlin/halium-kernel}"
KERNEL_CONFIG="${KERNEL_CONFIG:-$PWD/configs/berlin.config}"
LLVM="${LLVM:-1}"
CC="${CC:-clang}"
JOBS="${JOBS:-$(nproc)}"
TARGETS="${TARGETS:-Image modules}"

if [ -n "${TOOLCHAIN_DIR:-}" ]; then
    if [ -d "$TOOLCHAIN_DIR/bin" ]; then
        PATH="$TOOLCHAIN_DIR/bin:$PATH"
    else
        PATH="$TOOLCHAIN_DIR:$PATH"
    fi
    export PATH
fi

mkdir -p "$OUT_DIR"

make_args=(
    -C "$KERNEL_SRC"
    O="$OUT_DIR"
    ARCH="$ARCH"
    SUBARCH="$SUBARCH"
    LLVM="$LLVM"
    CC="$CC"
)
[ -n "${CROSS_COMPILE:-}" ] && make_args+=(CROSS_COMPILE="$CROSS_COMPILE")
[ -n "${CROSS_COMPILE_ARM32:-}" ] && make_args+=(CROSS_COMPILE_ARM32="$CROSS_COMPILE_ARM32")

if [ -n "${DEFCONFIG:-}" ]; then
    make "${make_args[@]}" "$DEFCONFIG"
else
    cp "$KERNEL_CONFIG" "$OUT_DIR/.config"
    make "${make_args[@]}" olddefconfig
fi

if [ "$CONFIG_ONLY" -eq 1 ]; then
    exit 0
fi

# shellcheck disable=SC2086
make "${make_args[@]}" -j"$JOBS" $TARGETS
