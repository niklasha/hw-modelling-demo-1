"""CC/CV charging, end-of-charge detection and trickle charging."""

import re
from statistics import mean

import pytest

from licharger import NvmConfig, build_image

V_MAX = 4.200               # per cell
V_TRICKLE_MAX = 4.150
V_WINDOW = 0.002
V1_LSB = 1.1 / 1024 * 190 / 10   # 20.4 mV per ADC count on B+
I_CHRG = 1.0                # default NvmConfig


V_SURGE = 4.250


def cv_bound(v_max: float, cells: int) -> float:
    """Highest acceptable cell voltage.  The firmware lowers the PWM slowly
    (one step per 20 ADC readings) up to V_MAX + 10 * V_WINDOW and only
    then fast, so transients up to there are by design.  Add one V1 ADC
    step (the ADC truncates, so the firmware reads up to one step low) and
    5 mV for noise; never above V_SURGE."""
    return min(v_max + 10 * V_WINDOW + V1_LSB / cells + 0.005, V_SURGE)


def last_status_value(output: str, before: str, key: str) -> int:
    """Value of @key in the last status block printed before @before."""
    head = output[:output.index(before)]
    return int(re.findall(rf"^{key} += (\d+)", head, re.MULTILINE)[-1])


def test_constant_current(charger):
    sim = charger(board={"battery-soc": 0.4})
    sim.expect(r"^Charging$", 4)
    sim.run_for(8)
    samples = sim.sample(("battery-current", "v1", "v2"), 4)
    currents = [s["battery-current"] for s in samples]
    assert 0.97 * I_CHRG <= mean(currents) <= 1.03 * I_CHRG
    assert all(0.94 * I_CHRG <= i <= 1.06 * I_CHRG for i in currents)

    # The firmware's view matches the board model (end-to-end ADC chain)
    st = sim.status()
    model = sim.snapshot()
    assert st["state"] == "Charging"
    assert st["I_max"] == 1000
    assert abs(st["I"] - model["battery-current"] * 1e3) <= 30
    assert abs(st["V1"] - model["v1"] * 1e3) <= 2 * V1_LSB * 1e3
    assert abs(st["V2"] - model["v2"] * 1e3) <= 10


def test_safe_charge_below_2v8(charger):
    sim = charger(board={"battery-capacity": 0.1, "battery-ocv": 2.6})
    sim.expect(r"^Charging$", 4)
    assert sim.status()["I_max"] == 100          # I_chrg / 10
    sim.run_for(2)
    samples = sim.sample(("battery-current", "battery-ocv"), 30, 0.25,
                         stop=lambda s: s["battery-ocv"] >= 2.75)
    currents = [s["battery-current"] for s in samples]
    assert len(currents) >= 8
    assert max(currents) <= 0.13
    assert 0.08 <= mean(currents) <= 0.12

    # Above V_SAFE the full charge current is applied
    sim.run_until(lambda: sim.get("battery-current") > 0.9, 20,
                  what="full charge current above V_SAFE")
    assert sim.status()["I_max"] == 1000


def test_full_charge_cycle(charger):
    sim = charger(board={"battery-capacity": 0.02, "battery-soc": 0.3})
    sim.expect(r"^Charging$", 4)
    t_charge = sim.vtime()
    samples = sim.sample(("battery-current", "battery-voltage"), 200, 0.5,
                         stop=lambda s: sim.seen(r"^Battery full$"))
    sim.expect(r"^I_full reached$", 1)
    sim.expect(r"^Battery full$", 1)
    t_full, duty = sim.gate_history()[-1]     # MOSFET off at "Battery full"
    assert duty == 0

    # CC phase: 1 A until the voltage approaches V_MAX
    cc = [s["battery-current"] for s in samples
          if s["time"] > t_charge + 10 and s["battery-voltage"] < 4.0]
    assert len(cc) >= 10
    assert all(0.94 * I_CHRG <= i <= 1.06 * I_CHRG for i in cc)
    # CV phase: the current tapers while the voltage is held
    assert any(s["battery-current"] < 0.5 and s["battery-voltage"] > 4.15
               for s in samples)
    assert sim.get("max-cell-voltage") <= cv_bound(V_MAX, 1)

    # End of charge: below I_full (100 mA), battery nearly full, gate off
    assert last_status_value(sim.output, "I_full reached", "I") <= 100
    assert sim.get("battery-ocv") >= 4.14
    assert sim.get("gate-duty") == 0

    # LED: steady on while charging, then 100/1900 ms blink
    led_changes = [t for t, _ in sim.led_history()
                   if t_charge + 0.05 < t < t_full - 0.05]
    assert led_changes == []
    sim.run_for(6)
    assert sim.gate_on_intervals(since=t_full + 0.01) == []
    sim.assert_blink(100, 1900, since=t_full)


