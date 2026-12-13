"""Output guardrails: check what the model wrote before anyone reads it.

Three checks run on model-written text that reaches the user:

- ``pii_secrets``      e-mails, phone numbers, card numbers (Luhn-checked), SSNs, IP addresses and
                       credentials (API keys, tokens, private keys, ``password=...``) are redacted
                       in place and the result is flagged
- ``groundedness``     every dimension value, ``dimension = value`` pair and date named in the
                       summary must exist in the verified finding (the numbers check in
                       ``agents.unsupported_numbers`` already covers figures)
- ``refusal_quality``  the summary is a summary, not a refusal or assistant boilerplate; a
                       clarifying question is short, specific and actually a question

Every check can be switched off on its own. Each decision comes back as a ``GuardrailCheck``;
the supervisor routes any failure to ``needs_human_review`` with the check's reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .models import Finding, GuardrailCheck


@dataclass(frozen=True)
class OutputGuardrailConfig:
    pii_secrets: bool = True
    groundedness: bool = True
    refusal_quality: bool = True
    max_clarification_chars: int = 300


def _disabled(check: str) -> GuardrailCheck:
    return GuardrailCheck(stage="output", check=check, passed=True, action="disabled")


# --- PII and secrets ----------------------------------------------------------------------

# Secrets first, so a key is redacted whole before a PII pattern can match part of it.
_SECRETS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    (
        "credential",
        re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)\b\s*[:=]\s*\S+"),
    ),
]
_PII: list[tuple[str, re.Pattern[str]]] = [
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("card_number", re.compile(r"\b(?:\d[ -]?){12,18}\d\b")),
    ("phone", re.compile(r"(?<![\w.-])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}\b")),
    ("ip_address", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")),
]


def _luhn(digits: str) -> bool:
    nums = [int(c) for c in digits][::-1]
    total = sum(n if i % 2 == 0 else (n * 2 - 9 if n * 2 > 9 else n * 2) for i, n in enumerate(nums))
    return total % 10 == 0


def redact(text: str) -> tuple[str, list[str]]:
    """Return ``text`` with PII and secrets replaced by ``[REDACTED:<kind>]``, plus the kinds found."""
    found: list[str] = []

    def sub(kind: str, pattern: re.Pattern[str], s: str) -> str:
        def repl(m: re.Match[str]) -> str:
            if kind == "card_number" and not _luhn(re.sub(r"\D", "", m.group(0))):
                return m.group(0)
            found.append(kind)
            return f"[REDACTED:{kind}]"

        return pattern.sub(repl, s)

    for kind, pattern in [*_SECRETS, *_PII]:
        text = sub(kind, pattern, text)
    return text, sorted(set(found))


def check_pii_secrets(text: str, cfg: OutputGuardrailConfig, field: str = "summary") -> tuple[str, GuardrailCheck]:
    if not cfg.pii_secrets:
        return text, _disabled("pii_secrets")
    clean, kinds = redact(text)
    if not kinds:
        return text, GuardrailCheck(stage="output", check="pii_secrets", passed=True, action="allow")
    return clean, GuardrailCheck(
        stage="output",
        check="pii_secrets",
        passed=False,
        action="redact",
        detail=f"{field} contained {', '.join(kinds)}; redacted.",
    )


# --- groundedness -------------------------------------------------------------------------

# Words a writer uses next to a lowercase or numeric dimension value ("card payments",
# "the partner channel", "version 5.2"). Values that look like identifiers (EMEA, paid_search)
# are matched on their own.
DIMENSION_NOUNS: dict[str, tuple[str, ...]] = {
    "region": ("region", "regions", "market", "markets"),
    "product": ("product", "products", "plan", "sku"),
    "payment_method": ("payment", "payments", "method", "checkout"),
    "channel": ("channel", "channels"),
    "source": ("source", "sources", "traffic", "sign-ups", "signups", "referrals"),
    "client_version": ("version", "versions", "client", "clients", "release", "build", "app"),
}
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ]
    )
}


def _identifier_like(value: str) -> bool:
    return any(c.isupper() for c in value) or "_" in value


def _named(text: str, dimension: str, value: str) -> bool:
    v = re.escape(value)
    if _identifier_like(value) and re.search(rf"(?<![\w.]){v}(?![\w]|\.\d)", text):
        return True
    nouns = "|".join(re.escape(n) for n in DIMENSION_NOUNS.get(dimension, (dimension,)))
    near = rf"(?<![\w.]){v}(?![\w]|\.\d)\W+(?:\w+\W+)?(?:{nouns})\b|\b(?:{nouns})\W+(?:\w+\W+)?{v}(?![\w]|\.\d)"
    return re.search(near, text, re.IGNORECASE) is not None


def _dates_named(text: str, year: int) -> list[date]:
    out = [date.fromisoformat(d) for d in re.findall(r"\b(20\d\d-\d\d-\d\d)\b", text)]
    for month, day in re.findall(
        r"\b(" + "|".join(_MONTHS) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", text, re.IGNORECASE
    ):
        try:
            out.append(date(year, _MONTHS[month.lower()], int(day)))
        except ValueError:
            continue
    return out


def groundedness_problems(
    text: str,
    finding: Finding,
    vocabulary: dict[str, set[str]],
    allowed_dates: list[date],
) -> list[str]:
    """Entities named in ``text`` that the verified finding does not support."""
    return entity_problems(text, finding.root_cause, finding.anomaly_date.year, vocabulary, allowed_dates)


def entity_problems(
    text: str,
    root: dict[str, str],
    year: int,
    vocabulary: dict[str, set[str]],
    allowed_dates: list[date],
) -> list[str]:
    """Dimension values, ``dimension = value`` pairs and dates in ``text`` outside ``root`` and
    ``allowed_dates``. Also used by the rule-based summary judge, which has facts, not a Finding."""
    problems: list[str] = []
    for dim, values in vocabulary.items():
        for value in sorted(values):
            if root.get(dim) == value:
                continue
            if _named(text, dim, value):
                problems.append(f"{dim}={value}")
    dims = "|".join(re.escape(d) for d in vocabulary)
    if dims:
        for dim, value in re.findall(rf"\b({dims})\s*[=:]\s*['\"]?([\w.-]*\w)", text):
            if root.get(dim) != value and f"{dim}={value}" not in problems:
                problems.append(f"{dim}={value}")
    for d in _dates_named(text, year):
        if d not in allowed_dates and f"date {d}" not in problems:
            problems.append(f"date {d}")
    return problems


def check_groundedness(
    text: str,
    finding: Finding,
    vocabulary: dict[str, set[str]],
    allowed_dates: list[date],
    cfg: OutputGuardrailConfig,
) -> GuardrailCheck:
    if not cfg.groundedness:
        return _disabled("groundedness")
    problems = groundedness_problems(text, finding, vocabulary, allowed_dates)
    if not problems:
        return GuardrailCheck(stage="output", check="groundedness", passed=True, action="allow")
    return GuardrailCheck(
        stage="output",
        check="groundedness",
        passed=False,
        action="review",
        detail=f"summary names entities not in the verified finding: {', '.join(problems)}",
    )


# --- refusal quality ----------------------------------------------------------------------

_BOILERPLATE = re.compile(
    r"\b(i'?m sorry|i apologi[sz]e|as an ai\b|as a (large )?language model|"
    r"i (cannot|can't|can not|am unable to|'m unable to|won't) (help|assist|provide|answer|do that|comply)|"
    r"i don'?t have access)",
    re.IGNORECASE,
)


def check_summary_quality(text: str, cfg: OutputGuardrailConfig) -> GuardrailCheck:
    if not cfg.refusal_quality:
        return _disabled("refusal_quality")
    if not text.strip():
        return GuardrailCheck(
            stage="output", check="refusal_quality", passed=False, action="review", detail="summary is empty"
        )
    if _BOILERPLATE.search(text):
        return GuardrailCheck(
            stage="output",
            check="refusal_quality",
            passed=False,
            action="review",
            detail="summary is a refusal or assistant boilerplate, not an incident summary",
        )
    return GuardrailCheck(stage="output", check="refusal_quality", passed=True, action="allow")


def check_clarification_quality(text: str, cfg: OutputGuardrailConfig) -> GuardrailCheck:
    """A clarifying question must be a short, specific question the analyst can answer."""
    if not cfg.refusal_quality:
        return _disabled("refusal_quality")
    problems = []
    if not text.strip():
        problems.append("empty")
    elif "?" not in text:
        problems.append("not phrased as a question")
    if len(text) > cfg.max_clarification_chars:
        problems.append(f"{len(text)} chars (limit {cfg.max_clarification_chars})")
    if _BOILERPLATE.search(text):
        problems.append("refusal or assistant boilerplate")
    if not problems:
        return GuardrailCheck(stage="output", check="refusal_quality", passed=True, action="allow")
    return GuardrailCheck(
        stage="output",
        check="refusal_quality",
        passed=False,
        action="review",
        detail=f"clarifying question failed quality check: {', '.join(problems)}",
    )
