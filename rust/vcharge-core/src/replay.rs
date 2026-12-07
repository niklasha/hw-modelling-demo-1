//! Translation validation by replay.
//!
//! The proofs are about this crate's source; the charger runs what rustc
//! and LLVM's AVR backend made of it.  tests/test_vcharge_replay.py runs
//! the real image in QEMU with a plugin (tools/qemu-plugins/kcapture.c)
//! that records, for every control cycle, the bytes going into and coming
//! out of `kconvert` and `kstep`.  This test feeds the same inputs to the
//! host build of the same functions and requires the same outputs, byte
//! for byte: the converted measurement, the duty and the whole kernel
//! state after the step.
//!
//! Each step is checked on its own, from the state the AVR had before it,
//! so a mismatch points at one cycle and names the fields that differ.
//!
//! Run by the Python test with VCHARGE_CAPTURE set to a directory of
//! *.cap files; without it the test does nothing.

extern crate std;
use std::fs;
use std::string::String;
use std::vec::Vec;
use std::{format, println};

use crate::config::*;
use crate::limits::Chemistry;
use crate::meas::*;
use crate::spec::*;
use crate::store::fault_index;

/// A field in its AVR byte form: little endian, no padding
trait Wire: Sized {
    fn put(&self, out: &mut Vec<u8>);
    fn get(b: &mut &[u8]) -> Self;
}

fn take<const N: usize>(b: &mut &[u8]) -> [u8; N] {
    let (h, t) = b.split_at(N);
    *b = t;
    h.try_into().unwrap()
}

impl Wire for u8 {
    fn put(&self, out: &mut Vec<u8>) { out.push(*self) }
    fn get(b: &mut &[u8]) -> Self { take::<1>(b)[0] }
}
impl Wire for bool {
    fn put(&self, out: &mut Vec<u8>) { out.push(*self as u8) }
    fn get(b: &mut &[u8]) -> Self {
        let x = take::<1>(b)[0];
        assert!(x <= 1, "bool byte {x}");
        x == 1
    }
}
impl Wire for u16 {
    fn put(&self, out: &mut Vec<u8>) { out.extend_from_slice(&self.to_le_bytes()) }
    fn get(b: &mut &[u8]) -> Self { u16::from_le_bytes(take(b)) }
}
impl Wire for i16 {
    fn put(&self, out: &mut Vec<u8>) { out.extend_from_slice(&self.to_le_bytes()) }
    fn get(b: &mut &[u8]) -> Self { i16::from_le_bytes(take(b)) }
}
impl Wire for u32 {
    fn put(&self, out: &mut Vec<u8>) { out.extend_from_slice(&self.to_le_bytes()) }
    fn get(b: &mut &[u8]) -> Self { u32::from_le_bytes(take(b)) }
}

const FAULTS: [Fault; 15] = [
    Fault::OverVoltage, Fault::OverCurrent, Fault::OutputShort, Fault::NoCurrent,
    Fault::PrechargeTimeout, Fault::DamagedPack, Fault::InternalShort, Fault::PulseCurrent,
    Fault::ThermalRate, Fault::SessionLimit, Fault::OverTemperature, Fault::TempSensor,
    Fault::FetStuck, Fault::SenseChain, Fault::GateReadback,
];

/// The byte rustc uses for `None` in the AVR image (a niche, so a layout
/// choice, not a guarantee: every captured state is decoded and encoded
/// again, so a toolchain that picks another value fails the replay)
const NONE_BYTE: u8 = 0xff;

impl Wire for Option<Fault> {
    fn put(&self, out: &mut Vec<u8>) {
        out.push(match self { Some(f) => fault_index(*f) as u8, None => NONE_BYTE })
    }
    fn get(b: &mut &[u8]) -> Self {
        match take::<1>(b)[0] {
            NONE_BYTE => None,
            x if (x as usize) < FAULTS.len() => Some(FAULTS[x as usize]),
            x => panic!("Option<Fault> byte {x:#x}"),
        }
    }
}

impl Wire for Chemistry {
    fn put(&self, out: &mut Vec<u8>) {
        out.push(match self { Chemistry::Nmc => 0, Chemistry::Lco => 1, Chemistry::Lfp => 2, Chemistry::Lto => 3 })
    }
    fn get(b: &mut &[u8]) -> Self {
        match take::<1>(b)[0] {
            0 => Chemistry::Nmc,
            1 => Chemistry::Lco,
            2 => Chemistry::Lfp,
            3 => Chemistry::Lto,
            x => panic!("chemistry byte {x}"),
        }
    }
}

/// Encoder, decoder and field diff for a struct.  The field list must be
/// in declaration order (the structs are `repr(C)`); the struct literal in
/// the decoder fails to compile if a field is missing.
macro_rules! wire_struct {
    ($t:ident { $($f:ident),* $(,)? }) => {
        impl Wire for $t {
            fn put(&self, out: &mut Vec<u8>) { $( Wire::put(&self.$f, out); )* }
            fn get(b: &mut &[u8]) -> Self { $t { $( $f: Wire::get(b), )* } }
        }
        impl Fields for $t {
            fn diff(&self, other: &Self) -> Vec<String> {
                let mut d = Vec::new();
                $(
                    let (mut a, mut b) = (Vec::new(), Vec::new());
                    Wire::put(&self.$f, &mut a);
                    Wire::put(&other.$f, &mut b);
                    if a != b {
                        d.push(format!("{}: avr {} host {}", stringify!($f), hex(&a), hex(&b)));
                    }
                )*
                d
            }
        }
    };
}

trait Fields {
    fn diff(&self, other: &Self) -> Vec<String>;
}

