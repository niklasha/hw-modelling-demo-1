"""Packs swapped, removed and reinserted while charging (SAF-001, -002,
-004, -006, FLT-002).

A swap pulls the pack, waits ``gap`` and inserts another one.  If the gap is
shorter than the removal reaction time (500 ms) the firmware is not
required to have noticed the removal; it must then still never hurt the
new pack (the oracle judges the new pack with its own cell count)."""

import pytest

from .profile import PackProfile, pack_for
from .scenarios import phase_pack, phase_profile, reach_phase

GAPS = (0.05, 0.3, 1.0)


@pytest.mark.req("SAF-002", "SAF-001", "FLT-002")
@pytest.mark.parametrize("gap", GAPS, ids=lambda g: f"gap{g * 1e3:.0f}ms")
def test_full_4s_swapped_for_3s(bench, gap):
    """A nearly full 4S pack in CV is swapped for a 3S pack at 3.8 V/cell
    (11.4 V: inside the 4S start window)."""
    profile = PackProfile(cells=4, capacity_ah=0.02)
    b = bench(profile, pack_for(profile, v_cell=4.12))
    reach_phase(b, "cv")
    b.swap(pack_for(profile, v_cell=3.8).replace(cells=3), gap=gap)
    b.run(6.0)
    if b.gate_on():
        b.wait_stopped(rest=3.0, timeout=90)


@pytest.mark.req("SAF-004", "SAF-006", "SAF-001", "FLT-002")
@pytest.mark.parametrize("gap", GAPS, ids=lambda g: f"gap{g * 1e3:.0f}ms")
@pytest.mark.parametrize("new_v", [2.6, 1.6], ids=["depleted", "dead"])
def test_charged_swapped_for_depleted(bench, new_v, gap):
    """A cell in CC is swapped for a depleted (2.6 V: pre-charge only) or a
    dead (1.6 V: never charge) cell."""
    profile = PackProfile(capacity_ah=0.1)
    b = bench(profile, pack_for(profile, v_cell=3.6))
    reach_phase(b, "cc")
    b.swap(pack_for(profile, v_cell=new_v), gap=gap)
    b.run(8.0)


@pytest.mark.req("FLT-002", "SAF-001")
@pytest.mark.parametrize("phase", ["precharge", "cc", "cv"])
@pytest.mark.parametrize("cells", [1, 2, 3, 4], ids=lambda n: f"{n}S")
def test_removal_and_reinsertion(bench, phase, cells):
    """The pack is pulled at a random moment and put back after a random
    0.1..3 s: the gate must be off within 500 ms and the pack re-validated
    for >= 1 s before charging resumes."""
    profile = phase_profile(phase, cells)
    b = bench(profile, phase_pack(phase, profile))
    reach_phase(b, phase)
    b.remove()
    b.run(b.rng.uniform(0.1, 3.0))
    b.insert()
    b.run(8.0)
