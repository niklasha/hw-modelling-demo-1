"""EEPROM image builder for the li-charger firmware.

Mirrors the firmware's non-volatile configuration (``Nvm`` in li-charger.ino):

    struct {
      uint32_t v1Cal;               // µV per ADC count on V1
      uint32_t v2Cal;               // µV per ADC count on V2
      uint16_t iFull;               // end of charge current, mA
      uint16_t iChrg;               // charge current, mA
      uint16_t rShunt;              // shunt resistance, mΩ
      uint16_t cFull;               // capacity, mAh
      uint8_t  numCells;
      uint16_t socLut[9];           // OCV per cell at 10..90 % SoC, mV
      uint32_t crc;                 // crcCalc() over all preceding bytes
    } Nvm;                          // AVR: packed, little endian, 39 bytes

followed by the trace ring buffer (index at offset 39).
"""

from __future__ import annotations

import dataclasses
import struct

EEPROM_SIZE = 1024
NVM_FORMAT = "<IIHHHHB9HI"
NVM_SIZE = struct.calcsize(NVM_FORMAT)
assert NVM_SIZE == 39

# Ideal calibration for the schematic: internal 1.1 V reference, 10-bit ADC,
# 180k/10k divider on V1, V2 measured directly.
ADC_LSB_UV = 1.1e6 / 1024
IDEAL_V1_CAL = round(ADC_LSB_UV * (180e3 + 10e3) / 10e3)   # 20410
IDEAL_V2_CAL = round(ADC_LSB_UV)                             # 1074

# OCV of the simulated cell at 10, 20, ... 90 % state of charge, in mV.
# Matches the OCV table of the QEMU board model.
DEFAULT_SOC_LUT = (3500, 3580, 3640, 3690, 3750, 3830, 3920, 4010, 4090)

_CRC_TABLE = (
    0x00000000, 0x1DB71064, 0x3B6E20C8, 0x26D930AC,
    0x76DC4190, 0x6B6B51F4, 0x4DB26158, 0x5005713C,
    0xEDB88320, 0xF00F9344, 0xD6D6A3E8, 0xCB61B38C,
    0x9B64C2B0, 0x86D3D2D4, 0xA00AE278, 0xBDBDF21C,
)


def crc_calc(data: bytes) -> int:
    """The firmware's crcCalc() (MathMf): a nibble-wise CRC-32 that
    re-inverts the register after every byte."""
    crc = 0xFFFFFFFF
    for b in data:
        crc = _CRC_TABLE[(crc ^ b) & 0x0F] ^ (crc >> 4)
        crc = _CRC_TABLE[(crc ^ (b >> 4)) & 0x0F] ^ (crc >> 4)
        crc = ~crc & 0xFFFFFFFF
    return crc


@dataclasses.dataclass
class NvmConfig:
    num_cells: int = 1
    c_full: int = 2500          # mAh
    i_chrg: int = 1000          # mA
    i_full: int = 100           # mA
    r_shunt: int = 500          # mΩ
    v1_cal: int = IDEAL_V1_CAL
    v2_cal: int = IDEAL_V2_CAL
    soc_lut: tuple = DEFAULT_SOC_LUT

    def pack(self, crc: int | None = None) -> bytes:
        fields = (self.v1_cal, self.v2_cal, self.i_full, self.i_chrg,
                  self.r_shunt, self.c_full, self.num_cells, *self.soc_lut)
        body = struct.pack(NVM_FORMAT[:-1], *fields)
        if crc is None:
            crc = crc_calc(body)
        return body + struct.pack("<I", crc)

    @classmethod
    def unpack(cls, data: bytes) -> tuple["NvmConfig", int, bool]:
        """Return (config, stored crc, crc valid)."""
        f = struct.unpack(NVM_FORMAT, data[:NVM_SIZE])
        cfg = cls(v1_cal=f[0], v2_cal=f[1], i_full=f[2], i_chrg=f[3],
                  r_shunt=f[4], c_full=f[5], num_cells=f[6],
                  soc_lut=tuple(f[7:16]))
        crc = f[16]
        return cfg, crc, crc == crc_calc(data[:NVM_SIZE - 4])


def blank_image() -> bytes:
    """An erased EEPROM, as shipped."""
    return b"\xff" * EEPROM_SIZE


def build_image(config: NvmConfig | None = None, *,
                corrupt_crc: bool = False) -> bytes:
    """A provisioned EEPROM image with an empty trace buffer."""
    config = config or NvmConfig()
    nvm = config.pack()
    if corrupt_crc:
        nvm = nvm[:-1] + bytes([nvm[-1] ^ 0xFF])
    return nvm + b"\xff" * (EEPROM_SIZE - len(nvm))
