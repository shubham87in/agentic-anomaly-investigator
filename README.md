# Agentic Anomaly Investigator

**A multi-agent system that explains *why* a business metric moved, and refuses to answer when it can't prove it.**

An analyst asks *"Why did sales look weird on 2026-10-14?"*. A supervisor agent clarifies the question, checks permissions, pulls the right runbook (SOP) and similar past cases, plans a drill-down, has a SQL agent write queries that pass through a guardrail, and then has **code** (not the model) recompute every number twice before a summary is published.

This is an open, synthetic-data rebuild of a pattern I built in production: agentic anomaly investigation that cut time-to-root-cause from 1–2 hours to 10–15 minutes. No employer code or data is used here.

```text
$ investigate ask "Why did sales look weird on 2026-10-14?"
Status: completed
Summary: revenue dropped 11.5% on 2026-10-14 (27378.9 vs a baseline of 30954.06). The entire change
comes from region = EMEA and payment_method = card; other segments moved slightly the other way.
Both independent recomputations agree.
Root cause: {"region": "EMEA", "payment_method": "card"}
```

## Architecture

```mermaid
flowchart TD
    U[Analyst question] --> S{{Supervisor<br/>state, budget, stop rules}}
    S --> C[Clarifier · LLM<br/>free text → metric + date]
    S --> A[Authorizer · code<br/>role → allowed tables]
    S --> R[Retriever<br/>SOP runbooks + case memory]
    S --> P[Planner · LLM<br/>drill-down order]
    S --> W[SQL writer · LLM]
    W --> G[SQL guard · code<br/>SELECT-only, allowlist, LIMIT]
    G -- rejected: error fed back --> W
    G --> X[(Warehouse<br/>read-only role)]
    S --> V[Verifier · code<br/>2 independent recomputations]
    S --> M[Summarizer · LLM]
    M --> F[Faithfulness check · code<br/>every number must come from facts]
    F --> OG[Output guard · code<br/>PII/secret redaction, groundedness, refusal quality]
    OG -- any failure --> H
    OG --> E{Eval gate<br/>last accuracy ≥ 90%?}
    E -- yes --> O[Publish + save to case memory]
    E -- no --> H[Human review]
```

**LLMs propose, code verifies.** Each model-backed step has a code-backed check right after it:

| Step | Model does | Code checks |
|---|---|---|
| Clarify | Map free text to a known metric and date | Metric must exist in the catalog, else ask a question back |
| Plan | Order dimensions using the SOP and past cases | Unknown dimensions dropped, skipped ones appended |
| Write SQL | Breakdown query per dimension | Guard: one SELECT, allowlisted tables, forced LIMIT; read-only connection |
| Summarize | Plain-English summary | Every number in the text must appear in the verified facts; output guard redacts PII/secrets, checks every named segment and date against the finding, and rejects refusals or boilerplate |

## Outcomes the supervisor can return

