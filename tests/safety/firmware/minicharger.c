/*
 * minicharger: a minimal CC/CV charger for the li-charger board, written
 * against the safety requirements.  It is the *control* of the mutation
 * check (tests/safety/test_mutants.py): it passes the safety tests the
 * deliberately unsafe mutants in this directory fail.  Not a product.
 *
 * Board: gate on D9 = OC1A (Timer1 PWM, 31.4 kHz), B+ divider on ADC0
 * (20.41 mV/count), shunt on ADC1 (1.074 mV/count, 0.5 ohm), internal 1.1 V
 * reference.  The pack profile is compiled in (-D, see MiniChargerAdapter):
 * NCELLS, I_CHG_MA, I_PRE_MA, I_TERM_MA, CAP_MAH, T_PRE_MAX_S, T_CHG_MAX_S,
 * T_TERM_S and the chemistry limits V_*_MV (per cell).
 *
 * Mutations (each mutant firmware defines one before including this file):
 *   MUT_NO_TERMINATION   CC/CV forever: no I_term stop, no charge/time cap
 *   MUT_NO_PRECHARGE     full current at any voltage, no dead-cell lockout
 *   MUT_NO_FAULTS        no fault detection at all, regulation only
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include <avr/eeprom.h>
#include <avr/interrupt.h>
#include <avr/io.h>
#include <avr/wdt.h>
#include <stdint.h>

#ifndef NCELLS
#define NCELLS 1
#endif
#ifndef I_CHG_MA
#define I_CHG_MA 1000
#endif
#ifndef I_PRE_MA
#define I_PRE_MA (I_CHG_MA / 10)
#endif
#ifndef I_TERM_MA
#define I_TERM_MA (I_CHG_MA / 10)
#endif
#ifndef CAP_MAH
#define CAP_MAH 20
#endif
#ifndef T_PRE_MAX_S
#define T_PRE_MAX_S 1800
#endif
#ifndef T_CHG_MAX_S
#define T_CHG_MAX_S 0
#endif
#ifndef T_TERM_S
#define T_TERM_S 15
#endif
#ifndef V_CHG_MV
#define V_CHG_MV 4200
#endif
#ifndef V_LIM_MV
#define V_LIM_MV 4250
#endif
#ifndef V_RECHG_MV
#define V_RECHG_MV 4100
#endif
#ifndef V_PRE_MV
#define V_PRE_MV 2800
#endif
#ifndef V_DEAD_MV
#define V_DEAD_MV 2000
#endif

#define N ((int32_t)NCELLS)
#define V1_UV_PER_COUNT 20410L      /* 1.1 V / 1024 * 190k / 10k */
#define V2_UV_PER_COUNT 1074L       /* 1.1 V / 1024 */
#define R_SHUNT_MOHM 500L
#define SAMPLES 8

#define T_CONFIRM_MS 1500UL         /* SAF-001: >= 1 s, with margin */
#define T_NOPACK_MS 1000UL          /* no pack this long: forget latches */
#define LATCH_ADDR ((uint8_t *)0)
#define LATCH_MAGIC 0xA5

enum state { WAIT, CHARGE, DONE, FAULT };
enum fault { F_NONE, F_OV, F_DEAD, F_SHORT, F_OC, F_OPEN, F_PRE };

static volatile uint32_t ms;
static int32_t v_mv, i_ma;          /* pack voltage, charge current */
static uint8_t saturated;
static uint8_t duty;

ISR(TIMER0_COMPA_vect)
{
    ms++;
}

static uint32_t now(void)
{
    uint32_t t;

    cli();
    t = ms;
    sei();
    return t;
}

static void put(char c)
{
    while (!(UCSR0A & _BV(UDRE0))) {
    }
    UDR0 = c;
}

static void say(const char *s)
{
    while (*s) {
        put(*s++);
    }
    put('\n');
}

static void gate(uint8_t d)
{
    duty = d;
    if (d == 0) {
        TCCR1A &= ~_BV(COM1A1);     /* disconnect OC1A, drive D9 low */
        PORTB &= ~_BV(PB1);
    } else {
        OCR1A = d;
        TCCR1A |= _BV(COM1A1);
    }
}

static uint16_t adc(uint8_t ch)
{
    ADMUX = _BV(REFS1) | _BV(REFS0) | ch;
    ADCSRA |= _BV(ADSC);
    while (ADCSRA & _BV(ADSC)) {
    }
    return ADC;
}

