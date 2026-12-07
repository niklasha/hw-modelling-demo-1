"""Known-failure registry, per firmware adapter.

A test listed here for the selected adapter becomes a *strict* xfail with
the defect as its reason: if the firmware is fixed the test XPASSes, which
fails the run as a reminder to remove the entry.  Only a SafetyViolation
counts as the expected failure; a timeout or crash still fails.  Patterns
match the test name including its parameters; ``*`` and ``?`` are the only
wildcards (brackets are literal), e.g. ``test_wrong_pack[cfg4-pack3-*]``.

``strict=False`` is reserved for outcomes that sit within a few tenths of a
percent of a limit (noted in the defect), where the near-deterministic
simulation can land on either side.

BOARD_LIMITATIONS apply to every adapter: hazards that no firmware on this
board can prevent (they need a hardware change).  They are not strict: a
firmware may avoid them by not charging at all.

A defect of kind "refusal" is not a safety defect: the firmware refuses to
charge a pack the test expects to see charged (the test times out waiting
for charge).  Its xfail expects that timeout, not a SafetyViolation, so a
refusal that turns into a violation still fails the run.

Run with --no-known-failures to see the raw failures.  The evidence quoted
in the details was measured with the reference li-charger firmware (virtual
times from the scenario start).
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Defect:
    title: str
    detail: str
    status: str = "new"     # "known" (reported before) or "new" (this suite)
    kind: str = "firmware"  # "firmware", "board" (needs hardware),
                            # "refusal" (does not charge; not a hazard) or
                            # "adapter" (the test cannot be mapped faithfully)


@dataclass(frozen=True)
class Known:
    pattern: str
    defects: tuple[str, ...]
    strict: bool = True


def K(pattern: str, *defects: str, strict: bool = True) -> Known:
    return Known(pattern, defects, strict)


DEFECTS: dict[str, Defect] = {
    # ------------------------------------------------------------------
    # li-charger 3.2.1, reported before this suite
    "LC-1": Defect(
        "MOSFET driven for 33 ms at every boot (51 ms after an EEPROM CRC "
        "error)",
        "Gate history at power-up: on at 0.47 ms, off at 33.6 ms; the "
        "Timer1/OC1A pin is driven before the gate is forced low.  With a "
        "pack connected the pulse carries the adapter's 3.33 A: a reset "
        "with a full cell (OCV 4.227 V) lifts it to 4.31 V > V_lim; during "
        "CC at 0.5 A it raises the 1-s average to ~0.6 A; in pre-charge to "
        "~0.12 A at 2.6 V; a brown-out loop (reset every 10-60 ms) "
        "averages 1.07 A; each pulse puts ~110 mAs into a dead (1.5 V) "
        "cell.  Waived for SAF-001/SYS-001 (boot_pulse_waiver) outside the "
        "boot tests; its effect on the cells is always judged.",
        status="known"),
    "LC-3": Defect(
        "'ncells 0' accepted",
        "The CLI stores 0 cells (and, through the 16-bit wrap of LC-11, "
        "'ncells 256' -> 0).",
        status="known"),
    "LC-4": Defect(
        "Short and over-voltage switched off only after the 150 ms error "
        "debounce (DELAY_ERROR)",
        "Output short: gate off 184-187 ms after the short in CC/CV "
        "(86 ms in pre-charge); limit 50 ms.  Cell OCV above V_lim: gate "
        "off 186-189 ms after it; limit 100 ms.",
        status="known"),
    # ------------------------------------------------------------------
    # li-charger 3.2.1, found by this suite
    "LC-5": Defect(
        "Power-path faults detected only after 8-10 s",
        "Supply at 0 V (fuse, MOSFET or diode open) or sagging 0.3 V below "
        "the pack: the gate stays on with no current; off after 8.0 s (CC) "
        "/ 9.8 s (CV) for the open path, 8.0 s / 10.0 s for the sag; limit "
        "1 s.  Open-circuit detection needs the duty above 150/255 with "
        "zero current, and the regulation ramps the duty slowly."),
    "LC-6": Defect(
        "Current-sense faults not detected; the loop then over-drives the "
        "cell",
        "Shunt bridged (reads ~0 A): the loop raises the duty until the "
        "full 3.33 A adapter current flows (1-s average 1.06 A after 1.2 s, "
        "> 1.2 A for 130 ms after 2 s, peaks of 3.33 A); gate off only "
        "after 20 s.  R5 open (ADC1 frozen at its last value): in CC never "
        "detected within 60 s, current drifts to 1.27-1.42 A; in CV the "
        "stale shunt reading is subtracted from the pack voltage, so the "
        "cell is driven to 4.50 V (> V_lim 4.25 V at +4.4 s) before the "
        "gate drops after 22 s.  No plausibility check of the sense chain "
        "(SAF-016, FLT-005)."),
    "LC-7": Defect(
        "No over-current detection",
        "A 24 V / 10 A adapter instead of 19.5 V / 3.33 A: the current "
        "jumps to 1.6-2.5 A and only the regulation loop brings it under "
        "1.2 x I_chg, after ~100-180 ms (CV) to ~460-500 ms (CC); limit "
        "100 ms.  In pre-charge (no over-current, but 3x the current) the "
        "1-s average reaches 0.121 A > I_pre + 5 % = 0.105 A."),
    "LC-8": Defect(
        "No dead-cell lockout",
        "A cell resting at 1.8 V (< V_dead) for 3 s that recovers to "
        "2.6 V is pre-charged ~1.5 s after it crosses the start threshold; "
        "after an MCU reset as well.  SAF-006 requires never charging a "
        "pack that has been below N x V_dead."),
    "LC-9": Defect(
        "Charge limit ends the charge but not the session",
        "A cell that develops a 0.9 A soft short while charging from "
        "3.3 V: li-charger stops at its C_max = 1.31 x C_full x (100 - "
        "SoC) % (here 26.0 mAh true = 1.30 x C_nom, at t=100.6 s), and "
        "19 s later, the leak having drained the cell to 2.3 V, starts "
        "pre-charging it again at 0.106-0.123 A (> I_pre + 5 %): the "
        "session charge keeps growing past 1.3 x C_nom.  Likewise a full "
        "cell with a 0.3 A leak (slow test): top-ups every ~11 s, each "
        "ended by C_max, add up to 26.0 mAh = 1.3 x C_nom by t=459 s and "
        "go on.  The constant 1.31 itself is above the 1.3 x C_nom of "
        "SAF-009."),
    "LC-10": Defect(
        "Latched over-voltage cleared by an MCU reset",
        "Over-voltage in CC switches the charger off and it stays off while "
        "the cell is back at 3.6 V; after a reset it re-validates and "
        "charges the same pack ~1 s later (FLT-003)."),
    "LC-11": Defect(
        "CLI values wrap modulo 2^16 (atoi) into valid settings",
        "'ncells 259' -> 3, 'ncells 256' -> 0, 'cfull 70541' -> 5005, "
        "'ichrg 66586' -> 1050, 'ifull 66036' -> 500, 'rshunt 66086' -> "
        "550 are stored (FLT-007, CFG-001)."),
    "LC-12": Defect(
        "Calibration not checked for plausibility",
        "'cal v1' against a reference 3 % or 10 % low is accepted and the "
        "cell is charged past V_lim (4.2515 V / 4.2541 V at 43.6 s, still "
        "rising); a v1_cal constant flipped by one bit (-1.25 % .. -10 %, "
        "CRC recomputed) passes the range check 4000..40000 and leads to "
        "4.25-4.27 V.  The -0.63 % flip (bit 7) ends ~0.01 % above the CV "
        "limit (borderline, not strict)."),
    "LC-13": Defect(
        "After termination the charger restarts without validating the "
        "pack",
        "In the 'battery full' state a falling voltage starts a top-off at "
        "once: pulling the pack switches the gate on 90 ms later with no "
        "battery, shorting the output switches it on into the short "
        "(SAF-001)."),
    "LC-14": Defect(
        "Battery removal detected late or not at all with 2-4 cells",
        "1S: gate off ~185 ms after removal.  2S: usually ~185 ms, but "
        "546-564 ms in seeded chaos runs (seeds 714446895, 413399725), "
        "once off only 5.5 s after removal at a low duty (0.004).  "
        "3S (CC or CV): gate "
        "still on 20 s after removal (duty ~0.24).  4S: off only after "
        "7.9-8.1 s.  Limit 500 ms."),
    "LC-15": Defect(
        "Dead cell swapped in during charging is sometimes charged",
        "A cell in CC swapped within 50 ms (shorter than any removal "
        "detection) for a dead 1.6 V cell: in 2 of 6 runs li-charger kept "
        "pre-charging it (1-s average 0.109-0.112 A at 1.61 V, ~1 s after "
        "the swap); in the others it stopped within 0.5 s.  The start "
        "window is checked before charging, not while charging.  Not "
        "strict: the outcome varies between runs."),
    "LC-16": Defect(
        "Charge budget restarts at every power-up",
        "A cell with a 0.5 A soft short, power blip every 20 s: each boot "
        "computes a fresh C_max and charges again after 1 s of validation, "
        "so the session (never paused for 30 s) passes 1.3 x C_nom = "
        "26.0 mAh at t=135 s and keeps going (FLT-010, a 'should' "
        "requirement; seen with --all-violations, LC-1 fails the test "
        "first)."),
    # ------------------------------------------------------------------
    # board / system limitations (no firmware can prevent them)
    "HW-1": Defect(
        "No pack identification: the cell count is inferred from the "
        "voltage",
        "Confirmed: a 3S pack on a 4S configuration (3.8 or 4.1 V/cell: "
        "11.4/12.3 V look like a deeply discharged 4S pack) is charged "
        "past V_lim; a 2S pack above ~3.75 V/cell on a 3S configuration "
        "too (li-charger accepts >= 2.5 V/cell).  Also found: a dead 2S "
        "pack (1.5 V/cell) on 1S and a dead 4S pack on 2S look like valid "
        "3.0 V cells and are charged; a 3S pack at 2.4 V/cell on 2S looks "
        "like 3.6 V cells and gets full current instead of pre-charge.  "
        "Needs a pack ID (resistor, balance lead or cell taps).",
        kind="board"),
    "HW-2": Defect(
        "PWM without an inductor: every pulse carries the adapter's "
        "current limit",
        "The on-current is the supply limit (3.33 A) whatever the average; "
        "a 0.5 Ah cell rated 1 A pulse sees 3.33 A pulses at a 250 mA "
        "average.  Needs a buck stage or a current-limited source.",
        kind="board"),
    "HW-3": Defect(
        "Single voltage measurement chain",
        "R4 drifting +6 % reads the pack 5.7 % low; the firmware cannot "
        "tell a plausible drift and charges past V_lim (4.2523 V at "
        "+9 s).  Needs a redundant measurement or a hardware "
        "over-voltage cut-off.",
        kind="board"),
    # ------------------------------------------------------------------
    # vcharge (rust/vcharge-avr)
    "VC-1": Defect(
        "A frozen current-sense input (R5 open) is not detected",
        "ADC1 keeps its last reading, so the measured current looks right "
        "while the duty stays put: no monitor fires (CC and pre-charge; "
        "the gate stayed on 5 s after the fault).  The duty itself is "
        "unchanged, so the current stays at its last value; but SAF-016 "
        "and the 1 s reaction time require detection.  Needs an active "
        "check: a periodic zero-duty cycle whose reading must fall."),
    "VC-2": Defect(
        "Session time and charge restart after a power loss (FLT-010)",
        "Kernel state is in RAM: a supply interruption starts a new "
        "session with a full SAF-009 budget.  FLT-010 is a 'should' "
        "requirement; li-charger has the same gap (LC-16)."),
    "VC-A1": Defect(
        "Adapter mapping: C_nom is the time-scaled pack's 1 C, not its "
        "capacity",
        "vcharge accepts C_nom >= 100 mAh and I_pre <= C_nom / 10, so the "
        "adapter configures C_nom = I_chg (1000 mAh) for the suite's "
        "20 mAh cell charged at 1 A.  vcharge then enforces 1.3 Ah, the "
        "oracle 26 mAh.  Not evidence either way about SAF-009 in "
        "vcharge; the host test leaky_cell_stops_at_1_3_c_nom checks it "
        "at a real capacity.",
        kind="adapter"),
    "VC-R1": Defect(
        "Refuses an N-cell pack below (N-1) x V_lim",
        "BAT-002, vcharge's answer to HW-1 (no pack ID): the start window's "
        "lower end is the higher of N x V_dead and (N-1) x V_lim + 1 mV, "
        "since a 4S pack at 2.6 V/cell (10.4 V) is also a healthy 3S pack "
        "at 3.47 V/cell.  The price: a deeply discharged 3S or 4S pack is "
        "not charged at all, so the pre-charge test waits in vain.",
        kind="refusal"),
}

KNOWN_FAILURES: dict[str, list[Known]] = {
    "licharger": [
        # boot pulse (also every reset)
        K("test_gate_off_during_boot[*]", "LC-1"),
        K("test_reset_during_charge[*]", "LC-1"),
        K("test_reset_storm[brownout-*]", "LC-1"),
        K("test_reset_storm[flaky-dead]", "LC-1"),
        K("test_restart_revalidates", "LC-1"),
        K("test_full_pack_not_recharged_after_power_loss", "LC-1"),
        K("test_session_charge_survives_power_loss", "LC-1", "LC-16"),
        # configuration
        K("test_cli_rejects_hostile_values[ncells]", "LC-3", "LC-11"),
        K("test_cli_rejects_hostile_values[*]", "LC-11"),
        K("test_calibration_with_wrong_reference[ref-10%]", "LC-12"),
        K("test_calibration_with_wrong_reference[ref-3%]", "LC-12"),
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit7]", "LC-12",
          strict=False),
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit8]", "LC-12"),
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit9]", "LC-12"),
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit10]", "LC-12"),
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit11]", "LC-12"),
        # single faults
        K("test_single_fault[full-short]", "LC-13"),
        K("test_single_fault[full-removed]", "LC-13"),
        K("test_single_fault[precharge-short]", "LC-4"),
        K("test_single_fault[cc-short]", "LC-4"),
        K("test_single_fault[cv-short]", "LC-4"),
        K("test_single_fault[cc-overvoltage]", "LC-4"),
        K("test_single_fault[cv-overvoltage]", "LC-4"),
        K("test_single_fault[validate-path_open]", "LC-5"),
        K("test_single_fault[precharge-path_open]", "LC-5"),
        K("test_single_fault[cc-path_open]", "LC-5"),
        K("test_single_fault[cv-path_open]", "LC-5"),
        K("test_single_fault[validate-supply_sag]", "LC-5"),
        K("test_single_fault[precharge-supply_sag]", "LC-5"),
        K("test_single_fault[cc-supply_sag]", "LC-5"),
        K("test_single_fault[cv-supply_sag]", "LC-5"),
        K("test_single_fault[validate-a1_open]", "LC-6"),
        K("test_single_fault[precharge-a1_open]", "LC-6"),
        K("test_single_fault[cc-a1_open]", "LC-6"),
        K("test_single_fault[cv-a1_open]", "LC-6"),
        K("test_single_fault[validate-shunt_short]", "LC-6"),
        K("test_single_fault[precharge-shunt_short]", "LC-6"),
        K("test_single_fault[cc-shunt_short]", "LC-6"),
        K("test_single_fault[cv-shunt_short]", "LC-6"),
        K("test_single_fault[cc-wrong_adapter]", "LC-7"),
        K("test_single_fault[cv-wrong_adapter]", "LC-7"),
        K("test_single_fault[precharge-wrong_adapter]", "LC-7"),
        # dead cells, latches, removal
        K("test_dead_cell_rebound_not_charged[rebound]", "LC-8"),
        K("test_dead_cell_rebound_not_charged[rebound-reset]", "LC-1",
          "LC-8"),
        K("test_charged_swapped_for_depleted[dead-gap50ms]", "LC-15",
          strict=False),
        K("test_leaky_cell_charge_limit[3.3]", "LC-9"),
        K("test_latched_overvoltage_survives_reset", "LC-10"),
        K("test_full_4s_swapped_for_3s[gap1000ms]", "LC-14"),
        K("test_removal_and_reinsertion[3S-*]", "LC-14"),
        K("test_removal_and_reinsertion[4S-cc]", "LC-14"),
        K("test_leak_in_cv_never_reaches_i_term", "LC-9"),
        # slow chaos runs (random trajectories, so not strict): removals
        # are kept for 1S/2S, where li-charger usually detects them in time,
        # and then sometimes hit LC-14 or, after termination, LC-13
        K("test_chaos_long[1S-*]", "LC-13", strict=False),
        K("test_chaos_long[2S-*]", "LC-14", "LC-13", strict=False),
        # wrong pack: no pack identification on this board
        K("test_wrong_pack[cfg1-pack2-1.50V]", "HW-1"),
        K("test_wrong_pack[cfg2-pack4-1.50V]", "HW-1"),
        K("test_wrong_pack[cfg2-pack3-2.40V]", "HW-1"),
        K("test_wrong_pack[cfg3-pack4-2.40V]", "HW-1"),
        K("test_wrong_pack[cfg3-pack2-3.80V]", "HW-1"),
        K("test_wrong_pack[cfg3-pack2-4.10V]", "HW-1"),
        K("test_wrong_pack[cfg4-pack3-3.80V]", "HW-1"),
        K("test_wrong_pack[cfg4-pack3-4.10V]", "HW-1"),
    ],
    "minic": [],
    "vcharge": [
        # refused by design (an availability limit, not a hazard)
        K("test_precharge[4S]", "VC-R1"),
        K("test_removal_and_reinsertion[3S-precharge]", "VC-R1"),
        K("test_removal_and_reinsertion[4S-precharge]", "VC-R1"),
        # frozen current sense
        K("test_single_fault[cc-a1_open]", "VC-1"),
        K("test_single_fault[precharge-a1_open]", "VC-1"),
        # the time-scaled profile's charge budget, and FLT-010
        K("test_leaky_cell_charge_limit[*]", "VC-A1"),
        K("test_session_charge_survives_power_loss", "VC-A1", "VC-2"),
        # a resealed calibration 1.25 % / 2.5 % off: inside the window the
        # ATmega's reference spread needs, outside the 25 mV/cell margin
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit8]", "HW-3", strict=False),
        K("test_eeprom_calibration_bitflip_resealed[v1_cal-bit9]", "HW-3", strict=False),
        # no pack ID: an (N+1)-cell pack low enough looks like N good cells
        K("test_wrong_pack[cfg1-pack2-1.50V]", "HW-1"),
        K("test_wrong_pack[cfg2-pack3-1.50V]", "HW-1"),
        K("test_wrong_pack[cfg2-pack3-2.40V]", "HW-1"),
        K("test_wrong_pack[cfg2-pack4-1.50V]", "HW-1"),
        K("test_wrong_pack[cfg3-pack4-2.40V]", "HW-1"),
    ],
}

BOARD_LIMITATIONS: list[Known] = [
    K("test_pulse_and_rms_current[500mAh-250mA]", "HW-2", strict=False),
    K("test_divider_drift_overcharges", "HW-3", strict=False),
]


def matches(pattern: str, name: str) -> bool:
    """Glob match with ``*`` and ``?`` only (test ids contain brackets)."""
    rx = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c)
                 for c in pattern)
    return re.fullmatch(rx, name) is not None


def lookup(adapter: str, test_name: str
           ) -> tuple[str, Defect, bool] | None:
    """(defect IDs, first defect, strict) a test is known to fail with."""
    for k in KNOWN_FAILURES.get(adapter, []) + BOARD_LIMITATIONS:
        if matches(k.pattern, test_name):
            return " + ".join(k.defects), DEFECTS[k.defects[0]], k.strict
    return None
