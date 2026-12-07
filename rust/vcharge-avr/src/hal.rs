//! Hardware access for the li-charger board (ATmega328P, 16 MHz).
//!
//! The trusted computing base of the firmware: the kernel's proofs hold if
//! this module reads the ADC honestly and applies the duty it is given.
//! It uses only the PAC's safe field writers.  The firmware's three
//! `unsafe` sites are elsewhere: the panic path in `main.rs`, and the
//! program-memory reads in `flash.rs`.
//!
//! | Pin | Use |
//! |---|---|
//! | PB1 / OC1A | gate, Timer1 fast PWM 15.6 kHz, TOP = ICR1 = 1023 |
//! | PB5 | status LED |
//! | ADC0 | B+ divider, ADC1 shunt, ADC2 NTC (expansion panel) |
//! | PD0/PD1 | USART0, 115200 8N1 |

use avr_device::atmega328p::Peripherals;
use vcharge_core::meas::{Raw, SAMPLES};

pub struct Hal {
    dp: Peripherals,
}

/// Something to do while waiting: poll the UART, the EEPROM writer
pub trait Idle {
    fn idle(&mut self, hal: &Hal);
}

impl Hal {
    /// Gate off first, before anything else (SYS-001 is the hardware's job;
    /// this is the firmware's earliest chance)
    pub fn new(dp: Peripherals) -> Hal {
        dp.PORTB.portb.modify(|_, w| w.pb1().clear_bit().pb5().clear_bit());
        dp.PORTB.ddrb.modify(|_, w| w.pb1().set_bit().pb5().set_bit());
        dp.TC1.tccr1a.write(|w| w.com1a().disconnected());
        Hal { dp }
    }

    // ----- watchdog (FSW-003) -------------------------------------------------

    /// System reset mode, 32 ms.  Must run before application init.
    pub fn watchdog_start(&self) {
        avr_device::asm::wdr();
        self.dp.WDT.wdtcsr.write(|w| w.wdce().set_bit().wde().set_bit());
        self.dp.WDT.wdtcsr.write(|w| w.wde().set_bit().wdpl().cycles_4k_1024k());
    }

    /// The one place the watchdog is serviced, after the safety step
    pub fn watchdog_feed(&self) {
        avr_device::asm::wdr();
    }

    /// Reset cause, then cleared (FLT-006): bit 0 power-on, 1 external,
    /// 2 brown-out, 3 watchdog
    pub fn reset_cause(&self) -> u8 {
        let r = self.dp.CPU.mcusr.read();
        let cause = (r.porf().bit() as u8)
            | (r.extrf().bit() as u8) << 1
            | (r.borf().bit() as u8) << 2
            | (r.wdrf().bit() as u8) << 3;
        self.dp.CPU.mcusr.write(|w| w.porf().clear_bit().extrf().clear_bit().borf().clear_bit().wdrf().clear_bit());
        cause
    }

    // ----- gate (FLT-001) -------------------------------------------------------

    pub fn gate_init(&self) {
        self.dp.TC1.icr1.write(|w| w.bits(1023));
        self.dp.TC1.ocr1a.write(|w| w.bits(0));
        self.dp.TC1.tccr1a.write(|w| w.wgm1().bits(0b10).com1a().disconnected());
        self.dp.TC1.tccr1b.write(|w| w.wgm1().bits(0b11).cs1().direct());
    }

    /// Apply a duty in 1/1024.  Zero disconnects OC1A and drives the pin low,
    /// so "off" never depends on the timer.
    pub fn gate_set(&self, duty: u16) {
        if duty == 0 {
            self.gate_off();
        } else {
            let d = if duty > 1023 { 1023 } else { duty };
            self.dp.TC1.ocr1a.write(|w| w.bits(d - 1));
            self.dp.TC1.tccr1a.modify(|_, w| w.com1a().match_clear());
        }
    }

    pub fn gate_off(&self) {
        self.dp.TC1.tccr1a.modify(|_, w| w.com1a().disconnected());
        self.dp.PORTB.portb.modify(|_, w| w.pb1().clear_bit());
    }

    /// PB1 read back (FSW-011)
    pub fn gate_pin(&self) -> bool {
        self.dp.PORTB.pinb.read().pb1().bit()
    }

    pub fn led(&self, on: bool) {
        self.dp.PORTB.portb.modify(|_, w| w.pb5().bit(on));
    }

    // ----- control tick: Timer0 CTC, 16 MHz / 1024 / 156 = 100.16 Hz ------------

    pub fn tick_init(&self) {
        self.dp.TC0.ocr0a.write(|w| w.bits(155));
        self.dp.TC0.tccr0a.write(|w| w.wgm0().ctc());
        self.dp.TC0.tccr0b.write(|w| w.cs0().prescale_1024());
        self.dp.TC0.tifr0.write(|w| w.ocf0a().set_bit());
    }

