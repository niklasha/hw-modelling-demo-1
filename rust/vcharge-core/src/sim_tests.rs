//! Closed-loop tests of the kernel against a simple plant on the host.
//! The QEMU board model is the real test bench; these catch logic errors
//! early and run in milliseconds.

extern crate std;
use std::vec::Vec;

use crate::config::*;
use crate::kernel::*;
use crate::led::*;
use crate::limits::*;
use crate::meas::*;
use crate::spec::*;
use crate::store::*;

/// One series string on the li-charger power stage, PWM-averaged
struct Plant {
    cells: u32,
    cap_mah: f64,
    soc: f64,
    r_cell: f64,
    v_ocv_offset: f64,
    present: bool,
    temp_c: f64,
    i_avg: f64,
    /// Internal leak (a soft short), A: discharges the cell, unseen
    leak_a: f64,
    /// Charge delivered by the charger, mAh
    delivered_mah: f64,
    /// Current input frozen (R5 open): ADC1 holds this sum
    a1_hold: Option<u16>,
    /// Power path open (fuse, pack protection): no current, pack present
    path_open: bool,
    /// The ADC's offset error in counts at the 1.1 V reference: added to
    /// the shunt channel and read by the GND channel (VC-3).  The voltage
    /// channel is taken as calibrated at its operating point.
    adc_zero: u16,
}

impl Plant {
    fn ocv(&self) -> f64 {
        // NMC-like: 3.0 V empty, 4.2 V full, steeper at the ends
        let s = self.soc.clamp(0.0, 1.05);
        let v = 3.0 + 1.0 * s + 0.2 * s * s - 0.25 * (-s * 12.0).exp();
        self.cells as f64 * v + self.v_ocv_offset
    }

    fn step(&mut self, duty: u16, dt: f64) {
        let d = duty as f64 / 1024.0;
        if !self.present {
            self.i_avg = 0.0;
            return;
        }
        let r = 0.74 + self.cells as f64 * self.r_cell;
        let i_on = if self.path_open { 0.0 } else { ((19.5 - 0.65 - self.ocv()) / r).clamp(0.0, 3.33) };
        self.i_avg = d * i_on;
        self.delivered_mah += self.i_avg * dt / 3.6;
        self.soc += (self.i_avg - self.leak_a) * dt / 3600.0 / (self.cap_mah / 1000.0);
    }

    fn raw(&self) -> Raw {
        let (v_pack, i) = if self.present {
            (self.ocv() + self.i_avg * self.cells as f64 * self.r_cell, self.i_avg)
        } else {
            (0.0, 0.0)
        };
        let v_shunt = i * 0.5;
        let v1 = v_pack + v_shunt;
        let to_sum = |v: f64, lsb: f64| ((v / lsb * 16.0) as i64).clamp(0, 16 * 1023) as u16;
        let t = self.temp_c + 273.15;
        let r_ntc = 10e3 * (3435.0 * (1.0 / t - 1.0 / 298.15)).exp();
        Raw {
            v1_sum: to_sum(v1, 20_410e-6),
            v2_sum: self.a1_hold.unwrap_or(to_sum(v_shunt, 1_074e-6)) + 16 * self.adc_zero,
            zero_sum: 16 * self.adc_zero,
            ntc: (1024.0 * r_ntc / (r_ntc + 10e3)) as u16,
            bandgap: 225,
            gnd: 0,
            gate_high: false,
        }
    }

    /// R5 opens: ADC1 keeps the reading it has now
    fn freeze_a1(&mut self) {
        self.a1_hold = Some(self.raw().v2_sum);
    }

    /// R5 opens while the A1 filter is charging or discharging: ADC1 keeps
    /// a reading of `i_a`
    fn freeze_a1_at(&mut self, i_a: f64) {
        self.a1_hold = Some((i_a * 0.5 / 1_074e-6 * 16.0) as u16);
    }
}

fn nmc(cells: u32, soc: f64) -> Plant {
    Plant { cells, cap_mah: 2500.0, soc, r_cell: 0.08, v_ocv_offset: 0.0, present: true,
            temp_c: 25.0, i_avg: 0.0, leak_a: 0.0, delivered_mah: 0.0, a1_hold: None,
            path_open: false, adc_zero: 0 }
}

struct Run {
    k: Kernel,
    cfg: ValidConfig,
    t_ms: u64,
    max_v_mv: u16,
    max_i_ma: u16,
    log: Vec<(u64, u16, u16, u16)>,
}

