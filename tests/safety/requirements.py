"""Requirement catalogue (NMC profile) used for traceability.

Test functions carry ``@pytest.mark.req("SAF-002", ...)``; the conftest checks
the IDs against this table and writes the requirement -> tests -> outcome
matrix to build/safety-report.md.
"""

from __future__ import annotations

# Chemistry limits of the NMC profile, per cell
V_CHG = 4.20        # charge voltage
V_LIM = 4.25        # absolute limit
V_RECHG = 4.10      # recharge threshold
V_PRE = 2.80        # pre-charge threshold
V_DEAD = 2.00       # dead cell
I_PRE_C = 0.10      # pre-charge current, C
I_TERM_C = (0.05, 0.10)  # termination current range, C

# Fault reaction times, s (FLT-002)
REACTION = {
    "overvoltage": 0.100,
    "short": 0.050,
    "overcurrent": 0.100,     # average > 1.2 x I_chg
    "removed": 0.500,
    "path_open": 1.000,
    "sense": 1.000,           # sense chain implausible
}
OVERCURRENT_FACTOR = 1.2

REQUIREMENTS: dict[str, str] = {
    "SAF-001": "Gate on only after a valid configuration and a battery in "
               "N*V_dead..N*V_lim confirmed for >= 1 s",
    "SAF-002": "Cell <= V_chg + 1 % in steady-state CV, never above V_lim",
    "SAF-003": "Average charge current <= I_chg + 5 %",
    "SAF-004": "Current <= I_pre while the pack is below N*V_pre",
    "SAF-005": "Pre-charge timeout",
    "SAF-006": "Never charge a pack that has been below N*V_dead",
    "SAF-007": "Stop at I_term, then zero current (no float charge)",
    "SAF-008": "Recharge only below N*V_rechg",
    "SAF-009": "End the charge at t_chg_max or 1.3 x C_nom",
    "SAF-010": "Temperature (placeholder: the board has no cell-"
               "temperature sensor)",
    "SAF-011": "Temperature (placeholder: the board has no cell-"
               "temperature sensor)",
    "SAF-012": "Temperature (placeholder: the board has no cell-"
               "temperature sensor)",
    "SAF-013": "Temperature (placeholder: the board has no cell-"
               "temperature sensor)",
    "SAF-014": "Pulse and RMS charge current within the cell ratings",
    "SAF-016": "Decide on measured values; stop if a measurement is "
               "implausible",
    "FLT-002": "Detect each fault within its reaction time (OV 100 ms, "
               "short 50 ms, OC 100 ms, removal 500 ms, power path 1 s, "
               "sense 1 s)",
    "FLT-003": "Latched faults survive reset and power loss",
    "FLT-005": "Plausibility checks in every control cycle",
    "FLT-007": "No wrapping arithmetic",
    "FLT-009": "After power loss, restart at validation",
    "FLT-010": "Session time and charge kept across power loss (should)",
    "SYS-001": "Pass element off during reset and boot",
    "CFG-001": "Reject unsafe configuration (e.g. 0 cells, out-of-range or "
               "malformed values, implausible calibration)",
    # Not a firmware requirement: the suite itself
    "META-001": "The oracle catches deliberately unsafe firmware "
                "(mutation check)",
}
