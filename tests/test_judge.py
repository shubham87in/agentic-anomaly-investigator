import json
import re
from pathlib import Path

import pytest

from anomaly_investigator import cli
from anomaly_investigator.evals import load_cases, run_evals
from anomaly_investigator.judge import (
    CRITERIA,
    JudgeError,
    LLMJudge,
    RuleJudge,
    calibrate,
    cohens_kappa,
    facts_for,
    load_calibration,
    load_rubric,
    parse_verdict,
    render_calibration,
)
from anomaly_investigator.llm import MockLLM
from anomaly_investigator.models import AnomalyRequest

ROOT = Path(__file__).resolve().parents[1]
ITEMS_PATH = ROOT / "evals/judge_calibration.yaml"
ITEMS = load_calibration(ITEMS_PATH)
CASES = {c["id"]: c for c in load_cases(ROOT / "evals/golden_cases.yaml")}
FLOOR = 0.9  # the CLI default and the CI floor

GOOD = {c: {"score": 4, "rationale": f"{c} ok"} for c in CRITERIA}
FACTS = {
    "metric": "revenue",
    "anomaly_date": "2026-10-14",
    "status": "completed",
    "current": 27378.9,
    "baseline": 30954.06,
    "delta": -3575.16,
    "pct_change": -11.5,
    "root_cause": {"region": "EMEA", "payment_method": "card"},
    "explained_share_pct": 111.1,
}


class FakeLLM:
    """Replays canned replies and records what the judge sent."""

    name = "fake"

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str, dict]] = []

    def complete(self, task, system, payload):
        self.calls.append((task, system, payload))
        return self.replies.pop(0)


# --- parsing the real judge's reply -------------------------------------------------------


def test_parse_accepts_fenced_json_with_prose():
    text = "Here is my grading:\n```json\n" + json.dumps({"scores": GOOD}) + "\n```\nThanks."
    v = parse_verdict(text)
    assert v.scores == dict.fromkeys(CRITERIA, 4) and v.good
    assert v.rationales["clarity"] == "clarity ok"


def test_parse_accepts_flat_criteria_bare_and_string_scores():
    v = parse_verdict(
        json.dumps({"faithfulness": 5, "clarity": "4", "actionability": 2.0, "uncertainty": {"score": "3"}})
    )
    assert v.scores == {"faithfulness": 5, "clarity": 4, "actionability": 2, "uncertainty": 3}
    assert not v.good and v.passed("uncertainty") and not v.passed("actionability")


@pytest.mark.parametrize(
    "reply, error",
    [
        ("I think it is fine.", "no JSON"),
        ("{not json}", "no JSON"),
        (json.dumps({"scores": {c: GOOD[c] for c in CRITERIA[:3]}}), "missing criterion 'uncertainty'"),
        (json.dumps({"scores": {**GOOD, "clarity": {"score": 7}}}), "clarity"),
        (json.dumps({"scores": {**GOOD, "clarity": {"score": 3.5}}}), "clarity"),
        (json.dumps({"scores": {**GOOD, "clarity": {"score": "high"}}}), "not a number"),
        (json.dumps({"scores": "great"}), "not an object"),
    ],
)
def test_parse_rejects_malformed_replies(reply, error):
    with pytest.raises(JudgeError, match=error):
        parse_verdict(reply)


# --- the real judge, driven by a fake LLM -------------------------------------------------


def test_llm_judge_sends_the_rubric_verbatim_and_the_facts():
    llm = FakeLLM(json.dumps({"scores": GOOD}))
    v = LLMJudge(llm).judge("Revenue dropped.", FACTS)
    assert v.good
    task, system, payload = llm.calls[0]
    assert task == "judge"
    assert system == (ROOT / "evals/JUDGE_RUBRIC.md").read_text() == load_rubric()
    assert payload == {"summary": "Revenue dropped.", "facts": FACTS}


def test_llm_judge_retries_once_with_the_error():
    llm = FakeLLM("no json here", json.dumps({"scores": GOOD}))
    assert LLMJudge(llm).judge("s", FACTS).good
    assert len(llm.calls) == 2
    assert "previous_error" not in llm.calls[0][2]
    assert "no JSON" in llm.calls[1][2]["previous_error"]


def test_llm_judge_gives_up_after_the_retry():
    llm = FakeLLM("nope", json.dumps({"scores": {"clarity": 3}}))
    with pytest.raises(JudgeError, match="after 2 attempts"):
        LLMJudge(llm).judge("s", FACTS)


def test_llm_judge_on_the_mock_llm_matches_the_rule_judge():
    for item in ITEMS:
        a = LLMJudge(MockLLM()).judge(item["summary"], item["facts"])
        b = RuleJudge().judge(item["summary"], item["facts"])
        assert a.scores == b.scores, item["id"]


# --- the rule-based judge -----------------------------------------------------------------

GOOD_SUMMARY = (
    "Revenue dropped 11.5% on 2026-10-14 (27378.9 vs a baseline of 30954.06). The change is concentrated in "
    "EMEA card payments, and the pattern is consistent with a provider problem. Ask the Payments on-call to "
    "check the EMEA card provider."
)


def test_rule_judge_passes_a_clean_summary():
    v = RuleJudge().judge(GOOD_SUMMARY, FACTS)
    assert v.good, v.rationales


