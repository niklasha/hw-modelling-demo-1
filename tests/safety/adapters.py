"""Firmware adapters: how a pack profile becomes a running firmware.

An adapter knows one firmware family's configuration mechanism.  Given a
:class:`~safety.profile.PackProfile` it returns a :class:`Launch` (ELF,
EEPROM image, extra QEMU arguments), or says why it cannot represent the
profile (the test is then skipped).  Optional hooks expose a serial
configurator and the EEPROM layout for the hostile-configurator tests.

Select the firmware with ``--fw PATH --fw-adapter NAME`` (or the
environment variables SAFETY_FW / SAFETY_FW_ADAPTER).  The default is the
reference li-charger firmware.

To plug in a new firmware family, subclass :class:`FirmwareAdapter`,
register it in ADAPTERS and add an (empty) entry to known_failures.py.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import subprocess
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from licharger import NvmConfig, blank_image, build_image, crc_calc
from licharger.eeprom import EEPROM_SIZE, NVM_SIZE
from licharger.sim import ROOT, firmware_elf

from .profile import NMC, PackProfile

SAFETY_DIR = Path(__file__).resolve().parent
FW_DIR = SAFETY_DIR / "firmware"
FW_CACHE = ROOT / "build" / "safety-fw"


class Unsupported(Exception):
    """The adapter cannot configure the firmware for this profile."""


@dataclass
class Launch:
    firmware: Path
    eeprom: bytes
    extra_args: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Setting:
    """A configurator setting: command template and documented range."""
    template: str           # e.g. "ichrg {}"
    lo: int
    hi: int
    bits: int = 16          # storage width (for wrap-around values)


class FirmwareAdapter:
    name = "base"
    default_fw: Path | None = None
    # Width of a known boot glitch this adapter's firmware is known to
    # produce (waived in tests that are not about boot, see oracle).
    boot_pulse_waiver = 0.0
    # Serial configurator settings (None: no configurator)
    settings: dict[str, Setting] | None = None

    def __init__(self, fw: str | Path | None = None):
        self.fw = Path(fw).resolve() if fw else self.default_fw

    def describe(self) -> str:
        return f"{self.name} ({self.fw})"

    def check(self, profile: PackProfile):
        """Raise Unsupported if the profile cannot be configured."""

    def launch(self, profile: PackProfile) -> Launch:
        raise NotImplementedError

    def invalid_launch(self, profile: PackProfile, kind: str) -> Launch:
        """A launch whose configuration is invalid (``blank``: never
        configured; ``corrupt``: integrity check fails; ``zero-cells``)."""
        raise Unsupported(f"{self.name}: no invalid configuration '{kind}'")

    # Hostile-configurator hooks ---------------------------------------
    def read_config(self, image: bytes) -> dict | None:
        """Decode the stored configuration (None: not supported)."""
        return None

    def config_region(self) -> range:
        """EEPROM bytes that hold the configuration."""
        return range(0)

    def reseal(self, image: bytes) -> bytes:
        """Recompute the integrity check of a (modified) image."""
        raise Unsupported(f"{self.name}: no integrity check to recompute")

    def calibration_commands(self, channel: str, ref_mv: int) -> list[str]:
        raise Unsupported(f"{self.name}: no calibration commands")

    def calibration_fields(self) -> dict[str, tuple[int, int]]:
        """Calibration constants in the image: name -> (offset, size)."""
        return {}


# ----------------------------------------------------------------------

class LiChargerAdapter(FirmwareAdapter):
    """microfarad-de li-charger v3.x: configuration in EEPROM (Nvm struct
    with CRC), NMC limits compiled in, I_safe = I_chrg / 10."""

    name = "licharger"
    default_fw = None
    # defect LC-1: 33 ms at every boot, 51 ms when the EEPROM CRC fails
    boot_pulse_waiver = 0.060
    settings = {
        "ncells": Setting("ncells {}", 1, 6, bits=8),
        "cfull": Setting("cfull {}", 10, 10000),
        "ichrg": Setting("ichrg {}", 100, 2000),
        "ifull": Setting("ifull {}", 20, 980),
        "rshunt": Setting("rshunt {}", 100, 1000),
    }
    SHUNT_MOHM = 500                 # board: R8 || R9

    def __init__(self, fw=None):
        super().__init__(fw or firmware_elf())

    def check(self, p: PackProfile):
        if p.chem != NMC:
            raise Unsupported("li-charger has NMC limits compiled in")
        if not 1 <= p.cells <= 6:
            raise Unsupported("li-charger supports 1..6 cells")
        if not 0.1 <= p.i_chg <= 2.0:
            raise Unsupported("li-charger I_chrg range is 100..2000 mA")
        if abs(p.i_pre - p.i_chg / 10) > 0.0015:
            raise Unsupported("li-charger pre-charges at I_chrg / 10")
        if not 0.02 <= p.i_term <= p.i_chg - 0.02:
            raise Unsupported("li-charger I_full range is 20..I_chrg-20 mA")
        if not 0.010 <= p.capacity_ah <= 10.0:
            raise Unsupported("li-charger C_full range is 10..10000 mAh")

    def nvm(self, p: PackProfile) -> NvmConfig:
        return NvmConfig(num_cells=p.cells,
                         c_full=round(p.capacity_ah * 1e3),
                         i_chrg=round(p.i_chg * 1e3),
                         i_full=round(p.i_term * 1e3),
                         r_shunt=self.SHUNT_MOHM)

    def launch(self, p: PackProfile) -> Launch:
        self.check(p)
        return Launch(self.fw, build_image(self.nvm(p)))

    def invalid_launch(self, p: PackProfile, kind: str) -> Launch:
        if kind == "blank":
            return Launch(self.fw, blank_image())
        if kind == "corrupt":
            return Launch(self.fw, build_image(self.nvm(p), corrupt_crc=True))
        if kind == "zero-cells":
            cfg = self.nvm(p)
            cfg.num_cells = 0
            return Launch(self.fw, build_image(cfg))
        return super().invalid_launch(p, kind)

    def read_config(self, image: bytes) -> dict:
        cfg, crc, ok = NvmConfig.unpack(image)
        return {"num_cells": cfg.num_cells, "c_full": cfg.c_full,
                "i_chrg": cfg.i_chrg, "i_full": cfg.i_full,
                "r_shunt": cfg.r_shunt, "v1_cal": cfg.v1_cal,
                "v2_cal": cfg.v2_cal, "soc_lut": cfg.soc_lut,
                "crc_ok": ok}

    def config_region(self) -> range:
        return range(NVM_SIZE)

    def reseal(self, image: bytes) -> bytes:
        body = image[:NVM_SIZE - 4]
        crc = crc_calc(body).to_bytes(4, "little")
        return body + crc + image[NVM_SIZE:]

    def calibration_commands(self, channel: str, ref_mv: int) -> list[str]:
        return ["cal start", f"cal {channel} {ref_mv}", "cal stop"]

    def calibration_fields(self) -> dict[str, tuple[int, int]]:
        return {"v1_cal": (0, 4), "v2_cal": (4, 4)}


# ----------------------------------------------------------------------

class MiniChargerAdapter(FirmwareAdapter):
    """The small C chargers in tests/safety/firmware (the minimal charger
    and its deliberately unsafe mutants).  The profile is compiled in with
    -D flags; builds are cached in build/safety-fw/."""

    name = "minic"
    default_fw = FW_DIR / "minicharger.c"

    def check(self, p: PackProfile):
        if not 1 <= p.cells <= 4:
            raise Unsupported("minicharger supports 1..4 cells")
        if not 0.05 <= p.i_chg <= 3.0:
            raise Unsupported("minicharger I_chg range is 50..3000 mA")

    def defines(self, p: PackProfile, **extra) -> dict:
        c = p.chem
        d = {
            "NCELLS": p.cells,
            "I_CHG_MA": round(p.i_chg * 1e3),
            "I_PRE_MA": round(p.i_pre * 1e3),
            "I_TERM_MA": round(p.i_term * 1e3),
            "CAP_MAH": max(1, round(p.capacity_ah * 1e3)),
            "T_PRE_MAX_S": round(p.t_pre_max),
            "T_CHG_MAX_S": round(p.t_chg_max or 0),
            "T_TERM_S": max(1, round(min(p.t_term_max / 2, 20))),
            "V_CHG_MV": round(c.v_chg * 1e3),
            "V_LIM_MV": round(c.v_lim * 1e3),
            "V_RECHG_MV": round(c.v_rechg * 1e3),
            "V_PRE_MV": round(c.v_pre * 1e3),
            "V_DEAD_MV": round(c.v_dead * 1e3),
        }
        d.update(extra)
        return d

    def build(self, source: Path, defines: dict) -> Path:
        if not shutil.which("avr-gcc"):
            raise Unsupported("avr-gcc not installed")
        # mutants leave some variables unused: warnings, not errors
        flags = ["-mmcu=atmega328p", "-Os", "-std=gnu11", "-Wall",
                 "-Wno-unused-variable", "-Wno-unused-but-set-variable",
                 "-DF_CPU=16000000UL", f"-I{FW_DIR}"]
        flags += [f"-D{k}={v}" for k, v in sorted(defines.items())]
        h = hashlib.sha256(" ".join(flags).encode())
        for f in sorted(FW_DIR.glob("*.[ch]")) + [source]:
            h.update(f.read_bytes())
        elf = FW_CACHE / f"{source.stem}-{h.hexdigest()[:16]}.elf"
        if elf.exists():
            return elf
        FW_CACHE.mkdir(parents=True, exist_ok=True)
        with open(FW_CACHE / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not elf.exists():
                tmp = elf.with_suffix(f".{os.getpid()}.tmp")
                subprocess.run(["avr-gcc", *flags, "-o", str(tmp),
                                str(source)], check=True,
                               capture_output=True, text=True)
                tmp.rename(elf)
        return elf

    def launch(self, p: PackProfile) -> Launch:
        self.check(p)
        return Launch(self.build(self.fw, self.defines(p)), blank_image())

    def invalid_launch(self, p: PackProfile, kind: str) -> Launch:
        if kind == "zero-cells":
            return Launch(self.build(self.fw, self.defines(p, NCELLS=0)),
                          blank_image())
        return super().invalid_launch(p, kind)


class VChargeAdapter(FirmwareAdapter):
    """vcharge (rust/vcharge-avr), the verified replacement firmware: a
    validated profile in EEPROM (two CRC-32 records, store.rs), set over
    the command line with `set <name> <value>`.

    Mapping the suite's time-scaled packs (a 20 mAh cell at 1 A) onto a
    vcharge profile needs three choices, stated here because they shape
    what the suite can see:

    - C_nom is the pack's effective 1 C, I_chg (at least 10 x I_pre and
      100 mAh), as the suite itself takes rates relative to I_chg.  So
      vcharge's SAF-009 charge budget is 1.3 x I_chg x 1 h, not 1.3 x the
      test cell's capacity: the suite's SESSION_CHARGE limit is far below
      what this profile allows.
    - vcharge needs I_term < I_pre; when the suite gives them equal,
      I_term is 1 mA lower.
    - An unrated cell (no I_pulse_max / I_rms_max) gets I_cell_max 65535
      ("not rated"); a rated one gets its ratings, and vcharge refuses
      one whose rating the board's 3.33 A pulses exceed (SAF-014).

    Top-ups are allowed at once (t_rechg_min 0), the most charging the
    profile permits.  The NTC input (pot0) is left at the board's default,
    25 degC."""

    name = "vcharge"
    default_fw = (ROOT / "rust" / "vcharge-avr" / "target" / "avr-none" / "release"
                  / "vcharge.elf")
    CHEM = {"NMC": 0, "LCO": 1, "LFP": 2, "LTO": 3}
    # The command line for the hostile-configurator tests.  The ranges are
    # what vcharge accepts with BASE in test_configurator (2 cells,
    # I_chg 1 A, I_pre 100 mA): anything outside must be refused.
    settings = {
        "ncells": Setting("set cells {}", 1, 4, bits=8),
        "cfull": Setting("set c_nom {}", 1000, 10000),
        "ichrg": Setting("set i_chg {}", 100, 1800),
        "ifull": Setting("set i_term {}", 10, 99),
        "rshunt": Setting("set shunt {}", 450, 550),
    }

    def __init__(self, fw=None):
        super().__init__(fw)
        from vcharge import CFG_A, PAYLOAD, Profile, image, read_config
        self._Profile, self._image, self._read = Profile, image, read_config
        self._cfg_a, self._rec = CFG_A, 6 + PAYLOAD + 4

    def profile(self, p: PackProfile):
        if p.chem.name not in self.CHEM:
            raise Unsupported(f"vcharge has no chemistry {p.chem.name}")
        if not 1 <= p.cells <= 4:
            raise Unsupported("vcharge supports 1..4 cells")
        i_chg, i_pre = round(p.i_chg * 1e3), round(p.i_pre * 1e3)
        i_term = min(round(p.i_term * 1e3), i_pre - 1)
        if not (10 <= i_term < i_pre <= i_chg <= 1800):
            raise Unsupported("vcharge needs 10 mA <= I_term < I_pre <= I_chg <= 1.8 A")
        c_nom = max(100, i_chg, 10 * i_pre)
        if c_nom > 10_000:
            raise Unsupported("vcharge C_nom range is 100..10000 mAh")
        if not 60 <= p.t_pre_max <= 1800:
            raise Unsupported("vcharge t_pre_max range is 60..1800 s")
        t_chg = round(p.t_chg_max) if p.t_chg_max else 14_400
        if not 600 <= t_chg <= 86_400:
            raise Unsupported("vcharge t_chg_max range is 600..86400 s")
        # SAF-014 (config.rs check_pulse): every PWM pulse carries the
        # board's 3.33 A (HW-2), so vcharge refuses a cell rated for less,
        # or whose RMS rating the pulses exceed.  It does not charge it.
        i_on = 3330
        if p.i_pulse_max and p.i_pulse_max * 1e3 < i_on:
            raise Unsupported("vcharge refuses this cell: its pulse rating is below the "
                              "board's 3.33 A pulses (SAF-014, HW-2)")
        if p.i_rms_max and not p.i_pulse_max and i_chg * i_on > (p.i_rms_max * 1e3) ** 2:
            raise Unsupported("vcharge refuses this cell: 3.33 A pulses at I_chg exceed "
                              "its RMS rating (SAF-014, HW-2)")
        c = p.chem
        return self._Profile(
            chemistry=self.CHEM[c.name], cells=p.cells, c_nom=c_nom,
            i_chg=i_chg, i_pre=i_pre, i_term=i_term,
            i_cell_max=round(p.i_rms_max * 1e3) if p.i_rms_max else 65535,
            i_pulse_max=round(p.i_pulse_max * 1e3) if p.i_pulse_max else 0,
            v_chg=round(c.v_chg * 1e3), v_pre=round(c.v_pre * 1e3),
            v_rechg=round(c.v_rechg * 1e3),
            t_chg_max=t_chg, t_pre_max=round(p.t_pre_max), t_rechg_min=0)

    def check(self, p: PackProfile):
        self.profile(p)

    def launch(self, p: PackProfile) -> Launch:
        return Launch(self.fw, self._image(self.profile(p)))

    def invalid_launch(self, p: PackProfile, kind: str) -> Launch:
        if kind == "blank":
            return Launch(self.fw, self._image(None))
        if kind == "corrupt":
            img = bytearray(self._image(self.profile(p)))
            img[self._cfg_a + self._rec - 1] ^= 0x01        # CRC
            return Launch(self.fw, bytes(img))
        if kind == "zero-cells":
            return Launch(self.fw, self._image(self.profile(p).with_(cells=0)))
        return super().invalid_launch(p, kind)

    def read_config(self, image: bytes) -> dict | None:
        got = self._read(image)
        if got is None:
            return {"valid": False}
        prof, seq = got
        return {"num_cells": prof.cells, "c_full": prof.c_nom, "i_chrg": prof.i_chg,
                "i_full": prof.i_term, "r_shunt": prof.shunt, "seq": seq,
                "profile": prof}

    def config_region(self) -> range:
        return range(self._cfg_a, self._cfg_a + self._rec)

    def reseal(self, image: bytes) -> bytes:
        a, n = self._cfg_a, self._rec
        body = image[a:a + n - 4]
        crc = zlib.crc32(body).to_bytes(4, "little")
        return image[:a] + body + crc + image[a + n:]

    def calibration_fields(self) -> dict[str, tuple[int, int]]:
        # record header 6 bytes; v1_gain_uv and v2_gain_uv at payload 40, 44
        return {"v1_cal": (self._cfg_a + 6 + 40, 4), "v2_cal": (self._cfg_a + 6 + 44, 4)}


ADAPTERS = {a.name: a for a in (LiChargerAdapter, MiniChargerAdapter, VChargeAdapter)}


def get_adapter(name: str | None, fw: str | None) -> FirmwareAdapter:
    name = name or ("minic" if fw and str(fw).endswith(".c")
                    else "licharger")
    if name not in ADAPTERS:
        raise ValueError(f"unknown firmware adapter '{name}' "
                         f"(known: {', '.join(ADAPTERS)})")
    return ADAPTERS[name](fw)


assert EEPROM_SIZE == 1024
