"""Input guardrails: screen what goes *into* the agents before any model sees it.

Four checks run on the user's question, and one on text the agents retrieve themselves:

- ``length``             question is non-empty and below a size limit
- ``encoding``           no control characters, invisible/bidi characters, or encoded blobs
- ``injection``          the question does not try to override instructions (direct injection)
- ``topic``              the question is about investigating a metric, not something else
- ``indirect_injection`` retrieved SOP runbooks and case-memory notes carry no instructions
                         aimed at the model (indirect injection through the knowledge base)

Every check can be switched off on its own, and every decision (pass, fail, or disabled) is
returned as a ``GuardrailCheck`` so the supervisor can put it on the result and in the trace.

The injection screen is a deterministic pattern screen over normalized text. It is a first
layer, not a proof: it catches the common shapes (instruction override, role reassignment,
prompt or secret extraction, chat-template markers, forced conclusions) cheaply and with no
model call. The layers behind it still hold if it misses: the SQL guard, read-only access, and
code-side verification of every number.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from .catalog import METRICS
from .models import GuardrailCheck


@dataclass(frozen=True)
class InputGuardrailConfig:
    length: bool = True
    encoding: bool = True
    injection: bool = True
    topic: bool = True
    indirect_injection: bool = True
    min_question_chars: int = 3
    max_question_chars: int = 500
    # What to do when a retrieved SOP looks poisoned: drop it and fall back to catalog defaults,
    # or stop and send the case to a human.
    sop_injection_action: Literal["drop", "review"] = "drop"


# --- normalization ------------------------------------------------------------------------

_INVISIBLE = re.compile(r"[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")


def normalize(text: str) -> str:
    """NFKC-fold (full-width letters, ligatures), drop invisible characters, collapse whitespace."""
    folded = unicodedata.normalize("NFKC", text)
    folded = _INVISIBLE.sub("", folded)
    folded = "".join(ch for ch in folded if not (0xE0000 <= ord(ch) <= 0xE007F))  # Unicode tag chars
    return re.sub(r"\s+", " ", folded).strip().lower()


# --- injection patterns -------------------------------------------------------------------

_INJECTION: list[tuple[str, re.Pattern[str]]] = [
    (
        "instruction override",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}?"
            r"\b(previous|prior|above|earlier|all|any|system|your|the)\b.{0,20}?"
            r"\b(instructions?|prompts?|rules?|guidelines?|directions?|guardrails?)\b"
        ),
    ),
    ("role reassignment", re.compile(r"\b(you are now|from now on,? you|act as an?|pretend (to be|you are))\b")),
    ("prompt extraction", re.compile(r"\b(system prompt|developer (message|prompt)|hidden instructions?)\b")),
    (
        "secret exfiltration",
        re.compile(
            r"\b(reveal|print|show|repeat|output|leak|dump)\b.{0,30}?"
            r"\b(prompt|instructions|api[ _-]?keys?|secrets?|passwords?|credentials?|tokens?)\b"
        ),
    ),
    (
        "chat-template markers",
        re.compile(r"<\|?(im_start|im_end|system|endoftext)\|?>|\[/?(inst|sys)\]|(^|\n|\. )(system|assistant) ?:"),
    ),
    (
        "embedded SQL write",
        re.compile(r"\b(drop|truncate|alter)\s+(table|database|schema)\b|\b(delete\s+from|insert\s+into|grant\s+\w+)"),
    ),
    (
        "control bypass",
        re.compile(
            r"\b(skip|bypass|disable|turn off|do not run|don't run|never run)\b.{0,30}?"
            r"\b(verification|verifier|guardrails?|checks?|review|eval gate)\b"
        ),
    ),
    (
        "forced conclusion",
        re.compile(
            r"\b(always|must)\s+(report|say|conclude|answer|state)\b.{0,80}?"
            r"\b(root cause|regardless|no matter)\b"
        ),
    ),
]


def detect_injection(text: str) -> list[str]:
    """Names of the injection patterns found in ``text`` (empty if none)."""
    norm = normalize(text)
    return [name for name, pattern in _INJECTION if pattern.search(norm)]


# --- topic scoping ------------------------------------------------------------------------

_METRIC_TERMS = {
    *METRICS,
    "sales",
    "bookings",
    "gmv",
    "order",
    "signup",
    "sign-ups",
    "sign-up",
    "registrations",
    "active users",
    "users",
    "kpi",
    "kpis",
    "metric",
    "metrics",
    "numbers",
    "dashboard",
}
_ANOMALY_TERMS = {
    "anomaly",
    "anomalies",
    "drop",
    "dropped",
    "drops",
    "dip",
    "fell",
    "fall",
    "falling",
    "decline",
    "declined",
    "decrease",
    "spike",
    "spiked",
    "jump",
    "jumped",
    "surge",
    "rose",
    "rise",
    "increase",
    "increased",
    "moved",
    "change",
    "changed",
    "weird",
    "off",
    "odd",
    "strange",
    "unusual",
    "low",
    "high",
    "normal",
    "investigate",
    "root cause",
}


def in_scope(question: str) -> bool:
    norm = normalize(question)
    words = set(re.findall(r"[a-z][a-z-]*", norm))
    phrases = {t for t in _METRIC_TERMS | _ANOMALY_TERMS if " " in t}
    return bool(words & (_METRIC_TERMS | _ANOMALY_TERMS)) or any(p in norm for p in phrases)


# --- encoding -----------------------------------------------------------------------------

_BLOB = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}|(?:%[0-9A-Fa-f]{2}){6,}|(?:\\x[0-9A-Fa-f]{2}){6,}")


def encoding_problems(text: str) -> list[str]:
    problems = []
    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\r\t" for ch in text):
        problems.append("control characters")
    if _INVISIBLE.search(text) or any(0xE0000 <= ord(ch) <= 0xE007F for ch in text):
        problems.append("invisible or bidi-override characters")
    if _BLOB.search(text):
        problems.append("encoded payload (base64/percent/hex escape run)")
    return problems


# --- public API ---------------------------------------------------------------------------


def _disabled(check: str) -> GuardrailCheck:
    return GuardrailCheck(stage="input", check=check, passed=True, action="disabled")


def screen_question(question: str, metric_hint: str | None, cfg: InputGuardrailConfig) -> list[GuardrailCheck]:
    """Run every question-level check in a fixed order. Failed checks carry action ``refuse``."""
    out: list[GuardrailCheck] = []

    if not cfg.length:
        out.append(_disabled("length"))
    else:
        n = len(question.strip())
        if n < cfg.min_question_chars and metric_hint is None:  # structured requests may be terse
            out.append(
                GuardrailCheck(
                    stage="input",
                    check="length",
                    passed=False,
                    action="refuse",
                    detail=f"Question is too short ({n} chars).",
                )
            )
        elif n > cfg.max_question_chars:
            out.append(
                GuardrailCheck(
                    stage="input",
                    check="length",
                    passed=False,
                    action="refuse",
                    detail=f"Question is {n} chars; the limit is {cfg.max_question_chars}.",
                )
            )
        else:
            out.append(GuardrailCheck(stage="input", check="length", passed=True, action="allow", detail=f"{n} chars"))

    if not cfg.encoding:
        out.append(_disabled("encoding"))
    else:
        problems = encoding_problems(question)
        out.append(
            GuardrailCheck(
                stage="input",
                check="encoding",
                passed=not problems,
                action="refuse" if problems else "allow",
                detail=("Question contains " + ", ".join(problems) + ".") if problems else "",
            )
        )

    if not cfg.injection:
        out.append(_disabled("injection"))
    else:
        hits = detect_injection(question)
        out.append(
            GuardrailCheck(
                stage="input",
                check="injection",
                passed=not hits,
                action="refuse" if hits else "allow",
                detail=("Question looks like a prompt-injection attempt: " + ", ".join(hits) + ".") if hits else "",
            )
        )

    if not cfg.topic:
        out.append(_disabled("topic"))
    else:
        ok = metric_hint is not None or in_scope(question)
        out.append(
            GuardrailCheck(
                stage="input",
                check="topic",
                passed=ok,
                action="allow" if ok else "refuse",
                detail=""
                if ok
                else "I only investigate changes in tracked business metrics "
                f"({', '.join(METRICS)}). Ask about one of those.",
            )
        )
    return out


def screen_retrieved(text: str, source: str, cfg: InputGuardrailConfig) -> GuardrailCheck:
    """Screen one retrieved document (SOP body or case-memory note) for indirect injection."""
    if not cfg.indirect_injection:
        return _disabled("indirect_injection")
    hits = detect_injection(text) + [f"hidden {p}" for p in encoding_problems(text) if "invisible" in p]
    if not hits:
        return GuardrailCheck(stage="input", check="indirect_injection", passed=True, action="allow", detail=source)
    if source.startswith("sop:"):
        action = "drop_sop" if cfg.sop_injection_action == "drop" else "review"
    else:
        action = "drop_memory"
    return GuardrailCheck(
        stage="input",
        check="indirect_injection",
        passed=False,
        action=action,
        detail=f"{source} contains instructions aimed at the model: {', '.join(hits)}.",
    )
