//! vcharge: replacement firmware for the li-charger board.
//!
//! The control loop runs every 10 ms (PRF-001): sample, convert, one step
//! of the verified safety kernel, apply the duty, indicate, serve the
//! command line, service the watchdog.  Safety decisions are made only in
//! `vcharge_core::kernel`, which is proved against the formal specification
//! in `vcharge_core::spec`; this crate is the hardware shell around it.

#![no_std]
#![no_main]
#![deny(unsafe_code)]
#![feature(asm_experimental_arch)]

#[macro_use]
mod flash;

mod cli;
mod hal;
mod io;

use avr_device::atmega328p::Peripherals;
use vcharge_core::config::ValidConfig;
use vcharge_core::spec::Kernel;
use vcharge_core::led::{indication, led_on, pattern, Indication};
use vcharge_core::meas::{convert, Meas, Raw};
use vcharge_core::spec::Cmd;
use vcharge_core::store;

use flash::FStr;
use hal::Hal;
use io::{EeWriter, Io, Line, Out};

pub const VERSION: &str = "vcharge 0.1.0";
pub const HARDWARE: &str = "li-charger";

pub struct App {
    pub cfg: Option<ValidConfig>,
    /// Sequence number and slot of the stored configuration (CFG-004)
    pub seq: u16,
    pub slot: usize,
    pub kernel: Kernel,
    pub cmd: Cmd,
    pub stream: bool,
    pub ms: u32,
    pub meas: Option<Meas>,
    pub overruns: u16,
    pub reset_cause: u8,
    pub fault_code: u8,
    /// A long reply being written, and its next line
    pub report: Option<(cli::Report, u8)>,
    /// The session record last queued, and its sequence number and slot
    /// in the EEPROM ring (FLT-010)
    pub session_saved: store::Session,
    pub session_seq: u16,
    pub session_slot: usize,
}

impl App {
    /// The state name for the interface
    pub fn state(&self) -> FStr {
        if self.cfg.is_none() {
            return f!("no-config");
        }
        match indication(&self.kernel) {
            Indication::NoConfig => f!("no-config"),
            Indication::NoBattery => f!("no-battery"),
            Indication::Checking => f!("checking"),
            Indication::Charging => f!("charging"),
            Indication::Full => f!("full"),
            Indication::Stopped => f!("stopped"),
            Indication::Fault(_) => f!("fault"),
        }
    }
}

#[inline(never)]
fn load_config(hal: &Hal) -> (Option<ValidConfig>, u16, usize) {
    let mut rec = [[0u8; store::RECORD]; 2];
    for (k, base) in [store::CFG_A, store::CFG_B].iter().enumerate() {
        for i in 0..store::RECORD {
            rec[k][i] = hal.ee_read((base + i) as u16);
        }
    }
    let a = store::decode_record(&rec[0]);
    let b = store::decode_record(&rec[1]);
    match store::newest(a, b) {
        Some((c, seq, slot)) => match ValidConfig::new(c) {
            Ok(vc) => (Some(vc), seq, slot),
            // Stored but outside the hard limits: no charging (CFG-005)
            Err(_) => (None, seq, slot),
        },
        None => (None, 0, store::CFG_B),
    }
}

fn load_fault(hal: &Hal) -> Option<vcharge_core::spec::Fault> {
    let a = store::FAULT_REC as u16;
    store::decode_fault([hal.ee_read(a), hal.ee_read(a + 1), hal.ee_read(a + 2)])
}

/// The newest valid session record: (session, seq, slot)
fn load_session(hal: &Hal) -> Option<(store::Session, u16, usize)> {
    store::newest_session(|slot| {
        let base = store::session_addr(slot);
        let mut rec = [0u8; store::SESSION_REC];
        for (i, b) in rec.iter_mut().enumerate() {
            *b = hal.ee_read((base + i) as u16);
        }
        rec
    })
}

/// A kernel for the stored state: a session interrupted by a power loss
/// resumes with its budget plus the worst case that went unsaved (FLT-010)
fn boot_kernel(cfg: &Option<ValidConfig>, persisted: Option<vcharge_core::spec::Fault>,
               saved: Option<store::Session>) -> Kernel {
    match (cfg, saved) {
        (Some(vc), Some(s)) if s.active => {
            let r = store::session_resume(&s, store::session_q_step(vc.get()));
            Kernel::resume(persisted, r.ms, r.mas)
        }
        _ => Kernel::new(persisted),
    }
}

#[inline(never)]
fn kstep(k: &mut Kernel, vc: &ValidConfig, m: &Meas, cmd: Cmd) -> u16 {
    k.step(vc, m, cmd)
}

#[inline(never)]
fn kconvert(raw: &Raw, vc: &ValidConfig) -> Meas {
    convert(raw, vc)
}

