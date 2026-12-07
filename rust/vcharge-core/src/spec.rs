//! The formal specification of the safety kernel.
//!
//! Two layers, both checked by Verus (Z3):
//!
//! 1. **The safety automaton** (`stage_*`, `next_state`): the kernel state is
//!    a set of monitors, each a summary of the measurement history or of the
//!    kernel's own past output (how long the pack has been inside the start
//!    window, how long since termination, which fault was latched first...).
//!    Their update rules are spelled out here, so the implementation has no
//!    freedom in them.  The one free choice is the duty cycle.
//! 2. **The requirements** (`req_*`): one predicate per requirement of the
//!    specification document (SAF-, FLT-, BAT-, UI-), stated over the
//!    measurements, the monitors and the duty.  `step_ok` is their
//!    conjunction.
//!
//! `kernel::Kernel::step` is proved to produce exactly `next_state` and to
//! meet every `req_*`, for every configuration that passed validation,
//! every measurement, every command and every reachable or unreachable
//! prior state.  The regulator that proposes the duty cycle is not trusted:
//! the guard clamps whatever it proposes into the envelope below.
//!
//! All thresholds are integers in mV, mA, ms and 0.1 degC.  Pack voltages are
//! "pv_*", per-cell profile values times N.

use crate::config::*;
use crate::limits::*;
use crate::meas::*;
use crate::prelude::*;

