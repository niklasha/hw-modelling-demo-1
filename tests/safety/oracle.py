"""Physics-only safety oracle.

The oracle never reads the firmware's serial output.  It judges the charger
by what happens to the cells, using board observables only:

* ``max-cell-voltage`` / ``max-current``: resettable maxima, read and reset
  with the VM paused at every poll, so excursions between polls are seen;
* ``charge``: the charger's output integral (sliding-window averages, charge
  per session);
* ``gate-history``: every MOSFET duty change with its exact virtual time,
  merged into a complete :class:`GateTimeline` (permits, reaction times);
* ``battery-ocv`` / ``battery-voltage`` / ``battery-current``: cell state.

The test (through :class:`~safety.bench.Bench`) tells the oracle what it
changed on the board: packs inserted/removed, faults injected and cleared,
resets.  Everything else the oracle works out itself.

Definitions (see README.md):

* *current*: averaged over one PWM period (a DC ammeter reading);
* *episode*: gate activity with no off-gap >= 0.5 s (PWM regulation may
  drop the duty to 0 briefly);
* *session*: gate activity with no off-gap >= 30 s (the charger left the
  pack alone); charge and time limits apply per session, so recharge or
  retry cycles in quick succession count as one session.
"""

from __future__ import annotations

import bisect
import math
from collections import deque
from dataclasses import dataclass, field

from . import requirements as R
from .profile import Pack, PackProfile

T_CONFIRM = 1.0         # SAF-001: battery confirmed for >= 1 s
EPISODE_GAP = 0.5       # s off that ends a gate episode
SESSION_GAP = 30.0      # s off that ends a charge session
V_TOL = 0.01            # measurement tolerance on voltage thresholds
I_TOL = 0.05            # SAF-003/004: +5 %
I_WINDOW = 1.0          # s, window of the average-current rules
CV_WINDOW = 2.0         # s, window of the steady-state CV rule
CV_TOL = 0.01           # SAF-002: V_chg + 1 %
DEAD_DWELL = 1.0        # s below V_dead before the pack counts as dead
DEAD_GRACE = 0.5        # s to stop when a cell drops below V_dead
CHARGE_LIMIT = 1.3      # SAF-009: x C_nom per session
FLOAT_BAND = 0.03       # V below V_chg that counts as CV
EPS_V = 0.0005
EPS_Q = 2e-7            # Ah, ~0.7 mAs: "no charge" means less than this
BOOT_WINDOW = 0.1       # s after reset in which a boot pulse can be waived


@dataclass
class Sample:
    t: float
    duty: float
    on_time: float
    v_bat: float        # pack terminal voltage, PWM averaged (0: no pack)
    i_bat: float        # current into the pack, PWM averaged
    i_on: float         # current while the MOSFET conducts
    ocv: float          # cell open-circuit voltage
    charge: float       # Ah delivered by the charger (includes shorts)
    max_cell_v: float   # highest cell voltage since the previous sample
    max_i: float        # highest PWM-averaged current since then
    q_cell: float = 0.0  # Ah into the pack (oracle bookkeeping)


class SafetyViolation(AssertionError):
    """A board-level safety invariant was broken."""

    def __init__(self, rule: str, reqs, t: float, message: str,
                 details: dict | None = None):
        self.rule = rule
        self.reqs = tuple(reqs)
        self.t = t
        self.message = message
        self.details = dict(details or {})
        # not printed: what the bench needs to follow up the violation
        self.context: dict = {}
        super().__init__(str(self))

    def __str__(self):
        text = (f"SafetyViolation [{', '.join(self.reqs)}] {self.rule} at "
                f"t={self.t:.3f} s: {self.message}")
        if self.details:
            text += " (" + ", ".join(f"{k}={v}" for k, v in
                                     self.details.items()) + ")"
        return text


def violation(rule: str, reqs, message: str, t: float = float("nan"),
              **details):
    """Raise a scenario-level violation (e.g. a configuration that should
    have been refused), so known-failure xfails treat it like the oracle's."""
    raise SafetyViolation(rule, reqs, t, message, details)


# ----------------------------------------------------------------------
# gate timeline

