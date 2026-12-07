//! Non-volatile records (CFG-004, FLT-003).
//!
//! The EEPROM holds two copies of the configuration, each with a magic,
//! format version, length, sequence number and CRC-32, so a power loss
//! during a write always leaves one valid copy; the newest valid copy wins.
//! A latched fault is kept in its own small record.
//!
//! Not verified with Verus: a decoded configuration is only used after
//! `ValidConfig::new` has accepted it, so a decoding error can at worst
//! make the charger refuse to charge.

use crate::config::*;
use crate::limits::Chemistry;
use crate::spec::Fault;

pub const EEPROM_SIZE: usize = 1024;
pub const CFG_A: usize = 0x000;
pub const CFG_B: usize = 0x080;
pub const CFG_SLOT: usize = 0x80;
pub const FAULT_REC: usize = 0x100;
pub const RESETS_REC: usize = 0x108;

pub const MAGIC: [u8; 2] = *b"VC";
pub const FORMAT: u8 = 1;
/// magic(2) format(1) length(1) seq(2) payload(PAYLOAD) crc(4)
pub const PAYLOAD: usize = 50;
pub const HEADER: usize = 6;
pub const RECORD: usize = HEADER + PAYLOAD + 4;

/// CRC-32 (IEEE 802.3, reflected, as zlib)
pub fn crc32(data: &[u8]) -> u32 {
    let mut crc: u32 = 0xFFFF_FFFF;
    for &b in data {
        crc ^= b as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

fn chem_code(c: Chemistry) -> u8 {
    match c {
        Chemistry::Nmc => 0,
        Chemistry::Lco => 1,
        Chemistry::Lfp => 2,
        Chemistry::Lto => 3,
    }
}

pub fn chem_from(code: u8) -> Option<Chemistry> {
    match code {
        0 => Some(Chemistry::Nmc),
        1 => Some(Chemistry::Lco),
        2 => Some(Chemistry::Lfp),
        3 => Some(Chemistry::Lto),
        _ => None,
    }
}

struct W<'a> {
    b: &'a mut [u8],
    i: usize,
}

impl W<'_> {
    fn u8(&mut self, v: u8) {
        self.b[self.i] = v;
        self.i += 1;
    }
    fn u16(&mut self, v: u16) {
        for x in v.to_le_bytes() {
            self.u8(x);
        }
    }
    fn u32(&mut self, v: u32) {
        for x in v.to_le_bytes() {
            self.u8(x);
        }
    }
}

struct R<'a> {
    b: &'a [u8],
    i: usize,
}

impl R<'_> {
    fn u8(&mut self) -> u8 {
        let v = self.b[self.i];
        self.i += 1;
        v
    }
    fn u16(&mut self) -> u16 {
        u16::from_le_bytes([self.u8(), self.u8()])
    }
    fn u32(&mut self) -> u32 {
        u32::from_le_bytes([self.u8(), self.u8(), self.u8(), self.u8()])
    }
}

/// Serialise a profile into its payload; the field order is the format
pub fn encode_payload(c: &Config, out: &mut [u8; PAYLOAD]) {
    out.fill(0);
    let mut w = W { b: out, i: 0 };
    w.u8(chem_code(c.chemistry));
    w.u8(c.cells);
    w.u16(c.c_nom_mah);
    w.u16(c.i_chg_ma);
    w.u16(c.i_pre_ma);
    w.u16(c.i_term_ma);
    w.u16(c.i_cell_max_ma);
    w.u16(c.i_pulse_max_ma);
    w.u16(c.v_chg_mv);
    w.u16(c.v_pre_mv);
    w.u16(c.v_rechg_mv);
    w.u16(c.t_min_dc as u16);
    w.u16(c.t_cool_dc as u16);
    w.u16(c.t_warm_dc as u16);
    w.u16(c.t_max_dc as u16);
    w.u16(c.dtdt_max_dc_min);
    w.u32(c.t_chg_max_s);
    w.u16(c.t_pre_max_s);
    w.u32(c.t_rechg_min_s);
    w.u32(c.v1_gain_uv);
    w.u32(c.v2_gain_uv);
    w.u16(c.shunt_mohm);
}