`completed` · `no_anomaly` (move inside the SOP's normal band) · `needs_clarification` · `denied` (role can't read the table) · `needs_human_review` (no concentrated driver, a failed check or output guardrail, or the eval gate isn't met) · `failed` (no safe SQL after retries; fails closed).

## Quickstart (no API keys, no cloud)

```bash
git clone https://github.com/shubham87in/agentic-anomaly-investigator && cd agentic-anomaly-investigator
python -m venv .venv && source .venv/bin/activate
make install
make eval     # runs the golden cases, writes evals/REPORT.md, and unlocks the publish gate
make demo     # investigates the 2026-10-14 drop and prints the full agent trace
```

By default a deterministic `MockLLM` plays every model role, so results are reproducible and CI needs no secrets. To use Claude:

```bash
export LLM=anthropic ANTHROPIC_API_KEY=...
investigate ask "Active users fell on 2026-11-18" --trace
```

To run against Snowflake, install `.[snowflake]`, fill in `.env.example`, load the same three tables, and pass `--warehouse snowflake`. Use a role that only has `SELECT` on those tables.

## Output guardrails

`output_guardrails.py` checks model-written text before it reaches anyone. Each check is a switch on `Settings(output_guardrails=OutputGuardrailConfig(...))`; every decision lands on `result.guardrails` and as an `output_guard` trace step, and any failure routes the run to `needs_human_review` with the check's reason.

| Check | Runs on | Catches |
|---|---|---|
| `pii_secrets` | summary and clarifying question | e-mails, phone numbers, card numbers (Luhn-checked), SSNs, IP addresses, API keys (Anthropic, OpenAI, AWS, GitHub, Slack), JWTs, private keys, `password=…`. Redacted in place as `[REDACTED:<kind>]` and flagged |
| `groundedness` | summary | any dimension value (`APAC`, "the partner channel", "version 5.1"), `dimension = value` pair, or date (ISO or "October 21") that isn't in the verified finding. The vocabulary is read from the warehouse with code-written `SELECT DISTINCT` queries. This extends the existing check that every number comes from the facts |
| `refusal_quality` | summary and clarifying question | a summary that is empty, a refusal, or assistant boilerplate; a clarifying question that isn't a question, is over 300 chars, or is boilerplate |

Lowercase values that double as ordinary words (`sales`, `core`, `card`) only count as named when they sit next to their dimension's noun ("card payments", "sales channel") or in `dimension = value` form, so "Sales were weak" doesn't trip the check.

## Evals

`evals/golden_cases.yaml` holds 10 cases built from incidents injected into the synthetic data: a card-payment outage in EMEA, an APAC partner bulk deal, referral sign-up bots in LATAM, and a telemetry bug in one client version. It also covers normal days, a vague question, and an unauthorized role.

| Case | Expected |
|---|---|
| Revenue / orders on 2026-10-14 | `region=EMEA, payment_method=card` |
| Revenue on 2026-11-03 | `region=APAC, channel=partner` |
| Sign-ups on 2026-10-27 | `region=LATAM, source=referral` |
| DAU on 2026-11-18 | `client_version=5.2, product=assistant` |
| Normal days | `no_anomaly` |
| "Something is off with the numbers" | `needs_clarification` |
| Marketing role asks about revenue | `denied` |

The mock LLM scores 10/10 ([evals/REPORT.md](evals/REPORT.md)). CI fails if accuracy drops below 90%, and the CLI won't publish a result unless the last eval run passed. Run `LLM=anthropic make eval` to score a real model on the same cases.

## Design decisions

- **Same weekday baseline** (previous 4 weeks), so a normal Monday isn't flagged against a weekend-heavy average.
- **Concentration test, not a z-score per segment.** A segment must explain ≥60% of the total move (≥70% of its parent when drilling deeper). This stops at the right depth: EMEA → card, but not EMEA → card → product, because products split evenly.
- **Two different query shapes for verification.** A conditional-aggregate total and a per-day group-by must agree within 0.5%, and the root-cause slice must match what the drill-down saw.
- **Fail closed.** Unsafe SQL is fed back to the model up to twice, then the run stops with `failed`. Nothing is guessed.
- **Case memory** stores completed investigations. Dimensions that explained past anomalies of a metric are tried first, which saves query budget.
- **Stdlib-only providers and warehouse.** The demo runs anywhere with Python 3.11 and two small dependencies.

## Project layout

```
src/anomaly_investigator/
  supervisor.py   orchestration, budget, stop/escalate rules, eval gate
  agents.py       clarifier, planner, SQL writer, verifier, summarizer
  sql_guard.py    static SQL checks
  output_guardrails.py  PII/secret redaction, groundedness and refusal-quality checks
  llm.py          LLM interface, Anthropic provider, deterministic mock
  memory.py       case memory
  sops.py         runbook retrieval
  warehouse.py    synthetic Nimbus data (SQLite) + Snowflake backend
  evals.py        golden-case scoring and report
sops/             human-written runbooks the agents follow
evals/            golden cases and the latest report
```

## Roadmap

- LangGraph and Amazon Bedrock AgentCore adapters for the supervisor
- Snowflake Cortex `AI_COMPLETE` as an LLM provider, so data never leaves the warehouse
- OpenTelemetry GenAI spans for every agent step
- Multi-metric incidents (e.g. revenue drop explained by a sign-up drop two days earlier)

## License

MIT