impl Run {
    fn new(c: Config) -> Run {
        Run { k: Kernel::new(None), cfg: ValidConfig::new(c).unwrap(), t_ms: 0,
              max_v_mv: 0, max_i_ma: 0, log: Vec::new() }
    }

    fn run(&mut self, p: &mut Plant, secs: f64, cmd: Cmd) {
        let n = (secs * 100.0) as u64;
        for _ in 0..n {
            let m = convert(&p.raw(), &self.cfg);
            let d = self.k.step(&self.cfg, &m, cmd);
            p.step(d, 0.010);
            self.t_ms += 10;
            if d > 0 {
                self.max_v_mv = self.max_v_mv.max(m.v_mv());
                self.max_i_ma = self.max_i_ma.max(m.i_ma());
            }
            if self.t_ms % 1000 == 0 {
                self.log.push((self.t_ms, d, m.v_mv(), m.i_ma()));
            }
        }
    }
}

const NONE: Cmd = Cmd { stop: false, start: false };

#[test]
fn charges_to_full_and_stops() {
    let mut p = nmc(1, 0.1);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 1.5, NONE);
    assert!(r.k.duty() > 0, "charging after validation");
    r.run(&mut p, 4.0 * 3600.0, NONE);
    assert!(r.k.done(), "terminated, fault {:?}", r.k.fault().map(fault_name));
    assert_eq!(r.k.duty(), 0);
    assert!(p.soc > 0.95, "soc {}", p.soc);
    // Never above the guard while the gate was on, CV steady near 4.2 V
    assert!(r.max_v_mv <= 4225, "max {}", r.max_v_mv);
    assert!(r.max_i_ma <= 1050, "max i {}", r.max_i_ma);
    assert_eq!(indication(&r.k), Indication::Full);
}

#[test]
fn reaches_cc_current_quickly() {
    let mut p = nmc(1, 0.4);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 1.0 + 5.0, NONE);
    let i = (p.i_avg * 1000.0) as u32;
    assert!((950..=1050).contains(&i), "PRF-004: i {} mA after 5 s", i);
}

#[test]
fn precharges_a_low_cell() {
    let mut p = nmc(1, 0.0);
    p.v_ocv_offset = -0.4; // 2.35 V: below V_pre 2.8, above V_dead 2.0
    let mut r = Run::new(factory_default());
    r.run(&mut p, 20.0, NONE);
    let i = (p.i_avg * 1000.0) as u32;
    assert!(i <= 210 && i >= 150, "pre-charge current {}", i);
}

#[test]
fn dead_pack_is_refused() {
    let mut p = nmc(1, 0.0);
    p.v_ocv_offset = -1.3; // ~1.45 V, below V_dead
    let mut r = Run::new(factory_default());
    r.run(&mut p, 5.0, NONE);
    assert_eq!(r.k.duty(), 0);
    assert!(matches!(r.k.fault(), Some(Fault::DamagedPack)));
    // ... and stays refused when its voltage recovers
    p.v_ocv_offset = 0.0;
    r.run(&mut p, 5.0, NONE);
    assert_eq!(r.k.duty(), 0);
    // until it is removed for 2 s
    p.present = false;
    r.run(&mut p, 2.5, NONE);
    assert!(r.k.fault().is_none());
    p.present = true;
    r.run(&mut p, 2.0, NONE);
    assert!(r.k.duty() > 0);
}

#[test]
fn lfp_profile_stops_at_3v6() {
    let mut c = factory_default();
    c.chemistry = crate::limits::Chemistry::Lfp;
    c.v_chg_mv = 3600;
    c.v_rechg_mv = 3450;
    c.v_pre_mv = 2500;
    let mut p = nmc(1, 0.5);
    p.v_ocv_offset = -0.5; // an LFP-ish 3.1 .. 3.6 V curve
    let mut r = Run::new(c);
    r.run(&mut p, 3.0 * 3600.0, NONE);
    assert!(r.max_v_mv <= 3625, "LFP max {}", r.max_v_mv);
}

#[test]
fn three_cell_pack_refused_by_four_cell_profile() {
    let mut c = factory_default();
    c.cells = 4;
    let mut p = nmc(3, 0.5); // 3S at ~11.6 V, inside 4 x 2.0 .. 4 x 4.225
    let mut r = Run::new(c);
    r.run(&mut p, 5.0, NONE);
    assert_eq!(r.k.duty(), 0, "BAT-002");
}

