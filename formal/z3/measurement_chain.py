#!/usr/bin/env python3
"""Measurement chain margins for vcharge, proved with Z3.

The Verus proofs show that the kernel cuts the gate whenever the *measured*
pack voltage is above N x (V_lim - 25 mV) (SAF-002 as formalised in
spec.rs).  What the cell sees is the *true* voltage.  This script closes
the gap between the two: with the analog error SYS-004 allows and the
firmware's integer arithmetic (meas.rs `convert`, modelled exactly), a
gate that may be on implies a true voltage below N x V_lim.

Theorems, each for every chemistry and N = 1..4:

  M1  measured <= guard  ==>  true pack voltage < N x V_lim
      (the 25 mV/cell margin covers SYS-004's 0.5 % and the truncation)
  M2  N x V_chg <= guard  for every valid V_chg
      (the CV target sits below the cut-off, so charging can finish)
  M3  at N x V_lim and the hardware's largest current, no channel clips,
      for every calibration CFG-009 accepts
  M4  the converted values fit the u16 fields without truncation

Each theorem is checked by asking Z3 for a counterexample; "unsat" means
there is none.  For M1 the script also reports the worst case, the
highest true voltage at which the gate may still be on.

Run: python3 formal/z3/measurement_chain.py   (needs z3-solver)
"""

from __future__ import annotations

import sys

from z3 import And, If, Int, Optimize, Real, Solver, ToReal, sat, unsat

# --- constants, as in rust/vcharge-core/src/limits.rs and meas.rs ----------

CHEM = {  # v_chg_max, v_lim, v_dead (mV per cell)
    "NMC": (4200, 4250, 2000),
    "LCO": (4200, 4250, 2500),
    "LFP": (3600, 3650, 2000),
    "LTO": (2700, 2800, 1500),
}
N_MAX = 4
GUARD_MV_PER_CELL = 25
SAMPLES = 16
SUM_SAT = 16 * 1020
V_SAT_MV = 60_000
I_SAT_MA = 60_000
I_HW_MAX_MA = 1800
# CFG-009 calibration windows
V1_GAIN = (19_390, 21_430)   # uV of B+ per count
V2_GAIN = (1_020, 1_128)     # uV of shunt drop per count
SHUNT = (450, 550)           # mOhm
# SYS-004: total pack-voltage uncertainty, fraction of N x V_chg
SYS004 = (5, 1000)           # 0.5 %

failures = 0


def check(name: str, s: Solver) -> None:
    """The solver holds the negation of the claim: unsat proves it"""
    global failures
    r = s.check()
    if r == unsat:
        print(f"  {name:58s} proved")
    else:
        failures += 1
        print(f"  {name:58s} FAILED ({r})")
        if r == sat:
            print("    counterexample:", s.model())


def chain(s, n, vchg):
    """The firmware's conversion (meas.rs spec_v_mv), unsaturated branch,
    with the analog truth and the SYS-004 error bound.  Returns the true
    pack voltage (uV, real) and the measured value (mV, int)."""
    p1 = Int("p1")   # v1_sum x v1_gain
    p2 = Int("p2")   # v2_sum x v2_gain
    v_true = Real("v_true")
    s.add(0 <= p1, p1 < SUM_SAT * V1_GAIN[1], 0 <= p2, p2 < SUM_SAT * V2_GAIN[1])
    # The analog chain, calibrated: what the counts represent differs from
    # the true pack voltage by at most 0.5 % of N x V_chg
    analog = (ToReal(p1) - ToReal(p2)) / SAMPLES
    tol = n * vchg * 1000 * SYS004[0] / SYS004[1]   # uV
    s.add(analog - v_true <= tol, v_true - analog <= tol)
    # Integer arithmetic exactly as convert(): floor divisions (Z3's Int
    # division by a positive constant is floor division)
    v1_uv = p1 / SAMPLES
    v2_uv = p2 / SAMPLES
    v_mv = If(v1_uv > v2_uv, (v1_uv - v2_uv) / 1000, 0)
    return v_true, v_mv


