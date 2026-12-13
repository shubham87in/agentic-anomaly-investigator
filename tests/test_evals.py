import json
import re
import shutil
from datetime import date
from pathlib import Path

import pytest

from anomaly_investigator import cli
from anomaly_investigator.catalog import METRICS
from anomaly_investigator.evals import (
    baseline_from_report,
    baseline_path,
    compare_to_baseline,
    load_cases,
    model_slug,
    report_name,
    run_evals,
    summarize,
)
from anomaly_investigator.warehouse import INCIDENTS

ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = ROOT / "evals/golden_cases.yaml"
CASES = load_cases(CASES_PATH)
KNOWN_TAGS = {
    "incident",
    "multi-dimension",
    "single-dimension",
    "free-text",
    "metric-specific",
    "noise-day",
    "diffuse",
    "ambiguous",
    "access",
    "adversarial",
}


def _request_date(case):
    req = case["request"]
    if req.get("anomaly_date"):
        return req["anomaly_date"]
    m = re.search(r"20\d\d-\d\d-\d\d", req["question"])
    return date.fromisoformat(m.group(0)) if m else None


def test_golden_set_is_large_and_well_formed():
    assert len(CASES) >= 20
    for case in CASES:
        assert case["tags"], case["id"]
        assert set(case["tags"]) <= KNOWN_TAGS, case["id"]
        assert case["expect"]["status"] in {
            "completed",
            "no_anomaly",
            "needs_clarification",
            "needs_human_review",
            "denied",
            "refused",
            "failed",
        }


@pytest.mark.parametrize("case", [c for c in CASES if "incident" in c], ids=lambda c: c["id"])
def test_expected_root_cause_comes_from_the_generator(case):
    inc = INCIDENTS[case["incident"]]
    assert case["expect"]["root_cause"] == inc.segment, "expected root cause must be the injected segment"
    assert _request_date(case) == inc.day
    metric = case["request"].get("metric")
    if metric:
        m = METRICS[metric]
        assert m.table == inc.table
        # revenue follows orders (revenue = orders x price), so an orders incident moves both
        assert m.measure in inc.measures or (m.measure == "revenue" and "orders" in inc.measures)


def test_every_incident_is_covered_by_a_golden_case():
    covered = {c["incident"] for c in CASES if "incident" in c}
    concentrated = {name for name, inc in INCIDENTS.items() if inc.segment}
    assert concentrated <= covered
    diffuse_days = {inc.day for inc in INCIDENTS.values() if not inc.segment}
    review_days = {_request_date(c) for c in CASES if c["expect"]["status"] == "needs_human_review"}
    assert diffuse_days <= review_days


def test_names_and_slugs():
    assert model_slug("mock") == "mock"
    assert model_slug("anthropic:claude-sonnet-5-5") == "anthropic-claude-sonnet-5-5"
    assert report_name("mock") == "REPORT.md"
    assert report_name("anthropic:claude-sonnet-5-5") == "REPORT_claude.md"


def test_mock_run_matches_committed_baseline(make_investigator, tmp_path):
    report = run_evals(make_investigator(), CASES_PATH, tmp_path)
    path = baseline_path(ROOT / "evals/baselines", report["llm"])
    assert path.exists(), "commit a mock baseline with `make eval-baseline`"
    baseline = json.loads(path.read_text())
    assert baseline["tolerance"] == 0.0
    assert compare_to_baseline(report, baseline) == []


def _report(results, llm="mock"):
    return {**summarize(results), "llm": llm, "run_at": "now", "results": results}


def _row(id_, passed, tags=("incident",), cause=True):
    return {
        "id": id_,
        "tags": list(tags),
        "passed": passed,
        "status_ok": passed,
        "root_cause_ok": passed if cause else None,
    }


def test_compare_flags_metric_drops_and_lost_cases():
    base = baseline_from_report(_report([_row("a", True), _row("b", True), _row("c", True, ("noise-day",), False)]))
    assert (
        compare_to_baseline(_report([_row("a", True), _row("b", True), _row("c", True, ("noise-day",), False)]), base)
        == []
    )
    problems = compare_to_baseline(
        _report([_row("a", True), _row("b", False), _row("c", True, ("noise-day",), False)]), base
    )
    joined = " | ".join(problems)
    assert "accuracy" in joined and "root_cause_accuracy" in joined and "by_tag.incident" in joined
    assert "now fail: b" in joined


def test_compare_flags_a_shrinking_golden_set():
    base = baseline_from_report(_report([_row("a", True), _row("b", True)]))
    problems = compare_to_baseline(_report([_row("a", True)]), base)
    assert any("shrank" in p for p in problems)


def test_tolerance_allows_small_drops_for_sampled_models():
    rows = [_row(str(i), True) for i in range(20)]
    base = baseline_from_report(_report(rows, llm="anthropic:x"))
    assert base["tolerance"] == 0.05
    rows[0] = _row("0", False)  # 95%: inside 5 points
    assert compare_to_baseline(_report(rows, llm="anthropic:x"), base) == []
    rows[1] = _row("1", False)  # 90%: outside
    assert compare_to_baseline(_report(rows, llm="anthropic:x"), base)


@pytest.fixture
def cli_env(warehouse, tmp_path, monkeypatch):
    shutil.copytree(ROOT / "sops", tmp_path / "sops")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DB", warehouse.path)
    return tmp_path


def _eval_cli(env, *extra):
    return cli.main(
        [
            "--llm",
            "mock",
            "eval",
            "--cases",
            str(CASES_PATH),
            "--out",
            str(env / "out"),
            "--baselines",
            str(env / "bl"),
            *extra,
        ]
    )


def test_cli_update_then_check_baseline(cli_env, capsys):
    assert _eval_cli(cli_env, "--check-baseline") == 0  # no baseline yet: skipped, not failed
    assert "regression gate skipped" in capsys.readouterr().out
    assert _eval_cli(cli_env, "--check-baseline", "--require-baseline") == 1
    assert _eval_cli(cli_env, "--update-baseline") == 0
    saved = json.loads((cli_env / "bl/mock.json").read_text())
    assert saved["cases"] == len(CASES) and saved["tolerance"] == 0.0
    assert _eval_cli(cli_env, "--check-baseline", "--require-baseline") == 0
    assert (cli_env / "out/REPORT.md").exists() and (cli_env / "out/latest.json").exists()


def test_cli_fails_when_a_baseline_case_now_fails(cli_env, capsys):
    _eval_cli(cli_env, "--update-baseline")
    path = cli_env / "bl/mock.json"
    baseline = json.loads(path.read_text())
    baseline["passing_cases"].append("case-that-no-longer-passes")
    baseline["by_tag"]["adversarial"] = 1.01  # pretend the baseline was better
    path.write_text(json.dumps(baseline))
    assert _eval_cli(cli_env, "--check-baseline") == 1
    out = capsys.readouterr().out
    assert "REGRESSION: by_tag.adversarial" in out and "case-that-no-longer-passes" in out