wire_struct!(Kernel {
    prev_duty, window_ms, absent_ms, pre_ms, in_session, session_ms, session_mas, mas_frac,
    done, full_ms, term_ms, rechg_ms, i_min_cv, rise_ms, on_ms, t_ref_dc, t_ref_ms, ov_ms, oc_ms,
    dead_ms, noi_ms, off_ms, leak_ms, gate_ms, adc_bad_ms, ntc_bad_ms, ot_ms, pulse_ms,
    probe_ms, probe_duty, probe_fails, probe_i, stopped, fault,
});

wire_struct!(Config {
    chemistry, cells, c_nom_mah, i_chg_ma, i_pre_ma, i_term_ma, i_cell_max_ma, i_pulse_max_ma,
    v_chg_mv, v_pre_mv, v_rechg_mv, t_min_dc, t_cool_dc, t_warm_dc, t_max_dc, dtdt_max_dc_min,
    t_chg_max_s, t_pre_max_s, t_rechg_min_s, v1_gain_uv, v2_gain_uv, shunt_mohm,
});

wire_struct!(Meas { v_mv, i_ma, t_dc, ntc_ok, adc_ok, gate_high });

wire_struct!(Raw { v1_sum, v2_sum, zero_sum, ntc, bandgap, gnd, gate_high });

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

fn unhex(s: &str) -> Vec<u8> {
    (0..s.len() / 2).map(|i| u8::from_str_radix(&s[2 * i..2 * i + 2], 16).unwrap()).collect()
}

/// Decode the struct at the start of a captured buffer (the plugin reads
/// a fixed, larger size) and check it encodes back to the same bytes
fn decode<T: Wire>(s: &str) -> T {
    let bytes = unhex(s);
    let mut b = &bytes[..];
    let x = T::get(&mut b);
    let used = bytes.len() - b.len();
    let mut again = Vec::new();
    x.put(&mut again);
    assert_eq!(again, bytes[..used], "round trip");
    x
}

fn encoded<T: Wire>(x: &T) -> Vec<u8> {
    let mut v = Vec::new();
    x.put(&mut v);
    v
}

fn prefix(s: &str, n: usize) -> Vec<u8> {
    unhex(s)[..n].to_vec()
}

#[derive(Default)]
struct Tally {
    files: usize,
    steps: usize,
    converts: usize,
    stops: usize,
    starts: usize,
    faults: usize,
    bad: Vec<String>,
}

fn valid(cfg: Config, what: &str) -> ValidConfig {
    match ValidConfig::new(cfg) {
        Ok(vc) => vc,
        Err(e) => panic!("{what}: the AVR ran with a configuration the host rejects: {e:?}"),
    }
}

fn replay_line(name: &str, n: usize, line: &str, t: &mut Tally) {
    let w: Vec<&str> = line.split_whitespace().collect();
    let at = format!("{name}:{n}");
    match w.as_slice() {
        // C <raw> <cfg> <meas out>
        ["C", raw, cfg, out] => {
            let raw: Raw = decode(raw);
            let vc = valid(decode(cfg), &at);
            let host = convert(&raw, &vc);
            let want = encoded(&host);
            if prefix(out, want.len()) != want {
                let avr: Meas = decode(out);
                t.bad.push(format!("{at} convert: {}", avr.diff(&host).join(", ")));
            }
            t.converts += 1;
        }
        // K <kernel before> <cfg> <meas> <r18> <r16> <duty> <kernel after>
        ["K", before, cfg, meas, r18, r16, duty, after] => {
            let mut k: Kernel = decode(before);
            let vc = valid(decode(cfg), &at);
            let m: Meas = decode(meas);
            let cmd = Cmd { stop: unhex(r18)[0] & 1 == 1, start: unhex(r16)[0] & 1 == 1 };
            t.stops += cmd.stop as usize;
            t.starts += cmd.start as usize;
            let d = k.step(&vc, &m, cmd);
            let avr_duty = u16::from_str_radix(duty, 16).unwrap();
            let want = encoded(&k);
            if d != avr_duty || prefix(after, want.len()) != want {
                let avr: Kernel = decode(after);
                let mut diff = avr.diff(&k);
                if d != avr_duty {
                    diff.insert(0, format!("duty: avr {avr_duty} host {d}"));
                }
                t.bad.push(format!("{at} step: {}", diff.join(", ")));
            }
            t.faults += k.fault().is_some() as usize;
            t.steps += 1;
        }
        _ => t.bad.push(format!("{at}: unreadable line {line:?}")),
    }
}

#[test]
fn replay_avr_capture() {
    let dir = match std::env::var("VCHARGE_CAPTURE") {
        Ok(d) => d,
        Err(_) => return,
    };
    let mut t = Tally::default();
    let mut paths: Vec<_> = fs::read_dir(&dir).unwrap().map(|e| e.unwrap().path()).collect();
    paths.sort();
    for p in paths.iter().filter(|p| p.extension().is_some_and(|e| e == "cap")) {
        let name = p.file_name().unwrap().to_string_lossy().into_owned();
        let text = fs::read_to_string(p).unwrap();
        // Only whole lines: QEMU may still be running
        for (n, line) in text.split_inclusive('\n').filter(|l| l.ends_with('\n')).enumerate() {
            replay_line(&name, n + 1, line.trim_end(), &mut t);
        }
        t.files += 1;
    }
    println!(
        "replay: {} files, {} steps ({} with stop, {} with start, {} with a fault latched), \
         {} conversions, {} mismatches",
        t.files, t.steps, t.stops, t.starts, t.faults, t.converts, t.bad.len()
    );
    for b in t.bad.iter().take(20) {
        println!("  {b}");
    }
    assert!(t.steps > 0 && t.converts > 0, "nothing captured in {dir}");
    assert!(t.bad.is_empty(), "{} of {} steps differ", t.bad.len(), t.steps);
}
