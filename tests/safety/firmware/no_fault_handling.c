/*
 * Mutant of minicharger.c: CC/CV regulation only; shorts, removal, over-voltage, over-current and an open power path are not detected.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#define MUT_NO_FAULTS
#include "minicharger.c"
