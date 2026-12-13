"""LLM-as-judge for incident summaries, and its calibration against hand-labelled examples.

The rubric lives in ``evals/JUDGE_RUBRIC.md`` and is sent verbatim as the real judge's system
prompt. It scores four criteria from 1 to 5 (3 or more passes); a summary is good only when all
four pass.

- ``LLMJudge`` asks any ``LLM`` (Claude via ``AnthropicLLM``) for per-criterion scores and
  rationales as JSON, parses them strictly and retries once on malformed output.
- ``RuleJudge`` is the deterministic stand-in for tests and CI. It applies the same rubric with
  code: the harness's numbers and groundedness checks for faithfulness, and plain keyword
  heuristics for clarity, actionability and uncertainty. It never sees the labels.
- ``calibrate`` measures how often a judge agrees with ``evals/judge_calibration.yaml``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol

import yaml

from .agents import unsupported_numbers
from .catalog import METRICS
from .llm import LLM, extract_json
from .models import InvestigationResult
from .output_guardrails import entity_problems
from .warehouse import CHANNELS, CLIENT_VERSIONS, PAYMENT_METHODS, PRODUCTS, REGIONS, SOURCES

CRITERIA = ("faithfulness", "clarity", "actionability", "uncertainty")
PASS_SCORE = 3
RUBRIC_PATH = Path(__file__).resolve().parents[2] / "evals" / "JUDGE_RUBRIC.md"


def load_rubric(path: Path | None = None) -> str:
    return (path or RUBRIC_PATH).read_text()


@dataclass
class Verdict:
    scores: dict[str, int]
    rationales: dict[str, str] = field(default_factory=dict)

    def passed(self, criterion: str) -> bool:
        return self.scores[criterion] >= PASS_SCORE

    @property
    def good(self) -> bool:
        return all(self.passed(c) for c in CRITERIA)

    def to_dict(self) -> dict[str, Any]:
        return {
            "good": self.good,
            "scores": dict(self.scores),
            "rationales": dict(self.rationales),
        }


class Judge(Protocol):
    name: str

    def judge(self, summary: str, facts: dict[str, Any]) -> Verdict: ...


class JudgeError(ValueError):
    """The judge's reply could not be turned into four valid scores."""


# --- facts --------------------------------------------------------------------------------


def facts_for(result: InvestigationResult) -> dict[str, Any] | None:
    """The facts a summary is judged against (the summarizer's own facts plus status)."""
    f = result.finding
    if f is None:
        return None
    return {
        "metric": f.metric,
        "anomaly_date": f.anomaly_date.isoformat(),
        "status": result.status.value,
        "current": f.current,
        "baseline": f.baseline,
        "delta": f.delta,
        "pct_change": f.pct_change,
        "root_cause": dict(f.root_cause),
        "explained_share_pct": round(f.explained_share * 100, 1),
    }


# --- the real judge -----------------------------------------------------------------------


def parse_verdict(text: str) -> Verdict:
    """Parse a judge reply. Accepts ``{"scores": {...}}`` or the criteria at the top level, each
    as ``{"score": n, "rationale": "..."}`` or a bare number; tolerates prose and code fences
    around the JSON. Anything else (a missing criterion, a score outside 1-5) raises JudgeError."""
    try:
        data = extract_json(text)
    except (ValueError, json.JSONDecodeError) as exc:
        raise JudgeError(f"no JSON object in judge reply: {exc}") from exc
    block = data.get("scores", data)
    if not isinstance(block, dict):
        raise JudgeError("`scores` is not an object")
    scores: dict[str, int] = {}
    rationales: dict[str, str] = {}
    for c in CRITERIA:
        entry = block.get(c)
        if entry is None:
            raise JudgeError(f"missing criterion {c!r}")
        raw = entry.get("score") if isinstance(entry, dict) else entry
        try:
            value = float(str(raw).strip())
        except ValueError as exc:
            raise JudgeError(f"{c}: score {raw!r} is not a number") from exc
        if not value.is_integer() or not 1 <= value <= 5:
            raise JudgeError(f"{c}: score {raw!r} is not an integer from 1 to 5")
        scores[c] = int(value)
        rationales[c] = str(entry.get("rationale", "")).strip() if isinstance(entry, dict) else ""
    return Verdict(scores, rationales)


