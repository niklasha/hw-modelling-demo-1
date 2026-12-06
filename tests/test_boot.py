"""Boot, configuration check and the idle state."""

import pytest

from licharger import NvmConfig, blank_image, build_image, crc_calc

COMMANDS = (".", "r", "t", "ncells", "cfull", "ichrg", "ifull", "lut",
            "rshunt", "cal", "h")


def test_banner_help_and_crc(charger):
    image = build_image()
    sim = charger(eeprom=image)
    sim.expect(r"^\+ \+ \+  L I  C H A R G E R  \+ \+ \+$", 1)
    sim.expect(r"^V \d+\.\d+\.\d+$", 1)
    for cmd in COMMANDS:
        sim.expect(rf"^  {__import__('re').escape(cmd)} +: ", 1)
    crc = int(sim.expect(r"^CRC = ([0-9a-f]+)$", 1).group(1), 16)
    assert crc == crc_calc(image[:35])
    sim.expect(r"^Waiting for battery$", 1)
    assert not sim.seen(r"ERROR")
    sim.command("h", r"^  cal +: Calibrate")


@pytest.mark.parametrize("image", [blank_image(),
                                   build_image(corrupt_crc=True)],
                         ids=["blank", "corrupt-crc"])
def test_bad_eeprom_locks_out_charging(charger, image):
    sim = charger(eeprom=image)
    sim.expect(r"^CRC ERROR$", 2)
    t0 = sim.vtime()
    sim.run_for(4)
    assert not sim.seen(r"^Charging")
    assert sim.gate_on_intervals(since=t0) == []
    sim.assert_blink(200, 200, since=t0)
    # Removing the battery must not leave the error state with a bad CRC
    sim.inject(battery_connected=False)
    sim.run_for(3)
    assert not sim.seen(r"^Waiting for battery")


def test_no_battery_waits(charger):
    sim = charger(board={"battery-connected": False})
    sim.expect(r"^Waiting for battery$", 2)
    t0 = sim.vtime()
    sim.run_for(6)
    assert not sim.seen(r"^Charging")
    assert sim.gate_on_intervals(since=t0) == []
    sim.assert_blink(500, 1500, since=t0)
    assert sim.status()["state"] == "Waiting for battery"


def test_battery_detected_starts_charging(charger):
    sim = charger(board={"battery-soc": 0.4})
    sim.expect(r"^Waiting for battery$", 2)
    sim.expect(r"^Charging$", 4)
    # DELAY_CHARGE: the voltage must be valid for 2 s after boot first
    assert sim.vtime() >= 2.0
    sim.expect(r"^SoC = \d+ %$", 1)


@pytest.mark.xfail(strict=True, reason=(
    "li-charger v3.2.1 (commit b7a9d81) enables the D9 pull-up "
    "(PORTB = 0x3F) and then calls pinMode(MOSFET_PIN, OUTPUT), which "
    "drives the MOSFET fully on for ~33 ms during boot, before any "
    "battery validation"))
def test_mosfet_stays_off_during_boot(charger):
    sim = charger(board={"battery-soc": 0.5})
    sim.run_for(1.0)            # before DELAY_CHARGE allows charging
    pulses = sim.gate_on_intervals()
    charge_mah = sim.get("charge") * 1e3
    assert pulses == [], (f"MOSFET driven during boot: {pulses}, peak "
                          f"{sim.get('max-current'):.2f} A, "
                          f"{charge_mah:.3f} mAh delivered")
