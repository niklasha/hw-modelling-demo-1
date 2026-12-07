# Requirements Specification: corrections

AI review of doc revision 40, 7 December 2026, not verified by a human. The
key evidence was spot-checked against the repository: `tests/safety/known_failures.py`,
`formal/`, `tests/conftest.py`, `tests/safety/requirements.py` and `README.md`.
The standards claims were checked against primary texts where they are public.

## Truth

1. **Gap analysis verdicts that the safety suite contradicts** (`tests/safety/known_failures.py`)
   - "FLT-009, BAT-005 … Meets": split this row.
     - FLT-009 **Partly**: "After a reset or power loss it returns to the 2 s validation, but only after the 33 ms boot pulse (LC-1)."
     - BAT-005 **Gap**: "Removal of a 3S pack goes undetected for over 20 s, of a 4S pack for about 8 s (LC-14). After termination a pulled pack gets the gate on 90 ms later (LC-13)."
   - SAF-002 **Partly**: add "A reset with a full cell lifts it to 4.31 V through the boot pulse (LC-1)."
   - SAF-004 **Partly**: "I_chrg / 10 is I_pre only while I_chrg ≤ 1 C; a 100 mAh cell gets 1 C of pre-charge (limit 0.1 C)."
   - FLT-004, FLT-005 **Gap**: "An open power path is detected only after 8–10 s (LC-5). Current-sense faults are not detected; with R5 open the cell reaches 4.50 V (LC-6). No check for current with the gate off, no bandgap or GND test."
   - SAF-006 **Gap**: LC-8 (no dead-cell lockout) and LC-15 (a dead cell swapped in is sometimes charged).
   - New row CFG-009 **Gap**: "`cal v1` against a reference 3 % low is accepted; the cell reaches 4.2515 V (LC-12)."
   - Add LC-11 to CFG-002, LC-9 to SAF-009, LC-4/LC-7/LC-14 values to FLT-002, LC-13 to SYS-001/SAF-001.
   - Wrong-pack row: "The safety suite confirms it (HW-1)." Add BAT-003 to its IDs.
2. **Gap analysis lead.** The table has 31 rows, not 30. After fix 1: "The reference firmware regulates CC/CV accurately in normal operation, but it is not class B software, and the safety suite found faults it reacts to late or not at all. Of the 33 checks below, 5 meet this specification, 8 partly and 20 not." The second paragraph should also name the safety suite and its counts (see `README.md:355`, and the 214/215 note in README.md here).
3. **Verification table.**
   - Safety integration suite: "Done. li-charger v3.2.1: 215 passed, 69 expected failures, 18 skipped. vcharge: 284 passed, 16 expected failures, 23 skipped."
   - Formal models: "`rust/vcharge-core/src/spec.rs` (Verus), `formal/` (Z3, exhaustive) | vcharge's safety kernel against 21 requirement predicates; measurement-chain margins; NTC table | Verus 140 verified, 0 errors; Z3 and exhaustive checks pass".
   - Regression suite: list the six li-charger files; `tests/test_*.py` now also matches the vcharge tests.
