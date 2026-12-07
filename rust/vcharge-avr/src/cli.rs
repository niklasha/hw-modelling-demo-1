//! Text command line on USART0 (115200 8N1).
//!
//! Every reply line is `key=value` or starts with `ok` / `error`, so tools
//! can parse it (CFG-008, DIA-007).  Configuration changes go through
//! `ValidConfig::new`, the one validating function (CFG-001); a rejected
//! change names the parameter and leaves the old configuration (CFG-002).
//! No command can clear a latched fault or skip validation (UI-005).
//!
//! Long replies (`status`, `params`, `config`) are written a line at a
//! time, when the output ring has room, so the control loop never waits
//! for the serial port.  The next command is read once a reply is out.

use vcharge_core::config::{factory_default, CfgError, Config, ValidConfig};
use vcharge_core::params;
use vcharge_core::spec::{Cmd, Fault, Kernel};
use vcharge_core::store;

use crate::flash::{FStr, FTab};
use crate::io::{EeWriter, Out};
use crate::{App, HARDWARE, VERSION};

/// A reply written over several control cycles
#[derive(Clone, Copy)]
pub enum Report {
    Status,
    Params,
    Config,
}

/// What became of a command line
pub enum Reply {
    /// Answered; the line can go
    Done,
    /// Answered by a long reply, written a line per cycle
    Report(Report),
    /// Needs the EEPROM writer, which is busy with the previous record
    /// (about 0.2 s): keep the line and try again next cycle
    Later,
}

const COMMANDS: [&str; 11] =
    ["help", "version", "status", ".", "params", "config", "set", "factory", "stop", "start", "stream"];

const STATUS_KEYS: [&str; 17] = [
    "state", "fault", "v_mv", "i_ma", "t_dc", "ntc_ok", "adc_ok", "duty", "window_ms", "session_s",
    "session_mah", "pre_s", "done", "uptime_s", "overruns", "dropped", "reset",
];

fn param_names() -> FTab {
    ftab!(params::PARAM_NAMES)
}

pub fn fault_name(x: Option<Fault>) -> FStr {
    match x {
        Some(x) => ftab!(store::FAULT_NAMES).get(store::fault_index(x)),
        None => f!("none"),
    }
}

fn words(line: &[u8]) -> ([&[u8]; 4], usize) {
    let mut w: [&[u8]; 4] = [&[]; 4];
    let mut n = 0;
    for part in line.split(|&b| b == b' ').filter(|p| !p.is_empty()) {
        if n == 4 {
            return (w, 5);
        }
        w[n] = part;
        n += 1;
    }
    (w, n)
}

fn cfg_error(e: CfgError) -> FStr {
    match e {
        CfgError::Cells => f!("cells"),
        CfgError::Capacity => f!("c_nom"),
        CfgError::VoltageOrder => f!("v_pre<v_rechg<v_chg<=v_chg_max"),
        CfgError::CurrentOrder => f!("i_term<i_pre<=i_chg"),
        CfgError::CellCurrent => f!("i_chg<=i_cell_max,hw"),
        CfgError::PrechargeCurrent => f!("i_pre<=0.1C"),
        CfgError::PulseCurrent => f!("i_pulse_max"),
        CfgError::TemperatureWindow => f!("t_min<=t_cool<=t_warm<=t_max"),
        CfgError::HeatingRate => f!("dtdt_max"),
        CfgError::ChargeTime => f!("t_chg_max"),
        CfgError::PrechargeTime => f!("t_pre_max"),
        CfgError::RechargeTime => f!("t_rechg_min"),
        CfgError::CalibrationV1 => f!("v1_gain"),
        CfgError::CalibrationV2 => f!("v2_gain"),
        CfgError::Shunt => f!("shunt"),
    }
}

/// Store and apply a validated configuration.  The session ends and the
/// pack is validated again (CFG-006); a latched fault is kept.
#[inline(never)]
fn apply(app: &mut App, out: &mut Out, ee: &mut EeWriter, vc: ValidConfig) -> bool {
    let mut rec = [0u8; store::RECORD];
    let seq = app.seq.wrapping_add(1);
    let slot = if app.slot == store::CFG_A { store::CFG_B } else { store::CFG_A };
    store::encode_record(vc.get(), seq, &mut rec);
    if !ee.queue(slot as u16, &rec) {
        out.f(f!("error busy")).nl();
        return false;
    }
    app.seq = seq;
    app.slot = slot;
    app.cfg = Some(vc);
    app.kernel = Kernel::new(app.kernel.fault());
    true
}

#[inline(never)]
fn set(app: &mut App, out: &mut Out, ee: &mut EeWriter, name: &[u8], value: &[u8]) {
    let mut c: Config = match &app.cfg {
        Some(vc) => *vc.get(),
        None => factory_default(),
    };
    let idx = match param_names().find(name) {
        Some(i) => i,
        None => {
            out.f(f!("error unknown ")).b(name).nl();
            return;
        }
    };
    let ok = match params::parse_int(value) {
        Ok(v) => params::set(&mut c, idx, v).is_ok(),
        Err(_) => false,
    };
    if !ok {
        out.f(f!("error range ")).b(name).nl();
        return;
    }
    match ValidConfig::new(c) {
        Ok(vc) => {
            if apply(app, out, ee, vc) {
                out.f(f!("ok ")).b(name).ch(b'=').i(params::get(&c, idx)).nl();
            }
        }
        Err(e) => {
            out.f(f!("error invalid ")).f(cfg_error(e)).nl();
        }
    }
}

