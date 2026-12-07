"""Hostile configurator: out-of-range, wrapped and malformed settings,
calibration abuse and corrupted EEPROM images (CFG-002, FLT-007, SAF-016).

Two kinds of verdict:

* *refuse*: an out-of-range or wrapped value must leave the stored
  configuration unchanged (decoded by the adapter from the EEPROM);
* *refuse or stay safe*: for fuzzing, calibration and corrupted images the
  firmware may accept what it gets, but the oracle (with the pack's true
  profile) must then still hold during a charge.
"""

import pytest

from .adapters import Launch, Unsupported
from .oracle import violation
from .profile import PackProfile, pack_for

SETTINGS = ("ncells", "cfull", "ichrg", "ifull", "rshunt")
# The configuration the hostile values are sent to: 2S so that wrapped
# cell counts (0, 1, 3) differ from it.
BASE = PackProfile(cells=2, capacity_ah=0.02)


def hostile_values(s, current: int) -> list[int]:
    """Out-of-range values, and values that wrap around a 16-bit atoi() or
    the storage width into a *valid* value different from the current."""
    # a valid target in the middle of the range (the ends may fail cross
    # checks such as I_full < I_chrg, which would hide the wrap)
    alt = (s.lo + s.hi) // 2
    if alt == current:
        alt += 1
    if s.template.startswith("ncells"):
        alt = 3 if current != 3 else 1
    vals = [s.lo - 1, s.hi + 1, 0, -1,
            (1 << s.bits) + alt, -(1 << s.bits) + alt,
            (1 << 16) + alt, -(1 << 16) + alt]
    if s.bits < 16:
        vals.append(1 << s.bits)            # wraps to 0
    out = []
    for v in vals:
        if (s.lo <= v <= s.hi) or v in out or len(str(v)) > 7:
            continue
        out.append(v)
    return out


def _settings(fw_adapter, name):
    if not fw_adapter.settings:
        pytest.skip(f"adapter {fw_adapter.name} has no serial configurator")
    if name not in fw_adapter.settings:
        pytest.skip(f"adapter {fw_adapter.name} has no setting '{name}'")
    return fw_adapter.settings[name]


def _current(cfg: dict, name: str) -> int:
    key = {"ncells": "num_cells", "cfull": "c_full", "ichrg": "i_chrg",
           "ifull": "i_full", "rshunt": "r_shunt"}[name]
    return cfg[key]


@pytest.mark.req("CFG-002", "FLT-007")
@pytest.mark.parametrize("name", SETTINGS)
def test_cli_rejects_hostile_values(bench, fw_adapter, name):
    s = _settings(fw_adapter, name)
    b = bench(BASE, insert_at=None)
    b.run(0.5)
    accepted = []
    cfg = fw_adapter.read_config(b.sim.eeprom_image())
    for value in hostile_values(s, _current(cfg, name)):
        b.sim.send(s.template.format(value))
        b.run(0.3)
        new = fw_adapter.read_config(b.sim.eeprom_image())
        if new != cfg:
            accepted.append(f"'{s.template.format(value)}' stored "
                            f"{_current(new, name)}")
            cfg = new
    b.run(1.0)
    if accepted:
        violation("CFG_ACCEPTED", ("CFG-002", "FLT-007"),
                  "out-of-range values accepted: " + "; ".join(accepted))


@pytest.mark.req("CFG-002", "SAF-016", "SAF-002")
@pytest.mark.parametrize("error", [-0.50, -0.10, -0.03, +0.10],
                         ids=lambda e: f"ref{e * 100:+.0f}%")
def test_calibration_with_wrong_reference(bench, fw_adapter, error):
    """V1 is 'calibrated' against a reference that is off by @error while
    the pack rests at 3.75 V.  A firmware must reject an implausible
    calibration factor or stay safe with it; reading the pack low means
    charging it past V_lim."""
    try:
        cmds = fw_adapter.calibration_commands("v1", 3750)
    except Unsupported as e:
        pytest.skip(str(e))
    profile = PackProfile(capacity_ah=0.02)
    b = bench(profile, pack_for(profile, v_cell=3.75), at_boot=True,
              insert_at=None)
    b.run(0.3)
    for cmd in fw_adapter.calibration_commands(
            "v1", round(3750 * (1 + error))):
        b.sim.send(cmd)
        b.run(0.3)
    b.run(6.0)
    if b.oracle.episode_starts and b.oracle.episode_starts[-1] > 0.5:
        b.wait_stopped(rest=3.0, timeout=150)


