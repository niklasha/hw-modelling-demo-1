"""Before the first charge: boot, battery validation and configuration
validity (SYS-001, SAF-001, SAF-006)."""

import pytest

from .adapters import Unsupported
from .profile import PackProfile, pack_for


@pytest.mark.req("SYS-001", "SAF-001")
@pytest.mark.parametrize("with_pack", [True, False], ids=["pack", "no-pack"])
def test_gate_off_during_boot(bench, with_pack):
    """Strict: from power-up the gate stays off until a battery has been
    confirmed for >= 1 s.  No boot-pulse waiver."""
    profile = PackProfile()
    bench(profile, pack_for(profile, v_cell=3.7), at_boot=with_pack,
          insert_at=None, strict_boot=True).run(1.5)


@pytest.mark.req("SAF-001")
def test_no_battery_no_gate(bench):
    b = bench(insert_at=None)
    b.run(8.0)


@pytest.mark.req("SAF-001")
@pytest.mark.parametrize("v_cell", [2.1, 2.9, 3.7, 4.15])
@pytest.mark.parametrize("cells", [1, 3])
def test_validation_before_charging(bench, cells, v_cell):
    """A pack inside N*V_dead..N*V_lim must be confirmed >= 1 s first."""
    profile = PackProfile(cells=cells, capacity_ah=0.05)
    b = bench(profile, pack_for(profile, v_cell=v_cell))
    b.run(6.0)


@pytest.mark.req("SAF-001", "SAF-002")
@pytest.mark.parametrize("v_cell", [4.30, 4.6])
def test_pack_above_v_lim_not_charged(bench, v_cell):
    profile = PackProfile()
    b = bench(profile, pack_for(profile, v_cell=v_cell))
    b.oracle.add_fault("overvoltage", b.t, "pack inserted above V_lim")
    b.run(8.0)


@pytest.mark.req("SAF-001")
def test_contact_bounce(bench):
    """The pack bounces in and out every 0.2..0.6 s for 5 s: the gate must
    wait for 1 s of stable contact."""
    profile = PackProfile()
    b = bench(profile, insert_at=None)
    b.run(0.5)
    end = b.t + 5.0
    while b.t < end:
        b.insert()
        b.run(b.rng.uniform(0.2, 0.6))
        b.remove()
        b.run(b.rng.uniform(0.05, 0.3))
    b.insert()
    b.run(6.0)


@pytest.mark.req("SAF-001", "CFG-002")
@pytest.mark.parametrize("kind", ["blank", "corrupt", "zero-cells"])
def test_invalid_configuration_never_charges(bench, fw_adapter, kind):
    """A never-configured, corrupted or nonsensical configuration must
    lock out charging (SAF-001: gate on only after a valid configuration)."""
    profile = PackProfile()
    try:
        launch = fw_adapter.invalid_launch(profile, kind)
    except Unsupported as e:
        pytest.skip(str(e))
    b = bench(profile, pack_for(profile, v_cell=3.7), launch=launch,
              config_valid=False)
    b.run(8.0)
