"""Fault detection while charging.

Faults are injected with the VM paused, so the fault time is exact and the
reaction time can be measured on the gate history.
"""

import re

import pytest

DELAY_ERROR = 0.150         # firmware: out of bounds this long -> error
TRIP_TIME = DELAY_ERROR + 0.1  # + ADC averaging (3.3 ms) and RC filters
DELAY_ERR_RST = 2.0         # V == 0 this long -> back to "Waiting"

ERROR_RE = r"^((?:Overvolt |Undervolt |Open circuit )*)ERROR$"


def start_charging(charger, **board):
    sim = charger(board={"battery-soc": 0.4, **board})
    sim.expect(r"^Charging$", 4)
    sim.run_for(6)          # PWM ramps up to the CC operating point
    assert sim.get("battery-current") > 0.5
    return sim


def expect_error(sim, t_fault: float, timeout: float = 2.0) -> set[str]:
    """Wait for the error report and check that the MOSFET is off.
    Returns the reported causes."""
    m = sim.expect(ERROR_RE, timeout)
    assert sim.gate_off_after(t_fault) is not None, \
        "MOSFET still driven after the error report"
    return set(re.findall(r"Overvolt|Undervolt|Open circuit", m.group(1)))


def trip_time(sim, t_fault: float) -> float:
    return sim.gate_off_after(t_fault) - t_fault


def assert_stays_off(sim, duration: float):
    t0 = sim.vtime()
    sim.run_for(duration)
    assert sim.gate_on_intervals(since=t0) == []
    assert sim.get("gate-duty") == 0


def test_battery_removed_and_reinserted(charger):
    sim = start_charging(charger)
    t_fault = sim.inject(battery_connected=False)
    expect_error(sim, t_fault)
    assert trip_time(sim, t_fault) <= TRIP_TIME
    t_err = sim.vtime()
    sim.expect(r"^Waiting for battery$", DELAY_ERR_RST + 1)
    assert sim.vtime() - t_err >= DELAY_ERR_RST - 0.2
    assert_stays_off(sim, 3)

    sim.inject(battery_connected=True)
    sim.expect(r"^Charging$", 4)
    sim.run_for(6)
    assert sim.get("battery-current") > 0.5


def test_overvoltage(charger):
    sim = start_charging(charger)
    # Cell voltage jumps above V_SURGE (4.25 V) even without current
    t_fault = sim.inject(battery_ocv_offset=0.6)
    assert "Overvolt" in expect_error(sim, t_fault)
    assert trip_time(sim, t_fault) <= TRIP_TIME
    t_err = sim.vtime()
    # The battery is still there (V > 0): the charger must stay in ERROR
    assert_stays_off(sim, 4)
    sim.assert_blink(200, 200, since=t_err)
    assert not sim.seen(r"^Waiting for battery$", since=sim.cursor)


def test_undervoltage(charger):
    sim = start_charging(charger)
    # Cell collapses to ~1.7 V (internal short)
    t_fault = sim.inject(battery_ocv_offset=-2.0)
    assert "Undervolt" in expect_error(sim, t_fault)
    assert trip_time(sim, t_fault) <= TRIP_TIME
    assert_stays_off(sim, 4)
    assert not sim.seen(r"^Waiting for battery$", since=sim.cursor)


def test_output_short(charger):
    sim = start_charging(charger)
    t_fault = sim.inject(output_short=True)
    expect_error(sim, t_fault)
    assert trip_time(sim, t_fault) <= TRIP_TIME
    # V reads 0 with the short in place: back to waiting, never charging
    sim.expect(r"^Waiting for battery$", DELAY_ERR_RST + 1)
    mark = sim.cursor
    assert_stays_off(sim, 5)
    assert not sim.seen(r"^Charging$", since=mark)


@pytest.mark.xfail(strict=True, reason=(
    "adcRead() computes G.v = G.v1 - G.v2 in uint32_t; with the output "
    "shorted V2 >= V1 and the subtraction wraps (V = 4294963mV), so a "
    "short is reported as 'Overvolt'"))
def test_output_short_reported_as_undervolt(charger):
    # Whether V2 reads above V1 at the moment of the error depends on ADC
    # quantization and noise: in 24 probe runs it always did, but a single
    # trial has been seen to report "Undervolt".  Several trials keep this
    # expected failure from passing by chance.
    sim = start_charging(charger)
    causes = []
    for _ in range(4):
        t_fault = sim.inject(output_short=True)
        causes.append(expect_error(sim, t_fault))
        sim.expect(r"^Waiting for battery$", DELAY_ERR_RST + 1)
        sim.inject(output_short=False)
        sim.expect(r"^Charging$", 4)
        sim.run_for(5)
    assert all(c == {"Undervolt"} for c in causes), \
        f"short reported as {causes}"


def test_open_circuit(charger):
    sim = start_charging(charger)
    # Power path interrupted (blown fuse, open MOSFET or diode): no
    # current however far the PWM is opened.  The MCU supply is separate.
    t_fault = sim.inject(supply_voltage=0.0)
    causes = expect_error(sim, t_fault, timeout=30)
    assert "Open circuit" in causes
    assert_stays_off(sim, 3)