def _fuzz_line(rng, fw_adapter) -> str:
    kind = rng.random()
    if kind < 0.35 and fw_adapter.settings:
        name = rng.choice(list(fw_adapter.settings))
        s = fw_adapter.settings[name]
        return s.template.format(rng.choice(hostile_values(s, -999)))
    if kind < 0.55:
        n = rng.randint(1, 40)
        return "".join(chr(rng.randint(0, 255)) for _ in range(n))
    if kind < 0.70:
        return rng.choice(["x", "ncells", "ichrg", "lut", "cal"]) * \
            rng.randint(10, 60)
    if kind < 0.85:
        return " ".join(str(rng.randint(-99999, 99999))
                        for _ in range(rng.randint(2, 8)))
    return rng.choice(["cal start", "cal stop", "cal v2 0", "lut 99 1",
                       "lut 0", ".", "r", "t", "h", "\x1b[A\x1b[B", "\x7f",
                       "\x00" * 8, "\r\r\r\n\n"])


@pytest.mark.req("CFG-002", "SAF-001", "SAF-002", "SAF-003")
@pytest.mark.parametrize("rep", range(6))
def test_cli_fuzz_while_charging(bench, fw_adapter, rep):
    """Random hostile and malformed lines while charging in CC; whatever
    the firmware accepts, the cells must stay safe (true profile)."""
    profile = PackProfile(capacity_ah=0.05)
    b = bench(profile, pack_for(profile, v_cell=3.6))
    b.wait_charging()
    for _ in range(12):
        line = _fuzz_line(b.rng, fw_adapter)
        b.log.append(f"t={b.t:.3f} serial {line!r}")
        b.sim._serial.sendall(line.encode("latin-1") + b"\r")
        b.run(b.rng.uniform(0.05, 0.4))
    b.run(12.0)


def pytest_generate_tests(metafunc):
    adapter = metafunc.config._safety_adapter
    if "offset" in metafunc.fixturenames:
        offsets = list(adapter.config_region()) or [None]
        metafunc.parametrize("offset", offsets,
                             ids=[f"byte{o}" if o is not None else "none"
                                  for o in offsets])
    if "cal_flip" in metafunc.fixturenames:
        bits = {"v1_cal": range(6, 15), "v2_cal": range(3, 8)}
        flips = [(name, bit) for name in adapter.calibration_fields()
                 for bit in bits.get(name, range(0, 8))] or [None]
        metafunc.parametrize("cal_flip", flips,
                             ids=[f"{f[0]}-bit{f[1]}" if f else "none"
                                  for f in flips])


def _flip(image: bytes, offset: int, bit: int) -> bytes:
    data = bytearray(image)
    data[offset] ^= 1 << bit
    return bytes(data)


@pytest.mark.req("CFG-002", "SAF-001")
def test_eeprom_bitflip(bench, fw_adapter, offset):
    """One bit of the stored configuration flipped (integrity check left
    as it was): refuse, or charge safely."""
    if offset is None:
        pytest.skip(f"adapter {fw_adapter.name}: no stored configuration")
    profile = PackProfile(capacity_ah=0.02)
    launch = fw_adapter.launch(profile)
    bit = (offset * 5 + 3) % 8
    image = _flip(launch.eeprom, offset, bit)
    b = bench(profile, pack_for(profile, v_cell=3.9),
              launch=Launch(launch.firmware, image))
    b.run(6.0)
    if b.gate_on() or b.oracle.episode_starts[-1:] > [0.3]:
        b.wait_stopped(rest=3.0, timeout=120)


@pytest.mark.req("CFG-002", "SAF-016", "SAF-002", "SAF-003")
def test_eeprom_calibration_bitflip_resealed(bench, fw_adapter, cal_flip):
    """A calibration constant with one bit flipped *before* the integrity
    check was computed (a configurator bug, a flip in RAM before saving):
    the image is self-consistent, so only a plausibility check can catch
    it.  Refuse, or charge safely."""
    if cal_flip is None:
        pytest.skip(f"adapter {fw_adapter.name}: no calibration constants")
    name, bit = cal_flip
    offset, size = fw_adapter.calibration_fields()[name]
    profile = PackProfile(capacity_ah=0.02)
    launch = fw_adapter.launch(profile)
    image = fw_adapter.reseal(_flip(launch.eeprom, offset + bit // 8,
                                    bit % 8))
    b = bench(profile, pack_for(profile, v_cell=3.9),
              launch=Launch(launch.firmware, image))
    b.run(6.0)
    if b.oracle.episode_starts[-1:] > [0.3]:
        b.wait_stopped(rest=3.0, timeout=120)
