//! Compiled-in hard limits (CFG-003).
//!
//! Per chemistry and per hardware variant.  No configuration can change
//! them: `config::cfg_valid` only accepts profiles inside these limits, and
//! the safety kernel re-derives every threshold from them.
//!
//! Units are integer engineering units (CFG-013): mV, mA, mAh, ms, s and
//! 0.1 °C ("dC").

use crate::prelude::*;

verus! {

// ---------------------------------------------------------------------------
// Chemistries (Battery handling table of the requirements specification)
// ---------------------------------------------------------------------------

#[derive(Clone, Copy)]
pub enum Chemistry {
    Nmc,
    Lco,
    Lfp,
    Lto,
}

/// Hard limits of one chemistry, per cell
#[derive(Clone, Copy)]
pub struct ChemLimits {
    /// Highest charge voltage a profile may select (typical V_chg)
    pub v_chg_max_mv: u16,
    /// Hard limit V_lim: no cell above it at any time (SAF-002)
    pub v_lim_mv: u16,
    /// V_dead: a pack that has been below N x V_dead is never charged (SAF-006)
    pub v_dead_mv: u16,
    /// Charging temperature window the profile must stay inside (SAF-010)
    pub t_min_dc: i16,
    pub t_max_dc: i16,
}

/// LTO's lowest charging temperature, -20 degC (a named constant: in spec
/// code a negated literal is an `int`, not an `i16`)
pub const LTO_T_MIN_DC: i16 = -200;

pub open spec fn spec_chem_limits(c: Chemistry) -> ChemLimits {
    match c {
        Chemistry::Nmc => ChemLimits { v_chg_max_mv: 4200, v_lim_mv: 4250, v_dead_mv: 2000, t_min_dc: 0, t_max_dc: 450 },
        Chemistry::Lco => ChemLimits { v_chg_max_mv: 4200, v_lim_mv: 4250, v_dead_mv: 2500, t_min_dc: 0, t_max_dc: 450 },
        Chemistry::Lfp => ChemLimits { v_chg_max_mv: 3600, v_lim_mv: 3650, v_dead_mv: 2000, t_min_dc: 0, t_max_dc: 450 },
        Chemistry::Lto => ChemLimits { v_chg_max_mv: 2700, v_lim_mv: 2800, v_dead_mv: 1500, t_min_dc: LTO_T_MIN_DC, t_max_dc: 550 },
    }
}

pub fn chem_limits(c: Chemistry) -> (r: ChemLimits)
    ensures r == spec_chem_limits(c),
{
    match c {
        Chemistry::Nmc => ChemLimits { v_chg_max_mv: 4200, v_lim_mv: 4250, v_dead_mv: 2000, t_min_dc: 0, t_max_dc: 450 },
        Chemistry::Lco => ChemLimits { v_chg_max_mv: 4200, v_lim_mv: 4250, v_dead_mv: 2500, t_min_dc: 0, t_max_dc: 450 },
        Chemistry::Lfp => ChemLimits { v_chg_max_mv: 3600, v_lim_mv: 3650, v_dead_mv: 2000, t_min_dc: 0, t_max_dc: 450 },
        Chemistry::Lto => ChemLimits { v_chg_max_mv: 2700, v_lim_mv: 2800, v_dead_mv: 1500, t_min_dc: LTO_T_MIN_DC, t_max_dc: 550 },
    }
}

// ---------------------------------------------------------------------------
// Hardware variant: li-charger board (19.5 V / 3.33 A adapter, 0.5 ohm shunt)
// ---------------------------------------------------------------------------

/// Highest series cell count the variant supports
pub const N_MAX: u8 = 4;
/// Highest average charge current.  The kernel cuts the gate at 1.2 x the
/// target, and that must stay inside the current channel's range (1.1 V /
/// 0.5 ohm = 2.2 A): 1.2 x 1800 = 2160 mA.
pub const I_HW_MAX_MA: u16 = 1800;
/// Current during each PWM on-time: the adapter's current limit.  With no
/// inductor every cell sees pulses of this height (SYS-006, SAF-014).
pub const I_HW_PULSE_MA: u32 = 3330;
/// Longest charge session any profile may allow (SAF-009)
pub const T_CHG_MAX_HW_S: u32 = 86_400;
/// Longest pre-charge any profile may allow (SAF-005)
pub const T_PRE_MAX_HW_S: u16 = 1800;
/// Longest t_rechg_min (BAT-009): seven days
pub const T_RECHG_MIN_HW_S: u32 = 604_800;
/// Smallest termination current the current channel resolves to 10 %
/// (SYS-005: 2.15 mA per count, 16 samples averaged)
pub const I_TERM_MIN_MA: u16 = 10;

/// Nominal calibration: 1.1 V / 1024 counts x 190k/10k divider
pub const V1_GAIN_NOM_UV: u32 = 20_410;
/// Nominal calibration: 1.1 V / 1024 counts on the shunt channel
pub const V2_GAIN_NOM_UV: u32 = 1_074;
/// Nominal shunt: 0.5 ohm
pub const SHUNT_NOM_MOHM: u16 = 500;

// ---------------------------------------------------------------------------
// Safety kernel timing and thresholds
// ---------------------------------------------------------------------------

/// Control period (PRF-001: measure at least every 10 ms)
pub const CYCLE_MS: u16 = 10;
/// Long millisecond counters saturate here (23 days)
pub const MS_CAP: u32 = 2_000_000_000;
/// Debounce timers are 16 bit and saturate here (65 s), above every
/// threshold they are compared with
pub const DEB_CAP: u16 = 65_000;
/// Margin below V_lim, per cell, at which the gate is cut.  It covers the
/// measurement uncertainty that SYS-004 allows (0.5 % of 4.25 V = 21 mV);
/// formal/z3/measurement_chain.py proves it sufficient.
pub const GUARD_MV_PER_CELL: u16 = 25;
/// Pack voltage below which, with the gate off, no pack is present
pub const V_ABSENT_MV: u16 = 500;
/// A pack absent this long has been removed: the next one inherits
/// nothing (BAT-005, 500 ms reaction)
pub const REMOVAL_MS: u16 = 200;
/// A pack absent this long clears latched battery faults (FLT-003)
pub const CLEAR_MS: u16 = 2000;
/// Readings in the start window needed before charging (SAF-001): spread
/// over at least WINDOW_MS
pub const WINDOW_MS: u16 = 1000;
/// What `window_ms` must reach for that.  It counts CYCLE_MS per
/// in-window reading, so k readings give k x CYCLE_MS but span only
/// (k - 1) x CYCLE_MS.  (Requiring window_ms >= WINDOW_MS let 100
/// readings over 990 ms through; the safety suite's oracle measured the
/// gate on 994..999 ms after insertion.)
pub const WINDOW_COUNT_MS: u16 = WINDOW_MS + CYCLE_MS;
/// Over-voltage persisting this long latches a fault (fault table: 100 ms)
pub const OV_LATCH_MS: u16 = 100;
/// Over-current persisting this long with the gate on latches a fault
pub const OC_LATCH_MS: u16 = 100;
/// Output short: below N x V_dead with at least this current flowing
pub const I_SHORT_MA: u16 = 50;
/// No current where the board must deliver some: power path open,
/// protection tripped (SAF-015), pack removed while charging (BAT-005),
/// supply below the pack, or a sense chain reading 0 (SAF-016).  With the
/// gate at DUTY_OC or more, less than I_OPEN_MA flowing for NOI_LATCH_MS.
///
/// Every gate pulse carries the on-current, at least about 1.9 A into a
/// 4S pack at 16.8 V from the 19.5 V adapter and 3.33 A below that, so
/// at 16/1024 a present pack draws 30 mA or more: 6 x I_OPEN_MA.  (At
/// 256/1024 and 1 s, as first written, a pack pulled during pre-charge
/// or CV was never noticed, and removal took over 0.5 s: safety suite.)
/// 300 ms keeps removal inside its 500 ms reaction time.
pub const DUTY_OC: u16 = 16;
pub const I_OPEN_MA: u16 = 5;
pub const NOI_LATCH_MS: u16 = 300;
/// Pass element stuck on (FLT-004): current above I_LEAK_MA after the gate
/// has been off OFF_SETTLE_MS, for LEAK_LATCH_MS
pub const OFF_SETTLE_MS: u16 = 50;
pub const I_LEAK_MA: u16 = 20;
pub const LEAK_LATCH_MS: u16 = 1000;
/// Gate pin reads high while commanded off this long (FSW-011)
pub const GATE_LATCH_MS: u16 = 20;
/// Sense chain implausible (FLT-005) this long latches a fault
pub const ADC_LATCH_MS: u16 = 1000;
/// Current-sense probe (SAF-016, FLT-005): after PROBE_PERIOD_MS of
/// continuous gate-on time the gate is off for one cycle, and the next
/// measurement must read below I_OPEN_MA.  A frozen input (R5 open: ADC1
/// holds its last value) keeps reading the charge current.  PROBE_LATCH
/// failed probes in a row latch a sense-chain fault: at most
/// PROBE_LATCH x (PROBE_PERIOD_MS + CYCLE_MS) + CYCLE_MS = 830 ms after
/// the input froze, inside the 1 s reaction time.  The A1 filter's time
/// constant is about 1 ms and the gate has been off 6 ms or more when
/// the current channel is sampled, so a working input reads near zero.
/// One cycle in 41 without charge costs 2.4 % of the charge rate.  After
/// a probe the duty may not rise until the current reads back what it read
/// before the probe, nor after a failed probe until one passes
/// (`spec::probe_capped`).
pub const PROBE_PERIOD_MS: u16 = 400;
pub const PROBE_LATCH: u16 = 2;
/// Temperature sensor open or shorted (SAF-013) this long latches a fault
pub const NTC_LATCH_MS: u16 = 1000;
/// Above T_chg_max + 10 K (SAF-013) this long latches a fault
pub const OT_MARGIN_DC: i16 = 100;
pub const OT_LATCH_MS: u16 = 1000;
/// Below N x V_dead with a pack present this long: damaged (SAF-006)
pub const DEAD_LATCH_MS: u16 = 1000;
/// Estimated pulse above 1.25 x I_pulse this long latches (SAF-014)
pub const PULSE_LATCH_MS: u16 = 30;
pub const PULSE_MIN_DUTY: u16 = 8;
/// Termination: in the CV band at or below I_term for TERM_MS (SAF-007,
/// PRF-005 allows 30 s)
pub const TERM_MS: u16 = 5000;
pub const CV_BAND_MV_PER_CELL: u16 = 20;
/// At rest below N x V_rechg this long starts a top-up (SAF-008)
pub const RECHG_MS: u16 = 1000;
/// CV current more than 20 % above its minimum for RISE_MS (BAT-010)
pub const RISE_MS: u16 = 60_000;
/// The CV minimum is taken only after the gate has been on this long: a
/// session starting (or resuming) on a nearly full cell reaches the CV band
/// while the regulator is still ramping, and that current is no minimum
pub const CV_SETTLE_MS: u16 = 1000;
pub const RISE_MARGIN_MA: u16 = 10;
/// Heating rate is measured over windows of this length (SAF-012)
pub const TREF_MS: u16 = 10_000;
/// JEITA regions (SAF-011): voltage reduction per cell above t_warm
pub const WARM_DV_MV_PER_CELL: u16 = 100;

/// PWM: Timer1 fast PWM, TOP = 1023; duty is in 1/1024
pub const DUTY_ONE: u16 = 1024;
/// Highest duty the regulator may command
pub const DUTY_MAX: u16 = 1000;
/// Fastest duty increase per cycle (0 to DUTY_MAX in 320 ms)
pub const MAX_UP: u16 = 32;

} // verus!
