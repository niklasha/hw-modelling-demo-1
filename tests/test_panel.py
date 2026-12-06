"""Expansion panel: buttons, potentiometers, auxiliary LEDs, MCU temperature.

The li-charger firmware ignores the panel, so these tests run a small probe
firmware (tests/firmware/panel.c) that echoes PIND and the ADC readings on
the serial port and drives the auxiliary LEDs.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

PROBE_SRC = Path(__file__).parent / "firmware" / "panel.c"
LINE_RE = r"^D=([0-9a-f]{2}) A2=(\d+) A3=(\d+) T=(\d+)$"


@pytest.fixture(scope="session")
def probe_elf(tmp_path_factory):
    if not shutil.which("avr-gcc"):
        pytest.skip("avr-gcc not installed")
    elf = tmp_path_factory.mktemp("probe") / "panel.elf"
    subprocess.run(["avr-gcc", "-mmcu=atmega328p", "-Os", "-o", str(elf),
                    str(PROBE_SRC)], check=True)
    return elf


def reading(sim):
    """The first complete report line printed after now."""
    sim.cursor = len(sim.output)
    sim.expect(r"\n", 1)                # skip a partial line
    m = sim.expect(LINE_RE, 1)
    return int(m.group(1), 16), *(int(m.group(i)) for i in (2, 3, 4))


def test_buttons_reach_pind(charger, probe_elf):
    sim = charger(firmware=probe_elf)
    pind, *_ = reading(sim)
    assert pind & 0b111100 == 0b111100      # released: panel pull-ups

    sim.set("button1", True)                 # PD3
    assert sim.get("button1") is True
    pind, *_ = reading(sim)
    assert pind & 0b111100 == 0b110100
    assert sim.get("pin", path="/machine/mcu/gpiod") & 0b111100 == 0b110100

    sim.set("button1", False)
    sim.set("button3", True)                 # PD5
    pind, *_ = reading(sim)
    assert pind & 0b111100 == 0b011100


def test_buttons_survive_reset(charger, probe_elf):
    sim = charger(firmware=probe_elf)
    sim.set("button0", True)                 # PD2
    sim.reset()
    pind, *_ = reading(sim)
    assert pind & 0b111100 == 0b111000


def test_pots_reach_adc(charger, probe_elf):
    sim = charger(firmware=probe_elf, board={"pot0": 0.25, "pot1": 1.0})
    _, a2, a3, _ = reading(sim)
    assert abs(a2 - 256) <= 2                # 1.25 V of 5 V
    assert a3 >= 1022

    sim.set("pot0", 0.75)
    _, a2, _, _ = reading(sim)
    assert abs(a2 - 768) <= 2


@pytest.mark.parametrize("celsius,millivolts",
                         [(-45, 242), (25, 314), (85, 380)])
def test_mcu_temperature_sensor(charger, probe_elf, celsius, millivolts):
    sim = charger(firmware=probe_elf, board={"mcu-temperature": celsius})
    *_, t = reading(sim)
    assert abs(t - millivolts / 1100 * 1024) <= 2


def test_aux_leds_follow_pins_and_pwm(charger, probe_elf):
    sim = charger(firmware=probe_elf)
    reading(sim)                             # the probe has set them up
    assert abs(sim.get("aux-led0") - 0.25) < 0.01    # OC1B, OCR1B = 63
    assert abs(sim.get("aux-led1") - 0.75) < 0.01    # OC2A, OCR2A = 191
    assert sim.get("aux-led2") == 1.0                # PB4 high


def test_li_charger_leaves_aux_leds_dark(charger):
    sim = charger()
    sim.expect(r"^Charging$", 4)
    # PB2..PB4 are inputs with pull-ups: not driven, LEDs off
    assert [sim.get(f"aux-led{i}") for i in range(3)] == [0.0, 0.0, 0.0]
    assert re.fullmatch(r"\d+", str(sim.get("pin", path="/machine/mcu/gpiod")))