#[test]
fn too_hot_too_cold() {
    let mut p = nmc(1, 0.5);
    p.temp_c = 50.0;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 3.0, NONE);
    assert_eq!(r.k.duty(), 0, "SAF-010 hot");
    p.temp_c = 5.0; // cool region: half current
    r.run(&mut p, 10.0, NONE);
    let i = (p.i_avg * 1000.0) as u32;
    assert!(i > 400 && i <= 525, "SAF-011 cool: {} mA", i);
    p.temp_c = 70.0; // above T_max + 10 K: latched (the jump may trip SAF-012 first)
    r.run(&mut p, 2.0, NONE);
    assert!(matches!(r.k.fault(), Some(Fault::OverTemperature) | Some(Fault::ThermalRate)),
            "{:?}", r.k.fault().map(fault_name));
    p.temp_c = 25.0;
    r.run(&mut p, 5.0, NONE);
    assert!(r.k.fault().is_some(), "needs removal too");
}

#[test]
fn over_temperature_latches_without_a_session() {
    let mut p = nmc(1, 0.5);
    p.temp_c = 60.0;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 2.0, NONE);
    assert!(matches!(r.k.fault(), Some(Fault::OverTemperature)), "{:?}", r.k.fault().map(fault_name));
    assert_eq!(indication(&r.k), Indication::Fault(2));
}

#[test]
fn heating_too_fast_stops() {
    let mut p = nmc(1, 0.3);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 5.0, NONE);
    for _ in 0..60 {
        p.temp_c += 0.1; // 6 degC/min > 2 degC/min
        r.run(&mut p, 1.0, NONE);
    }
    assert!(matches!(r.k.fault(), Some(Fault::ThermalRate)), "{:?}", r.k.fault().map(fault_name));
}

#[test]
fn stop_and_start() {
    let mut p = nmc(1, 0.5);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 3.0, NONE);
    assert!(r.k.duty() > 0);
    r.run(&mut p, 0.01, Cmd { stop: true, start: false });
    assert_eq!(r.k.duty(), 0, "UI-006");
    r.run(&mut p, 2.0, NONE);
    assert_eq!(r.k.duty(), 0);
    r.run(&mut p, 0.01, Cmd { stop: false, start: true });
    r.run(&mut p, 1.0, NONE);
    assert!(r.k.duty() > 0);
}

#[test]
fn removal_mid_charge_returns_to_waiting() {
    let mut p = nmc(1, 0.5);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 5.0, NONE);
    p.present = false;
    r.run(&mut p, 0.5, NONE);
    assert_eq!(r.k.duty(), 0);
    assert_eq!(indication(&r.k), Indication::NoBattery);
    assert!(!r.k.in_session());
}

#[test]
fn session_time_limit() {
    let mut c = factory_default();
    c.t_chg_max_s = 600;
    let mut p = nmc(1, 0.1);
    p.cap_mah = 100_000.0; // never fills
    let mut r = Run::new(c);
    r.run(&mut p, 700.0, NONE);
    assert!(matches!(r.k.fault(), Some(Fault::SessionLimit)));
    assert_eq!(r.k.duty(), 0);
}

#[test]
fn leaky_cell_stops_at_1_3_c_nom() {
    // SAF-009: a soft short absorbs the charge, the voltage never reaches
    // CV, and the session must end at 1.3 x C_nom delivered
    let mut c = factory_default();
    c.c_nom_mah = 500;
    c.i_chg_ma = 500;
    c.i_pre_ma = 50;
    c.i_term_ma = 25;
    let mut p = nmc(1, 0.5);
    p.cap_mah = 500.0;
    p.leak_a = 0.45;
    let mut r = Run::new(c);
    r.run(&mut p, 2.5 * 3600.0, NONE);
    assert!(matches!(r.k.fault(), Some(Fault::SessionLimit)), "fault {:?}", r.k.fault().map(fault_name));
    assert_eq!(r.k.duty(), 0);
    assert!(p.delivered_mah <= 1.3 * 500.0 * 1.01, "delivered {} mAh", p.delivered_mah);
    assert!(p.delivered_mah >= 1.3 * 500.0 * 0.97, "stopped early: {} mAh", p.delivered_mah);
}

/// The shell's session persistence (FLT-010) around a `Run`: saves as
/// `vcharge-avr` does, and a power loss rebuilds the kernel from the ring
struct Persisted {
    ring: [[u8; SESSION_REC]; SESSION_SLOTS],
    saved: Session,
    seq: u16,
    slot: usize,
}