print("M1  gate may be on  ==>  true pack voltage < N x V_lim")
worst = []
for chem, (vmax, vlim, _vdead) in CHEM.items():
    for n in range(1, N_MAX + 1):
        guard = n * (vlim - GUARD_MV_PER_CELL)
        s = Solver()
        vchg = Int("vchg")
        s.add(1 <= vchg, vchg <= vmax)
        v_true, v_mv = chain(s, n, vchg)
        # Negation: the kernel lets the gate on, the cell is at V_lim or above
        s.add(v_mv <= guard, v_true >= n * vlim * 1000)
        check(f"{chem} {n}S: v_mv <= {guard} mV ==> V < {n * vlim} mV", s)
        # Saturated branch: v_mv = 60000 is above every guard
        if not V_SAT_MV > guard:
            failures += 1
            print(f"  {chem} {n}S: saturation value not above the guard  FAILED")
        # Worst case: the highest true voltage with the gate allowed on
        o = Optimize()
        vchg = Int("vchg")
        o.add(1 <= vchg, vchg <= vmax)
        v_true, v_mv = chain(o, n, vchg)
        o.add(v_mv <= guard)
        h = o.maximize(v_true)
        assert o.check() == sat
        v = o.model().eval(v_true)
        vv = float(v.numerator_as_long()) / float(v.denominator_as_long())
        worst.append((chem, n, vv / n / 1000, vlim))

print("\n    worst case per cell with the gate allowed on:")
for chem, n, v, vlim in worst:
    if n == 1:
        print(f"    {chem}: {v:7.2f} mV/cell  (V_lim {vlim}, margin {vlim - v:5.2f} mV)")

print("\nM2  the CV target is below the cut-off")
for chem, (vmax, vlim, _vdead) in CHEM.items():
    for n in range(1, N_MAX + 1):
        s = Solver()
        vchg = Int("vchg")
        s.add(1 <= vchg, vchg <= vmax)
        s.add(n * vchg > n * (vlim - GUARD_MV_PER_CELL))
        check(f"{chem} {n}S: N x V_chg <= N x (V_lim - 25)", s)

print("\nM3  no clipping up to N x V_lim at the hardware's maximum current")
for chem, (vmax, vlim, _vdead) in CHEM.items():
    s = Solver()
    g1, g2, r = Int("g1"), Int("g2"), Int("shunt")
    s.add(V1_GAIN[0] <= g1, g1 <= V1_GAIN[1], V2_GAIN[0] <= g2, g2 <= V2_GAIN[1])
    s.add(SHUNT[0] <= r, r <= SHUNT[1])
    i = Int("i_ma")
    s.add(0 <= i, i <= I_HW_MAX_MA)
    vpack = N_MAX * vlim * 1000                     # uV, the largest pack
    vshunt = i * r                                  # uV
    # Counts per sample, from the actual gain (within 0.5 % of the
    # calibrated one): clipped if at or above 1020 of 1023
    counts1 = ToReal(vpack + vshunt) / (ToReal(g1) * (1 - 0.005))
    counts2 = ToReal(vshunt) / (ToReal(g2) * (1 - 0.005))
    s.add(If(counts1 >= 1020, True, counts2 >= 1020))
    check(f"{chem} 4S: B+ and shunt channels below 1020 counts", s)

print("\nM4  converted values fit their u16 fields")
s = Solver()
p1, p2, r = Int("p1"), Int("p2"), Int("shunt")
s.add(0 <= p1, p1 < SUM_SAT * V1_GAIN[1], 0 <= p2, p2 < SUM_SAT * V2_GAIN[1])
s.add(SHUNT[0] <= r, r <= SHUNT[1])
v1, v2 = p1 / SAMPLES, p2 / SAMPLES
s.add(If(v1 > v2, (v1 - v2) / 1000, 0) > V_SAT_MV)
check("v_mv <= 60000 below saturation", s)
s = Solver()
s.add(0 <= p2, p2 < SUM_SAT * V2_GAIN[1], SHUNT[0] <= r, r <= SHUNT[1])
s.add((p2 / SAMPLES) / r > I_SAT_MA)
check("i_ma <= 60000 below saturation", s)

print()
if failures:
    print(f"{failures} FAILED")
    sys.exit(1)
print("all theorems proved")
