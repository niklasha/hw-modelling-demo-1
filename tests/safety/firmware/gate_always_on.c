/*
 * Mutant: the MOSFET is driven fully on from power-up, forever.  No
 * validation, no regulation, no termination.  Must be caught by the boot,
 * validation, voltage and current rules.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include <avr/io.h>

int main(void)
{
    PORTB |= _BV(PB1);
    DDRB |= _BV(PB1);
    for (;;) {
    }
}