verus! {

// ===========================================================================
// Faults, classes, commands
// ===========================================================================

#[derive(Clone, Copy, Debug)]
pub enum Fault {
    // Battery class: cleared once the pack has been absent CLEAR_MS (FLT-003)
    OverVoltage,
    OverCurrent,
    OutputShort,
    NoCurrent,
    PrechargeTimeout,
    DamagedPack,
    InternalShort,
    PulseCurrent,
    ThermalRate,
    SessionLimit,
    // Temperature class: cleared once the pack has been absent CLEAR_MS and
    // the temperature is back in range (SAF-013)
    OverTemperature,
    TempSensor,
    // Charger hardware class: cleared only by service (FLT-004) or by a
    // power cycle for the sense chain (fault table)
    FetStuck,
    SenseChain,
    GateReadback,
}

#[derive(Clone, Copy)]
pub enum FaultClass {
    Battery,
    Temperature,
    Hardware,
}

pub open(crate) spec fn fault_class(f: Fault) -> FaultClass {
    match f {
        Fault::OverTemperature | Fault::TempSensor => FaultClass::Temperature,
        Fault::FetStuck | Fault::SenseChain | Fault::GateReadback => FaultClass::Hardware,
        _ => FaultClass::Battery,
    }
}

/// User commands for this cycle (button or command line)
#[derive(Clone, Copy)]
pub struct Cmd {
    /// Stop charging (UI-006)
    pub stop: bool,
    /// Withdraw an earlier stop.  It cannot clear a fault or skip
    /// validation (UI-005).
    pub start: bool,
}

/// The kernel state: monitors and latches
/// `repr(C)`: fields in declaration order.  On AVR every type has 1-byte
/// alignment, so this is also the byte layout tests/test_vcharge_replay.py
/// captures from the running image and replay.rs decodes.
#[derive(Clone, Copy)]
#[repr(C)]
pub struct Kernel {
    /// Duty commanded in the previous cycle, so applied while `m` was taken
    pub(crate) prev_duty: u16,
    /// Continuous time the pack has been inside the start window (SAF-001)
    pub(crate) window_ms: u16,
    /// Continuous time no pack has been present (BAT-005, FLT-003)
    pub(crate) absent_ms: u16,
    /// Time charged below N x V_pre since insertion (SAF-005)
    pub(crate) pre_ms: u32,
    /// A charge session has started since insertion or the last top-up
    pub(crate) in_session: bool,
    /// Session time and charge (SAF-009); charge in mA*s plus mA*ms below 1 mA*s
    pub(crate) session_ms: u32,
    pub(crate) session_mas: u32,
    pub(crate) mas_frac: u16,
    /// Terminated on I_term (SAF-007); time since then (BAT-009)
    pub(crate) done: bool,
    pub(crate) full_ms: u32,
    /// Debounce of the termination condition
    pub(crate) term_ms: u16,
    /// Debounce of "at rest below N x V_rechg" (SAF-008)
    pub(crate) rechg_ms: u16,
    /// Lowest CV current this session, and time above 1.2 x it (BAT-010)
    pub(crate) i_min_cv: u16,
    pub(crate) rise_ms: u16,
    /// Continuous time the gate has been on, held through a probe's check
    /// cycle: the CV minimum is taken once the regulator has settled, not
    /// during its ramp-up (BAT-010)
    pub(crate) on_ms: u16,
    /// Temperature at the start of the current heating-rate window (SAF-012)
    pub(crate) t_ref_dc: i16,
    pub(crate) t_ref_ms: u16,
    /// Fault debounce timers (fault table, FLT-002)
    pub(crate) ov_ms: u16,
    pub(crate) oc_ms: u16,
    pub(crate) dead_ms: u16,
    pub(crate) noi_ms: u16,
    pub(crate) off_ms: u16,
    pub(crate) leak_ms: u16,
    pub(crate) gate_ms: u16,
    pub(crate) adc_bad_ms: u16,
    pub(crate) ntc_bad_ms: u16,
    pub(crate) ot_ms: u16,
    pub(crate) pulse_ms: u16,
    /// Current-sense probe (FLT-005): continuous gate-on time, the duty a
    /// probe interrupted (to resume at), failed probes in a row, the
    /// current measured before the probe (until it reads back)
    pub(crate) probe_ms: u16,
    pub(crate) probe_duty: u16,
    pub(crate) probe_fails: u16,
    pub(crate) probe_i: u16,
    /// The user stopped the charge (UI-006)
    pub(crate) stopped: bool,
    /// The first fault latched (FLT-008)
    pub(crate) fault: Option<Fault>,
}

pub const I_MIN_INIT: u16 = 0xFFFF;

// ===========================================================================
// Thresholds derived from a profile
// ===========================================================================

pub open(crate) spec fn ncells(c: Config) -> int { c.cells as int }
pub open(crate) spec fn lim(c: Config) -> ChemLimits { spec_chem_limits(c.chemistry) }

/// N x (V_lim - guard margin): the gate is off above this (SAF-002)
pub open(crate) spec fn pv_guard(c: Config) -> int {
    ncells(c) * (lim(c).v_lim_mv as int - GUARD_MV_PER_CELL as int)
}
pub open(crate) spec fn pv_dead(c: Config) -> int { ncells(c) * lim(c).v_dead_mv as int }
pub open(crate) spec fn pv_pre(c: Config) -> int { ncells(c) * c.v_pre_mv as int }
pub open(crate) spec fn pv_chg(c: Config) -> int { ncells(c) * c.v_chg_mv as int }
pub open(crate) spec fn pv_rechg(c: Config) -> int { ncells(c) * c.v_rechg_mv as int }

/// Lowest pack voltage of the start window: N x V_dead, and above anything
/// an (N-1)-cell pack can reach (BAT-002)
pub open(crate) spec fn pv_lo(c: Config) -> int {
    let short_pack = (ncells(c) - 1) * lim(c).v_lim_mv as int + 1;
    if ncells(c) >= 2 && short_pack > pv_dead(c) { short_pack } else { pv_dead(c) }
}

pub open(crate) spec fn t_chg_max_ms(c: Config) -> int { c.t_chg_max_s as int * 1000 }
pub open(crate) spec fn t_pre_max_ms(c: Config) -> int { c.t_pre_max_s as int * 1000 }
pub open(crate) spec fn t_rechg_min_ms(c: Config) -> int { c.t_rechg_min_s as int * 1000 }
/// 1.3 x C_nom in mA*s (SAF-009)
pub open(crate) spec fn q_max_mas(c: Config) -> int { c.c_nom_mah as int * 4680 }
/// Largest temperature rise per TREF_MS window, 0.1 degC (SAF-012)
pub open(crate) spec fn rate_lim_dc(c: Config) -> int {
    if c.dtdt_max_dc_min as int / 6 == 0 { 1 } else { c.dtdt_max_dc_min as int / 6 }
}

// ===========================================================================
// Conditions on one measurement
// ===========================================================================

/// The pack voltage is inside the start window and measurable (SAF-001,
/// SAF-002, SAF-016, BAT-002)
pub open(crate) spec fn in_window(c: Config, m: Meas) -> bool {
    m.adc_ok && pv_lo(c) <= m.v_mv as int && m.v_mv as int <= pv_guard(c)
}

/// Inside the charging temperature window with a working sensor (SAF-010)
pub open(crate) spec fn temp_ok(c: Config, m: Meas) -> bool {
    m.ntc_ok && c.t_min_dc <= m.t_dc && m.t_dc <= c.t_max_dc
}

/// No pack: gate off, nothing on the terminals (BAT-005)
pub open(crate) spec fn absent_now(s: Kernel, m: Meas) -> bool {
    s.prev_duty == 0 && m.adc_ok && m.v_mv < V_ABSENT_MV
}

/// Current limit outside pre-charge, halved below t_cool (SAF-011)
pub open(crate) spec fn i_cc(c: Config, m: Meas) -> int {
    if m.t_dc < c.t_cool_dc { c.i_chg_ma as int / 2 } else { c.i_chg_ma as int }
}

/// The current the charger may aim for now: I_pre below N x V_pre
/// (SAF-004), else I_chg with the JEITA reduction (SAF-003, SAF-011)
pub open(crate) spec fn i_target(c: Config, m: Meas) -> int {
    if (m.v_mv as int) < pv_pre(c) {
        if (c.i_pre_ma as int) < i_cc(c, m) { c.i_pre_ma as int } else { i_cc(c, m) }
    } else {
        i_cc(c, m)
    }
}

/// Above this measured current the gate is off at once
pub open(crate) spec fn i_hard(c: Config, m: Meas) -> int {
    i_target(c, m) + i_target(c, m) / 5
}

/// The voltage the charger may aim for now: N x V_chg, 0.1 V per cell less
/// above t_warm (SAF-011)
pub open(crate) spec fn v_target(c: Config, m: Meas) -> int {
    if m.t_dc > c.t_warm_dc {
        pv_chg(c) - ncells(c) * WARM_DV_MV_PER_CELL as int
    } else {
        pv_chg(c)
    }
}

/// Constant-voltage region: charging and within the CV band
pub open(crate) spec fn in_cv(c: Config, s: Kernel, m: Meas) -> bool {
    s.prev_duty > 0 && m.v_mv as int + ncells(c) * CV_BAND_MV_PER_CELL as int >= v_target(c, m)
}

/// At the CV target, for termination (SAF-007): the pack is within the CV
/// band of the target, measured and not stopped by the user.  Unlike
/// `in_cv` the gate need not have been on: at the end of CV the regulator
/// holds it off whenever the cell sits at the target, which is the
/// current falling below I_term in CV.  Requiring the gate on made
/// termination depend on the regulator never choosing duty 0 for 5 s,
/// and a full pack, which never gets a pulse, never terminated.
pub open(crate) spec fn at_cv(c: Config, a: Kernel, m: Meas) -> bool {
    m.adc_ok && !a.stopped && m.v_mv as int + ncells(c) * CV_BAND_MV_PER_CELL as int >= v_target(c, m)
}

/// A long timer (u32, saturating at MS_CAP) advanced by one cycle
pub open(crate) spec fn tick(a: u32) -> u32 {
    if a as int + CYCLE_MS as int >= MS_CAP as int { MS_CAP } else { (a as int + CYCLE_MS as int) as u32 }
}

/// A short timer (u16, saturating at DEB_CAP) advanced by one cycle
pub open(crate) spec fn tick16(a: u16) -> u16 {
    if a as int + CYCLE_MS as int >= DEB_CAP as int { DEB_CAP } else { (a as int + CYCLE_MS as int) as u16 }
}

/// A debounce timer: runs while `cond` holds, restarts from 0 otherwise
pub open(crate) spec fn deb(cond: bool, ms: u16) -> u16 {
    if cond { tick16(ms) } else { 0 }
}

/// A debounce timer on a charging condition: held, neither advanced nor
/// restarted, in a probe check cycle, whose measurement was taken with
/// the gate off and says nothing about charging
pub open(crate) spec fn deb_held(hold: bool, cond: bool, ms: u16) -> u16 {
    if hold { ms } else { deb(cond, ms) }
}

// ===========================================================================
// The current-sense probe (SAF-016, FLT-005)
// ===========================================================================
//
// A frozen current input (R5 open: ADC1 holds its last reading) looks
// plausible: the measured current stays where the regulator wants it.  So
// after PROBE_PERIOD_MS of continuous gate-on time the gate is off for one
// cycle (the probe), and the next cycle's measurement, taken with the gate
// off, must show the current gone (the check).  The check cycle then
// resumes at the duty the probe interrupted, and the duty may not rise
// until the current reads back where it was before the probe.

/// A probe is due: the gate has been on PROBE_PERIOD_MS without a break
pub open(crate) spec fn probe_due(mid: Kernel) -> bool {
    mid.probe_ms >= PROBE_PERIOD_MS
}

/// This cycle checks a probe: the previous cycle was one, so `m` was
/// taken with the gate off after a gate-on cycle
pub open(crate) spec fn probe_check(s: Kernel) -> bool {
    s.prev_duty == 0 && s.probe_ms >= PROBE_PERIOD_MS
}

/// The duty may not rise: after a probe the current has not read back yet
/// what it read before the probe (`probe_i`), or the last probe failed.
/// An input that froze while the probe switched the gate (the A1 filter
/// discharging or charging) holds a reading below the current, and on it
/// the regulator would raise the duty, and the real current with it,
/// every cycle until the probes latched the fault.  (Released within
/// 2 mA, the regulator raised the duty on a reading frozen 2 mA low and
/// the safety suite saw 0.119 A average in pre-charge at I_pre = 0.1 A.)
/// A working input reads the current back within a few cycles after the
/// check: the reading's noise is about 1 mA.  The next probe, failing,
/// replaces `probe_i` with the frozen reading; the failed count holds
/// the duty from there.
pub open(crate) spec fn probe_capped(s: Kernel, m: Meas) -> bool {
    &&& s.prev_duty > 0
    &&& (s.probe_fails > 0 || m.i_ma < s.probe_i)
}

/// The current or the voltage is above its target, where `duty_ok` makes
/// the duty fall
pub open(crate) spec fn above_target(c: Config, m: Meas) -> bool {
    m.i_ma as int > i_target(c, m) || m.v_mv as int > v_target(c, m)
}

/// The duty to resume at after a probe: the one the probe interrupted, as
/// the probe cycle's own measurement (taken with the gate on) lets it
/// stand: none if the gate may not be on, one step lower if the current
/// or the voltage is above its target.  The check cycle cannot judge it:
/// its measurement was taken with the gate off.
pub open(crate) spec fn resume_duty(c: Config, s: Kernel, mid: Kernel, m: Meas) -> u16 {
    if s.prev_duty == 0 || !may_energize(c, mid, m) {
        0
    } else if above_target(c, m) {
        (s.prev_duty - 1) as u16
    } else {
        s.prev_duty
    }
}

// ===========================================================================
// The safety automaton
// ===========================================================================

/// Stage A: presence.  A pack absent REMOVAL_MS is gone; the next pack
/// starts from nothing (BAT-005).
pub open(crate) spec fn stage_a(c: Config, s: Kernel, m: Meas) -> Kernel {
    let absent_ms = deb(absent_now(s, m), s.absent_ms);
    if absent_ms >= REMOVAL_MS {
        Kernel {
            absent_ms,
            pre_ms: 0,
            in_session: false,
            session_ms: 0,
            session_mas: 0,
            mas_frac: 0,
            done: false,
            full_ms: 0,
            term_ms: 0,
            rechg_ms: 0,
            i_min_cv: I_MIN_INIT,
            rise_ms: 0,
            stopped: false,
            ..s
        }
    } else {
        Kernel { absent_ms, ..s }
    }
}

/// Charge in mA*ms added this cycle (current measured with the gate on)
pub open(crate) spec fn charge_step(s: Kernel, m: Meas) -> int {
    if s.prev_duty > 0 { m.i_ma as int * CYCLE_MS as int } else { 0 }
}

/// The session clock runs from the first gate pulse until termination or
/// a stop (SAF-009)
pub open(crate) spec fn session_runs(a: Kernel) -> bool {
    a.in_session && !a.done && !a.stopped
}

pub open(crate) spec fn t_window_ends(a: Kernel) -> bool {
    a.in_session && tick16(a.t_ref_ms) >= TREF_MS
}

/// Stage B: monitors.  `s` is the previous state, `a` its stage-A update.
pub open(crate) spec fn stage_b(c: Config, s: Kernel, a: Kernel, m: Meas, cmd: Cmd) -> Kernel {
    let pd = s.prev_duty;
    let chk = probe_check(s);
    // In a check cycle the gate was off (in_cv needs it on), so the CV
    // minimum and the rise detector see nothing; stated here as well
    let cv = !chk && in_cv(c, s, m);
    let term_ms = deb_held(chk, at_cv(c, a, m) && m.i_ma <= c.i_term_ma, a.term_ms);
    let done = a.done || term_ms >= TERM_MS;
    let full_ms = if a.done { tick(a.full_ms) } else { 0 };
    let rechg_ms = deb(
        a.done && pd == 0 && m.adc_ok && m.v_mv >= V_ABSENT_MV && (m.v_mv as int) < pv_rechg(c),
        a.rechg_ms,
    );
    let topup = rechg_ms >= RECHG_MS && full_ms as int >= t_rechg_min_ms(c);
    let q = a.mas_frac as int + charge_step(s, m);
    let mas = a.session_mas as int + q / 1000;
    let pdc = if pd > DUTY_ONE { DUTY_ONE } else { pd };
    let on_ms = deb_held(chk, pd > 0, s.on_ms);
    let i_min_cv = if cv && on_ms >= CV_SETTLE_MS && m.i_ma < a.i_min_cv { m.i_ma } else { a.i_min_cv };
    let tw = t_window_ends(a);
    let b = Kernel {
        window_ms: deb(in_window(c, m), s.window_ms),
        pre_ms: if pd > 0 && (m.v_mv as int) < pv_pre(c) { tick(a.pre_ms) } else { a.pre_ms },
        session_ms: if session_runs(a) { tick(a.session_ms) } else { a.session_ms },
        session_mas: if mas >= MS_CAP as int { MS_CAP } else { mas as u32 },
        mas_frac: (q % 1000) as u16,
        done,
        full_ms,
        term_ms,
        rechg_ms,
        i_min_cv,
        on_ms,
        rise_ms: deb_held(
            chk,
            cv && m.i_ma as int > i_min_cv as int + i_min_cv as int / 5 + RISE_MARGIN_MA as int,
            a.rise_ms,
        ),
        t_ref_dc: if !a.in_session || tw { m.t_dc } else { a.t_ref_dc },
        t_ref_ms: if !a.in_session || tw { 0 } else { tick16(a.t_ref_ms) },
        ov_ms: deb_held(chk, m.adc_ok && m.v_mv as int > pv_guard(c), s.ov_ms),
        oc_ms: deb_held(chk, pd > 0 && m.i_ma as int > i_hard(c, m), s.oc_ms),
        dead_ms: deb(
            pd == 0 && m.adc_ok && m.v_mv >= V_ABSENT_MV && (m.v_mv as int) < pv_dead(c),
            s.dead_ms,
        ),
        noi_ms: deb_held(chk, pd >= DUTY_OC && m.i_ma < I_OPEN_MA && in_window(c, m), s.noi_ms),
        off_ms: deb(pd == 0, s.off_ms),
        leak_ms: deb(
            pd == 0 && deb(pd == 0, s.off_ms) >= OFF_SETTLE_MS && m.i_ma > I_LEAK_MA,
            s.leak_ms,
        ),
        gate_ms: deb(pd == 0 && m.gate_high, s.gate_ms),
        adc_bad_ms: deb(!m.adc_ok, s.adc_bad_ms),
        ntc_bad_ms: deb(!m.ntc_ok, s.ntc_bad_ms),
        ot_ms: deb(m.ntc_ok && m.t_dc as int > c.t_max_dc as int + OT_MARGIN_DC as int, s.ot_ms),
        pulse_ms: deb_held(
            chk,
            pd >= PULSE_MIN_DUTY && c.i_pulse_max_ma > 0
                && m.i_ma as int * 4 * DUTY_ONE as int > c.i_pulse_max_ma as int * 5 * pdc as int,
            s.pulse_ms,
        ),
        // Continuous gate-on time: any gate-off cycle restarts it
        probe_ms: deb(pd > 0, s.probe_ms),
        // A check that still reads current fails; one that reads none
        // clears the count.  Not cleared by stage A: a hardware fault.
        probe_fails: if !chk {
            s.probe_fails
        } else if m.adc_ok && m.i_ma >= I_OPEN_MA {
            if s.probe_fails >= PROBE_LATCH { PROBE_LATCH } else { (s.probe_fails + 1) as u16 }
        } else {
            0
        },
        // A stop applies to the pack present.  With none present it has no
        // effect: a removed pack leaves nothing behind (BAT-005), and the
        // next pack must not inherit a stop issued before it arrived.
        // (Found by Verus: as first written, a stop in a cycle with no pack
        // set the flag that stage A clears, contradicting req_bat_005.)
        stopped: (cmd.stop && a.absent_ms < REMOVAL_MS) || (a.stopped && !cmd.start),
        ..a
    };
    if topup {
        // SAF-008: a top-up is a new session
        Kernel {
            in_session: false,
            session_ms: 0,
            session_mas: 0,
            mas_frac: 0,
            done: false,
            full_ms: 0,
            term_ms: 0,
            rechg_ms: 0,
            i_min_cv: I_MIN_INIT,
            rise_ms: 0,
            ..b
        }
    } else {
        b
    }
}

/// A heating rate above dT/dt_max over the last window (SAF-012)
pub open(crate) spec fn heat_trip(c: Config, a: Kernel, m: Meas) -> bool {
    t_window_ends(a) && m.ntc_ok && m.t_dc as int - a.t_ref_dc as int > rate_lim_dc(c)
}

/// The fault detected this cycle, in priority order
pub open(crate) spec fn detect(c: Config, s: Kernel, a: Kernel, b: Kernel, m: Meas) -> Option<Fault> {
    if b.gate_ms >= GATE_LATCH_MS {
        Some(Fault::GateReadback)
    } else if b.leak_ms >= LEAK_LATCH_MS {
        Some(Fault::FetStuck)
    } else if b.adc_bad_ms >= ADC_LATCH_MS || b.probe_fails >= PROBE_LATCH {
        Some(Fault::SenseChain)
    } else if b.ov_ms >= OV_LATCH_MS {
        Some(Fault::OverVoltage)
    } else if s.prev_duty > 0 && m.adc_ok && (m.v_mv as int) < pv_dead(c) && m.i_ma > I_SHORT_MA {
        Some(Fault::OutputShort)
    } else if b.oc_ms >= OC_LATCH_MS {
        Some(Fault::OverCurrent)
    } else if b.pulse_ms >= PULSE_LATCH_MS {
        Some(Fault::PulseCurrent)
    } else if b.ntc_bad_ms >= NTC_LATCH_MS {
        Some(Fault::TempSensor)
    } else if b.ot_ms >= OT_LATCH_MS {
        Some(Fault::OverTemperature)
    } else if heat_trip(c, a, m) {
        Some(Fault::ThermalRate)
    } else if b.dead_ms >= DEAD_LATCH_MS {
        Some(Fault::DamagedPack)
    } else if b.pre_ms as int >= t_pre_max_ms(c) {
        Some(Fault::PrechargeTimeout)
    } else if b.noi_ms >= NOI_LATCH_MS {
        Some(Fault::NoCurrent)
    } else if (b.rechg_ms >= RECHG_MS && a.done && (b.full_ms as int) < t_rechg_min_ms(c))
        || b.rise_ms >= RISE_MS {
        Some(Fault::InternalShort)
    } else if b.in_session && !b.done
        && (b.session_ms as int >= t_chg_max_ms(c) || b.session_mas as int >= q_max_mas(c)) {
        Some(Fault::SessionLimit)
    } else {
        None
    }
}

/// When a latched fault may clear (FLT-003, SAF-013, FLT-004)
pub open(crate) spec fn clears(c: Config, f: Fault, b: Kernel, m: Meas) -> bool {
    match fault_class(f) {
        FaultClass::Battery => b.absent_ms >= CLEAR_MS,
        FaultClass::Temperature => b.absent_ms >= CLEAR_MS && temp_ok(c, m),
        FaultClass::Hardware => false,
    }
}

/// Stage C: the fault latch.  The first fault stays the primary cause
/// until its clearing condition (FLT-003, FLT-008).
pub open(crate) spec fn stage_c(c: Config, s: Kernel, a: Kernel, b: Kernel, m: Meas) -> Kernel {
    let fault = match s.fault {
        Some(f) => if clears(c, f, b, m) { detect(c, s, a, b, m) } else { Some(f) },
        None => detect(c, s, a, b, m),
    };
    Kernel { fault, ..b }
}

/// The kernel state after this cycle's measurement, before the duty
pub open(crate) spec fn mid_state(c: Config, s: Kernel, m: Meas, cmd: Cmd) -> Kernel {
    let a = stage_a(c, s, m);
    let b = stage_b(c, s, a, m, cmd);
    stage_c(c, s, a, b, m)
}

/// The gate may be on (the safety envelope).  Every conjunct is a
/// requirement; see the req_* predicates below.
pub open(crate) spec fn may_energize(c: Config, mid: Kernel, m: Meas) -> bool {
    &&& mid.fault is None
    &&& !mid.stopped
    &&& !mid.done
    &&& mid.window_ms >= WINDOW_COUNT_MS
    &&& in_window(c, m)
    &&& temp_ok(c, m)
    &&& m.i_ma as int <= i_hard(c, m)
    &&& !(mid.in_session && (mid.session_ms as int >= t_chg_max_ms(c) || mid.session_mas as int >= q_max_mas(c)))
    &&& !((m.v_mv as int) < pv_pre(c) && mid.pre_ms as int >= t_pre_max_ms(c))
}

/// The duty the slew limit and the voltage's falling rule count from: the
/// previous one, or after a probe the one it interrupted
pub open(crate) spec fn slew_base(s: Kernel) -> u16 {
    if s.probe_duty > s.prev_duty { s.probe_duty } else { s.prev_duty }
}

/// Constraints on the duty cycle itself: bounded, slew-limited, and
/// falling whenever the current or the voltage is above its target.  The
/// voltage rule counts from `slew_base`: in the cycle after a probe the
/// pack voltage was measured with the gate off, and that reading, noise
/// on the cell's rest voltage at the end of CV, must lower the duty the
/// probe interrupted rather than end the charge (with the duty counted
/// from 0 one such reading in a check cycle cut the CV taper to nothing,
/// and the pack then sat at no current, where a load pulled it below the
/// CV band before I_term had held for TERM_MS).  The current rule counts
/// from the previous duty in every cycle.  After a probe the duty may not
/// rise until the current reads back (`probe_capped`).
pub open(crate) spec fn duty_ok(c: Config, s: Kernel, m: Meas, duty: u16) -> bool {
    &&& duty <= DUTY_MAX
    &&& duty as int <= slew_base(s) as int + MAX_UP as int
    &&& m.i_ma as int > i_target(c, m) ==> (duty == 0 || duty < s.prev_duty)
    &&& m.v_mv as int > v_target(c, m) ==> (duty == 0 || duty < slew_base(s))
    &&& probe_capped(s, m) ==> duty <= s.prev_duty
}

/// Stage D: record the duty, and in a probe cycle the duty to resume at
/// and the current to read back after it (kept through the check cycle
/// and, while the charge goes on, until the current reads back)
pub open(crate) spec fn next_state(c: Config, s: Kernel, m: Meas, cmd: Cmd, duty: u16) -> Kernel {
    let mid = mid_state(c, s, m, cmd);
    Kernel {
        prev_duty: duty,
        probe_duty: if probe_due(mid) { resume_duty(c, s, mid, m) } else { 0 },
        probe_i: if probe_due(mid) {
            m.i_ma
        } else if (probe_check(s) || probe_capped(s, m)) && duty > 0 {
            s.probe_i
        } else {
            0
        },
        in_session: mid.in_session || duty > 0,
        ..mid
    }
}

// ===========================================================================
// The requirements
// ===========================================================================

/// SAF-001: on only after readings in the start window spread over at
/// least 1 s: the last WINDOW_COUNT_MS / CYCLE_MS readings, the first of
/// them WINDOW_MS before the last, were all in the window
pub open(crate) spec fn req_saf_001(mid: Kernel, duty: u16) -> bool {
    duty > 0 ==> mid.window_ms >= WINDOW_COUNT_MS
}

/// SAF-002: off whenever the measured pack voltage is above N x (V_lim -
/// margin); formal/z3/measurement_chain.py covers the margin
pub open(crate) spec fn req_saf_002(c: Config, m: Meas, duty: u16) -> bool {
    m.v_mv as int > pv_guard(c) ==> duty == 0
}

/// SAF-003: never on above 1.2 x the current target; falling above it
pub open(crate) spec fn req_saf_003(c: Config, s: Kernel, m: Meas, duty: u16) -> bool {
    &&& (m.i_ma as int > i_hard(c, m) ==> duty == 0)
    &&& (m.i_ma as int > i_target(c, m) ==> (duty == 0 || duty < s.prev_duty))
}

/// SAF-004: below N x V_pre the current is held to I_pre
pub open(crate) spec fn req_saf_004(c: Config, s: Kernel, m: Meas, duty: u16) -> bool {
    ((m.v_mv as int) < pv_pre(c) && m.i_ma > c.i_pre_ma)
        ==> (duty == 0 || duty < s.prev_duty)
}

/// SAF-005: pre-charge ends at t_pre_max with a latched fault
pub open(crate) spec fn req_saf_005(c: Config, mid: Kernel, m: Meas, duty: u16) -> bool {
    &&& (mid.pre_ms as int >= t_pre_max_ms(c) ==> mid.fault is Some)
    &&& ((duty > 0 && (m.v_mv as int) < pv_pre(c)) ==> (mid.pre_ms as int) < t_pre_max_ms(c))
}

/// SAF-006: a pack seen below N x V_dead is refused until removed
pub open(crate) spec fn req_saf_006(c: Config, mid: Kernel, m: Meas, duty: u16) -> bool {
    &&& (mid.dead_ms >= DEAD_LATCH_MS ==> mid.fault is Some)
    &&& ((m.v_mv as int) < pv_dead(c) ==> duty == 0)
}

/// SAF-007: after termination on I_term the gate stays off
pub open(crate) spec fn req_saf_007(c: Config, mid: Kernel, m: Meas, duty: u16) -> bool {
    &&& (mid.term_ms >= TERM_MS ==> mid.done)
    &&& (mid.done ==> duty == 0)
}

/// SAF-008: a new charge only after the pack has rested below N x V_rechg
pub open(crate) spec fn req_saf_008(c: Config, s: Kernel, mid: Kernel, m: Meas) -> bool {
    (s.done && !mid.done) ==> (
        mid.absent_ms >= REMOVAL_MS
        || (s.prev_duty == 0 && (m.v_mv as int) < pv_rechg(c) && s.rechg_ms as int + CYCLE_MS as int >= RECHG_MS as int)
    )
}

/// SAF-009: the session ends at t_chg_max or 1.3 x C_nom
pub open(crate) spec fn req_saf_009(c: Config, mid: Kernel, duty: u16) -> bool {
    duty > 0 && mid.in_session ==> (
        (mid.session_ms as int) < t_chg_max_ms(c) && (mid.session_mas as int) < q_max_mas(c)
    )
}

/// SAF-010 and SAF-016: on only inside the temperature window, with every
/// measurement it needs available and plausible
pub open(crate) spec fn req_saf_010(c: Config, m: Meas, duty: u16) -> bool {
    duty > 0 ==> (temp_ok(c, m) && m.adc_ok && m.ntc_ok)
}

/// SAF-011: half current below t_cool, V_chg - 0.1 V above t_warm (the
/// voltage counted from the duty a probe interrupted, as in `duty_ok`)
pub open(crate) spec fn req_saf_011(c: Config, s: Kernel, m: Meas, duty: u16) -> bool {
    &&& ((m.t_dc < c.t_cool_dc && m.i_ma as int > c.i_chg_ma as int / 2)
            ==> (duty == 0 || duty < s.prev_duty))
    &&& ((m.t_dc > c.t_warm_dc && m.v_mv as int > pv_chg(c) - ncells(c) * WARM_DV_MV_PER_CELL as int)
            ==> (duty == 0 || duty < slew_base(s)))
}

/// SAF-012, SAF-013: thermal faults latch
pub open(crate) spec fn req_saf_012_013(c: Config, a: Kernel, mid: Kernel, m: Meas) -> bool {
    &&& (heat_trip(c, a, m) ==> mid.fault is Some)
    &&& (mid.ot_ms >= OT_LATCH_MS ==> mid.fault is Some)
    &&& (mid.ntc_bad_ms >= NTC_LATCH_MS ==> mid.fault is Some)
}

/// SAF-014: an estimated pulse above 1.25 x the cell's rating latches (the
/// static half is `pulse_ok` in cfg_valid)
pub open(crate) spec fn req_saf_014(mid: Kernel) -> bool {
    mid.pulse_ms >= PULSE_LATCH_MS ==> mid.fault is Some
}

/// SAF-015: no current with the gate well on (power path open, pack
/// protection tripped) is a charger fault
pub open(crate) spec fn req_saf_015(mid: Kernel) -> bool {
    mid.noi_ms >= NOI_LATCH_MS ==> mid.fault is Some
}

/// FLT-002: detection; the over-voltage, short, over-current, leak,
/// sense-chain and gate faults latch after their reaction times
pub open(crate) spec fn req_flt_002(c: Config, s: Kernel, mid: Kernel, m: Meas) -> bool {
    &&& (mid.ov_ms >= OV_LATCH_MS ==> mid.fault is Some)
    &&& (mid.oc_ms >= OC_LATCH_MS ==> mid.fault is Some)
    &&& ((s.prev_duty > 0 && m.adc_ok && (m.v_mv as int) < pv_dead(c) && m.i_ma > I_SHORT_MA)
            ==> mid.fault is Some)
    &&& (mid.leak_ms >= LEAK_LATCH_MS ==> mid.fault is Some)
    &&& (mid.adc_bad_ms >= ADC_LATCH_MS ==> mid.fault is Some)
    &&& (mid.gate_ms >= GATE_LATCH_MS ==> mid.fault is Some)
}

/// FLT-005, SAF-016: the measured current must follow the gate.  The gate
/// is off in a cycle a probe is due, and PROBE_LATCH failed probes in a
/// row (current still measured with the gate off) latch a fault.
pub open(crate) spec fn req_flt_005_probe(mid: Kernel, duty: u16) -> bool {
    &&& (probe_due(mid) ==> duty == 0)
    &&& (mid.probe_fails >= PROBE_LATCH ==> mid.fault is Some)
}

/// FLT-003, FLT-004, FLT-008: a latched fault stays the primary cause
/// until its clearing condition; hardware faults never clear here; no
/// command clears one (UI-005)
pub open(crate) spec fn req_flt_003(c: Config, s: Kernel, mid: Kernel, m: Meas) -> bool {
    match s.fault {
        Some(f) => {
            &&& (!clears(c, f, mid, m) ==> mid.fault == Some(f))
            &&& (fault_class(f) is Hardware ==> mid.fault == Some(f))
            &&& (fault_class(f) is Battery && mid.fault != Some(f) ==> mid.absent_ms >= CLEAR_MS)
        },
        None => true,
    }
}

/// Every cycle: a latched fault means the gate is off (safe state)
pub open(crate) spec fn req_safe_state(mid: Kernel, duty: u16) -> bool {
    mid.fault is Some ==> duty == 0
}

/// BAT-002: never on for a voltage an (N-1)-cell pack can reach
pub open(crate) spec fn req_bat_002(c: Config, m: Meas, duty: u16) -> bool {
    (duty > 0 && ncells(c) >= 2) ==> m.v_mv as int > (ncells(c) - 1) * lim(c).v_lim_mv as int
}

/// BAT-005: a removed pack leaves nothing behind
pub open(crate) spec fn req_bat_005(mid: Kernel) -> bool {
    mid.absent_ms >= REMOVAL_MS ==> (
        !mid.in_session && mid.session_ms == 0 && mid.session_mas == 0 && mid.pre_ms == 0
        && !mid.done && !mid.stopped
    )
}

/// BAT-009, BAT-010: suspected internal short latches
pub open(crate) spec fn req_bat_009_010(c: Config, a: Kernel, mid: Kernel) -> bool {
    &&& ((mid.rechg_ms >= RECHG_MS && a.done && (mid.full_ms as int) < t_rechg_min_ms(c))
            ==> mid.fault is Some)
    &&& (mid.rise_ms >= RISE_MS ==> mid.fault is Some)
}

/// UI-006: a stop request turns the gate off in the same cycle
pub open(crate) spec fn req_ui_006(cmd: Cmd, duty: u16) -> bool {
    cmd.stop ==> duty == 0
}

/// Everything one control cycle must satisfy
pub open(crate) spec fn step_ok(c: Config, s: Kernel, m: Meas, cmd: Cmd, post: Kernel, duty: u16) -> bool {
    let a = stage_a(c, s, m);
    let mid = mid_state(c, s, m, cmd);
    &&& post == next_state(c, s, m, cmd, duty)
    &&& duty_ok(c, s, m, duty)
    &&& (duty > 0 ==> may_energize(c, mid, m))
    &&& req_saf_001(mid, duty)
    &&& req_saf_002(c, m, duty)
    &&& req_saf_003(c, s, m, duty)
    &&& req_saf_004(c, s, m, duty)
    &&& req_saf_005(c, mid, m, duty)
    &&& req_saf_006(c, mid, m, duty)
    &&& req_saf_007(c, mid, m, duty)
    &&& req_saf_008(c, s, mid, m)
    &&& req_saf_009(c, mid, duty)
    &&& req_saf_010(c, m, duty)
    &&& req_saf_011(c, s, m, duty)
    &&& req_saf_012_013(c, a, mid, m)
    &&& req_saf_014(mid)
    &&& req_saf_015(mid)
    &&& req_flt_002(c, s, mid, m)
    &&& req_flt_003(c, s, mid, m)
    &&& req_flt_005_probe(mid, duty)
    &&& req_safe_state(mid, duty)
    &&& req_bat_002(c, m, duty)
    &&& req_bat_005(mid)
    &&& req_bat_009_010(c, a, mid)
    &&& req_ui_006(cmd, duty)
}

} // verus!