def test_trickle_charge(charger):
    sim = charger(board={"battery-capacity": 0.02, "battery-soc": 0.9})
    sim.expect(r"^Battery full$", 150)
    # Resting at ~4.2 V (above V_TRICKLE_START, 4.10 V): no trickle charge
    sim.run_for(8)
    assert not sim.seen(r"^Trickle charging$")

    # Self-discharge to ~4.05 V: trickle charge after DELAY_TRICKLE (5 s)
    t_drop = sim.inject(battery_soc=0.85, max_cell_voltage=0.0)
    sim.expect(r"^Trickle charging$", 8)
    assert sim.vtime() - t_drop >= 5.0
    assert sim.status()["V_max"] == 4150
    sim.expect(r"^Battery full$", 150)
    assert sim.get("max-cell-voltage") <= cv_bound(V_TRICKLE_MAX, 1)


def test_c_max_termination(charger):
    # The charger is told the battery is 10 mAh; the real one is 2.5 Ah
    # and never reaches I_full, so the capacity limit must end the charge.
    sim = charger(eeprom=build_image(NvmConfig(c_full=10)),
                  board={"battery-soc": 0.4})
    sim.expect(r"^Charging$", 4)
    sim.inject(charge=0.0)
    soc = int(sim.expect(r"^SoC = (\d+) %$", 1).group(1))
    c_max_mah = 47 * (100 - soc) * 10 / 3600     # 131 % of the remainder
    sim.expect(r"^C_max reached$", c_max_mah * 3.6 + 20)
    sim.expect(r"^Battery full$", 1)
    delivered = sim.get("charge") * 1e3
    assert 0.97 * c_max_mah <= delivered <= 1.10 * c_max_mah
    assert sim.get("gate-duty") == 0


@pytest.mark.slow
def test_t_max_termination(charger):
    # A huge cell that stays in CC at 100 mA: neither I_full (20 mA) nor
    # C_max (47 * 10 % * 1000 mAh) is reached before T_max = 45 min.
    cfg = NvmConfig(c_full=1000, i_chrg=100, i_full=20)
    sim = charger(eeprom=build_image(cfg),
                  board={"battery-capacity": 1000, "battery-ocv": 4.14})
    sim.expect(r"^Charging$", 4)
    t_charge = sim.vtime()
    assert sim.expect(r"^SoC = (\d+) %$", 1).group(1) == "90"
    sim.expect(r"^T_max reached$", 45 * 60 + 60)
    assert 45 * 60 <= sim.vtime() - t_charge <= 45 * 60 + 5
    sim.expect(r"^Battery full$", 1)


def test_four_cell_pack(charger):
    sim = charger(eeprom=build_image(NvmConfig(num_cells=4)),
                  board={"battery-cells": 4, "battery-capacity": 0.02,
                         "battery-soc": 0.8})
    sim.expect(r"^Charging$", 4)
    st = sim.status()
    assert st["V_max"] == 4 * 4200
    assert st["I_max"] == 1000
    sim.expect(r"^Battery full$", 200)
    assert sim.get("max-cell-voltage") <= cv_bound(V_MAX, 4)
    assert sim.get("battery-ocv") >= 4.14


@pytest.mark.parametrize("config_cells,pack_cells",
                         [(1, 2), (4, 1)], ids=["2s-on-1s", "1s-on-4s"])
def test_wrong_pack_not_charged(charger, config_cells, pack_cells):
    sim = charger(eeprom=build_image(NvmConfig(num_cells=config_cells)),
                  board={"battery-cells": pack_cells, "battery-soc": 0.5})
    sim.expect(r"^Waiting for battery$", 2)
    sim.run_for(6)
    assert not sim.seen(r"^Charging$")
    assert sim.gate_on_intervals(since=0.1) == []