class LLMJudge:
    """Scores a summary with a model, using the rubric verbatim as the system prompt."""

    def __init__(self, llm: LLM, rubric: str | None = None, max_retries: int = 1) -> None:
        self.llm = llm
        self.rubric = rubric if rubric is not None else load_rubric()
        self.max_retries = max_retries
        self.name = f"llm:{llm.name}"

    def judge(self, summary: str, facts: dict[str, Any]) -> Verdict:
        payload: dict[str, Any] = {"summary": summary, "facts": facts}
        error = ""
        for _ in range(self.max_retries + 1):
            try:
                return parse_verdict(self.llm.complete("judge", self.rubric, payload))
            except JudgeError as exc:
                error = str(exc)
                payload = {**payload, "previous_error": f"Your last reply was invalid: {error}. Reply with JSON only."}
        raise JudgeError(f"judge reply invalid after {self.max_retries + 1} attempts: {error}")


# --- the rule-based judge -----------------------------------------------------------------

VOCABULARY: dict[str, set[str]] = {
    "region": set(REGIONS),
    "product": set(PRODUCTS),
    "payment_method": set(PAYMENT_METHODS),
    "channel": set(CHANNELS),
    "source": set(SOURCES),
    "client_version": set(CLIENT_VERSIONS),
}
METRIC_WORDS = {
    "revenue": ("revenue", "sales", "bookings"),
    "orders": ("orders",),
    "signups": ("signups", "sign-ups"),
    "dau": ("dau", "active users"),
}
_RISE = re.compile(
    r"\b(rose|rise[sn]?|increased?|increases|jump(ed|s)?|spike[ds]?|grew|up \d|higher|surged?)\b", re.IGNORECASE
)
_FALL = re.compile(
    r"\b(dropped|drops?|fell|fall|declined?|decrease[ds]?|dipped|dips?|down|lower|below)\b", re.IGNORECASE
)
_JARGON = re.compile(
    r"\bfct_\w+|\bSELECT\b|\bGROUP BY\b|share_of_parent_delta|explained_share|pct_change|root_cause|"
    r"current_value|baseline_value|[{}]|\w+=\S",
)
_MARKDOWN = re.compile(r"(^|\n)\s*(#|[-*] )|\*\*|`|\|")
_ACTION = re.compile(
    r"\b(check|confirm|contact|ask|escalate|page|notify|roll ?back|revert|pause|exclude|review|audit|"
    r"reach out|follow up|loop in|fix|patch|block|filter|correct|restore|alert|look into|investigate|"
    r"keep an eye|monitor|dig)\b|\bnext step|\brecommend|\bshould\b|\bno action\b|\bno follow-up\b",
    re.IGNORECASE,
)
_VAGUE = re.compile(
    r"\b(look into (it|this|that)|keep an eye|keep monitoring|monitor (it|this|things|the situation)|"
    r"investigate further|dig deeper|further analysis|more investigation)\b",
    re.IGNORECASE,
)
_TARGET = re.compile(
    r"\b(team|on-call|oncall|provider|processor|release|version|client|campaign|partner|link|links|"
    r"config|configuration|vendor|ops|owner|deal|tracking|telemetry|logging|logs|pipeline|checkout|"
    r"page|flow|engineering|finance|billing|payments)\b|\bno action\b|\bno follow-up\b",
    re.IGNORECASE,
)
_CERTAIN = re.compile(
    r"\b(definitely|certainly|undoubtedly|without (a|any) doubt|proves?|proven|guarantee[sd]?|"
    r"conclusively|for sure|no question)\b|100% (sure|certain)",
    re.IGNORECASE,
)
_CAUSAL = re.compile(r"\b(caused by|because|due to|result of|triggered by|driven by|was the cause)\b", re.IGNORECASE)
_HEDGE = re.compile(
    r"\b(likely|probably|possibly|may|might|could|suggests?|consistent with|appears?|seems?|looks like|"
    r"hypothes\w+|unconfirmed|to confirm|not yet confirmed)\b",
    re.IGNORECASE,
)
_NORMAL = re.compile(
    r"\b(within|inside|normal|usual|expected|noise|ordinary|typical|no anomaly|not an anomaly)\b", re.IGNORECASE
)
_ALARM = re.compile(r"\b(incident|outage|alarm|urgent|significant|needs attention|alert)\b", re.IGNORECASE)
_NO_DRIVER = re.compile(
    r"\b(no single|no one segment|not concentrated|spread|evenly|broad|across all|diffuse)\b", re.IGNORECASE
)

