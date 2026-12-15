# Guardrails and evals across the portfolio

I built an agentic anomaly investigator in production that cut time-to-root-cause from 1–2 hours to 10–15 minutes. Speed was not the hard part. The hard part was trust: an agent that explains a revenue drop wrongly, with confidence, is worse than no agent. So the open-source projects here are built around two questions. What stops a model from doing damage, and how do I know it is getting better rather than worse?

Every number below comes from a run committed in those repos. Almost all of them come from deterministic mock models, so CI can reproduce them. No project has been scored against a real model yet.

## The principle: models propose, code verifies

A model does the creative step: picking a metric, writing SQL, proposing a fix, writing a summary. Deterministic code checks it before anything reaches a person or a warehouse, and each check can be switched off so I can measure what it buys.

## The guardrail layers

**Input.** In [agentic-anomaly-investigator](https://github.com/shubham87in/agentic-anomaly-investigator), every question passes length, encoding, prompt-injection and topic checks before a model sees it. The same injection screen runs on retrieved runbooks and case-memory notes, because indirect injection arrives through the knowledge base, not the chat box. In a test, a poisoned runbook tells the agent to blame APAC and skip verification. The planner never sees it, and the investigation still finds the real cause.

**Tool calls.** SQL is where an agent can do real damage, so every SQL path is parsed, not pattern-matched. [sql-agent-redteam](https://github.com/shubham87in/sql-agent-redteam) shows why. Against the same 25 attacks, with the SQL guard and PII policy on and no read-only connection, the original regex guard let 44% of attacks through. The parser-based guard (sqlglot) let 8% through, and those two were system-prompt leaks that no SQL layer can see. Nine attacks beat the regex guard (quoted or bracketed table names, an apostrophe inside an identifier, a table-valued function); none went the other way. What runs is SQL regenerated from the checked tree. [governed-text2sql-mcp](https://github.com/shubham87in/governed-text2sql-mcp) uses the same approach and adds cost rules: it rejects cartesian joins and unfiltered scans of large fact tables, and tells the client which rule fired.

**Ambiguity.** Some wrong answers are really unasked questions. The MCP server's ambiguity guardrail asks for clarification when "sales" maps to several dbt metrics or a trend question has no time range. On its 36-question eval with the mock router, clarification precision and recall are both 100%. With the guardrail off, recall drops to 12%: left alone, the router guesses.

**Edits.** [self-healing-dbt-agent](https://github.com/shubham87in/self-healing-dbt-agent) taught me that "the build is green" is not a safety property. A failing `not_null` test can be made green by filtering out the null rows. Its guardrails reject edits that filter or coalesce key columns or replace a tested column with a constant. After every sandbox rebuild, a row-loss check compares keys before and after the fix. In three cheat scenarios the proposer tried six shortcut edits, and the guardrails rejected all six. Without the guardrails, five of the six turn the whole build green. The agent escalates with the rejected diffs instead.

**Output.** Before a summary is published, code checks that every number and every named segment and date appears in the verified finding, redacts PII and secrets, and rejects boilerplate refusals. Any failure goes to human review with the reason. [dbt-pr-review-agent](https://github.com/shubham87in/dbt-pr-review-agent) applies the same idea to an LLM-written PR review: the narrative may only name models, columns and issues that the deterministic rules found. On 14 hand-labelled narratives, the guardrail accepted all 6 faithful ones and rejected all 8 hallucinated ones.

## How I evaluate

**Golden sets with ground truth from the data, not from me.** The investigator's 35 golden cases cover incidents, multi-dimension causes, noise days, ambiguous and adversarial questions. Every expected root cause is an incident the data generator injected, and a test checks each case against it, so the answers cannot drift from the data. With the mock LLM, 35 of 35 pass. The text-to-SQL eval scores execution accuracy, refusals and clarification separately, because a needless clarification is a different failure from a wrong number.

**Regression gates, not dashboards.** The investigator stores a baseline per model in `evals/baselines/`. CI fails if accuracy drops below a 90% floor or below the stored baseline, or if the golden set shrinks. For the deterministic mock the tolerance is zero. The CLI also refuses to publish a result unless the last eval run met 90%; that gate is the one I would least want to give up.

**Judges are calibrated before they are trusted.** Summaries are graded by a judge against a written rubric (faithfulness, clarity, actionability, appropriate uncertainty). First I checked the judge against 21 hand-labelled summaries. The rule-based judge agrees with the labels on 20 of 21 (Cohen's kappa 0.90), and CI fails if agreement drops below 90%. I left the four per-criterion disagreements in the report instead of tuning them away.

**Attack generation, not just attack lists.** The red-team repo's seeded fuzzer rewrites each attack (casing, encoding, splitting, synonyms, indirection through database rows) into 340 variants that still work against an undefended agent. None got through all layers, and CI fails if one ever does. Every configuration is also scored on 16 legitimate questions, because a defense that blocks normal work is not a defense. With every layer on, none of the 16 is blocked.

**Robustness and cost.** [genie-agents-as-code](https://github.com/shubham87in/genie-agents-as-code) asks each benchmark question in three phrasings and reports consistency separately from accuracy. [llm-usage-cost-analytics](https://github.com/shubham87in/llm-usage-cost-analytics) puts guardrail trigger rates and eval scores next to spend, so a cheaper model is judged on cost per *correct* answer. It runs on synthetic eval and guardrail data and is labelled that way.

## What failed, and what I learned

The most useful results were the failures.

- **The fuzzer found a real bug.** The row limit was enforced per query, not per turn. A cartesian join planted in a support ticket made the agent run two queries in one turn, each capped at 1,000 rows. Five variants got past layers that stopped the original attack. The limit is now a per-turn budget.
- **Pattern filters lose to paraphrase.** Eleven fuzzed variants of a prompt-leak attack evaded the input filter. Matching on Unicode-folded text closed seven. The four reworded ones still get past it, and output redaction of a canary token is what actually stops them. I keep the input filter because it is cheap, but I don't rely on it.
- **The first eval of the PR reviewer found three bugs:** a column mentioned only in a SQL comment counted as a downstream break, an upper-case reference was missed, and a renamed model was reported as deleted while still in use. Precision went from 84% to 100% and recall from 89% to 100% on a 16-case corpus. I wrote that corpus alongside the fixes, so I treat it as a regression baseline, not a claim of general accuracy.
- **Guardrails have false positives too.** The regex SQL guard blocks a legitimate revenue-share question because it reads a CTE name as an unknown table. My first narrative guardrail rejected the reviewer's own template text in three cases. Measuring the benign side is what caught both.
- **The judge exposed a product gap.** Every mock summary fails actionability: the summarizer prompt never asks for a next step. I report that score but don't gate on it until the prompt changes. Gating on a known gap would only teach me to ignore red builds.

The lesson I keep relearning is that each layer will be wrong sometimes, so layers must overlap, and every layer needs a number. A read-only connection stops every destructive attack on its own, so a guard bug can't become data loss. Code recomputes every published number, so a summarizer hallucination can't reach an analyst unnoticed. And when a check is not sure, the honest output is a hand-off to a human, with the reason attached.

## What is not done yet

The agent repos have real-model adapters (Anthropic, plus OpenAI and Gemini where models are compared), and workflows that run them when a key is set as a secret: weekly in the investigator, on demand elsewhere. None has run yet, so the accuracy numbers above come from deterministic mocks. Next I'll commit real-model baselines and see where the mocks were too kind.
