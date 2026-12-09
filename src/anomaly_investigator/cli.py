"""Command line: seed the demo warehouse, investigate an anomaly, or run the eval suite."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from .evals import run_evals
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
    sub.add_parser("eval", help="Run golden cases and write evals/latest.json")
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
        report = run_evals(inv, Path("evals/golden_cases.yaml"), Path("evals"))
        print(f"Accuracy {report['accuracy']:.0%} on {report['cases']} cases → evals/REPORT.md")
        return 0 if report["accuracy"] >= 0.9 else 1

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


if __name__ == "__main__":
    sys.exit(main())