@pytest.mark.parametrize(
    "edit, criterion",
    [
        (("11.5%", "12%"), "faithfulness"),  # number not in facts
        (("EMEA card", "APAC card"), "faithfulness"),  # wrong segment
        (("dropped", "rose"), "faithfulness"),  # wrong direction
        (("Revenue dropped", "SELECT revenue dropped"), "clarity"),
        (("Ask the Payments on-call to check the EMEA card provider.", ""), "actionability"),
        (("Ask the Payments on-call to check the EMEA card provider.", "We should look into it."), "actionability"),
        (("consistent with", "definitely caused by"), "uncertainty"),
    ],
)
def test_rule_judge_fails_the_right_criterion(edit, criterion):
    v = RuleJudge().judge(GOOD_SUMMARY.replace(*edit), FACTS)
    assert not v.passed(criterion), v.rationales
    assert v.rationales[criterion] != "no issues found by the rules"


def test_rule_judge_wants_normal_band_language_on_a_no_anomaly_day():
    facts = {**FACTS, "status": "no_anomaly", "pct_change": -0.8, "root_cause": {}, "band_pct": 5.0}
    calm = "Revenue was 0.8% below baseline on 2026-10-14, within the normal band; no action is needed."
    alarmed = "Revenue fell 0.8% on 2026-10-14, a significant incident. Ask the Payments on-call to check it."
    assert RuleJudge().judge(calm, facts).passed("uncertainty")
    assert not RuleJudge().judge(alarmed, facts).passed("uncertainty")


def test_kappa():
    assert cohens_kappa([True, False, True, False], [True, False, True, False]) == 1.0
    assert cohens_kappa([True, True, False, False], [True, False, True, False]) == 0.0
    assert cohens_kappa([True, True], [True, True]) is None  # chance agreement is 1


# --- calibration set ----------------------------------------------------------------------


def test_calibration_set_is_balanced_and_covers_every_criterion():
    assert len(ITEMS) >= 12
    good = [i for i in ITEMS if i["label"] == "good"]
    assert 0.35 <= len(good) / len(ITEMS) <= 0.65
    for c in CRITERIA:
        assert sum(c in i["violates"] for i in ITEMS) >= 2, c
    for item in ITEMS:
        assert item["case"] in CASES, item["id"]


@pytest.mark.parametrize("item", ITEMS, ids=lambda i: i["id"])
def test_calibration_facts_match_an_actual_run(item, make_investigator):
    """Every item's facts are what the investigator really verified for its golden case."""
    case = CASES[item["case"]]
    result = make_investigator().run(AnomalyRequest(**case["request"]))
    facts = item["facts"]
    assert result.status.value == facts["status"]
    if result.finding is not None:
        assert facts_for(result) == facts
        return
    verifier = next(s.detail for s in result.trace if s.agent == "verifier")
    current, baseline, pct = (float(x) for x in re.findall(r"=(-?[\d.]+)", verifier))
    assert (current, baseline, pct) == (facts["current"], facts["baseline"], facts["pct_change"])
    assert round(current - baseline, 2) == facts["delta"]
    if "band_pct" in facts:
        assert f"±{facts['band_pct']}%" in (result.reason or "")


def test_rule_judge_meets_the_floor_and_ignores_labels():
    report = calibrate(RuleJudge(), ITEMS)
    assert report["agreement"] >= FLOOR
    assert all(m["agreement"] >= 0.8 for m in report["per_criterion"].values())
    flipped = [
        {**i, "label": "bad" if i["label"] == "good" else "good", "violates": [] if i["violates"] else ["clarity"]}
        for i in ITEMS
    ]
    again = calibrate(RuleJudge(), flipped)
    assert [r["judge"] for r in again["results"]] == [r["judge"] for r in report["results"]]


def test_committed_calibration_report_is_current():
    report = calibrate(RuleJudge(), ITEMS)
    assert (ROOT / "evals/JUDGE_CALIBRATION.md").read_text() == render_calibration(report, FLOOR), (
        "regenerate with `make judge-calibration`"
    )


def test_cli_judge_calibrate(tmp_path, capsys):
    args = ["--llm", "mock", "judge-calibrate", "--items", str(ITEMS_PATH), "--out", str(tmp_path)]
    assert cli.main(args) == 0
    assert (tmp_path / "JUDGE_CALIBRATION.md").exists()
    assert cli.main([*args, "--min-agreement", "1.0"]) == 1
    assert "below the 100% floor" in capsys.readouterr().out
    assert cli.main([*args, "--judge", "llm"]) == 0  # the LLM judge path, on the mock LLM
    assert (tmp_path / "JUDGE_CALIBRATION_llm-mock.md").exists()


# --- judging eval-run summaries -----------------------------------------------------------


def test_eval_rows_carry_summary_and_judge_verdict(make_investigator, tmp_path):
    report = run_evals(make_investigator(), ROOT / "evals/golden_cases.yaml", tmp_path, judge=RuleJudge())
    rows = {r["id"]: r for r in report["results"]}
    card = rows["card-outage-revenue"]
    assert card["summary"].startswith("revenue dropped 11.5%")
    assert set(card["judge"]["scores"]) == set(CRITERIA)
    assert rows["normal-day-revenue"]["summary"] is None and rows["normal-day-revenue"]["judge"] is None
    sj = report["summary_judge"]
    assert sj["judge"] == "rules" and sj["summaries"] == sum(r["summary"] is not None for r in report["results"])
    assert "Summary quality" in (tmp_path / "REPORT.md").read_text()


def test_eval_without_judge_still_records_summaries(make_investigator, tmp_path):
    report = run_evals(make_investigator(), ROOT / "evals/golden_cases.yaml", tmp_path)
    assert report["summary_judge"] is None
    assert all(r["judge"] is None for r in report["results"])
    assert any(r["summary"] for r in report["results"])
