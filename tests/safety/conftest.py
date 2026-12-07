"""pytest plumbing for the safety suite.

* options: --fw, --fw-adapter, --no-known-failures, --safety-report,
  --safety-seed, --all-violations (also as environment variables SAFETY_FW,
  SAFETY_FW_ADAPTER, SAFETY_NO_KNOWN_FAILURES=1, SAFETY_REPORT, SAFETY_SEED,
  SAFETY_ALL_VIOLATIONS=1);
* the ``req`` marker (requirement IDs, checked against requirements.py);
* the known-failure registry (strict xfails for the selected adapter);
* the ``bench`` fixture (simulation + oracle for the selected firmware);
* the traceability report (build/safety-report.md by default).

The tests also use the ``charger`` fixture of tests/conftest.py, so every
simulation is checked for watchdog resets and accesses to unmodelled
hardware.
"""

from __future__ import annotations

import os
import random
import uuid
import zlib
from pathlib import Path

import pytest

from licharger.sim import ROOT, SimError

from . import requirements as R
from .adapters import Unsupported, get_adapter
from .bench import Bench
from .known_failures import lookup
from .oracle import Oracle, SafetyViolation
from .profile import Pack, PackProfile, pack_for
from .report import Recorder, first_line, outcome_of

SAFETY_DIR = Path(__file__).resolve().parent
_CONFIG: list = []          # the pytest config, for hooks without it


def pytest_addoption(parser):
    g = parser.getgroup("safety", "firmware safety suite (tests/safety)")
    g.addoption("--fw", help="firmware under test (ELF, or C source for "
                "the minic adapter); default: the reference li-charger")
    g.addoption("--fw-adapter", help="firmware adapter: licharger "
                "(default) or minic")
    g.addoption("--no-known-failures", action="store_true", default=None,
                help="do not turn registered known failures into xfails")
    g.addoption("--safety-report", help="where to write the traceability "
                "report (default build/safety-report.md)")
    g.addoption("--safety-seed", type=int, help="seed for the randomised "
                "scenarios (default: derived from each test id)")
    g.addoption("--all-violations", action="store_true", default=None,
                help="do not stop a test at its first violation: run the "
                "scenario to the end and report every rule broken")


def _opt(config, name: str, env: str, default=None):
    val = config.getoption(name, default=None)
    if val is None:
        val = os.environ.get(env, default)
    return val


def _adapter_from(config):
    return get_adapter(_opt(config, "--fw-adapter", "SAFETY_FW_ADAPTER"),
                       _opt(config, "--fw", "SAFETY_FW"))


def _flag(config, name: str, env: str) -> bool:
    val = _opt(config, name, env)
    return val is True or val in ("1", "true", "yes")


def _registry_on(config) -> bool:
    return not _flag(config, "--no-known-failures",
                     "SAFETY_NO_KNOWN_FAILURES")


def _is_controller(config) -> bool:
    return not hasattr(config, "workerinput") and \
        getattr(config.option, "dist", "no") not in (None, "no")


def _recorder(config) -> Recorder:
    path = Path(_opt(config, "--safety-report", "SAFETY_REPORT",
                     ROOT / "build" / "safety-report.md"))
    if hasattr(config, "workerinput"):
        run = config.workerinput["testrunuid"]
        proc = config.workerinput["workerid"]
    else:
        run = getattr(config.option, "testrunuid", None) or \
            f"pid{os.getpid()}"
        proc = "main"
    return Recorder(path, run, proc)


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "req(*ids): safety requirements a test verifies")
    if not hasattr(config, "workerinput"):
        if _is_controller(config) and \
                getattr(config.option, "testrunuid", "x") is None:
            config.option.testrunuid = uuid.uuid4().hex
        config._safety_recorder = _recorder(config)
        config._safety_recorder.cleanup_old()
    else:
        config._safety_recorder = _recorder(config)
    config._safety_adapter = _adapter_from(config)
    _CONFIG[:] = [config]


def _in_suite(item) -> bool:
    return SAFETY_DIR in Path(str(item.path)).resolve().parents


def pytest_collection_modifyitems(config, items):
    adapter = config._safety_adapter
    registry = _registry_on(config)
    for item in items:
        if not _in_suite(item):
            continue
        reqs = [r for m in item.iter_markers("req") for r in m.args]
        unknown = [r for r in reqs if r not in R.REQUIREMENTS]
        if unknown:
            raise pytest.UsageError(f"{item.nodeid}: unknown requirement "
                                    f"IDs {unknown}")
        item.user_properties.append(("reqs", reqs))
        hit = lookup(adapter.name, item.name) if registry else None
        if hit:
            did, d, strict = hit
            item.add_marker(pytest.mark.xfail(
                strict=strict,
                raises=SimError if d.kind == "refusal" else SafetyViolation,
                reason=f"{did} ({d.status}): {d.title}"))
            item.user_properties.append(("defect", did))
            item.user_properties.append(("strict", strict))


