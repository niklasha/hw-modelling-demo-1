//! Named profile parameters for the command line (CFG-008, CFG-013).
//!
//! `set` changes one field of a copy; the caller then passes the copy to
//! `ValidConfig::new`, the one validating function (CFG-001), and keeps
//! the old configuration if it is rejected.

use crate::config::Config;
use crate::store::chem_from;
use crate::limits::Chemistry;

pub const N_PARAMS: usize = 22;

/// Parameter names, in `get` / `set` index order.  Plain constants, so the
/// AVR shell can copy them into program memory at compile time.
pub const PARAM_NAMES: [&str; N_PARAMS] = [
    "chemistry",
    "cells",
    "c_nom",
    "i_chg",
    "i_pre",
    "i_term",
    "i_cell_max",
    "i_pulse_max",
    "v_chg",
    "v_pre",
    "v_rechg",
    "t_min",
    "t_cool",
    "t_warm",
    "t_max",
    "dtdt_max",
    "t_chg_max",
    "t_pre_max",
    "t_rechg_min",
    "v1_gain",
    "v2_gain",
    "shunt",
];

/// Units, same order
pub const PARAM_UNITS: [&str; N_PARAMS] = [
    "0 nmc 1 lco 2 lfp 3 lto",
    "N",
    "mAh",
    "mA",
    "mA",
    "mA",
    "mA",
    "mA",
    "mV/cell",
    "mV/cell",
    "mV/cell",
    "0.1 degC",
    "0.1 degC",
    "0.1 degC",
    "0.1 degC",
    "0.1 degC/min",
    "s",
    "s",
    "s",
    "uV/count",
    "uV/count",
    "mOhm",
];

pub fn get(c: &Config, idx: usize) -> i32 {
    match idx {
        0 => match c.chemistry {
            Chemistry::Nmc => 0,
            Chemistry::Lco => 1,
            Chemistry::Lfp => 2,
            Chemistry::Lto => 3,
        },
        1 => c.cells as i32,
        2 => c.c_nom_mah as i32,
        3 => c.i_chg_ma as i32,
        4 => c.i_pre_ma as i32,
        5 => c.i_term_ma as i32,
        6 => c.i_cell_max_ma as i32,
        7 => c.i_pulse_max_ma as i32,
        8 => c.v_chg_mv as i32,
        9 => c.v_pre_mv as i32,
        10 => c.v_rechg_mv as i32,
        11 => c.t_min_dc as i32,
        12 => c.t_cool_dc as i32,
        13 => c.t_warm_dc as i32,
        14 => c.t_max_dc as i32,
        15 => c.dtdt_max_dc_min as i32,
        16 => c.t_chg_max_s as i32,
        17 => c.t_pre_max_s as i32,
        18 => c.t_rechg_min_s as i32,
        19 => c.v1_gain_uv as i32,
        20 => c.v2_gain_uv as i32,
        21 => c.shunt_mohm as i32,
        _ => 0,
    }
}

pub fn index(name: &[u8]) -> Option<usize> {
    PARAM_NAMES.iter().position(|n| n.as_bytes() == name)
}

/// Set one field of `c`.  Err if the value does not fit the field's type;
/// whether it is safe is for `validate` to decide.
pub fn set(c: &mut Config, idx: usize, v: i32) -> Result<(), ()> {
    fn u8_(v: i32) -> Result<u8, ()> { u8::try_from(v).map_err(|_| ()) }
    fn u16_(v: i32) -> Result<u16, ()> { u16::try_from(v).map_err(|_| ()) }
    fn i16_(v: i32) -> Result<i16, ()> { i16::try_from(v).map_err(|_| ()) }
    fn u32_(v: i32) -> Result<u32, ()> { u32::try_from(v).map_err(|_| ()) }
    match idx {
        0 => c.chemistry = chem_from(u8_(v)?).ok_or(())?,
        1 => c.cells = u8_(v)?,
        2 => c.c_nom_mah = u16_(v)?,
        3 => c.i_chg_ma = u16_(v)?,
        4 => c.i_pre_ma = u16_(v)?,
        5 => c.i_term_ma = u16_(v)?,
        6 => c.i_cell_max_ma = u16_(v)?,
        7 => c.i_pulse_max_ma = u16_(v)?,
        8 => c.v_chg_mv = u16_(v)?,
        9 => c.v_pre_mv = u16_(v)?,
        10 => c.v_rechg_mv = u16_(v)?,
        11 => c.t_min_dc = i16_(v)?,
        12 => c.t_cool_dc = i16_(v)?,
        13 => c.t_warm_dc = i16_(v)?,
        14 => c.t_max_dc = i16_(v)?,
        15 => c.dtdt_max_dc_min = u16_(v)?,
        16 => c.t_chg_max_s = u32_(v)?,
        17 => c.t_pre_max_s = u16_(v)?,
        18 => c.t_rechg_min_s = u32_(v)?,
        19 => c.v1_gain_uv = u32_(v)?,
        20 => c.v2_gain_uv = u32_(v)?,
        21 => c.shunt_mohm = u16_(v)?,
        _ => return Err(()),
    }
    Ok(())
}

/// Parse a signed decimal integer of at most 9 digits; Err on anything
/// else (input validation, FLT-007).  Every parameter fits in 9 digits.
///
/// Nine digits cannot overflow, so there is no checked multiply here, on
/// purpose: on AVR, `i32::checked_mul` becomes a call to compiler_builtins'
/// `__mulosi4`, which stores a 32-bit overflow flag through a pointer to
/// the 16-bit C `int` that LLVM reserves for it, and so overwrites two
/// bytes of the caller's stack.  It corrupted the configuration being
/// edited.  tests/test_vcharge.py checks that no such helper is linked.
pub fn parse_int(s: &[u8]) -> Result<i32, ()> {
    let (neg, digits) = match s.first() {
        Some(b'-') => (true, &s[1..]),
        Some(b'+') => (false, &s[1..]),
        _ => (false, s),
    };
    if digits.is_empty() || digits.len() > 9 {
        return Err(());
    }
    let mut v: u32 = 0;
    for &d in digits {
        if !d.is_ascii_digit() {
            return Err(());
        }
        v = v * 10 + (d - b'0') as u32; // < 10^9
    }
    let v = v as i32;
    Ok(if neg { -v } else { v })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::factory_default;

    #[test]
    fn every_param_round_trips() {
        let c0 = factory_default();
        for i in 0..N_PARAMS {
            let mut c = c0;
            set(&mut c, i, get(&c0, i)).unwrap();
            assert_eq!(get(&c, i), get(&c0, i), "{}", PARAM_NAMES[i]);
        }
    }

    #[test]
    fn parse() {
        assert_eq!(parse_int(b"4200"), Ok(4200));
        assert_eq!(parse_int(b"-25"), Ok(-25));
        assert!(parse_int(b"").is_err());
        assert!(parse_int(b"12a").is_err());
        assert!(parse_int(b"1000000000").is_err());
        assert_eq!(parse_int(b"999999999"), Ok(999_999_999));
        assert_eq!(parse_int(b"-999999999"), Ok(-999_999_999));
        let mut c = factory_default();
        assert!(set(&mut c, 1, 300).is_err());
        assert!(set(&mut c, 0, 7).is_err());
    }
}