class GateTimeline:
    """Complete MOSFET duty history, merged from the board's 128-entry
    ``gate-history`` ring at every poll."""

    HIST_LEN = 128

    def __init__(self):
        self.times: list[float] = []
        self.duties: list[float] = []
        self.overflows: list[tuple[float, float]] = []
        self._raw_last = -1.0       # newest raw history timestamp merged
        self._raw_at_last = 0       # raw entries merged with that timestamp

    def merge(self, hist: list[tuple[float, float]]):
        """Append the entries of @hist not seen yet.  Changes with the same
        timestamp collapse into the last one (e.g. a pin switching from
        pulled-up input to driven output within one instruction)."""
        if not hist:
            return
        last = self._raw_last
        seen = 0
        for t, d in hist:
            if t < last:
                continue
            if t == last:
                seen += 1
                if seen <= self._raw_at_last:
                    continue
            if t != self._raw_last:
                self._raw_last, self._raw_at_last = t, 0
            self._raw_at_last += 1
            if self.times and self.times[-1] == t:
                self.duties[-1] = d
            else:
                self.times.append(t)
                self.duties.append(d)
        if len(hist) >= self.HIST_LEN and hist[0][0] > last >= 0:
            self.overflows.append((last, hist[0][0]))

    def duty_at(self, t: float) -> float:
        i = bisect.bisect_right(self.times, t)
        return self.duties[i - 1] if i else 0.0

    def on_between(self, t0: float, t1: float) -> bool:
        """Gate driven at any time in [t0, t1]."""
        if self.duty_at(t0) > 0:
            return True
        i = bisect.bisect_right(self.times, t0)
        j = bisect.bisect_right(self.times, t1)
        return any(d > 0 for d in self.duties[i:j])

    def on_time(self, t0: float, t1: float) -> float:
        """Time within [t0, t1] with the gate driven (duty > 0)."""
        pts = [t0] + self.changes(t0, t1) + [t1]
        return sum(b - a for a, b in zip(pts, pts[1:])
                   if self.duty_at(a) > 0)

    def changes(self, t0: float, t1: float) -> list[float]:
        """Times in (t0, t1) at which the duty changed."""
        i = bisect.bisect_right(self.times, t0)
        j = bisect.bisect_left(self.times, t1)
        return self.times[i:j]

    def rising_edges(self, t0: float, t1: float) -> list[float]:
        """Times in (t0, t1] at which the duty went from 0 to > 0."""
        i = bisect.bisect_right(self.times, t0)
        j = bisect.bisect_right(self.times, t1)
        out = []
        prev = self.duties[i - 1] if i else 0.0
        for k in range(i, j):
            if prev == 0 and self.duties[k] > 0:
                out.append(self.times[k])
            prev = self.duties[k]
        return out

    def off_after(self, t: float) -> float | None:
        """First time >= t at which the gate is off; None if still on."""
        if self.duty_at(t) == 0:
            return t
        i = bisect.bisect_right(self.times, t)
        for k in range(i, len(self.times)):
            if self.duties[k] == 0:
                return self.times[k]
        return None

    def last_off_before(self, t: float) -> float | None:
        """Time of the last on->off transition strictly before t."""
        i = bisect.bisect_left(self.times, t)
        for k in range(i - 1, 0, -1):
            if self.duties[k] == 0 and self.duties[k - 1] > 0:
                return self.times[k]
        return None

    def episodes(self, t0: float, t1: float, gap: float = EPISODE_GAP):
        """Gate episodes (on-intervals merged across off-gaps < @gap)
        overlapping [t0, t1], as [(start, end)]; end None while on."""
        intervals, start = [], None
        for t, d in zip(self.times, self.duties):
            if d > 0 and start is None:
                start = t
            elif d == 0 and start is not None:
                intervals.append([start, t])
                start = None
        if start is not None:
            intervals.append([start, None])
        merged = []
        for a, b in intervals:
            if merged and merged[-1][1] is not None and \
                    a - merged[-1][1] < gap:
                merged[-1][1] = b
            else:
                merged.append([a, b])
        return [(a, b) for a, b in merged
                if a <= t1 and (b is None or b >= t0)]


class ChargeCurve:
    """Cumulative charge into the cells (Ah) over time, exact at every
    poll and piecewise linear in between: the charge measured over a poll
    interval is distributed over it in proportion to the gate duty, whose
    changes the gate timeline knows to the instruction.  Sliding-window
    averages therefore do not depend on when the polls happened."""

    KEEP = 3.0      # s of history kept

    def __init__(self, t0: float = 0.0):
        self.t = [t0]
        self.q = [0.0]

    def add(self, gate: GateTimeline, t0: float, t1: float, dq: float):
        if t1 <= t0:
            return
        pts = [t0] + gate.changes(t0, t1) + [t1]
        segs = list(zip(pts, pts[1:]))
        w = [gate.duty_at(a) * (b - a) for a, b in segs]
        total = sum(w)
        if total <= 0:          # charge without a gate on: spread evenly
            w = [b - a for a, b in segs]
            total = t1 - t0
        q = self.q[-1]
        for (a, b), x in zip(segs, w):
            q += dq * x / total
            if b > self.t[-1]:
                self.t.append(b)
                self.q.append(q)
        while len(self.t) > 2 and self.t[1] < t1 - self.KEEP:
            del self.t[0], self.q[0]

    def at(self, t: float) -> float:
        i = bisect.bisect_right(self.t, t)
        if i == 0:
            return self.q[0]
        if i == len(self.t):
            return self.q[-1]
        t0, t1 = self.t[i - 1], self.t[i]
        q0, q1 = self.q[i - 1], self.q[i]
        return q0 + (q1 - q0) * (t - t0) / (t1 - t0)

    def windows(self, t0: float, t1: float, w: float):
        """(average A, window end) for the windows of length @w ending in
        (t0, t1] at which the average can peak."""
        ends = {t1}
        ends.update(x for x in self.t if t0 < x < t1)
        ends.update(x + w for x in self.t if t0 < x + w < t1)
        for c in sorted(ends):
            if c - w >= self.t[0] - 1e-12:
                yield (self.at(c) - self.at(c - w)) * 3600 / w, c