impl Persisted {
    fn new() -> Persisted {
        Persisted { ring: [[0xFF; SESSION_REC]; SESSION_SLOTS], saved: NO_SESSION, seq: 0, slot: 0 }
    }

    fn run(&mut self, r: &mut Run, p: &mut Plant, secs: f64) {
        let q = session_q_step(r.cfg.get());
        for _ in 0..(secs * 100.0) as u64 {
            r.run(p, 0.01, NONE);
            let now = Session { active: r.k.in_session(), ms: r.k.session_ms(), mas: r.k.session_mas() };
            if session_save_due(&self.saved, &now, q) {
                self.seq = self.seq.wrapping_add(1);
                self.slot = (self.slot + 1) % SESSION_SLOTS;
                self.ring[self.slot] = encode_session(&now, self.seq);
                self.saved = now;
            }
        }
    }

    /// Power loss, then power-up.  `tear` corrupts the newest record, as
    /// if the power failed while it was being written.
    fn power_cycle(&mut self, r: &mut Run, tear: bool) {
        if tear {
            self.ring[self.slot][12] ^= 0x5A;
        }
        let newest = newest_session(|i| self.ring[i]);
        r.k = match newest {
            Some((s, _, _)) if s.active => {
                let s = session_resume(&s, session_q_step(r.cfg.get()));
                Kernel::resume(None, s.ms, s.mas)
            }
            _ => Kernel::new(None),
        };
        self.saved = newest.map(|(s, _, _)| s).unwrap_or(NO_SESSION);
        let (seq, slot) = newest.map(|(_, q, k)| (q, k)).unwrap_or((0, 0));
        self.seq = seq;
        self.slot = slot;
    }
}

#[test]
fn leaky_cell_stops_at_1_3_c_nom_across_power_loss() {
    // FLT-010: power blips every 20 s, each tearing the newest record, must
    // not hand the session budget back.  The resumed counters cover the
    // charge really delivered at every restart.
    let mut c = factory_default();
    c.c_nom_mah = 500;
    c.i_chg_ma = 500;
    c.i_pre_ma = 50;
    c.i_term_ma = 25;
    let mut p = nmc(1, 0.5);
    p.cap_mah = 500.0;
    p.leak_a = 0.45;
    let mut r = Run::new(c);
    let mut e = Persisted::new();
    let mut restarts = 0;
    while r.k.fault().is_none() && r.t_ms < 3 * 3600 * 1000 {
        e.run(&mut r, &mut p, 20.0);
        if r.k.fault().is_some() {
            break;
        }
        e.power_cycle(&mut r, restarts % 2 == 1);
        restarts += 1;
        assert!(r.k.in_session(), "session lost at restart {}", restarts);
        assert!(r.k.session_mas() as f64 >= p.delivered_mah * 3.6 * 0.99,
                "restart {}: resumed {} mAs, delivered {} mAh", restarts, r.k.session_mas(), p.delivered_mah);
    }
    assert!(matches!(r.k.fault(), Some(Fault::SessionLimit)), "fault {:?}", r.k.fault().map(fault_name));
    assert!(p.delivered_mah <= 1.3 * 500.0 * 1.01, "delivered {} mAh", p.delivered_mah);
    // Each restart may spend a save step (and the lag) of budget, no more
    let spent = (restarts as f64) * (500.0 * 1.3 / SESSION_SAVE_DIV as f64 + SESSION_LAG_MAS as f64 / 3600.0);
    assert!(p.delivered_mah + spent >= 1.3 * 500.0 * 0.97,
            "stopped early: {} mAh after {} restarts", p.delivered_mah, restarts);
}

#[test]
fn normal_charge_survives_occasional_power_loss() {
    // A blip every 10 minutes through a full 2.5 Ah charge: the penalty
    // per restart must leave enough of the budget to finish
    let mut p = nmc(1, 0.1);
    let mut r = Run::new(factory_default());
    let mut e = Persisted::new();
    for i in 0..30 {
        e.run(&mut r, &mut p, 600.0);
        if r.k.done() || r.k.fault().is_some() {
            break;
        }
        e.power_cycle(&mut r, i % 2 == 0);
    }
    assert!(r.k.done(), "terminated, fault {:?}", r.k.fault().map(fault_name));
    assert!(p.soc > 0.95, "soc {}", p.soc);
}

