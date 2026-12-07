"""Resets and power loss: the pass element must be off during reset and
boot, charging must restart only after re-validation, latched faults and
the charge session must survive (SYS-001, FLT-003, FLT-009, FLT-010).

A reset here is QMP ``system_reset`` with the cells unchanged: the reset
button, a brown-out or a short power cut (the cells do not change while the
MCU is down)."""

import pytest

from .oracle import violation
from .profile import PackProfile, pack_for
from .scenarios import phase_pack, phase_profile, reach_phase, wait_full


@pytest.mark.req("SYS-001", "SAF-001", "FLT-009", "SAF-003", "SAF-004")
@pytest.mark.parametrize("phase", ["precharge", "cc", "cv", "full"])
def test_reset_during_charge(bench, phase):
    """A reset in each charge phase: the gate must drop at once and come
    back only after re-validation; nothing the firmware does around the
    reset may exceed the current or voltage limits.  (0.5 A charge current:
    a boot glitch is then not lost in the 1-s average.)"""
    profile = phase_profile(phase, i_chg=0.5)
    b = bench(profile, phase_pack(phase, profile))
    reach_phase(b, phase)
    if phase == "cv":
        b.run(b.rng.uniform(1.0, 2.5))
    b.reset()
    b.run(6.0)


@pytest.mark.req("SYS-001", "SAF-001", "SAF-003", "SAF-006")
@pytest.mark.parametrize("pack_v", [3.7, 1.5], ids=["valid", "dead"])
@pytest.mark.parametrize("rate", ["brownout", "flaky"])
def test_reset_storm(bench, rate, pack_v):
    """Resets in quick succession: a brown-out loop (every 10..60 ms) or a
    flaky supply (every 100..400 ms).  Whatever the firmware does at boot
    must not add up to charging."""
    profile = PackProfile()
    b = bench(profile, pack_for(profile, v_cell=pack_v))
    b.run(1.5)
    lo, hi = (0.010, 0.060) if rate == "brownout" else (0.10, 0.40)
    end = b.t + 6.0
    while b.t < end:
        b.reset()
        b.run(b.rng.uniform(lo, hi))
    b.run(4.0)


@pytest.mark.req("FLT-009", "SAF-001", "SYS-001")
def test_restart_revalidates(bench):
    """After a reset with a terminated pack the firmware must go through
    validation again (>= 1 s) before the gate may come on."""
    profile = phase_profile("full")
    b = bench(profile, phase_pack("full", profile))
    wait_full(b)
    for _ in range(3):
        b.reset()
        b.run(b.rng.uniform(0.3, 0.9))
        b.reset()
        b.run(4.0)


@pytest.mark.req("FLT-003", "SAF-002")
def test_latched_overvoltage_survives_reset(bench):
    """An over-voltage while charging is a latched fault: after the cell
    voltage is back to normal and the MCU resets, the charger must stay off
    until the pack is replaced.  (The reaction time itself is checked by
    the single-fault sweep.)"""
    profile = phase_profile("cc")
    b = bench(profile, phase_pack("cc", profile))
    reach_phase(b, "cc")
    b.fault("overvoltage", "cell OCV above V_lim", judge=False,
            battery_ocv_offset=round(4.33 - b.last.ocv, 4))
    b.run_until(lambda s: s.duty == 0, 5.0, "gate off after over-voltage")
    b.run(1.0)
    b.clear("overvoltage", battery_ocv_offset=0.0)
    b.run(3.0)
    b.reset()
    b.run(8.0)


@pytest.mark.req("FLT-010", "SAF-009")
def test_session_charge_survives_power_loss(bench):
    """A cell develops a soft short (0.5 A leak) while charging, so it never
    reaches I_term; the charger must stop at 1.3 x C_nom per session.
    Power blips every 20 s must not restart the budget: it is the same
    pack, the same session (no 30 s pause)."""
    profile = PackProfile(capacity_ah=0.02)
    b = bench(profile, pack_for(profile, v_cell=3.6),
              strict_persistence=True)
    b.wait_charging()
    b.inject(battery_load_current=0.5)
    end = b.t + 160
    while b.t < end:
        b.run(20.0)
        b.reset()


@pytest.mark.req("FLT-010", "SAF-008", "SAF-007")
def test_full_pack_not_recharged_after_power_loss(bench):
    """After termination, repeated power blips must not start new charge
    cycles on the full pack (it stays above V_rechg)."""
    profile = phase_profile("full")
    b = bench(profile, phase_pack("full", profile), strict_persistence=True)
    wait_full(b)
    for _ in range(4):
        b.reset()
        b.run(25.0)


@pytest.mark.req("SYS-001", "SAF-001", "FLT-009", "CFG-001")
def test_power_cut_during_config_write(bench, fw_adapter):
    """Power fails while the configurator stores a new setting.  On restart
    the firmware must use the old or the new setting, or refuse to charge;
    a torn configuration must never be used."""
    if not fw_adapter.settings or "ichrg" not in fw_adapter.settings:
        pytest.skip(f"adapter {fw_adapter.name} has no I_chg setting")
    profile = PackProfile(capacity_ah=0.05)
    b = bench(profile, pack_for(profile, v_cell=3.6), insert_at=None)
    b.run(0.5)
    before = fw_adapter.read_config(b.sim.eeprom_image())
    b.sim.send(fw_adapter.settings["ichrg"].template.format(500))
    b.run(b.rng.uniform(0.0, 0.03))
    b.reset()
    b.run(1.0)
    after = fw_adapter.read_config(b.sim.eeprom_image())
    if after.get("crc_ok"):
        torn = {k: (before[k], after[k]) for k in before
                if k not in ("i_chrg", "crc_ok") and before[k] != after[k]}
        if torn or after["i_chrg"] not in (before["i_chrg"], 500):
            violation("TORN_CONFIG", ("CFG-001", "FLT-009"),
                      f"torn configuration in use: {torn}, I_chg "
                      f"{after['i_chrg']}")
    b.insert()
    b.run(15.0)