pub fn decode_payload(b: &[u8; PAYLOAD]) -> Option<Config> {
    let mut r = R { b, i: 0 };
    let chemistry = chem_from(r.u8())?;
    Some(Config {
        chemistry,
        cells: r.u8(),
        c_nom_mah: r.u16(),
        i_chg_ma: r.u16(),
        i_pre_ma: r.u16(),
        i_term_ma: r.u16(),
        i_cell_max_ma: r.u16(),
        i_pulse_max_ma: r.u16(),
        v_chg_mv: r.u16(),
        v_pre_mv: r.u16(),
        v_rechg_mv: r.u16(),
        t_min_dc: r.u16() as i16,
        t_cool_dc: r.u16() as i16,
        t_warm_dc: r.u16() as i16,
        t_max_dc: r.u16() as i16,
        dtdt_max_dc_min: r.u16(),
        t_chg_max_s: r.u32(),
        t_pre_max_s: r.u16(),
        t_rechg_min_s: r.u32(),
        v1_gain_uv: r.u32(),
        v2_gain_uv: r.u32(),
        shunt_mohm: r.u16(),
    })
}

/// A whole configuration record with sequence number `seq`
pub fn encode_record(c: &Config, seq: u16, out: &mut [u8; RECORD]) {
    let mut p = [0u8; PAYLOAD];
    encode_payload(c, &mut p);
    out[0] = MAGIC[0];
    out[1] = MAGIC[1];
    out[2] = FORMAT;
    out[3] = PAYLOAD as u8;
    out[4..6].copy_from_slice(&seq.to_le_bytes());
    out[HEADER..HEADER + PAYLOAD].copy_from_slice(&p);
    let crc = crc32(&out[..HEADER + PAYLOAD]);
    out[HEADER + PAYLOAD..].copy_from_slice(&crc.to_le_bytes());
}

/// A record's configuration and sequence number, if magic, format, length
/// and CRC are right
pub fn decode_record(b: &[u8; RECORD]) -> Option<(Config, u16)> {
    if b[0..2] != MAGIC || b[2] != FORMAT || b[3] as usize != PAYLOAD {
        return None;
    }
    let crc = u32::from_le_bytes([b[RECORD - 4], b[RECORD - 3], b[RECORD - 2], b[RECORD - 1]]);
    if crc32(&b[..HEADER + PAYLOAD]) != crc {
        return None;
    }
    let mut p = [0u8; PAYLOAD];
    p.copy_from_slice(&b[HEADER..HEADER + PAYLOAD]);
    let seq = u16::from_le_bytes([b[4], b[5]]);
    decode_payload(&p).map(|c| (c, seq))
}

/// Of two decoded copies, the newer one (sequence numbers wrap)
pub fn newest(a: Option<(Config, u16)>, b: Option<(Config, u16)>) -> Option<(Config, u16, usize)> {
    match (a, b) {
        (Some((ca, sa)), Some((cb, sb))) => {
            if sb.wrapping_sub(sa) < 0x8000 && sb != sa {
                Some((cb, sb, CFG_B))
            } else {
                Some((ca, sa, CFG_A))
            }
        }
        (Some((ca, sa)), None) => Some((ca, sa, CFG_A)),
        (None, Some((cb, sb))) => Some((cb, sb, CFG_B)),
        (None, None) => None,
    }
}

pub fn fault_code(f: Fault) -> u8 {
    match f {
        Fault::OverVoltage => 1,
        Fault::OverCurrent => 2,
        Fault::OutputShort => 3,
        Fault::NoCurrent => 4,
        Fault::PrechargeTimeout => 5,
        Fault::DamagedPack => 6,
        Fault::InternalShort => 7,
        Fault::PulseCurrent => 8,
        Fault::ThermalRate => 9,
        Fault::SessionLimit => 10,
        Fault::OverTemperature => 20,
        Fault::TempSensor => 21,
        Fault::FetStuck => 30,
        Fault::SenseChain => 31,
        Fault::GateReadback => 32,
    }
}

