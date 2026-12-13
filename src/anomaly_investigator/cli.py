"""Command line: seed the demo warehouse, investigate an anomaly, or run the eval suite."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from .evals import baseline_from_report, baseline_path, compare_to_baseline, report_name, run_evals
from .llm import LLM, AnthropicLLM, MockLLM
from .memory import CaseMemory
from .models import AnomalyRequest
from .sops import load_sops
from .supervisor import Investigator
from .warehouse import SnowflakeWarehouse, SQLiteWarehouse, Warehouse, seed

DB = Path(os.environ.get("NIMBUS_DB", "data/nimbus.db"))


def _llm(name: str) -> LLM:
    return AnthropicLLM() if name == "anthropic" else MockLLM()


def _warehouse(name: str) -> Warehouse:
    if name == "snowflake":
        return SnowflakeWarehouse()
    if not DB.exists():
        seed(DB)
    return SQLiteWarehouse(DB)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="investigate")
    p.add_argument("--llm", choices=["mock", "anthropic"], default=os.environ.get("LLM", "mock"))
    p.add_argument("--warehouse", choices=["sqlite", "snowflake"], default="sqlite")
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
    args = p.parse_args(argv)

    if args.cmd == "seed":
        print(f"Seeded {seed(DB)}")
        return 0

    inv = Investigator(
        _llm(args.llm),
        _warehouse(args.warehouse),
        load_sops(Path("sops")),
        memory=CaseMemory(Path("data/case_memory.db")),
    )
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


def _eval(inv: Investigator, args: argparse.Namespace) -> int:
    report = run_evals(inv, args.cases, args.out)
    print(
        f"[{report['llm']}] accuracy {report['accuracy']:.0%} on {report['cases']} cases "
        f"(status {report['status_accuracy']:.0%}, root cause {report['root_cause_accuracy'] or 0:.0%}) "
        f"-> {args.out / report_name(report['llm'])}"
    )
    code = 0
    if report["accuracy"] < args.min_accuracy:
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
        for p in problems:
            print(f"REGRESSION: {p}")
        if problems:
            return 1
        print(f"No regression against {path}")
    return code


if __name__ == "__main__":
    sys.exit(main())