#[avr_device::entry]
fn main() -> ! {
    let dp = Peripherals::take().unwrap();
    let hal = Hal::new(dp);
    hal.watchdog_start();
    let reset_cause = hal.reset_cause();

    let mut io = Io { out: Out::new(), line: Line::new(), ee: EeWriter::new() };
    hal.uart_init();
    hal.gate_init();
    hal.adc_init();
    hal.tick_init();

    let (cfg, seq, slot) = load_config(&hal);
    let persisted = load_fault(&hal);
    let session = load_session(&hal);
    let kernel = boot_kernel(&cfg, persisted, session.map(|(s, _, _)| s));
    let (session_seq, session_slot) = session.map(|(_, q, k)| (q, k)).unwrap_or((0, 0));
    let mut app = App {
        cfg,
        seq,
        slot,
        kernel,
        cmd: Cmd { stop: false, start: false },
        stream: false,
        ms: 0,
        meas: None,
        overruns: 0,
        reset_cause,
        fault_code: persisted.map(store::fault_code).unwrap_or(0),
        report: None,
        // What the EEPROM holds.  A resumed session is a save step past it,
        // so its counters, penalty included, are saved in the first cycle;
        // a stale record is overwritten once the kernel disagrees.
        session_saved: session.map(|(s, _, _)| s).unwrap_or(store::NO_SESSION),
        session_seq,
        session_slot,
    };

    io.out.nl().f(f!(VERSION)).f(f!(" on ")).f(f!(HARDWARE)).nl();
    io.out.f(f!("reset=")).u(reset_cause as u32).f(f!(" config="));
    io.out.f(if app.cfg.is_some() { f!("ok") } else { f!("none") });
    if persisted.is_some() {
        io.out.f(f!(" fault=")).f(cli::fault_name(persisted));
    }
    io.out.nl();

    let mut raw = Raw { v1_sum: 0, v2_sum: 0, zero_sum: 0, ntc: 0, bandgap: 0, gnd: 0, gate_high: false };
    hal.sample_slow(&mut raw, &mut io);
    let mut cycle: u32 = 0;

    loop {
        if hal.tick_wait(&mut io) {
            app.overruns = app.overruns.saturating_add(1);
        }
        cycle = cycle.wrapping_add(1);
        app.ms = app.ms.wrapping_add(10);

        // 1. Measure (PRF-001)
        hal.sample_fast(&mut raw, &mut io);
        if cycle % 10 == 0 {
            hal.sample_slow(&mut raw, &mut io);
        }

        // 2. Decide and act: only the kernel decides
        let ind = match &app.cfg {
            Some(vc) => {
                let m = kconvert(&raw, vc);
                let duty = kstep(&mut app.kernel, vc, &m, app.cmd);
                hal.gate_set(duty);
                app.meas = Some(m);
                indication(&app.kernel)
            }
            None => {
                hal.gate_off();
                Indication::NoConfig
            }
        };
        app.cmd = Cmd { stop: false, start: false };

        // 3. Keep a latched fault across power loss (FLT-003)
        let code = app.kernel.fault().map(store::fault_code).unwrap_or(0);
        if code != app.fault_code {
            app.fault_code = code;
            io.ee.queue_fault(store::encode_fault(app.kernel.fault()));
            if app.kernel.fault().is_some() {
                io.out.f(f!("fault ")).f(cli::fault_name(app.kernel.fault())).nl();
            }
        }

        // 3b. Keep the session budget across power loss (FLT-010)
        if let Some(vc) = &app.cfg {
            let now = store::Session {
                active: app.kernel.in_session(),
                ms: app.kernel.session_ms(),
                mas: app.kernel.session_mas(),
            };
            if store::session_save_due(&app.session_saved, &now, store::session_q_step(vc.get())) {
                app.session_seq = app.session_seq.wrapping_add(1);
                app.session_slot = (app.session_slot + 1) % store::SESSION_SLOTS;
                io.ee.queue_session(store::session_addr(app.session_slot) as u16,
                                    store::encode_session(&now, app.session_seq));
                app.session_saved = now;
            }
        }

        // 4. Indicate
        hal.led(led_on(&pattern(ind), app.ms));

        // 5. Command line and status stream
        match app.report {
            Some((r, k)) => {
                // Lines of a long reply, as the output ring has room
                let mut k = k as usize;
                while io.out.free() >= 64 {
                    if !cli::report_line(&app, r, k, &mut io.out) {
                        app.report = None;
                        break;
                    }
                    k += 1;
                    app.report = Some((r, k as u8));
                }
            }
            None => {
                if let Some(line) = io.line.text() {
                    match cli::handle(&mut app, &mut io.out, &mut io.ee, line) {
                        cli::Reply::Done => io.line.clear(),
                        cli::Reply::Report(r) => {
                            app.report = Some((r, 0));
                            io.line.clear();
                        }
                        cli::Reply::Later => {}
                    }
                }
            }
        }
        if app.stream && cycle % 100 == 0 {
            cli::stream_line(&app, &mut io.out);
        }

        // 6. One place, after the safety step (FSW-003)
        hal.watchdog_feed();
    }
}

/// Any panic: gate off without relying on the timer (FLT-001), then let
/// the watchdog reset the MCU.  The kernel's proofs exclude panics in the
/// verified code, so this guards the unverified shell.
#[panic_handler]
fn panic(_: &core::panic::PanicInfo) -> ! {
    // SAFETY: the panic path never returns to code that holds the
    // peripherals; only the gate and its pin are touched.
    #[allow(unsafe_code)]
    let dp = unsafe { Peripherals::steal() };
    dp.TC1.tccr1a.modify(|_, w| w.com1a().disconnected());
    dp.PORTB.portb.modify(|_, w| w.pb1().clear_bit());
    loop {}
}
