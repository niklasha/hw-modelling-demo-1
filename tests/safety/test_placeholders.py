"""Requirements that need model features the board does not have yet.

They are skipped with the missing feature named, so the traceability report
shows them as *not tested* instead of silently missing."""

import pytest

THERMAL = ("needs a cell-temperature sensor on the board: the battery "
           "object has a thermal state ('temperature', 'ambient'), but no "
           "NTC is wired to an MCU input, so no firmware can enforce a "
           "temperature window (only the MCU die temperature reaches ADC8)")


@pytest.mark.req("SAF-010")
def test_saf010_temperature():
    pytest.skip(THERMAL)


@pytest.mark.req("SAF-011")
def test_saf011_temperature():
    pytest.skip(THERMAL)


@pytest.mark.req("SAF-012")
def test_saf012_temperature():
    pytest.skip(THERMAL)


@pytest.mark.req("SAF-013")
def test_saf013_temperature():
    pytest.skip(THERMAL)


@pytest.mark.req("FLT-002", "SAF-002", "SAF-003")
def test_mosfet_stuck_on():
    """Q1 fails short (drain-source): the firmware cannot switch the charge
    off; it must at least detect current with the gate off and report."""
    pytest.skip("needs a board property for a shorted Q1 "
                "(e.g. 'fet-stuck-on'); 'gate-pullup-on' only models the "
                "D9 pull-up path")


@pytest.mark.req("SAF-002")
def test_cell_imbalance():
    """One cell of a series pack reaches V_lim before the pack reaches
    N x V_chg."""
    pytest.skip("needs per-cell states in the battery model (the board "
                "model has one SoC for all series cells)")


@pytest.mark.req("SYS-001", "FLT-009")
def test_brownout_with_supply_sag():
    """The MCU browns out when the adapter sags under load."""
    pytest.skip("needs the MCU supply ('vcc') coupled to the adapter and a "
                "brown-out detector in the MCU model; test_reset_storm "
                "emulates the resulting reset loop")
