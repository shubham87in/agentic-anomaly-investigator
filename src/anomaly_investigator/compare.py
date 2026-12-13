"""Model comparison: run the eval's golden cases across providers/models and tabulate the results.

For each model spec (``mock``, ``anthropic:<model>``, ``openai:<model>``, ``gemini:<model>``):

- If the provider's API key isn't set, the model is listed as skipped and gets no numbers.
- Otherwise the same scoring as ``make eval`` (``evals.score_cases``) runs on the same golden set,
  through a ``MeteredLLM`` that times every model call and sums the token usage the provider
  reported. The rule-based summary judge scores each summary (informational, not gated).

Cost per run is total input/output tokens x the per-1M-token prices in ``evals/prices.yaml``
(a table the repo owner maintains by hand). The mock makes no API calls, so its cost is $0.
Latency is the wall-clock time of each model call (``llm.complete``), not SQL, verification or
guardrails; p50/p95 use the nearest-rank method over every model call in one run (an
investigation makes several calls: clarify, plan, write SQL per dimension, summarize).

The runner writes only ``COMPARISON.md`` and ``comparison.json``. It never touches
``evals/latest.json`` (the supervisor's publish gate) or ``REPORT.md``.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .evals import load_cases, score_cases, summarize
from .judge import CRITERIA, RuleJudge, summarize_judgements
from .llm import LLM, Usage, make_llm, missing_key, parse_spec
from .supervisor import Investigator

DEFAULT_MODELS = (
    "mock,anthropic:claude-opus-5-5,anthropic:claude-sonnet-5-5,anthropic:claude-haiku-4-5,"
    "openai:gpt-5,gemini:gemini-2.5-pro"
)

# Accuracy columns, all from ``evals.summarize`` over the same rows ``make eval`` scores.
ACCURACY = ("accuracy", "status_accuracy", "root_cause_accuracy")

InvestigatorFactory = Callable[[LLM], Investigator]


class MeteredLLM:
    """Wraps an LLM; records the latency and token usage of every ``complete`` call."""

    def __init__(self, inner: LLM) -> None:
        self.inner = inner
        self.name = inner.name
        self.latencies_ms: list[float] = []
        self.input_tokens = 0
        self.output_tokens = 0

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str:
        start = time.perf_counter()
        try:
            return self.inner.complete(task, system, payload)
        finally:
            self.latencies_ms.append((time.perf_counter() - start) * 1000)
            usage = getattr(self.inner, "last_usage", None) or Usage()
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile: the smallest value with at least ``pct``% of values at or below it."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def load_prices(path: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(path.read_text()) or {}
    prices: dict[str, dict[str, Any]] = data.get("models") or {}
    return prices


def run_cost(model: str, input_tokens: int, output_tokens: int, prices: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Cost of one run of a model that *was actually run*. Never call this for a skipped model."""
    provider, _ = parse_spec(model)
    if provider == "mock":
        return {"usd": 0.0, "basis": "mock: no API calls"}
    price = prices.get(model)
    if price is None:
        return {"usd": None, "basis": f"no price for {model} in prices.yaml"}
    usd = input_tokens / 1e6 * float(price["input_per_mtok"]) + output_tokens / 1e6 * float(price["output_per_mtok"])
    return {"usd": round(usd, 6), "basis": f"prices.yaml ({price.get('status', 'verify')})"}


def run_model(
    spec: str, factory: InvestigatorFactory, cases: list[dict[str, Any]], prices: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    spec = spec.strip()
    try:
        if key := missing_key(spec):
            return {"model": spec, "status": "skipped", "reason": f"no key ({key} not set)"}
        metered = MeteredLLM(make_llm(spec))
        rows = score_cases(factory(metered), cases, RuleJudge())
    except (OSError, RuntimeError, ValueError) as exc:  # bad spec, auth, setup: failed run, no numbers
        return {"model": spec, "status": "error", "reason": f"{type(exc).__name__}: {exc}"}
    errors = [r for r in rows if r["status"] == "error"]
    if rows and len(errors) == len(rows):  # every case failed on a provider error: nothing to compare
        return {"model": metered.name, "status": "error", "reason": errors[0]["note"]}
    lat = metered.latencies_ms
    return {
        "model": metered.name,
        "status": "run",
        **summarize(rows),
        "case_errors": len(errors),
        "summary_judge": summarize_judgements(rows, RuleJudge.name),
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "cost": run_cost(metered.name, metered.input_tokens, metered.output_tokens, prices),
        "latency_ms": {
            "p50": round(percentile(lat, 50), 4) if lat else None,
            "p95": round(percentile(lat, 95), 4) if lat else None,
            "calls": len(lat),
        },
        "results": [{k: r[k] for k in ("id", "passed", "status", "note")} for r in rows],
    }


def compare(
    specs: list[str], factory: InvestigatorFactory, cases_path: Path, prices_path: Path
) -> dict[str, Any]:
    prices = load_prices(prices_path)
    cases = load_cases(cases_path)
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "golden_set": str(cases_path),
        "golden_sha256": hashlib.sha256(cases_path.read_bytes()).hexdigest()[:12],
        "cases": len(cases),
        "prices": str(prices_path),
        "models": [run_model(s, factory, cases, prices) for s in specs if s.strip()],
    }


