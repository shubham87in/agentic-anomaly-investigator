"""Task agents. LLM-backed agents propose; code-backed agents check.

Rule of the harness: a number never reaches the user unless code computed it twice.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from . import sql_guard
from .catalog import METRICS, MetricDef
from .llm import LLM, extract_json
from .models import AnomalyRequest, ParsedRequest
from .sops import SOP
from .warehouse import Warehouse

CLARIFY_SYSTEM = """You turn an analyst's question about a metric anomaly into a structured request.
Known metrics are listed in `metrics`. Reply with JSON only:
{"ok": true, "metric": "<one of metrics>", "anomaly_date": "YYYY-MM-DD"}
or, if the metric or the date cannot be determined with confidence,
{"ok": false, "question": "<one short clarifying question>"}"""

PLAN_SYSTEM = """You plan a root-cause drill-down. Order the dimensions in `sop_dimensions` from most to
least likely to explain the anomaly, using the SOP text and dimensions that explained past
cases (`memory_priors`). Use only listed dimensions. Reply with JSON only:
{"dimension_order": [...], "rationale": "<one sentence>"}"""

SQL_SYSTEM = """You write one read-only SQL query for the `{dialect}` dialect.
Return, for each value of `dimension`, the measure on `anomaly_date` (current_value) and its average
over `baseline_dates` (baseline_value). Apply every filter in `filters`. Columns returned must be:
segment, current_value, baseline_value. Use only `table`. If `previous_error` is set, fix that problem.
Reply with JSON only: {"sql": "<query>"}"""

SUMMARY_SYSTEM = """Write a 2-3 sentence incident summary for business stakeholders from `facts`.
Use only numbers that appear in `facts`; do not compute new ones. Plain text, no markdown."""


class Clarifier:
    def __init__(self, llm: LLM) -> None:
        self.llm = llm

    def run(self, req: AnomalyRequest) -> ParsedRequest | str:
        payload = {
            "question": req.question,
            "metric": req.metric,
            "anomaly_date": req.anomaly_date.isoformat() if req.anomaly_date else None,
            "metrics": {m.name: m.description for m in METRICS.values()},
        }
        out = extract_json(self.llm.complete("clarify", CLARIFY_SYSTEM, payload))
        if not out.get("ok"):
            return str(out.get("question", "Which metric and date should I investigate?"))
        if out["metric"] not in METRICS:
            return f"I don't track '{out['metric']}'. Known metrics: {', '.join(METRICS)}."
        return ParsedRequest(metric=out["metric"], anomaly_date=date.fromisoformat(out["anomaly_date"]))


class Planner:
    def __init__(self, llm: LLM) -> None:
        self.llm = llm

    def run(self, metric: MetricDef, sop: SOP | None, priors: list[str], similar: list[str]) -> list[str]:
        sop_dims = list(sop.dimensions) if sop else list(metric.dimensions)
        payload = {
            "metric": metric.name,
            "sop_dimensions": sop_dims,
            "sop": sop.body if sop else "",
            "memory_priors": priors,
            "similar_cases": similar,
        }
        proposed = extract_json(self.llm.complete("plan", PLAN_SYSTEM, payload)).get("dimension_order", [])
        # Never trust the plan blindly: keep valid dimensions only, then add anything it skipped.
        order = [d for d in dict.fromkeys(proposed) if d in metric.dimensions]
        return order + [d for d in metric.dimensions if d not in order]


class SQLWriter:
    """Model writes SQL; the guard checks it; rejections go back to the model to repair."""

    def __init__(self, llm: LLM, dialect: str, max_retries: int = 2) -> None:
        self.llm = llm
        self.dialect = dialect
        self.max_retries = max_retries
        self.rejections: list[str] = []

    def run(self, spec: dict[str, Any], allowed_tables: frozenset[str]) -> str:
        payload = dict(spec, previous_error=None)
        for _ in range(self.max_retries + 1):
            raw = extract_json(self.llm.complete("write_sql", SQL_SYSTEM.replace("{dialect}", self.dialect), payload))
            try:
                return sql_guard.check(raw["sql"], allowed_tables)
            except sql_guard.SQLRejected as exc:
                self.rejections.append(str(exc))
                payload["previous_error"] = str(exc)
        raise sql_guard.SQLRejected(f"Could not produce safe SQL: {self.rejections[-1]}")


def _where(anomaly_date: date, baseline_dates: list[date], filters: dict[str, str]) -> str:
    days = ", ".join(f"'{d.isoformat()}'" for d in [anomaly_date, *baseline_dates])
    clauses = [f"date IN ({days})"] + [f"{k} = '{v}'" for k, v in filters.items()]
    return " AND ".join(clauses)


class Verifier:
    """Code-only. Recomputes numbers with queries the model did not write."""

    def __init__(self, warehouse: Warehouse) -> None:
        self.wh = warehouse

    def totals(self, m: MetricDef, d: date, baseline: list[date], filters: dict[str, str]) -> tuple[float, float]:
        sql = (
            f"SELECT SUM(CASE WHEN date = '{d.isoformat()}' THEN {m.measure} ELSE 0 END) AS current_value, "
            f"SUM(CASE WHEN date <> '{d.isoformat()}' THEN {m.measure} ELSE 0 END) / {len(baseline)}.0 AS baseline_value "
            f"FROM {m.table} WHERE {_where(d, baseline, filters)}"
        )
        row = self.wh.query(sql)[0]
        return float(row["current_value"] or 0), float(row["baseline_value"] or 0)

    def per_day(self, m: MetricDef, d: date, baseline: list[date], filters: dict[str, str]) -> tuple[float, float]:
        """A second, differently shaped computation of the same numbers."""
        sql = f"SELECT date, SUM({m.measure}) AS v FROM {m.table} WHERE {_where(d, baseline, filters)} GROUP BY date"
        by_day = {str(r["date"])[:10]: float(r["v"]) for r in self.wh.query(sql)}
        current = by_day.get(d.isoformat(), 0.0)
        base = sum(by_day.get(b.isoformat(), 0.0) for b in baseline) / len(baseline)
        return current, base

    def dimension_values(self, m: MetricDef) -> dict[str, set[str]]:
        """Every value each dimension of the metric's table can take (the groundedness vocabulary)."""
        return {
            dim: {
                str(r["v"]) for r in self.wh.query(f"SELECT DISTINCT {dim} AS v FROM {m.table}") if r["v"] is not None
            }
            for dim in m.dimensions
        }

    @staticmethod
    def agree(a: tuple[float, float], b: tuple[float, float], tol: float = 0.005) -> bool:
        return all(abs(x - y) <= tol * max(1.0, abs(x), abs(y)) for x, y in zip(a, b))


class Summarizer:
    def __init__(self, llm: LLM) -> None:
        self.llm = llm

    def run(self, facts: dict[str, Any]) -> tuple[str, list[str]]:
        """Return the summary and any numbers in it that are not supported by ``facts``."""
        text = self.llm.complete("summarize", SUMMARY_SYSTEM, {"facts": facts}).strip()
        return text, unsupported_numbers(text, facts)


def unsupported_numbers(text: str, facts: dict[str, Any]) -> list[str]:
    allowed: set[float] = set()
    for token in re.findall(r"-?\d+(?:\.\d+)?", json.dumps(facts)):
        allowed.add(round(abs(float(token)), 2))
    scrubbed = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text)  # dates are checked separately
    found = re.findall(r"-?\d[\d,]*(?:\.\d+)?", scrubbed)
    return [n for n in found if round(abs(float(n.replace(",", ""))), 2) not in allowed]
