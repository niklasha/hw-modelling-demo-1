//! Charge profile and calibration, and the one validating function every
//! change goes through (CFG-001, CFG-002, CFG-003, CFG-009).
//!
//! A [`ValidConfig`] can only be made by [`ValidConfig::new`], which runs
//! the validation; its type invariant is `cfg_valid`.  The safety kernel
//! takes a `&ValidConfig`, so no caller, verified or not, can run it on a
//! profile outside the hard limits.

use crate::limits::*;
use crate::prelude::*;

verus! {

/// Profile and calibration as stored in EEPROM.  Voltages are per cell.
/// `repr(C)`: fields in declaration order.  On AVR every type has 1-byte
/// alignment, so this is also the byte layout tests/test_vcharge_replay.py
/// captures from the running image and replay.rs decodes.
#[derive(Clone, Copy)]
#[repr(C)]
pub struct Config {
    pub chemistry: Chemistry,
    /// N, series cells
    pub cells: u8,
    /// C_nom, mAh
    pub c_nom_mah: u16,
    /// I_chg, I_pre, I_term, mA
    pub i_chg_ma: u16,
    pub i_pre_ma: u16,
    pub i_term_ma: u16,
    /// Cell datasheet: maximum continuous charge current, mA
    pub i_cell_max_ma: u16,
    /// Cell datasheet: maximum pulse charge current, mA (0: not specified)
    pub i_pulse_max_ma: u16,
    /// V_chg, V_pre, V_rechg per cell, mV
    pub v_chg_mv: u16,
    pub v_pre_mv: u16,
    pub v_rechg_mv: u16,
    /// Charging window and JEITA regions (SAF-010, SAF-011), 0.1 degC:
    /// below t_cool half current, above t_warm V_chg - 0.1 V
    pub t_min_dc: i16,
    pub t_cool_dc: i16,
    pub t_warm_dc: i16,
    pub t_max_dc: i16,
    /// dT/dt_max (SAF-012), 0.1 degC per minute
    pub dtdt_max_dc_min: u16,
    /// t_chg_max (SAF-009), t_pre_max (SAF-005), t_rechg_min (BAT-009), s
    pub t_chg_max_s: u32,
    pub t_pre_max_s: u16,
    pub t_rechg_min_s: u32,
    /// Calibration (CFG-009): uV per ADC count on B+ (ADC0) and on the
    /// shunt (ADC1), and the shunt resistance in milliohm
    pub v1_gain_uv: u32,
    pub v2_gain_uv: u32,
    pub shunt_mohm: u16,
}

/// The parameter a rejected configuration failed on (CFG-002)
#[derive(Clone, Copy, Debug)]
pub enum CfgError {
    Cells,
    Capacity,
    VoltageOrder,
    CurrentOrder,
    CellCurrent,
    PrechargeCurrent,
    PulseCurrent,
    TemperatureWindow,
    HeatingRate,
    ChargeTime,
    PrechargeTime,
    RechargeTime,
    CalibrationV1,
    CalibrationV2,
    Shunt,
}

/// SAF-014 / SYS-006 with the reference topology: every cell sees pulses of
/// I_HW_PULSE_MA.  Either the cell's pulse rating covers them, or, where
/// the datasheet gives none, the RMS current sqrt(I_chg x I_pulse) stays
/// within the continuous rating.
pub open(crate) spec fn pulse_ok(c: Config) -> bool {
    if c.i_pulse_max_ma != 0 {
        c.i_pulse_max_ma as int >= I_HW_PULSE_MA as int
    } else {
        c.i_chg_ma as int * I_HW_PULSE_MA as int <= c.i_cell_max_ma as int * c.i_cell_max_ma as int
    }
}

/// CFG-002, CFG-003, CFG-009: the configuration the kernel may run with
pub open(crate) spec fn cfg_valid(c: Config) -> bool {
    let l = spec_chem_limits(c.chemistry);
    &&& 1 <= c.cells <= N_MAX
    &&& 100 <= c.c_nom_mah <= 10_000
    // V_dead < V_pre < V_rechg < V_chg <= V_chg,max  (< V_lim)
    &&& l.v_dead_mv < c.v_pre_mv
    &&& c.v_pre_mv < c.v_rechg_mv
    &&& c.v_rechg_mv < c.v_chg_mv
    &&& c.v_chg_mv <= l.v_chg_max_mv
    // I_term < I_pre <= I_chg
    &&& I_TERM_MIN_MA <= c.i_term_ma
    &&& c.i_term_ma < c.i_pre_ma
    &&& c.i_pre_ma <= c.i_chg_ma
    // I_chg within both the cell's and the hardware's maximum
    &&& c.i_chg_ma <= c.i_cell_max_ma
    &&& c.i_chg_ma <= I_HW_MAX_MA
    // pre-charge at most 0.1 C
    &&& c.i_pre_ma as int * 10 <= c.c_nom_mah as int
    &&& pulse_ok(c)
    &&& l.t_min_dc <= c.t_min_dc
    &&& c.t_min_dc <= c.t_cool_dc
    &&& c.t_cool_dc <= c.t_warm_dc
    &&& c.t_warm_dc <= c.t_max_dc
    &&& c.t_max_dc <= l.t_max_dc
    &&& c.t_min_dc < c.t_max_dc
    &&& 1 <= c.dtdt_max_dc_min <= 100
    &&& 600 <= c.t_chg_max_s <= T_CHG_MAX_HW_S
    &&& 60 <= c.t_pre_max_s <= T_PRE_MAX_HW_S
    &&& c.t_rechg_min_s <= T_RECHG_MIN_HW_S
    // CFG-009: within 5 % of the nominal gain
    &&& 19_390 <= c.v1_gain_uv <= 21_430
    &&& 1_020 <= c.v2_gain_uv <= 1_128
    &&& 450 <= c.shunt_mohm <= 550
}

fn check_pulse(c: &Config) -> (r: bool)
    requires c.i_chg_ma <= I_HW_MAX_MA,
    ensures r == pulse_ok(*c),
{
    if c.i_pulse_max_ma != 0 {
        c.i_pulse_max_ma as u32 >= I_HW_PULSE_MA
    } else {
        // 1800 x 3330 and 65535^2 both fit in u32
        let lhs = c.i_chg_ma as u32 * I_HW_PULSE_MA;
        let m = c.i_cell_max_ma as u32;
        proof {
            assert(m * m <= 65535 * 65535) by (nonlinear_arith) requires m <= 65535;
        }
        lhs <= m * m
    }
}

/// The one validating function (CFG-001).  Rejects the whole change and
/// names the first parameter that fails (CFG-002).
pub fn validate(c: &Config) -> (r: Result<(), CfgError>)
    ensures
        match r {
            Ok(_) => cfg_valid(*c),
            Err(_) => !cfg_valid(*c),
        },
{
    let l = chem_limits(c.chemistry);
    if !(1 <= c.cells && c.cells <= N_MAX) {
        return Err(CfgError::Cells);
    }
    if !(100 <= c.c_nom_mah && c.c_nom_mah <= 10_000) {
        return Err(CfgError::Capacity);
    }
    if !(l.v_dead_mv < c.v_pre_mv && c.v_pre_mv < c.v_rechg_mv && c.v_rechg_mv < c.v_chg_mv
        && c.v_chg_mv <= l.v_chg_max_mv) {
        return Err(CfgError::VoltageOrder);
    }
    if !(I_TERM_MIN_MA <= c.i_term_ma && c.i_term_ma < c.i_pre_ma && c.i_pre_ma <= c.i_chg_ma) {
        return Err(CfgError::CurrentOrder);
    }
    if !(c.i_chg_ma <= c.i_cell_max_ma && c.i_chg_ma <= I_HW_MAX_MA) {
        return Err(CfgError::CellCurrent);
    }
    if !(c.i_pre_ma as u32 * 10 <= c.c_nom_mah as u32) {
        return Err(CfgError::PrechargeCurrent);
    }
    if !check_pulse(c) {
        return Err(CfgError::PulseCurrent);
    }
    if !(l.t_min_dc <= c.t_min_dc && c.t_min_dc <= c.t_cool_dc && c.t_cool_dc <= c.t_warm_dc
        && c.t_warm_dc <= c.t_max_dc && c.t_max_dc <= l.t_max_dc && c.t_min_dc < c.t_max_dc) {
        return Err(CfgError::TemperatureWindow);
    }
    if !(1 <= c.dtdt_max_dc_min && c.dtdt_max_dc_min <= 100) {
        return Err(CfgError::HeatingRate);
    }
    if !(600 <= c.t_chg_max_s && c.t_chg_max_s <= T_CHG_MAX_HW_S) {
        return Err(CfgError::ChargeTime);
    }
    if !(60 <= c.t_pre_max_s && c.t_pre_max_s <= T_PRE_MAX_HW_S) {
        return Err(CfgError::PrechargeTime);
    }
    if !(c.t_rechg_min_s <= T_RECHG_MIN_HW_S) {
        return Err(CfgError::RechargeTime);
    }
    if !(19_390 <= c.v1_gain_uv && c.v1_gain_uv <= 21_430) {
        return Err(CfgError::CalibrationV1);
    }
    if !(1_020 <= c.v2_gain_uv && c.v2_gain_uv <= 1_128) {
        return Err(CfgError::CalibrationV2);
    }
    if !(450 <= c.shunt_mohm && c.shunt_mohm <= 550) {
        return Err(CfgError::Shunt);
    }
    Ok(())
}

/// A configuration that has passed [`validate`].  The field is private, so
/// [`ValidConfig::new`] is the only way to make one.
#[repr(transparent)]
pub struct ValidConfig {
    cfg: Config,
}

impl ValidConfig {
    #[verifier::type_invariant]
    spec fn inv(self) -> bool {
        cfg_valid(self.cfg)
    }

    pub closed spec fn spec_cfg(self) -> Config {
        self.cfg
    }

    pub fn new(c: Config) -> (r: Result<ValidConfig, CfgError>)
        ensures
            match r {
                Ok(v) => v.spec_cfg() == c && cfg_valid(c),
                Err(_) => !cfg_valid(c),
            },
    {
        match validate(&c) {
            Ok(_) => Ok(ValidConfig { cfg: c }),
            Err(e) => Err(e),
        }
    }

    pub fn get(&self) -> (r: &Config)
        ensures
            *r == self.spec_cfg(),
            cfg_valid(*r),
    {
        proof {
            use_type_invariant(self);
        }
        &self.cfg
    }
}

/// Factory profile (CFG-005): one NMC 18650 cell of at least 2500 mAh,
/// 0.4 C, the smallest pack the reference product is sold for.
pub fn factory_default() -> (r: Config)
    ensures cfg_valid(r),
{
    Config {
        chemistry: Chemistry::Nmc,
        cells: 1,
        c_nom_mah: 2500,
        i_chg_ma: 1000,
        i_pre_ma: 200,
        i_term_ma: 100,
        i_cell_max_ma: 2500,
        i_pulse_max_ma: 5000,
        v_chg_mv: 4200,
        v_pre_mv: 2800,
        v_rechg_mv: 4100,
        t_min_dc: 0,
        t_cool_dc: 100,
        t_warm_dc: 450,
        t_max_dc: 450,
        dtdt_max_dc_min: 20,
        t_chg_max_s: 14_400,
        t_pre_max_s: 1800,
        t_rechg_min_s: 86_400,
        v1_gain_uv: V1_GAIN_NOM_UV,
        v2_gain_uv: V2_GAIN_NOM_UV,
        shunt_mohm: SHUNT_NOM_MOHM,
    }
}

} // verus!
