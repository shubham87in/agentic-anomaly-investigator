"""Snowflake Cortex AI_COMPLETE provider, tested with a fake DB-API connection (no Snowflake)."""

import json
from datetime import date

import pytest

from anomaly_investigator import cortex, telemetry
from anomaly_investigator.cortex import CortexLLM, build_prompt, parse_response
from anomaly_investigator.llm import MockLLM, Usage, make_llm, missing_key, parse_spec
from anomaly_investigator.models import AnomalyRequest, Status

OUTAGE = AnomalyRequest(question="Revenue dropped", metric="revenue", anomaly_date=date(2026, 10, 14))

PAYLOAD = {"question": "Why did revenue drop on 2026-10-14?", "metrics": ["revenue"]}
ENVS = ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_CORTEX_ROLE", "CORTEX_MODEL")


@pytest.fixture(autouse=True)
def no_snowflake_env(monkeypatch):
    for env in ENVS:
        monkeypatch.delenv(env, raising=False)


def details(text: str, prompt_tokens: int = 50, completion_tokens: int = 7) -> str:
    """The JSON string AI_COMPLETE(..., show_details => TRUE) returns."""
    return json.dumps(
        {
            "choices": [{"messages": text}],
            "created": 1765700000,
            "model": "claude-sonnet-4-5",
            "usage": {
                "completion_tokens": completion_tokens,
                "prompt_tokens": prompt_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
    )


class FakeCursor:
    def __init__(self, con: "FakeConnection") -> None:
        self.con = con
        self.closed = False

    def execute(self, sql, params=None):
        self.con.executed.append((sql, params))
        reply = self.con.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        self._row = reply

    def fetchone(self):
        return self._row

    def close(self):
        self.closed = True
        self.con.closed_cursors += 1


class FakeConnection:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.executed: list[tuple[str, tuple]] = []
        self.closed_cursors = 0

    def cursor(self):
        return FakeCursor(self)


def test_complete_binds_model_and_prompt_and_records_usage():
    con = FakeConnection((details('{"ok": true}', 120, 15),))
    llm = CortexLLM("claude-sonnet-4-5", connection=con)
    assert llm.complete("clarify", "You clarify.", PAYLOAD) == '{"ok": true}'
    sql, params = con.executed[0]
    assert "AI_COMPLETE(model => %s, prompt => %s" in sql
    assert "'temperature': 0.0, 'max_tokens': 2000" in sql and "show_details => TRUE" in sql
    assert params == ("claude-sonnet-4-5", build_prompt("You clarify.", PAYLOAD))
    assert llm.last_usage == Usage(120, 15)
    assert llm.name == "cortex:claude-sonnet-4-5"
    assert con.closed_cursors == 1


def test_prompt_puts_system_first_then_the_json_payload():
    prompt = build_prompt("You clarify.", PAYLOAD)
    assert prompt.startswith("You clarify.\n\n<input>\n")
    body = prompt.split("<input>\n", 1)[1].rsplit("\n</input>", 1)[0]
    assert json.loads(body) == PAYLOAD


def test_hostile_prompt_text_is_never_formatted_into_the_sql():
    con = FakeConnection((details("{}"),))
    llm = CortexLLM(connection=con)
    evil = {"question": "'); DROP TABLE fct_orders_daily; --"}
    llm.complete("clarify", "sys", evil)
    sql, params = con.executed[0]
    assert "DROP TABLE" not in sql and "DROP TABLE" in params[1]
    assert sql == llm.sql  # the statement text is fixed at construction


def test_only_numbers_are_formatted_into_the_sql():
    llm = CortexLLM("m", connection=FakeConnection(), temperature=0.2, max_tokens=512)
    assert "'temperature': 0.2, 'max_tokens': 512" in llm.sql
    with pytest.raises(ValueError):
        CortexLLM("m", connection=FakeConnection(), max_tokens="1); DROP TABLE x; --")  # type: ignore[arg-type]


def test_parse_response_shapes():
    assert parse_response(details("hi", 3, 1)) == ("hi", Usage(3, 1))
    assert parse_response({"choices": [{"messages": "hi"}]}) == ("hi", Usage())  # already-parsed VARIANT
    assert parse_response("plain reply, not JSON") == ("plain reply, not JSON", Usage())
    assert parse_response('"a JSON string"') == ("a JSON string", Usage())
    assert parse_response({"choices": [{"message": {"content": "chat"}}]})[0] == "chat"


def test_usage_resets_when_a_call_fails():
    con = FakeConnection((details("{}", 10, 2),), Exception("Model not available in region"))
    llm = CortexLLM(connection=con)
    llm.complete("plan", "s", PAYLOAD)
    assert llm.last_usage == Usage(10, 2)
    with pytest.raises(RuntimeError, match="not available in region"):
        llm.complete("plan", "s", PAYLOAD)
    assert llm.last_usage == Usage()
    assert con.closed_cursors == 2  # cursor closed on the failure path too


def test_no_row_is_an_error():
    llm = CortexLLM(connection=FakeConnection(None))
    with pytest.raises(RuntimeError, match="no row"):
        llm.complete("plan", "s", PAYLOAD)


def test_spec_env_and_default_model(monkeypatch):
    assert parse_spec("cortex") == ("cortex", None)
    assert parse_spec("Cortex:mistral-large2") == ("cortex", "mistral-large2")
    assert missing_key("cortex") == "SNOWFLAKE_ACCOUNT and SNOWFLAKE_USER"
    with pytest.raises(RuntimeError, match="SNOWFLAKE_ACCOUNT"):
        make_llm("cortex")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "acme-xy12345")
    monkeypatch.setenv("SNOWFLAKE_USER", "agent")
    assert missing_key("cortex:llama3.1-70b") is None
    assert CortexLLM(connection=FakeConnection()).model == cortex.DEFAULT_MODEL
    monkeypatch.setenv("CORTEX_MODEL", "mistral-large2")
    assert CortexLLM(connection=FakeConnection()).model == "mistral-large2"


def test_make_llm_connects_with_the_cortex_role(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "acme-xy12345")
    monkeypatch.setenv("SNOWFLAKE_USER", "agent")
    monkeypatch.setenv("SNOWFLAKE_CORTEX_ROLE", "CORTEX_AGENT")
    seen = {}

    def fake_connect(role=None):
        seen["role"] = role
        return FakeConnection()

    monkeypatch.setattr("anomaly_investigator.warehouse.connect_snowflake", fake_connect)
    llm = make_llm("cortex:claude-sonnet-4-5")
    assert llm.name == "cortex:claude-sonnet-4-5" and seen["role"] == "CORTEX_AGENT"


def test_telemetry_provider_name():
    assert telemetry.provider_name("cortex:claude-sonnet-4-5") == "snowflake.cortex"


class ReplayCortex(FakeConnection):
    """A fake Cortex that answers each prompt with the mock's policy, wrapped as AI_COMPLETE details."""

    def __init__(self) -> None:
        super().__init__()
        self.mock = MockLLM()

    def cursor(self):
        con = self

        class _Cur(FakeCursor):
            def execute(self, sql, params=None):
                con.executed.append((sql, params))
                prompt = params[1]
                system, _, rest = prompt.partition("\n\n<input>\n")
                payload = json.loads(rest.rsplit("\n</input>", 1)[0])
                task = con.task_for(system)
                self._row = (details(con.mock.complete(task, system, payload)),)

        return _Cur(self)

    @staticmethod
    def task_for(system: str) -> str:
        from anomaly_investigator import agents

        prompts = {
            "clarify": agents.CLARIFY_SYSTEM,
            "plan": agents.PLAN_SYSTEM,
            "write_sql": agents.SQL_SYSTEM.split("{dialect}")[0],
            "summarize": agents.SUMMARY_SYSTEM,
        }
        for task, prompt in prompts.items():
            if system.startswith(prompt):
                return task
        raise AssertionError(f"unknown system prompt: {system[:60]!r}")


def test_end_to_end_investigation_through_cortex(make_investigator):
    """The whole agent loop runs over the Cortex provider: every model call is one AI_COMPLETE statement."""
    con = ReplayCortex()
    llm = CortexLLM("claude-sonnet-4-5", connection=con)
    result = make_investigator(llm).run(OUTAGE)
    assert result.status is Status.COMPLETED
    assert result.finding is not None and result.finding.root_cause == {"region": "EMEA", "payment_method": "card"}
    assert len(con.executed) >= 4 and all("AI_COMPLETE" in sql for sql, _ in con.executed)
    assert llm.last_usage == Usage(50, 7)
