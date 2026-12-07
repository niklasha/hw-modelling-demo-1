//! The safety kernel: executable code proved against `spec.rs`.
//!
//! `Kernel::step` runs once per control cycle.  It updates the monitors
//! exactly as the safety automaton prescribes, asks the (untrusted)
//! regulator for a duty cycle, and clamps it into the safety envelope.
//! Its postcondition is `spec::step_ok`: every requirement predicate holds.
//!
//! Integer widths follow the 8-bit target: voltages, currents and debounce
//! timers are u16, only session timers and charge are u32, nothing is u64.

use crate::config::*;
use crate::limits::*;
use crate::meas::*;
use crate::prelude::*;
use crate::regulator;
use crate::spec::*;

verus! {

/// Pack thresholds derived from a profile, computed once per cycle
pub struct Thr {
    pub guard: u16,
    pub dead: u16,
    pub pre: u16,
    pub chg: u16,
    pub rechg: u16,
    pub lo: u16,
    pub cv_band: u16,
    pub warm_dv: u16,
    pub t_chg_max_ms: u32,
    pub t_pre_max_ms: u32,
    pub t_rechg_min_ms: u32,
    pub q_max: u32,
    pub rate_lim: i16,
}

pub open(crate) spec fn thr_ok(t: Thr, c: Config) -> bool {
    &&& t.guard as int == pv_guard(c)
    &&& t.dead as int == pv_dead(c)
    &&& t.pre as int == pv_pre(c)
    &&& t.chg as int == pv_chg(c)
    &&& t.rechg as int == pv_rechg(c)
    &&& t.lo as int == pv_lo(c)
    &&& t.cv_band as int == ncells(c) * CV_BAND_MV_PER_CELL as int
    &&& t.warm_dv as int == ncells(c) * WARM_DV_MV_PER_CELL as int
    &&& t.t_chg_max_ms as int == t_chg_max_ms(c)
    &&& t.t_pre_max_ms as int == t_pre_max_ms(c)
    &&& t.t_rechg_min_ms as int == t_rechg_min_ms(c)
    &&& t.q_max as int == q_max_mas(c)
    &&& t.rate_lim as int == rate_lim_dc(c)
    &&& t.chg <= 4 * 4200
    &&& t.warm_dv <= 400
    &&& t.warm_dv < t.chg
}

/// n x mv for n <= 4, mv <= 4250: at most 17000, fits u16
fn mul_cells(n: u8, mv: u16) -> (r: u16)
    requires n <= 4, mv <= 4250,
    ensures r as int == n as int * mv as int, r as int <= 4 * mv as int,
{
    proof {
        assert(n as int * mv as int <= 4 * mv as int) by (nonlinear_arith)
            requires n <= 4, mv >= 0;
    }
    n as u16 * mv
}

/// Not inlined: in kstep's large frame, LLVM's AVR backend spilled the low
/// byte of each `mul` straight from r0 after saving SREG in r0, so every
/// threshold lost its low byte (tools/avr_codegen_check.py, rule R0-SREG).
/// In a frame of its own the products are stored through the result
/// pointer.  The image check, not this attribute, is what guarantees it.
#[inline(never)]
pub fn thresholds(c: &Config) -> (t: Thr)
    requires cfg_valid(*c),
    ensures thr_ok(t, *c),
{
    let l = chem_limits(c.chemistry);
    let n = c.cells;
    let dead = mul_cells(n, l.v_dead_mv);
    let v_lim1 = mul_cells(n - 1, l.v_lim_mv);
    let lo = if n >= 2 && v_lim1 + 1 > dead { v_lim1 + 1 } else { dead };
    let r6 = c.dtdt_max_dc_min / 6;
    proof {
        assert(n as int * c.v_chg_mv as int > n as int * 100) by (nonlinear_arith)
            requires n >= 1, c.v_chg_mv > 100;
    }
    Thr {
        guard: mul_cells(n, l.v_lim_mv - GUARD_MV_PER_CELL),
        dead,
        pre: mul_cells(n, c.v_pre_mv),
        chg: mul_cells(n, c.v_chg_mv),
        rechg: mul_cells(n, c.v_rechg_mv),
        lo,
        cv_band: mul_cells(n, CV_BAND_MV_PER_CELL),
        warm_dv: mul_cells(n, WARM_DV_MV_PER_CELL),
        t_chg_max_ms: c.t_chg_max_s * 1000,
        t_pre_max_ms: c.t_pre_max_s as u32 * 1000,
        t_rechg_min_ms: c.t_rechg_min_s * 1000,
        q_max: c.c_nom_mah as u32 * 4680,
        rate_lim: if r6 == 0 { 1 } else { r6 as i16 },
    }
}

fn tick_x(a: u32) -> (r: u32)
    ensures r == tick(a),
{
    if a >= MS_CAP - CYCLE_MS as u32 { MS_CAP } else { a + CYCLE_MS as u32 }
}

fn tick16_x(a: u16) -> (r: u16)
    ensures r == tick16(a),
{
    if a >= DEB_CAP - CYCLE_MS { DEB_CAP } else { a + CYCLE_MS }
}

fn deb_x(cond: bool, ms: u16) -> (r: u16)
    ensures r == deb(cond, ms),
{
    if cond { tick16_x(ms) } else { 0 }
}

fn in_window_x(t: &Thr, c: &Config, m: &Meas) -> (r: bool)
    requires thr_ok(*t, *c),
    ensures r == in_window(*c, *m),
{
    m.adc_ok && t.lo <= m.v_mv && m.v_mv <= t.guard
}

fn temp_ok_x(c: &Config, m: &Meas) -> (r: bool)
    ensures r == temp_ok(*c, *m),
{
    m.ntc_ok && c.t_min_dc <= m.t_dc && m.t_dc <= c.t_max_dc
}

fn i_target_x(t: &Thr, c: &Config, m: &Meas) -> (r: u16)
    requires thr_ok(*t, *c),
    ensures r as int == i_target(*c, *m),
{
    let icc: u16 = if m.t_dc < c.t_cool_dc { c.i_chg_ma / 2 } else { c.i_chg_ma };
    if m.v_mv < t.pre {
        if c.i_pre_ma < icc { c.i_pre_ma } else { icc }
    } else {
        icc
    }
}

fn v_target_x(t: &Thr, c: &Config, m: &Meas) -> (r: u16)
    requires thr_ok(*t, *c),
    ensures r as int == v_target(*c, *m),
{
    if m.t_dc > c.t_warm_dc { t.chg - t.warm_dv } else { t.chg }
}

pub fn class_of(f: Fault) -> (r: FaultClass)
    ensures r == fault_class(f),
{
    match f {
        Fault::OverTemperature | Fault::TempSensor => FaultClass::Temperature,
        Fault::FetStuck | Fault::SenseChain | Fault::GateReadback => FaultClass::Hardware,
        _ => FaultClass::Battery,
    }
}

/// After a service clear: no fault, validation from scratch, nothing
/// else changed that the gate depends on
pub open(crate) spec fn service_cleared(pre: Kernel, post: Kernel) -> bool {
    &&& post.fault is None
    &&& post.window_ms == 0
    &&& post.prev_duty == pre.prev_duty
}

impl Kernel {
    /// State at power-up (FLT-009: validation starts from nothing), with the
    /// fault restored from non-volatile memory, if any (FLT-003)
    pub open(crate) spec fn spec_init(f: Option<Fault>) -> Kernel {
        Kernel {
            prev_duty: 0,
            window_ms: 0,
            absent_ms: 0,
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
            t_ref_dc: 0,
            t_ref_ms: 0,
            ov_ms: 0,
            oc_ms: 0,
            dead_ms: 0,
            noi_ms: 0,
            off_ms: 0,
            leak_ms: 0,
            gate_ms: 0,
            adc_bad_ms: 0,
            ntc_bad_ms: 0,
            ot_ms: 0,
            pulse_ms: 0,
            stopped: false,
            fault: f,
        }
    }

    pub fn new(persisted: Option<Fault>) -> (k: Kernel)
        ensures k == Kernel::spec_init(persisted),
    {
        Kernel {
            prev_duty: 0,
            window_ms: 0,
            absent_ms: 0,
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
            t_ref_dc: 0,
            t_ref_ms: 0,
            ov_ms: 0,
            oc_ms: 0,
            dead_ms: 0,
            noi_ms: 0,
            off_ms: 0,
            leak_ms: 0,
            gate_ms: 0,
            adc_bad_ms: 0,
            ntc_bad_ms: 0,
            ot_ms: 0,
            pulse_ms: 0,
            stopped: false,
            fault: persisted,
        }
    }

    fn stage_a_x(&self, c: &Config, m: &Meas) -> (a: Kernel)
        ensures a == stage_a(*c, *self, *m),
    {
        let absent = self.prev_duty == 0 && m.adc_ok && m.v_mv < V_ABSENT_MV;
        let absent_ms = deb_x(absent, self.absent_ms);
        let mut a = *self;
        a.absent_ms = absent_ms;
        if absent_ms >= REMOVAL_MS {
            a.pre_ms = 0;
            a.in_session = false;
            a.session_ms = 0;
            a.session_mas = 0;
            a.mas_frac = 0;
            a.done = false;
            a.full_ms = 0;
            a.term_ms = 0;
            a.rechg_ms = 0;
            a.i_min_cv = I_MIN_INIT;
            a.rise_ms = 0;
            a.stopped = false;
        }
        a
    }

    fn stage_b_x(&self, t: &Thr, c: &Config, a: &Kernel, m: &Meas, cmd: Cmd) -> (b: Kernel)
        requires
            cfg_valid(*c),
            thr_ok(*t, *c),
            m.v_mv <= V_SAT_MV,
            m.i_ma <= I_SAT_MA,
            -300 <= m.t_dc <= 900,
        ensures
            b == stage_b(*c, *self, *a, *m, cmd),
    {
        let pd = self.prev_duty;
        let vt = v_target_x(t, c, m);
        let it = i_target_x(t, c, m);
        let near_vt = m.v_mv as u32 + t.cv_band as u32 >= vt as u32;
        let cv = pd > 0 && near_vt;
        let at_cv = m.adc_ok && !a.stopped && near_vt;
        let term_ms = deb_x(at_cv && m.i_ma <= c.i_term_ma, a.term_ms);
        let done = a.done || term_ms >= TERM_MS;
        let full_ms = if a.done { tick_x(a.full_ms) } else { 0 };
        let rechg_ms = deb_x(
            a.done && pd == 0 && m.adc_ok && m.v_mv >= V_ABSENT_MV && m.v_mv < t.rechg,
            a.rechg_ms,
        );
        let topup = rechg_ms >= RECHG_MS && full_ms >= t.t_rechg_min_ms;
        // Charge: mA x 10 ms per cycle, carried in mA*ms below one mA*s
        let q: u32 = a.mas_frac as u32 + if pd > 0 { m.i_ma as u32 * CYCLE_MS as u32 } else { 0 };
        let add: u32 = q / 1000;
        let i_min_cv = if cv && m.i_ma < a.i_min_cv { m.i_ma } else { a.i_min_cv };
        let rise = cv && m.i_ma as u32 > i_min_cv as u32 + i_min_cv as u32 / 5 + RISE_MARGIN_MA as u32;
        let session_runs = a.in_session && !a.done && !a.stopped;
        let tw = a.in_session && tick16_x(a.t_ref_ms) >= TREF_MS;
        let off_ms = deb_x(pd == 0, self.off_ms);
        let i_hard: u32 = it as u32 + it as u32 / 5;
        let pdc: u16 = if pd > DUTY_ONE { DUTY_ONE } else { pd };
        proof {
            assert(c.i_pulse_max_ma as int * 5 * pdc as int <= 65_535 * 5 * 1024) by (nonlinear_arith)
                requires c.i_pulse_max_ma <= 65_535, pdc <= 1024;
        }
        let pulse = pd >= PULSE_MIN_DUTY && c.i_pulse_max_ma > 0
            && m.i_ma as u32 * 4 * DUTY_ONE as u32 > c.i_pulse_max_ma as u32 * 5 * pdc as u32;
        let mut b = *a;
        b.window_ms = deb_x(in_window_x(t, c, m), self.window_ms);
        b.pre_ms = if pd > 0 && m.v_mv < t.pre { tick_x(a.pre_ms) } else { a.pre_ms };
        b.session_ms = if session_runs { tick_x(a.session_ms) } else { a.session_ms };
        b.session_mas = if a.session_mas >= MS_CAP - add { MS_CAP } else { a.session_mas + add };
        b.mas_frac = (q % 1000) as u16;
        b.done = done;
        b.full_ms = full_ms;
        b.term_ms = term_ms;
        b.rechg_ms = rechg_ms;
        b.i_min_cv = i_min_cv;
        b.rise_ms = deb_x(rise, a.rise_ms);
        if !a.in_session || tw {
            b.t_ref_dc = m.t_dc;
            b.t_ref_ms = 0;
        } else {
            b.t_ref_ms = tick16_x(a.t_ref_ms);
        }
        b.ov_ms = deb_x(m.adc_ok && m.v_mv > t.guard, self.ov_ms);
        b.oc_ms = deb_x(pd > 0 && m.i_ma as u32 > i_hard, self.oc_ms);
        b.dead_ms = deb_x(
            pd == 0 && m.adc_ok && m.v_mv >= V_ABSENT_MV && m.v_mv < t.dead,
            self.dead_ms,
        );
        b.noi_ms = deb_x(pd >= DUTY_OC && m.i_ma < I_OPEN_MA && in_window_x(t, c, m), self.noi_ms);
        b.off_ms = off_ms;
        b.leak_ms = deb_x(pd == 0 && off_ms >= OFF_SETTLE_MS && m.i_ma > I_LEAK_MA, self.leak_ms);
        b.gate_ms = deb_x(pd == 0 && m.gate_high, self.gate_ms);
        b.adc_bad_ms = deb_x(!m.adc_ok, self.adc_bad_ms);
        b.ntc_bad_ms = deb_x(!m.ntc_ok, self.ntc_bad_ms);
        b.ot_ms = deb_x(m.ntc_ok && m.t_dc as i32 > c.t_max_dc as i32 + OT_MARGIN_DC as i32, self.ot_ms);
        b.pulse_ms = deb_x(pulse, self.pulse_ms);
        b.stopped = (cmd.stop && a.absent_ms < REMOVAL_MS) || (a.stopped && !cmd.start);
        if topup {
            b.in_session = false;
            b.session_ms = 0;
            b.session_mas = 0;
            b.mas_frac = 0;
            b.done = false;
            b.full_ms = 0;
            b.term_ms = 0;
            b.rechg_ms = 0;
            b.i_min_cv = I_MIN_INIT;
            b.rise_ms = 0;
        }
        b
    }

    fn detect_x(&self, t: &Thr, c: &Config, a: &Kernel, b: &Kernel, m: &Meas) -> (f: Option<Fault>)
        requires
            cfg_valid(*c),
            thr_ok(*t, *c),
            -300 <= m.t_dc <= 900,
        ensures
            f == detect(*c, *self, *a, *b, *m),
    {
        let heat = a.in_session && tick16_x(a.t_ref_ms) >= TREF_MS && m.ntc_ok
            && m.t_dc as i32 - a.t_ref_dc as i32 > t.rate_lim as i32;
        if b.gate_ms >= GATE_LATCH_MS {
            Some(Fault::GateReadback)
        } else if b.leak_ms >= LEAK_LATCH_MS {
            Some(Fault::FetStuck)
        } else if b.adc_bad_ms >= ADC_LATCH_MS {
            Some(Fault::SenseChain)
        } else if b.ov_ms >= OV_LATCH_MS {
            Some(Fault::OverVoltage)
        } else if self.prev_duty > 0 && m.adc_ok && m.v_mv < t.dead && m.i_ma > I_SHORT_MA {
            Some(Fault::OutputShort)
        } else if b.oc_ms >= OC_LATCH_MS {
            Some(Fault::OverCurrent)
        } else if b.pulse_ms >= PULSE_LATCH_MS {
            Some(Fault::PulseCurrent)
        } else if b.ntc_bad_ms >= NTC_LATCH_MS {
            Some(Fault::TempSensor)
        } else if b.ot_ms >= OT_LATCH_MS {
            Some(Fault::OverTemperature)
        } else if heat {
            Some(Fault::ThermalRate)
        } else if b.dead_ms >= DEAD_LATCH_MS {
            Some(Fault::DamagedPack)
        } else if b.pre_ms >= t.t_pre_max_ms {
            Some(Fault::PrechargeTimeout)
        } else if b.noi_ms >= NOI_LATCH_MS {
            Some(Fault::NoCurrent)
        } else if (b.rechg_ms >= RECHG_MS && a.done && b.full_ms < t.t_rechg_min_ms)
            || b.rise_ms >= RISE_MS {
            Some(Fault::InternalShort)
        } else if b.in_session && !b.done
            && (b.session_ms >= t.t_chg_max_ms || b.session_mas >= t.q_max) {
            Some(Fault::SessionLimit)
        } else {
            None
        }
    }

    fn clears_x(c: &Config, f: Fault, b: &Kernel, m: &Meas) -> (r: bool)
        ensures r == clears(*c, f, *b, *m),
    {
        match class_of(f) {
            FaultClass::Battery => b.absent_ms >= CLEAR_MS,
            FaultClass::Temperature => b.absent_ms >= CLEAR_MS && temp_ok_x(c, m),
            FaultClass::Hardware => false,
        }
    }

    fn may_energize_x(t: &Thr, c: &Config, mid: &Kernel, m: &Meas) -> (r: bool)
        requires
            cfg_valid(*c),
            thr_ok(*t, *c),
        ensures
            r == may_energize(*c, *mid, *m),
    {
        let it = i_target_x(t, c, m) as u32;
        let no_fault = match mid.fault { Some(_) => false, None => true };
        no_fault
            && !mid.stopped
            && !mid.done
            && mid.window_ms >= WINDOW_COUNT_MS
            && in_window_x(t, c, m)
            && temp_ok_x(c, m)
            && m.i_ma as u32 <= it + it / 5
            && !(mid.in_session && (mid.session_ms >= t.t_chg_max_ms || mid.session_mas >= t.q_max))
            && !(m.v_mv < t.pre && mid.pre_ms >= t.t_pre_max_ms)
    }

    /// The guard: clamps any proposed duty into the envelope
    fn guard(t: &Thr, c: &Config, s: &Kernel, mid: &Kernel, m: &Meas, want: u16) -> (d: u16)
        requires
            cfg_valid(*c),
            thr_ok(*t, *c),
        ensures
            duty_ok(*c, *s, *m, d),
            d > 0 ==> may_energize(*c, *mid, *m),
    {
        if !Kernel::may_energize_x(t, c, mid, m) {
            return 0;
        }
        let pd = s.prev_duty as u32;
        let mut d = want as u32;
        if d > DUTY_MAX as u32 {
            d = DUTY_MAX as u32;
        }
        if d > pd + MAX_UP as u32 {
            d = pd + MAX_UP as u32;
        }
        let it = i_target_x(t, c, m);
        let vt = v_target_x(t, c, m);
        if (m.i_ma > it || m.v_mv > vt) && d >= pd {
            d = if pd > 0 { pd - 1 } else { 0 };
        }
        d as u16
    }

    /// One control cycle.  Returns the duty cycle to apply until the next.
    pub fn step(&mut self, cfg: &ValidConfig, m: &Meas, cmd: Cmd) -> (duty: u16)
        ensures
            step_ok(cfg.spec_cfg(), *old(self), *m, cmd, *final(self), duty),
    {
        let c = cfg.get();
        proof {
            use_type_invariant(m);
        }
        let t = thresholds(c);
        let s = *self;
        let a = s.stage_a_x(c, m);
        let b = s.stage_b_x(&t, c, &a, m, cmd);
        let fault = match s.fault {
            Some(f) => if Kernel::clears_x(c, f, &b, m) { s.detect_x(&t, c, &a, &b, m) } else { Some(f) },
            None => s.detect_x(&t, c, &a, &b, m),
        };
        let mut mid = b;
        mid.fault = fault;
        assert(mid == mid_state(*c, s, *m, cmd));
        let want = regulator::propose(c, t.pre, t.chg, t.warm_dv, m, s.prev_duty);
        let duty = Kernel::guard(&t, c, &s, &mid, m, want);
        let mut post = mid;
        post.prev_duty = duty;
        post.in_session = mid.in_session || duty > 0;
        proof {
            // step_ok one conjunct at a time, each in a query of its own:
            // Verus proves every one of them but not the whole conjunction
            // in a single query
            let a_s = stage_a(*c, s, *m);
            assert(post == next_state(*c, s, *m, cmd, duty)) by {}
            assert(duty_ok(*c, s, *m, duty)) by {}
            assert(duty > 0 ==> may_energize(*c, mid, *m)) by {}
            assert(req_saf_001(mid, duty)) by {}
            assert(req_saf_002(*c, *m, duty)) by {}
            assert(req_saf_003(*c, s, *m, duty)) by {}
            assert(req_saf_004(*c, s, *m, duty)) by {}
            assert(req_saf_005(*c, mid, *m, duty)) by {}
            assert(req_saf_006(*c, mid, *m, duty)) by {}
            assert(req_saf_007(*c, mid, *m, duty)) by {}
            assert(req_saf_008(*c, s, mid, *m)) by {}
            assert(req_saf_009(*c, mid, duty)) by {}
            assert(req_saf_010(*c, *m, duty)) by {}
            assert(req_saf_011(*c, s, *m, duty)) by {}
            assert(req_saf_012_013(*c, a_s, mid, *m)) by {}
            assert(req_saf_014(mid)) by {}
            assert(req_saf_015(mid)) by {}
            assert(req_flt_002(*c, s, mid, *m)) by {}
            assert(req_flt_003(*c, s, mid, *m)) by {}
            assert(req_safe_state(mid, duty)) by {}
            assert(req_bat_002(*c, *m, duty)) by {}
            assert(req_bat_005(mid)) by {}
            assert(req_bat_009_010(*c, a_s, mid)) by {}
            assert(req_ui_006(cmd, duty)) by {
                // A stop with no pack present sets no flag (BAT-005), but
                // the gate stays off anyway: an absent pack reads below
                // 0.5 V, outside the start window, so window_ms is 0
                if cmd.stop && a_s.absent_ms >= REMOVAL_MS {
                    assert(absent_now(s, *m));
                    assert(lim(*c).v_dead_mv >= 1500);
                    assert(ncells(*c) * lim(*c).v_dead_mv as int >= 1500) by (nonlinear_arith)
                        requires ncells(*c) >= 1, lim(*c).v_dead_mv >= 1500;
                    assert(pv_lo(*c) >= 1500);
                    assert(!in_window(*c, *m));
                    assert(mid.window_ms == 0);
                }
            }
        }
        *self = post;
        duty
    }

    // ----- read-only accessors for indication, the command line and logs ---

    pub fn fault(&self) -> Option<Fault> { self.fault }
    pub fn duty(&self) -> u16 { self.prev_duty }
    pub fn done(&self) -> bool { self.done }
    pub fn stopped(&self) -> bool { self.stopped }
    pub fn in_session(&self) -> bool { self.in_session }
    pub fn session_ms(&self) -> u32 { self.session_ms }
    pub fn session_mas(&self) -> u32 { self.session_mas }
    pub fn window_ms(&self) -> u16 { self.window_ms }
    pub fn absent_ms(&self) -> u16 { self.absent_ms }
    pub fn pre_ms(&self) -> u32 { self.pre_ms }
    pub fn full_ms(&self) -> u32 { self.full_ms }

    /// Service mode (DIA-009): clear a latched fault after repair.  The
    /// pack must then be validated from scratch (SAF-001).
    pub fn service_clear(&mut self)
        ensures
            service_cleared(*old(self), *final(self)),
    {
        self.fault = None;
        self.window_ms = 0;
    }
}

} // verus!