# ----------------------------------------------------------------------
# fixtures

@pytest.fixture(scope="session")
def fw_adapter(pytestconfig):
    return pytestconfig._safety_adapter


@pytest.fixture
def seed(request) -> int:
    fixed = _opt(request.config, "--safety-seed", "SAFETY_SEED")
    if fixed is not None:
        return int(fixed)
    return zlib.crc32(request.node.nodeid.encode())


@pytest.fixture
def bench(charger, fw_adapter, seed, pytestconfig):
    """Factory: bench(profile, pack, ...) -> running Bench.

    By default the pack is inserted 0.3 s after power-up (at_boot=False),
    so that boot behaviour does not reach the cells unless a test wants it
    (at_boot=True).  ``launch`` overrides the adapter's configuration."""
    benches: list[Bench] = []

    def make(profile: PackProfile | None = None, pack: Pack | None = None,
             *, at_boot: bool = False, insert_at: float | None = 0.3,
             launch=None, config_valid: bool = True,
             strict_boot: bool = False, board: dict | None = None,
             **oracle_kw) -> Bench:
        profile = profile or PackProfile()
        pack = pack or pack_for(profile)
        if launch is None:
            try:
                launch = fw_adapter.launch(profile)
            except Unsupported as e:
                pytest.skip(f"adapter {fw_adapter.name}: {e}")
        board_cfg = {**pack.board_props(), "battery-connected": at_boot,
                     **(board or {})}
        sim = charger(firmware=launch.firmware, eeprom=launch.eeprom,
                      board=board_cfg, extra_args=launch.extra_args)
        oracle_kw.setdefault("fail_fast", not _flag(
            pytestconfig, "--all-violations", "SAFETY_ALL_VIOLATIONS"))
        oracle = Oracle(profile, pack, connected=at_boot,
                        config_valid=config_valid,
                        boot_pulse_waiver=0.0 if strict_boot
                        else fw_adapter.boot_pulse_waiver, **oracle_kw)
        b = Bench(sim, oracle, adapter=fw_adapter, profile=profile,
                  pack=pack, rng=random.Random(seed + len(benches)),
                  seed=seed)
        benches.append(b)
        b.poll()
        if not at_boot and insert_at is not None:
            b.run(insert_at)
            b.insert(pack)
        return b

    make.benches = benches
    return make


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """With --all-violations the oracle records instead of raising; the
    test then fails at its end with every rule that was broken."""
    result = yield
    factory = getattr(item, "funcargs", {}).get("bench")
    found = [v for b in getattr(factory, "benches", [])
             for v in b.oracle.violations]
    if found and not any(b.oracle.fail_fast for b in factory.benches):
        first: dict = {}
        for v in found:
            first.setdefault(v.rule, v)
        reqs = []
        for v in first.values():
            reqs += [r for r in v.reqs if r not in reqs]
        lines = [f"{v.rule} at t={v.t:.3f} s: {v.message}"
                 + (f" ({', '.join(f'{k}={x}' for k, x in v.details.items())})"
                    if v.details else "")
                 for v in first.values()]
        v0 = found[0]
        raise SafetyViolation(
            v0.rule, reqs, v0.t,
            f"{len(found)} violation(s) of {len(first)} rule(s): "
            + " | ".join(lines))
    return result


# ----------------------------------------------------------------------
# reporting

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    factory = item.funcargs.get("bench") if hasattr(item, "funcargs") \
        else None
    if rep.when == "call" and rep.failed and factory is not None:
        for b in getattr(factory, "benches", []):
            rep.sections.append(("safety bench", b.describe()))


def pytest_runtest_logreport(report):
    if not _CONFIG or _is_controller(_CONFIG[0]):
        return
    config = _CONFIG[0]
    if "/safety/" not in "/" + report.nodeid.split("::")[0]:
        return
    outcome = outcome_of(report)
    if outcome is None:
        return
    props = dict(report.user_properties)
    message = first_line(report)
    if outcome == "xpassed" and not props.get("strict", True):
        # a borderline defect that did not show this time: a pass
        outcome = "passed"
        message = "XPASS (not strict): " + message
    config._safety_recorder.record({
        "nodeid": report.nodeid, "outcome": outcome,
        "reqs": props.get("reqs", []), "defect": props.get("defect"),
        "duration": round(report.duration, 2),
        "message": message[:900]})


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    adapter = config._safety_adapter
    config._safety_recorder.write({
        "firmware": adapter.fw, "adapter": adapter.name,
        "registry": _registry_on(config)})


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    rec = getattr(config, "_safety_recorder", None)
    if rec is not None and rec.report_path.exists() and \
            not hasattr(config, "workerinput"):
        terminalreporter.write_line(
            f"safety traceability report: {rec.report_path}")
