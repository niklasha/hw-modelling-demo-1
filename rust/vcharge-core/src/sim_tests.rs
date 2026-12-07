//! Closed-loop tests of the kernel against a simple plant on the host.
//! The QEMU board model is the real test bench; these catch logic errors
//! early and run in milliseconds.

extern crate std;
use std::vec::Vec;

use crate::config::*;
use crate::kernel::*;
use crate::led::*;
use crate::meas::*;
use crate::spec::*;
use crate::store::fault_name;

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
        let i_on = ((19.5 - 0.65 - self.ocv()) / r).clamp(0.0, 3.33);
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
            v2_sum: to_sum(v_shunt, 1_074e-6),
            ntc: (1024.0 * r_ntc / (r_ntc + 10e3)) as u16,
            bandgap: 225,
            gnd: 0,
            gate_high: false,
        }
    }
}

fn nmc(cells: u32, soc: f64) -> Plant {
    Plant { cells, cap_mah: 2500.0, soc, r_cell: 0.08, v_ocv_offset: 0.0, present: true,
            temp_c: 25.0, i_avg: 0.0, leak_a: 0.0, delivered_mah: 0.0 }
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
