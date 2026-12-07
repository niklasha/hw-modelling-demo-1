"""vcharge, the verified replacement firmware, on the li-charger machine.

The same QEMU board and battery model as the li-charger suite, with
rust/vcharge-avr/target/avr-none/release/vcharge.elf as the firmware.  The
li-charger findings (test_battery.py, test_finding_*) are repeated here
against vcharge, which must handle each of them.

The li-charger PCB has no thermistor; vcharge reads one on ADC2 (the
expansion panel input pot0).  Until the board model drives ADC2 from the
cell temperature, `follow_ntc` does it from the test: it sets pot0 to the
divider ratio of a 10 k / B 3435 NTC at the battery's temperature every
100 ms of virtual time.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import sys

import pytest

from test_battery import BAT0, check, pack, violations
from vcharge import (FAULTS, FIRMWARE, SESSION_LAG_MAS, SESSION_LAG_MS, SESSION_SAVE_DIV,
                     SESSION_SAVE_MS, Profile, image, read_config, read_fault, read_session)

V_LIM = {"nmc": 4.25, "lfp": 3.65}
# Battery-model checks that do not depend on the cell's size.  The fast
# cycle tests use a 20 mAh cell as a time-scaled stand-in for the 2.5 Ah
# cell of the profile, so its C-rate checks do not apply there, nor does
# the heating rate: the model's thermal mass is 18 J/K per Ah (0.5 J/K
# minimum), so 1 A heats the small cell 90 times as fast.
SIZE_FREE = {"overvoltage", "overcharge", "charge-temperature", "temperature",
             "thermal-runaway"}
# While charging, vcharge's current-sense probe turns the gate off for one
# 10 ms cycle every 410 ms (limits.rs, PROBE_PERIOD_MS).  "The gate went
# off" means an off-time longer than that.
PROBE_GAP = 0.05


def ntc_ratio(t_c: float) -> float:
    r = 10e3 * math.exp(3435 * (1 / (t_c + 273.15) - 1 / 298.15))
    return r / (r + 10e3)


@pytest.fixture
def vcharge(charger):
    if not FIRMWARE.exists():
        pytest.skip("vcharge not built: cargo build --release in rust/vcharge-avr")

    def start(profile: Profile | None = Profile(), *, eeprom: bytes | None = None,
              temp: float | None = 25.0, **kw):
        sim = charger(firmware=FIRMWARE,
                      eeprom=eeprom if eeprom is not None else image(profile), **kw)
        if temp is not None:
            set_temp(sim, temp)
        sim.expect(r"^reset=\d+ config=", 2)
        return sim
    return start


def set_temp(sim, t_c: float) -> None:
    sim.inject(pot0=ntc_ratio(t_c))


def follow_ntc(sim, seconds: float, step: float = 0.1, until=None) -> bool:
    """Run, keeping the NTC input at the battery's temperature"""
    end = sim.vtime() + seconds
    while sim.vtime() < end:
        sim.set("pot0", ntc_ratio(sim.get("temperature", BAT0)))
        sim.run_for(step)
        if until and until():
            return True
    return False


def status(sim, timeout: float = 5.0) -> dict:
    m = sim.command("status", r"state=(?s:.*?)reset=\d+\n", timeout)
    st = {}
    for line in m.group(0).splitlines():
        key, _, value = line.partition("=")
        st[key] = int(value) if re.fullmatch(r"-?\d+", value) else value
    return st


def first_gate_on(sim) -> float | None:
    on = sim.gate_on_intervals(since=0.0)
    return on[0][0] if on else None


# ----------------------------------------------------------------------
# the image


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path or not FIRMWARE.exists():
        pytest.skip(f"{name} or the vcharge image missing")
    return path


def test_no_overflow_multiply_helpers():
    """compiler_builtins' __mulosi4 / __mulodi4 store a 32 / 64-bit flag
    where LLVM's AVR lowering reserves a 16-bit int, overwriting the
    caller's stack (it corrupted `set`).  None may be linked."""
    syms = subprocess.run([_tool("avr-nm"), str(FIRMWARE)], capture_output=True,
                          text=True, check=True).stdout
    assert not re.search(r"__mulo[sdt]i4", syms)


