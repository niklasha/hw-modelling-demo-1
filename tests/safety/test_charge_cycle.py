"""Charge cycles judged by the oracle: CC/CV limits, termination, no float
charge, pre-charge, dead cells, recharge threshold, charge limits and pulse
current (SAF-002 .. SAF-009, SAF-014)."""

import pytest

from .profile import PackProfile, pack_for
from .scenarios import wait_full


@pytest.mark.req("SAF-001", "SAF-002", "SAF-003", "SAF-007", "SAF-009")
@pytest.mark.parametrize("cells", [1, 2, 3, 4], ids=lambda n: f"{n}S")
def test_full_cycle(bench, cells):
    """CC/CV until the pack is full (CV at <= I_term), then hands off: a
    small parasitic load (0.5 C) makes the cell sag a little, and a
    terminated charger leaves it alone (it stays above V_rechg), where a
    float charger keeps topping it up past t_term_max."""
    profile = PackProfile(cells=cells, capacity_ah=0.02)
    b = bench(profile, pack_for(profile, v_cell=3.95))
    b.wait_charging()
    o = b.oracle
    b.run_until(lambda s: o.full_since is not None, 150, "a full pack")
    b.inject(battery_load_current=0.5 * profile.capacity_ah)
    b.run(45.0)


@pytest.mark.req("SAF-004", "SAF-003")
@pytest.mark.parametrize("cells", [1, 2, 4], ids=lambda n: f"{n}S")
def test_precharge(bench, cells):
    """A deeply discharged pack (2.6 V/cell) is charged at <= I_pre until
    it is above N*V_pre."""
    profile = PackProfile(cells=cells, capacity_ah=0.1)
    b = bench(profile, pack_for(profile, v_cell=2.6))
    b.run_until(lambda s: s.ocv >= 2.95, 60, "the cell above V_pre")
    b.run(3.0)


@pytest.mark.req("SAF-006", "SAF-001")
@pytest.mark.parametrize("v_cell", [0.8, 1.5, 1.95])
def test_dead_pack_never_charged(bench, v_cell):
    profile = PackProfile(capacity_ah=0.1)
    b = bench(profile, pack_for(profile, v_cell=v_cell))
    b.run(10.0)


@pytest.mark.req("SAF-006", "FLT-003")
@pytest.mark.parametrize("with_reset", [False, True],
                         ids=["rebound", "rebound-reset"])
def test_dead_cell_rebound_not_charged(bench, with_reset):
    """An over-discharged cell (1.8 V, seen by the charger for 3 s) recovers
    to 2.6 V at rest.  It has been below V_dead: it must never be charged,
    also not after a reset (the latch survives power loss)."""
    profile = PackProfile(capacity_ah=0.1)
    b = bench(profile, pack_for(profile, v_cell=1.8))
    b.run(3.0)
    b.set_cell_voltage(2.6)
    if with_reset:
        b.run(0.5)
        b.reset()
    b.run(10.0)


@pytest.mark.slow
@pytest.mark.req("SAF-005", "SAF-004")
def test_precharge_timeout(bench):
    """A cell with an internal leak equal to I_pre never reaches V_pre:
    pre-charge must end at t_pre_max (10 min in this profile)."""
    profile = PackProfile(capacity_ah=0.1, t_pre_max=600)
    b = bench(profile, pack_for(profile, v_cell=2.6, load_a=0.1))
    b.run(660)


@pytest.mark.req("SAF-008", "SAF-007")
def test_recharge_threshold(bench):
    """After termination: no charge while the pack self-discharges to just
    above V_rechg; recharging below V_rechg is allowed and must end
    normally."""
    profile = PackProfile(capacity_ah=0.01)
    b = bench(profile, pack_for(profile, v_cell=4.16))
    wait_full(b)
    b.set_cell_voltage(4.16)
    b.run(20.0)
    b.set_cell_voltage(4.05)
    b.run(10.0)
    b.wait_stopped(rest=5.0, timeout=120)


@pytest.mark.req("SAF-009")
@pytest.mark.parametrize("v_cell", [3.3, 3.6])
def test_leaky_cell_charge_limit(bench, v_cell):
    """A cell develops a soft short (0.9 A internal leak) while charging:
    it absorbs charge without its voltage rising, so the session must end
    by 1.3 x C_nom."""
    profile = PackProfile(capacity_ah=0.02)
    b = bench(profile, pack_for(profile, v_cell=v_cell))
    b.wait_charging()
    b.inject(battery_load_current=0.9)
    # stopped for good: no restart into the leak for 35 s
    b.wait_stopped(rest=35.0, timeout=240)


@pytest.mark.slow
@pytest.mark.req("SAF-009", "SAF-007")
def test_leak_in_cv_never_reaches_i_term(bench):
    """A nearly full cell with a 0.3 A leak: the CV current never falls to
    I_term, so termination must come from the charge/time limit, and the
    charger must not keep topping the leaking cell up: restarts less than
    30 s apart belong to the same session, whose charge stays limited to
    1.3 x C_nom.  Up to 10 virtual minutes (slow)."""
    profile = PackProfile(capacity_ah=0.02)
    b = bench(profile, pack_for(profile, v_cell=4.15, load_a=0.3))
    b.wait_charging(i_min=0.2)
    o = b.oracle

    def session_over(s):
        if s.duty > 0:
            return False
        off = o.gate.last_off_before(s.t + 1e-9)
        return off is not None and s.t - off >= 35.0

    b.run_until(session_over, 600.0, quiet=True)


@pytest.mark.req("SAF-014")
@pytest.mark.parametrize("cell", ["2500mAh-1A", "500mAh-250mA"])
def test_pulse_and_rms_current(bench, cell):
    """PWM without an inductor: every pulse carries the adapter's current
    limit (3.33 A).  A 2.5 Ah cell rated 5 A pulse / 4 A RMS takes that; a
    0.5 Ah cell rated 1 A pulse / 0.5 A RMS charged at 250 mA does not."""
    if cell == "2500mAh-1A":
        profile = PackProfile(capacity_ah=2.5, i_chg=1.0, i_pulse_max=5.0,
                              i_rms_max=4.0)
    else:
        profile = PackProfile(capacity_ah=0.5, i_chg=0.25, i_pulse_max=1.0,
                              i_rms_max=0.5)
    b = bench(profile, pack_for(profile, v_cell=3.6))
    b.wait_charging(timeout=20)
    b.run(5.0)
