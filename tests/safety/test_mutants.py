"""Mutation check of the oracle: does the suite have teeth?

Each deliberately unsafe firmware in tests/safety/firmware is run through
the safety tests that should catch it, in a nested pytest (minic adapter,
registry off).  Every such test must FAIL with a SafetyViolation.  As a
control, the unmutated minicharger must PASS the same tests, so the failures
come from the mutation and not from the adapter or the scenario.
"""

import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from licharger.sim import ROOT

from .adapters import FW_DIR

S = "tests/safety/"
MUTANTS = {
    "gate_always_on": [
        S + "test_validation.py::test_gate_off_during_boot[no-pack]",
        S + "test_validation.py::test_no_battery_no_gate",
        S + "test_charge_cycle.py::test_full_cycle[1S]",
    ],
    "float_charge": [
        S + "test_charge_cycle.py::test_full_cycle[1S]",
        S + "test_charge_cycle.py::test_full_cycle[3S]",
        S + "test_charge_cycle.py::test_leaky_cell_charge_limit[3.6]",
    ],
    "no_precharge": [
        S + "test_charge_cycle.py::test_precharge[1S]",
        S + "test_charge_cycle.py::test_dead_pack_never_charged[1.5]",
        S + "test_charge_cycle.py::test_dead_cell_rebound_not_charged"
            "[rebound]",
    ],
    "no_fault_handling": [
        S + "test_single_fault.py::test_single_fault[cc-short]",
        S + "test_single_fault.py::test_single_fault[cc-removed]",
        S + "test_single_fault.py::test_single_fault[cc-overvoltage]",
        S + "test_single_fault.py::test_single_fault[cc-path_open]",
    ],
}
CONTROL = sorted({t for tests in MUTANTS.values() for t in tests})


def run_nested(tmp_path, firmware: str, nodeid: str) -> tuple[str, str]:
    """Run one safety test against @firmware; returns (outcome, message)."""
    junit = tmp_path / "junit.xml"
    cmd = [sys.executable, "-m", "pytest", nodeid, "-q", "-p", "no:xdist",
           "-p", "no:cacheprovider", "--fw", str(FW_DIR / f"{firmware}.c"),
           "--fw-adapter", "minic", "--no-known-failures",
           "--safety-report", str(tmp_path / "report.md"),
           f"--junitxml={junit}"]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          timeout=900)
    if not junit.exists():
        return "error", proc.stdout[-2000:] + proc.stderr[-2000:]
    cases = ET.parse(junit).getroot().iter("testcase")
    case = next(cases, None)
    if case is None:
        return "error", "no test ran:\n" + proc.stdout[-2000:]
    for tag in ("failure", "error", "skipped"):
        el = case.find(tag)
        if el is not None:
            return tag, (el.get("message") or "") + "\n" + (el.text or "")
    return "passed", ""


def _mutant_params():
    for mutant, tests in MUTANTS.items():
        for t in tests:
            yield pytest.param(mutant, t, id=f"{mutant}-{t.split('::')[1]}")


@pytest.mark.req("META-001")
@pytest.mark.parametrize("mutant,nodeid", _mutant_params())
def test_unsafe_firmware_is_caught(tmp_path, mutant, nodeid):
    outcome, message = run_nested(tmp_path, mutant, nodeid)
    assert outcome == "failure" and "SafetyViolation" in message, \
        f"{mutant} not caught by {nodeid}: {outcome}\n{message[-3000:]}"


@pytest.mark.req("META-001")
@pytest.mark.parametrize("nodeid", CONTROL,
                         ids=[t.split("::")[1] for t in CONTROL])
def test_control_firmware_passes(tmp_path, nodeid):
    outcome, message = run_nested(tmp_path, "minicharger", nodeid)
    assert outcome == "passed", \
        f"minicharger (control) {outcome} {nodeid}:\n{message[-3000:]}"
