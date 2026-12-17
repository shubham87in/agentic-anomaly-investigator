"""Command line: seed the demo warehouse, investigate an anomaly, run the eval suite or compare models."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from . import telemetry
from .compare import DEFAULT_MODELS, compare, write_report
from .evals import baseline_from_report, baseline_path, compare_to_baseline, report_name, run_evals
from .judge import CRITERIA, Judge, LLMJudge, RuleJudge, calibration_report_name, run_calibration
from .llm import LLM, make_llm, parse_spec
from .memory import CaseMemory
from .models import AnomalyRequest
from .sops import load_sops
from .supervisor import Investigator
from .warehouse import SnowflakeWarehouse, SQLiteWarehouse, Warehouse, seed

DB = Path(os.environ.get("NIMBUS_DB", "data/nimbus.db"))


def _llm(spec: str) -> LLM:
    """``mock``, ``anthropic[:model]``, ``openai[:model]``, ``gemini[:model]`` or ``cortex[:model]``."""
    return make_llm(spec)


def _spec(value: str) -> str:
    try:
        parse_spec(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value.strip()


def _judge(kind: str, llm_name: str) -> Judge | None:
    """``rules``: the deterministic rule-based judge. ``llm``: the rubric sent to ``--llm``."""
    if kind == "none":
        return None
    return LLMJudge(_llm(llm_name)) if kind == "llm" else RuleJudge()


def _warehouse(name: str) -> Warehouse:
    if name == "snowflake":
        return SnowflakeWarehouse()
    if not DB.exists():
        seed(DB)
    if name == "mcp":
        # Every query goes through governed-text2sql-mcp's run_sql guardrails (see mcp_warehouse.py).
        from .mcp_warehouse import connect

        return connect(DB)
    return SQLiteWarehouse(DB)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="investigate")
    p.add_argument(
        "--llm",
        type=_spec,
        default=os.environ.get("LLM", "mock"),
        help="mock (default), anthropic[:model], openai[:model], gemini[:model] or cortex[:model] "
        "(Snowflake Cortex AI_COMPLETE); env LLM",
    )
    p.add_argument(
        "--warehouse",
        choices=["sqlite", "snowflake", "mcp"],
        default=os.environ.get("WAREHOUSE", "sqlite"),
        help="mcp: send every query through governed-text2sql-mcp's run_sql tool (pip install '.[mcp]'); env WAREHOUSE",
    )
    p.add_argument(
        "--otel",
        choices=["none", "console", "otlp", "tree"],
        default=os.environ.get("INVESTIGATE_OTEL", "none"),
        help="OpenTelemetry spans: console (JSON), otlp (OTEL_EXPORTER_OTLP_ENDPOINT), tree (compact, after the run). "
        "Needs pip install '.[otel]'",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed", help="(Re)create the local demo warehouse")
    ask = sub.add_parser("ask", help="Investigate an anomaly")
    ask.add_argument("question")
    ask.add_argument("--metric")
    ask.add_argument("--date", type=date.fromisoformat)
    ask.add_argument("--role", default="analyst")
    ask.add_argument("--trace", action="store_true", help="Print every agent step")
    ev = sub.add_parser("eval", help="Run golden cases and write evals/latest.json")
    ev.add_argument("--cases", type=Path, default=Path("evals/golden_cases.yaml"))
    ev.add_argument("--out", type=Path, default=Path("evals"), help="Where latest.json and the report go")
    ev.add_argument("--baselines", type=Path, default=Path("evals/baselines"))
    ev.add_argument("--min-accuracy", type=float, default=0.9, help="Absolute floor (also the publish gate)")
    ev.add_argument(
        "--check-baseline",
        action="store_true",
        help="Fail if any metric drops below evals/baselines/<model>.json (skipped if there is none)",
    )
    ev.add_argument("--require-baseline", action="store_true", help="With --check-baseline: fail if none exists")
    ev.add_argument("--update-baseline", action="store_true", help="Write this run as the model's baseline")
    ev.add_argument(
        "--judge",
        choices=["rules", "llm", "none"],
        default="rules",
        help="Score each summary against evals/JUDGE_RUBRIC.md (informational, not gated). "
        "llm = the --llm model as judge",
    )
    jc = sub.add_parser("judge-calibrate", help="Check the summary judge against hand-labelled summaries")
    jc.add_argument("--items", type=Path, default=Path("evals/judge_calibration.yaml"))
    jc.add_argument("--out", type=Path, default=Path("evals"), help="Where the calibration report goes")
    jc.add_argument("--judge", choices=["rules", "llm"], default="rules", help="llm = the --llm model as judge")
    jc.add_argument("--min-agreement", type=float, default=0.9, help="Floor on good/bad agreement with the labels")
    jc.add_argument(
        "--min-criterion-agreement", type=float, default=0.8, help="Floor on pass/fail agreement for each criterion"
    )
    cmp = sub.add_parser("compare", help="Run the golden cases across models: accuracy, cost, p50/p95 latency")
    cmp.add_argument(
        "--models",
        default=os.environ.get("MODELS") or DEFAULT_MODELS,
        help="comma-separated specs (mock, anthropic:<model>, openai:<model>, gemini:<model>); "
        "models whose API key isn't set are listed as skipped",
    )
    cmp.add_argument("--cases", type=Path, default=Path("evals/golden_cases.yaml"))
    cmp.add_argument("--prices", type=Path, default=Path("evals/prices.yaml"))
    cmp.add_argument("--out", type=Path, default=Path("evals"), help="Where COMPARISON.md and comparison.json go")
    args = p.parse_args(argv)

    if args.cmd == "judge-calibrate":
        return _judge_calibrate(args)
    if args.cmd == "compare":
        return _compare(args)

    if args.cmd == "seed":
        print(f"Seeded {seed(DB)}")
        return 0

    spans = telemetry.configure(args.otel) if args.cmd in ("ask", "eval") else None
    try:
        return _run_with_investigator(args)
    finally:
        if spans is not None:
            print("\nOpenTelemetry spans:")
            print(telemetry.render_tree(spans.get_finished_spans()))


def _run_with_investigator(args: argparse.Namespace) -> int:
    wh = _warehouse(args.warehouse)
    try:
        return _investigate(args, wh)
    finally:
        if hasattr(wh, "close"):
            wh.close()


def _investigate(args: argparse.Namespace, wh: Warehouse) -> int:
    inv = Investigator(_llm(args.llm), wh, load_sops(Path("sops")), memory=CaseMemory(Path("data/case_memory.db")))
    if args.cmd == "eval":
        return _eval(inv, args)

    result = inv.run(
        AnomalyRequest(question=args.question, metric=args.metric, anomaly_date=args.date, requested_by_role=args.role)
    )
    print(f"Status: {result.status.value}")
    for label, value in [("Summary", result.summary), ("Question", result.clarification), ("Reason", result.reason)]:
        if value:
            print(f"{label}: {value}")
    if result.finding:
        print("Root cause:", json.dumps(result.finding.root_cause), "| checks:", result.finding.checks)
    if args.trace:
        for s in result.trace:
            print(f"  [{s.agent:<20}] {s.ms:>7.1f} ms  {s.detail}")
    return 0


def _judge_calibrate(args: argparse.Namespace) -> int:
    judge = _judge(args.judge, args.llm)
    assert judge is not None
    report = run_calibration(judge, args.items, args.out, floor=args.min_agreement)
    per = ", ".join(f"{c} {report['per_criterion'][c]['agreement']:.0%}" for c in CRITERIA)
    kappa = "n/a" if report["kappa"] is None else f"{report['kappa']:.2f}"
    print(
        f"[{report['judge']}] agreement {report['agreement']:.0%} (kappa {kappa}) on {report['items']} labelled "
        f"summaries; per criterion: {per} -> {args.out / calibration_report_name(report['judge'])}"
    )
    code = 0
    if report["agreement"] < args.min_agreement:
        print(f"FAIL: agreement is below the {args.min_agreement:.0%} floor")
        code = 1
    for c in CRITERIA:
        if report["per_criterion"][c]["agreement"] < args.min_criterion_agreement:
            print(f"FAIL: {c} agreement is below the {args.min_criterion_agreement:.0%} floor")
            code = 1
    return code


def _compare(args: argparse.Namespace) -> int:
    wh, sops = _warehouse(args.warehouse), load_sops(Path("sops"))

    def factory(llm: LLM) -> Investigator:
        # In-memory case memory and no publish gate, exactly as in ``make eval``.
        return Investigator(llm, wh, sops, memory=CaseMemory())

    try:
        report = compare(args.models.split(","), factory, args.cases, args.prices)
    finally:
        if hasattr(wh, "close"):
            wh.close()
    path = write_report(report, args.out)
    for m in report["models"]:
        summary = f"accuracy {m['accuracy']:.0%}" if m["status"] == "run" else f"{m['status']}: {m['reason']}"
        print(f"{m['model']}: {summary}")
    print(f"-> {path}")
    return 1 if any(m["status"] == "error" for m in report["models"]) else 0


def _eval(inv: Investigator, args: argparse.Namespace) -> int:
    report = run_evals(inv, args.cases, args.out, judge=_judge(args.judge, args.llm))
    print(
        f"[{report['llm']}] accuracy {report['accuracy']:.0%} on {report['cases']} cases "
        f"(status {report['status_accuracy']:.0%}, root cause {report['root_cause_accuracy'] or 0:.0%}) "
        f"-> {args.out / report_name(report['llm'])}"
    )
    code = 0
    floor_ok = report["accuracy"] >= args.min_accuracy
    telemetry.record_gate("eval_floor", report["accuracy"], args.min_accuracy, floor_ok)
    if not floor_ok:
        print(f"FAIL: accuracy is below the {args.min_accuracy:.0%} floor")
        code = 1
    path = baseline_path(args.baselines, report["llm"])
    if args.update_baseline:
        old = json.loads(path.read_text()) if path.exists() else {}
        baseline = baseline_from_report(report, old.get("tolerance"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(baseline, indent=2) + "\n")
        print(f"Wrote baseline {path}")
    elif args.check_baseline:
        if not path.exists():
            print(f"No baseline at {path}; regression gate skipped (record one with --update-baseline).")
            return 1 if args.require_baseline else code
        problems = compare_to_baseline(report, json.loads(path.read_text()))
        telemetry.record_gate("eval_baseline", report["accuracy"], None, not problems, "; ".join(problems))
        for p in problems:
            print(f"REGRESSION: {p}")
        if problems:
            return 1
        print(f"No regression against {path}")
    return code


if __name__ == "__main__":
    sys.exit(main())