    /// Wait for the next tick.  Returns true if it had already passed: the
    /// cycle overran its period (FSW-010).
    pub fn tick_wait(&self, idle: &mut impl Idle) -> bool {
        let overrun = self.dp.TC0.tifr0.read().ocf0a().bit_is_set();
        while self.dp.TC0.tifr0.read().ocf0a().bit_is_clear() {
            idle.idle(self);
        }
        self.dp.TC0.tifr0.write(|w| w.ocf0a().set_bit());
        overrun
    }

    // ----- ADC -----------------------------------------------------------------

    pub fn adc_init(&self) {
        self.dp.ADC.didr0.write(|w| w.adc0d().set_bit().adc1d().set_bit().adc2d().set_bit());
        self.dp.ADC.admux.write(|w| w.refs().internal().mux().adc0());
        self.dp.ADC.adcsra.write(|w| w.aden().set_bit().adps().prescaler_128());
    }

    fn convert(&self, idle: &mut impl Idle) -> u16 {
        self.dp.ADC.adcsra.modify(|_, w| w.adsc().set_bit());
        while self.dp.ADC.adcsra.read().adsc().bit_is_set() {
            idle.idle(self);
        }
        self.dp.ADC.adc.read().bits()
    }

    fn sum(&self, n: u16, idle: &mut impl Idle) -> u16 {
        let mut s: u16 = 0;
        for _ in 0..n {
            s = s.saturating_add(self.convert(idle));
        }
        s
    }

    /// The voltage and current channels, 16 conversions each, against the
    /// internal 1.1 V reference, and the GND channel against the same
    /// reference: the ADC's offset error, which the current channel must
    /// not read as current (VC-3).  Four GND conversions, scaled to a sum
    /// of 16, cost 0.4 ms.  The first conversion after a reference change
    /// is discarded.
    pub fn sample_fast(&self, raw: &mut Raw, idle: &mut impl Idle) {
        self.dp.ADC.admux.write(|w| w.refs().internal().mux().adc0());
        self.convert(idle);
        raw.v1_sum = self.sum(SAMPLES, idle);
        self.dp.ADC.admux.write(|w| w.refs().internal().mux().adc1());
        raw.v2_sum = self.sum(SAMPLES, idle);
        self.dp.ADC.admux.write(|w| w.refs().internal().mux().adc_gnd());
        raw.zero_sum = self.sum(SAMPLES / 4, idle).saturating_mul(4);
        raw.gate_high = self.gate_pin();
    }

    /// The NTC, bandgap and GND channels against AVcc (every 10th cycle).
    /// On real hardware the AREF capacitor needs time to settle after
    /// switching back to 1.1 V; the next fast sample discards one result.
    pub fn sample_slow(&self, raw: &mut Raw, idle: &mut impl Idle) {
        self.dp.ADC.admux.write(|w| w.refs().avcc().mux().adc2());
        self.convert(idle);
        raw.ntc = self.convert(idle);
        self.dp.ADC.admux.write(|w| w.refs().avcc().mux().adc_vbg());
        self.convert(idle);
        raw.bandgap = self.convert(idle);
        self.dp.ADC.admux.write(|w| w.refs().avcc().mux().adc_gnd());
        raw.gnd = self.convert(idle);
    }

    // ----- USART0 ----------------------------------------------------------------

    pub fn uart_init(&self) {
        self.dp.USART0.ubrr0.write(|w| w.bits(16));
        self.dp.USART0.ucsr0a.write(|w| w.u2x0().set_bit());
        self.dp.USART0.ucsr0b.write(|w| w.txen0().set_bit().rxen0().set_bit());
    }

    pub fn uart_rx(&self) -> Option<u8> {
        if self.dp.USART0.ucsr0a.read().rxc0().bit_is_set() {
            Some(self.dp.USART0.udr0.read().bits())
        } else {
            None
        }
    }

    pub fn uart_tx_ready(&self) -> bool {
        self.dp.USART0.ucsr0a.read().udre0().bit_is_set()
    }

    pub fn uart_tx(&self, b: u8) {
        self.dp.USART0.udr0.write(|w| w.bits(b));
    }

    // ----- EEPROM ------------------------------------------------------------------

    pub fn ee_read(&self, addr: u16) -> u8 {
        while self.dp.EEPROM.eecr.read().eepe().bit_is_set() {}
        self.dp.EEPROM.eear.write(|w| w.bits(addr));
        self.dp.EEPROM.eecr.write(|w| w.eere().set_bit());
        self.dp.EEPROM.eedr.read().bits()
    }

    pub fn ee_busy(&self) -> bool {
        self.dp.EEPROM.eecr.read().eepe().bit_is_set()
    }

    /// Start writing one byte; the caller checks `ee_busy` first.  EEMPE
    /// then EEPE within four cycles (no interrupts are enabled).
    pub fn ee_write_start(&self, addr: u16, val: u8) {
        self.dp.EEPROM.eear.write(|w| w.bits(addr));
        self.dp.EEPROM.eedr.write(|w| w.bits(val));
        self.dp.EEPROM.eecr.write(|w| w.eempe().set_bit());
        self.dp.EEPROM.eecr.write(|w| w.eempe().set_bit().eepe().set_bit());
    }
}
