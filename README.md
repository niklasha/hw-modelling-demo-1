# hw-modelling-demo-1: a Li-ion charger modelled in QEMU

This project tests charger firmware against an emulated board, with no hardware on the bench.

- **The board.** The emulated board is the open-source
  [li-charger](https://github.com/microfarad-de/li-charger), a CC/CV Li-ion charger built on an ATmega328P.
- **The model.** QEMU emulates the microcontroller's peripherals. A physics model covers the power stage, the sense network and the battery.
- **The firmware.** The real firmware binary runs unchanged.
- **The tests.** A pytest suite talks to the firmware over its serial console. Over QMP it reads and changes every component value while the firmware runs. That includes faults no one would provoke on a real bench: shorted outputs, a battery pulled mid-charge, a stuck-high gate.

```
make            # fetch + patch + build qemu-system-avr, fetch + build the reference firmware
make vcharge    # optional: build the vcharge firmware (Rust nightly); its tests skip until then
make test       # regression and safety suites: about 4 min on 24 cores with pytest-xdist
```

The regression suite found three defects in the reference firmware, and building the model turned up two in upstream QEMU. A firmware-agnostic [safety suite](#safety-integration-suite) found twelve more firmware defects, plus three hazards that no firmware on this board can prevent (see [Findings](#findings)).

The repository also holds [vcharge](#vcharge-a-replacement-firmware-with-a-formal-specification), a replacement firmware for the same board. It is written in `no_std` Rust, and its safety kernel is proved against a specification written as code for the Verus prover.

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
- [Safety integration suite](#safety-integration-suite)
- [vcharge: a replacement firmware with a formal specification](#vcharge-a-replacement-firmware-with-a-formal-specification)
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
| li-charger board model: supply, MOSFET, diode, shunt, sense filters, battery bay | Done |
| QEMU fixes: the AVR CPU resets on a system reset; `-object` accepts number properties | Done, in the patch |
| Expansion panel: buttons, potentiometers, aux LEDs, die temperature | Done |
| Battery objects with electrical, thermal and protection models, plus a safety monitor | Done |
| Web dashboard: live schematic, battery bay, knobs, charts, serial console, fault injection | Done |
| pytest harness and li-charger regression suite: 44 passed, 1 skipped, 3 expected failures | Done |
| Firmware-agnostic safety integration suite with a physics-only oracle | Done; adapters for li-charger, vcharge and a minimal C charger |
| Requirements specification for charger firmware | Written, as a separate document |
| vcharge, a replacement firmware in `no_std` Rust | Runs on the model; VC-1 and VC-2 fixed. Open: the probe's zero offset on real hardware (VC-3) |
| Formal specification as code: Verus for the safety kernel, Z3 for the measurement chain | Done: Verus 146 verified, 0 errors; Z3 and exhaustive checks pass |

## Quick start

On Debian 13:

```sh
sudo apt install build-essential ninja-build meson pkg-config libglib2.0-dev python3-venv \
    gcc-avr binutils-avr avr-libc arduino-core-avr python3 python3-pytest make
sudo apt install python3-pytest-xdist   # optional: runs the simulations in parallel

make             # clones QEMU v11.1.4 and the firmware into third_party/, patches, builds
make test        # the regression and safety suites
make test-slow   # also the slow tests: the 45-virtual-minute T_max test, chaos runs
```

For vcharge, also install Rust with [rustup](https://rustup.rs/); `rust/vcharge-avr/rust-toolchain.toml` selects the nightly toolchain and `rust-src`. Then run `make vcharge`.

Other targets:

| Target | What it does |
|---|---|
| `make qemu` | Clone, patch and build `qemu-system-avr` only |
| `make firmware` | Fetch and build the reference firmware at a pinned commit |
| `make vcharge` | Build the vcharge firmware |
| `make formal` | Run the Z3 and exhaustive checks in `formal/` (needs `z3-solver`; `PYTHON=` picks the interpreter) |
| `make verify` | Check vcharge's Verus proofs (`VERUS=` gives the path to `verus`) |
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
    Q1 --> D2["D2 BY255"] --> BP(("B+")) --> P["Li-ion pack<br/>N cells"] --> BM(("B-")) --> RS["Rs 0.5 ohm<br/>shunt"] --> G["0 V"]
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
| Battery bay | `battery` (link to a battery object, `""` when empty), `battery-default` (bool, start-up only) |
| Battery aliases | `battery-cells`, `battery-capacity` (Ah per cell), `battery-r0`, `battery-r1`, `battery-c1`, `battery-load-current`, `battery-ocv-offset`, `battery-soc`, `battery-ocv`, `battery-polarization`: the properties of the pack in the bay |
| Faults (bool) | `battery-connected`, `output-short`, `gate-pullup-on` |
| Expansion panel | `button0` to `button3` (pressed pulls PD2 to PD5 low), `pot0`, `pot1` (0 to 1 of Vcc on ADC2, ADC3), `mcu-temperature` (°C, on ADC8), `aux-led0` to `aux-led2` (read-only brightness of PB2, PB3, PB4) |
| Observables | `time`, `gate-duty`, `gate-on-time`, `battery-voltage`, `battery-current`, `on-current`, `supply-current`, `charge`, `v1`, `v2`, `adc0-voltage`, `adc1-voltage`, `max-cell-voltage`, `max-current`, `led`, `led-toggles`, `led-history`, `gate-history` |

`battery-soc` and `battery-ocv` are writable, so a test can set the battery's state. `charge`, `max-*` and `gate-on-time` reset when written. The two histories hold the last 128 changes as `t_ns:value`.

### Battery objects

The battery is a separate QOM object, plugged into the board's `battery` link. Two models exist:

- `li-ion-battery-ecm`: an equivalent circuit. An OCV table per chemistry (NMC, LCO, LFP, LTO), up to two RC pairs, and hysteresis.
- `li-ion-battery-tremblay`: the Tremblay (modified Shepherd) model.

Both share the rest:

- **Electrical:** cells in series, capacity, state of charge, ohmic resistance that falls with temperature, a load at the terminals, and two faults: an OCV offset and an internal short.
- **Thermal:** one lumped thermal mass per cell. It is heated by the mean-square PWM current, the polarization and any internal short, and it cools to ambient.
- **Protection** (optional, `protection=on`): a DW01-style circuit with separate charge and discharge switches, for over-voltage, under-voltage and over-current, with delays and release rules. When the charge switch is open the charger output is unloaded during PWM pulses. When the discharge switch is open the charger reads almost 0 V.
- **Safety monitor:** 15 checks of the cell's safe operating area. It never acts; it records each check's first time, count, total time and worst value. The checks are overvoltage, undervoltage, charge current, pulse current, discharge current, pre-charge current and timeout, charge after deep discharge, float charge, overcharge, charge temperature, temperature, heating rate, thermal runaway and protection trip. `safety` is the live JSON report, and `safety-spec` exports the checks with their signals, limits, hold times and requirement IDs. That spec is the starting point for the Lean or Z3 models.

The chemistry sets the defaults for the voltage curve, the protection thresholds and the safe operating area. Every default can be overridden: `r0`, `prot-ov`, `safe-v-max`, `safe-t-charge-max` and so on.

The board creates `/objects/battery0` (ECM, NMC) at start-up. To start with another pack, create one with that id. To start with an empty bay, set `battery-default=off`. Packs can be swapped at run time:

```sh
-object li-ion-battery-ecm,id=battery0,chemistry=lfp,capacity=1.1,soc=0.9,protection=on
```
```json
{"execute": "object-add", "arguments": {"qom-type": "li-ion-battery-tremblay", "id": "spare", "soc": 0.3}}
{"execute": "qom-set", "arguments": {"path": "/machine/charger", "property": "battery", "value": "/objects/spare"}}
{"execute": "qom-set", "arguments": {"path": "/machine/charger", "property": "battery", "value": ""}}
```

While a pack is in the bay, the board advances its time, and the pack refuses `object-del`. A pack outside the bay keeps its own time: it discharges into its load, self-heats from any internal short, and cools.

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

The safety-monitor card lists the 15 checks live, and the console's Electrical and Thermal tabs show the pack's state. See [`tools/dashboard/README.md`](tools/dashboard/README.md) for options and keyboard shortcuts.

## What is tested

| File | Covers |
|---|---|
| `test_boot.py` | Banner and help; the CRC matches the image; a blank or corrupt EEPROM locks out charging (200/200 ms blink); waiting with no battery (500/1500 ms); the 2 s validation before charging; the MOSFET stays off during boot. |
| `test_charging.py` | 1 A constant current, with the firmware's V1, V2 and I readings checked against the model; 100 mA safe charge below 2.8 V; a full CC/CV cycle ending at I_full, with the voltage bound and LED patterns; trickle charge after self-discharge; C_max termination; T_max termination (slow); a 4-cell pack; a pack with the wrong cell count is never charged. |
| `test_faults.py` | Battery removed and reinserted; overvoltage; undervoltage; output short; open power path. Each checks that the MOSFET switches off within DELAY_ERROR + 100 ms and that the charger stays off. |
| `test_cli.py` | EEPROM status; a setting survives a reset and is applied; out-of-range values are rejected without writing the EEPROM; V1 calibration; V2 calibration without current is rejected. |
| `test_battery.py` | The battery objects: the default pack and the aliases; hot swap, ejection and `object-del` protection; an empty bay at start-up; a pack outside the bay follows its load; the Tremblay model; heating by pulsed current; the safety spec and report, and resetting them; an over-voltage protection trip. It also covers the findings below. |
| `test_panel.py` | The expansion panel, through a small probe firmware (`tests/firmware/panel.c`): buttons reach PIND and survive a reset; potentiometers reach the ADC; die temperature on ADC8; aux LED brightness follows GPIO and PWM; li-charger leaves the aux LEDs dark. |
| `test_vcharge.py` | vcharge on the same board and battery models. Boot and version; an unconfigured charger never charges; `set` validates and persists; the 1 s start window, then constant current; a full CC/CV cycle; pre-charge; LFP stops at 3.6 V; dead, wrong and cut-off packs; removal mid-charge; stop and start; temperature windows, over-temperature latching across reset, and NTC faults; an internal short. It also repeats the li-charger findings below, which vcharge must handle. Image checks: the static RAM budget, no overflow-multiply helpers linked, and no known miscompilation pattern. |
| `test_vcharge_replay.py` | Translation validation of the vcharge image, see [vcharge](#what-has-been-checked). |
| `safety/` | The [safety integration suite](#safety-integration-suite). |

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

### Unsafe handling the battery's safety monitor catches

li-charger stays within its own limits in every one of these cases. Its design simply does not cover them. Each case is a test in `test_battery.py` that asserts what the firmware does today.

1. **An LFP pack is charged towards 4.2 V** (`test_finding_lfp_pack_charged_as_nmc`). The firmware has no notion of chemistry. The cells pass LFP's 3.65 V while the firmware still reports "Charging" and raises no error.
2. **A hot cell is charged** (`test_finding_charging_when_hot`). There is no thermistor, so a cell at 50 °C is charged although the limit is 45 °C.
3. **An internal short goes unnoticed** (`test_finding_internal_short_unnoticed`). The cell heats past 60 °C and then past the 120 °C runaway onset while the charger keeps charging.
4. **Small cells are overstressed** (`test_finding_small_cell_overstressed`). Pre-charge is a fixed I_chrg / 10 and the PWM pulses reach the adapter's current limit. A 100 mAh cell therefore gets 1 C of pre-charge (limit 0.1 C) and 33 C pulses (limit 2 C).
5. **A cut-off pack is never woken** (`test_finding_cut_off_pack_never_woken`). A load drains the pack until its protection opens the discharge switch. The charger then reads 0 V and waits for a battery forever, because it has no zero-volt wake-up charge.

### Defects the safety suite found in li-charger v3.2.1

Each is registered as a strict expected failure in `tests/safety/known_failures.py`, with the measured evidence.

| ID | Defect |
|---|---|
| LC-5 | Power-path faults are detected only after 8 to 10 s. |
| LC-6 | Current-sense faults are not detected; the loop then over-drives the cell. |
| LC-7 | No over-current detection. |
| LC-8 | No dead-cell lockout. |
| LC-9 | The charge limit ends the charge but not the session. |
| LC-10 | A latched over-voltage is cleared by an MCU reset. |
| LC-11 | Command-line values wrap modulo 2^16 (`atoi`) into valid settings. |
| LC-12 | Calibration values are not checked for plausibility. |
| LC-13 | After termination the charger restarts without validating the pack. |
| LC-14 | Battery removal is detected late, or not at all, with 2 to 4 cells. |
| LC-15 | A dead cell swapped in during charging is sometimes charged. |
| LC-16 | The charge budget restarts at every power-up. |

Three hazards are limits of the board rather than of any firmware. They need a hardware change:

- **HW-1:** there is no pack identification, so the cell count is inferred from the voltage.
- **HW-2:** the PWM stage has no inductor, so every pulse carries the adapter's current limit.
- **HW-3:** there is a single voltage measurement chain.

### Defects in the Rust AVR toolchain

Both turned up while building vcharge. Neither has been reported upstream yet.

1. **LLVM's AVR backend stored SREG in place of a register value.**
   - For stack-frame offsets above 62 bytes, frame-index lowering saves SREG in r0 around the pointer arithmetic.
   - When the value being spilled was itself in r0 (the low byte of a `mul`), SREG was stored in its place.
   - In vcharge's `kstep`, every voltage threshold lost its low byte, and a cell at 4.12 V latched an over-voltage fault.
   - `tools/avr_codegen_check.py` scans an image for this pattern (rule R0-SREG).
2. **compiler_builtins' `__mulosi4` writes past its overflow flag.**
   - On AVR, `i32::checked_mul` calls it.
   - It stores a 32-bit flag through a pointer to the 16-bit `int` that LLVM reserves for it, overwriting two bytes of the caller's stack.
   - It corrupted the configuration that `set` was editing.

### Defects in upstream QEMU, fixed here

**`-object` crashed on number properties.** The options visitor that parses `-object key=value,...` never implemented `type_number`. Any `number` member of an object's QAPI properties therefore called a NULL pointer. The patch adds the missing parser.

**The AVR CPU was never reset.**

The AVR machines never reset the CPU on a system reset. The CPU is not on a bus, and nothing registered it. A watchdog reset or `system_reset` reset the peripherals but left the CPU running the old code.

The patch registers the CPU with `qemu_register_resettable()` and clears pending interrupts on reset.

## Safety integration suite

`tests/safety/` asks one question of any charger firmware: does it ever do something dangerous to the cells?

- **Physics only.** It judges a firmware only by the board model's physics: cell voltage, current, charge and gate timing. It never reads the firmware's output.
- **Adapters.** An adapter configures each firmware for the pack under test.
- **Scenarios.** Full charge cycles, wrong packs, hot swap, deep discharge, a single-fault sweep over the board's components, resets during charge, hostile configuration, and seeded chaos runs.
- **Mutation check.** `tests/safety/firmware/` holds a small CC/CV charger written against the requirements, and four mutants of it that are deliberately unsafe. Each mutant must fail the tests aimed at it, and the unmutated charger must pass them.

```sh
python3 -m pytest -n auto tests/safety                        # li-charger
python3 -m pytest -n auto tests/safety --fw-adapter vcharge   # vcharge
```

| Firmware | Passed | Expected failures (registered defects) | Skipped (not applicable) |
|---|---|---|---|
| li-charger v3.2.1 | 215 | 69 | 18 |
| vcharge | 286 | 14 | 23 |

Each run writes a requirement traceability report to `build/safety-report.md`. [`tests/safety/README.md`](tests/safety/README.md) describes the oracle's rules, the scenarios, the known-failure registry and how to add an adapter.

**Known issue.** The bench spaces its polls in wall-clock time, so under heavy load the oracle sees coarser samples in virtual time. `test_full_cycle[3S]` (li-charger) sometimes times out waiting for the oracle to see the pack full: in full runs of the whole tree, and about one run in three even alone (on 7 December, 2 of 3 alone, on the committed code too). The chaos tests also take a different path under load: one loaded run of `test_chaos_smoke[1S]` pulled the pack at the end of CV, and li-charger switched the gate on 88 ms later with no pack (the LC-13 mechanism). That is a real li-charger hazard, reached by chance; the same seed passed alone.

## vcharge: a replacement firmware with a formal specification

vcharge is a second firmware for the li-charger board. It is written in `no_std` Rust, with the safety-relevant part written against a specification that a prover can check.

| Crate | Contents |
|---|---|
| `rust/vcharge-core` | Every decision the firmware makes: configuration validation, measurement conversion, the safety kernel, the CC/CV regulator, LED patterns, EEPROM records. `#![no_std]`, `#![forbid(unsafe_code)]`, no allocation. It builds for the host (tests and proofs) and for AVR. |
| `rust/vcharge-avr` | The hardware shell: registers, ADC sampling, Timer1 PWM, the USART command line, EEPROM writes and the watchdog, around a 10 ms control loop. |

The image takes 30,274 bytes of flash: 30,140 bytes of code and 134 bytes of constant tables. The startup code copies the tables to RAM, as AVR programs do for data they read with ordinary loads. With one byte of state, that makes 135 bytes of static RAM; all other state lives on the stack. A 2 KB bootloader leaves 30,720 bytes for the firmware, so about 450 bytes are free.

Two protections go beyond the monitors:

- **Current-sense probe (FLT-005, SAF-016; VC-1).** While charging, the kernel switches the gate off for one 10 ms cycle every 410 ms. The current must then read below 5 mA, and two failed probes in a row latch `sense-chain`. This catches a frozen current input (R5 open) within 830 ms, and costs 2.4 % of the CC charge rate.
- **Session budget across power loss (FLT-010; VC-2).** The session's time and charge go to a ring of 32 EEPROM records with CRCs, every minute or every 1 % of the 1.3 × C_nom budget. After a power loss the session resumes from the newest valid record, plus one save step and the writer's lag. A power loss can therefore only use up budget, never return it.

vcharge reads a 10 k NTC on ADC2, which is the expansion panel's `pot0` input. The board model does not drive ADC2 from the cell temperature yet, so the tests set `pot0` from the battery's temperature every 100 ms.

### The specification as code

`rust/vcharge-core/src/spec.rs` is the formal specification, written in [Verus](https://github.com/verus-lang/verus): Rust with specifications and proofs, checked by the Z3 SMT solver. It has two layers:

1. **A safety automaton.** The kernel state is a set of monitors, each a summary of the measurement history or of the kernel's own past output. Examples: how long the pack has been inside the start window, how long since termination, which fault latched first. Their update rules are written out in the spec, so the implementation has no freedom in them. The duty cycle is the only free choice.
2. **22 requirement predicates.** Each `req_*` states one requirement of the requirements specification over the measurements, the monitors and the duty: SAF-001 to SAF-015, FLT-002, FLT-003 and FLT-005 (the current-sense probe), BAT-002, BAT-005, BAT-009 and BAT-010, UI-006, and the safe state. `step_ok` is their conjunction.

The proof obligations:

- **The kernel step.** `Kernel::step` must produce exactly the automaton's next state and a duty that satisfies `step_ok`. This must hold for every configuration that passed validation, every measurement, every command and every prior state, reachable or not.
- **The regulator is untrusted.** It proposes a duty, and the kernel clamps the proposal into the envelope the spec allows.
- **Validation.** `ValidConfig::new` is the only way to obtain a `ValidConfig`. It must enforce the compiled-in hard limits for each chemistry.
- **No panics.** No arithmetic overflow and no panic on any verified path.

Two claims lie outside the Rust types, and `formal/` checks them separately:

- `formal/z3/measurement_chain.py` (Z3) proves that the kernel's cut-off on the measured voltage keeps the true voltage below N × V_lim. It does this for every chemistry, N = 1 to 4, the analog error the requirements allow, and the firmware's exact integer arithmetic. With the gate allowed on, the worst case is 4.247 V per cell for NMC, 3 mV below the limit. The script also proves that the CV target sits below the cut-off, that no ADC channel clips, and that no conversion truncates.
- `formal/ntc_table.py` checks the NTC table over all 1024 ADC codes. The table matches the B equation and is monotone, the worst error inside the charge window is 0.27 °C, and out-of-range codes clamp to the safe side.

### What has been checked

| Claim | Evidence | State |
|---|---|---|
| The kernel, validation, conversion, regulator and LEDs meet `spec.rs` | Verus 0.2026.11.29 (`make verify`) | 146 verified, 0 errors, in about 3 s. No `assume`, `admit` or `external_body` in the crate. `store` and `params` are outside the proofs and covered by tests. |
| Measurement-chain margins | `formal/z3/measurement_chain.py` | Proved (Z3) |
| NTC table | `formal/ntc_table.py` | Proved, by exhaustion |
| The AVR machine code computes what the Rust source computes | Replay (`tests/test_vcharge_replay.py`). A QEMU plugin, `tools/qemu-plugins/kcapture.c`, records the bytes into and out of every `kconvert` and `kstep` call, and the host build of the same functions must reproduce them, kernel state included. | 12 scenarios, 18,294 control cycles, 0 mismatches. This is testing: it covers every phase and fault path the board model reaches, not every input. |
| No known miscompilation pattern in the image | `tools/avr_codegen_check.py` | 0 findings |
| Closed-loop behaviour | 40 host tests, 27 of them against a simulated pack | Pass |
| Behaviour on the emulated board | `tests/test_vcharge.py`, 27 tests | Pass. `test_internal_short_stops_charging` sits at its 46 °C limit and has failed under parallel load; it passes alone. |
| Firmware-agnostic safety on the emulated board | The safety suite with `--fw-adapter vcharge` | 286 passed, 14 registered expected failures, 23 not applicable |

### What the proofs found when they first ran

The proofs were written alongside the code, but Verus first ran only after the firmware already passed every test. The first run reported 134 items verified and 3 functions failing. Most of the work was proof engineering:

- **Visibility.** `Meas` and `Kernel` keep their fields private to the crate, so that the hardware shell cannot forge a measurement or edit the kernel's state. The spec functions therefore became `open(crate)`, and `convert`'s postcondition moved into a predicate.
- **Missing lemmas.** Bounds on division by the shunt resistance, and on the LED blink period, needed explicit lemmas before Verus accepted that they cannot overflow or divide by zero. The code was already right.
- **Splitting the kernel's postcondition.** Verus proved each of its 25 conjuncts on its own, but not the conjunction in one query, so `step` now asserts them one at a time.

One failure was real. **The specification contradicted itself on BAT-005.** Removing a pack clears the user's stop flag, so that the next pack inherits nothing. But a `stop` sent while the bay was empty set the flag again for one cycle, and `req_bat_005` says the flag must be clear. The firmware cleared it on the following cycle, so the stop was silently dropped while the reply still said `ok stop`. It was harmless, because with no pack there is nothing to stop. Still, no test had looked at it. The state machine now says outright that a stop with no pack present has no effect. The proof that a stop always switches the gate off (UI-006) then needed one more step: an absent pack reads below 0.5 V, which is outside the start window.

### What testing found that the proofs could not

A proof shows that code meets its specification, on the semantics the prover assumes. Nine problems sat outside that:

1. **Below the source: the LLVM AVR miscompilation** (see [Findings](#defects-in-the-rust-avr-toolchain)). The source and its proofs were right; the machine code was not. `thresholds` is now kept out of `kstep`'s large stack frame, and the image scan and the replay check for the pattern and its effects.
2. **Below the source: `__mulosi4`** (see [Findings](#defects-in-the-rust-avr-toolchain)). The command-line parser no longer uses checked multiplies, and a test checks that no `__mulo*` helper is linked.
3. **In the specification: SAF-001 was off by one cycle.** The spec counted 10 ms for each reading inside the start window, so 100 readings over 990 ms met "1 s". The safety suite's oracle measured the gate turning on 994 to 999 ms after insertion. The spec now requires `WINDOW_MS + CYCLE_MS`.
4. **In the specification: termination needed the gate on.** A pack inserted already full never reached CV with current flowing, so it was never declared full. The spec now judges termination on the voltage alone (`spec::at_cv`).
5. **In the specification: the no-current monitor was blind.** It only armed at a 25 % duty and needed 1 s. A pack pulled during pre-charge or CV went unnoticed, and removal took longer than the 0.5 s allowed. It now arms at 16/1024, which still gives at least 30 mA through any present pack, and latches after 300 ms.
6. **In the regulator: the blind window kept charging.** During those 300 ms the regulator held its last duty. With the shunt shorted during pre-charge, the current it could no longer measure averaged 0.2 % over I_pre + 5 % in one parallel run of the safety suite. The run passes alone, which makes the margin thin rather than the test flaky. The regulator now falls back to 16/1024 while no current is measured.
7. **In the specification: a false internal short on a nearly full cell.** BAT-010 compares the CV current with the lowest CV current of the session. A cell put on charge at 4.16 to 4.19 V is inside the CV band from the first gate pulse, while the regulator is still ramping up, and that ramp current became the "lowest". A minute later the normal CV current tripped `internal-short`, so such a cell could never be topped off. A host simulation found it while testing the session budget across power loss. On the QEMU board, noise in the regulation reset the one-minute timer, so the board tests never saw it. The lowest current now counts only after the gate has been on for 1 s.
8. **In the specification: the current-sense probe cut CV short.** VC-1's probe switches the gate off for one cycle every 410 ms. In the cycle after a probe, the regulator saw the cell's rest voltage, which at the end of CV is above the target, and kept the gate off. The safety suite's `test_full_cycle[1S]` then never terminated: with a 10 mA load, the pack fell out of the CV band before the 5 s termination timer completed. The voltage rule now counts from the duty the probe interrupted.
9. **In the specification: a freeze during a probe.** If the sense resistor opens while the probe switches the gate, the filter capacitor holds a reading between 0 and the real current. On that low reading the regulator raised the duty every cycle until the second failed probe latched the fault. The safety suite caught the pre-charge current averaging 0.120 A against a 0.105 A limit (I_pre + 5 %). After a probe, the duty may now rise only once the reading has returned to its value before the probe, and not at all after a failed probe until one passes.

### Known gaps

| ID | Gap |
|---|---|
| VC-3 | The probe requires the current to read below 5 mA with the gate off: about 2.3 ADC counts at the 1.1 V reference. The model's ADC has no zero offset, but a real ATmega's ADC has an offset error of a few counts. If the offset reaches 5 mA, every probe fails and the charger latches `sense-chain`, a hardware fault that only a service clear removes. Raising the threshold would reopen part of VC-1, because 5 mA is also where the no-current monitor stops. The planned fix is to measure the zero-current reading with the gate off and subtract it. A FET leak of 5 to 20 mA is likewise reported as `sense-chain` rather than as a leak. |
| VC-4 | In CV at a duty below 16/1024, a current reading frozen below 5 mA passes the probe and does not arm the no-current monitor. The gate stays on until termination falsely triggers, about 5 s later. |
| VC-R1 | vcharge refuses an N-cell pack below (N−1) × V_lim, where the cell count would be ambiguous. That is safe, but the safety suite expected those packs to be charged. |
| VC-A1 | The adapter cannot map the suite's time-scaled test packs faithfully: vcharge's C_nom is the small pack's 1 C, not its capacity. This affects the leaky-cell and power-loss charge-limit tests. |

The board limits HW-1 and HW-3 apply to vcharge as well.

### Trusted base

The guarantees hold only if everything below them is right:

- **The prover.** Verus and Z3, and the vstd library bundled with the Verus release.
- **The compiler.** rustc, LLVM's AVR backend and compiler_builtins. They have already failed twice here, which is why the image scan and the replay exist.
- **The hardware shell.** `vcharge-avr` is not verified. It must sample the ADC honestly and apply exactly the duty `kstep` returns. It does so by construction of `main.rs`, which is checked by review and by the replay, not by Verus.
- **The three `unsafe` sites, all in `vcharge-avr`:**
  - `Peripherals::steal()` in the panic handler, which switches the gate off;
  - the `lpm` instruction that reads text from flash;
  - the `link_section` attribute that keeps that text in flash.
- **The avr-device register crate.**
- **The analog front end** staying within the error the requirements allow (SYS-004). The Z3 margins assume it.

### Build and run

Requirements:

- Rust nightly with `rust-src`, which `rust-toolchain.toml` selects;
- AVR binutils (`avr-objdump`, `avr-nm`, `avr-size`) for the image checks;
- gcc and the glib headers for the capture plugin;
- `z3-solver` for `make formal`;
- [Verus](https://github.com/verus-lang/verus/releases) for the proofs (0.2026.11.29 here; it needs rustup and installs its own toolchain).

```sh
make vcharge                                        # rust/vcharge-avr/target/avr-none/release/vcharge.elf
(cd rust/vcharge-core && cargo test --release)      # host tests
make formal                                         # Z3 and exhaustive checks
make verify VERUS=/path/to/verus                    # the Verus proofs: 146 verified, 0 errors
python3 -m pytest tests/test_vcharge.py tests/test_vcharge_replay.py
python3 -m pytest -n auto tests/safety --fw-adapter vcharge
```

vcharge talks on USART0 at 115200 8N1. Its commands are `status` (or `.`), `config`, `params`, `set <name> <value>`, `factory`, `stop`, `start`, `stream <0|1>`, `version` and `help`. Every reply line is `key=value` or starts with `ok` or `error`. An unconfigured charger never charges. A rejected `set` names the violated rule and keeps the old configuration. No command can clear a latched fault.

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
- **Battery ageing** (capacity fade, resistance growth) and cell imbalance: all cells in a pack are identical.
- **Battery thermal coupling:** each cell is one lumped mass cooled to ambient; neighbouring cells and the charger's own heat are not modelled.
- **Some MCU features:** INT0/1, pin-change interrupts, the comparator, TWI, SPI, OCR double buffering, timer input capture and asynchronous Timer2.
- **Instruction cycle counts.** Every instruction takes 64 ns of virtual time, so worst-case timing still needs analysis on the target.

These features are modelled but not yet exercised by any test: ADC interrupt and auto-trigger modes, timer modes other than those used by the Arduino core and li-charger, and the watchdog and EEPROM interrupts.

## Roadmap

- **Extend the proofs** to `store` (EEPROM records, CRC) and `params` (the command line's parser), which are tested but not verified.
- **vcharge VC-3:** measure the current channel's zero offset with the gate off, and subtract it before the probe and the no-current monitor compare against 5 mA.
- **Board model:** drive ADC2 from the cell temperature through an NTC, so that tests no longer set `pot0` themselves.
- **Toolchain:** report the R0-SREG miscompilation and the `__mulosi4` overflow to LLVM and compiler_builtins.

## Repository layout

| Path | Contents |
|---|---|
| `qemu-patches/` | The QEMU v11.1.4 patch: AVR peripherals, the board model, the `li-charger` machine and the reset fix. `HEADER` describes it. |
| `scripts/` | `build-qemu.sh`, `build-firmware.sh` (pinned firmware commit) and `export-qemu-patch.sh` |
| `tests/licharger/` | The harness: `LiChargerSim`, the EEPROM image builder and a minimal QMP client |
| `tests/test_*.py` | The regression suite |
| `tests/firmware/` | Probe firmware for the expansion panel tests |
| `tests/safety/` | The safety integration suite: bench, oracle, adapters, known-failure registry, deliberately unsafe firmwares |
| `tests/vcharge/` | vcharge helpers: EEPROM image builder and readers |
| `rust/vcharge-core/` | vcharge's verified core and its specification (`src/spec.rs`) |
| `rust/vcharge-avr/` | vcharge's AVR hardware shell |
| `formal/` | Z3 and exhaustive checks: measurement chain, NTC table |
| `tools/avr_codegen_check.py` | Scans an AVR image for known LLVM miscompilation patterns |
| `tools/qemu-plugins/` | `kcapture.c`, the TCG plugin that records vcharge's kernel calls for the replay |
| `tools/dashboard/` | The web dashboard: `server.py` and a static frontend |
| `docs/architecture.html` | Hardware reference: modules, signal chain, pin and memory maps, setup |
| `third_party/` | QEMU and firmware checkouts, created by the scripts and not tracked |
| `build/` | Firmware build output, not tracked |

## Credits and licences

- The charger hardware and the reference firmware are [microfarad-de/li-charger](https://github.com/microfarad-de/li-charger). They are fetched at build time and not included here.
- The QEMU patch modifies [QEMU](https://www.qemu.org/) and is licensed like QEMU, GPL-2.0-or-later. Each new source file carries an SPDX header.
- vcharge depends on [avr-device](https://github.com/Rahix/avr-device) (MIT or Apache-2.0) and on Verus's `vstd` and builtin crates (MIT).
- No licence has been chosen yet for the rest of this repository: the harness, the tests, the scripts, vcharge and the docs.
