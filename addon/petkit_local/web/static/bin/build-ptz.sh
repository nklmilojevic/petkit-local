#!/bin/bash
# Build ptz-mipsel, the camera-turning helper for the Purobot Ultra (T6).
#
# Static musl, MIPS32r2, soft-float: no libc or FPU assumptions about the box.
# Uses zig's bundled clang + musl, pinned through the `ziglang` wheel so the
# build needs neither Docker nor a downloaded cross toolchain, and is
# byte-for-byte reproducible (the SHA-256 below is what it must print).
#
# Run from anywhere; output lands next to this script.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ZIG_VERSION="0.17.1"

python3 -m pip install --quiet "ziglang==${ZIG_VERSION}"
python3 -m ziglang cc -target mipsel-linux-musleabi -mcpu=mips32r2 \
    -Os -static -s -o "${HERE}/ptz-mipsel" "${HERE}/ptz.c"

sha256sum "${HERE}/ptz-mipsel"
