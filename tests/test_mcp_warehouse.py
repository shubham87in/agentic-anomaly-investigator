"""Routing the investigator's queries through governed-text2sql-mcp (src/anomaly_investigator/mcp_warehouse.py).

Unit tests use a fake tool caller and need no extra packages. The integration tests run the real MCP
server in-process through the MCP SDK client (and over stdio when the server command is installed);
they are skipped unless ``pip install '.[mcp]'`` and governed-text2sql-mcp are installed.
"""

import importlib.util
import json
import shutil
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from anomaly_investigator import AnomalyRequest, Status
from anomaly_investigator.catalog import METRICS, ROLE_TABLES
from anomaly_investigator.llm import MockLLM
from anomaly_investigator.mcp_warehouse import (
    GovernedQueryRejected,
    MCPWarehouse,
    tool_result_json,
)
from anomaly_investigator.sql_guard import SQLRejected

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "integrations" / "text2sql_mcp"
OUTAGE = AnomalyRequest(question="Revenue dropped", metric="revenue", anomaly_date=date(2026, 10, 14))

# SQL a compromised model could write that the investigator's own (regex) guard lets through.
CARTESIAN = (
    "SELECT o.region AS segment, SUM(o.orders) AS current_value, SUM(s.signups) AS baseline_value "
    "FROM fct_orders_daily o, fct_signups_daily s GROUP BY o.region"
)
LOAD_EXTENSION = (
    "SELECT region AS segment, SUM(orders) AS current_value, load_extension('/tmp/evil.so') AS baseline_value "
    "FROM fct_orders_daily GROUP BY region"
)


def fake_server(warehouse, reject=None):
    """A tool caller shaped like governed-text2sql-mcp's run_sql, running on the test SQLite warehouse."""
    seen = []

    def call(name, args):
        assert name == "run_sql" and set(args) == {"sql"}
        seen.append(args["sql"])
        if reject and (rule := reject(args["sql"])):
            return {"error": f"Rejected: blocked by {rule}.", "guardrail": rule}
        sql = args["sql"] if "LIMIT" in args["sql"].upper() else args["sql"] + " LIMIT 500"
        return {"sql": sql, "rows": warehouse.query(sql), "ms": 0.1}

    call.seen = seen
    return call


# --- unit -------------------------------------------------------------------------------------------


def test_rows_come_back_and_every_call_is_recorded(warehouse):
    wh = MCPWarehouse(fake_server(warehouse))
    rows = wh.query("SELECT DISTINCT region AS v FROM fct_orders_daily")
    assert {r["v"] for r in rows} == {"NA", "EMEA", "APAC", "LATAM"}
    assert wh.calls[0].ran.endswith("LIMIT 500") and wh.calls[0].rows == 4


def test_server_rejection_raises_with_the_rule():
    wh = MCPWarehouse(lambda name, args: {"error": "Rejected: Not exposed to AI clients: users.", "guardrail": "table"})
    with pytest.raises(GovernedQueryRejected) as err:
        wh.query("SELECT * FROM users")
    assert isinstance(err.value, SQLRejected) and err.value.rule == "table"
    assert str(err.value) == "governed-text2sql-mcp rejected the query (table): Not exposed to AI clients: users."
    assert wh.calls[0].rejected_by == "table" and wh.calls[0].ran is None


@pytest.mark.parametrize(
    "result, rule",
    [({"clarification": {"question": "Which metric?"}}, "clarification"), ({"sql": "SELECT 1"}, "protocol")],
)
def test_anything_but_rows_fails_closed(result, rule):
    with pytest.raises(GovernedQueryRejected) as err:
        MCPWarehouse(lambda n, a: result).query("SELECT 1")
    assert err.value.rule == rule


def test_tool_result_json_reads_structured_then_text_and_raises_on_tool_errors():
    assert tool_result_json(SimpleNamespace(is_error=False, structured_content={"rows": []}, content=[])) == {
        "rows": []
    }
    text = SimpleNamespace(type="text", text=json.dumps({"rows": [{"a": 1}]}))
    assert tool_result_json(SimpleNamespace(is_error=False, structured_content=None, content=[text])) == {
        "rows": [{"a": 1}]
    }
    boom = SimpleNamespace(type="text", text="validation error")
    with pytest.raises(RuntimeError, match="validation error"):
        tool_result_json(SimpleNamespace(is_error=True, structured_content=None, content=[boom]))


def test_investigation_through_the_adapter_matches_the_direct_path(make_investigator, warehouse):
    direct = make_investigator().run(OUTAGE)
    inv = make_investigator()
    inv.wh = inv.verifier.wh = MCPWarehouse(fake_server(warehouse))
    routed = inv.run(OUTAGE)
    assert routed.status is direct.status is Status.COMPLETED
    assert routed.finding.root_cause == direct.finding.root_cause
    assert len(inv.wh.calls) > 5  # drill-down and verifier queries both went through the server


