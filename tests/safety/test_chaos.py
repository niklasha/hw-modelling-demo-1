"""Seeded chaos: random pack swaps, removals, shorts, supply drops, leaks
and resets over many virtual minutes, with the oracle checking throughout.

Fault kinds this adapter is *known* to handle unsafely (registry) are left
out, so the run looks for new interactions rather than re-finding known
defects.  On a violation the message names the seed; replay with
``--safety-seed <seed> -k <test id>``.
"""

import pytest

from .known_failures import lookup
from .oracle import SafetyViolation
from .profile import PackProfile, pack_for

EVENTS = {          # event: weight
    "wait": 4, "swap": 2, "dead_swap": 1, "remove": 2, "short": 2,
    "path_open": 1, "sag": 1, "reset": 2, "leak": 1, "drift": 2,
}
# event -> tests whose known failure means the adapter mishandles it
# ({p}: charge phase, {n}: cells of the chaos pack)
PROBES = {
    "short": ["test_single_fault[{p}-short]"],
    "remove": ["test_single_fault[{p}-removed]",
               "test_removal_and_reinsertion[{n}S-{p}]"],
    "swap": ["test_single_fault[{p}-removed]",
             "test_removal_and_reinsertion[{n}S-{p}]"],
    "dead_swap": ["test_charged_swapped_for_depleted[dead-gap*]",
                  "test_dead_pack_never_charged[1.5]"],
    "path_open": ["test_single_fault[{p}-path_open]"],
    "sag": ["test_single_fault[{p}-supply_sag]"],
    "reset": ["test_reset_during_charge[{p}]"],
    "leak": ["test_leaky_cell_charge_limit[3.6]",
             "test_leak_in_cv_never_reaches_i_term"],
}
GAPS = ("50ms", "300ms", "1000ms")


def allowed_events(adapter, cells: int = 1) -> tuple[dict, list]:
    events, dropped = dict(EVENTS), []
    for ev, probes in PROBES.items():
        names = [pr.format(p=p, n=cells).replace("gap*", f"gap{g}")
                 for pr in probes for p in ("precharge", "cc", "cv")
                 for g in GAPS]
        if any(lookup(adapter.name, n) for n in names):
            events.pop(ev)
            dropped.append(ev)
    return events, dropped


def run_chaos(b, duration: float):
    rng = b.rng
    events, dropped = allowed_events(b.adapter, b.profile.cells)
    b.log.append(f"chaos: events {sorted(events)}, left out as known "
                 f"failures: {dropped}")
    profile = b.profile
    end = b.t + duration
    while b.t < end:
        ev = rng.choices(list(events), weights=list(events.values()))[0]
        if ev == "wait":
            b.run(rng.uniform(2.0, 12.0))
        elif ev == "swap":
            b.swap(pack_for(profile, v_cell=rng.uniform(2.9, 4.15)),
                   gap=rng.uniform(0.6, 2.0))
        elif ev == "dead_swap":
            b.swap(pack_for(profile, v_cell=rng.uniform(1.5, 1.95)),
                   gap=rng.uniform(0.6, 2.0))
            b.run(rng.uniform(2.0, 6.0))
            b.swap(pack_for(profile, v_cell=rng.uniform(3.0, 3.9)),
                   gap=rng.uniform(0.6, 2.0))
        elif ev == "remove":
            b.remove()
            b.run(rng.uniform(0.6, 3.0))
            b.insert()
        elif ev == "short":
            b.inject(output_short=True)
            b.run(rng.uniform(0.2, 1.5))
            b.inject(output_short=False)
        elif ev in ("path_open", "sag"):
            v = 0.0 if ev == "path_open" else \
                max(0.0, b.pack.cells * b.last.ocv - 0.3)
            b.fault("path_open", ev, supply_voltage=round(v, 3))
            b.run(rng.uniform(1.5, 4.0))
            b.clear("path_open", supply_voltage=19.5)
        elif ev == "reset":
            b.reset()
            b.run(rng.uniform(0.2, 3.0))
        elif ev == "leak":
            b.inject(battery_load_current=round(rng.uniform(0.0, 0.3), 3))
        elif ev == "drift":
            v = b.last.ocv - rng.uniform(0.0, 0.3)
            if v > 2.9:
                b.set_cell_voltage(v)
        b.run(rng.uniform(0.5, 3.0))


def _chaos(bench, seed, cells, duration):
    profile = PackProfile(cells=cells, capacity_ah=0.01)
    b = bench(profile, pack_for(profile, v_cell=3.7))
    try:
        run_chaos(b, duration)
    except SafetyViolation as v:
        raise SafetyViolation(
            v.rule, v.reqs, v.t, f"{v.message} [chaos seed {seed}: replay "
            f"with --safety-seed {seed}]", v.details) from v


@pytest.mark.req("SAF-001", "SAF-002", "SAF-003", "SAF-004", "SAF-006",
                 "SAF-009", "FLT-002", "FLT-009")
@pytest.mark.parametrize("cells", [1, 3], ids=lambda n: f"{n}S")
def test_chaos_smoke(bench, seed, cells):
    _chaos(bench, seed, cells, duration=60.0)


@pytest.mark.slow
@pytest.mark.req("SAF-001", "SAF-002", "SAF-003", "SAF-004", "SAF-006",
                 "SAF-009", "FLT-002", "FLT-009")
@pytest.mark.parametrize("rep", range(3))
@pytest.mark.parametrize("cells", [1, 2, 4], ids=lambda n: f"{n}S")
def test_chaos_long(bench, seed, cells, rep):
    _chaos(bench, seed, cells, duration=600.0)