#[test]
fn config_validation() {
    let ok = factory_default();
    assert!(validate(&ok).is_ok());
    let mut c = ok;
    c.v_chg_mv = 4300;
    assert!(matches!(validate(&c), Err(CfgError::VoltageOrder)));
    let mut c = ok;
    c.c_nom_mah = 100; // 100 mAh cell, 1 C pulse rating: 3.3 A pulses are 33 C
    c.i_chg_ma = 100;
    c.i_pre_ma = 10;
    c.i_term_ma = 10;
    c.i_cell_max_ma = 100;
    c.i_pulse_max_ma = 200;
    assert!(validate(&c).is_err());
    c.i_pulse_max_ma = 0;
    assert!(matches!(validate(&c), Err(CfgError::CurrentOrder) | Err(CfgError::PulseCurrent)));
}

#[test]
fn full_pack_terminates_without_charging() {
    // OCV 4.205 V: above the regulator's hold band, so it never proposes a
    // pulse.  Termination must not need the gate on (spec::at_cv).
    let mut p = nmc(1, 1.0);
    p.v_ocv_offset = 0.005;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 8.0, NONE);
    assert!(r.k.done(), "not terminated, fault {:?}", r.k.fault().map(fault_name));
    assert!(r.k.fault().is_none(), "fault {:?}", r.k.fault().map(fault_name));
    assert_eq!(r.max_i_ma, 0, "the gate was never on");
    assert_eq!(indication(&r.k), Indication::Full);
}

#[test]
fn stop_pauses_termination() {
    // A stopped charge did not end on I_term: no "full" while stopped
    let mut p = nmc(1, 1.0);
    p.v_ocv_offset = 0.005;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 0.01, Cmd { stop: true, start: false });
    r.run(&mut p, 8.0, NONE);
    assert!(!r.k.done());
    r.run(&mut p, 0.01, Cmd { stop: false, start: true });
    r.run(&mut p, 8.0, NONE);
    assert!(r.k.done());
}

#[test]
fn pack_at_4v1_charges_without_fault() {
    // On the AVR build this latched over-voltage after 100 ms: the low
    // byte of every threshold was lost (tools/avr_codegen_check.py)
    let mut p = nmc(1, 0.92);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 3.0, NONE);
    assert!(r.k.fault().is_none(), "fault {:?}", r.k.fault().map(fault_name));
    assert!(r.k.duty() > 0);
}

#[test]
fn nearly_full_cell_tops_off_without_false_internal_short() {
    // BAT-010 compares the CV current with its session minimum.  A cell
    // inserted (or a session resumed) at 4.16-4.19 V is in the CV band at
    // the first gate pulse, while the regulator is still ramping; taking
    // that ramp current as the minimum latched internal-short a minute
    // later on every such healthy cell.
    for soc in [0.97, 0.98, 0.985, 0.99] {
        let mut p = nmc(1, soc);
        let mut r = Run::new(factory_default());
        r.run(&mut p, 2.0 * 3600.0, NONE);
        assert!(r.k.fault().is_none(), "soc {}: fault {:?}", soc, r.k.fault().map(fault_name));
        assert!(r.k.done(), "soc {}: not terminated", soc);
    }
}

// ----- the current-sense probe (VC-1: SAF-016, FLT-005) --------------------

impl Kernel {
    /// The cycle just run was a probe: the gate is off for one cycle
    fn probing(&self) -> bool {
        self.prev_duty == 0 && self.probe_ms >= PROBE_PERIOD_MS
    }
}

/// R5 open (ADC1 frozen) at every phase of the probe period, in CC and in
/// pre-charge: a latched fault and the gate off within the 1 s reaction
/// time.  Frozen at a reading with current, the probe latches the
/// sense-chain fault; frozen while the gate was off for a probe (reading
/// 0), the no-current monitor latches first.
#[test]
fn frozen_current_sense_latches_within_1_s() {
    for (phase_name, soc, offset) in [("cc", 0.4, 0.0), ("pre-charge", 0.0, -0.4)] {
        let mut worst_ms = 0;
        let mut sense = 0;
        for phase in 0..(PROBE_PERIOD_MS / 10 + 2) {
            let mut p = nmc(1, soc);
            p.v_ocv_offset = offset;
            let mut r = Run::new(factory_default());
            r.run(&mut p, 5.0 + phase as f64 * 0.01, NONE);
            assert!(r.k.fault().is_none(), "{phase_name}: fault before the test");
            p.freeze_a1();
            let frozen_ma = convert(&p.raw(), &r.cfg).i_ma();
            let mut ms = 0;
            while r.k.fault().is_none() && ms < 2000 {
                r.run(&mut p, 0.01, NONE);
                ms += 10;
            }
            let want = if frozen_ma >= I_OPEN_MA { Fault::SenseChain } else { Fault::NoCurrent };
            assert!(r.k.fault().is_some_and(|f| fault_name(f) == fault_name(want)),
                    "{phase_name} phase {phase}: frozen at {frozen_ma} mA, fault {:?} after {ms} ms",
                    r.k.fault().map(fault_name));
            assert!(ms <= 1000, "{phase_name} phase {phase}: latched after {ms} ms");
            assert_eq!(r.k.duty(), 0);
            sense += (frozen_ma >= I_OPEN_MA) as u32;
            worst_ms = worst_ms.max(ms);
        }
        assert!(sense >= PROBE_PERIOD_MS as u32 / 10, "{phase_name}: {sense} frozen with current");
        std::println!("{phase_name}: frozen current sense latched within {worst_ms} ms");
    }
}