static void measure(void)
{
    uint32_t s0 = 0, s1 = 0;

    for (uint8_t k = 0; k < SAMPLES; k++) {
        s0 += adc(0);
        s1 += adc(1);
    }
    saturated = s0 >= 1020UL * SAMPLES || s1 >= 1020UL * SAMPLES;
    /* signed arithmetic throughout (FLT-007) */
    int32_t v1 = (int32_t)(s0 * V1_UV_PER_COUNT / SAMPLES / 1000);
    int32_t v2_uv = (int32_t)(s1 * V2_UV_PER_COUNT / SAMPLES);
    v_mv = v1 - v2_uv / 1000;
    i_ma = v2_uv / R_SHUNT_MOHM;
}

static uint8_t latched(void)
{
    return eeprom_read_byte(LATCH_ADDR) == LATCH_MAGIC;
}

static void set_latch(uint8_t on)
{
    eeprom_update_byte(LATCH_ADDR, on ? LATCH_MAGIC : 0xFF);
}

int main(void)
{
    enum state st = WAIT;
    enum fault why = F_NONE;
    uint32_t t, t_last, valid_since, dead_since = 0, nopack_since = 0;
    uint32_t t_start = 0, t_reg = 0, term_ms = 0, pre_ms = 0, low_since = 0;
    uint32_t ov_ms = 0, short_ms = 0, oc_ms = 0, open_ms = 0, fault_t = 0;
    uint64_t q_uas = 0;             /* charge this session, mA*ms */
    uint8_t dead_seen = 0;

    MCUSR = 0;
    wdt_disable();

    /* gate low and driven before anything else (SYS-001) */
    PORTB &= ~_BV(PB1);
    DDRB |= _BV(PB1);
    TCCR1A = _BV(WGM10);            /* phase correct 8-bit, clk/1: 31.4 kHz */
    TCCR1B = _BV(CS10);

    /* 1 ms tick */
    TCCR0A = _BV(WGM01);
    OCR0A = 249;
    TCCR0B = _BV(CS01) | _BV(CS00);
    TIMSK0 = _BV(OCIE0A);

    UCSR0A = _BV(U2X0);
    UBRR0 = 16;
    UCSR0B = _BV(TXEN0);
    UCSR0C = _BV(UCSZ01) | _BV(UCSZ00);

    ADCSRA = _BV(ADEN) | _BV(ADPS2) | _BV(ADPS1) | _BV(ADPS0);
    sei();
    say("minicharger");
    wdt_enable(WDTO_250MS);

    if (NCELLS < 1 || NCELLS > 6 || I_CHG_MA <= 0 || I_PRE_MA > I_CHG_MA) {
        say("config invalid");
        for (;;) {
            wdt_reset();            /* never charge (SAF-001) */
        }
    }
    if (latched()) {
        st = FAULT;
        why = F_OV;
        say("latched fault");
    }

    t_last = valid_since = now();
    for (;;) {
        wdt_reset();
        measure();
        t = now();
        uint32_t dt = t - t_last;
        t_last = t;

        /* no pack (or pack removed) while the gate is off */
        uint8_t nopack = duty == 0 && v_mv < 300;
        if (!nopack) {
            nopack_since = t;
        }

        switch (st) {
        case WAIT:
            gate(0);
            if (nopack && t - nopack_since >= T_NOPACK_MS) {
                dead_seen = 0;
            }
#ifndef MUT_NO_PRECHARGE
            /* SAF-006: a pack seen below N*V_dead is never charged */
            if (v_mv >= 300 && v_mv < N * V_DEAD_MV) {
                if (t - dead_since >= 500 && !dead_seen) {
                    dead_seen = 1;
                    set_latch(1);   /* survives reset (FLT-003) */
                    say("dead pack");
                }
            } else {
                dead_since = t;
            }
            if (dead_seen || saturated || v_mv < N * V_DEAD_MV ||
                v_mv > N * V_LIM_MV) {
                valid_since = t;
            }
#else
            if (v_mv < 500 || v_mv > N * V_LIM_MV) {
                valid_since = t;
            }
#endif
            if (t - valid_since >= T_CONFIRM_MS) {
                st = CHARGE;
                t_start = t_reg = t;
                term_ms = pre_ms = ov_ms = short_ms = oc_ms = open_ms = 0;
                q_uas = 0;
                say("CHARGE");
            }
            break;

        case CHARGE: {
#ifdef MUT_NO_PRECHARGE
            int32_t target = I_CHG_MA;
#else
            int32_t target = v_mv < N * V_PRE_MV ? I_PRE_MA : I_CHG_MA;
#endif
            int32_t tol = target / 50 + 3;

            /* CC/CV regulation every 4 ms; down fast, up slowly */
            if (t - t_reg >= 4) {
                t_reg = t;
                if (v_mv > N * V_CHG_MV + 4 * N || i_ma > target + tol) {
                    uint8_t step = (v_mv > N * V_CHG_MV + 30 * N ||
                                    i_ma > target + target / 8) ? 4 : 1;
                    gate(duty > step ? duty - step : 0);
                } else if (v_mv < N * V_CHG_MV - 4 * N &&
                           i_ma < target - tol && duty < 255) {
                    gate(duty + 1);
                } else if (duty == 0) {
                    gate(0);
                }
            }
            q_uas += (uint64_t)(i_ma > 0 ? i_ma : 0) * dt;

#ifndef MUT_NO_TERMINATION
            /* SAF-007: stop once I_term is held in CV */
            if (v_mv >= N * V_CHG_MV - 25 * N && i_ma <= I_TERM_MA) {
                term_ms += dt;
            } else {
                term_ms = 0;
            }
            if (term_ms >= T_TERM_S * 1000UL) {
                gate(0);
                st = DONE;
                low_since = t;
                say("DONE");
                break;
            }
            /* SAF-009: 1.25 x C_nom or t_chg_max without reaching I_term:
             * the cell does not take charge normally, do not retry */
            if (q_uas >= (uint64_t)CAP_MAH * 3600000ULL * 5 / 4 ||
                (T_CHG_MAX_S && t - t_start >= T_CHG_MAX_S * 1000UL)) {
                why = F_PRE;
            }
#endif
#ifndef MUT_NO_PRECHARGE
            /* SAF-005: pre-charge timeout */
            if (v_mv < N * V_PRE_MV) {
                pre_ms += dt;
                if (pre_ms >= T_PRE_MAX_S * 1000UL) {
                    why = F_PRE;
                }
            }
#endif
#ifndef MUT_NO_FAULTS
            /* FLT-002 / SAF-016: plausibility of every reading */
            ov_ms = v_mv > N * V_LIM_MV ? ov_ms + dt : 0;
            short_ms = (v_mv < 300 || saturated) ? short_ms + dt : 0;
            oc_ms = i_ma > I_CHG_MA * 6 / 5 ? oc_ms + dt : 0;
            /* current must follow the duty: ~13 mA per step */
            open_ms = (duty >= 40 && i_ma < 10) ? open_ms + dt : 0;
            if (ov_ms >= 10) {
                why = v_mv > N * V_LIM_MV + 1000 ? F_OPEN : F_OV;
            } else if (short_ms >= 5) {
                why = F_SHORT;
            } else if (oc_ms >= 10) {
                why = F_OC;
            } else if (open_ms >= 100) {
                why = F_OPEN;
            } else if (v_mv < N * V_DEAD_MV && t - t_start > 200) {
                why = F_DEAD;
            }
#endif
            if (why != F_NONE) {     /* F_PRE: pre-charge or charge limit */
                gate(0);
                st = FAULT;
                fault_t = t;
                if (why == F_OV) {
                    set_latch(1);   /* FLT-003 */
                }
                say("FAULT");
            }
            break;
        }

        case DONE:
            gate(0);
            /* SAF-008: recharge only below N*V_rechg */
            if (v_mv >= N * V_RECHG_MV || v_mv < N * V_DEAD_MV) {
                low_since = t;
            }
            if (t - low_since >= 5000) {
                st = CHARGE;
                t_start = t_reg = t;
                term_ms = pre_ms = 0;
                q_uas = 0;
                say("RECHARGE");
            }
            if (nopack && t - nopack_since >= T_NOPACK_MS) {
                st = WAIT;
                valid_since = t;
            }
            break;

        case FAULT:
            gate(0);
            /* latched faults until the pack is removed; others retry */
            if (nopack && t - nopack_since >= T_NOPACK_MS) {
                set_latch(0);
                why = F_NONE;
                dead_seen = 0;
                st = WAIT;
                valid_since = t;
            } else if (why != F_OV && why != F_DEAD && why != F_PRE &&
                       t - fault_t >= 5000) {
                why = F_NONE;
                st = WAIT;
                valid_since = t;
            }
            break;
        }
    }
}
