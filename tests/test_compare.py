"""Model-comparison runner: metering, percentiles, pricing, statuses and the files it writes."""

import json
import shutil
from pathlib import Path

import pytest

from anomaly_investigator import cli, compare
from anomaly_investigator.compare import MeteredLLM, load_prices, percentile, render_markdown, run_cost, run_model
from anomaly_investigator.evals import load_cases
from anomaly_investigator.llm import AnthropicLLM, MockLLM, Usage

ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = ROOT / "evals/golden_cases.yaml"
PRICES_PATH = ROOT / "evals/prices.yaml"
CASES = load_cases(CASES_PATH)
SIBLING_ENTRIES = {
    "mock",
    "anthropic:claude-opus-5-5",
    "anthropic:claude-sonnet-5-5",
    "anthropic:claude-haiku-4-5",
    "openai:gpt-5",
    "openai:gpt-5-mini",
    "gemini:gemini-2.5-pro",
    "gemini:gemini-2.5-flash",
}


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for env in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(env, raising=False)


class UsageMock:
    """The mock's answers, but reporting fixed token usage like a real provider."""

    def __init__(self, name="anthropic:claude-haiku-4-5", usage=None):
        self.name = name
        self.inner = MockLLM()
        self.usage = usage or Usage(1000, 100)
        self.last_usage = Usage()

    def complete(self, task, system, payload):
        self.last_usage = self.usage
        return self.inner.complete(task, system, payload)


def test_percentile_nearest_rank():
    values = [float(v) for v in range(1, 21)]  # 1..20
    assert percentile(values, 50) == 10.0
    assert percentile(values, 95) == 19.0
    assert percentile([7.0], 95) == 7.0
    assert percentile([3.0, 1.0, 2.0], 50) == 2.0
    with pytest.raises(ValueError):
        percentile([], 50)


def test_metered_llm_times_calls_and_sums_usage():
    m = MeteredLLM(UsageMock(usage=Usage(10, 3)))
    for _ in range(4):
        m.complete("plan", "s", {"memory_priors": [], "sop_dimensions": ["region"]})
    assert m.name == "anthropic:claude-haiku-4-5"
    assert (m.input_tokens, m.output_tokens, len(m.latencies_ms)) == (40, 12, 4)
    assert all(ms >= 0 for ms in m.latencies_ms)


def test_metered_llm_records_failed_calls_without_stale_usage():
    def boom(url, body, headers):
        raise OSError("timeout")

    m = MeteredLLM(AnthropicLLM(api_key="k", transport=boom))
    with pytest.raises(OSError):
        m.complete("clarify", "s", {})
    assert len(m.latencies_ms) == 1 and m.input_tokens == m.output_tokens == 0


def test_price_table_matches_the_sibling_repo_and_is_marked_for_review():
    text = PRICES_PATH.read_text()
    assert "MAINTAINED BY HAND" in text and "never verified" in text
    prices = load_prices(PRICES_PATH)
    assert set(prices) == SIBLING_ENTRIES
    assert prices["mock"]["input_per_mtok"] == prices["mock"]["output_per_mtok"] == 0
    assert all(p["status"] == "verify" for k, p in prices.items() if k != "mock")


def test_run_cost():
    prices = {"openai:gpt-5": {"input_per_mtok": 1.25, "output_per_mtok": 10.0, "status": "verify"}}
    assert run_cost("mock", 0, 0, prices) == {"usd": 0.0, "basis": "mock: no API calls"}
    assert run_cost("openai:gpt-5", 2_000_000, 100_000, prices) == {"usd": 3.5, "basis": "prices.yaml (verify)"}
    missing = run_cost("gemini:gemini-3", 10, 10, prices)
    assert missing["usd"] is None and "no price" in missing["basis"]


def _factory(warehouse):
    from anomaly_investigator import Investigator
    from anomaly_investigator.sops import load_sops

    return lambda llm: Investigator(llm, warehouse, load_sops(ROOT / "sops"))


