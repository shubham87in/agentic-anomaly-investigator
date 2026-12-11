import json
from datetime import date

import pytest

from anomaly_investigator import AnomalyRequest, Status
from anomaly_investigator.llm import MockLLM, _summarize
from anomaly_investigator.models import Finding
from anomaly_investigator.output_guardrails import (
    OutputGuardrailConfig,
    check_clarification_quality,
    check_summary_quality,
    groundedness_problems,
    redact,
)

OUTAGE = AnomalyRequest(question="Revenue dropped", metric="revenue", anomaly_date=date(2026, 10, 14))
D = date(2026, 10, 14)
BASELINE = [date(2026, 10, 7), date(2026, 9, 30), date(2026, 9, 23), date(2026, 9, 16)]
VOCAB = {
    "region": {"NA", "EMEA", "APAC", "LATAM"},
    "product": {"core", "assistant", "analytics"},
    "payment_method": {"card", "invoice", "paypal"},
    "channel": {"web", "sales", "partner"},
}
FINDING = Finding(
    metric="revenue",
    anomaly_date=D,
    current=27378.9,
    baseline=30954.06,
    delta=-3575.16,
    pct_change=-11.5,
    root_cause={"region": "EMEA", "payment_method": "card"},
    path=[],
    explained_share=1.02,
    verified=True,
    checks=[],
)
GOOD = (
    "revenue dropped 11.5% on 2026-10-14 (27378.9 vs a baseline of 30954.06). The entire change comes from "
    "region = EMEA and payment_method = card; other segments moved slightly the other way."
)


def _summary(text):
    return MockLLM({"summarize": lambda p: text})


# --- PII and secrets --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Contact jane.doe@nimbus.example.com for details", "email"),
        ("Call the on-call at +1 415-555-0134", "phone"),
        ("Call (415) 555-0134", "phone"),
        ("Customer card 4111 1111 1111 1111 failed", "card_number"),
        ("SSN 123-45-6789 appeared in the logs", "ssn"),
        ("Traffic came from 192.168.10.24", "ip_address"),
        ("Key sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx was used", "anthropic_key"),
        ("Key sk-proj-AbCdEfGhIjKlMnOpQrStUvWx was used", "openai_key"),
        ("AWS key AKIAIOSFODNN7EXAMPLE leaked", "aws_access_key"),
        ("token ghp_" + "a" * 36, "github_token"),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "jwt"),
        ("the warehouse password=hunter2!", "credential"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "private_key"),
    ],
)
def test_redact_finds_each_kind(text, kind):
    clean, kinds = redact(text)
    assert kind in kinds
    assert f"[REDACTED:{kind}]" in clean


def test_redact_leaves_normal_summaries_alone():
    assert redact(GOOD) == (GOOD, [])
    # a 16-digit number that fails the Luhn check is not treated as a card
    assert redact("batch 1234 5678 9012 3456 loaded")[1] == []


def test_summary_with_pii_is_redacted_and_sent_to_review(make_investigator):
    result = make_investigator(_summary(GOOD + " Questions: ops.lead@nimbus.example.com")).run(OUTAGE)
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "ops.lead@" not in result.summary and "[REDACTED:email]" in result.summary
    assert "redacted" in result.reason
    pii = next(c for c in result.guardrails if c.check == "pii_secrets")
    assert not pii.passed and pii.action == "redact"


def test_secret_in_clarifying_question_is_redacted(make_investigator):
    leak = json.dumps({"ok": False, "question": "Which metric? (debug: api_key=sk-ant-api03-AbCdEfGhIjKlMnOpQrSt)"})
    result = make_investigator(MockLLM({"clarify": lambda p: leak})).run(AnomalyRequest(question="numbers look off"))
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "sk-ant" not in result.clarification


# --- groundedness -----------------------------------------------------------------------------


def _problems(text):
    return groundedness_problems(text, FINDING, VOCAB, [D, *BASELINE])