def write_report(report: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "comparison.json").write_text(json.dumps(report, indent=2) + "\n")
    path = out_dir / "COMPARISON.md"
    path.write_text(render_markdown(report))
    return path


def _ms(v: float | None) -> str:
    if v is None:
        return "n/a"
    return f"{v:.3f}" if v < 10 else f"{v:.0f}"


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.0%}"


def _usd(cost: dict[str, Any]) -> str:
    if cost["usd"] is None:
        return f"n/a ({cost['basis']})"
    label = " (mock)" if cost["basis"].startswith("mock") else ""
    return f"${cost['usd']:.4f}{label}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Model comparison",
        "",
        f"- Golden set: `{report['golden_set']}` ({report['cases']} cases, sha256 `{report['golden_sha256']}`)",
        f"- Generated: {report['generated_at']}",
        f"- Prices: `{report['prices']}`, maintained by hand; cost is only computed for models that ran",
        ("- Latency: wall-clock time of each model call (SQL, verification and guardrails excluded), "
        "nearest-rank p50/p95 over every call in the run"),
        "",
        ("| Model | Status | Accuracy | Status accuracy | Root-cause accuracy | Cost per run | Tokens in / out "
        "| Model calls | p50 latency (ms) | p95 latency (ms) |"),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    ran = [m for m in report["models"] if m["status"] == "run"]
    for m in report["models"]:
        if m["status"] != "run":
            lines.append(f"| `{m['model']}` | {m['status']}: {m['reason']} | – | – | – | – | – | – | – | – |")
            continue
        lat = m["latency_ms"]
        errors = f", {m['case_errors']} case errors" if m["case_errors"] else ""
        lines.append(
            f"| `{m['model']}` | run{errors} | {_pct(m['accuracy'])} ({m['passed']}/{m['cases']}) "
            f"| {_pct(m['status_accuracy'])} | {_pct(m['root_cause_accuracy'])} ({m['root_cause_cases']} cases) "
            f"| {_usd(m['cost'])} | {m['input_tokens']:,} / {m['output_tokens']:,} | {lat['calls']} "
            f"| {_ms(lat['p50'])} | {_ms(lat['p95'])} |"
        )
    if ran:
        lines += [
            "",
            "## Summary quality (rule-based judge, informational, not gated)",
            "",
            ("Each model's summaries scored by the rule-based judge against "
            "[JUDGE_RUBRIC.md](JUDGE_RUBRIC.md); pass = score of 3 or more."),
            "",
            "| Model | Judged good | " + " | ".join(c.capitalize() for c in CRITERIA) + " |",
            "|---|---|" + "---|" * len(CRITERIA),
        ]
        for m in ran:
            sj = m["summary_judge"]
            share = sj["good"] / sj["summaries"] if sj["summaries"] else None
            good = f"{sj['good']}/{sj['summaries']} ({_pct(share)})"
            lines.append(
                f"| `{m['model']}` | {good} | " + " | ".join(_pct(sj["pass_rate"][c]) for c in CRITERIA) + " |"
            )
        tags = sorted({t for m in ran for t in m["by_tag"]})
        lines += ["", "## Accuracy by tag", "", "| Model | " + " | ".join(tags) + " |", "|---|" + "---|" * len(tags)]
        for m in ran:
            by = m["by_tag"]
            lines.append(f"| `{m['model']}` | " + " | ".join(_pct(by.get(t)) if t in by else "–" for t in tags) + " |")
    return "\n".join(lines) + "\n"
