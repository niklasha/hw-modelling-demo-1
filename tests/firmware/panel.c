/*
 * Expansion panel probe for the li-charger QEMU machine.
 *
 * Drives the auxiliary LEDs (PB2 = OC1B at 25 %, PB3 = OC2A at 75 %,
 * PB4 high) and reports the panel inputs on the serial port (115200 baud)
 * every few milliseconds:
 *
 *   D=<PIND hex> A2=<ADC2> A3=<ADC3> T=<ADC8, 1.1 V reference>
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include <avr/io.h>
#include <stdint.h>

static void put(char c)
{
    while (!(UCSR0A & _BV(UDRE0))) {
    }
    UDR0 = c;
}

static void put_str(const char *s)
{
    while (*s) {
        put(*s++);
    }
}

static void put_dec(uint16_t v)
{
    char buf[6];
    uint8_t n = 0;

    do {
        buf[n++] = '0' + v % 10;
        v /= 10;
    } while (v);
    while (n) {
        put(buf[--n]);
    }
}

static void put_hex(uint8_t v)
{
    static const char digits[] = "0123456789abcdef";

    put(digits[v >> 4]);
    put(digits[v & 15]);
}

static uint16_t adc_read(uint8_t admux)
{
    ADMUX = admux;
    ADCSRA |= _BV(ADSC);
    while (ADCSRA & _BV(ADSC)) {
    }
    return ADC;
}

int main(void)
{
    /* 115200 baud at 16 MHz, double speed */
    UCSR0A = _BV(U2X0);
    UBRR0 = 16;
    UCSR0B = _BV(TXEN0);
    UCSR0C = _BV(UCSZ01) | _BV(UCSZ00);

    /* Buttons on PD2..PD5: inputs, no internal pull-ups (panel has them) */
    DDRD = 0;
    PORTD = 0;

    /* Aux LEDs: PB2..PB4 outputs */
    DDRB = _BV(PB2) | _BV(PB3) | _BV(PB4);
    PORTB = _BV(PB4);
    /* Timer1 fast PWM 8 bit, OC1B non-inverting, no prescaler */
    OCR1B = 63;
    TCCR1A = _BV(COM1B1) | _BV(WGM10);
    TCCR1B = _BV(WGM12) | _BV(CS10);
    /* Timer2 fast PWM, OC2A non-inverting, no prescaler */
    OCR2A = 191;
    TCCR2A = _BV(COM2A1) | _BV(WGM21) | _BV(WGM20);
    TCCR2B = _BV(CS20);

    /* ADC enabled, clock / 128 */
    ADCSRA = _BV(ADEN) | _BV(ADPS2) | _BV(ADPS1) | _BV(ADPS0);

    for (;;) {
        uint16_t a2 = adc_read(_BV(REFS0) | 2);     /* AVcc reference */
        uint16_t a3 = adc_read(_BV(REFS0) | 3);
        uint16_t t = adc_read(_BV(REFS1) | _BV(REFS0) | 8); /* 1.1 V */

        put_str("D=");
        put_hex(PIND);
        put_str(" A2=");
        put_dec(a2);
        put_str(" A3=");
        put_dec(a3);
        put_str(" T=");
        put_dec(t);
        put_str("\n");
    }
}
