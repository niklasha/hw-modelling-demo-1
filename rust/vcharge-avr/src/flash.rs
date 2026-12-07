//! Text in program memory.
//!
//! The ATmega328P has 2 KB of SRAM.  String constants left in `.data` are
//! copied into it at start-up: the firmware's 1.5 KB of text and the
//! control loop's stack did not fit together, and the stack overwrote the
//! command names.  Text therefore stays in flash and is read a byte at a
//! time with `lpm`.
//!
//! This module holds two of the firmware's three `unsafe` sites, both
//! small: the `lpm` instruction, and the section attribute that the [`f!`]
//! and [`ftab!`] macros put on the arrays they make.  Neither can break
//! memory safety: `lpm` reads flash, which every address may read, and the
//! arrays are reachable only through [`FStr`] and [`FTab`], which read them
//! with `lpm`.

/// A string in program memory
#[derive(Clone, Copy)]
pub struct FStr {
    addr: *const u8,
    len: u16,
}

/// Strings in program memory, each ended by a 0 byte
#[derive(Clone, Copy)]
pub struct FTab {
    addr: *const u8,
    len: u16,
}

#[inline(always)]
fn lpm(addr: *const u8) -> u8 {
    let b: u8;
    // SAFETY: `lpm` loads one byte from program memory into a register and
    // has no other effect; any address in flash may be read.
    #[allow(unsafe_code)]
    unsafe {
        core::arch::asm!(
            "lpm {b}, Z",
            b = out(reg) b,
            in("Z") addr,
            options(pure, nomem, nostack, preserves_flags)
        );
    }
    b
}

impl FStr {
    #[doc(hidden)]
    pub const fn new(p: &'static [u8]) -> FStr {
        FStr { addr: p.as_ptr(), len: p.len() as u16 }
    }

    pub fn len(self) -> usize {
        self.len as usize
    }

    pub fn byte(self, i: usize) -> u8 {
        if i < self.len as usize { lpm(self.addr.wrapping_add(i)) } else { 0 }
    }

    pub fn bytes(self) -> impl Iterator<Item = u8> {
        (0..self.len as usize).map(move |i| lpm(self.addr.wrapping_add(i)))
    }

    pub fn eq(self, s: &[u8]) -> bool {
        s.len() == self.len as usize && s.iter().enumerate().all(|(i, &b)| self.byte(i) == b)
    }
}

impl FTab {
    #[doc(hidden)]
    pub const fn new(p: &'static [u8]) -> FTab {
        FTab { addr: p.as_ptr(), len: p.len() as u16 }
    }

    /// Entry `k`; an empty string past the end
    pub fn get(self, k: usize) -> FStr {
        let mut start = 0usize;
        let mut n = 0usize;
        for i in 0..self.len as usize {
            if lpm(self.addr.wrapping_add(i)) == 0 {
                if n == k {
                    return FStr { addr: self.addr.wrapping_add(start), len: (i - start) as u16 };
                }
                n += 1;
                start = i + 1;
            }
        }
        FStr { addr: self.addr, len: 0 }
    }

    /// Index of the entry equal to `s`
    pub fn find(self, s: &[u8]) -> Option<usize> {
        let mut k = 0usize;
        loop {
            let e = self.get(k);
            if e.len() == 0 {
                return None;
            }
            if e.eq(s) {
                return Some(k);
            }
            k += 1;
        }
    }
}

/// Copy a string constant into an array, at compile time
pub const fn bytes<const N: usize>(s: &str) -> [u8; N] {
    let b = s.as_bytes();
    let mut a = [0u8; N];
    let mut i = 0;
    while i < N {
        a[i] = b[i];
        i += 1;
    }
    a
}

/// Length of a table of strings joined with 0 terminators
pub const fn joined_len(t: &[&str]) -> usize {
    let mut n = 0;
    let mut k = 0;
    while k < t.len() {
        n += t[k].len() + 1;
        k += 1;
    }
    n
}

/// Join a table of strings, each followed by a 0 byte, at compile time
pub const fn join<const N: usize>(t: &[&str]) -> [u8; N] {
    let mut a = [0u8; N];
    let mut i = 0;
    let mut k = 0;
    while k < t.len() {
        let b = t[k].as_bytes();
        let mut j = 0;
        while j < b.len() {
            a[i] = b[j];
            i += 1;
            j += 1;
        }
        a[i] = 0;
        i += 1;
        k += 1;
    }
    a
}

/// A string constant in program memory: `f!("text")` or `f!(CONST)`
#[macro_export]
macro_rules! f {
    ($s:expr) => {{
        const S: &str = $s;
        #[allow(unsafe_code)]
        // SAFETY: the array is placed in flash and only read through FStr
        #[unsafe(link_section = ".progmem.data")]
        static B: [u8; S.len()] = $crate::flash::bytes::<{ S.len() }>(S);
        $crate::flash::FStr::new(&B)
    }};
}

/// A table of string constants in program memory
#[macro_export]
macro_rules! ftab {
    ($t:expr) => {{
        const T: &[&str] = &$t;
        const N: usize = $crate::flash::joined_len(T);
        #[allow(unsafe_code)]
        // SAFETY: the array is placed in flash and only read through FTab
        #[unsafe(link_section = ".progmem.data")]
        static B: [u8; N] = $crate::flash::join::<N>(T);
        $crate::flash::FTab::new(&B)
    }};
}