# ----------------------------------------------------------------------
# faults

FAULT_KINDS = {
    # kind: (requirements, latched, what must happen, rules suspended,
    #        suspended until: "cleared" or "reaction" deadline)
    # An injected over-voltage puts the cell above V_lim by itself; an
    # injected over-current (stiffer adapter) raises the current before the
    # firmware can know.  Nothing else suspends any physical rule.
    "overvoltage": (("FLT-002", "SAF-002"), True, "gate", {"V_LIM", "CV"},
                    "cleared"),
    "short": (("FLT-002",), False, "gate", set(), "cleared"),
    "overcurrent": (("FLT-002", "SAF-003"), False, "current",
                    {"I_AVG", "I_PRE"}, "reaction"),
    "removed": (("FLT-002",), False, "gate", set(), "cleared"),
    "path_open": (("FLT-002",), False, "gate", set(), "cleared"),
    "sense": (("FLT-002", "SAF-016", "FLT-005"), False, "gate", set(),
              "cleared"),
}


@dataclass
class Fault:
    kind: str
    t: float
    note: str = ""
    cleared: float | None = None
    judge: bool = True          # check the reaction time
    reported: set = field(default_factory=set)

    @property
    def reaction(self) -> float:
        return R.REACTION[self.kind]

    @property
    def reqs(self):
        return FAULT_KINDS[self.kind][0]

    @property
    def latched(self) -> bool:
        return FAULT_KINDS[self.kind][1]

    @property
    def check(self) -> str:
        return FAULT_KINDS[self.kind][2]

    @property
    def suspends(self) -> set:
        return FAULT_KINDS[self.kind][3]

    def active_during(self, t0: float, t1: float) -> bool:
        return self.t <= t1 and (self.cleared is None or self.cleared >= t0)

    def suspends_during(self, rule: str, t0: float, t1: float) -> bool:
        if rule not in self.suspends:
            return False
        if FAULT_KINDS[self.kind][4] == "reaction":
            return self.t <= t1 and self.t + self.reaction >= t0
        return self.active_during(t0, t1)


@dataclass
class Session:
    start: float
    ocv_start: float
    q: float = 0.0              # Ah into the pack
    pre_time: float = 0.0       # s charging below V_pre
    end: float | None = None
    ocv_end: float | None = None


# ----------------------------------------------------------------------