/// A working current input passes every probe over a whole charge, and
/// the charge still terminates on I_term (probes during the termination
/// debounce hold it rather than restart it)
#[test]
fn healthy_sense_passes_every_probe() {
    let mut p = nmc(1, 0.1);
    let mut r = Run::new(factory_default());
    let (mut probes, mut in_term) = (0u32, 0u32);
    for _ in 0..(4 * 3600 * 100) {
        r.run(&mut p, 0.01, NONE);
        assert_eq!(r.k.probe_fails, 0, "t={} ms", r.t_ms);
        if r.k.probing() {
            probes += 1;
            in_term += (r.k.term_ms > 0) as u32;
        }
        if r.k.done() {
            break;
        }
    }
    assert!(r.k.done(), "terminated, fault {:?}", r.k.fault().map(fault_name));
    assert!(r.k.fault().is_none());
    assert!(probes > 1000, "{probes} probes");
    assert!(in_term > 0, "no probe during the termination debounce");
    std::println!("{probes} probes, {in_term} of them during the termination debounce");
}

/// The cost of probing in CC: one cycle in PROBE_PERIOD_MS / 10 + 1
/// without charge, the duty resumed where it was
#[test]
fn probes_cost_little_charge_rate() {
    let mut p = nmc(1, 0.3);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 5.0, NONE);
    let (mut all, mut on, mut n, mut n_on, mut probes) = (0.0, 0.0, 0u32, 0u32, 0u32);
    for _ in 0..6000 {
        r.run(&mut p, 0.01, NONE);
        assert_eq!(indication(&r.k), Indication::Charging, "a probe is part of charging");
        all += p.i_avg;
        n += 1;
        if r.k.duty() > 0 {
            on += p.i_avg;
            n_on += 1;
        } else {
            probes += r.k.probing() as u32;
        }
    }
    let (avg, avg_on) = (all / n as f64 * 1000.0, on / n_on as f64 * 1000.0);
    std::println!("CC: {avg:.1} mA average, {avg_on:.1} mA with the gate on, {probes} probes in 60 s");
    assert_eq!(n - n_on, probes, "every gate-off cycle in CC is a probe");
    assert!(probes >= 140 && probes <= 150, "{probes} probes");
    assert!(avg >= 0.97 * avg_on, "{avg} vs {avg_on}");
    assert!(avg >= 950.0 && avg_on <= 1010.0, "{avg} / {avg_on}");
}

/// BAT-010 with probes: a CV current rising above 1.2 x its minimum for
/// RISE_MS still latches.  (A probe restarting the rise timer every
/// 410 ms would hide it for ever.)
#[test]
fn rise_detector_survives_probes() {
    let mut p = nmc(1, 0.96);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 300.0, NONE);
    assert!(r.k.fault().is_none() && !r.k.done());
    let i_min = r.k.i_min_cv;
    assert!(i_min < 1000, "in CV: {i_min} mA");
    // A soft short pulls the EMF down 30 mV: the CV current rises by
    // about 375 mA, past 1.2 x its minimum + 10 mA
    p.v_ocv_offset = -0.03;
    let mut probes = 0;
    let mut ms = 0;
    while r.k.fault().is_none() && ms < 90_000 {
        r.run(&mut p, 0.01, NONE);
        ms += 10;
        probes += r.k.probing() as u32;
    }
    assert!(matches!(r.k.fault(), Some(Fault::InternalShort)),
            "fault {:?} after {ms} ms", r.k.fault().map(fault_name));
    assert!(ms <= RISE_MS as u32 + 10_000, "{ms} ms");
    assert!(probes > 100, "{probes} probes");
    assert_eq!(r.k.i_min_cv, i_min.min(r.k.i_min_cv), "minimum never dragged to the probe's 0 mA");
    assert!(r.k.i_min_cv > 100, "i_min_cv {}", r.k.i_min_cv);
}

