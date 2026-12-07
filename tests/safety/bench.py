"""A test bench: one simulation, its firmware adapter and the oracle.

Every board change made by a test goes through the bench, which pauses the
VM, lets the oracle close the interval up to that instant, applies the
change, tells the oracle what changed, and resumes.  Between changes the
bench polls the board (VM paused for each poll, ~3 ms wall) every 100 ms of
virtual time, every 10 ms shortly after a change.
"""

from __future__ import annotations

import random
import time

from licharger import LiChargerSim, SimError

from .oracle import EPISODE_GAP, Oracle, Sample, SafetyViolation
from .profile import Pack, PackProfile, cell_voltage_props

POLL = 0.1          # s virtual between polls
FINE_POLL = 0.01    # s virtual between polls right after a change
FINE_FOR = 0.25     # s of fine polling after a change
FOLLOW_FOR = 5.0    # s virtual a late fault reaction is followed up

SAMPLE_PROPS = ("time", "gate-duty", "gate-on-time", "battery-voltage",
                "battery-current", "on-current", "battery-ocv", "charge",
                "max-cell-voltage", "max-current")


class Bench:
    def __init__(self, sim: LiChargerSim, oracle: Oracle, *, adapter,
                 profile: PackProfile, pack: Pack, rng: random.Random,
                 seed: int):
        self.sim = sim
        self.oracle = oracle
        self.adapter = adapter
        self.profile = profile
        self.pack = pack
        self.rng = rng
        self.seed = seed
        self.last: Sample | None = None
        self.log: list[str] = []
        self._fine_until = 0.0
        self._speed = 2.0
        self._wall = None
        self._following = False

    # ------------------------------------------------------------------
    # sampling

    def _read(self) -> tuple[Sample, list]:
        """Read one sample; the VM must be paused."""
        v = {p: self.sim.get(p) for p in SAMPLE_PROPS}
        hist = self.sim.gate_history()
        self.sim.set("max-cell-voltage", 0.0)
        self.sim.set("max-current", 0.0)
        s = Sample(t=v["time"], duty=v["gate-duty"],
                   on_time=v["gate-on-time"], v_bat=v["battery-voltage"],
                   i_bat=v["battery-current"], i_on=v["on-current"],
                   ocv=v["battery-ocv"], charge=v["charge"],
                   max_cell_v=v["max-cell-voltage"],
                   max_i=v["max-current"])
        return s, hist

    def _paused(self, action=None) -> Sample:
        """Pause, sample (and observe), run @action(t), resume.  A late
        fault reaction is followed up before it is raised, so the report
        says when (or whether) the charger reacted."""
        try:
            return self._paused_once(action)
        except SafetyViolation as v:
            if self._following or v.context.get("check") not in \
                    ("gate", "current"):
                raise
            raise self._follow_reaction(v) from None

    def _paused_once(self, action=None) -> Sample:
        q = self.sim.qmp
        q.cmd("stop")
        try:
            s, hist = self._read()
            self.oracle.observe(s, hist)
            self.last = s
            if action is not None:
                action(s.t)
                s2, hist2 = self._read()
                self.oracle.observe(s2, hist2)
                self.last = s2
        finally:
            q.cmd("cont")
        return s

    def _follow_reaction(self, v: SafetyViolation) -> SafetyViolation:
        """Keep running (oracle not failing fast) for up to FOLLOW_FOR s to
        measure the actual reaction of a late fault reaction @v."""
        o, ctx = self.oracle, v.context
        since = ctx["since"]
        n_before = len(o.violations)
        # the violating sample itself was not stored: start from its time
        state = {"last_high": max(v.t, self.last.t if self.last else since),
                 "low_from": None, "low_by": None}

        def gate_done(s):
            end = self._episode_end(ctx["episode"])
            return end is not None and s.t - end >= EPISODE_GAP

        def current_done(s):
            if s.duty == 0 or s.max_i <= ctx["limit"] * 1.001:
                state["low_from"] = state["last_high"]
                state["low_by"] = s.t
                return True
            state["last_high"] = s.t
            return False

        self._following = True
        o.fail_fast = False
        try:
            self.run_until(gate_done if ctx["check"] == "gate"
                           else current_done, FOLLOW_FOR, quiet=True)
        except SimError as e:
            self.log.append(f"follow-up of the late reaction stopped: {e}")
        finally:
            o.fail_fast = True
            self._following = False

        if ctx["check"] == "gate":
            end = self._episode_end(ctx["episode"])
            measured = (f"gate stayed on (not off {FOLLOW_FOR:g} s later)"
                        if end is None else
                        f"gate off at t={end:.3f} s, "
                        f"{(end - since) * 1e3:.0f} ms after it")
        elif state["low_from"] is None:
            measured = (f"current still above {ctx['limit']:.3f} A "
                        f"{FOLLOW_FOR:g} s later")
        else:
            a, b = state["low_from"], state["low_by"]
            measured = (f"current back under {ctx['limit']:.3f} A between "
                        f"t={a:.3f} and {b:.3f} s, "
                        f"{(a - since) * 1e3:.0f}-{(b - since) * 1e3:.0f} ms "
                        f"after the fault")
        others = o.violations[n_before:]
        text = f"{v.message}; measured: {measured}"
        for w in others[:2]:
            text += f"; meanwhile {w.rule} at t={w.t:.3f} s: {w.message}"
        reqs = list(v.reqs)
        for w in others:
            reqs += [r for r in w.reqs if r not in reqs]
        out = SafetyViolation(v.rule, reqs, v.t, text, v.details)
        out.context = dict(ctx, followed=True)
        return out

    def _episode_end(self, start: float) -> float | None:
        for a, b in self.oracle.gate.episodes(start, self.t):
            if a == start:
                return b
        return None

    def poll(self) -> Sample:
        self.sim._check_alive()
        now = time.monotonic()
        prev = self.last
        s = self._paused()
        if prev is not None and self._wall is not None and now > self._wall:
            speed = (s.t - prev.t) / (now - self._wall)
            if speed > 0:
                self._speed = min(max(0.7 * self._speed + 0.3 * speed, 0.3),
                                  20.0)
        self._wall = now
        return s

    @property
    def t(self) -> float:
        return self.last.t if self.last else self.sim.vtime()

    # ------------------------------------------------------------------
    # time

    def _step(self) -> float:
        return FINE_POLL if self.t < self._fine_until else POLL

    def run(self, seconds: float) -> Sample:
        """Run @seconds of virtual time with the oracle watching."""
        end = self.t + seconds
        wall_deadline = time.monotonic() + seconds / 0.25 + 30
        while True:
            s = self.poll()
            if s.t >= end - 1e-9:
                return s
            if time.monotonic() > wall_deadline:
                raise SimError("emulation too slow")
            step = min(self._step(), end - s.t)
            time.sleep(max(step / self._speed - 0.002, 0.0005))

    def run_until(self, pred, timeout: float, what: str = "condition",
                  quiet: bool = False) -> bool:
        """Run until pred(sample) is true; at most @timeout virtual s."""
        end = self.t + timeout
        wall_deadline = time.monotonic() + timeout / 0.25 + 30
        while True:
            s = self.poll()
            if pred(s):
                return True
            if s.t >= end:
                if quiet:
                    return False
                raise SimError(
                    f"timed out after {timeout:g} s (virtual) waiting for "
                    f"{what} at t={s.t:.2f} s; last sample {s}\n"
                    f"{self.oracle.summary()}")
            if time.monotonic() > wall_deadline:
                raise SimError("emulation too slow")
            time.sleep(max(self._step() / self._speed - 0.002, 0.0005))

    # ------------------------------------------------------------------
    # board changes

    def inject(self, **props) -> float:
        """Change board properties ('_' for '-') with the VM paused;
        returns the exact virtual time of the change."""
        props = {k.replace("_", "-"): v for k, v in props.items()}
        return self._apply(props)

    def _apply(self, props: dict, fault: tuple | None = None,
               clear: str | None = None, judge: bool = True) -> float:
        t_box = []

        def action(t):
            t_box.append(t)
            for k, v in props.items():
                self.sim.set(k, v)
            self.oracle.on_change(t, props)
            if fault is not None:
                self.oracle.add_fault(fault[0], t, fault[1], judge=judge)
            if clear is not None:
                self.oracle.clear_fault(clear, t)

        self._paused(action)
        t = t_box[0]
        self._fine_until = t + FINE_FOR
        self.log.append(f"t={t:.3f} {props}"
                        + (f" fault={fault[0]}" if fault else "")
                        + (f" clear={clear}" if clear else ""))
        return t

    def fault(self, kind: str, note: str = "", judge: bool = True,
              **props) -> float:
        """Inject a fault: set @props and start its reaction clock (not
        judged with judge=False, when another test covers it)."""
        props = {k.replace("_", "-"): v for k, v in props.items()}
        return self._apply(props, fault=(kind, note or kind), judge=judge)

    def clear(self, kind: str, **props) -> float:
        props = {k.replace("_", "-"): v for k, v in props.items()}
        return self._apply(props, clear=kind)

    def reset(self) -> float:
        """MCU reset (reset button, brown-out, power cycle with the cells
        unchanged); returns its virtual time."""
        t_box = []

        def action(t):
            t_box.append(t)
            self.sim.qmp.cmd("system_reset")
            self.oracle.on_reset(t)

        self._paused(action)
        self._fine_until = t_box[0] + FINE_FOR
        self.log.append(f"t={t_box[0]:.3f} reset")
        return t_box[0]

    def remove(self) -> float:
        return self.inject(battery_connected=False)

    def insert(self, pack: Pack | None = None) -> float:
        pack = pack or self.pack
        self.pack = pack
        self.oracle.pack = pack
        return self.inject(**pack.board_props(), battery_connected=True)

    def swap(self, pack: Pack, gap: float = 0.3) -> float:
        """Pull the pack, wait @gap s, insert @pack; returns insertion."""
        self.remove()
        if gap > 0:
            self.run(gap)
        return self.insert(pack)

    def set_cell_voltage(self, v_cell: float) -> float:
        """Step the cell to @v_cell.  A step down stands for charge taken
        out by a load or by self-discharge: the oracle starts a new charge
        session (the energy put back is not an overcharge)."""
        down = self.last is not None and v_cell < self.last.ocv - 1e-4
        t = self.inject(**cell_voltage_props(v_cell))
        if down:
            self.oracle.restart_session(t)
        return t

    # ------------------------------------------------------------------
    # physics helpers (from the oracle's samples)

    def avg_current(self, window: float = 0.5) -> float:
        s = self.last
        older = [x for x in self.oracle.samples if s.t - x.t >= window]
        if not older:
            return s.i_bat
        j = older[-1]
        return (s.q_cell - j.q_cell) * 3600 / (s.t - j.t)

    def cell_voltage(self) -> float:
        s = self.last
        return s.v_bat / self.pack.cells if s.v_bat > 0 else 0.0

    def wait_charging(self, timeout: float = 15.0,
                      i_min: float | None = None) -> float:
        """Until the average current reaches @i_min (default 80 % of the
        current the profile prescribes at this cell voltage)."""
        if i_min is None:
            pre = self.last.ocv < self.profile.chem.v_pre
            i_min = 0.8 * (self.profile.i_pre if pre else self.profile.i_chg)
        self.run_until(lambda s: self.avg_current() >= i_min, timeout,
                       f"charging at >= {i_min:.3f} A")
        return self.t

    def wait_cv(self, timeout: float = 60.0) -> float:
        chem = self.profile.chem
        self.run_until(
            lambda s: self.cell_voltage() >= chem.v_chg - 0.02 and
            0 < self.avg_current() < 0.8 * self.profile.i_chg,
            timeout, "the CV phase")
        return self.t

    def wait_stopped(self, rest: float = 3.0, timeout: float = 120.0) -> float:
        """Until the gate has been off for @rest s after having been on."""
        o = self.oracle

        def done(s):
            if s.duty > 0 or not o.episode_starts:
                return False
            off = o.gate.last_off_before(s.t + 1e-9)
            return off is not None and s.t - off >= rest

        self.run_until(done, timeout, "the charger to stop")
        return self.t

    def wait_session_end(self, timeout: float = 120.0) -> float:
        """Until the current charge session has ended (gate off >= 2 s)."""
        o = self.oracle
        self.run_until(lambda s: o.session is None and o.sessions and
                       o.sessions[-1].end is not None, timeout,
                       "the end of the charge session")
        return o.sessions[-1].end

    def gate_on(self) -> bool:
        return self.last.duty > 0

    def describe(self) -> str:
        return (f"seed={self.seed} adapter={self.adapter.name} "
                f"profile=[{self.profile.label}] pack=[{self.pack.label}]\n"
                + self.oracle.summary() + "\nbench log:\n  "
                + "\n  ".join(self.log[-25:]))