4. **Formal models subsection** describes work that does not exist (a Lean/Z3 model proved against the battery object's table). Replace with: "vcharge's kernel is proved in Verus against 21 requirement predicates (`spec.rs`; 140 verified, 0 errors). `formal/z3/measurement_chain.py` proves the cut-off keeps every cell below V_lim for N = 1 to 4. No proof uses the battery object's exported check table yet."
5. **"every result, including a randomised fault sweep, reproduces exactly from its seed"** is false: the bench polls in wall-clock time. Replace with: "Virtual time is deterministic, so the firmware and the model behave the same on every run. The safety suite's bench polls in wall-clock time, so a loaded host sees coarser samples and a few results vary between runs."
6. **"A test fails on any violation…"** is false: only `test_battery.py` reads the monitor, and some checks have hold times. Replace with: "Tests in `test_battery.py` read this report. The safety suite's own oracle reads resettable maxima at every poll, so an excursion between two polls is still seen. Checks with a hold time ignore shorter excursions."
7. **US regulations.** "the only federal mandate … is the DOE energy limit" contradicts the doc's own FCC row. Replace with: "In the US two federal rules apply: the DOE energy limit and FCC Part 15 Subpart B (normally an SDoC as a Class B digital device)."
8. **IEC 60335-2-29** Ed. 5.1 covers output up to 250 V ripple-free DC, not 120 V.
9. **RED link.** The 2022/30 link points to 2023/2444. Link 2022/30 to https://eur-lex.europa.eu/eli/reg_del/2022/30/oj/eng and put the existing URL on "2023/2444".
10. **OI-12 closure.** Append: "The monitor records violations now. A firmware that reads an NTC still needs the test to copy the cell temperature to `pot0`, as `test_vcharge.py` does." The suite still skips SAF-010 to SAF-013.
11. **Open issues intro.** "OI-01 sets the test programme, and OI-02 to OI-05 change the hardware; OI-02 also decides whether the firmware can stay class B."
12. **Clearing conditions.** FLT-003: "Each shall clear only under its clearing condition in the fault table; where that is 'Battery removed', the battery shall have been absent for at least 2 s." UI-005: "Only the clearing condition in the fault table, or service mode (SEC-011), ends a latched fault."
13. **PRF-006** allows 1.2 × C/I + 1 h, beyond t_chg_max (1.5 × C/I + t_pre_max). Make it "+ 0.5 h".
14. **Battery handling.** "inside li-charger's 4S start window of 10.0 to 16.8 V, and inside the SAF-001 window of 8.0 to 17.0 V". An LFP pack at 3.3 V per cell "looks like a nearly empty NMC pack" (not half-empty).
15. **Requirement IDs.** "Each safety-suite test carries the IDs of the requirements it verifies (23 so far)…".
16. **CRA scope.** "falls under the CRA when its intended or foreseeable use includes a data connection (Art 2(1)), for example a UART used for configuration". Chapter IV has applied since 11 Jun 2026.
17. **OI-13 / DOE.** Add: DOE withdrew the 2023 proposal and in May 2025 proposed rescinding the battery charger standards; 10 CFR 430.32(z) is still in force.
18. **Purpose.** "They come from the applicable standards, stakeholder needs and the li-charger hardware as emulated in QEMU…"; markets "EU, GB and US".
19. **Bandgap check.** Read against the internal 1.1 V reference, channel 14 always reads full scale, so this check finds mux faults but not reference drift. Read the bandgap against AVcc, or require a second reference.
20. **Smaller items.**
    - SAF-003/PRF-002: "averages within ±3 % (single samples ±6 %)".
    - SAF-007: "…apart from top-ups (SAF-008)".
    - Add t_rechg_min to the profile table.
    - UI-003: the flat three-per-second rule is WCAG SC 2.3.2 (AAA).
    - JEITA: a 2021 revision exists.
    - SEC-004 to SEC-006: cite li-charger README line 28 (custom STK500v1 bootloader, no image authentication).

## Writing and structure

21. "Nothing a configurator, user or attacker can do may take the charger outside the hard limits": "may" is defined as optional, so use "shall not be able to take".
22. Normative sentences without "shall", or with rationale inside them: CFG-003, SEC-004, DEV-006, SEC-011, PRF-008, SYS-006, BAT-002. Rewrite each as "shall" and move the rationale to a note.
23. Compound requirements to split: FLT-005 (4 statements), CFG-005 (4), FSW-003, CFG-011, SEC-003, SEC-008, SEC-011 (3 each).
24. Untestable wording:
    - SAF-014 "far below the adapter's current limit": give a ratio.
    - PRF-008 "keep indication current low".
    - FLT-005 "inside tolerance": give the tolerance.
25. Small edits:
    - In the FSW intro, drop the repeated edition sentence.
    - "Four groups" is followed by three bullets; name all four.
    - Map li-charger's names (I_chrg, I_full, C_full, T_max, C_max) once to the spec's names.
    - Merge "Also available, with the battery objects" into "Available now".
26. Tables: add a one-line lead before each table that directly follows another. Shorten the regulation table's "What it demands" cells.
27. The architecture widget says "BMS" where the text says "protection circuit"; use one term.