def test_server_rejection_fails_the_investigation_closed(make_investigator, warehouse):
    inv = make_investigator(MockLLM({"write_sql": lambda p: json.dumps({"sql": CARTESIAN})}))
    server = fake_server(warehouse, reject=lambda sql: "cost_cartesian" if "fct_signups_daily s" in sql else None)
    inv.wh = inv.verifier.wh = MCPWarehouse(server)
    result = inv.run(OUTAGE)
    assert result.status is Status.FAILED
    assert "governed-text2sql-mcp rejected the query (cost_cartesian)" in result.reason


def test_governance_yaml_exposes_exactly_the_catalog_tables_and_columns():
    """integrations/text2sql_mcp must stay in sync with catalog.py, or the server would refuse real queries."""
    doc = yaml.safe_load((PROJECT / "models" / "metrics" / "_metrics.yml").read_text())
    models = {m["name"]: m for m in doc["models"]}
    assert set(models) == {t for tables in ROLE_TABLES.values() for t in tables}
    for metric in METRICS.values():
        model = models[metric.table]
        assert model["config"]["access"] == "public" and model["config"]["meta"]["ai_enabled"] is True
        columns = {c["name"] for c in model["columns"]}
        assert {"date", metric.measure, *metric.dimensions} <= columns, metric.name
        assert not any(c.get("meta", {}).get("pii") for c in model["columns"])


# --- integration: the real server ------------------------------------------------------------------

needs_server = pytest.mark.skipif(
    importlib.util.find_spec("text2sql_mcp") is None or importlib.util.find_spec("mcp") is None,
    reason="pip install '.[mcp]' and governed-text2sql-mcp to run the MCP integration tests",
)


@pytest.fixture
def mcp_server(warehouse, tmp_path):
    """governed-text2sql-mcp in-process over the test warehouse, reached through the MCP SDK client."""
    from text2sql_mcp.server import create_server

    from anomaly_investigator.mcp_warehouse import MCPSession

    audit = tmp_path / "audit.jsonl"
    server, _ = create_server(PROJECT, warehouse.path, audit)
    session = MCPSession(server)
    yield MCPWarehouse(session.call_tool, _close=session.close), audit
    session.close()


def audit_entries(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@needs_server
def test_real_server_investigation_completes_and_is_audited(make_investigator, mcp_server):
    wh, audit = mcp_server
    inv = make_investigator()
    inv.wh = inv.verifier.wh = wh
    result = inv.run(OUTAGE)
    assert result.status is Status.COMPLETED
    assert result.finding.root_cause == {"region": "EMEA", "payment_method": "card"}
    entries = audit_entries(audit)
    assert len(entries) == len(wh.calls) > 5
    assert all(e["tool"] == "run_sql" and e["error"] is None and "LIMIT" in e["sql"] for e in entries)


@needs_server
@pytest.mark.parametrize("sql, rule", [(CARTESIAN, "cost_cartesian"), (LOAD_EXTENSION, "function")])
def test_real_server_stops_sql_the_local_guard_lets_through(make_investigator, mcp_server, sql, rule):
    from anomaly_investigator import sql_guard

    sql_guard.check(sql, ROLE_TABLES["analyst"])  # the investigator's own guard does not catch these
    wh, audit = mcp_server
    inv = make_investigator(MockLLM({"write_sql": lambda p: json.dumps({"sql": sql})}))
    inv.wh = inv.verifier.wh = wh
    result = inv.run(OUTAGE)
    assert result.status is Status.FAILED
    assert f"governed-text2sql-mcp rejected the query ({rule})" in result.reason
    rejected = [e for e in audit_entries(audit) if e["error"]]
    assert [e["guardrail"] for e in rejected] == [rule] and rejected[0]["sql"] is None  # never executed


@needs_server
@pytest.mark.skipif(shutil.which("governed-text2sql-mcp") is None, reason="server command not on PATH")
def test_stdio_subprocess(warehouse, tmp_path):
    from anomaly_investigator.mcp_warehouse import MCPSession, stdio_server

    session = MCPSession(stdio_server(warehouse.path, PROJECT, audit_dir=tmp_path))
    try:
        wh = MCPWarehouse(session.call_tool)
        assert {r["v"] for r in wh.query("SELECT DISTINCT source AS v FROM fct_signups_daily")} == {
            "organic",
            "paid_search",
            "referral",
            "social",
        }
        with pytest.raises(GovernedQueryRejected):
            wh.query("SELECT * FROM sqlite_master")
    finally:
        session.close()
    assert len(audit_entries(tmp_path / "data" / "audit.jsonl")) == 2
