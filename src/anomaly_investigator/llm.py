"""LLM providers behind one tiny interface.

Every agent call is ``complete(task, system, payload)``: a task name, a system prompt and a
JSON payload. Real providers send the prompt; ``MockLLM`` dispatches on the task name to a
deterministic policy so tests and CI need no API key and always give the same answer.

The provider adapters (Anthropic, OpenAI Chat Completions, Gemini) use only the standard
library. Each sends the same system prompt and the same JSON user message, and records the
token usage the provider reported for the last call in ``last_usage``, so the model-comparison
runner can price a run without provider-specific code. The HTTP call goes through
``transport``, which tests replace with a fake, so nothing here needs the network to be tested.

A provider is chosen by a spec string: ``mock``, ``anthropic[:model]``, ``openai[:model]``,
``gemini[:model]`` or ``cortex[:model]`` (see ``make_llm``). ``cortex`` is Snowflake Cortex
``AI_COMPLETE`` over a warehouse connection instead of HTTP (see ``cortex.py``).
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol


class LLM(Protocol):
    name: str

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str: ...


Transport = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


def http_post_json(url: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data: dict[str, Any] = json.load(resp)
    return data


def _user_message(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str, indent=2)


class _HTTPLLM:
    provider = ""
    key_envs: tuple[str, ...] = ()
    model_env = ""
    default_model = ""

    def __init__(self, model: str | None = None, api_key: str | None = None, transport: Transport | None = None):
        self.model = model or os.environ.get(self.model_env) or self.default_model
        self.name = f"{self.provider}:{self.model}"
        key = api_key or self.find_key()
        if not key:
            raise RuntimeError(f"{self.provider}: set {' or '.join(self.key_envs)}")
        self.api_key = key
        self._transport = transport or http_post_json
        self.last_usage = Usage()

    @classmethod
    def find_key(cls) -> str | None:
        return next((os.environ[e] for e in cls.key_envs if os.environ.get(e)), None)

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str:
        # Reset first so a failed call is never billed with the previous call's usage.
        self.last_usage = Usage()
        url, body, headers = self._request(system, _user_message(payload))
        data = self._transport(url, body, headers)
        self.last_usage = self._usage(data)
        return self._text(data)

    def _request(self, system: str, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        raise NotImplementedError

    def _text(self, data: dict[str, Any]) -> str:
        raise NotImplementedError

    def _usage(self, data: dict[str, Any]) -> Usage:
        raise NotImplementedError


class AnthropicLLM(_HTTPLLM):
    """Claude via the Messages API. Usage: ``usage.input_tokens`` / ``usage.output_tokens``."""

    provider = "anthropic"
    key_envs = ("ANTHROPIC_API_KEY",)
    model_env = "ANTHROPIC_MODEL"
    default_model = "claude-sonnet-5-5"

    def _request(self, system: str, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        body = {
            "model": self.model,
            "max_tokens": 2000,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        return "https://api.anthropic.com/v1/messages", body, headers

    def _text(self, data: dict[str, Any]) -> str:
        return "".join(b.get("text", "") for b in data["content"])

    def _usage(self, data: dict[str, Any]) -> Usage:
        u = data.get("usage") or {}
        # No prompt caching is requested, so input_tokens is the whole billed input.
        return Usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0))


class OpenAILLM(_HTTPLLM):
    """OpenAI Chat Completions. Usage: ``usage.prompt_tokens`` / ``usage.completion_tokens`` (incl. reasoning)."""

    provider = "openai"
    key_envs = ("OPENAI_API_KEY",)
    model_env = "OPENAI_MODEL"
    default_model = "gpt-5"

    def _request(self, system: str, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        return "https://api.openai.com/v1/chat/completions", body, {"authorization": f"Bearer {self.api_key}"}

    def _text(self, data: dict[str, Any]) -> str:
        return str(data["choices"][0]["message"].get("content") or "")

    def _usage(self, data: dict[str, Any]) -> Usage:
        u = data.get("usage") or {}
        return Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))


class GeminiLLM(_HTTPLLM):
    """Gemini generateContent. Usage: ``usageMetadata.promptTokenCount`` / ``candidatesTokenCount`` + thoughts."""

    provider = "gemini"
    key_envs = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    model_env = "GEMINI_MODEL"
    default_model = "gemini-2.5-pro"

    def _request(self, system: str, user: str) -> tuple[str, dict[str, Any], dict[str, str]]:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        return url, body, {"x-goog-api-key": self.api_key}

    def _text(self, data: dict[str, Any]) -> str:
        parts = data["candidates"][0]["content"].get("parts") or []
        return "".join(p.get("text", "") for p in parts)

    def _usage(self, data: dict[str, Any]) -> Usage:
        u = data.get("usageMetadata") or {}
        # Thinking tokens are billed at the output rate.
        out = int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)
        return Usage(int(u.get("promptTokenCount") or 0), out)


PROVIDERS: dict[str, type[_HTTPLLM]] = {
    "anthropic": AnthropicLLM,
    "openai": OpenAILLM,
    "gemini": GeminiLLM,
}


def parse_spec(spec: str) -> tuple[str, str | None]:
    """``"openai:gpt-5"`` -> ``("openai", "gpt-5")``; ``"anthropic"`` -> ``("anthropic", None)``."""
    provider, _, model = spec.strip().partition(":")
    provider = provider.lower()
    if provider not in ("mock", "cortex") and provider not in PROVIDERS:
        raise ValueError(f"Unknown LLM provider {provider!r}; use mock, {', '.join(PROVIDERS)} or cortex")
    return provider, model or None


def missing_key(spec: str) -> str | None:
    """The env var(s) a spec needs but doesn't have, or None if it can run here."""
    provider, _ = parse_spec(spec)
    if provider == "mock":
        return None
    if provider == "cortex":
        from .cortex import missing_env

        return missing_env()
    cls = PROVIDERS[provider]
    return None if cls.find_key() else " or ".join(cls.key_envs)


def make_llm(spec: str, transport: Transport | None = None) -> LLM:
    """Build the LLM for a spec. A real provider without its API key (or, for ``cortex``, without
    ``SNOWFLAKE_ACCOUNT``/``SNOWFLAKE_USER``) raises ``RuntimeError``."""
    provider, model = parse_spec(spec)
    if provider == "mock":
        return MockLLM()
    if provider == "cortex":
        from .cortex import CortexLLM  # local import: cortex.py imports this module

        return CortexLLM(model)
    return PROVIDERS[provider](model, transport=transport)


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
