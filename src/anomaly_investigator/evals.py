"""Golden-case evaluation and the regression gate.

- ``run_evals`` scores an investigator on ``evals/golden_cases.yaml`` and writes a JSON + Markdown
  report. Its accuracy also feeds the publish gate in the supervisor (``evals/latest.json``).
- ``compare_to_baseline`` checks a fresh report against the committed baseline for the same model
  (``evals/baselines/<model-slug>.json``) and lists every metric that dropped.
- ``baseline_from_report`` turns a report into a baseline (``investigate eval --update-baseline``).
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .judge import Judge, judge_result, summarize_judgements
from .memory import CaseMemory
from .models import AnomalyRequest, InvestigationResult
from .supervisor import Investigator

# Metrics stored in a baseline and gated in CI. ``by_tag`` is gated per tag as well.
GATED_METRICS = ("accuracy", "status_accuracy", "root_cause_accuracy")
# Allowed drop per metric before the gate fails. The mock LLM is deterministic, so any drop is a
# regression; real models are sampled, so their baselines get a little room by default.
DEFAULT_TOLERANCE = {"mock": 0.0}
REAL_MODEL_TOLERANCE = 0.05


def load_cases(cases_path: Path) -> list[dict[str, Any]]:
    cases = yaml.safe_load(cases_path.read_text())
    ids = [c["id"] for c in cases]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"Duplicate golden case ids: {sorted(dupes)}")
    return cases


def model_slug(llm_name: str) -> str:
    """``anthropic:claude-sonnet-5-5`` -> ``anthropic-claude-sonnet-5-5``; ``mock`` -> ``mock``."""
    return re.sub(r"[^a-z0-9]+", "-", llm_name.lower()).strip("-") or "unknown"


def report_name(llm_name: str) -> str:
    if llm_name == "mock":
        return "REPORT.md"
    if llm_name.startswith("anthropic"):
        return "REPORT_claude.md"
    return f"REPORT_{model_slug(llm_name)}.md"


def baseline_path(baseline_dir: Path, llm_name: str) -> Path:
    return baseline_dir / f"{model_slug(llm_name)}.json"


def score(result: InvestigationResult, expect: dict) -> tuple[bool, str]:
    if result.status.value != expect["status"]:
        return False, f"status {result.status.value} != {expect['status']} ({result.reason or ''})"
    if "root_cause" in expect:
        got = result.finding.root_cause if result.finding else {}
        want = {k: str(v) for k, v in expect["root_cause"].items()}
        if got != want:
            return False, f"root cause {got} != {want}"
    return True, "ok"


def _ratio(passed: list[bool]) -> float | None:
    return round(sum(passed) / len(passed), 3) if passed else None


def _row(
    case: dict[str, Any],
    result: InvestigationResult | None,
    error: str | None,
    judge: Judge | None = None,
) -> dict[str, Any]:
    expect = case["expect"]
    if result is None:
        passed, note, status, steps, cause = False, f"error: {error}", "error", 0, None
    else:
        passed, note = score(result, expect)
        status, steps = result.status.value, len(result.trace)
        cause = result.finding.root_cause if result.finding else None
    want_cause = {k: str(v) for k, v in expect["root_cause"].items()} if "root_cause" in expect else None
    return {
        "id": case["id"],
        "tags": list(case.get("tags", [])),
        "passed": passed,
        "note": note,
        "expected_status": expect["status"],
        "status": status,
        "status_ok": status == expect["status"],
        "root_cause_ok": None if want_cause is None else cause == want_cause,
        "steps": steps,
        # The user-facing summary (None when the run produced none) and, when a judge ran, its
        # verdict on it. Informational: neither feeds the gated metrics.
        "summary": result.summary if result else None,
        "judge": judge_result(judge, result) if judge and result else None,
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate metrics over scored rows (also used by other runners over the same golden set)."""
    tags = sorted({t for r in rows for t in r["tags"]})
    return {
        "cases": len(rows),
        "passed": sum(r["passed"] for r in rows),
        "accuracy": _ratio([r["passed"] for r in rows]) or 0.0,
        "status_accuracy": _ratio([r["status_ok"] for r in rows]) or 0.0,
        "root_cause_cases": sum(r["root_cause_ok"] is not None for r in rows),
        "root_cause_accuracy": _ratio([r["root_cause_ok"] for r in rows if r["root_cause_ok"] is not None]),
        "by_tag": {t: _ratio([r["passed"] for r in rows if t in r["tags"]]) for t in tags},
    }


