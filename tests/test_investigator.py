import json
from datetime import date
from pathlib import Path

from anomaly_investigator import AnomalyRequest, Status
from anomaly_investigator.agents import unsupported_numbers
from anomaly_investigator.evals import run_evals
from anomaly_investigator.llm import MockLLM
from anomaly_investigator.memory import CaseMemory

ROOT = Path(__file__).resolve().parents[1]
OUTAGE = AnomalyRequest(question="Revenue dropped", metric="revenue", anomaly_date=date(2026, 10, 14))


def test_finds_injected_root_cause_and_verifies_it(make_investigator):
    result = make_investigator().run(OUTAGE)
    assert result.status is Status.COMPLETED
    assert result.finding.root_cause == {"region": "EMEA", "payment_method": "card"}
    assert result.finding.verified
    assert "EMEA" in result.summary


def test_sql_writer_repairs_rejected_sql(make_investigator):
    from anomaly_investigator.llm import _write_sql

    attempts = {"n": 0}

    def flaky(payload):
        attempts["n"] += 1
        if payload["previous_error"] is None:
            return json.dumps({"sql": "DELETE FROM fct_orders_daily"})
        return _write_sql(payload)

    result = make_investigator(MockLLM({"write_sql": flaky})).run(OUTAGE)
    assert result.status is Status.COMPLETED
    assert attempts["n"] > 1


def test_persistently_unsafe_sql_fails_closed(make_investigator):
    llm = MockLLM({"write_sql": lambda p: json.dumps({"sql": "DROP TABLE fct_orders_daily"})})
    result = make_investigator(llm).run(OUTAGE)
    assert result.status is Status.FAILED
    assert "Could not produce safe SQL" in result.reason


def test_hallucinated_number_in_summary_goes_to_human(make_investigator):
    llm = MockLLM({"summarize": lambda p: "Revenue fell 42% because of EMEA card payments."})
    result = make_investigator(llm).run(OUTAGE)
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "unsupported numbers" in result.reason


def test_eval_gate_blocks_publishing_without_a_passing_report(make_investigator, tmp_path):
    report = tmp_path / "latest.json"
    report.write_text(json.dumps({"accuracy": 0.8}))
    result = make_investigator(eval_gate=0.9, eval_report=report).run(OUTAGE)
    assert result.status is Status.NEEDS_HUMAN_REVIEW
    assert "below the 90% publish gate" in result.reason


def test_memory_records_completed_cases_and_reorders_plan(make_investigator):
    inv = make_investigator()
    inv.memory = CaseMemory()
    inv.run(AnomalyRequest(question="x", metric="dau", anomaly_date=date(2026, 11, 18)))
    assert inv.memory.similar("dau")
    assert inv.memory.dimension_priors("dau")[0] in {"client_version", "product"}


def test_unsupported_numbers_ignores_dates_and_allows_fact_numbers():
    facts = {"pct_change": -11.5, "root_cause": {"client_version": "5.2"}}
    assert unsupported_numbers("Down 11.5% on 2026-10-14 for 5.2", facts) == []
    assert unsupported_numbers("Down 12% overall", facts) == ["12"]


def test_golden_suite_meets_gate(make_investigator, tmp_path):
    report = run_evals(make_investigator(), ROOT / "evals/golden_cases.yaml", tmp_path)
    assert report["accuracy"] >= 0.9, report["results"]
