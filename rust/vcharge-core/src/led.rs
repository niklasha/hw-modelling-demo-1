//! Indication on one LED (UI-001, UI-002, UI-003).
//!
//! Every state has its own rhythm, so colour is never needed.  A fault
//! shows its class as n short flashes and a pause.  `pattern_ok` bounds the
//! flash rate: flash starts are at least 334 ms apart, so no pattern
//! flashes more than three times per second (UI-003, WCAG 2.3.1).

use crate::kernel::class_of;
use crate::limits::*;
use crate::prelude::*;
use crate::spec::*;

verus! {

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Indication {
    NoConfig,
    NoBattery,
    Checking,
    Charging,
    Full,
    Stopped,
    /// Fault class: 1 battery, 2 temperature, 3 charger hardware
    Fault(u8),
}

#[derive(Clone, Copy)]
pub struct Pattern {
    pub solid: bool,
    pub flashes: u8,
    pub on_ms: u16,
    pub off_ms: u16,
    pub pause_ms: u16,
}

/// UI-003: flash starts at least 334 ms apart
pub open(crate) spec fn pattern_ok(p: Pattern) -> bool {
    p.solid || (1 <= p.flashes <= 4 && p.on_ms > 0 && p.on_ms as int + p.off_ms as int >= 334)
}

fn blink(flashes: u8, on_ms: u16, off_ms: u16, pause_ms: u16) -> (p: Pattern)
    requires 1 <= flashes <= 4, on_ms > 0, on_ms as int + off_ms as int >= 334,
    ensures pattern_ok(p),
{
    Pattern { solid: false, flashes, on_ms, off_ms, pause_ms }
}

pub fn pattern(ind: Indication) -> (p: Pattern)
    ensures pattern_ok(p),
{
    match ind {
        Indication::Charging => Pattern { solid: true, flashes: 0, on_ms: 0, off_ms: 0, pause_ms: 0 },
        Indication::NoBattery => blink(1, 50, 3950, 0),
        Indication::Checking => blink(1, 200, 300, 0),
        Indication::Full => blink(1, 1000, 1000, 0),
        Indication::Stopped => blink(1, 50, 950, 0),
        Indication::NoConfig => blink(4, 150, 250, 1200),
        Indication::Fault(n) => {
            let k = if n >= 1 && n <= 4 { n } else { 3 };
            blink(k, 150, 250, 1200)
        },
    }
}

/// The LED level at time t_ms
pub fn led_on(p: &Pattern, t_ms: u32) -> bool {
    if p.solid || p.flashes == 0 {
        return p.solid;
    }
    let slot = p.on_ms as u32 + p.off_ms as u32;
    if slot == 0 {
        return false;
    }
    proof {
        // flashes <= 255 and slot <= 2 x 65535: no overflow, and the
        // period is at least one flash slot long, so never 0
        assert(p.flashes as int * slot as int <= 255 * 131_070) by (nonlinear_arith)
            requires p.flashes <= 255, slot <= 131_070;
        assert(p.flashes as int * slot as int >= 1) by (nonlinear_arith)
            requires p.flashes >= 1, slot >= 1;
    }
    let period = p.flashes as u32 * slot + p.pause_ms as u32;
    let x = t_ms % period;
    let k = x / slot;
    k < p.flashes as u32 && x % slot < p.on_ms as u32
}

/// The state to show (UI-001); `Charging` only while the gate is on (UI-008).
/// A current-sense probe's one gate-off cycle is part of charging: shown
/// as such when the charge resumes after it (`probe_duty`).
pub fn indication(k: &Kernel) -> Indication {
    match k.fault {
        Some(f) => match class_of(f) {
            FaultClass::Battery => Indication::Fault(1),
            FaultClass::Temperature => Indication::Fault(2),
            FaultClass::Hardware => Indication::Fault(3),
        },
        None => {
            if k.absent_ms >= REMOVAL_MS {
                Indication::NoBattery
            } else if k.done {
                Indication::Full
            } else if k.stopped {
                Indication::Stopped
            } else if k.prev_duty > 0 || k.probe_duty > 0 {
                Indication::Charging
            } else {
                Indication::Checking
            }
        },
    }
}

} // verus!
