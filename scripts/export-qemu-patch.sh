#!/bin/sh
# Regenerate qemu-patches/ from the working tree of third_party/qemu
# (tracked changes and new files) without touching its git index.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
QEMU_DIR=${QEMU_DIR:-$ROOT/third_party/qemu}
OUT=$ROOT/qemu-patches/0001-hw-avr-li-charger-mock-hardware.patch
INDEX=$(mktemp)
trap 'rm -f "$INDEX"' EXIT

cd "$QEMU_DIR"
export GIT_INDEX_FILE="$INDEX"
git read-tree HEAD
git add -A
{
    cat "$ROOT/qemu-patches/HEADER"
    echo "---"
    git diff --cached --stat HEAD
    echo
    git diff --cached HEAD
} > "$OUT"
echo "wrote $OUT ($(grep -c '^diff --git' "$OUT") files)"
