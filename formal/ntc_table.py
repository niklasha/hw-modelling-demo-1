#!/usr/bin/env python3
"""The NTC table in rust/vcharge-core/src/meas.rs, generated and checked.

The divider is a 10 k pull-up to AVcc over a 10 k, B = 3435 K NTC to GND,
read ratiometrically on ADC2, so the count is 1024 x R / (R + 10 k) and
does not depend on the supply.  The firmware interpolates linearly in a
25-point table, -30 .. +90 degC in 5 degC steps.

The ADC has 1024 codes, so every claim below is checked for every code:
a proof by exhaustion, no solver needed.

  N1  NTC_TABLE in meas.rs equals the table computed from the B equation
  N2  the table falls strictly (the interpolation never divides by 0)
  N3  ntc_to_dc never rises as the count rises (monotone)
  N4  inside -20 .. +55 degC, the widest window any chemistry allows, the
      firmware's temperature is within 1.0 degC of the true temperature
      for every temperature that yields that code
  N5  codes the firmware accepts but the table does not cover clamp to
      the side of the window the true temperature is on: hot readings to
      +90 degC (above every t_max), cold ones to -30 degC (below every
      t_min)
  N6  the accepted range NTC_MIN_OK .. NTC_MAX_OK covers -30 .. +90 degC

Run: python3 formal/ntc_table.py            check
     python3 formal/ntc_table.py --print    print the table for meas.rs
"""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MEAS = ROOT / "rust" / "vcharge-core" / "src" / "meas.rs"

R_PULL = 10_000.0
R0, T0, BETA = 10_000.0, 298.15, 3435.0
T_FIRST, STEP, POINTS = -30, 5, 25
# Chemistry windows (limits.rs), 0.1 degC
T_WINDOW_MIN, T_WINDOW_MAX = -200, 550
ERR_BOUND_C = 1.0


def r_ntc(t_c: float) -> float:
    return R0 * math.exp(BETA * (1.0 / (t_c + 273.15) - 1.0 / T0))


def ratio(t_c: float) -> float:
    """ADC input over reference"""
    r = r_ntc(t_c)
    return r / (r + R_PULL)


def t_of_ratio(q: float) -> float:
    """Inverse: the temperature at which the input is q x reference"""
    r = R_PULL * q / (1.0 - q)
    return 1.0 / (math.log(r / R0) / BETA + 1.0 / T0) - 273.15


def table() -> list[int]:
    """The code the ADC returns at each table temperature: it converts to
    floor(1024 x Vin / Vref), so at exactly T_k the firmware reads T_k"""
    return [math.floor(1024 * ratio(T_FIRST + STEP * k)) for k in range(POINTS)]


def from_source() -> tuple[list[int], dict[str, int]]:
    src = MEAS.read_text()
    m = re.search(r"NTC_TABLE: \[u16; 25\] = \[(.*?)\];", src, re.S)
    tab = [int(x) for x in re.findall(r"\d+", m.group(1))]
    consts = {k: int(v) for k, v in re.findall(r"pub const (NTC_\w+_OK): u16 = (\d+);", src)}
    return tab, consts


def ntc_to_dc(x: int, tab: list[int]) -> int:
    """meas.rs ntc_to_dc, statement for statement"""
    n = len(tab)
    k = 0
    while k + 1 < n and x < tab[k + 1]:
        k += 1
    if k + 1 >= n:
        return 900
    hi, lo = tab[k], tab[k + 1]
    base = T_FIRST * 10 + STEP * 10 * k
    if x >= hi:
        t = base
    elif hi > lo:
        t = base + ((hi - x) * STEP * 10) // (hi - lo)
    else:
        t = base
    return max(-300, min(900, t))


def main() -> int:
    want = table()
    if "--print" in sys.argv:
        print(", ".join(str(v) for v in want))
        return 0
    tab, consts = from_source()
    lo_ok, hi_ok = consts["NTC_MIN_OK"], consts["NTC_MAX_OK"]
    failures = 0

    def report(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        failures += not ok
        print(f"  {name:62s} {'proved' if ok else 'FAILED'} {detail}")

    report("N1 NTC_TABLE matches the B equation", tab == want,
           "" if tab == want else f"\n     source {tab}\n     wanted {want}")
    report("N2 table strictly falling", all(a > b for a, b in zip(tab, tab[1:])))

    fw = {x: ntc_to_dc(x, tab) for x in range(1024)}
    report("N3 ntc_to_dc monotone over all 1024 codes",
           all(fw[x] >= fw[x + 1] for x in range(1023)))

    # Code x means x <= 1024 q < x + 1: true temperatures between
    # t_of_ratio((x + 1) / 1024) and t_of_ratio(x / 1024)
    worst, worst_x = 0.0, None
    for x in range(lo_ok, hi_ok + 1):
        t_hot = t_of_ratio(x / 1024)
        t_cold = t_of_ratio((x + 1) / 1024)
        if t_cold > T_WINDOW_MAX / 10 + ERR_BOUND_C or t_hot < T_WINDOW_MIN / 10 - ERR_BOUND_C:
            continue
        e = max(abs(fw[x] / 10 - t_hot), abs(fw[x] / 10 - t_cold))
        if e > worst:
            worst, worst_x = e, x
    report(f"N4 error <= {ERR_BOUND_C} degC in {T_WINDOW_MIN / 10:.0f} .. {T_WINDOW_MAX / 10:.0f} degC",
           worst <= ERR_BOUND_C, f"(worst {worst:.2f} degC at code {worst_x})")

    hot_ok = all(fw[x] >= T_WINDOW_MAX for x in range(lo_ok, hi_ok + 1)
                 if t_of_ratio((x + 1) / 1024) > 90)
    cold_ok = all(fw[x] <= T_WINDOW_MIN for x in range(lo_ok, hi_ok + 1)
                  if t_of_ratio(x / 1024) < -30)
    report("N5 clamped codes stay outside every window, on the right side", hot_ok and cold_ok)

    covers = t_of_ratio(lo_ok / 1024) >= 90 and t_of_ratio((hi_ok + 1) / 1024) <= -30
    report("N6 accepted codes cover -30 .. +90 degC", covers,
           f"({t_of_ratio((hi_ok + 1) / 1024):.1f} .. {t_of_ratio(lo_ok / 1024):.1f} degC)")

    print()
    if failures:
        print(f"{failures} FAILED")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
