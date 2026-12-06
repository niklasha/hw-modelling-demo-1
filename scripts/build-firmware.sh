#!/bin/sh
# Fetch and build the li-charger firmware; installs build/firmware/li-charger.elf
#
#   FW_DIR       source tree (default third_party/li-charger)
#   FW_REF       li-charger revision (default: v3.2.1, b7a9d81)
#   ARDUINO_DIR  Arduino core (default /usr/share/arduino, Debian 'arduino-core-avr')
#   AVR_TOOLS_DIR  avr-gcc prefix (default /usr)
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
FW_DIR=${FW_DIR:-$ROOT/third_party/li-charger}
FW_REF=${FW_REF:-b7a9d817fc53555e32c025b848128c247f5d50ad}
FW_URL=${FW_URL:-https://github.com/microfarad-de/li-charger.git}
ARDUINO_DIR=${ARDUINO_DIR:-/usr/share/arduino}
AVR_TOOLS_DIR=${AVR_TOOLS_DIR:-/usr}
# The Trace submodule commit pinned by b7a9d81 is not on GitHub; use the
# head of its li-charger branch.
TRACE_REF=c43ed8f310cf9e43b7a99658f8a64036edc8baa4

if [ ! -d "$FW_DIR/.git" ]; then
    git clone "$FW_URL" "$FW_DIR"
fi
cd "$FW_DIR"
git checkout -q "$FW_REF"
# Submodules are registered with ssh:// URLs; fetch them over https.
git -c url.https://github.com/.insteadOf=ssh://git@github.com/ \
    submodule update --init 2>/dev/null || true
if ! git -C src/Trace cat-file -e "$TRACE_REF^{commit}" 2>/dev/null; then
    git -c url.https://github.com/.insteadOf=ssh://git@github.com/ \
        submodule update --init --remote src/Trace
fi
git -C src/Trace checkout -q "$TRACE_REF"
git submodule status

# Debian's arduino-core-avr has the Arduino 1.5+ layout (hardware/arduino/avr)
# but no lib/version.txt, so arduino-mk must be told the version.
LAYOUT_ARGS=
if [ -f "$ARDUINO_DIR/hardware/arduino/avr/boards.txt" ]; then
    LAYOUT_ARGS="ARCHITECTURE=avr ARDUINO_VERSION=${ARDUINO_VERSION:-10807}"
fi

# avr-size from Debian does not know '-C --mcu'; the ELF is what matters.
# shellcheck disable=SC2086
make ARDUINO_DIR="$ARDUINO_DIR" AVR_TOOLS_DIR="$AVR_TOOLS_DIR" \
     ARDMK_DIR=arduino-mk SIZEFLAGS=-A $LAYOUT_ARGS
mkdir -p "$ROOT/build/firmware"
cp build-pro-16MHzatmega328/li-charger_.elf "$ROOT/build/firmware/li-charger.elf"
echo "installed $ROOT/build/firmware/li-charger.elf"