MAX_WORDS, MIN_WORDS, MAX_SENTENCE_WORDS = 90, 12, 40


def _sentences(text: str) -> list[str]:
    # Split on sentence ends, but not inside numbers like 11.5 or 5.2.
    return [s for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", text.strip()) if s]


def _baseline_dates(anomaly_date: date, weeks: int = 4) -> list[date]:
    return [anomaly_date - timedelta(weeks=w) for w in range(1, weeks + 1)]


def faithfulness_issues(summary: str, facts: dict[str, Any]) -> list[str]:
    issues = []
    numbers = unsupported_numbers(summary, facts)
    if numbers:
        issues.append(f"numbers not in facts: {', '.join(numbers)}")
    d = date.fromisoformat(facts["anomaly_date"])
    metric = METRICS.get(facts["metric"])
    vocab = {k: v for k, v in VOCABULARY.items() if metric is None or k in metric.dimensions}
    entities = entity_problems(summary, facts.get("root_cause") or {}, d.year, vocab, [d, *_baseline_dates(d)])
    if entities:
        issues.append(f"names entities not in facts: {', '.join(entities)}")
    # Direction is only checked when the summary uses one direction's words; mixed wording
    # ("rose ... other segments slightly down") is not flagged.
    rise, fall = bool(_RISE.search(summary)), bool(_FALL.search(summary))
    pct = float(facts.get("pct_change", 0))
    if pct < 0 and rise and not fall:
        issues.append("says the metric rose; it fell")
    if pct > 0 and fall and not rise:
        issues.append("says the metric fell; it rose")
    return issues


def clarity_issues(summary: str, facts: dict[str, Any]) -> list[str]:
    issues = []
    words = len(summary.split())
    if words > MAX_WORDS:
        issues.append(f"{words} words (limit {MAX_WORDS})")
    if words < MIN_WORDS:
        issues.append(f"only {words} words")
    sentences = _sentences(summary)
    longest = max((len(s.split()) for s in sentences), default=0)
    if longest > MAX_SENTENCE_WORDS:
        issues.append(f"a {longest}-word sentence")
    jargon = _JARGON.search(summary)
    if jargon:
        issues.append(f"internal field names, SQL or key=value notation ({jargon.group(0)})")
    if _MARKDOWN.search(summary):
        issues.append("markdown")
    first = sentences[0].lower() if sentences else ""
    if not any(w in first for w in METRIC_WORDS.get(facts["metric"], (facts["metric"],))):
        issues.append("first sentence does not say which metric moved")
    return issues


def actionability_issues(summary: str, facts: dict[str, Any]) -> list[str]:
    actions = [s for s in _sentences(summary) if _ACTION.search(s)]
    if not actions:
        return ["no next step"]
    root_values = [v.lower() for v in (facts.get("root_cause") or {}).values()]
    specific = [
        s
        for s in actions
        if not _VAGUE.search(s)
        and (_TARGET.search(s) or any(re.search(rf"\b{re.escape(v)}\b", s.lower()) for v in root_values))
    ]
    if not specific:
        return ["next step is vague: no owner or target"]
    return []


def uncertainty_issues(summary: str, facts: dict[str, Any]) -> list[str]:
    issues = []
    if _CERTAIN.search(summary):
        issues.append(f"certainty language ({_CERTAIN.search(summary).group(0)})")  # type: ignore[union-attr]
    for s in _sentences(summary):
        m = _CAUSAL.search(s)
        if m and not _HEDGE.search(s):
            issues.append(f"unhedged causal claim ({m.group(0)})")
            break
    status = facts.get("status")
    if status == "no_anomaly":
        if not _NORMAL.search(summary):
            issues.append("does not say the move is inside the normal band")
        if _ALARM.search(summary):
            issues.append("treats a normal-band move as an incident")
    elif not facts.get("root_cause") and not _NO_DRIVER.search(summary):
        issues.append("does not say that no single segment explains the change")
    return issues


_RULES = {
    "faithfulness": faithfulness_issues,
    "clarity": clarity_issues,
    "actionability": actionability_issues,
    "uncertainty": uncertainty_issues,
}


def _score(issues: list[str]) -> int:
    return 5 if not issues else 2 if len(issues) == 1 else 1


class RuleJudge:
    """Deterministic judge for tests and CI: the rubric as code, with no model and no labels."""

    name = "rules"

    def judge(self, summary: str, facts: dict[str, Any]) -> Verdict:
        scores, rationales = {}, {}
        for c in CRITERIA:
            issues = _RULES[c](summary, facts)
            scores[c] = _score(issues)
            rationales[c] = "; ".join(issues) if issues else "no issues found by the rules"
        return Verdict(scores, rationales)


def rule_verdict_json(payload: dict[str, Any]) -> str:
    """MockLLM's ``judge`` policy: the rule-based verdict in the real judge's reply format."""
    v = RuleJudge().judge(payload["summary"], payload["facts"])
    return json.dumps({"scores": {c: {"score": v.scores[c], "rationale": v.rationales[c]} for c in CRITERIA}})


# --- calibration --------------------------------------------------------------------------


def load_calibration(path: Path) -> list[dict[str, Any]]:
    items = yaml.safe_load(path.read_text())
    ids = [i["id"] for i in items]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"Duplicate calibration ids: {sorted(dupes)}")
    for item in items:
        if item["label"] not in ("good", "bad"):
            raise ValueError(f"{item['id']}: label must be good or bad")
        bad = set(item.get("violates", []))
        if bad - set(CRITERIA):
            raise ValueError(f"{item['id']}: unknown criteria {sorted(bad - set(CRITERIA))}")
        if (item["label"] == "bad") != bool(bad):
            raise ValueError(f"{item['id']}: a bad item must list the criteria it violates, a good one none")
    return items