/// SAF-007 with probes, on a pack whose IR drop at I_term is wider than
/// the CV band: a probe's gate-off reading is outside the band.  A probe
/// restarting the termination debounce every 410 ms would hold off
/// termination until the current had fallen far below I_term (here 23
/// minutes later, at 71 mA, where the gate-off reading is back in band).
#[test]
fn termination_survives_probes() {
    let mut p = nmc(1, 0.97);
    p.r_cell = 0.3; // 30 mV at 100 mA: the CV band is 20 mV
    let mut r = Run::new(factory_default());
    let (mut ms, mut first_term_ms) = (0, None);
    let mut probes_out_of_band = 0;
    while !r.k.done() && r.k.fault().is_none() && ms < 3_600_000 {
        r.run(&mut p, 0.01, NONE);
        ms += 10;
        if r.k.term_ms > 0 && first_term_ms.is_none() {
            first_term_ms = Some(ms);
        }
        if r.k.probing() && first_term_ms.is_some() {
            // the measurement the check cycle will see: gate off
            probes_out_of_band += (convert(&p.raw(), &r.cfg).v_mv() + 20 < 4200) as u32;
        }
    }
    assert!(r.k.done(), "not terminated after {ms} ms, fault {:?}", r.k.fault().map(fault_name));
    assert!(r.k.fault().is_none());
    let took = ms - first_term_ms.unwrap();
    assert!(took <= TERM_MS as u32 + 500, "terminated {took} ms after the current reached I_term");
    assert!(probes_out_of_band >= 10, "{probes_out_of_band} probes read outside the CV band");
}

/// R5 open while a probe switches the gate, in CC and in pre-charge: the
/// A1 filter, discharging after the gate went off or charging after it
/// came back on, holds a reading anywhere between 0 and the current.  On
/// a reading below the current the regulator would raise the duty, and the
/// real current with it, every cycle until the probes latched the fault
/// (in the safety suite, 0.12 A average in pre-charge at I_pre = 0.1 A).
/// The duty must not rise above the one the probe interrupted, and the
/// fault must latch within the 1 s reaction time.
#[test]
fn current_sense_frozen_during_a_probe() {
    for (phase_name, soc, offset) in [("cc", 0.4, 0.0), ("pre-charge", 0.0, -0.4)] {
        let mut worst_ms = 0;
        for frac in [0.0, 0.1, 0.3, 0.5, 0.7, 0.9, 0.95, 0.99] {
            // falling: frozen before the check cycle's measurement;
            // rising: after it, while the gate comes back on
            for rising in [false, true] {
                let mut p = nmc(1, soc);
                p.v_ocv_offset = offset;
                let mut r = Run::new(factory_default());
                r.run(&mut p, 5.0, NONE);
                let mut ms = 0;
                while !r.k.probing() && ms < 1000 {
                    r.run(&mut p, 0.01, NONE);
                    ms += 10;
                }
                assert!(r.k.probing() && r.k.fault().is_none(), "{phase_name}: no probe");
                let (i_before, resume) = (r.k.probe_i, r.k.probe_duty);
                assert!(resume > 0);
                let mut ms = 0;
                if rising {
                    r.run(&mut p, 0.01, NONE);
                    ms += 10;
                }
                p.freeze_a1_at(frac * i_before as f64 / 1000.0);
                let frozen_ma = convert(&p.raw(), &r.cfg).i_ma();
                let mut max_duty = 0;
                while r.k.fault().is_none() && ms < 2000 {
                    r.run(&mut p, 0.01, NONE);
                    ms += 10;
                    max_duty = max_duty.max(r.k.duty());
                }
                let what = std::format!("{phase_name} frozen at {frozen_ma} of {i_before} mA, \
                                         {}", if rising { "rising" } else { "falling" });
                assert!(max_duty <= resume, "{what}: duty {max_duty} above {resume}");
                let want = if frozen_ma >= I_OPEN_MA { Fault::SenseChain } else { Fault::NoCurrent };
                assert!(r.k.fault().is_some_and(|f| fault_name(f) == fault_name(want)),
                        "{what}: fault {:?} after {ms} ms", r.k.fault().map(fault_name));
                assert!(ms <= 1000, "{what}: latched after {ms} ms");
                worst_ms = worst_ms.max(ms);
            }
        }
        std::println!("{phase_name}: frozen during a probe, latched within {worst_ms} ms");
    }
}

