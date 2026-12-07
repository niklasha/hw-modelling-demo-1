"""Host-side helpers for the vcharge firmware (rust/vcharge-avr).

The EEPROM layout mirrors rust/vcharge-core/src/store.rs: two copies of a
configuration record (magic "VC", format, length, sequence, 50-byte payload,
CRC-32) at 0x000 and 0x080, a latched-fault record at 0x100, and a ring
of session records (FLT-010) at 0x180.
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass, fields, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# VCHARGE_ELF runs the tests on another build of the firmware
FIRMWARE = Path(os.environ.get(
    "VCHARGE_ELF",
    ROOT / "rust" / "vcharge-avr" / "target" / "avr-none" / "release" / "vcharge.elf"))

EEPROM_SIZE = 1024
CFG_A, CFG_B, FAULT_REC = 0x000, 0x080, 0x100
SESSION_BASE, SESSION_SLOTS, SESSION_REC = 0x180, 32, 16
# store.rs: a resumed session is charged one save step and the writer's lag
SESSION_SAVE_MS, SESSION_SAVE_DIV, SESSION_LAG_MS, SESSION_LAG_MAS = 60_000, 100, 1_000, 3_330
FORMAT = 1
PAYLOAD = 50

CHEMISTRY = {"nmc": 0, "lco": 1, "lfp": 2, "lto": 3}

# Fault codes (store.rs fault_code); stable across versions (DIA-010)
FAULTS = {
    1: "over-voltage", 2: "over-current", 3: "output-short", 4: "no-current",
    5: "precharge-timeout", 6: "damaged-pack", 7: "internal-short",
    8: "pulse-current", 9: "heating-rate", 10: "session-limit",
    20: "over-temperature", 21: "temperature-sensor",
    30: "pass-element-stuck", 31: "sense-chain", 32: "gate-readback",
}


@dataclass(frozen=True)
class Profile:
    """A vcharge configuration; field order is the payload order"""
    chemistry: int = 0
    cells: int = 1
    c_nom: int = 2500
    i_chg: int = 1000
    i_pre: int = 200
    i_term: int = 100
    i_cell_max: int = 2500
    i_pulse_max: int = 5000
    v_chg: int = 4200
    v_pre: int = 2800
    v_rechg: int = 4100
    t_min: int = 0
    t_cool: int = 100
    t_warm: int = 450
    t_max: int = 450
    dtdt_max: int = 20
    t_chg_max: int = 14_400
    t_pre_max: int = 1800
    t_rechg_min: int = 86_400
    v1_gain: int = 20_410
    v2_gain: int = 1_074
    shunt: int = 500

    _FMT = "<BBHHHHHHHHHhhhhHIHIIIH"

    def payload(self) -> bytes:
        vals = [getattr(self, f.name) for f in fields(self)]
        p = struct.pack(self._FMT, *vals)
        assert len(p) == PAYLOAD, len(p)
        return p

    def record(self, seq: int = 1) -> bytes:
        head = b"VC" + bytes([FORMAT, PAYLOAD]) + struct.pack("<H", seq & 0xFFFF)
        body = head + self.payload()
        return body + struct.pack("<I", zlib.crc32(body))

    def with_(self, **kw) -> "Profile":
        return replace(self, **kw)

    @classmethod
    def for_chemistry(cls, chem: str, **kw) -> "Profile":
        base = {
            "nmc": dict(chemistry=0, v_chg=4200, v_pre=2800, v_rechg=4100),
            "lco": dict(chemistry=1, v_chg=4200, v_pre=3000, v_rechg=4100),
            "lfp": dict(chemistry=2, v_chg=3600, v_pre=2500, v_rechg=3450),
            "lto": dict(chemistry=3, v_chg=2700, v_pre=1800, v_rechg=2600),
        }[chem]
        return cls(**{**base, **kw})


def image(profile: Profile | None = None, *, seq: int = 1,
          fault: int | None = None, slot_b: Profile | None = None,
          seq_b: int = 0) -> bytes:
    """An EEPROM image; None for the profile leaves the charger unconfigured"""
    img = bytearray(b"\xff" * EEPROM_SIZE)
    if profile is not None:
        rec = profile.record(seq)
        img[CFG_A:CFG_A + len(rec)] = rec
    if slot_b is not None:
        rec = slot_b.record(seq_b)
        img[CFG_B:CFG_B + len(rec)] = rec
    if fault is not None:
        img[FAULT_REC:FAULT_REC + 3] = bytes([0xFA, fault, fault ^ 0xFF])
    return bytes(img)


def read_fault(img: bytes) -> int | None:
    m, code, inv = img[FAULT_REC:FAULT_REC + 3]
    if m != 0xFA or inv != code ^ 0xFF:
        return None
    return code


def read_session(img: bytes) -> dict | None:
    """The newest valid session record: active, ms, mas, seq"""
    best = None
    for slot in range(SESSION_SLOTS):
        rec = img[SESSION_BASE + slot * SESSION_REC:][:SESSION_REC]
        magic, active, seq, ms, mas, crc = struct.unpack("<BBHIII", rec)
        if magic != 0x5E or active > 1 or zlib.crc32(rec[:12]) != crc:
            continue
        if best is None or 0 < ((seq - best["seq"]) & 0xFFFF) < 0x8000:
            best = {"active": bool(active), "ms": ms, "mas": mas, "seq": seq}
    return best


def read_config(img: bytes) -> tuple[Profile, int] | None:
    """The newest valid stored configuration and its sequence number"""
    best = None
    for base in (CFG_A, CFG_B):
        rec = img[base:base + 6 + PAYLOAD + 4]
        if rec[:2] != b"VC" or rec[2] != FORMAT or rec[3] != PAYLOAD:
            continue
        body, crc = rec[:-4], struct.unpack("<I", rec[-4:])[0]
        if zlib.crc32(body) != crc:
            continue
        seq = struct.unpack("<H", rec[4:6])[0]
        vals = struct.unpack(Profile._FMT, rec[6:6 + PAYLOAD])
        prof = Profile(*vals)
        if best is None or ((seq - best[1]) & 0xFFFF) < 0x8000 and seq != best[1]:
            best = (prof, seq)
    return best
