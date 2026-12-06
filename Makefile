# li-charger firmware regression tests on QEMU mock hardware
#
#   make            build QEMU (patched) and the firmware
#   make test       run the regression suite
#   make test-slow  include the long tests (T_max: 45 virtual minutes)
#   make dashboard  live web dashboard on http://127.0.0.1:8765/
#                   (DASHBOARD_ARGS="--port 9000 --speed max" ...)

PYTEST ?= python3 -m pytest
PYTEST_ARGS ?=
DASHBOARD_ARGS ?=
# pytest-xdist runs the simulations in parallel when installed
XDIST := $(shell python3 -c "import xdist" 2>/dev/null && echo "-n auto")

QEMU_BIN := third_party/qemu/build/qemu-system-avr
FIRMWARE := build/firmware/li-charger.elf

all: $(QEMU_BIN) $(FIRMWARE)

qemu $(QEMU_BIN): qemu-patches/0001-hw-avr-li-charger-mock-hardware.patch
	./scripts/build-qemu.sh

firmware $(FIRMWARE):
	./scripts/build-firmware.sh

test: all
	$(PYTEST) $(XDIST) $(PYTEST_ARGS)

test-slow: all
	$(PYTEST) $(XDIST) --runslow $(PYTEST_ARGS)

# Live dashboard: tools/dashboard/README.md
dashboard: all
	python3 tools/dashboard/server.py $(DASHBOARD_ARGS)

# Regenerate the patch after editing third_party/qemu
patch:
	./scripts/export-qemu-patch.sh

clean:
	rm -rf build

.PHONY: all qemu firmware test test-slow dashboard patch clean