def test_mock_run_has_numbers_and_no_cost(warehouse):
    m = run_model("mock", _factory(warehouse), CASES, load_prices(PRICES_PATH))
    assert m["status"] == "run" and m["model"] == "mock"
    assert m["cases"] == len(CASES) and m["accuracy"] == 1.0 and m["case_errors"] == 0
    assert m["cost"] == {"usd": 0.0, "basis": "mock: no API calls"}
    assert m["input_tokens"] == m["output_tokens"] == 0
    assert m["latency_ms"]["calls"] > len(CASES) // 2  # several model calls per investigation
    assert m["latency_ms"]["p50"] <= m["latency_ms"]["p95"]
    assert m["summary_judge"]["judge"] == "rules" and m["summary_judge"]["summaries"] > 0


def test_skipped_models_get_no_numbers(warehouse):
    for spec, env in [("anthropic:claude-opus-5-5", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY")]:
        m = run_model(spec, _factory(warehouse), CASES, {})
        assert m["status"] == "skipped" and env in m["reason"]
        assert set(m) == {"model", "status", "reason"}


def test_real_provider_run_is_priced_from_its_usage(warehouse, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(compare, "make_llm", lambda spec: UsageMock(name=spec))
    m = run_model("anthropic:claude-haiku-4-5", _factory(warehouse), CASES[:5], load_prices(PRICES_PATH))
    calls = m["latency_ms"]["calls"]
    assert m["status"] == "run" and (m["input_tokens"], m["output_tokens"]) == (1000 * calls, 100 * calls)
    expected = 1000 * calls / 1e6 * 1.00 + 100 * calls / 1e6 * 5.00
    assert m["cost"] == {"usd": round(expected, 6), "basis": "prices.yaml (verify)"}


def test_provider_failing_every_call_is_an_error_not_a_score(warehouse, monkeypatch):
    def boom(url, body, headers):
        raise OSError("HTTP Error 401: Unauthorized")

    monkeypatch.setenv("OPENAI_API_KEY", "bad")
    monkeypatch.setattr(compare, "make_llm", lambda spec: AnthropicLLM(api_key="bad", transport=boom))
    m = run_model("openai:gpt-5", _factory(warehouse), CASES[:5], {})
    assert m["status"] == "error" and "401" in m["reason"] and "accuracy" not in m


def test_render_markdown_lists_skipped_models_without_numbers(warehouse):
    report = compare.compare(["mock", "openai:gpt-5"], _factory(warehouse), CASES_PATH, PRICES_PATH)
    md = render_markdown(report)
    assert "| `mock` | run | 100% (35/35) |" in md and "$0.0000 (mock)" in md
    skipped = next(line for line in md.splitlines() if line.startswith("| `openai:gpt-5`"))
    assert "skipped: no key (OPENAI_API_KEY not set)" in skipped and "$" not in skipped and "%" not in skipped
    assert "Summary quality (rule-based judge, informational, not gated)" in md
    assert report["golden_sha256"] and report["cases"] == len(CASES)


def test_cli_compare_writes_only_its_own_files(warehouse, tmp_path, monkeypatch, capsys):
    shutil.copytree(ROOT / "sops", tmp_path / "sops")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DB", warehouse.path)
    args = ["compare", "--models", "mock,anthropic:claude-sonnet-5-5", "--cases", str(CASES_PATH)]
    assert cli.main([*args, "--prices", str(PRICES_PATH), "--out", "evals"]) == 0
    assert sorted(p.name for p in (tmp_path / "evals").iterdir()) == ["COMPARISON.md", "comparison.json"]
    data = json.loads((tmp_path / "evals/comparison.json").read_text())
    assert [m["status"] for m in data["models"]] == ["run", "skipped"]
    out = capsys.readouterr().out
    assert "mock: accuracy 100%" in out and "skipped: no key (ANTHROPIC_API_KEY not set)" in out


def test_cli_compare_fails_on_an_unknown_provider(warehouse, tmp_path, monkeypatch, capsys):
    shutil.copytree(ROOT / "sops", tmp_path / "sops")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DB", warehouse.path)
    args = ["compare", "--models", "mock,llama:3", "--cases", str(CASES_PATH), "--prices", str(PRICES_PATH)]
    assert cli.main([*args, "--out", str(tmp_path / "o")]) == 1
    assert "llama:3: error: ValueError" in capsys.readouterr().out