/// A check cycle whose gate-off reading is above the CV target (the
/// cell's rest voltage plus noise at the end of CV) lowers the duty the
/// probe interrupted by one step rather than ending the CV taper.  (With
/// the voltage's falling rule counted from the check cycle's own previous
/// duty, 0, the safety suite's 1S full cycle, a 20 mAh pack with a 10 mA
/// load, sat at no current below the CV band and never terminated.)
#[test]
fn probe_above_target_resumes_cv() {
    let mut p = nmc(1, 0.97);
    let mut r = Run::new(factory_default());
    r.run(&mut p, 60.0, NONE);
    assert!(r.k.fault().is_none() && !r.k.done());
    let mut ms = 0;
    while !r.k.probing() && ms < 1000 {
        r.run(&mut p, 0.01, NONE);
        ms += 10;
    }
    assert!(r.k.probing(), "no probe in {ms} ms");
    let resume = r.k.probe_duty;
    assert!(resume > 1, "in CV at duty {resume}");
    // The gate is off: the reading is the rest voltage, here 6 mV high
    p.v_ocv_offset = 4.206 - p.ocv();
    let m = convert(&p.raw(), &r.cfg);
    assert!(m.v_mv() > 4200 && m.v_mv() < 4215, "{} mV", m.v_mv());
    let d = r.k.step(&r.cfg, &m, NONE);
    assert_eq!(d, resume - 1, "check cycle above target");
    p.v_ocv_offset = 0.0;
    p.step(d, 0.010);
    r.run(&mut p, 1.0, NONE);
    assert!(r.k.duty() > 0 && r.k.fault().is_none());
}

/// SAF-015 with probes: the power path opening at any phase of the probe
/// period latches the no-current fault in NOI_LATCH_MS.  (A probe
/// restarting the no-current timer would stretch it to 600 ms or more,
/// and pack removal must be seen within 500 ms.)
#[test]
fn no_current_latch_survives_probes() {
    let mut worst = 0;
    for phase in 0..(PROBE_PERIOD_MS / 10 + 2) {
        let mut p = nmc(1, 0.4);
        let mut r = Run::new(factory_default());
        r.run(&mut p, 5.0 + phase as f64 * 0.01, NONE);
        p.path_open = true;
        let mut ms = 0;
        while r.k.fault().is_none() && ms < 2000 {
            r.run(&mut p, 0.01, NONE);
            ms += 10;
        }
        assert!(matches!(r.k.fault(), Some(Fault::NoCurrent)),
                "phase {phase}: fault {:?}", r.k.fault().map(fault_name));
        worst = worst.max(ms);
    }
    assert!(worst <= NOI_LATCH_MS as u32 + 2 * CYCLE_MS as u32, "{worst} ms");
}

// ----- the ADC's offset error (VC-3) ----------------------------------------

#[test]
fn adc_offset_does_not_fail_the_probe() {
    // 4 counts read as 8.6 mA through the shunt with no current: above the
    // probe's 5 mA, so before the GND channel was subtracted every probe
    // failed and sense-chain latched on a healthy board
    let mut p = nmc(1, 0.4);
    p.adc_zero = 4;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 30.0, NONE);
    assert!(r.k.fault().is_none(), "fault {:?}", r.k.fault().map(fault_name));
    let i = (p.i_avg * 1000.0) as u32;
    assert!((900..=1050).contains(&i), "i {} mA", i);
}

#[test]
fn adc_offset_does_not_hide_an_open_path() {
    // With the offset an open path read 8.6 mA with the gate on, above the
    // no-current monitor's 5 mA
    let mut p = nmc(1, 0.4);
    p.adc_zero = 4;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 5.0, NONE);
    p.path_open = true;
    r.run(&mut p, 1.0, NONE);
    assert!(matches!(r.k.fault(), Some(Fault::NoCurrent)), "fault {:?}", r.k.fault().map(fault_name));
}

#[test]
fn implausible_adc_offset_is_an_adc_fault() {
    // 9 counts (9.7 mV) is beyond any working converter: ADC fault
    let mut p = nmc(1, 0.4);
    p.adc_zero = 9;
    let mut r = Run::new(factory_default());
    r.run(&mut p, 3.0, NONE);
    assert_eq!(r.k.duty(), 0);
    assert!(r.k.fault().is_some(), "no fault");
}
