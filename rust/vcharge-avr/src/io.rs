//! Non-blocking I/O for the control loop: serial output ring, input line,
//! EEPROM writer.  Nothing here ever waits, so a long reply or a
//! configuration write cannot stretch the 10 ms control period.

use crate::flash::FStr;
use crate::hal::{Hal, Idle};

pub const OUT_SIZE: usize = 256;
pub const LINE_SIZE: usize = 48;

pub struct Out {
    buf: [u8; OUT_SIZE],
    head: usize,
    tail: usize,
    pub dropped: u16,
}

impl Out {
    pub const fn new() -> Out {
        Out { buf: [0; OUT_SIZE], head: 0, tail: 0, dropped: 0 }
    }

    pub fn byte(&mut self, b: u8) {
        let next = (self.head + 1) % OUT_SIZE;
        if next == self.tail {
            self.dropped = self.dropped.saturating_add(1);
        } else {
            self.buf[self.head] = b;
            self.head = next;
        }
    }

    /// Bytes that can be queued without dropping any
    pub fn free(&self) -> usize {
        (self.tail + OUT_SIZE - self.head - 1) % OUT_SIZE
    }

    pub fn f(&mut self, s: FStr) -> &mut Self {
        for b in s.bytes() {
            self.byte(b);
        }
        self
    }

    pub fn ch(&mut self, b: u8) -> &mut Self {
        self.byte(b);
        self
    }

    pub fn b(&mut self, s: &[u8]) -> &mut Self {
        for &b in s {
            self.byte(b);
        }
        self
    }

    pub fn u(&mut self, mut v: u32) -> &mut Self {
        let mut d = [0u8; 10];
        let mut n = 0;
        loop {
            d[n] = b'0' + (v % 10) as u8;
            n += 1;
            v /= 10;
            if v == 0 {
                break;
            }
        }
        while n > 0 {
            n -= 1;
            self.byte(d[n]);
        }
        self
    }

    pub fn i(&mut self, v: i32) -> &mut Self {
        if v < 0 {
            self.byte(b'-');
        }
        self.u(v.unsigned_abs())
    }

    pub fn hex(&mut self, v: u32) -> &mut Self {
        for k in (0..8).rev() {
            let n = ((v >> (k * 4)) & 0xF) as u8;
            self.byte(if n < 10 { b'0' + n } else { b'a' + n - 10 });
        }
        self
    }

    pub fn nl(&mut self) -> &mut Self {
        self.byte(b'\n');
        self
    }

    fn drain(&mut self, hal: &Hal) {
        if self.tail != self.head && hal.uart_tx_ready() {
            hal.uart_tx(self.buf[self.tail]);
            self.tail = (self.tail + 1) % OUT_SIZE;
        }
    }
}

pub struct Line {
    pub buf: [u8; LINE_SIZE],
    pub len: usize,
    pub ready: bool,
    overflow: bool,
}

impl Line {
    pub const fn new() -> Line {
        Line { buf: [0; LINE_SIZE], len: 0, ready: false, overflow: false }
    }

    fn rx(&mut self, b: u8) {
        if self.ready {
            return; // one line at a time; the sender sees the reply first
        }
        match b {
            b'\r' | b'\n' => {
                if self.overflow {
                    self.len = 0;
                    self.overflow = false;
                } else {
                    self.ready = true;
                }
            }
            0x20..=0x7e => {
                if self.len < LINE_SIZE {
                    self.buf[self.len] = b;
                    self.len += 1;
                } else {
                    self.overflow = true;
                }
            }
            _ => {}
        }
    }

    /// The complete line, if one is waiting
    pub fn text(&self) -> Option<&[u8]> {
        if self.ready { Some(&self.buf[..self.len]) } else { None }
    }

    /// Done with the line: read the next one
    pub fn clear(&mut self) {
        self.len = 0;
        self.ready = false;
    }
}

/// Writes a pending region of the EEPROM one byte at a time, skipping bytes
/// that already hold the right value (wear, DIA-002)
pub struct EeWriter {
    data: [u8; 64],
    base: u16,
    len: u8,
    pos: u8,
    fault: [u8; 3],
    fault_pos: u8,
    session: [u8; SESSION_REC],
    session_base: u16,
    session_pos: u8,
}

pub const FAULT_IDLE: u8 = 3;
const SESSION_REC: usize = vcharge_core::store::SESSION_REC;
const SESSION_IDLE: u8 = SESSION_REC as u8;

impl EeWriter {
    pub const fn new() -> EeWriter {
        EeWriter { data: [0; 64], base: 0, len: 0, pos: 0, fault: [0; 3], fault_pos: FAULT_IDLE,
                   session: [0; SESSION_REC], session_base: 0, session_pos: SESSION_IDLE }
    }

    /// A configuration record is still being written
    pub fn record_pending(&self) -> bool {
        self.pos < self.len
    }

    /// Queue a record; refused while one is still being written
    pub fn queue(&mut self, base: u16, data: &[u8]) -> bool {
        if self.pos < self.len || data.len() > self.data.len() {
            return false;
        }
        self.data[..data.len()].copy_from_slice(data);
        self.base = base;
        self.len = data.len() as u8;
        self.pos = 0;
        true
    }

    /// Queue the fault record; a newer one replaces a pending one
    pub fn queue_fault(&mut self, rec: [u8; 3]) {
        self.fault = rec;
        self.fault_pos = 0;
    }

    /// Queue a session record (FLT-010); a newer one replaces a pending
    /// one.  The ring slot differs each time, so an abandoned write only
    /// tears a record the newest valid one outranks.
    pub fn queue_session(&mut self, base: u16, rec: [u8; SESSION_REC]) {
        self.session = rec;
        self.session_base = base;
        self.session_pos = 0;
    }

    fn step(&mut self, hal: &Hal) {
        if hal.ee_busy() {
            return;
        }
        if self.pos < self.len {
            let a = self.base + self.pos as u16;
            let v = self.data[self.pos as usize];
            self.pos += 1;
            if hal.ee_read(a) != v {
                hal.ee_write_start(a, v);
            }
        } else if self.fault_pos < FAULT_IDLE {
            let a = vcharge_core::store::FAULT_REC as u16 + self.fault_pos as u16;
            let v = self.fault[self.fault_pos as usize];
            self.fault_pos += 1;
            if hal.ee_read(a) != v {
                hal.ee_write_start(a, v);
            }
        } else if self.session_pos < SESSION_IDLE {
            let a = self.session_base + self.session_pos as u16;
            let v = self.session[self.session_pos as usize];
            self.session_pos += 1;
            if hal.ee_read(a) != v {
                hal.ee_write_start(a, v);
            }
        }
    }
}

pub struct Io {
    pub out: Out,
    pub line: Line,
    pub ee: EeWriter,
}

impl Idle for Io {
    fn idle(&mut self, hal: &Hal) {
        // Leave input in the UART while a line waits: the next command is
        // not lost, and in QEMU the chardev holds it back
        while !self.line.ready {
            match hal.uart_rx() {
                Some(b) => self.line.rx(b),
                None => break,
            }
        }
        self.out.drain(hal);
        self.ee.step(hal);
    }
}
