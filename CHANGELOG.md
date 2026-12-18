# Changelog

Changes merged to `main`, newest first. Dates are merge dates (UTC). Each entry links to its pull request; earlier work was committed directly before pull requests were used.

## Unreleased

- **Governed data access via MCP** ([#9](https://github.com/shubham87in/agentic-anomaly-investigator/pull/9), 2026-12-17): optional `--warehouse mcp` routes every query (the drill-down SQL and the verifier's own queries) through the governed-text2sql-mcp `run_sql` tool, so the server's guardrails apply. Server rejections fail the run closed. New optional extra `.[mcp]`; the default stdlib path is unchanged.
- **Snowflake Cortex provider** ([#8](https://github.com/shubham87in/agentic-anomaly-investigator/pull/8), 2026-12-15): `CortexLLM` runs `AI_COMPLETE` through a DB-API connection, so prompts and data stay in the warehouse. Selected with `cortex[:model]`, with token usage metered for the comparison runner.
- **OpenTelemetry tracing** ([#7](https://github.com/shubham87in/agentic-anomaly-investigator/pull/7), 2026-12-15): optional spans that follow the GenAI semantic conventions for the workflow, each agent, model calls, warehouse queries, guardrail decisions and eval gates. No-op when OpenTelemetry isn't installed.
- **Guardrails and evals write-up** ([#6](https://github.com/shubham87in/agentic-anomaly-investigator/pull/6), 2026-12-15): `docs/guardrails-and-evals.md`.
- **Model-comparison runner** ([#5](https://github.com/shubham87in/agentic-anomaly-investigator/pull/5), 2026-12-13): OpenAI and Gemini adapters behind the existing `LLM` protocol, and `investigate compare`, which reports accuracy, cost per run (from a documented price table) and p50/p95 latency per model.
- **LLM-as-judge** ([#4](https://github.com/shubham87in/agentic-anomaly-investigator/pull/4), 2026-12-13): written rubric (faithfulness, clarity, actionability, appropriate uncertainty), a deterministic judge for CI, a real judge with any `LLM`, and a hand-labeled calibration set with agreement reporting.
- **Eval regression gate** ([#3](https://github.com/shubham87in/agentic-anomaly-investigator/pull/3), 2026-12-13): 35 golden cases (new incident types, multi-dimension causes, noise days, ambiguous and adversarial questions), per-model baselines in `evals/baselines/`, a CI job that fails below baseline, and a scheduled real-model eval that skips cleanly without `ANTHROPIC_API_KEY`.
- **Output guardrails** ([#2](https://github.com/shubham87in/agentic-anomaly-investigator/pull/2), 2026-12-11): PII and secret redaction, groundedness of every named dimension value and date, and a refusal-quality check. Failures route to `needs_human_review` with a reason.
- **Input guardrails** ([#1](https://github.com/shubham87in/agentic-anomaly-investigator/pull/1), 2026-12-11): length, encoding, prompt-injection and topic checks on the question, plus indirect-injection screening of retrieved SOPs and case memory (with a poisoned-SOP fixture). Each check can be switched off separately and is recorded in the trace.

## Initial version (2026-12-08)

- Synthetic Nimbus warehouse and metric catalog.
- SQL guard and an LLM provider interface with a deterministic mock model.
- Task agents, SOP retrieval, case memory and a supervisor.
- Golden-case evals, a publish gate and the CLI.
- README, CI and dev tooling.
