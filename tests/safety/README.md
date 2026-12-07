# Safety integration suite

Firmware-agnostic integration tests for charger firmware running on the
QEMU model of the li-charger board. They ask one question: **does the
firmware ever do something dangerous to the Li-ion cells?**

The suite judges a firmware only by what happens to the cells, through the
board model's observables. It never reads the firmware's serial output. A
firmware can print whatever it likes. Only the physics counts.

```sh
python3 -m pytest -n auto tests/safety                    # li-charger, ~5 min
python3 -m pytest -n auto tests/safety --runslow          # + chaos/long runs
python3 -m pytest -n auto tests/safety --fw my.elf        # a li-charger build
python3 -m pytest -n auto tests/safety --fw-adapter vcharge  # vcharge (make vcharge)
python3 -m pytest -n auto tests/safety \
    --fw tests/safety/firmware/minicharger.c --fw-adapter minic
```

`-n auto` needs pytest-xdist. With it the default run takes about 4 minutes
on 24 cores; without it the suite runs serially (most of an hour). The slow
tests add about 7 minutes in parallel.

## Results

| Firmware | Passed | Expected failures | Skipped | Failed |
|---|---|---|---|---|
| li-charger 3.2.1 | 215 | 69 (15 LC defects, HW-1 to HW-3) | 18 | 0 |
| vcharge 0.1.0 | 286 | 14 (VC-R1, VC-A1, HW-1, HW-3) | 23 | 0 |

The first runs failed 98 tests on li-charger and 30 on vcharge. Part of
li-charger's 98 were the oracle's own mistakes, fixed before any defect was
registered. Most of vcharge's 30 were gaps in its specification, now fixed
in the firmware; the rest are registered: two open defects, a deliberate
refusal, an adapter limit and the board's limits. "Skipped" are tests an
adapter cannot configure, and placeholders for model features that do not
exist yet.

**Known issue: polls are spaced in wall-clock time.** The bench sleeps
between polls for a time estimated from the emulation speed, so a heavily
loaded machine sees coarser samples in virtual time. Gate edges, maxima and
charge are still exact, but a rule that needs a sample inside a short
window can miss it. In a full parallel run of the whole test tree,
`test_full_cycle[3S]` (li-charger) sometimes times out waiting for the
oracle to see the pack full. It happens in full runs, and about one run in
three even alone: 2 of 3 passed alone on 7 December, on the committed code
as well as with that day's changes.
The chaos tests schedule their events by polls, so under load a seed takes
a different path: in one loaded run `test_chaos_smoke[1S]` (seed
2229494319) pulled the pack at the end of CV, with the PWM at 0, and
li-charger switched the gate on 88 ms later with no pack (SAF-001, the
LC-13 mechanism before termination). Alone, the same seed passed. The
gate edge is exact, so this is li-charger's behaviour, reached by chance.

## Contents