def score_cases(
    investigator: Investigator, cases: list[dict[str, Any]], judge: Judge | None = None
) -> list[dict[str, Any]]:
    """Run and score every case; writes nothing (``run_evals`` and the model comparison share it)."""
    # Evals must not depend on (or pollute) production memory, and must not be gated by themselves.
    investigator.memory = CaseMemory()
    investigator.s = replace(investigator.s, eval_gate=None)
    rows = []
    for case in cases:
        try:
            result: InvestigationResult | None = investigator.run(AnomalyRequest(**case["request"]))
            error = None
        # A provider, network or malformed-output error fails that case, not the whole run.
        except (OSError, ValueError, LookupError, TypeError) as exc:
            result, error = None, f"{type(exc).__name__}: {exc}"
        rows.append(_row(case, result, error, judge))
    return rows


def run_evals(investigator: Investigator, cases_path: Path, out_dir: Path, judge: Judge | None = None) -> dict:
    rows = score_cases(investigator, load_cases(cases_path), judge)
    llm = getattr(investigator.llm, "name", "unknown")
    report = {
        **summarize(rows),
        "llm": llm,
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "summary_judge": summarize_judgements(rows, judge.name) if judge else None,
        "results": rows,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(json.dumps(report, indent=2) + "\n")
    (out_dir / report_name(llm)).write_text(render_markdown(report))
    return report


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0%}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Eval report",
        "",
        f"- LLM: `{report['llm']}`",
        f"- Cases: {report['cases']} ({report['passed']} passed)",
        f"- Accuracy: **{_pct(report['accuracy'])}**",
        f"- Status accuracy: {_pct(report['status_accuracy'])}",
        f"- Root-cause accuracy: {_pct(report['root_cause_accuracy'])} "
        + f"on {report['root_cause_cases']} cases with a known root cause",
        "",
        "| Tag | Cases | Accuracy |",
        "|---|---|---|",
    ]
    for tag, acc in report["by_tag"].items():
        n = sum(tag in r["tags"] for r in report["results"])
        lines.append(f"| {tag} | {n} | {_pct(acc)} |")
    sj = report.get("summary_judge")
    if sj:
        lines += [
            "",
            f"## Summary quality (judge: `{sj['judge']}`, informational, not gated)",
            "",
            f"{sj['good']} of {sj['summaries']} summaries judged good on all four criteria of "
            "[JUDGE_RUBRIC.md](JUDGE_RUBRIC.md)" + (f"; {sj['errors']} judge errors" if sj["errors"] else "") + ".",
            "",
            "| Criterion | Pass rate | Mean score (1-5) |",
            "|---|---|---|",
        ]
        lines += [f"| {c} | {_pct(sj['pass_rate'][c])} | {sj['mean_score'][c]} |" for c in sj["pass_rate"]]
    lines += ["", "| Case | Tags | Result | Expected | Status | Steps | Note |", "|---|---|---|---|---|---|---|"]
    lines += [
        f"| {r['id']} | {', '.join(r['tags'])} | {'✅' if r['passed'] else '❌'} | {r['expected_status']} "
        f"| {r['status']} | {r['steps']} | {r['note']} |"
        for r in report["results"]
    ]
    return "\n".join(lines) + "\n"


# --- baselines ----------------------------------------------------------------------------


def baseline_from_report(report: dict[str, Any], tolerance: float | None = None) -> dict[str, Any]:
    llm = report["llm"]
    if tolerance is None:
        tolerance = DEFAULT_TOLERANCE.get(llm, REAL_MODEL_TOLERANCE)
    return {
        "llm": llm,
        "tolerance": tolerance,
        "recorded_at": report["run_at"],
        "cases": report["cases"],
        **{m: report[m] for m in GATED_METRICS},
        "by_tag": report["by_tag"],
        "passing_cases": sorted(r["id"] for r in report["results"] if r["passed"]),
    }


def compare_to_baseline(report: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Every way the fresh report is worse than the baseline (empty list means no regression).

    A metric regresses when it is more than ``tolerance`` below the baseline. With zero tolerance
    (the deterministic mock) a case that passed in the baseline and fails now is also a regression.
    """
    tol = float(baseline.get("tolerance", 0.0))
    problems = []
    if report["cases"] < baseline["cases"]:
        problems.append(f"golden set shrank: {report['cases']} cases < {baseline['cases']} in the baseline")
    pairs = [(m, report.get(m), baseline.get(m)) for m in GATED_METRICS]
    pairs += [(f"by_tag.{t}", report["by_tag"].get(t), v) for t, v in baseline.get("by_tag", {}).items()]
    for name, got, want in pairs:
        if want is None:
            continue
        if got is None or got < want - tol - 1e-9:
            problems.append(f"{name} {_pct(got)} < baseline {_pct(want)} (tolerance {tol:.0%})")
    if tol == 0.0:
        now_passing = {r["id"] for r in report["results"] if r["passed"]}
        lost = sorted(set(baseline.get("passing_cases", [])) - now_passing)
        if lost:
            problems.append(f"cases that passed in the baseline now fail: {', '.join(lost)}")
    return problems