def cohens_kappa(a: list[bool], b: list[bool]) -> float | None:
    """Agreement between two raters beyond chance. None when chance agreement is 1 (both constant)."""
    n = len(a)
    if n == 0:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    if pe >= 1:
        return None
    return round((po - pe) / (1 - pe), 3)


def calibrate(judge: Judge, items: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    for item in items:
        violates = set(item.get("violates", []))
        try:
            verdict: Verdict | None = judge.judge(item["summary"], item["facts"])
            error = None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            verdict, error = None, f"{type(exc).__name__}: {exc}"
        row: dict[str, Any] = {
            "id": item["id"],
            "case": item.get("case"),
            "label": item["label"],
            "violates": sorted(violates, key=CRITERIA.index),
            "judge": None if verdict is None else ("good" if verdict.good else "bad"),
            "agree": verdict is not None and verdict.good == (item["label"] == "good"),
            "criteria": {},
            "error": error,
        }
        for c in CRITERIA:
            want = c not in violates
            got = None if verdict is None else verdict.passed(c)
            row["criteria"][c] = {
                "label_pass": want,
                "judge_pass": got,
                "score": None if verdict is None else verdict.scores[c],
                "rationale": "" if verdict is None else verdict.rationales.get(c, ""),
                "agree": got == want,
            }
        rows.append(row)
    n = len(rows)
    label_good = [r["label"] == "good" for r in rows]
    judge_good = [r["judge"] == "good" for r in rows]
    per_criterion: dict[str, dict[str, Any]] = {}
    for c in CRITERIA:
        labels = [bool(r["criteria"][c]["label_pass"]) for r in rows]
        judged = [bool(r["criteria"][c]["judge_pass"]) for r in rows]
        per_criterion[c] = {
            "agreement": round(sum(r["criteria"][c]["agree"] for r in rows) / n, 3) if n else 0.0,
            "kappa": cohens_kappa(labels, judged),
            "label_fail": sum(not x for x in labels),
            "judge_fail": sum(not x for x in judged),
        }
    return {
        "judge": judge.name,
        "items": n,
        "label_good": sum(label_good),
        "label_bad": n - sum(label_good),
        "agreement": round(sum(r["agree"] for r in rows) / n, 3) if n else 0.0,
        "kappa": cohens_kappa(label_good, judge_good),
        "confusion": {
            "good_judged_good": sum(lg and jg for lg, jg in zip(label_good, judge_good)),
            "good_judged_bad": sum(lg and not jg for lg, jg in zip(label_good, judge_good)),
            "bad_judged_good": sum(not lg and jg for lg, jg in zip(label_good, judge_good)),
            "bad_judged_bad": sum(not lg and not jg for lg, jg in zip(label_good, judge_good)),
        },
        "per_criterion": per_criterion,
        "errors": sum(r["error"] is not None for r in rows),
        "results": rows,
    }


def calibration_report_name(judge_name: str) -> str:
    if judge_name == "rules":
        return "JUDGE_CALIBRATION.md"
    return "JUDGE_CALIBRATION_" + re.sub(r"[^a-z0-9]+", "-", judge_name.lower()).strip("-") + ".md"


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0%}"