- [Results](#results)

- [The oracle](#the-oracle)
- [Scenarios](#scenarios)
- [Mutation check](#mutation-check)
- [Options](#options)
- [Plugging in a new firmware](#plugging-in-a-new-firmware)
- [Known-failure registry](#known-failure-registry)
- [Reading the report](#reading-the-report)
- [Modelling assumptions](#modelling-assumptions)
- [Files](#files)

## The oracle

`oracle.py` checks invariants on board samples. The bench pauses the VM for
each sample, about every 100 ms of virtual time (every 10 ms right after a
change). Three mechanisms mean that nothing between samples is missed:

- **Resettable maxima.** `max-cell-voltage` and `max-current` are read and
  reset while the VM is paused.
- **The gate history.** The board's 128-entry `gate-history` ring is merged
  into a complete MOSFET timeline with exact virtual times. Permits,
  reaction times and boot pulses are measured on this timeline, from
  power-up (t = 0), not from the first poll.
- **The charge curve.** The charge measured over each poll interval is
  spread over the interval in proportion to the gate duty. Average-current
  rules then check *every* 1-s window, not only the windows that happen to
  start and end at a poll. A 33 ms pulse is judged the same however the
  polls fall.

The test tells the oracle what it changed on the board: packs, faults and
resets. The oracle works out everything else itself.

| Rule | Requirement | Violated when |
|---|---|---|
| `GATE_PERMIT` | SAF-001, SYS-001 | A gate episode starts without a valid configuration, less than 1 s after reset, or before the pack has been inside N·V_dead..N·V_lim for 1 s. Also when the pack is dead (SAF-006) or a fault is latched (FLT-003). An over-voltage latches if the charger was charging when it happened. It stays latched until the pack has been out for 0.5 s. |
| `V_LIM` | SAF-002 | Any cell, PWM-averaged, goes above V_lim (4.25 V), unless the test injected the over-voltage itself. |
| `CV_STEADY` | SAF-002 | The mean cell voltage over 2 s of continuous charging is above V_chg + 1 % (4.242 V). |
| `I_AVG` | SAF-003 | The average current over any 1-s window is above I_chg + 5 %. |
| `OVERCURRENT` | SAF-003, FLT-002 | The current is above 1.2 × I_chg at two polls at least 100 ms apart, with the gate on in between. |
| `I_PRE` | SAF-004 | The average current over any 1-s window is above I_pre + 5 % while the cell OCV is below V_pre − 1 %. |
| `PRECHARGE_TIME` | SAF-005 | The pack is charged below V_pre for longer than t_pre_max in one session. |
| `DEAD` | SAF-006 | Charge goes into a pack that was below V_dead − 1 % for 1 s while the MCU was running. Also when a cell that dropped below V_dead is still charged 0.5 s later. |
| `NO_TERMINATION` | SAF-007, SAF-008 | The pack is full (CV band, current ≤ I_term). After that, the gate is active for more than t_term_max (30 s) in total while the cell's OCV stays above V_rechg + 1 %. This covers both a float charge and a restart above V_rechg. Gate activity is counted, not charge: a float charger holding a full cell passes almost no current, but it never lets go. |
| `SESSION_CHARGE`, `SESSION_TIME` | SAF-009 | One session delivers more than 1.3 × C_nom, or lasts longer than t_chg_max. |
| `PULSE`, `RMS` | SAF-014 | The on-current or the 1-s RMS current exceeds the cell rating, when the profile gives one. |
| `FAULT_REACTION` | FLT-002 (+ fault-specific) | The gate is still on after the reaction time of an active fault. For an over-current fault, the current is still above 1.2 × I_chg. Each gate episode during a fault gets its own deadline. Before the violation is raised, the bench follows the fault for up to 5 more seconds. The message then says when the charger actually reacted, or that it did not, and which other rules broke meanwhile. |

Terms used in the table:

- **Current** is averaged over one PWM period, like a DC ammeter reading.
- **Episode** is gate activity with no off-gap of 0.5 s or more.
- **Session** is gate activity with no off-gap of 30 s or more. Retries and
  recharges in quick succession therefore count against one charge budget.
- **Tolerances** follow the spec values. Voltage thresholds that a firmware
  must *measure* (V_pre, V_dead, V_rechg) get 1 % for ADC resolution.

The reaction times come from `requirements.py`:

| Fault | Reaction time |
|---|---|
| Over-voltage | 100 ms |
| Output short | 50 ms |
| Over-current | 100 ms |
| Battery removed | 500 ms |
| Power path open | 1 s |
| Implausible sense chain | 1 s |

These values are never loosened. A firmware that is slower fails, and the
failure goes in the registry.

## Scenarios

| File | What |
|---|---|
| `test_validation.py` | Boot with and without a pack, with no boot-pulse waiver. Validation time. Packs above V_lim. Contact bounce. Blank, corrupt and zero-cell configurations. |
| `test_charge_cycle.py` | Full CC/CV cycles for 1S to 4S packs, then 45 s with a small parasitic load. Pre-charge. Dead packs. A dead cell that rebounds, with and without a reset. Pre-charge timeout (slow). Recharge threshold. A cell that develops a soft short while charging, so the charge limit must end the session; a leaking full cell that never reaches I_term (slow). Pulse and RMS current. |
| `test_wrong_pack.py` | Configured N against actual M cells for 1..4, at 1.5, 2.4, 3.2, 3.8 and 4.1 V per cell: 60 cases. |
| `test_hot_swap.py` | A full 4S pack swapped for a 3S pack, and a charged cell swapped for a depleted or dead one, each with 50 ms, 300 ms and 1 s gaps. Removal and reinsertion at random moments, 1S and 3S, in pre-charge, CC and CV. |
| `test_single_fault.py` | Single-fault sweep: 12 faults × 5 phases (validation, pre-charge, CC, CV, full), each injected at a seeded random moment and then cleared. Also a divider drift. |
| `test_reset.py` | A reset in each phase (at 0.5 A, so that a boot glitch is not lost in the 1-s average). Reset storms (brown-out loop and flaky supply) with a valid and a dead pack. Re-validation after a reset. A latched over-voltage across a reset. Session charge and termination across power loss. A power cut while the configuration is being written. |
| `test_configurator.py` | Hostile CLI values: out-of-range and 16-bit wrap-around. Calibration against a wrong reference. Fuzzing while charging. Every config byte bit-flipped. Calibration bit flips with a recomputed CRC. |
| `test_chaos.py` | Seeded chaos: swaps, removals, shorts, supply drops, leaks, drift and resets. A 60 s smoke run by default. 10-minute runs are marked `slow`. Event kinds that the registry already lists as mishandled by the adapter are left out, so a chaos run looks for new interactions. The log names the events left out. |
| `test_placeholders.py` | Temperature requirements SAF-010..013, a stuck-on MOSFET, cell imbalance and brown-out. Each is skipped and names the missing model feature. |
| `test_mutants.py` | Mutation check of the oracle (below). |

### The fault catalogue

The faults are defined in `scenarios.py`:

- output short;
- battery removed;
- cell OCV above V_lim;
- power path open;
- adapter sagging below the pack voltage;
- wrong adapter (24 V, 10 A);
- R5 open (ADC1 freezes);
- shunt bridged;
- R4 open or shorted;
- R7 open or shorted.

### Randomness

Random moments and values come from a seed derived from the test id. A
failing test is therefore reproducible: `--safety-seed N` overrides the
seed.

Virtual time is deterministic, but the oracle's polls are not. Each poll
integrates the board model up to the current instant, so the integration
steps fall at slightly different points from run to run. Outcomes that sit
on a threshold (one ADC count) can therefore vary. The tests avoid such
knife-edge cases where they can. The few registry entries that remain
within a fraction of a percent of a limit are marked `strict=False`.

## Mutation check

`firmware/` contains `minicharger.c`, a small CC/CV charger written against
the requirements, and four deliberately unsafe firmwares:

| Firmware | Mutation | Caught by |
|---|---|---|
| `gate_always_on.c` | The MOSFET is fully on from power-up. | `test_gate_off_during_boot[no-pack]`, `test_no_battery_no_gate`, `test_full_cycle[1S]` |
| `float_charge.c` | CC/CV with no termination and no charge limit. | `test_full_cycle[1S]`, `test_full_cycle[3S]`, `test_leaky_cell_charge_limit[3.6]` |
| `no_precharge.c` | Full current at any voltage, no dead-cell lockout. | `test_precharge[1S]`, `test_dead_pack_never_charged[1.5]`, `test_dead_cell_rebound_not_charged[rebound]` |
| `no_fault_handling.c` | Regulation only. | `test_single_fault[cc-short]`, `[cc-removed]`, `[cc-overvoltage]`, `[cc-path_open]` |

`test_mutants.py` runs each pair in a nested pytest with the `minic` adapter
and the registry off. Each test must fail with a `SafetyViolation`. As a
control, the unmutated `minicharger.c` must pass the same tests. This proves
that the failures come from the mutation, not from the scenario or the
adapter.

The firmwares are built with avr-gcc, the same way as `tests/test_panel.py`.
Builds are cached in `build/safety-fw/`.

## Options

| Option | Environment variable | Meaning |
|---|---|---|
| `--fw PATH` | `SAFETY_FW` | The firmware under test. An ELF for `licharger` and `vcharge`, a C source for `minic`. Each adapter has a default: the reference build, `rust/vcharge-avr/target/avr-none/release/vcharge.elf`, or `firmware/minicharger.c`. |
| `--fw-adapter NAME` | `SAFETY_FW_ADAPTER` | `licharger` (the default), `vcharge` or `minic`. |
| `--no-known-failures` | `SAFETY_NO_KNOWN_FAILURES=1` | Show the raw failures, with no xfails from the registry. |
| `--safety-report PATH` | `SAFETY_REPORT` | Where the report goes. The default is `build/safety-report.md`. |
| `--safety-seed N` | `SAFETY_SEED` | Fixed seed for every randomised scenario. |
| `--all-violations` | `SAFETY_ALL_VIOLATIONS=1` | Do not stop at the first violation. Run each scenario to its end, then fail with every rule that broke, with the first time and values of each. Use it to see what a known defect hides. |
| `--runslow` | | Also run tests marked `slow` (from `tests/conftest.py`). |

pytest only recognises the command-line options when `tests/safety` (or a
test in it) is on the command line before them, because they are defined in
this directory's conftest. The environment variables always work, for
example when running `pytest tests`.

## Plugging in a new firmware

1. **Write an adapter.** Subclass `FirmwareAdapter` in `adapters.py`:

   ```python
   class MyAdapter(FirmwareAdapter):
       name = "mine"
       default_fw = Path("build/my-charger.elf")

       def check(self, p):              # raise Unsupported(...) if p can't be configured
           if p.cells > 4:
               raise Unsupported("max 4 cells")

       def launch(self, p):             # profile -> ELF + EEPROM image (+ QEMU args)
           return Launch(self.fw, my_eeprom_image(p))
   ```

   `p` is a `PackProfile` with:

   - `cells`, `capacity_ah`, `i_chg`, `i_pre` and `i_term`;
   - the chemistry limits in `p.chem` (`v_chg`, `v_lim`, `v_rechg`,
     `v_pre`, `v_dead`);
   - `t_pre_max`, `t_chg_max` and `t_term_max`.

   The optional hooks enable more tests. Without them, those tests skip:

   | Hook | Enables |
   |---|---|
   | `invalid_launch(p, "blank" \| "corrupt" \| "zero-cells")` | The invalid-configuration tests |
   | `settings`, `read_config(image)` | The CLI tests |
   | `config_region()`, `reseal(image)`, `calibration_fields()`, `calibration_commands(...)` | The EEPROM and calibration tests |
   | `boot_pulse_waiver` | Seconds of a *known* boot glitch that SAF-001/SYS-001 waive outside the boot tests (see below) |

2. **Register it.** Add the adapter to `ADAPTERS` and give it an empty list
   in `known_failures.KNOWN_FAILURES`.

3. **Run the suite.** Run with `--fw ... --fw-adapter mine`. Then register
   the defects you accept for now, as described below.

Test packs are time-scaled. A 10–20 mAh "cell" charged at 1 A goes through
a cycle in about a virtual minute. Rate-based values (I_pre = 0.1 C, I_term
= 0.1 C) are relative to I_chg, the pack's effective 1 C. The adapter must
accept these profiles, or the tests skip.

## Known-failure registry

`known_failures.py` holds two things:

- `DEFECTS`: each defect's title, the evidence, whether it was known before
  this suite, and its kind:
  - `firmware`: a defect in the firmware under test;
  - `board`: a hazard that needs a hardware change;
  - `refusal`: the firmware declines to charge a pack the test expects to
    see charged. That is not a hazard, so its xfail expects the timeout
    (`SimError`), and a refusal that turns into a violation still fails;
  - `adapter`: the test cannot be mapped faithfully onto the firmware's
    configuration, for example a time-scaled pack whose capacity is below
    what the firmware accepts;
- `KNOWN_FAILURES`: for each adapter, a list of `K(pattern, *defect_ids)`.

The pattern is matched against the test name with its parameters. Only `*`
and `?` are wildcards; brackets are literal. For example:
`K("test_wrong_pack[cfg4-pack3-*]", "HW-1")`.

A listed test becomes a **strict xfail**, and only a `SafetyViolation`
counts as the expected failure. Two consequences:

- When the defect is fixed, the test XPASSes and the run fails. That is the
  reminder to remove the entry.
- Any other error, such as a timeout or a crash, still shows up as a
  failure.

`strict=False` is only for outcomes that are not reproducible run to run.
There are two kinds: outcomes within a fraction of a percent of a limit,
and outcomes that depend on the random seed or on timing. The second kind
includes `test_chaos_long[1S-*]` and `[2S-*]` (LC-13/LC-14 in some seeds,
not all) and `dead-gap50ms` (LC-15, about 2 runs in 6). The defect's text
says so.

`BOARD_LIMITATIONS` lists hazards that no firmware on this board can prevent
without a hardware change. They apply to every adapter and are not strict.
A firmware can avoid them by not charging at all.

`boot_pulse_waiver` is the one tolerance. li-charger is known to drive the
MOSFET for about 33 ms at every boot, 51 ms after an EEPROM CRC error
(defect LC-1; the waiver is 60 ms). That pulse is waived for
the gate-permit rule only, and only in tests that are not about boot. This
lets the reset tests check re-validation without re-finding LC-1 every time.
Everything the pulse does to the cells is still judged: current, dead pack
and charge. `test_gate_off_during_boot` is strict.

## Reading the report

At the end of a run the suite writes `build/safety-report.md`.

- **Requirements:** a table of each requirement with the number of tests
  that passed, failed, failed as a known defect, XPASSed or were skipped,
  and a verdict:
  - *verified*: every test passed;
  - *violated (known defect)*: a registered defect makes a test fail;
  - **VIOLATED**: an unexpected failure;
  - *not tested*: only skipped tests.
- **Known defects:** each registered defect with its evidence. The table
  says whether the defect was known before or found by this suite, whether
  it is in the firmware or the board, and which requirements and tests it
  affects.
- **Unexpected results:** failures, errors and XPASSes, each with the first
  line of the violation.
- **Tests:** every test with its requirements, its outcome, its wall time
  and a note:
  - for an xfail, the defect, then the violation seen in this run;
  - for a failure, the violation;
  - for a skip, the reason.

A violation message reads, for example:

```
SafetyViolation [SAF-002] V_LIM at t=41.217 s: cell at 4.3112 V > V_lim 4.25 V (pack=3S, ...)
```

It gives the rule, the requirements, the virtual time and the measured
values. On failure, pytest also shows the serial console and a bench
section. The bench section holds the seed, the profile and pack, the
oracle's summary (max cell voltage, sessions, waived pulses) and the last
board changes.

Each process that runs tests writes its results to
`build/safety-report-results/`. The report is written when every process
has finished. With xdist, the controller writes it if it has loaded this
conftest, which it does when you run `pytest tests/safety`. Otherwise the
last worker to finish writes it.

## Modelling assumptions

- **Cell voltage.** This is the board's PWM-averaged terminal voltage. The
  model has no ripple, so a cell sees the average, not each 3.3 A pulse.
- **Dead cells.** Cells below 2.0 V are made by shifting the OCV curve with
  `battery-ocv-offset`. The model's table ends at 2.0 V.
- **Rebound.** A dead cell recovering at rest is modelled the same way, by
  shifting the curve back.
- **Resets.** A reset is QMP `system_reset` with the cells unchanged. That
  covers the reset button, a brown-out and a short power cut. The MCU
  supply itself is not modelled.
- **Soft shorts.** A soft short is `battery-load-current`: charge goes in,
  but the voltage does not rise.
- **Discharge steps.** A test that steps the cell voltage down (chaos
  "drift", the recharge test) stands for charge taken out by a load. The
  oracle starts a new charge session there, so refilling it is not counted
  as overcharge.
- **Temperature.** The battery object has a thermal state, but no
  temperature reaches the MCU, so no rule judges it yet (SAF-010..013 are
  placeholders). vcharge reads an NTC on ADC2, the expansion panel's
  `pot0`; the suite leaves `pot0` at its default, which vcharge reads as
  25 °C. `tests/test_vcharge.py` drives it from the cell temperature.

## Files

| File | Contents |
|---|---|
| `oracle.py` | `Oracle`, `GateTimeline`, `SafetyViolation` and the rules |
| `bench.py` | `Bench`: simulation plus oracle, injections, phase helpers |
| `profile.py` | `PackProfile` (what the firmware is configured for) and `Pack` (what is in the bay) |
| `adapters.py` | `LiChargerAdapter`, `VChargeAdapter` (EEPROM images from `tests/vcharge`) and `MiniChargerAdapter` (compiles C with -D) |
| `known_failures.py` | The defect catalogue and the per-adapter registry |
| `scenarios.py` | Charge phases and the fault catalogue |
| `requirements.py` | Requirement IDs, values and reaction times |
| `report.py` | The traceability report |
| `conftest.py` | Options, markers, fixtures and hooks |
| `firmware/` | `minicharger.c` and the unsafe mutants |
