//! Measurement: from raw ADC counts to the values the safety kernel checks.
//!
//! Every limit check uses these measured values and nothing estimated from
//! time or a model (SAF-016).  A [`Meas`] can only be made by [`convert`];
//! saturated channels convert to values outside every window, so a
//! clipped reading can never look safe (FLT-007).

use crate::config::*;
use crate::limits::*;
use crate::prelude::*;
#[cfg(verus_keep_ghost)]
use vstd::arithmetic::div_mod::{lemma_div_is_ordered, lemma_div_is_ordered_by_denominator};

verus! {

/// ADC samples summed per voltage and current channel
pub const SAMPLES: u16 = 16;
/// A summed channel at or above this is clipped (1020 of 1023 counts)
pub const SUM_SAT: u16 = 16 * 1020;
/// Values a clipped channel converts to: beyond every window
pub const V_SAT_MV: u16 = 60_000;
pub const I_SAT_MA: u16 = 60_000;
/// GND channel (ADC15) must read at most this
pub const GND_MAX: u16 = 3;
/// The ADC's offset, read as `zero_sum` (GND against the 1.1 V reference,
/// summed like `v2_sum`), must be at most 8 counts (8.6 mV) per sample
pub const ZERO_SUM_MAX: u16 = 16 * 8;
/// Bandgap (ADC14, 1.1 V +- 10 %) against AVcc (4.5 .. 5.5 V)
pub const BANDGAP_MIN: u16 = 180;
pub const BANDGAP_MAX: u16 = 280;
/// NTC counts outside this range: sensor open, shorted or beyond -30 / +90
/// degC (FLT-005, SAF-013)
pub const NTC_MIN_OK: u16 = 100;
pub const NTC_MAX_OK: u16 = 970;

/// One control cycle's raw readings, from the HAL
/// `repr(C)`: fields in declaration order.  On AVR every type has 1-byte
/// alignment, so this is also the byte layout tests/test_vcharge_replay.py
/// captures from the running image and replay.rs decodes.
#[derive(Clone, Copy)]
#[repr(C)]
pub struct Raw {
    /// Sum of SAMPLES conversions of ADC0 (B+ divider), internal 1.1 V ref
    pub v1_sum: u16,
    /// Sum of SAMPLES conversions of ADC1 (shunt), internal 1.1 V ref
    pub v2_sum: u16,
    /// ADC15 (GND) against the internal 1.1 V ref, scaled to a sum of
    /// SAMPLES conversions: the ADC's offset error in `v2_sum`'s units
    pub zero_sum: u16,
    /// ADC2, NTC divider, AVcc reference (ratiometric)
    pub ntc: u16,
    /// ADC14 (bandgap) with the AVcc reference
    pub bandgap: u16,
    /// ADC15 (GND)
    pub gnd: u16,
    /// Gate pin (PB1) read back from PINB
    pub gate_high: bool,
}

/// Converted measurements.  Fields are private to the crate.
/// `repr(C)`: fields in declaration order.  On AVR every type has 1-byte
/// alignment, so this is also the byte layout tests/test_vcharge_replay.py
/// captures from the running image and replay.rs decodes.
#[derive(Clone, Copy)]
#[repr(C)]
pub struct Meas {
    /// Pack voltage B+ - B-, mV
    pub(crate) v_mv: u16,
    /// Charge current through the shunt, mA
    pub(crate) i_ma: u16,
    /// NTC temperature, 0.1 degC (meaningful only when ntc_ok)
    pub(crate) t_dc: i16,
    pub(crate) ntc_ok: bool,
    /// Bandgap and GND channels inside tolerance
    pub(crate) adc_ok: bool,
    pub(crate) gate_high: bool,
}

impl Meas {
    /// Holds for every `Meas`: `convert` is the only constructor, and the
    /// kernel and the regulator rely on it for overflow freedom
    #[verifier::type_invariant]
    pub(crate) open spec fn inv(self) -> bool {
        &&& self.v_mv <= V_SAT_MV
        &&& self.i_ma <= I_SAT_MA
        &&& -300 <= self.t_dc <= 900
    }

    pub fn v_mv(&self) -> u16 { self.v_mv }
    pub fn i_ma(&self) -> u16 { self.i_ma }
    pub fn t_dc(&self) -> i16 { self.t_dc }
    pub fn ntc_ok(&self) -> bool { self.ntc_ok }
    pub fn adc_ok(&self) -> bool { self.adc_ok }
}

/// NTC divider: 10 k pull-up to AVcc, 10 k / B 3435 NTC to GND, read against
/// AVcc.  Counts at -30, -25, .., +90 degC (25 points, falling).  Generated
/// and checked by formal/ntc_table.py.
pub const NTC_N: usize = 25;
pub const NTC_T0_DC: i16 = -300;
pub const NTC_STEP_DC: i16 = 50;
pub const NTC_TABLE: [u16; 25] = [
    953, 932, 907, 876, 842, 802, 759, 712, 663, 613, 562, 512, 463, 417, 374, 334, 297, 264,
    235, 208, 185, 164, 145, 129, 115,
];

pub open(crate) spec fn spec_v1_uv(r: Raw, c: Config) -> int {
    r.v1_sum as int * c.v1_gain_uv as int / SAMPLES as int
}

pub open(crate) spec fn spec_v2_uv(r: Raw, c: Config) -> int {
    r.v2_sum as int * c.v2_gain_uv as int / SAMPLES as int
}

/// Pack voltage as the kernel sees it
pub open(crate) spec fn spec_v_mv(r: Raw, c: Config) -> int {
    if r.v1_sum >= SUM_SAT {
        V_SAT_MV as int
    } else if spec_v1_uv(r, c) > spec_v2_uv(r, c) {
        (spec_v1_uv(r, c) - spec_v2_uv(r, c)) / 1000
    } else {
        0
    }
}

/// The shunt channel less the ADC's offset (VC-3).  The current must read
/// zero when none flows: the probe and the no-current monitor compare it
/// with 5 mA, a few counts.  The voltage channel needs no such correction:
/// it is calibrated at its operating point (CFG-009), where the offset
/// becomes part of the gain.
pub open(crate) spec fn spec_i_sum(r: Raw) -> int {
    if r.zero_sum < r.v2_sum { r.v2_sum - r.zero_sum } else { 0 }
}

pub open(crate) spec fn spec_i_uv(r: Raw, c: Config) -> int {
    spec_i_sum(r) * c.v2_gain_uv as int / SAMPLES as int
}

/// Charge current as the kernel sees it
pub open(crate) spec fn spec_i_ma(r: Raw, c: Config) -> int {
    if r.v2_sum >= SUM_SAT {
        I_SAT_MA as int
    } else {
        spec_i_uv(r, c) / c.shunt_mohm as int
    }
}

pub open(crate) spec fn spec_adc_ok(r: Raw) -> bool {
    r.gnd <= GND_MAX && BANDGAP_MIN <= r.bandgap <= BANDGAP_MAX && r.zero_sum <= ZERO_SUM_MAX
}

pub open(crate) spec fn spec_ntc_ok(r: Raw) -> bool {
    NTC_MIN_OK <= r.ntc <= NTC_MAX_OK
}

fn mul_u16(a: u16, b: u32, bmax: u32) -> (r: u32)
    requires b <= bmax, bmax <= 65_535,
    ensures r as int == a as int * b as int,
{
    proof {
        assert(a as int * b as int <= 65_535 * 65_535) by (nonlinear_arith)
            requires a <= 65_535, b <= 65_535;
    }
    a as u32 * b
}

/// NTC counts to 0.1 degC by linear interpolation in NTC_TABLE, clamped to
/// the table's range
fn ntc_to_dc(x: u16) -> (t: i16)
    ensures -300 <= t <= 900,
{
    let mut k: usize = 0;
    while k + 1 < NTC_N && x < NTC_TABLE[k + 1]
        invariant
            k + 1 <= NTC_N,
        decreases NTC_N - k,
    {
        k = k + 1;
    }
    if k + 1 >= NTC_N {
        return 900;
    }
    let hi = NTC_TABLE[k];
    let lo = NTC_TABLE[k + 1];
    // Segment k covers T0 + 5k .. T0 + 5(k+1) degC, counts hi .. lo
    let base: i32 = NTC_T0_DC as i32 + NTC_STEP_DC as i32 * k as i32;
    let t: i32 = if x >= hi {
        base
    } else if hi > lo {
        base + ((hi - x) as i32 * NTC_STEP_DC as i32) / ((hi - lo) as i32)
    } else {
        base
    };
    if t < -300 {
        -300
    } else if t > 900 {
        900
    } else {
        t as i16
    }
}

/// What [`convert`] produces.  (A predicate, not the fields themselves in
/// `convert`'s postcondition: the fields are private to the crate, so that
/// only `convert` can make a `Meas`.)
pub open(crate) spec fn convert_ok(r: Raw, c: Config, m: Meas) -> bool {
    &&& m.v_mv as int == spec_v_mv(r, c)
    &&& m.i_ma as int == spec_i_ma(r, c)
    &&& m.adc_ok == spec_adc_ok(r)
    &&& m.ntc_ok == spec_ntc_ok(r)
    &&& m.gate_high == r.gate_high
}

/// The only way to make a [`Meas`]
pub fn convert(r: &Raw, cfg: &ValidConfig) -> (m: Meas)
    ensures
        convert_ok(*r, cfg.spec_cfg(), m),
{
    let c = cfg.get();
    let v1_uv = mul_u16(r.v1_sum, c.v1_gain_uv, 21_430) / (SAMPLES as u32);
    let v2_uv = mul_u16(r.v2_sum, c.v2_gain_uv, 1_128) / (SAMPLES as u32);
    let i_sum: u16 = if r.zero_sum < r.v2_sum { r.v2_sum - r.zero_sum } else { 0 };
    let i_uv = mul_u16(i_sum, c.v2_gain_uv, 1_128) / (SAMPLES as u32);
    proof {
        // The offset-corrected current never exceeds the uncorrected one
        assert(i_sum as int * c.v2_gain_uv as int <= r.v2_sum as int * c.v2_gain_uv as int)
            by (nonlinear_arith)
            requires i_sum <= r.v2_sum;
        lemma_div_is_ordered(i_sum as int * c.v2_gain_uv as int,
                             r.v2_sum as int * c.v2_gain_uv as int, 16int);
        assert(i_uv <= v2_uv);
        assert(i_uv as int == spec_i_uv(*r, *c));
    }
    proof {
        assert(r.v1_sum as int * c.v1_gain_uv as int <= 65_535 * 21_430) by (nonlinear_arith)
            requires c.v1_gain_uv <= 21_430;
        assert(r.v2_sum as int * c.v2_gain_uv as int <= 65_535 * 1_128) by (nonlinear_arith)
            requires c.v2_gain_uv <= 1_128;
    }
    proof {
        // Below saturation: v1 < 16320 x 21430 / 16 uV, v2 < 16320 x 1128 / 16 uV
        if r.v1_sum < SUM_SAT {
            assert(r.v1_sum as int * c.v1_gain_uv as int <= 16_320 * 21_430) by (nonlinear_arith)
                requires r.v1_sum < 16_320, c.v1_gain_uv <= 21_430;
        }
        if r.v2_sum < SUM_SAT {
            assert(r.v2_sum as int * c.v2_gain_uv as int <= 16_320 * 1_128) by (nonlinear_arith)
                requires r.v2_sum < 16_320, c.v2_gain_uv <= 1_128;
        }
    }
    proof {
        // The values the spec names, and the ranges that make the casts
        // below exact: v1 < 21.86 V, v2 < 1.151 V, and with a shunt of at
        // least 450 mohm (cfg_valid) the current stays below 2.6 A
        assert(v1_uv as int == spec_v1_uv(*r, *c));
        assert(v2_uv as int == spec_v2_uv(*r, *c));
        if r.v1_sum < SUM_SAT {
            lemma_div_is_ordered(r.v1_sum as int * c.v1_gain_uv as int, 349_737_600int, 16int);
            assert(v1_uv <= 21_858_600);
        }
        if r.v2_sum < SUM_SAT {
            assert(v2_uv <= 1_150_560);
            assert(i_uv <= 1_150_560);
            lemma_div_is_ordered_by_denominator(i_uv as int, 450, c.shunt_mohm as int);
            assert(i_uv as int / c.shunt_mohm as int <= 2_557);
        }
    }
    let v_mv: u16 = if r.v1_sum >= SUM_SAT {
        V_SAT_MV
    } else if v1_uv > v2_uv {
        ((v1_uv - v2_uv) / 1000) as u16
    } else {
        0
    };
    let i_ma: u16 = if r.v2_sum >= SUM_SAT {
        I_SAT_MA
    } else {
        (i_uv / (c.shunt_mohm as u32)) as u16
    };
    let ntc_ok = NTC_MIN_OK <= r.ntc && r.ntc <= NTC_MAX_OK;
    let t_dc = if ntc_ok { ntc_to_dc(r.ntc) } else { 250 };
    let adc_ok = r.gnd <= GND_MAX && BANDGAP_MIN <= r.bandgap && r.bandgap <= BANDGAP_MAX
        && r.zero_sum <= ZERO_SUM_MAX;
    Meas { v_mv, i_ma, t_dc, ntc_ok, adc_ok, gate_high: r.gate_high }
}

} // verus!