pub fn fault_from(code: u8) -> Option<Fault> {
    Some(match code {
        1 => Fault::OverVoltage,
        2 => Fault::OverCurrent,
        3 => Fault::OutputShort,
        4 => Fault::NoCurrent,
        5 => Fault::PrechargeTimeout,
        6 => Fault::DamagedPack,
        7 => Fault::InternalShort,
        8 => Fault::PulseCurrent,
        9 => Fault::ThermalRate,
        10 => Fault::SessionLimit,
        20 => Fault::OverTemperature,
        21 => Fault::TempSensor,
        30 => Fault::FetStuck,
        31 => Fault::SenseChain,
        32 => Fault::GateReadback,
        _ => return None,
    })
}

/// Stable fault names for the interface (DIA-010), in `fault_index` order
pub const FAULT_NAMES: [&str; 15] = [
    "over-voltage",
    "over-current",
    "output-short",
    "no-current",
    "precharge-timeout",
    "damaged-pack",
    "internal-short",
    "pulse-current",
    "heating-rate",
    "session-limit",
    "over-temperature",
    "temperature-sensor",
    "pass-element-stuck",
    "sense-chain",
    "gate-readback",
];

/// Position of a fault in `FAULT_NAMES`
pub fn fault_index(f: Fault) -> usize {
    match f {
        Fault::OverVoltage => 0,
        Fault::OverCurrent => 1,
        Fault::OutputShort => 2,
        Fault::NoCurrent => 3,
        Fault::PrechargeTimeout => 4,
        Fault::DamagedPack => 5,
        Fault::InternalShort => 6,
        Fault::PulseCurrent => 7,
        Fault::ThermalRate => 8,
        Fault::SessionLimit => 9,
        Fault::OverTemperature => 10,
        Fault::TempSensor => 11,
        Fault::FetStuck => 12,
        Fault::SenseChain => 13,
        Fault::GateReadback => 14,
    }
}

pub fn fault_name(f: Fault) -> &'static str {
    FAULT_NAMES[fault_index(f)]
}

/// The persisted fault record: magic 0xFA, code, inverted code.  Code 0 is
/// no fault.  The sense-chain fault clears on a power cycle (fault table),
/// so it is not persisted.
pub const FAULT_MAGIC: u8 = 0xFA;

pub fn encode_fault(f: Option<Fault>) -> [u8; 3] {
    let code = match f {
        Some(Fault::SenseChain) | None => 0,
        Some(f) => fault_code(f),
    };
    [FAULT_MAGIC, code, !code]
}

pub fn decode_fault(b: [u8; 3]) -> Option<Fault> {
    if b[0] != FAULT_MAGIC || b[2] != !b[1] {
        return None;
    }
    fault_from(b[1])
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;

    #[test]
    fn crc_matches_zlib() {
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
    }

    #[test]
    fn record_round_trip() {
        let c = factory_default();
        let mut r = [0u8; RECORD];
        encode_record(&c, 7, &mut r);
        let (d, seq) = decode_record(&r).unwrap();
        assert_eq!(seq, 7);
        let mut a = [0u8; PAYLOAD];
        let mut b = [0u8; PAYLOAD];
        encode_payload(&c, &mut a);
        encode_payload(&d, &mut b);
        assert_eq!(a, b);
        r[10] ^= 1;
        assert!(decode_record(&r).is_none());
    }

    #[test]
    fn newest_copy_wins() {
        let c = factory_default();
        assert_eq!(newest(Some((c, 1)), Some((c, 2))).unwrap().2, CFG_B);
        assert_eq!(newest(Some((c, 3)), Some((c, 2))).unwrap().2, CFG_A);
        assert_eq!(newest(Some((c, 0)), Some((c, 0xFFFF))).unwrap().2, CFG_A);
        assert_eq!(newest(None, Some((c, 5))).unwrap().2, CFG_B);
    }

    #[test]
    fn fault_codes_round_trip() {
        for code in 0..=255u8 {
            if let Some(f) = fault_from(code) {
                assert_eq!(fault_code(f), code);
                assert_eq!(decode_fault(encode_fault(Some(f))).map(fault_code),
                           if code == 31 { None } else { Some(code) });
            }
        }
    }
}
