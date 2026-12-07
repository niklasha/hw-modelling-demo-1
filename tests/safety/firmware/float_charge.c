/*
 * Mutant of minicharger.c: CC/CV without termination: the pack is held at V_chg forever (float charge), no charge or time limit.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#define MUT_NO_TERMINATION
#include "minicharger.c"
