//! vcharge-core: the verified part of the vcharge Li-ion charger firmware.
//!
//! `#![no_std]`, no `unsafe` (forbidden), no allocation, no panics on any
//! path Verus checks.  Proofs are written in Verus and checked with Z3;
//! for the AVR target the same source compiles with the proofs erased.
//!
//! | Module | What | Assurance |
//! |---|---|---|
//! | `limits` | compiled-in hard limits per chemistry and hardware (CFG-003) | Verus proof |
//! | `config` | profile, the one validating function, `ValidConfig` (CFG-001/002/009) | Verus proof |
//! | `meas` | ADC counts to mV, mA, 0.1 degC; plausibility (SAF-016, FLT-005, FLT-007) | Verus proof; formal/ntc_table.py |
//! | `spec` | the formal specification: safety automaton and requirement predicates | (the spec) |
//! | `kernel` | the safety kernel, to meet `spec::step_ok` every cycle | Verus proof |
//! | `regulator` | CC/CV duty proposal, untrusted (no overflow, no panic) | Verus proof |
//! | `led` | indication patterns (UI-001..003) | Verus proof |
//! | `store` | EEPROM records with CRC-32: configuration in two copies (CFG-004), latched fault (FLT-003), session ring (FLT-010) | tests |
//! | `params` | named parameters for the command line | tests |
//!
//! "Verus proof": checked with Verus 0.2026.11.29 (`make verify` in the
//! repository root; 148 verified, 0 errors, no `assume` or
//! `external_body`).  Every module is also exercised by the host tests
//! (`sim_tests`) and, compiled for AVR, by the QEMU tests and the replay
//! (`replay`).

#![no_std]
#![forbid(unsafe_code)]
// Spec-only items look unused once the proofs are erased
#![cfg_attr(not(verus_keep_ghost), allow(unused_imports, unused_variables))]

pub mod prelude {
    #[cfg(not(target_arch = "avr"))]
    pub use vstd::prelude::*;
    #[cfg(target_arch = "avr")]
    pub use verus_builtin::*;
    #[cfg(target_arch = "avr")]
    pub use verus_builtin_macros::verus;
}

pub mod config;
pub mod kernel;
pub mod led;
pub mod limits;
pub mod meas;
pub mod params;
pub mod regulator;
pub mod spec;
pub mod store;

#[cfg(test)]
mod sim_tests;
#[cfg(test)]
mod replay;
