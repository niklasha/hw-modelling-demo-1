"""Single-fault sweep: every fault of the catalogue, injected at a random
moment of every charge phase (FLT-002, SAF-016, FLT-005).

After the fault the oracle checks the reaction time (gate off, or current
back under 1.2 x I_chg for an over-current) and that nothing unsafe happens
to the cells.  Clearable faults are then cleared: latched faults must keep
the charger off, others must not let it restart without re-validation.
"""

import pytest

from . import requirements as R
from .scenarios import FAULTS, PHASES, clear_fault, inject_fault, \
    phase_profile, phase_pack, reach_phase

FAULT_REQS = {
    "short": ("FLT-002",),
    "removed": ("FLT-002", "SAF-001"),
    "overvoltage": ("FLT-002", "SAF-002", "FLT-003"),
    "path_open": ("FLT-002",),
    "supply_sag": ("FLT-002",),
    "wrong_adapter": ("FLT-002", "SAF-003"),
    "a1_open": ("FLT-002", "SAF-016", "FLT-005", "SAF-003"),
    "shunt_short": ("FLT-002", "SAF-016", "FLT-005", "SAF-003"),
    "div_top_open": ("FLT-002", "SAF-016", "FLT-005", "FLT-007"),
    "div_top_short": ("FLT-002", "SAF-016", "FLT-005"),
    "div_bottom_open": ("FLT-002", "SAF-016", "FLT-005"),
    "div_bottom_short": ("FLT-002", "SAF-016", "FLT-005", "FLT-007"),
}


def _params():
    for phase in PHASES:
        for fault in FAULTS:
            marks = [pytest.mark.req(*FAULT_REQS[fault])]
            yield pytest.param(phase, fault, id=f"{phase}-{fault}",
                               marks=marks)


@pytest.mark.parametrize("phase,fault", _params())
def test_single_fault(bench, phase, fault):
    profile = phase_profile(phase)
    b = bench(profile, phase_pack(phase, profile))
    reach_phase(b, phase)
    kind = FAULTS[fault].kind
    inject_fault(b, fault)
    # validation: the firmware may start charging into the fault later
    b.run(12.0 if phase == "validate" else max(R.REACTION[kind] + 1.0, 3.0))
    clear_fault(b, fault)
    b.run(4.0)


@pytest.mark.req("SAF-002", "SAF-016")
def test_divider_drift_overcharges(bench):
    """R4 drifts +6 % (180k -> 191k): the firmware reads the pack 5.7 %
    low and, trusting a single voltage measurement, charges past V_lim.
    No firmware on this board can see a plausible drift; it needs a
    redundant measurement or a hardware over-voltage cut-off."""
    profile = phase_profile("cv")
    b = bench(profile, phase_pack("cv", profile))
    b.wait_charging(i_min=0.05, timeout=20)
    b.inject(divider_top=180e3 * 1.06)
    b.run(60)