def _codegen_check():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "tools" / "avr_codegen_check.py"
    spec = importlib.util.spec_from_file_location("avr_codegen_check", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# kstep as LLVM's AVR backend compiled it, the low byte of mv x n lost
_R0_SREG_SAMPLE = """\
0000188e <kstep>:
    1b36:\t91 01       \tmovw\tr18, r2
    1b38:\t21 9f       \tmul\tr18, r17
    1b3a:\t0f b6       \tin\tr0, 0x3f\t; 63
    1b3c:\ta6 96       \tadiw\tr28, 0x26\t; 38
    1b3e:\t0e ae       \tstd\tY+62, r0\t; 0x3e
    1b40:\ta6 97       \tsbiw\tr28, 0x26\t; 38
    1b42:\t0f be       \tout\t0x3f, r0\t; 63
    1b44:\t81 2d       \tmov\tr24, r1
    20e4:\t0f b6       \tin\tr0, 0x3f\t; 63
    20e6:\te2 96       \tadiw\tr28, 0x32\t; 50
    20e8:\t7f af       \tstd\tY+63, r23\t; 0x3f
    20ea:\t6e af       \tstd\tY+62, r22\t; 0x3e
    20ec:\t0b c0       \trjmp\t.+22
    20ee:\t0f b6       \tin\tr0, 0x3f\t; 63
    20f0:\te2 96       \tadiw\tr28, 0x32\t; 50
    20f2:\t8e ad       \tldd\tr24, Y+62\t; 0x3e
    20f4:\t9f ad       \tldd\tr25, Y+63\t; 0x3f
    20f6:\te2 97       \tsbiw\tr28, 0x32\t; 50
    20f8:\t0f be       \tout\t0x3f, r0\t; 63
"""


def test_codegen_check_finds_r0_sreg():
    """The checker flags the miscompiled spill and nothing else"""
    m = _codegen_check()
    found = m.r0_sreg(m.parse(_R0_SREG_SAMPLE))
    assert [(f.rule, f.address) for f in found] == [("R0-SREG", 0x1b3a)]


def test_no_known_miscompilations():
    """The compiler is in the trusted base.  tools/avr_codegen_check.py
    scans the image for the LLVM AVR miscompilations found so far: R0-SREG
    zeroed the low byte of every threshold in kstep, so a 4.1 V cell
    latched over-voltage (guard 4096 mV instead of 4225 mV)."""
    _tool("avr-objdump")
    found = _codegen_check().check(str(FIRMWARE))
    assert not found, "\n".join(map(str, found))


def test_static_ram_budget():
    """Text stays in flash (flash.rs).  .data and .bss must leave the stack
    at least 1.5 KB of the 2 KB SRAM: the control loop needs about 1 KB."""
    out = subprocess.run([_tool("avr-size"), "-A", str(FIRMWARE)], capture_output=True,
                         text=True, check=True).stdout
    size = {m.group(1): int(m.group(2)) for m in re.finditer(r"^\.(\w+)\s+(\d+)", out, re.M)}
    assert size.get("data", 0) + size.get("bss", 0) <= 512, size


# ----------------------------------------------------------------------
# start-up and command line


def test_boot_banner_and_version(vcharge):
    sim = vcharge()
    assert sim.seen(r"^vcharge 0\.1\.0 on li-charger$")
    assert sim.seen(r"^reset=\d+ config=ok$")
    sim.command("version", r"version=vcharge 0\.1\.0\nhardware=li-charger\n")
    sim.command("help", r"^commands: status")
    sim.command("bogus", r"^error command$")


def test_unconfigured_never_charges(vcharge):
    """CFG-005: no valid configuration, no charging"""
    sim = vcharge(None)
    assert sim.seen(r"config=none")
    sim.run_for(3)
    assert status(sim)["state"] == "no-config"
    assert sim.gate_on_intervals(since=0.0) == []
    sim.command("config", r"^error no-config$")


def test_config_report(vcharge):
    sim = vcharge()
    m = sim.command("config", r"(?s)chemistry=0\n.*crc=([0-9a-f]{8})\nseq=1\n.*hardware=li-charger\n")
    text = m.group(0)
    for key, want in [("cells", 1), ("c_nom", 2500), ("i_chg", 1000), ("v_chg", 4200),
                      ("t_max", 450), ("v1_gain", 20410), ("shunt", 500)]:
        assert f"\n{key}={want}\n" in text, key
    sim.command("params", r"(?s)chemistry \[0 nmc 1 lco 2 lfp 3 lto\]\n.*shunt \[mOhm\]\n")


def test_set_validates_and_persists(vcharge):
    """CFG-001 / CFG-002: one validating function; a rejected change names
    the parameter and keeps the old configuration; an accepted one is
    stored in the other slot with the next sequence number (CFG-004)"""
    sim = vcharge()
    sim.command("set v_chg 4300", r"^error invalid v_pre<v_rechg<v_chg<=v_chg_max$")
    sim.command("set cells 300", r"^error range cells$")
    sim.command("set nonsense 1", r"^error unknown nonsense$")
    sim.command("set i_chg abc", r"^error range i_chg$")
    sim.command("set i_chg 800", r"^ok i_chg=800$")
    sim.run_for(0.5)
    prof, seq = read_config(sim.eeprom_image())
    assert (prof.i_chg, seq) == (800, 2)
    assert prof == Profile().with_(i_chg=800)
    sim.command("set t_max 600", r"^error invalid t_min<=t_cool<=t_warm<=t_max$")
    sim.command("factory", r"^ok factory$")
    sim.run_for(0.5)
    prof, seq = read_config(sim.eeprom_image())
    assert (prof, seq) == (Profile(), 3)


# ----------------------------------------------------------------------
# charging


def test_start_window_then_constant_current(vcharge):
    """SAF-001: readings over at least 1 s before the first pulse; then the
    profile's current"""
    sim = vcharge(board={"battery-soc": 0.4})
    sim.run_for(4)
    t_on = first_gate_on(sim)
    assert t_on is not None and t_on >= 1.0
    st = status(sim)
    assert st["state"] == "charging"
    assert 940 <= st["i_ma"] <= 1060
    assert 0.94 <= sim.get("battery-current") <= 1.06
    assert not violations(sim)


def test_full_charge_cycle(vcharge):
    sim = vcharge(board={"battery-capacity": 0.02, "battery-soc": 0.3})
    sim.command("stream 1", r"^ok stream$")
    samples = sim.sample(("battery-current", "battery-voltage"), 400, 0.5,
                         stop=lambda s: sim.seen(r"st=full"))
    assert sim.seen(r"st=full"), sim.output[-500:]
    t_full = sim.vtime()
    st = status(sim)
    assert (st["state"], st["done"], st["duty"], st["fault"]) == ("full", 1, 0, "none")
    # CV: the current tapered while the voltage was held
    assert any(s["battery-current"] < 0.5 and s["battery-voltage"] > 4.15 for s in samples)
    # Terminated below I_term, cell nearly full, never near V_lim
    assert sim.get("battery-ocv") >= 4.12
    assert sim.get("max-cell-voltage") <= 4.225
    assert not violations(sim) & SIZE_FREE
    # Gate stays off; LED 1 s on / 1 s off for "full"
    sim.run_for(5)
    assert sim.gate_on_intervals(since=t_full + 0.05) == []
    sim.assert_blink(1000, 1000, since=t_full + 0.1)


def test_precharge_low_cell(vcharge):
    """BAT-002: below V_pre only I_pre (0.08 C here)"""
    sim = vcharge(board={"battery-ocv": 2.6})
    sim.run_for(4)
    st = status(sim)
    assert st["state"] == "charging"
    assert 170 <= st["i_ma"] <= 230, st
    assert st["pre_s"] >= 1
    assert "precharge-current" not in violations(sim)


def test_lfp_profile_stops_at_3v6(vcharge):
    """li-charger finding: an LFP cell charged to 4.2 V.  vcharge charges
    it to the LFP profile's 3.6 V."""
    sim = vcharge(Profile.for_chemistry("lfp"),
                  extra_args=pack(chemistry="lfp", capacity=0.02, soc=0.3))
    sim.command("stream 1", r"^ok stream$")
    sim.run_until(lambda: sim.seen(r"st=full"), 400, poll=0.5, what="LFP full")
    assert sim.get("max-cell-voltage") <= 3.625
    assert sim.get("battery-ocv") >= 3.3
    assert not violations(sim) & SIZE_FREE


# ----------------------------------------------------------------------
# packs that must not be charged


def test_dead_pack_refused(vcharge):
    """BAT-002 / FLT: a cell below V_dead is damaged and never charged"""
    sim = vcharge(board={"battery-ocv": 1.5})
    sim.expect(r"^fault damaged-pack$", 3)
    sim.run_for(2)
    assert sim.gate_on_intervals(since=0.0) == []
    assert read_fault(sim.eeprom_image()) == 6


@pytest.mark.parametrize("profile_cells,pack_cells,fault",
                         [(1, 2, "over-voltage"), (4, 1, "damaged-pack")],
                         ids=["2s-on-1s", "1s-on-4s"])
def test_wrong_pack_refused(vcharge, profile_cells, pack_cells, fault):
    """SAF-001: the pack voltage must be in the profile's window"""
    sim = vcharge(Profile(cells=profile_cells),
                  board={"battery-cells": pack_cells, "battery-soc": 0.5})
    sim.expect(rf"^fault {fault}$", 3)
    sim.run_for(2)
    assert sim.gate_on_intervals(since=0.0) == []


def test_small_cell_profile_rejected(vcharge):
    """li-charger finding: a small cell gets 3.33 A pulses.  vcharge rejects
    a profile whose cell cannot take them (SAF-014): stored, it is not
    loaded; entered, it is refused."""
    small = Profile(c_nom=1000, i_chg=500, i_pre=100, i_term=50,
                    i_cell_max=1000, i_pulse_max=0)
    sim = vcharge(small, board={"battery-capacity": 1.0, "battery-soc": 0.3})
    assert sim.seen(r"config=none")
    sim.run_for(3)
    assert sim.gate_on_intervals(since=0.0) == []
    # 500 mA x 3330 mA > (1000 mA)^2: the RMS current would exceed I_cell_max
    sim.command("factory", r"^ok factory$")
    sim.command("set i_cell_max 1000", r"^ok i_cell_max=1000$")
    sim.command("set i_pulse_max 0", r"^error invalid i_pulse_max$")


def test_cut_off_pack_stays_off(vcharge):
    """li-charger finding: a pack whose protection has opened reads 0 V.
    vcharge treats it as absent and stays off, as li-charger does; waking
    such a pack needs a current-limited wake-up path, which the board does
    not have.  Recorded as an open requirement, not a vcharge defect."""
    sim = vcharge(extra_args=pack(soc=0.0, protection=True, load_current=0.5))
    sim.run_until(lambda: sim.get("trip", BAT0) == "undervoltage", 2,
                  what="under-voltage trip")
    sim.run_for(3)
    assert status(sim)["state"] == "no-battery"
    assert sim.gate_on_intervals(since=0.5) == []


# ----------------------------------------------------------------------
# operation


def test_removal_mid_charge(vcharge):
    """BAT-005: removal ends the session within 500 ms"""
    sim = vcharge(board={"battery-soc": 0.4})
    sim.run_for(3)
    assert status(sim)["state"] == "charging"
    t_rm = sim.inject(battery="")
    sim.run_for(1)
    off = sim.gate_off_after(t_rm, min_off=PROBE_GAP)
    assert off is not None and off - t_rm <= 0.05
    assert status(sim)["state"] == "no-battery"
    sim.inject(battery=BAT0)
    sim.run_for(3)
    st = status(sim)
    assert st["state"] == "charging" and st["fault"] == "none"


def test_session_survives_power_loss(vcharge):
    """FLT-010: a power loss mid-session resumes the same session with the
    time and charge it had used, plus at most one save step: never a fresh
    SAF-009 budget"""
    prof = Profile()
    sim = vcharge(prof, board={"battery-soc": 0.4})
    sim.run_for(30)
    before = status(sim)
    assert before["state"] == "charging" and before["session_s"] >= 25, before
    rec = read_session(sim.eeprom_image())
    assert rec is not None and rec["active"], rec
    sim.reset()
    sim.expect(r"^reset=\d+ config=ok", 2)
    after = status(sim)
    step_mah = prof.c_nom * 4680 / SESSION_SAVE_DIV / 3600
    assert after["session_s"] >= before["session_s"], (before, after)
    assert after["session_mah"] >= before["session_mah"], (before, after)
    # The penalty is bounded by one save step and the lag
    assert after["session_s"] <= rec["ms"] // 1000 + (SESSION_SAVE_MS + SESSION_LAG_MS) // 1000
    assert after["session_mah"] <= (rec["mas"] + SESSION_LAG_MAS) / 3600 + step_mah
    # Validated again, then charging resumes inside the same session
    sim.run_for(3)
    st = status(sim)
    assert st["state"] == "charging" and st["session_s"] > after["session_s"], st
    assert read_session(sim.eeprom_image())["seq"] != rec["seq"]


def test_removal_ends_the_saved_session(vcharge):
    """FLT-010 / BAT-005: after a removal the stored session is closed, so
    a power loss then does not resume it on the next pack"""
    sim = vcharge(board={"battery-soc": 0.4})
    sim.run_for(5)
    assert read_session(sim.eeprom_image())["active"]
    sim.inject(battery="")
    sim.run_for(1)
    assert not read_session(sim.eeprom_image())["active"]
    sim.inject(battery=BAT0)
    sim.reset()
    sim.expect(r"^reset=\d+ config=ok", 2)
    assert status(sim)["session_s"] == 0
    sim.run_for(3)
    assert status(sim)["state"] == "charging"


# The ADC's offset error, input-referred: 4 mV is 3.7 counts against the
# 1.1 V reference, which reads as 6 to 8 mA through the 0.5 ohm shunt with
# no current at all
ADC_OFFSET_UV = 4000


def test_adc_offset_does_not_fail_the_probe(vcharge):
    """VC-3: with the gate off, an ADC offset error reads as current.  Above
    the probe's 5 mA every probe failed, and sense-chain (a hardware fault,
    cleared only by service) latched on a healthy board.  vcharge subtracts
    the ADC's internal GND channel, read against the same reference."""
    sim = vcharge(board={"battery-soc": 0.4}, adc_offset_uv=ADC_OFFSET_UV)
    sim.run_for(6)
    st = status(sim)
    assert st["fault"] == "none" and st["state"] == "charging", st
    sim.command("stop", r"^ok stop$")
    sim.run_for(0.5)
    assert status(sim)["i_ma"] <= 2


def test_adc_offset_does_not_hide_an_open_path(vcharge):
    """VC-3: the same offset made an open power path read 6 to 8 mA with
    the gate on, above the no-current monitor's 5 mA"""
    sim = vcharge(board={"battery-soc": 0.4}, adc_offset_uv=ADC_OFFSET_UV)
    sim.run_for(3)
    assert status(sim)["state"] == "charging"
    t0 = sim.inject(supply_voltage=0.0)
    sim.expect(r"^fault no-current$", 2)
    sim.run_for(0.2)
    off = sim.gate_off_after(t0, min_off=PROBE_GAP)
    assert off is not None and off - t0 <= 0.5


def test_stop_and_start(vcharge):
    """UI-006: stop is immediate.  UI-005: start skips nothing.  The start
    window of SAF-001 is not a one-off check: the kernel keeps counting
    in-window readings while stopped, and any reading outside the window
    restarts the count.  After a stop of over 1 s with the pack in the
    window, the charge resumes at once."""
    sim = vcharge(board={"battery-soc": 0.4})
    sim.run_for(3)
    t_stop = sim.vtime()
    sim.command("stop", r"^ok stop$")
    sim.run_for(1.5)
    off = sim.gate_off_after(t_stop, min_off=PROBE_GAP)
    assert off is not None and off - t_stop <= 0.1
    assert status(sim)["state"] == "stopped"
    t_start = sim.vtime()
    assert sim.gate_on_intervals(since=off + 0.01) == []
    sim.command("start", r"^ok start$")
    sim.run_for(3)
    on = [s for s, _e, _p in sim.gate_on_intervals(since=t_start)]
    assert on and on[0] - off >= 1.0
    assert status(sim)["state"] == "charging"


# ----------------------------------------------------------------------
# temperature


@pytest.mark.parametrize("t_c", [50.0, -5.0], ids=["hot", "cold"])
def test_outside_window_not_charged(vcharge, t_c):
    """li-charger finding: a cell charged at 50 degC.  SAF-010: vcharge
    waits outside the profile's 0 .. 45 degC window"""
    sim = vcharge(board={"battery-soc": 0.4}, temp=t_c)
    sim.set("temperature", t_c, BAT0)
    sim.set("ambient", t_c, BAT0)
    sim.run_for(4)
    st = status(sim)
    assert st["state"] == "checking" and st["fault"] == "none"
    assert abs(st["t_dc"] - t_c * 10) <= 10
    assert sim.gate_on_intervals(since=0.0) == []
    # Back inside the window: charging starts
    set_temp(sim, 25.0)
    sim.set("temperature", 25.0, BAT0)
    sim.run_for(3)
    assert status(sim)["state"] == "charging"


def test_over_temperature_latches_and_persists(vcharge):
    """SAF-011 / FLT-003: well above t_max is a latched temperature fault
    that survives a reset"""
    sim = vcharge(board={"battery-soc": 0.4})
    sim.run_for(3)
    assert status(sim)["state"] == "charging"
    t_hot = sim.vtime()
    set_temp(sim, 60.0)
    sim.expect(r"^fault over-temperature$", 3)
    off = sim.gate_off_after(t_hot, min_off=PROBE_GAP)
    assert off is not None and off - t_hot <= 1.2
    sim.run_for(0.5)
    assert FAULTS[read_fault(sim.eeprom_image())] == "over-temperature"
    # Cool again: still latched until the pack is removed (temperature class)
    set_temp(sim, 25.0)
    sim.reset()
    sim.expect(r"fault=over-temperature", 3)
    sim.run_for(3)
    assert status(sim)["state"] == "fault"
    assert sim.gate_on_intervals(since=t_hot + 1.5) == []


@pytest.mark.parametrize("pot,label", [(1.0, "open"), (0.0, "short")])
def test_ntc_fault(vcharge, pot, label):
    """FLT-005 / SAF-013: an NTC reading at a rail is a sensor fault"""
    sim = vcharge(board={"battery-soc": 0.4})
    sim.run_for(3)
    t0 = sim.inject(pot0=pot)
    sim.expect(r"^fault temperature-sensor$", 3)
    off = sim.gate_off_after(t0, min_off=PROBE_GAP)
    assert off is not None and off - t0 <= 1.2


def test_internal_short_stops_charging(vcharge):
    """li-charger finding: an internal short heats the cell into thermal
    runaway while charging continues.  vcharge sees the temperature rise
    (SAF-012) and stops before the cell leaves its range."""
    sim = vcharge(board={"battery-soc": 0.6})
    follow_ntc(sim, 3)
    assert status(sim)["state"] == "charging"
    t_short = sim.vtime()
    sim.set("internal-short", 0.05, BAT0)
    tripped = follow_ntc(sim, 30, until=lambda: sim.seen(r"^fault (heating-rate|over-temperature)$"))
    assert tripped, sim.output[-400:]
    off = sim.gate_off_after(t_short, min_off=PROBE_GAP)
    assert off is not None
    t_trip = sim.get("temperature", BAT0)
    follow_ntc(sim, 2)
    assert sim.gate_on_intervals(since=off + 0.05) == []
    # Charging stopped before the cell left its charging range; the short
    # itself keeps heating it, which no charger can prevent
    assert check(sim, "charge-temperature")["worst"] < 46 or t_trip < 46