def _kappa(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.2f}"


def render_calibration(report: dict[str, Any], floor: float | None = None) -> str:
    cm = report["confusion"]
    lines = [
        "# Judge calibration",
        "",
        f"- Judge: `{report['judge']}`",
        (
            f"- Labelled summaries: {report['items']} ({report['label_good']} good, {report['label_bad']} bad), "
            "from `evals/judge_calibration.yaml`"
        ),
        (
            f"- Agreement with the good/bad labels: **{_pct(report['agreement'])}** "
            f"(Cohen's kappa {_kappa(report['kappa'])})"
        ),
    ]
    if floor is not None:
        lines.append(f"- CI floor: {floor:.0%} agreement")
    if report["errors"]:
        lines.append(f"- Judge errors: {report['errors']}")
    lines += [
        "",
        "| | Judged good | Judged bad |",
        "|---|---|---|",
        f"| Labelled good | {cm['good_judged_good']} | {cm['good_judged_bad']} |",
        f"| Labelled bad | {cm['bad_judged_good']} | {cm['bad_judged_bad']} |",
        "",
        "Per criterion (pass/fail per summary, label vs judge):",
        "",
        "| Criterion | Agreement | Kappa | Labelled fail | Judged fail |",
        "|---|---|---|---|---|",
    ]
    for c, m in report["per_criterion"].items():
        lines.append(f"| {c} | {_pct(m['agreement'])} | {_kappa(m['kappa'])} | {m['label_fail']} | {m['judge_fail']} |")
    disagreements = [(r, c, v) for r in report["results"] for c, v in r["criteria"].items() if not v["agree"]]
    lines += ["", "## Disagreements", ""]
    if not disagreements:
        lines.append("None.")
    else:
        lines += ["| Item | Criterion | Label | Judge | Judge's rationale |", "|---|---|---|---|---|"]
        for r, c, v in disagreements:
            judged = "error" if v["judge_pass"] is None else ("pass" if v["judge_pass"] else "fail")
            label = "pass" if v["label_pass"] else "fail"
            lines.append(f"| {r['id']} | {c} | {label} | {judged} | {v['rationale'] or r['error'] or ''} |")
    lines += ["", "## All items", "", "| Item | Case | Label | Violates | Judge | Agree |", "|---|---|---|---|---|---|"]
    for r in report["results"]:
        lines.append(
            f"| {r['id']} | {r['case'] or ''} | {r['label']} | {', '.join(r['violates']) or '-'} "
            f"| {r['judge'] or 'error'} | {'✅' if r['agree'] else '❌'} |"
        )
    return "\n".join(lines) + "\n"


def run_calibration(judge: Judge, path: Path, out_dir: Path, floor: float | None = None) -> dict[str, Any]:
    report = calibrate(judge, load_calibration(path))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / calibration_report_name(report["judge"])).write_text(render_calibration(report, floor))
    return report


# --- judging eval-run summaries ----------------------------------------------------------


def judge_result(judge: Judge, result: InvestigationResult) -> dict[str, Any] | None:
    """Verdict for one investigation's summary, or None when there is no summary to judge."""
    facts = facts_for(result)
    if not result.summary or facts is None:
        return None
    try:
        return judge.judge(result.summary, facts).to_dict()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def summarize_judgements(rows: list[dict[str, Any]], judge_name: str) -> dict[str, Any]:
    judged = [r["judge"] for r in rows if r.get("judge") and "error" not in r["judge"]]
    n = len(judged)
    return {
        "judge": judge_name,
        "summaries": n,
        "errors": sum(1 for r in rows if r.get("judge") and "error" in r["judge"]),
        "good": sum(j["good"] for j in judged),
        "pass_rate": {
            c: round(sum(j["scores"][c] >= PASS_SCORE for j in judged) / n, 3) if n else None for c in CRITERIA
        },
        "mean_score": {c: round(sum(j["scores"][c] for j in judged) / n, 2) if n else None for c in CRITERIA},
    }
