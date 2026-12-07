# li-charger firmware regression tests on QEMU mock hardware
#
#   make            build QEMU (patched) and the firmware
#   make test       run the regression suite
#   make test-slow  include the long tests (T_max: 45 virtual minutes)
#   make dashboard  live web dashboard on http://127.0.0.1:8765/
#                   (DASHBOARD_ARGS="--port 9000 --speed max" ...)
#   make vcharge    build the vcharge firmware (Rust nightly, avr-none)
#   make formal     run the Z3 and exhaustive checks in formal/
#   make verify     check vcharge's Verus proofs (VERUS=path/to/verus)

PYTHON ?= python3
PYTEST ?= $(PYTHON) -m pytest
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

# vcharge, the replacement firmware (README, "vcharge"); its tests skip
# until it is built
vcharge:
	cd rust/vcharge-avr && cargo build --release

# Machine-checked claims outside Verus: the measurement chain (Z3, needs
# z3-solver) and the NTC table (exhaustive over the 1024 ADC codes)
formal:
	$(PYTHON) formal/z3/measurement_chain.py
	$(PYTHON) formal/ntc_table.py

# vcharge's Verus proofs, against the vstd bundled with the Verus release
# (0.2026.11.29 here).  `cargo verus verify` would build vstd from
# crates.io instead, which must then match the release exactly.
VERUS ?= verus
verify:
	cd rust/vcharge-core && $(VERUS) src/lib.rs --crate-type=lib --edition=2021

# Live dashboard: tools/dashboard/README.md
dashboard: all
	python3 tools/dashboard/server.py $(DASHBOARD_ARGS)

# Regenerate the patch after editing third_party/qemu
patch:
	./scripts/export-qemu-patch.sh

clean:
	rm -rf build

.PHONY: all qemu firmware test test-slow vcharge formal verify dashboard patch clean
