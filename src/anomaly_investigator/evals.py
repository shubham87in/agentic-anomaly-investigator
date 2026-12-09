"""Golden-case evaluation. Its accuracy feeds the publish gate in the supervisor."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import yaml

from .memory import CaseMemory
from .models import AnomalyRequest, InvestigationResult
from .supervisor import Investigator


def score(result: InvestigationResult, expect: dict) -> tuple[bool, str]:
    if result.status.value != expect["status"]:
        return False, f"status {result.status.value} != {expect['status']} ({result.reason or ''})"
    if "root_cause" in expect:
        got = result.finding.root_cause if result.finding else {}
        want = {k: str(v) for k, v in expect["root_cause"].items()}
        if got != want:
            return False, f"root cause {got} != {want}"
    return True, "ok"


def run_evals(investigator: Investigator, cases_path: Path, out_dir: Path) -> dict:
    cases = yaml.safe_load(cases_path.read_text())
    # Evals must not depend on (or pollute) production memory, and must not be gated by themselves.
    investigator.memory = CaseMemory()
    investigator.s = replace(investigator.s, eval_gate=None)
    rows = []
    for case in cases:
        result = investigator.run(AnomalyRequest(**case["request"]))
        passed, note = score(result, case["expect"])
        rows.append(
            {
                "id": case["id"],
                "passed": passed,
                "note": note,
                "status": result.status.value,
                "steps": len(result.trace),
            }
        )
    accuracy = sum(r["passed"] for r in rows) / len(rows)
    report = {
        "accuracy": round(accuracy, 3),
        "cases": len(rows),
        "llm": getattr(investigator.llm, "name", "unknown"),
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "results": rows,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(json.dumps(report, indent=2))
    lines = [
        "# Eval report",
        "",
        f"- LLM: `{report['llm']}`",
        f"- Cases: {report['cases']}",
        f"- Accuracy: **{accuracy:.0%}**",
        "",
        "| Case | Result | Status | Steps | Note |",
        "|---|---|---|---|---|",
    ]
    lines += [
        f"| {r['id']} | {'✅' if r['passed'] else '❌'} | {r['status']} | {r['steps']} | {r['note']} |" for r in rows
    ]
    (out_dir / "REPORT.md").write_text("\n".join(lines) + "\n")
    return report
