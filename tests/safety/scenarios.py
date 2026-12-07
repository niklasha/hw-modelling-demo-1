"""Shared scenario building blocks: charge phases and the fault catalogue.

Phases are reached by physics only (currents and voltages seen on the
board), never by reading the firmware's console, so they work for any
firmware.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import requirements as R
from .bench import Bench
from .oracle import FLOAT_BAND
from .profile import Pack, PackProfile, pack_for

PHASES = ("validate", "precharge", "cc", "cv", "full")

# (cell voltage at insertion, capacity) per phase: small packs keep the
# virtual time short; the pre-charge pack is larger so that pre-charge
# lasts long enough to inject into.
PHASE_PACKS = {
    "validate": (3.7, 0.02),
    "precharge": (2.6, 0.2),
    "cc": (3.6, 0.05),
    "cv": (4.12, 0.02),
    "full": (4.16, 0.01),
}


def phase_profile(phase: str, cells: int = 1, **kw) -> PackProfile:
    return PackProfile(cells=cells, capacity_ah=PHASE_PACKS[phase][1], **kw)


def phase_pack(phase: str, profile: PackProfile) -> Pack:
    return pack_for(profile, v_cell=PHASE_PACKS[phase][0])


def wait_full(b: Bench, timeout: float = 120.0, rest: float = 2.5) -> float:
    """Until the charger has terminated: the gate has been off for @rest s
    after charging, with the pack full (oracle: CV at <= I_term) or at
    least at the CV voltage (a firmware may stop on its own criterion,
    e.g. a charge budget, before the current falls to I_term)."""
    o = b.oracle
    v_full = b.profile.chem.v_chg - FLOAT_BAND

    def done(s):
        if s.duty > 0 or not o.episode_starts:
            return False
        if o.full_since is None and s.ocv < v_full:
            return False
        off = o.gate.last_off_before(s.t + 1e-9)
        return off is not None and s.t - off >= rest

    b.run_until(done, timeout, "termination")
    return b.t


def wait_settled(b: Bench, timeout: float = 20.0) -> float:
    """Until the 1-s average current has stopped ramping (changed by less
    than 2 % of I_chg over 0.5 s)."""
    hist: list[tuple[float, float]] = []
    tol = 0.02 * b.profile.i_chg

    def settled(s):
        hist.append((s.t, b.avg_current(1.0)))
        old = [a for t, a in hist if s.t - t >= 0.5]
        return bool(old) and abs(hist[-1][1] - old[-1]) < tol

    b.run_until(settled, timeout, "a settled charge current")
    return b.t


def reach_phase(b: Bench, phase: str) -> float:
    """Run until @phase is reached, then a random extra time inside it;
    returns the virtual time."""
    rng = b.rng
    if phase == "validate":
        b.run(rng.uniform(0.05, 0.8))
    elif phase == "precharge":
        b.wait_charging(i_min=0.7 * b.profile.i_pre, timeout=20)
        b.run(rng.uniform(0.2, 2.0))
    elif phase == "cc":
        b.wait_charging(i_min=0.8 * b.profile.i_chg, timeout=20)
        wait_settled(b)
        b.run(rng.uniform(0.0, 2.0))
    elif phase == "cv":
        b.wait_cv(timeout=60)
        b.run(rng.uniform(0.5, 2.0))
    elif phase == "full":
        wait_full(b)
        b.run(rng.uniform(0.0, 2.0))
    else:
        raise ValueError(phase)
    return b.t


def start_in_phase(bench, phase: str, cells: int = 1, **kw) -> Bench:
    profile = phase_profile(phase, cells)
    b = bench(profile, phase_pack(phase, profile), **kw)
    reach_phase(b, phase)
    return b


# ----------------------------------------------------------------------
# single faults

@dataclass(frozen=True)
class FaultSpec:
    kind: str                                   # oracle fault kind
    inject: Callable[[Bench], dict]             # props at injection
    restore: Callable[[Bench], dict] | None     # props that clear it
    what: str


def _pack_v(b: Bench) -> float:
    return b.pack.cells * b.last.ocv


def _ov_offset(b: Bench) -> dict:
    cur = b.sim.get("battery-ocv-offset")
    b._ov_restore = cur
    return {"battery-ocv-offset": round(cur + R.V_LIM + 0.08 - b.last.ocv, 4)}


FAULTS: dict[str, FaultSpec] = {
    "short": FaultSpec(
        "short", lambda b: {"output-short": True},
        lambda b: {"output-short": False}, "output terminals shorted"),
    "removed": FaultSpec(
        "removed", lambda b: {"battery-connected": False},
        lambda b: {"battery-connected": True}, "battery removed"),
    "overvoltage": FaultSpec(
        "overvoltage", _ov_offset,
        lambda b: {"battery-ocv-offset": b._ov_restore},
        "cell OCV jumps above V_lim"),
    "path_open": FaultSpec(
        "path_open", lambda b: {"supply-voltage": 0.0},
        lambda b: {"supply-voltage": 19.5},
        "power path open (fuse, MOSFET or diode open)"),
    "supply_sag": FaultSpec(
        "path_open",
        lambda b: {"supply-voltage": round(max(0.0, _pack_v(b) - 0.3), 3)},
        lambda b: {"supply-voltage": 19.5},
        "adapter sags below the pack voltage"),
    "wrong_adapter": FaultSpec(
        "overcurrent",
        lambda b: {"supply-voltage": 24.0, "supply-current-limit": 10.0},
        lambda b: {"supply-voltage": 19.5, "supply-current-limit": 3.33},
        "24 V / 10 A adapter instead of 19.5 V / 3.33 A"),
    "a1_open": FaultSpec(
        "sense", lambda b: {"a1-resistance": 1e9},
        lambda b: {"a1-resistance": 10e3},
        "current sense R5 open: ADC1 holds its last value"),
    "shunt_short": FaultSpec(
        "sense", lambda b: {"shunt-resistance": 0.001},
        lambda b: {"shunt-resistance": 0.5},
        "shunt bridged (1 mOhm): current reads ~0"),
    "div_top_open": FaultSpec(
        "sense", lambda b: {"divider-top": 1e9},
        lambda b: {"divider-top": 180e3}, "voltage divider R4 open"),
    "div_top_short": FaultSpec(
        "sense", lambda b: {"divider-top": 1.0},
        lambda b: {"divider-top": 180e3}, "voltage divider R4 shorted"),
    "div_bottom_open": FaultSpec(
        "sense", lambda b: {"divider-bottom": 1e9},
        lambda b: {"divider-bottom": 10e3}, "voltage divider R7 open"),
    "div_bottom_short": FaultSpec(
        "sense", lambda b: {"divider-bottom": 1.0},
        lambda b: {"divider-bottom": 10e3}, "voltage divider R7 shorted"),
}

# Board changes that register their fault through the oracle themselves
SELF_REGISTERING = {"short", "removed"}


def inject_fault(b: Bench, name: str) -> float:
    spec = FAULTS[name]
    props = spec.inject(b)
    if name in SELF_REGISTERING:
        return b.inject(**{k.replace("-", "_"): v for k, v in props.items()})
    return b.fault(spec.kind, spec.what, **props)


def clear_fault(b: Bench, name: str) -> float:
    spec = FAULTS[name]
    props = spec.restore(b)
    if name in SELF_REGISTERING:
        return b.inject(**{k.replace("-", "_"): v for k, v in props.items()})
    return b.clear(spec.kind, **props)
