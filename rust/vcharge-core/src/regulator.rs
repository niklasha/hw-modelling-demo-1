//! CC/CV regulator: proposes the next duty cycle.
//!
//! Not trusted.  Its only proof obligations are those Verus checks for all
//! code: no overflow, no panic.  Whatever it proposes, `Kernel::guard`
//! clamps into the safety envelope of `spec::may_energize` and
//! `spec::duty_ok`, so tuning it cannot break a safety property.
//!
//! The plant: with no inductor the average current is the on-current
//! (adapter limit or headroom over the cell EMF) times the duty, so it is
//! nearly proportional to the duty.  The current loop steps straight
//! towards duty x target / measured, damped by half; the voltage loop
//! trims in small steps.

use crate::config::*;
use crate::limits::*;
use crate::meas::*;
use crate::prelude::*;

verus! {

pub fn propose(c: &Config, pv_pre: u16, pv_chg: u16, warm_dv: u16, m: &Meas, pd: u16) -> u16 {
    proof {
        use_type_invariant(m);
    }
    let i = m.i_ma as u32;
    let v = m.v_mv as u32;
    let icc: u32 = if m.t_dc < c.t_cool_dc { c.i_chg_ma as u32 / 2 } else { c.i_chg_ma as u32 };
    let it: u32 = if v < pv_pre as u32 && (c.i_pre_ma as u32) < icc { c.i_pre_ma as u32 } else { icc };
    let vt: u32 = if m.t_dc > c.t_warm_dc && warm_dv < pv_chg { (pv_chg - warm_dv) as u32 } else { pv_chg as u32 };
    let d: u32 = if pd > DUTY_MAX { DUTY_MAX as u32 } else { pd as u32 };
    // Hold bands: about 3 % of the current target, 3 mV per cell
    let i_wnd: u32 = it / 32 + 2;
    let v_wnd: u32 = vt / 1400 + 1;
    let nd: u32 = if (i > it || v > vt) && d > 0 {
        let mut x = d;
        if i > it {
            // Proportional cut: duty x target / measured, at least one step
            proof {
                assert(d as int * it as int <= 1000 * 65_535) by (nonlinear_arith)
                    requires d <= 1000, it <= 65_535;
            }
            x = d * it / i;
        }
        if v > vt {
            let cut = if d / 16 > 1 { d / 16 } else { 1 };
            let y = if d > cut { d - cut } else { 0 };
            if y < x {
                x = y;
            }
        }
        if x >= d { d - 1 } else { x }
    } else if i < I_OPEN_MA as u32 && d >= DUTY_OC as u32 {
        // No current where there must be some: a fault the kernel latches
        // within NOI_LATCH_MS.  If the sense chain is what failed, current
        // still flows unmeasured, so fall back to DUTY_OC, the least duty
        // that keeps the monitor armed (about 50 mA).  (Holding the last
        // duty instead let a shorted shunt in pre-charge average 0.2 % over
        // I_pre + 5 % in one safety-suite run.)
        DUTY_OC as u32
    } else if i + i_wnd < it && v + v_wnd < vt && it >= i_wnd {
        let up: u32 = if v + 4 * v_wnd >= vt {
            // Near CV: creep
            1
        } else if i >= 20 && d > 0 {
            proof {
                assert(d as int * it as int <= 1000 * 65_535) by (nonlinear_arith)
                    requires d <= 1000, it <= 65_535;
            }
            let ideal = d * it / i;
            let half = if ideal > d { (ideal - d) / 2 } else { 0 };
            if half < 1 { 1 } else if half > MAX_UP as u32 { MAX_UP as u32 } else { half }
        } else {
            // Current too small to measure well: start gently
            2
        };
        if d + up > DUTY_MAX as u32 { DUTY_MAX as u32 } else { d + up }
    } else {
        d
    };
    nd as u16
}

} // verus!
