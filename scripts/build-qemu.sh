#!/bin/sh
# Fetch QEMU, apply the li-charger patches and build qemu-system-avr.
#
#   QEMU_DIR   source tree (default third_party/qemu)
#   QEMU_REF   upstream tag (default v11.1.4)
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
QEMU_DIR=${QEMU_DIR:-$ROOT/third_party/qemu}
QEMU_REF=${QEMU_REF:-v11.1.4}
QEMU_URL=${QEMU_URL:-https://gitlab.com/qemu-project/qemu.git}

if [ ! -d "$QEMU_DIR/.git" ]; then
    git clone --depth 1 --branch "$QEMU_REF" "$QEMU_URL" "$QEMU_DIR"
fi

cd "$QEMU_DIR"
for patch in "$ROOT"/qemu-patches/*.patch; do
    if git apply --reverse --check "$patch" 2>/dev/null; then
        echo "already applied: $(basename "$patch")"
    else
        echo "applying: $(basename "$patch")"
        git apply --index "$patch"
    fi
done

# (Re)configure when there is no build, or when the build's Python venv
# broke (e.g. the system Python or meson was reinstalled).
if [ ! -f build/build.ninja ] || ! build/pyvenv/bin/meson --version \
        >/dev/null 2>&1; then
    ./configure --target-list=avr-softmmu --disable-docs --disable-tools \
        --disable-guest-agent --disable-user
fi
ninja -C build qemu-system-avr
echo "built $QEMU_DIR/build/qemu-system-avr"