/// Run one command line
pub fn handle(app: &mut App, out: &mut Out, ee: &mut EeWriter, line: &[u8]) -> Reply {
    let (w, n) = words(line);
    if n == 0 {
        return Reply::Done;
    }
    let cmd = ftab!(COMMANDS).find(w[0]);
    if matches!(cmd, Some(6) | Some(7)) && ee.record_pending() {
        return Reply::Later;
    }
    match (cmd, n) {
        (Some(0), 1) => {
            out.f(f!("commands: status . config set <name> <value> factory stop start stream <0|1> params version"))
                .nl();
        }
        (Some(1), 1) => {
            out.f(f!("version=")).f(f!(VERSION)).nl().f(f!("hardware=")).f(f!(HARDWARE)).nl();
        }
        (Some(2), 1) | (Some(3), 1) => return Reply::Report(Report::Status),
        (Some(4), 1) => return Reply::Report(Report::Params),
        (Some(5), 1) => {
            if app.cfg.is_some() {
                return Reply::Report(Report::Config);
            }
            out.f(f!("error no-config")).nl();
        }
        (Some(6), 3) => set(app, out, ee, w[1], w[2]),
        (Some(7), 1) => match ValidConfig::new(factory_default()) {
            Ok(vc) => {
                if apply(app, out, ee, vc) {
                    out.f(f!("ok factory")).nl();
                }
            }
            Err(_) => {
                out.f(f!("error factory")).nl();
            }
        },
        (Some(8), 1) => {
            app.cmd = Cmd { stop: true, start: false };
            out.f(f!("ok stop")).nl();
        }
        (Some(9), 1) => {
            app.cmd = Cmd { stop: false, start: true };
            out.f(f!("ok start")).nl();
        }
        (Some(10), 2) => {
            app.stream = w[1] == [b'1'];
            out.f(f!("ok stream")).nl();
        }
        _ => {
            out.f(f!("error command")).nl();
        }
    }
    Reply::Done
}

/// Write line `k` of a long reply; false when the reply is complete
#[inline(never)]
pub fn report_line(app: &App, r: Report, k: usize, out: &mut Out) -> bool {
    match r {
        Report::Status => status_line(app, k, out),
        Report::Params => {
            if k >= params::N_PARAMS {
                return false;
            }
            out.f(param_names().get(k)).f(f!(" [")).f(ftab!(params::PARAM_UNITS).get(k)).ch(b']').nl();
            true
        }
        Report::Config => {
            let vc = match &app.cfg {
                Some(vc) => vc,
                None => return false,
            };
            if k < params::N_PARAMS {
                out.f(param_names().get(k)).ch(b'=').i(params::get(vc.get(), k)).nl();
                return true;
            }
            match k - params::N_PARAMS {
                0 => {
                    let mut p = [0u8; store::PAYLOAD];
                    store::encode_payload(vc.get(), &mut p);
                    out.f(f!("crc=")).hex(store::crc32(&p)).nl();
                }
                1 => {
                    out.f(f!("seq=")).u(app.seq as u32).nl();
                }
                2 => {
                    out.f(f!("version=")).f(f!(VERSION)).nl();
                }
                3 => {
                    out.f(f!("hardware=")).f(f!(HARDWARE)).nl();
                }
                _ => return false,
            }
            true
        }
    }
}

fn status_line(app: &App, k: usize, out: &mut Out) -> bool {
    if k >= STATUS_KEYS.len() {
        return false;
    }
    let m = app.meas.as_ref();
    let kr = &app.kernel;
    if (2..=6).contains(&k) && m.is_none() {
        return true;
    }
    out.f(ftab!(STATUS_KEYS).get(k)).ch(b'=');
    match k {
        0 => {
            out.f(app.state());
        }
        1 => {
            out.f(fault_name(kr.fault()));
        }
        2 => {
            out.u(m.map_or(0, |m| m.v_mv()) as u32);
        }
        3 => {
            out.u(m.map_or(0, |m| m.i_ma()) as u32);
        }
        4 => {
            out.i(m.map_or(0, |m| m.t_dc()) as i32);
        }
        5 => {
            out.u(m.map_or(false, |m| m.ntc_ok()) as u32);
        }
        6 => {
            out.u(m.map_or(false, |m| m.adc_ok()) as u32);
        }
        7 => {
            out.u(kr.duty() as u32);
        }
        8 => {
            out.u(kr.window_ms() as u32);
        }
        9 => {
            out.u(kr.session_ms() / 1000);
        }
        10 => {
            out.u(kr.session_mas() / 3600);
        }
        11 => {
            out.u(kr.pre_ms() / 1000);
        }
        12 => {
            out.u(kr.done() as u32);
        }
        13 => {
            out.u(app.ms / 1000);
        }
        14 => {
            out.u(app.overruns as u32);
        }
        15 => {
            out.u(out.dropped as u32);
        }
        _ => {
            out.u(app.reset_cause as u32);
        }
    }
    out.nl();
    true
}

pub fn stream_line(app: &App, out: &mut Out) {
    out.f(f!("S t=")).u(app.ms / 1000).f(f!(" st=")).f(app.state());
    if let Some(m) = &app.meas {
        out.f(f!(" v=")).u(m.v_mv() as u32).f(f!(" i=")).u(m.i_ma() as u32).f(f!(" T=")).i(m.t_dc() as i32);
    }
    out.f(f!(" d=")).u(app.kernel.duty() as u32);
    out.f(f!(" f=")).f(fault_name(app.kernel.fault())).nl();
}