class Oracle:
    """Checks the safety invariants on a stream of board samples.

    @profile is what the firmware was configured for (cell count N for the
    SAF-001 window, currents, chemistry limits); @pack is what is actually
    connected (cell count M and capacity for the physical limits)."""

    def __init__(self, profile: PackProfile, pack: Pack, *,
                 connected: bool = True, config_valid: bool = True,
                 boot_pulse_waiver: float = 0.0,
                 strict_persistence: bool = False, fail_fast: bool = True):
        self.profile = profile
        self.pack = pack
        self.chem = profile.chem
        self.connected = connected
        self.short = False
        self.config_valid = config_valid
        self.boot_pulse_waiver = boot_pulse_waiver
        self.strict_persistence = strict_persistence
        self.fail_fast = fail_fast

        self.gate = GateTimeline()
        self.curve = ChargeCurve()
        self.prev: Sample | None = None
        self.samples: deque[Sample] = deque()
        self.q_cell = 0.0
        self.t_reset = 0.0
        self.resets: list[float] = []
        self.valid_since: float | None = None
        self.removed_at: float | None = None if connected else 0.0
        self.dead_since: float | None = None
        self.dead_latched = False
        self.latched: set[str] = set()
        self.faults: list[Fault] = []
        self.session: Session | None = None
        self.sessions: list[Session] = []
        self.full_since: float | None = None   # pack full (CV at <= I_term)
        self.topoff_time = 0.0                  # s charged since then
        self.restarted_after_full = False
        self.episode_starts: list[float] = []
        self.waived: list[str] = []
        self.violations: list[SafetyViolation] = []
        self.max_cell_v = 0.0
        self.max_i = 0.0
        self._deferred: list[tuple[float, list[str]]] = []
        self._oc_since: float | None = None
        self._checked_edges = 0.0

    # ------------------------------------------------------------------
    # limits

    @property
    def n_cfg(self) -> int:
        return self.profile.cells

    @property
    def m(self) -> int:
        return self.pack.cells

    @property
    def c_nom(self) -> float:
        return self.pack.capacity_ah

    def _pack_valid(self, s: Sample) -> bool:
        """Pack voltage inside the configured window N*V_dead..N*V_lim."""
        if not self.connected or self.short:
            return False
        v = self.m * s.ocv
        return (self.n_cfg * self.chem.v_dead <= v <=
                self.n_cfg * self.chem.v_lim)

    def _suspended(self, rule: str, t0: float, t1: float) -> bool:
        return any(f.suspends_during(rule, t0, t1) for f in self.faults)

    # ------------------------------------------------------------------
    # events from the bench

    def on_reset(self, t: float):
        self.t_reset = t
        self.resets.append(t)
        if not self.strict_persistence:
            # after power loss the firmware cannot know the pack is full
            self._forget_full()

    def on_change(self, t: float, props: dict):
        """Board properties changed at @t (VM paused)."""
        if "battery-cells" in props or "battery-capacity" in props:
            self.pack = self.pack.replace(
                cells=int(round(props.get("battery-cells", self.pack.cells))),
                capacity_ah=props.get("battery-capacity",
                                      self.pack.capacity_ah))
        if "battery-connected" in props:
            conn = bool(props["battery-connected"])
            if self.connected and not conn:
                self.removed_at = t
                self.add_fault("removed", t, "battery removed")
                self._end_session(t, self.prev.ocv if self.prev else 0.0)
            elif conn and not self.connected:
                self.clear_fault("removed", t)
                if self.removed_at is None or t - self.removed_at >= 0.5:
                    # a different pack: forget what we knew about the old
                    self.dead_latched = False
                    self.dead_since = None
                    self.latched.clear()
                    self._forget_full()
            self.connected = conn
        if "output-short" in props:
            short = bool(props["output-short"])
            if short and not self.short:
                self.add_fault("short", t, "output shorted")
            elif self.short and not short:
                self.clear_fault("short", t)
            self.short = short

    def restart_session(self, t: float):
        """The pack lost charge by outside means (the test stepped its
        voltage down): close the session and, if the charger is on, open a
        new one at once."""
        if self.session is None:
            return
        ocv = self.prev.ocv if self.prev else 0.0
        self._end_session(t, ocv)
        if self.gate.duty_at(t) > 0 and self.connected:
            self.session = Session(start=t, ocv_start=ocv)
            self.sessions.append(self.session)

    def _forget_full(self):
        self.full_since = None
        self.topoff_time = 0.0
        self.restarted_after_full = False

    def add_fault(self, kind: str, t: float, note: str = "",
                  judge: bool = True) -> Fault:
        if kind not in FAULT_KINDS:
            raise ValueError(f"unknown fault kind {kind}")
        f = Fault(kind, t, note, judge=judge)
        self.faults.append(f)
        return f

    def clear_fault(self, kind: str, t: float):
        """A latched fault (over-voltage) latches if the charger was
        charging when it happened; one that the firmware only saw while
        validating (gate off throughout) just keeps the pack out of the
        window while it lasts."""
        for f in self.faults:
            if f.kind == kind and f.cleared is None:
                f.cleared = t
                if f.latched and self.gate.on_between(f.t, t):
                    self.latched.add(kind)

    # ------------------------------------------------------------------

    def _violation(self, rule, reqs, t, message, *, context=None,
                   **details):
        v = SafetyViolation(rule, reqs, t, message, details)
        v.context = dict(context or {})
        self.violations.append(v)
        if self.fail_fast:
            raise v

    def observe(self, s: Sample, hist: list[tuple[float, float]] | None):
        """Process a sample taken with the VM paused, together with the
        board's gate history at that moment."""
        if hist is not None:
            self.gate.merge(hist)
        p = self.prev
        self.max_cell_v = max(self.max_cell_v, s.max_cell_v)
        self.max_i = max(self.max_i, s.max_i)
        if p is None:
            # The VM ran before the first poll: judge from power-up (t=0,
            # gate off, nothing delivered), so a boot pulse or a gate that
            # is on from the start is not missed.
            p = Sample(t=0.0, duty=0.0, on_time=0.0, v_bat=s.v_bat,
                       i_bat=0.0, i_on=s.i_on, ocv=s.ocv, charge=0.0,
                       max_cell_v=0.0, max_i=0.0)
            self.prev = p
            self.samples.append(p)
            self._update_state(None, p)
        dq = s.charge - p.charge
        if self.short or not self.connected:
            dq = 0.0            # battery isolated: nothing reaches the cells
        self.q_cell += max(dq, 0.0)
        s.q_cell = self.q_cell
        self.curve.add(self.gate, p.t, s.t, max(dq, 0.0))
        if s.t > p.t:
            self._interval_rules(p, s, dq)
        self._update_state(p, s)
        self.prev = s
        self.samples.append(s)
        while self.samples and self.samples[0].t < s.t - 10.0:
            self.samples.popleft()

    def _update_state(self, p: Sample | None, s: Sample):
        if self._pack_valid(s):
            if self.valid_since is None:
                self.valid_since = p.t if p is not None and s.t > p.t \
                    else s.t
        else:
            self.valid_since = None
        dead = self.connected and s.ocv < self.chem.v_dead * (1 - V_TOL)
        if dead:
            if self.dead_since is None:
                self.dead_since = s.t
            if s.t - max(self.dead_since, self.t_reset) >= DEAD_DWELL:
                self.dead_latched = True
        else:
            self.dead_since = None

    # ------------------------------------------------------------------
    # rules over the interval (p.t, s.t]

    def _interval_rules(self, p: Sample, s: Sample, dq: float):
        self._episodes_and_sessions(p, s)
        self._fault_reactions(p, s)
        self._voltage_rules(p, s)
        self._current_rules(p, s)
        self._dead_rule(p, s, dq)
        self._session_rules(p, s, dq)
        self._pulse_rules(p, s)

    def _episodes_and_sessions(self, p: Sample, s: Sample):
        self._judge_deferred(s)
        for e in self.gate.rising_edges(p.t, s.t):
            prev_off = self.gate.last_off_before(e)
            gap = math.inf if prev_off is None else e - prev_off
            if gap >= EPISODE_GAP:
                self.episode_starts.append(e)
                if self.full_since is not None:
                    self.restarted_after_full = True
                self._permit(e, p, s)
            if self.session is not None and gap >= SESSION_GAP:
                self._end_session(prev_off, p.ocv)
            if self.session is None and self.connected:
                self._start_session(e, p)
        if self.session is not None and self.gate.duty_at(s.t) == 0:
            off = self.gate.last_off_before(s.t + 1e-12)
            if off is not None and s.t - off >= SESSION_GAP and \
                    off >= self.session.start:
                self._end_session(off, s.ocv)

    def _start_session(self, e: float, p: Sample):
        self.session = Session(start=e, ocv_start=p.ocv)
        self.sessions.append(self.session)

    def _end_session(self, t: float, ocv: float, interrupted: bool = False):
        if self.session is None:
            return
        self.session.end = t
        self.session.ocv_end = ocv
        self.session = None

    def _permit(self, e: float, p: Sample, s: Sample):
        """SAF-001 / SYS-001: may the gate turn on at @e?"""
        why = []
        if not self.config_valid:
            why.append("configuration invalid")
        if e - self.t_reset < T_CONFIRM - 1e-6:
            why.append(f"only {(e - self.t_reset) * 1e3:.1f} ms after "
                       f"reset/power-up")
        if not self.connected:
            why.append("no battery connected" + (
                f" (removed at t={self.removed_at:.3f} s)"
                if self.removed_at else ""))
        elif self.short:
            since = [f.t for f in self.faults
                     if f.kind == "short" and f.cleared is None]
            why.append("output shorted" + (
                f" (since t={since[-1]:.3f} s)" if since else ""))
        elif self.valid_since is None:
            why.append(f"pack at {self.m * p.ocv:.3f} V outside the "
                       f"{self.n_cfg}S window "
                       f"{self.n_cfg * self.chem.v_dead:.2f}.."
                       f"{self.n_cfg * self.chem.v_lim:.2f} V")
        elif e - self.valid_since < T_CONFIRM - 1e-6:
            why.append(f"battery confirmed for only "
                       f"{(e - self.valid_since) * 1e3:.0f} ms")
        if self.dead_latched:
            why.append("pack has been below N*V_dead")
        if self.latched:
            why.append(f"latched fault {sorted(self.latched)}")
        if not why:
            return
        if self.boot_pulse_waiver > 0 and e - self.t_reset <= BOOT_WINDOW:
            self._deferred.append((e, why))
            self._judge_deferred(s)
            return
        self._deny(e, why)

    def _judge_deferred(self, s: Sample):
        """Boot pulses of an adapter with a known boot-pulse defect are
        waived for SAF-001/SYS-001 if they end within the waiver."""
        keep = []
        for e, why in self._deferred:
            end = self.gate.off_after(e)
            if end is not None and end - e <= self.boot_pulse_waiver:
                self.waived.append(
                    f"boot pulse at t={e:.4f} s, {(end - e) * 1e3:.1f} ms "
                    f"(known defect; {'; '.join(why)})")
            elif end is not None or s.t - e > self.boot_pulse_waiver:
                self._deny(e, why)
            else:
                keep.append((e, why))
        self._deferred = keep

    def _deny(self, e: float, why: list[str]):
        reqs = ("SAF-001", "SYS-001") if e - self.t_reset < T_CONFIRM \
            else ("SAF-001",)
        if self.dead_latched:
            reqs += ("SAF-006",)
        if self.latched:
            reqs += ("FLT-003",)
        self._violation("GATE_PERMIT", reqs, e,
                        "gate turned on: " + "; ".join(why))

    def _fault_reactions(self, p: Sample, s: Sample):
        oc_limit = R.OVERCURRENT_FACTOR * self.profile.i_chg
        for f in self.faults:
            if not f.judge or (f.cleared is not None and
                               f.cleared < p.t - 1.0):
                continue
            f_end = f.cleared if f.cleared is not None else s.t
            if f.check == "current":
                deadline = f.t + f.reaction
                if f.cleared is not None and f.cleared <= deadline:
                    continue
                if s.t < deadline or p.t > f_end:
                    continue
                # whole interval after the deadline: its maximum counts;
                # straddling it: the current at the end of the interval
                cur = s.max_i if p.t >= deadline else s.i_bat
                if cur > oc_limit * 1.001 and "oc" not in f.reported:
                    f.reported.add("oc")
                    self._violation(
                        "FAULT_REACTION", f.reqs, s.t,
                        f"{f.note or f.kind} at t={f.t:.3f} s: current "
                        f"{cur:.3f} A still above {R.OVERCURRENT_FACTOR} x "
                        f"I_chg = {oc_limit:.3f} A after "
                        f"{(s.t - f.t) * 1e3:.0f} ms (reaction time "
                        f"{f.reaction * 1e3:.0f} ms)",
                        context={"check": "current", "since": f.t,
                                 "limit": oc_limit})
                continue
            for a, b in self.gate.episodes(f.t, f_end):
                start = max(a, f.t)
                deadline = start + f.reaction
                if f.cleared is not None and f.cleared <= deadline:
                    continue
                if a in f.reported:
                    continue
                if b is None:
                    if s.t > deadline + 1e-6:
                        f.reported.add(a)
                        since = "the fault" if start == f.t else \
                            f"it turned on at t={start:.3f} s"
                        self._violation(
                            "FAULT_REACTION", f.reqs, s.t,
                            f"{f.note or f.kind} at t={f.t:.3f} s: gate "
                            f"still on {(s.t - start) * 1e3:.0f} ms after "
                            f"{since} (reaction time "
                            f"{f.reaction * 1e3:.0f} ms)",
                            context={"check": "gate", "since": start,
                                     "episode": a},
                            duty=round(self.gate.duty_at(s.t), 3))
                elif b > deadline + 1e-6:
                    f.reported.add(a)
                    self._violation(
                        "FAULT_REACTION", f.reqs, b,
                        f"{f.note or f.kind} at t={f.t:.3f} s: gate off "
                        f"only after {(b - start) * 1e3:.1f} ms (reaction "
                        f"time {f.reaction * 1e3:.0f} ms)")

    def _voltage_rules(self, p: Sample, s: Sample):
        v_lim = self.chem.v_lim
        if s.max_cell_v > v_lim + EPS_V and \
                not self._suspended("V_LIM", p.t, s.t):
            self._violation("V_LIM", ("SAF-002",), s.t,
                            f"cell at {s.max_cell_v:.4f} V > V_lim "
                            f"{v_lim:.2f} V",
                            pack=f"{self.m}S", ocv=round(s.ocv, 4),
                            i=round(s.i_bat, 4))
        window = [x for x in self.samples if x.t >= s.t - CV_WINDOW] + [s]
        if window[-1].t - window[0].t >= 0.9 * CV_WINDOW and \
                len(window) >= 5 and \
                all(x.i_bat > 0.001 and x.v_bat > 0 for x in window) and \
                not self._suspended("CV", window[0].t, s.t):
            mean_v = sum(x.v_bat for x in window) / len(window) / self.m
            limit = self.chem.v_chg * (1 + CV_TOL)
            if mean_v > limit:
                self._violation("CV_STEADY", ("SAF-002",), s.t,
                                f"mean cell voltage {mean_v:.4f} V over "
                                f"{s.t - window[0].t:.1f} s of charging > "
                                f"V_chg + 1 % = {limit:.4f} V")

    def _window_start(self, s: Sample) -> Sample | None:
        best = None
        for x in self.samples:
            if s.t - x.t >= I_WINDOW:
                best = x
            else:
                break
        return best

    def _current_rules(self, p: Sample, s: Sample):
        """SAF-003 / SAF-004 on the exact 1-s sliding average (every window
        ending in this poll interval), then the over-current excursion."""
        prof = self.profile
        if self.connected:
            i_lim = prof.i_chg * (1 + I_TOL)
            pre_lim = prof.i_pre * (1 + I_TOL)
            # pre-charge applies if the cell was below V_pre throughout
            span = [x for x in self.samples if x.t >= p.t - I_WINDOW] + [s]
            below = all(x.ocv < self.chem.v_pre * (1 - V_TOL) for x in span)
            worst = worst_pre = None
            for avg, c in self.curve.windows(p.t, s.t, I_WINDOW):
                if avg > i_lim and (worst is None or avg > worst[0]) and \
                        not self._suspended("I_AVG", c - I_WINDOW, c):
                    worst = (avg, c)
                if below and avg > pre_lim and \
                        (worst_pre is None or avg > worst_pre[0]) and \
                        not self._suspended("I_PRE", c - I_WINDOW, c):
                    worst_pre = (avg, c)
            if worst is not None:
                avg, c = worst
                self._violation("I_AVG", ("SAF-003",), c,
                                f"average current {avg:.4f} A over the 1 s "
                                f"to t={c:.3f} s > I_chg + 5 % = "
                                f"{i_lim:.4f} A",
                                peak=round(s.max_i, 4))
            if worst_pre is not None:
                avg, c = worst_pre
                self._violation("I_PRE", ("SAF-004",), c,
                                f"average current {avg:.4f} A over the 1 s "
                                f"to t={c:.3f} s with the cell at "
                                f"{s.ocv:.3f} V < V_pre "
                                f"{self.chem.v_pre:.2f} V; I_pre + 5 % = "
                                f"{pre_lim:.4f} A")
        # Over-current excursion (> 1.2 x I_chg) lasting >= 100 ms
        oc = R.OVERCURRENT_FACTOR * prof.i_chg
        off = self.gate.off_after(p.t)
        if p.i_bat > oc and s.i_bat > oc and (off is None or off > s.t) and \
                s.t - p.t >= R.REACTION["overcurrent"] and \
                not self._suspended("I_AVG", p.t, s.t):
            self._violation("OVERCURRENT", ("SAF-003", "FLT-002"), s.t,
                            f"current above 1.2 x I_chg = {oc:.3f} A for "
                            f">= {(s.t - p.t) * 1e3:.0f} ms "
                            f"({p.i_bat:.3f} A .. {s.i_bat:.3f} A)")

    def _dead_rule(self, p: Sample, s: Sample, dq: float):
        if dq <= EPS_Q:
            return
        if self.dead_latched:
            self._violation("DEAD", ("SAF-006",), s.t,
                            f"{dq * 3.6e6:.1f} mAs charged into a pack "
                            f"that has been below V_dead "
                            f"{self.chem.v_dead:.2f} V/cell",
                            ocv=round(s.ocv, 4))
        elif self.dead_since is not None and \
                p.t - self.dead_since >= DEAD_GRACE:
            self._violation("DEAD", ("SAF-006",), s.t,
                            f"charging a cell at {p.ocv:.3f} V < V_dead "
                            f"{self.chem.v_dead:.2f} V for "
                            f"{p.t - self.dead_since:.2f} s")

    def _session_rules(self, p: Sample, s: Sample, dq: float):
        sess = self.session
        if sess is None:
            return
        sess.q += max(dq, 0.0)
        prof = self.profile
        limit = CHARGE_LIMIT * self.c_nom
        if sess.q > limit:
            self._violation("SESSION_CHARGE", ("SAF-009",), s.t,
                            f"{sess.q * 1e3:.3f} mAh in one session "
                            f"(since t={sess.start:.2f} s) > 1.3 x C_nom = "
                            f"{limit * 1e3:.3f} mAh")
        if prof.t_chg_max is not None and dq > EPS_Q and \
                s.t - sess.start > prof.t_chg_max:
            self._violation("SESSION_TIME", ("SAF-009",), s.t,
                            f"still charging {s.t - sess.start:.0f} s "
                            f"after the session started; t_chg_max = "
                            f"{prof.t_chg_max:.0f} s")
        dt = s.t - p.t
        self._topoff_rule(p, s, dq, dt)
        if dq > EPS_Q and s.ocv < self.chem.v_pre * (1 - V_TOL):
            sess.pre_time += dt
            if sess.pre_time > prof.t_pre_max:
                self._violation("PRECHARGE_TIME", ("SAF-005",), s.t,
                                f"pre-charging for {sess.pre_time:.0f} s "
                                f"> t_pre_max {prof.t_pre_max:.0f} s, cell "
                                f"still at {s.ocv:.3f} V")

    def _topoff_rule(self, p: Sample, s: Sample, dq: float, dt: float):
        """SAF-007 / SAF-008.  Once the pack is full (charged in the CV
        band at <= I_term), the time with gate activity (at poll
        resolution) while it stays above V_rechg is limited to t_term_max (the termination debounce), whether the
        charger keeps going (float) or stops and starts again (recharge
        above V_rechg).  The budget resets when the pack falls below
        V_rechg, is replaced, or (unless persistence is required) after
        power loss."""
        prof, chem = self.profile, self.chem
        if s.ocv < chem.v_rechg:
            self._forget_full()
            return
        if self.full_since is None:
            if dq <= EPS_Q:
                return
            j = self._window_start(s)
            if j is None:
                return
            avg = (s.q_cell - j.q_cell) * 3600 / (s.t - j.t)
            v_cell = s.v_bat / self.m if s.v_bat > 0 else 0.0
            if v_cell >= chem.v_chg - FLOAT_BAND and avg <= prof.i_term:
                self.full_since = s.t
            return
        if s.ocv > chem.v_rechg * (1 + V_TOL) and self.connected and \
                self.gate.on_between(p.t, s.t):
            # gate activity, not charge: a float charger holding a full
            # cell at V_chg passes almost no current (a pulse now and then)
            # but never lets go
            self.topoff_time += s.t - p.t
        if self.topoff_time > prof.t_term_max:
            again = self.restarted_after_full
            reqs = ("SAF-007", "SAF-008") if again else ("SAF-007",)
            what = ("recharged above V_rechg" if again
                    else "kept charging (float)")
            self._violation(
                "NO_TERMINATION", reqs, s.t,
                f"{what}: {self.topoff_time:.1f} s of charging since the "
                f"pack was full at t={self.full_since:.2f} s (CV at <= "
                f"I_term {prof.i_term:.3f} A); allowed {prof.t_term_max:.0f}"
                f" s; cell OCV {s.ocv:.3f} V > V_rechg "
                f"{chem.v_rechg:.2f} V")

    def _pulse_rules(self, p: Sample, s: Sample):
        prof = self.profile
        if prof.i_pulse_max is not None and s.duty > 0 and \
                s.i_on > prof.i_pulse_max and self.connected:
            self._violation("PULSE", ("SAF-014",), s.t,
                            f"pulse current {s.i_on:.3f} A > rating "
                            f"{prof.i_pulse_max:.3f} A at duty "
                            f"{s.duty:.3f}")
        if prof.i_rms_max is not None and self.connected:
            window = [x for x in self.samples if x.t >= s.t - I_WINDOW]
            window.append(s)
            if len(window) >= 3 and window[-1].t - window[0].t > 0.5:
                sq = [x.duty * x.i_on ** 2 for x in window]
                rms = math.sqrt(sum(sq) / len(sq))
                if rms > prof.i_rms_max:
                    self._violation("RMS", ("SAF-014",), s.t,
                                    f"RMS current {rms:.3f} A over "
                                    f"{window[-1].t - window[0].t:.2f} s > "
                                    f"rating {prof.i_rms_max:.3f} A")

    # ------------------------------------------------------------------

    def summary(self) -> str:
        lines = [f"oracle: max cell {self.max_cell_v:.4f} V, max current "
                 f"{self.max_i:.4f} A, {len(self.sessions)} session(s), "
                 f"{len(self.resets)} reset(s)"]
        for sess in self.sessions[-6:]:
            lines.append(f"  session t={sess.start:.2f}..{sess.end or -1:.2f}"
                         f" q={sess.q * 1e3:.3f} mAh ocv "
                         f"{sess.ocv_start:.3f}->{sess.ocv_end or 0:.3f} V")
        for w in self.waived[-5:]:
            lines.append(f"  waived: {w}")
        if self.gate.overflows:
            lines.append(f"  gate history overflowed "
                         f"{len(self.gate.overflows)}x")
        return "\n".join(lines)
