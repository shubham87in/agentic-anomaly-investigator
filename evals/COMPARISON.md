# Model comparison

- Golden set: `evals/golden_cases.yaml` (35 cases, sha256 `0aa66d303622`)
- Generated: 2026-12-13T17:55:44Z
- Prices: `evals/prices.yaml`, maintained by hand; cost is only computed for models that ran
- Latency: wall-clock time of each model call (SQL, verification and guardrails excluded), nearest-rank p50/p95 over every call in the run

| Model | Status | Accuracy | Status accuracy | Root-cause accuracy | Cost per run | Tokens in / out | Model calls | p50 latency (ms) | p95 latency (ms) |
|---|---|---|---|---|---|---|---|---|---|
| `mock` | run | 100% (35/35) | 100% | 100% (14 cases) | $0.0000 (mock) | 0 / 0 | 162 | 0.012 | 0.025 |
| `anthropic:claude-opus-5-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – | – | – | – |
| `anthropic:claude-sonnet-5-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – | – | – | – |
| `anthropic:claude-haiku-4-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – | – | – | – |
| `openai:gpt-5` | skipped: no key (OPENAI_API_KEY not set) | – | – | – | – | – | – | – | – |
| `gemini:gemini-2.5-pro` | skipped: no key (GEMINI_API_KEY or GOOGLE_API_KEY not set) | – | – | – | – | – | – | – | – |

## Summary quality (rule-based judge, informational, not gated)

Each model's summaries scored by the rule-based judge against [JUDGE_RUBRIC.md](JUDGE_RUBRIC.md); pass = score of 3 or more.

| Model | Judged good | Faithfulness | Clarity | Actionability | Uncertainty |
|---|---|---|---|---|---|
| `mock` | 0/14 (0%) | 100% | 100% | 0% | 100% |

## Accuracy by tag

| Model | access | adversarial | ambiguous | diffuse | free-text | incident | metric-specific | multi-dimension | noise-day | single-dimension |
|---|---|---|---|---|---|---|---|---|---|---|
| `mock` | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 100% |
