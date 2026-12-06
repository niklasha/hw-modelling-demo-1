# hw-modelling-demo-1: a Li-ion charger modelled in QEMU

This project tests charger firmware against an emulated board, with no hardware on the bench.

- **The board.** The emulated board is the open-source
  [li-charger](https://github.com/microfarad-de/li-charger), a CC/CV Li-ion charger built on an ATmega328P.
- **The model.** QEMU emulates the microcontroller's peripherals. A physics model covers the power stage, the sense network and the battery.
- **The firmware.** The real firmware binary runs unchanged.
- **The tests.** A pytest suite talks to the firmware over its serial console. Over QMP it reads and changes every component value while the firmware runs. That includes faults no one would provoke on a real bench: shorted outputs, a battery pulled mid-charge, a stuck-high gate.

```
make            # fetch + patch + build qemu-system-avr, fetch + build the reference firmware
make test       # regression suite: about 1 min with pytest-xdist, 4 min without
```

The suite found three defects in the reference firmware and one in upstream QEMU (see [Findings](#findings)).

## Contents

- [Why](#why)
- [Status](#status)
- [Quick start](#quick-start)
- [Architecture](#architecture)
- [The emulated hardware](#the-emulated-hardware)
- [The test harness](#the-test-harness)
- [Dashboard](#dashboard)
- [What is tested](#what-is-tested)
- [Findings](#findings)
- [Running your own firmware](#running-your-own-firmware)
- [Fidelity and limitations](#fidelity-and-limitations)
- [Roadmap](#roadmap)
- [Repository layout](#repository-layout)
- [Credits and licences](#credits-and-licences)

## Why

Charger firmware is safety-critical and awkward to test. The interesting cases involve:

- batteries that are empty, damaged or the wrong type;
- a battery removed mid-charge;
- shorts and broken power paths;
- hours of virtual time.

On real hardware these tests are slow, destructive or dangerous. In emulation each one is a few lines of Python, and it runs the same way every time.

The model is also meant as a development target for new firmware. Every pin, register and analog quantity the firmware sees is modelled. The tests check behaviour (currents, voltages, timing, indication) rather than implementation details.

## Status

| Part | State |
|---|---|
| ATmega328P peripherals in QEMU: GPIO, timers 0 to 2, ADC, EEPROM, watchdog, USART0 | Done |
| li-charger board model: supply, MOSFET, diode, shunt, sense filters, simple battery | Done |
| pytest harness and regression suite: 30 passed, 1 skipped, 3 expected failures | Done |
| QEMU fix: the AVR CPU now resets on a system reset | Done, in the patch |
| Expansion panel: buttons, potentiometers, aux LEDs, die temperature | Done |
| Web dashboard: live schematic, battery bay, knobs, charts, serial console, fault injection | Done |
| Firmware-agnostic safety test suite with a physics-only oracle | In progress |
| Battery objects with electrical, thermal and protection models, plus a safety monitor | In progress |
| Requirements specification for charger firmware | Drafting |
| Parallel formal models in Lean or Z3 | Planned |

## Quick start

On Debian 13:

```sh
sudo apt install build-essential ninja-build meson pkg-config libglib2.0-dev python3-venv \
    gcc-avr binutils-avr avr-libc arduino-core-avr python3 python3-pytest make
sudo apt install python3-pytest-xdist   # optional: runs the simulations in parallel

make             # clones QEMU v11.1.4 and the firmware into third_party/, patches, builds
make test        # the regression suite
make test-slow   # also the 45-virtual-minute T_max test, about 20 min
```

Other targets:

| Target | What it does |
|---|---|
| `make qemu` | Clone, patch and build `qemu-system-avr` only |
| `make firmware` | Fetch and build the reference firmware at a pinned commit |
| `make dashboard` | Start the live web dashboard on http://127.0.0.1:8765/ |
| `make patch` | Re-export `qemu-patches/` after editing `third_party/qemu` |
| `make clean` | Remove `build/` |

`LICHARGER_QEMU` and `LICHARGER_FIRMWARE` override the binaries the tests use.

## Architecture

```mermaid
flowchart LR
    subgraph host["Host"]
        T["pytest suite<br/>tests/test_*.py"] --> H["LiChargerSim<br/>tests/licharger"]
    end
    H -- "QMP socket<br/>qom-get / qom-set, stop / cont, system_reset" --> QM
    H -- "serial socket<br/>USART0, 115200 baud" --> QM
    H -- "EEPROM image, qemu.log" --> QM
    subgraph QM["qemu-system-avr -M li-charger   (-icount shift=6, deterministic)"]
        MCU["/machine/mcu<br/>ATmega328P: CPU, GPIO B/C/D,<br/>timers 0-2, ADC, EEPROM, WDT, USART0"]
        BRD["/machine/charger<br/>board model: supply, power path,<br/>sense network, battery, faults"]
        MCU -- "PB1 / OC1A gate PWM" --> BRD
        BRD -- "ADC0 = B+ divider, ADC1 = shunt" --> MCU
        MCU -- "PB5 LED" --> BRD
    end
```

The board model reproduces the li-charger schematic:

```mermaid
flowchart LR
    A["DC adapter<br/>19.5 V, 3.33 A limit"] --> Q1["Q1 IRF5305<br/>P-MOSFET, high side"]
    Q1 --> D1["D1 BY255"] --> BP(("B+")) --> P["Li-ion pack<br/>N cells"] --> BM(("B-")) --> RS["Rs 0.5 ohm<br/>shunt"] --> G["0 V"]
    MCU["ATmega328P"] -- "D9 / OC1A, PWM 31.4 kHz" --> Q2["Q2 BC547"] --> Q1
    BP -- "180k / 10k divider, 100 nF" --> MCU
    BM -- "10k / 100 nF" --> MCU
```

There is no inductor or linear regulator. During each PWM on-time the adapter's current limit sets the current, and the duty cycle sets the average.

[`docs/architecture.html`](docs/architecture.html) is a fuller reference: the module list, ADC scaling, pin map, memory and register map, interrupt vectors and setup notes. Download it and open it in a browser.

## The emulated hardware

`qemu-system-avr -M li-charger -bios firmware.elf` is an ATmega328P at 16 MHz, modelled closely enough for unmodified firmware:

- **GPIO:** PIN, DDR and PORT, with pull-up and output-enable signals wired to the board.
- **Timers 0, 1 and 2:** 8 and 16 bit, all waveform modes. Output compare feeds a PWM duty cycle to the board.
- **ADC:** 10 bit, with reference selection, ADLAR and conversion timing. It also covers the bandgap and GND channels, and can add optional noise (`avr-adc.noise-lsb`).
- **EEPROM:** a timed write sequence, persisted to a raw image:
  `-drive if=none,id=e,format=raw,file=eeprom.bin -global avr-eeprom.drive=e`.
- **Watchdog:** interrupt and reset modes and MCUSR. Resets are counted in `/machine/mcu/wdt` `reset-count`.
- **USART0:** real frame timing, so 115200 baud output takes real virtual time.

The board (`/machine/charger`) solves the circuit averaged over each PWM period, because the 31.4 kHz PWM is far faster than the 1 ms sense filters. It integrates the battery lazily in steps of at most 1 ms.

Every parameter is a QOM property. Set it at start-up with `-global li-charger-board.<name>=<value>`, or at run time with QMP `qom-set`:

| Kind | Properties |
|---|---|
| Supply and power path | `supply-voltage`, `supply-resistance`, `supply-current-limit`, `fet-rds-on`, `diode-vf`, `diode-resistance`, `shunt-resistance`, `wire-resistance`, `output-capacitance` |
| Sense network | `divider-top`, `divider-bottom`, `a0-capacitance`, `a1-resistance`, `a1-capacitance`, `mcu-pullup`, `vcc` |
| Battery | `battery-cells`, `battery-capacity` (Ah per cell), `battery-r0`, `battery-r1`, `battery-c1`, `battery-load-current`, `battery-ocv-offset` |
| Faults (bool) | `battery-connected`, `output-short`, `gate-pullup-on` |
| Expansion panel | `button0` to `button3` (pressed pulls PD2 to PD5 low), `pot0`, `pot1` (0 to 1 of Vcc on ADC2, ADC3), `mcu-temperature` (°C, on ADC8), `aux-led0` to `aux-led2` (read-only brightness of PB2, PB3, PB4) |
| Observables | `time`, `gate-duty`, `gate-on-time`, `battery-soc`, `battery-ocv`, `battery-polarization`, `battery-voltage`, `battery-current`, `on-current`, `supply-current`, `charge`, `v1`, `v2`, `adc0-voltage`, `adc1-voltage`, `max-cell-voltage`, `max-current`, `led`, `led-toggles`, `led-history`, `gate-history` |

`battery-soc` and `battery-ocv` are writable, so a test can set the battery's state. `charge`, `max-*` and `gate-on-time` reset when written. The two histories hold the last 128 changes as `t_ns:value`.

QEMU runs with `-icount shift=6,sleep=off`. That gives about 15.6 MIPS of virtual CPU, is fully deterministic, and runs about 2.5 times faster than real time on a desktop. All harness timeouts are in virtual seconds.

## The test harness

```python
from licharger import LiChargerSim, NvmConfig, build_image

with LiChargerSim(workdir, eeprom=build_image(NvmConfig(num_cells=4)),
                  board={"battery-cells": 4, "battery-soc": 0.3}) as sim:
    sim.expect(r"^Charging$", timeout=4)        # serial console, virtual seconds
    sim.run_for(8)
    print(sim.status())                         # the firmware's '.' status, parsed
    t = sim.inject(output_short=True)           # VM paused while set: exact fault time
    sim.expect(r"ERROR$", 2)
    assert sim.gate_off_after(t) - t < 0.25     # MOSFET reaction time
```

Helpers:

| Helper | Use |
|---|---|
| `get`, `set`, `snapshot` | QOM properties |
| `sample` | Record properties over virtual time |
| `inject` | Pause, set, resume; returns the exact virtual time of the change |
| `gate_on_intervals`, `gate_off_after` | MOSFET timing from the gate history |
| `led_segments`, `assert_blink` | LED patterns |
| `reset` | The reset button |
| `eeprom_image` | Read back the EEPROM file |

The `charger(...)` pytest fixture creates simulations. After every test it checks two things:

- **No watchdog resets** happened.
- **QEMU logged nothing** under `-d guest_errors,unimp,invalid_mem`. That catches:
  - guest errors reported by the device models;
  - any access to a register without a model (the whole I/O space is backed by an "unimplemented device");
  - stray accesses outside mapped memory.

On failure the fixture attaches the tail of the serial console to the report.

## Dashboard

```sh
make dashboard        # then open http://127.0.0.1:8765/
```

A local web GUI on top of the harness. It runs one QEMU instance and shows the board live:

- the power path, with current flow;
- the battery bay;
- the front panel, with buttons, knobs and LEDs;
- the GPIO ports;
- charts and the serial console.

You can change the supply, swap or eject the battery, turn the knobs, inject faults, and pause, reset or speed up the emulation. It needs only the Python standard library and loads nothing from the internet. The server binds to loopback by default.

Thermal and safety-monitor panels appear once the battery objects land in QEMU; until then they say so. See [`tools/dashboard/README.md`](tools/dashboard/README.md) for options and keyboard shortcuts.

## What is tested

| File | Covers |
|---|---|
| `test_boot.py` | Banner and help; the CRC matches the image; a blank or corrupt EEPROM locks out charging (200/200 ms blink); waiting with no battery (500/1500 ms); the 2 s validation before charging; the MOSFET stays off during boot. |
| `test_charging.py` | 1 A constant current, with the firmware's V1, V2 and I readings checked against the model; 100 mA safe charge below 2.8 V; a full CC/CV cycle ending at I_full, with the voltage bound and LED patterns; trickle charge after self-discharge; C_max termination; T_max termination (slow); a 4-cell pack; a pack with the wrong cell count is never charged. |
| `test_faults.py` | Battery removed and reinserted; overvoltage; undervoltage; output short; open power path. Each checks that the MOSFET switches off within DELAY_ERROR + 100 ms and that the charger stays off. |
| `test_cli.py` | EEPROM status; a setting survives a reset and is applied; out-of-range values are rejected without writing the EEPROM; V1 calibration; V2 calibration without current is rejected. |
| `test_panel.py` | The expansion panel, through a small probe firmware (`tests/firmware/panel.c`): buttons reach PIND and survive a reset; potentiometers reach the ADC; die temperature on ADC8; aux LED brightness follows GPIO and PWM; li-charger leaves the aux LEDs dark. |

## Findings

### Defects in li-charger v3.2.1

Each defect is documented by a strict xfail test. The test will report XPASS, and fail, once the defect is fixed upstream, as a reminder to drop the marker.

1. **The MOSFET is driven fully on for about 33 ms at boot** (`test_mosfet_stays_off_during_boot`).
   - Commit b7a9d81 sets `PORTB = 0x3F`, which enables the D9 pull-up, before `pinMode(MOSFET_PIN, OUTPUT)`.
   - D9 therefore goes high, and the adapter's full current flows before any battery validation.
   - Fix: clear PORTB1 before `pinMode`.
2. **An output short is reported as "Overvolt"** (`test_output_short_reported_as_undervolt`). `G.v = G.v1 - G.v2` is unsigned, so with V2 ≥ V1 it wraps to about 4.29 kV. The charger still shuts off.
3. **`ncells 0` is accepted** (`test_zero_cells_rejected`). `Nvm.numCells < 0` is always false for a `uint8_t`, and every voltage threshold then becomes 0 V.

The simulation also shows two things that are not defects:

- With one cell the V1 ADC step is 20.4 mV and the ADC truncates, so the end-of-charge voltage reaches about 4.22 V.
- Above V_MAX the PWM backs off slowly up to V_MAX + 10 × V_WINDOW, which allows the same overshoot during fast transients.

### Defect in upstream QEMU, fixed here

The AVR machines never reset the CPU on a system reset. The CPU is not on a bus, and nothing registered it. A watchdog reset or `system_reset` reset the peripherals but left the CPU running the old code.

The patch registers the CPU with `qemu_register_resettable()` and clears pending interrupts on reset.

## Running your own firmware

The model doesn't depend on li-charger. Any ATmega328P firmware built for 16 MHz and linked at address 0 runs on it:

```sh
third_party/qemu/build/qemu-system-avr -M li-charger -bios your-firmware.elf \
  -display none -monitor none -icount shift=6,sleep=off \
  -chardev socket,id=ser0,path=/tmp/lc-serial.sock,server=on,wait=off -serial chardev:ser0 \
  -qmp unix:/tmp/lc-qmp.sock,server=on,wait=off \
  -global li-charger-board.battery-cells=2 -global li-charger-board.battery-soc=0.3 \
  -d guest_errors,unimp,invalid_mem -D qemu.log
```

Things to know:

- **Gate drive.** Drive the gate from Timer1 channel A (D9). The board reads the duty cycle and period from the OC1A output in any timer mode.
- **ADC reference.** Use the internal 1.1 V reference for the sense channels. One count is then 20.4 mV at B+ and 2.15 mA through the shunt.
- **Peripherals.** Use only modelled peripherals. The following log as unimplemented and fail the harness: external and pin-change interrupts, the analog comparator, TWI, SPI, sleep control and CLKPR.
- **Fuses.** Fuses, lock bits and the bootloader section are not modelled.

## Fidelity and limitations

The model is good for control logic, timing in milliseconds, and fault handling. It does not model:

- **PWM ripple.** Only averages are modelled; `avr-adc.noise-lsb` adds measurement noise.
- **Switching losses.**
- **Component tolerance and drift.** Set them through properties instead.
- **Supply effects:** brown-out, noise on the MCU supply, ESD and EMC.
- **Battery temperature and ageing.** These come with the new battery objects (see [Roadmap](#roadmap)).
- **Some MCU features:** INT0/1, pin-change interrupts, the comparator, TWI, SPI, OCR double buffering, timer input capture and asynchronous Timer2.
- **Instruction cycle counts.** Every instruction takes 64 ns of virtual time, so worst-case timing still needs analysis on the target.

These features are modelled but not yet exercised by any test: ADC interrupt and auto-trigger modes, timer modes other than those used by the Arduino core and li-charger, and the watchdog and EEPROM interrupts.

## Roadmap

- **Battery models as hot-pluggable QOM objects.**
  - `li-ion-battery-ecm`: an equivalent circuit with up to two RC pairs, hysteresis, and NMC, LCO, LFP and LTO presets.
  - `li-ion-battery-tremblay`.
  - Both share a lumped thermal model and an optional DW01-style protection circuit.
  - A passive safety monitor records every excursion from the cell's safe operating area: voltage, current, pulse current, temperature, heating rate, overcharge, pre-charge, float charge. Tests can then fail on unsafe handling by the firmware.
  - The monitor's checks export as a JSON spec, the basis for parallel models in Lean or Z3.
- **Safety test suite:** firmware-agnostic integration tests that judge any charger firmware only by what happens to the cells. Includes wrong-pack, hot-swap, single-fault and hostile-configuration scenarios, deliberately unsafe firmwares that prove the tests catch them, and a requirement traceability report.
- **Requirements specification** for charger firmware, derived from the model. It covers safety (IEC 62368-1 Annex M, IEC 62133-2, IEC 60730-1 class B), cybersecurity (EU CRA, ETSI EN 303 645), energy and usability. Each requirement is mapped to a test in this suite.

## Repository layout

| Path | Contents |
|---|---|
| `qemu-patches/` | The QEMU v11.1.4 patch: AVR peripherals, the board model, the `li-charger` machine and the reset fix. `HEADER` describes it. |
| `scripts/` | `build-qemu.sh`, `build-firmware.sh` (pinned firmware commit) and `export-qemu-patch.sh` |
| `tests/licharger/` | The harness: `LiChargerSim`, the EEPROM image builder and a minimal QMP client |
| `tests/test_*.py` | The regression suite |
| `tests/firmware/` | Probe firmware for the expansion panel tests |
| `tools/dashboard/` | The web dashboard: `server.py` and a static frontend |
| `docs/architecture.html` | Hardware reference: modules, signal chain, pin and memory maps, setup |
| `third_party/` | QEMU and firmware checkouts, created by the scripts and not tracked |
| `build/` | Firmware build output, not tracked |

## Credits and licences

- The charger hardware and the reference firmware are [microfarad-de/li-charger](https://github.com/microfarad-de/li-charger). They are fetched at build time and not included here.
- The QEMU patch modifies [QEMU](https://www.qemu.org/) and is licensed like QEMU, GPL-2.0-or-later. Each new source file carries an SPDX header.
- No licence has been chosen yet for the rest of this repository: the harness, the tests, the scripts and the docs.
