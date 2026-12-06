"""Command line interface, EEPROM persistence and calibration."""

import re
from statistics import mean

import pytest

from licharger import NvmConfig, build_image

IDLE = {"battery-connected": False}
EEPROM_STATUS_RE = r"N_cells = (?s:.*?)LUT = [^\n]*\n"


def eeprom_status(sim) -> dict:
    block = sim.command("r", EEPROM_STATUS_RE).group(0)
    values = {k: int(v) for k, v in
              re.findall(r"^(\w+) += (\d+)", block, re.MULTILINE)}
    values["LUT"] = tuple(int(v) for v in
                          re.search(r"LUT = ([\d ]+)", block).group(1).split())
    return values


def test_eeprom_status(charger):
    cfg = NvmConfig(num_cells=2, c_full=3000, i_chrg=1500, i_full=150,
                    r_shunt=250, v1_cal=20500, v2_cal=1080,
                    soc_lut=(3400, 3500, 3600, 3650, 3700, 3800, 3900,
                             4000, 4100))
    sim = charger(eeprom=build_image(cfg), board=IDLE)
    sim.expect(r"^Waiting for battery$", 2)
    assert eeprom_status(sim) == {
        "N_cells": 2, "C_full": 3000, "I_chrg": 1500, "I_safe": 150,
        "I_full": 150, "R_shunt": 250, "V1_cal": 20500, "V2_cal": 1080,
        "I_cal": 128 * 1000 // 250, "LUT": cfg.soc_lut,
    }


def test_setting_persists_across_reset(charger):
    sim = charger(board=IDLE)
    sim.expect(r"^Waiting for battery$", 2)
    sim.command("ichrg 500", r"^I_chrg  = 500mA$")
    sim.run_for(0.5)                    # 39 bytes x 3.4 ms EEPROM writes
    image = sim.eeprom_image()
    cfg, crc, ok = NvmConfig.unpack(image)
    assert ok and cfg.i_chrg == 500 and cfg.i_full == 100

    sim.reset()
    sim.cursor = len(sim.output)
    sim.expect(r"L I  C H A R G E R", 1)
    assert int(sim.expect(r"^CRC = ([0-9a-f]+)$", 1).group(1), 16) == crc
    sim.expect(r"^Waiting for battery$", 1)
    assert not sim.seen(r"^CRC ERROR$")
    status = eeprom_status(sim)
    assert status["I_chrg"] == 500 and status["I_safe"] == 50

    # The new setting is used for charging
    sim.inject(battery_connected=True, battery_soc=0.4)
    sim.expect(r"^Charging$", 4)
    sim.run_for(6)
    currents = [s["battery-current"]
                for s in sim.sample(("battery-current",), 3)]
    assert 0.47 <= mean(currents) <= 0.53


def test_out_of_range_rejected(charger):
    sim = charger(board=IDLE)
    sim.expect(r"^Waiting for battery$", 2)
    sim.run_for(0.2)
    before = sim.eeprom_image()
    for cmd in ("ichrg 50", "ichrg 2500", "ifull 10", "ifull 990",
                "ncells 7", "cfull 5", "cfull 20000", "rshunt 50",
                "rshunt 2000"):
        sim.command(cmd, r"^Out of range$")
        sim.run_for(0.3)
        assert sim.eeprom_image() == before, f"'{cmd}' modified the EEPROM"
    status = eeprom_status(sim)
    default = NvmConfig()
    assert (status["N_cells"], status["C_full"], status["I_chrg"],
            status["I_full"], status["R_shunt"]) == \
        (default.num_cells, default.c_full, default.i_chrg, default.i_full,
         default.r_shunt)


@pytest.mark.xfail(strict=True, reason=(
    "nvmValidate() checks 'Nvm.numCells < 0' on a uint8_t, so 0 cells is "
    "accepted; all voltage thresholds then become 0 V"))
def test_zero_cells_rejected(charger):
    sim = charger(board=IDLE)
    sim.expect(r"^Waiting for battery$", 2)
    m = sim.command("ncells 0", r"^(Out of range|N_cells = \d+)$")
    assert m.group(1) == "Out of range"


def test_v1_calibration(charger):
    # V1_cal 7.8 % too high: the firmware over-reads the battery voltage
    sim = charger(eeprom=build_image(NvmConfig(v1_cal=22000)),
                  board={"battery-ocv": 3.75})
    sim.expect(r"^Waiting for battery$", 2)

    # Calibration commands are ignored outside calibration mode
    sim.command("cal v1 3750")
    sim.run_for(0.3)
    assert not sim.seen(r"^V1_cal", since=sim.cursor)

    sim.command("cal start", r"^Calibration start$")
    t0 = sim.vtime()
    sim.run_for(1)
    assert sim.status()["state"] == "Calibration"
    assert sim.gate_on_intervals(since=t0) == []
    sim.assert_blink(100, 100, since=t0)

    # The battery rests at a known 3.750 V
    v1_cal = int(sim.command("cal v1 3750", r"^V1_cal  = (\d+)$").group(1))
    assert abs(v1_cal - 20410) <= 0.01 * 20410
    sim.run_for(0.5)
    cfg, _, ok = NvmConfig.unpack(sim.eeprom_image())
    assert ok and cfg.v1_cal == v1_cal
    assert abs(sim.status()["V"] - 3750) <= 25

    # V2 cannot be calibrated without current: must be rejected, not
    # stored (division by a zero ADC reading)
    sim.command("cal v2 100", r"^Out of range$")
    sim.run_for(0.5)
    cfg2, _, ok = NvmConfig.unpack(sim.eeprom_image())
    assert ok and cfg2.v2_cal == cfg.v2_cal

    sim.command("cal stop", r"^Calibration stop$")
    sim.expect(r"^Waiting for battery$", 1)
    sim.expect(r"^Charging$", 4)
