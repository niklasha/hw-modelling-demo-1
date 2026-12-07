"""Translation validation of the vcharge image by replay.

The Verus proofs cover the Rust source of the kernel.  The charger runs
the machine code rustc and LLVM's AVR backend made of it, and that backend
has already miscompiled kstep once (tools/avr_codegen_check.py).  So every
scenario here runs the real image in QEMU with the kcapture plugin
(tools/qemu-plugins/kcapture.c), which records the bytes going into and
out of `kconvert` and `kstep` on every control cycle.  The host build of
the same functions then replays each call from the same inputs
(rust/vcharge-core/src/replay.rs) and must produce the same bytes: the
converted measurement, the duty, and the whole kernel state after the step.

What this shows: on these trajectories, the AVR code computed exactly
what the verified source computes.  It is testing, not proof: a
miscompilation on a path no scenario reaches would not be seen.  The
scenarios are chosen to reach every phase and every fault path the board
model can produce.

Needs gcc and the glib headers to build the plugin, and cargo for the
host replay.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_battery import BAT0, pack
from test_vcharge import set_temp, status, vcharge  # noqa: F401  (fixture)
from vcharge import FIRMWARE, Profile

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SRC = ROOT / "tools" / "qemu-plugins" / "kcapture.c"
PLUGIN = ROOT / "build" / "kcapture.so"
CORE = ROOT / "rust" / "vcharge-core"
# The QEMU source tree, for the plugin header (a git worktree of this
# repository has no third_party/: point it at the main checkout's)
QEMU_SRC = Path(os.environ.get("LICHARGER_QEMU_SRC", ROOT / "third_party" / "qemu"))


def _cargo() -> str | None:
    return shutil.which("cargo") or next(
        (str(p) for p in [Path.home() / ".cargo" / "bin" / "cargo"] if p.exists()), None)


@pytest.fixture(scope="session")
def plugin() -> Path:
    if PLUGIN.exists() and PLUGIN.stat().st_mtime >= PLUGIN_SRC.stat().st_mtime:
        return PLUGIN
    cc, pc = shutil.which("gcc"), shutil.which("pkg-config")
    if not (cc and pc):
        pytest.skip("gcc or pkg-config missing: cannot build the capture plugin")
    glib = subprocess.run([pc, "--cflags", "glib-2.0"], capture_output=True, text=True)
    if glib.returncode:
        pytest.skip("glib headers missing: cannot build the capture plugin")
    PLUGIN.parent.mkdir(exist_ok=True)
    subprocess.run([cc, "-shared", "-fPIC", "-O2", *glib.stdout.split(),
                    "-I", str(QEMU_SRC / "include" / "plugins"),
                    str(PLUGIN_SRC), "-o", str(PLUGIN)], check=True)
    return PLUGIN


@pytest.fixture(scope="session")
def addresses() -> str:
    """kconvert and kstep entries, and the instructions after their calls"""
    if not FIRMWARE.exists() or not shutil.which("avr-objdump"):
        pytest.skip("vcharge image or avr-objdump missing")
    dis = subprocess.run(["avr-objdump", "-d", str(FIRMWARE)], capture_output=True,
                         text=True, check=True).stdout

    def entry(sym: str) -> int:
        found = re.findall(rf"^([0-9a-f]+) <_RNv\w*7vcharge{sym}>:$", dis, re.M)
        assert len(found) == 1, (sym, found)
        return int(found[0], 16)

    def after_call(sym: str) -> int:
        calls = re.findall(rf"^\s*([0-9a-f]+):\t(?:[0-9a-f]{{2}} ){{4}}\s*\tcall\t"
                           rf"0x[0-9a-f]+\t; 0x[0-9a-f]+ <_RNv\w*7vcharge{sym}>$", dis, re.M)
        assert len(calls) == 1, f"{sym}: one call site expected, found {calls}"
        return int(calls[0], 16) + 4

    a = {"conv": entry("8kconvert"), "conv_ret": after_call("8kconvert"),
         "step": entry("5kstep"), "step_ret": after_call("5kstep")}
    return ",".join(f"{k}={v:x}" for k, v in a.items())


@pytest.fixture
def captured(vcharge, plugin, addresses, tmp_path):  # noqa: F811
    """Like `vcharge`, with every kconvert and kstep call recorded"""
    caps = tmp_path / "caps"
    caps.mkdir()

    def start(profile: Profile | None = Profile(), *, extra_args=(), **kw):
        out = caps / f"run{len(list(caps.iterdir()))}.cap"
        return vcharge(profile, extra_args=[*extra_args, "-plugin",
                                            f"{plugin},out={out},{addresses}"], **kw)
    start.caps = caps
    return start


def replay(caps: Path) -> str:
    cargo = _cargo()
    if not cargo:
        pytest.skip("cargo missing: cannot run the host replay")
    r = subprocess.run([cargo, "test", "--release", "--quiet", "--lib", "replay::",
                        "--", "--nocapture"],
                       cwd=CORE, capture_output=True, text=True,
                       env={**os.environ, "VCHARGE_CAPTURE": str(caps)})
    summary = "\n".join(l for l in r.stdout.splitlines() if l.startswith(("replay:", "  ")))
    assert r.returncode == 0, summary or r.stdout[-3000:] + r.stderr[-3000:]
    return summary


def steps(summary: str) -> dict:
    m = re.search(r"(\d+) steps \((\d+) with stop, (\d+) with start, (\d+) with a fault "
                  r"latched\), (\d+) conversions, (\d+) mismatches", summary)
    keys = ("steps", "stops", "starts", "faulted", "conversions", "mismatches")
    return dict(zip(keys, map(int, m.groups())))


# ----------------------------------------------------------------------
# scenarios: each drives the image through some phases, checks that it
# got there, and replays every cycle


def scn_full_cycle(start):
    """validation, CC, CV, termination, full; status and stream output"""
    sim = start(board={"battery-capacity": 0.02, "battery-soc": 0.3})
    sim.command("stream 1", r"^ok stream$")
    sim.run_until(lambda: sim.seen(r"st=full"), 200, poll=0.5, what="full")
    sim.run_for(2)
    assert status(sim)["state"] == "full"


def scn_lfp_cycle(start):
    sim = start(Profile.for_chemistry("lfp"),
                extra_args=pack(chemistry="lfp", capacity=0.02, soc=0.3))
    sim.command("stream 1", r"^ok stream$")
    sim.run_until(lambda: sim.seen(r"st=full"), 200, poll=0.5, what="LFP full")


def scn_four_cells(start):
    sim = start(Profile(cells=4), board={"battery-cells": 4, "battery-soc": 0.4})
    sim.run_for(4)
    assert status(sim)["state"] == "charging"


def scn_near_full(start):
    """4.12 V: the cell the miscompiled image latched over-voltage on"""
    sim = start(board={"battery-ocv": 4.12})
    sim.run_for(3)
    st = status(sim)
    assert st["fault"] == "none" and st["state"] == "charging", st


def scn_precharge(start):
    sim = start(board={"battery-ocv": 2.6})
    sim.run_for(4)
    assert status(sim)["pre_s"] >= 1


def scn_dead_pack(start):
    sim = start(board={"battery-ocv": 1.8})
    sim.expect(r"^fault damaged-pack$", 4)
    sim.run_for(1)


def scn_wrong_pack(start):
    sim = start(Profile(cells=1), board={"battery-cells": 2, "battery-soc": 0.5})
    sim.expect(r"^fault over-voltage$", 3)
    sim.run_for(1)


def scn_stop_start_set(start):
    """user commands, and a configuration change mid-charge"""
    sim = start(board={"battery-soc": 0.4})
    sim.run_for(2.5)
    sim.command("stop", r"^ok stop$")
    sim.run_for(1.5)
    sim.command("start", r"^ok start$")
    sim.run_for(1.5)
    sim.command("set i_chg 500", r"^ok i_chg=500$")
    sim.run_for(2.5)
    st = status(sim)
    assert st["state"] == "charging" and st["i_ma"] <= 550, st


def scn_removal(start):
    sim = start(board={"battery-soc": 0.4})
    sim.run_for(2.5)
    sim.inject(battery="")
    sim.run_for(1.5)
    assert status(sim)["state"] == "no-battery"
    sim.inject(battery=BAT0)
    sim.run_for(2.5)
    assert status(sim)["state"] == "charging"


def scn_temperature(start):
    """cold hold-off, JEITA warm region, over-temperature latch"""
    sim = start(board={"battery-soc": 0.5}, temp=-5.0)
    sim.run_for(2)
    assert status(sim)["state"] != "charging"
    set_temp(sim, 5.0)          # below t_cool: half current
    sim.run_for(2.5)
    set_temp(sim, 44.0)
    sim.run_for(1.5)
    set_temp(sim, 60.0)
    sim.expect(r"^fault over-temperature$", 3)
    sim.run_for(1)


def scn_power_loss(start):
    """a reset mid-session: the kernel resumes the saved session (FLT-010)"""
    sim = start(board={"battery-soc": 0.4})
    sim.run_for(3)
    assert status(sim)["state"] == "charging"
    sim.reset()
    sim.expect(r"^reset=\d+ config=ok", 2)
    sim.run_for(3)
    st = status(sim)
    assert st["state"] == "charging" and st["session_s"] >= 60, st


def scn_ntc_open(start):
    sim = start(board={"battery-soc": 0.5})
    sim.run_for(2)
    sim.inject(pot0=1.0)
    sim.expect(r"^fault temperature-sensor$", 3)
    sim.run_for(1)


SCENARIOS = {k[4:]: v for k, v in globals().items() if k.startswith("scn_")}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_avr_matches_host(captured, name):
    SCENARIOS[name](captured)
    summary = replay(captured.caps)
    print(summary)
    n = steps(summary)
    assert n["steps"] >= 100 and n["conversions"] >= 100, summary
    assert n["mismatches"] == 0, summary


def test_replay_detects_a_changed_step(captured, tmp_path):
    """The check itself: one bit changed in one recorded kernel state, as a
    miscompiled store would change it, fails the replay and names the
    field.  (On the image miscompiled by R0-SREG the replay failed from the
    first step, on ov_ms, term_ms and window_ms.)"""
    scn_near_full(captured)
    cap = next(captured.caps.iterdir())
    lines = cap.read_text().splitlines(keepends=True)
    k = next(i for i, line in enumerate(lines) if line.startswith("K ") and i > 100)
    w = lines[k].split()
    after = bytearray.fromhex(w[-1])
    after[2] ^= 0x01            # window_ms, low byte
    w[-1] = after.hex()
    lines[k] = " ".join(w) + "\n"
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "run.cap").write_text("".join(lines))
    with pytest.raises(AssertionError, match=r"run\.cap:\d+ step: window_ms: avr"):
        replay(bad)
