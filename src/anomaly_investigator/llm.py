"""LLM providers behind one tiny interface.

Every agent call is ``complete(task, system, payload)``: a task name, a system prompt and a
JSON payload. Real providers send the prompt; ``MockLLM`` dispatches on the task name to a
deterministic policy so tests and CI need no API key and always give the same answer.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol


class LLM(Protocol):
    name: str

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str: ...


class AnthropicLLM:
    """Claude via the Messages API using only the standard library."""

    def __init__(self, model: str | None = None, api_key: str | None = None) -> None:
        self.model = model or os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
        self.api_key = api_key or os.environ["ANTHROPIC_API_KEY"]
        self.name = f"anthropic:{self.model}"

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str:
        body = {
            "model": self.model,
            "max_tokens": 2000,
            "system": system,
            "messages": [{"role": "user", "content": json.dumps(payload, default=str, indent=2)}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(body).encode(),
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.load(resp)
        return "".join(b.get("text", "") for b in data["content"])


Policy = Callable[[dict[str, Any]], str]


class MockLLM:
    """Deterministic stand-in. Each task has a policy that reads the structured payload."""

    name = "mock"

    def __init__(self, overrides: dict[str, Policy] | None = None) -> None:
        self.policies: dict[str, Policy] = {
            "clarify": _clarify,
            "plan": _plan,
            "write_sql": _write_sql,
            "summarize": _summarize,
            "judge": _judge,
        }
        self.policies.update(overrides or {})
        self.calls: list[str] = []

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str:
        self.calls.append(task)
        return self.policies[task](payload)


def extract_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model reply (tolerates prose and code fences)."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError(f"No JSON object in model output: {text[:200]!r}")
    return json.loads(match.group(0))


# --- deterministic policies -------------------------------------------------------------


def _clarify(p: dict[str, Any]) -> str:
    q = p["question"].lower()
    metric = p.get("metric") or next((m for m in p["metrics"] if re.search(rf"\b{m}\b", q)), None)
    if metric is None and re.search(r"\b(sales|bookings)\b", q):
        metric = "revenue"
    if metric is None and re.search(r"\bactive users\b", q):
        metric = "dau"
    date_match = re.search(r"\b(20\d\d-\d\d-\d\d)\b", q)
    d = p.get("anomaly_date") or (date_match.group(1) if date_match else None)
    missing = [k for k, v in {"metric": metric, "date": d}.items() if v is None]
    if missing:
        return json.dumps({"ok": False, "question": f"Which {' and '.join(missing)} should I investigate?"})
    return json.dumps({"ok": True, "metric": metric, "anomaly_date": d})


def _plan(p: dict[str, Any]) -> str:
    prior = [d for d in p["memory_priors"] if d in p["sop_dimensions"]]
    rest = [d for d in p["sop_dimensions"] if d not in prior]
    return json.dumps({"dimension_order": prior + rest, "rationale": "Past cases first, then SOP order."})


def _write_sql(p: dict[str, Any]) -> str:
    filters = "".join(f" AND {k} = '{v}'" for k, v in p["filters"].items())
    days = ", ".join(f"'{d}'" for d in [p["anomaly_date"], *p["baseline_dates"]])
    n = len(p["baseline_dates"])
    sql = (
        f"SELECT {p['dimension']} AS segment,\n"
        f"       SUM(CASE WHEN date = '{p['anomaly_date']}' THEN {p['measure']} ELSE 0 END) AS current_value,\n"
        f"       SUM(CASE WHEN date <> '{p['anomaly_date']}' THEN {p['measure']} ELSE 0 END) / {n}.0 AS baseline_value\n"
        f"FROM {p['table']}\n"
        f"WHERE date IN ({days}){filters}\n"
        f"GROUP BY {p['dimension']}"
    )
    return json.dumps({"sql": sql})


def _summarize(p: dict[str, Any]) -> str:
    f = p["facts"]
    cause = " and ".join(f"{k} = {v}" for k, v in f["root_cause"].items())
    direction = "dropped" if f["delta"] < 0 else "rose"
    return (
        f"{f['metric']} {direction} {abs(f['pct_change'])}% on {f['anomaly_date']} "
        f"({f['current']} vs a baseline of {f['baseline']}). "
        + (
            f"The change is concentrated in {cause}, which explains {f['explained_share_pct']}% of the delta. "
            if f["explained_share_pct"] <= 100
            else f"The entire change comes from {cause}; other segments moved slightly the other way. "
        )
        + "Both independent recomputations agree."
    )


def _judge(p: dict[str, Any]) -> str:
    from .judge import rule_verdict_json  # local import: judge.py imports this module

    return rule_verdict_json(p)
