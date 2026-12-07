"""Traceability report: requirement -> tests -> outcome.

Every process that runs safety tests appends one JSON record per test to
``<report>-results/<run>/<process>.jsonl``.  At the end of each process the
records of the run are merged into the Markdown report (written atomically),
so the last process to finish (the xdist controller, when it has loaded the
safety conftest) leaves the complete report.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections import defaultdict
from pathlib import Path

from . import requirements as R
from .known_failures import DEFECTS

OUTCOME_ORDER = ("failed", "error", "xpassed", "xfailed", "passed",
                 "skipped")


def outcome_of(report) -> str | None:
    """Final outcome contribution of one TestReport phase."""
    wasxfail = hasattr(report, "wasxfail")
    if report.when == "call":
        if report.passed:
            return "xpassed" if wasxfail else "passed"
        if report.skipped:
            return "xfailed" if wasxfail else "skipped"
        if report.failed:
            if "XPASS(strict)" in str(report.longrepr or ""):
                return "xpassed"
            return "failed"
    if report.when == "setup":
        if report.skipped:
            return "xfailed" if wasxfail else "skipped"
        if report.failed:
            return "error"
    if report.when == "teardown" and report.failed:
        return "error"
    return None


def first_line(report) -> str:
    """The violation (or skip reason); for an xfail the registered defect
    followed by the violation actually seen."""
    if hasattr(report, "wasxfail") and report.wasxfail:
        seen = _violation_line(report)
        return str(report.wasxfail) + (f" -- {seen}" if seen else "")
    return _violation_line(report)


def _violation_line(report) -> str:
    rep = report.longrepr
    if rep is None:
        return ""
    if isinstance(rep, tuple):          # skip: (path, line, reason)
        return str(rep[2]).removeprefix("Skipped: ")
    text = str(getattr(rep, "reprcrash", None) and rep.reprcrash.message
               or rep)
    for line in text.splitlines():
        if "SafetyViolation" in line:
            return line.strip().removeprefix(
                "safety.oracle.SafetyViolation: ")
    return text.strip().splitlines()[0] if text.strip() else ""


class Recorder:
    def __init__(self, report_path: Path, run_id: str, process: str):
        self.report_path = Path(report_path)
        self.results = self.report_path.parent / \
            (self.report_path.stem + "-results")
        self.run_dir = self.results / run_id
        self.file = self.run_dir / f"{process}.jsonl"

    def cleanup_old(self, max_age_s: float = 6 * 3600):
        if not self.results.exists():
            return
        now = time.time()
        for d in self.results.iterdir():
            if d != self.run_dir and now - d.stat().st_mtime > max_age_s:
                shutil.rmtree(d, ignore_errors=True)

    def record(self, rec: dict):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        with open(self.file, "a") as f:
            f.write(json.dumps(rec) + "\n")

    def load(self) -> dict[str, dict]:
        tests: dict[str, dict] = {}
        if not self.run_dir.exists():
            return tests
        for path in sorted(self.run_dir.glob("*.jsonl")):
            for line in path.read_text().splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cur = tests.get(rec["nodeid"])
                if cur is None:
                    tests[rec["nodeid"]] = rec
                    continue
                # keep the most severe outcome, accumulate duration
                cur["duration"] = cur.get("duration", 0) + \
                    rec.get("duration", 0)
                if OUTCOME_ORDER.index(rec["outcome"]) < \
                        OUTCOME_ORDER.index(cur["outcome"]):
                    cur["outcome"] = rec["outcome"]
                    cur["message"] = rec.get("message", "")
        return tests

    def write(self, meta: dict):
        tests = self.load()
        if not tests:
            return
        text = render(tests, meta)
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.report_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(text)
        tmp.replace(self.report_path)


def _verdict(counts: dict) -> str:
    if counts["failed"] or counts["error"]:
        return "**VIOLATED**"
    if counts["xpassed"]:
        return "XPASS (registry stale)"
    if counts["xfailed"]:
        return "violated (known defect)"
    if counts["passed"]:
        return "verified"
    return "not tested"


def _defect_key(did: str):
    prefix, _, num = did.partition("-")
    return (prefix, int(num) if num.isdigit() else 0, did)


def render(tests: dict[str, dict], meta: dict) -> str:
    by_req: dict[str, list[dict]] = defaultdict(list)
    for rec in tests.values():
        for req in rec.get("reqs") or ["(none)"]:
            by_req[req].append(rec)
    totals = defaultdict(int)
    for rec in tests.values():
        totals[rec["outcome"]] += 1

    out = ["# Safety integration report", ""]
    out.append(f"- Firmware: `{meta.get('firmware')}`")
    out.append(f"- Adapter: `{meta.get('adapter')}`; known-failure registry "
               f"{'applied' if meta.get('registry') else 'NOT applied'}")
    out.append(f"- Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    out.append("- Tests: " + ", ".join(f"{totals[k]} {k}"
                                        for k in OUTCOME_ORDER if totals[k]))
    out.append("")
    out.append("Verdicts: *verified* = all tests passed; *violated (known "
               "defect)* = a registered defect makes a test fail (strict "
               "xfail); **VIOLATED** = an unexpected failure; *not tested* "
               "= only skipped tests.")
    out.append("")
    out.append("## Requirements")
    out.append("")
    out.append("| Requirement | Title | Tests | pass | fail | known defect | "
               "xpass | skip | Verdict |")
    out.append("|---|---|---:|---:|---:|---:|---:|---:|---|")
    for req in list(R.REQUIREMENTS) + sorted(set(by_req) -
                                             set(R.REQUIREMENTS)):
        recs = by_req.get(req, [])
        c = defaultdict(int)
        for r in recs:
            c[r["outcome"]] += 1
        title = R.REQUIREMENTS.get(req, "")
        out.append(f"| {req} | {title} | {len(recs)} | {c['passed']} | "
                   f"{c['failed'] + c['error']} | {c['xfailed']} | "
                   f"{c['xpassed']} | {c['skipped']} | {_verdict(c)} |")
    out.append("")

    defects = defaultdict(list)
    for rec in tests.values():
        for did in (rec.get("defect") or "").split(" + "):
            if did:
                defects[did].append(rec)
    if defects:
        out.append("## Known defects")
        out.append("")
        out.append("Registered in tests/safety/known_failures.py; their tests "
                   "are expected to fail with a SafetyViolation (strict "
                   "xfail unless noted).  *board*: a hazard no firmware on "
                   "this board can prevent.")
        out.append("")
        out.append("| Defect | Status | Kind | Title | Requirements | Tests "
                   "(xfailed / total) |")
        out.append("|---|---|---|---|---|---|")
        for did in sorted(defects, key=_defect_key):
            d = DEFECTS.get(did)
            recs = defects[did]
            reqs = sorted({r for rec in recs for r in rec.get("reqs", [])})
            nx = sum(r["outcome"] == "xfailed" for r in recs)
            out.append(f"| {did} | {d.status if d else '?'} | "
                       f"{d.kind if d else '?'} | {d.title if d else ''} | "
                       f"{', '.join(reqs)} | {nx} / {len(recs)} |")
        out.append("")
        for did in sorted(defects, key=_defect_key):
            d = DEFECTS.get(did)
            if d:
                out.append(f"- **{did}** ({d.status}, {d.kind}): {d.title}. "
                           f"{d.detail}")
        out.append("")

    failing = [r for r in tests.values()
               if r["outcome"] in ("failed", "error", "xpassed")]
    if failing:
        out.append("## Unexpected results")
        out.append("")
        for r in sorted(failing, key=lambda r: r["nodeid"]):
            out.append(f"- `{r['nodeid']}` **{r['outcome']}**: "
                       f"{r.get('message', '')[:800]}")
        out.append("")

    out.append("## Tests")
    out.append("")
    out.append("| Test | Requirements | Outcome | Wall s | Note |")
    out.append("|---|---|---|---:|---|")
    for nodeid in sorted(tests):
        r = tests[nodeid]
        note = (r.get("message") or "").replace("|", "\\|")
        note = note.replace("\n", " ")[:600]
        name = nodeid.split("::", 1)[-1]
        out.append(f"| `{name}` | {' '.join(r.get('reqs', []))} | "
                   f"{r['outcome']} | {r.get('duration', 0):.1f} | {note} |")
    out.append("")
    return "\n".join(out)