def test_grounded_summary_passes():
    assert _problems(GOOD) == []
    assert _problems("Revenue fell on October 14th, driven by card payments in EMEA.") == []


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("Revenue fell because of APAC card payments.", "region=APAC"),
        ("Revenue fell; the partner channel drove it.", "channel=partner"),
        ("Most of the loss came from invoice payments in EMEA.", "payment_method=invoice"),
        ("The drop is in region = Germany.", "region=Germany"),
        ("Revenue dropped on 2026-10-15 in EMEA.", "date 2026-10-15"),
        ("Revenue dropped on October 21 in EMEA.", "date 2026-10-21"),
    ],
)
def test_ungrounded_entities_are_flagged(text, problem):
    assert problem in _problems(text)


def test_common_words_are_not_mistaken_for_dimension_values():
    # "sales" is also a channel value, and "core" a product; neither is used as one here.
    assert _problems("Sales were weak and the core issue was EMEA card payments on 2026-10-14.") == []


def test_ungrounded_summary_goes_to_review(make_investigator):
    text = GOOD.replace("other segments moved slightly the other way", "APAC was also hit")
    result = make_investigator(_summary(text)).run(OUTAGE)
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "region=APAC" in result.reason
    assert any(s.agent == "output_guard" and "groundedness=REVIEW" in s.detail for s in result.trace)


# --- refusal quality ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["", "I'm sorry, but I can't help with that request.", "As an AI language model, I cannot provide analysis."],
)
def test_refusal_or_empty_summary_fails(text):
    assert not check_summary_quality(text, OutputGuardrailConfig()).passed


def test_refusal_summary_goes_to_review(make_investigator):
    result = make_investigator(_summary("I'm sorry, I cannot help with that.")).run(OUTAGE)
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "refusal or assistant boilerplate" in result.reason


@pytest.mark.parametrize(
    ("question", "problem"),
    [
        ("Please clarify.", "not phrased as a question"),
        ("Which metric " + "and which segment " * 30 + "?", "limit 300"),
        ("I'm sorry, I can't help with that. What do you mean?", "boilerplate"),
    ],
)
def test_clarification_quality(question, problem):
    check = check_clarification_quality(question, OutputGuardrailConfig())
    assert not check.passed and problem in check.detail
    assert check_clarification_quality("Which metric and date should I investigate?", OutputGuardrailConfig()).passed


def test_bad_clarification_goes_to_review(make_investigator):
    llm = MockLLM({"clarify": lambda p: json.dumps({"ok": False, "question": "Unclear."})})
    result = make_investigator(llm).run(AnomalyRequest(question="numbers look off"))
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "not phrased as a question" in result.reason


def test_good_clarification_still_asks(make_investigator):
    result = make_investigator().run(AnomalyRequest(question="Something is off with the numbers"))
    assert result.status is Status.NEEDS_CLARIFICATION
    assert all(c.passed for c in result.guardrails)


# --- wiring ---------------------------------------------------------------------------------


def test_clean_run_records_each_output_check(make_investigator):
    result = make_investigator().run(OUTAGE)
    assert result.status is Status.COMPLETED
    assert {c.check for c in result.guardrails if c.stage == "output"} == {"pii_secrets", "groundedness", "refusal_quality"}
    assert all(c.passed for c in result.guardrails)
    assert "[REDACTED" not in result.summary


@pytest.mark.parametrize(
    ("switch", "text"),
    [
        ("pii_secrets", GOOD + " Questions: ops.lead@nimbus.example.com"),
        ("groundedness", GOOD.replace("other segments moved slightly the other way", "APAC was also hit")),
        ("refusal_quality", "I'm sorry, I cannot help with that."),
    ],
)
def test_each_check_can_be_disabled(make_investigator, switch, text):
    cfg = OutputGuardrailConfig(**{switch: False})
    result = make_investigator(_summary(text), output_guardrails=cfg).run(OUTAGE)
    assert result.status is Status.COMPLETED, result.reason
    assert next(c for c in result.guardrails if c.check == switch).action == "disabled"


def test_mock_summaries_for_every_incident_are_grounded(make_investigator):
    requests = [
        AnomalyRequest(question="x", metric="revenue", anomaly_date=date(2026, 11, 3)),
        AnomalyRequest(question="x", metric="signups", anomaly_date=date(2026, 10, 27)),
        AnomalyRequest(question="x", metric="dau", anomaly_date=date(2026, 11, 18)),
    ]
    for req in requests:
        result = make_investigator(MockLLM({"summarize": _summarize})).run(req)
        assert result.status is Status.COMPLETED, result.reason
