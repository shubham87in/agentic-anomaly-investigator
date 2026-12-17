.PHONY: install seed demo eval eval-mcp eval-check eval-baseline judge-calibration compare test lint

install:
	pip install -e ".[dev]"

seed:
	investigate seed

demo: seed
	investigate ask "Why did sales look weird on 2026-10-14?" --trace

# Run the golden cases; fails below the 90% floor. LLM=anthropic scores Claude instead of the mock.
eval:
	investigate eval

# The golden cases with every query routed through governed-text2sql-mcp's run_sql guardrails, gated on
# the same baseline. Needs: pip install -e ".[mcp]" and governed-text2sql-mcp (see README).
eval-mcp:
	investigate --warehouse mcp eval --check-baseline --require-baseline --out $(or $(OUT),data/eval-mcp)

# The CI regression gate: also fails if any metric drops below evals/baselines/<model>.json.
eval-check:
	investigate eval --check-baseline --require-baseline

# Deliberately record this run as the model's new baseline (review the diff before committing).
eval-baseline:
	investigate eval --update-baseline

# Check the summary judge against the hand-labelled summaries in evals/judge_calibration.yaml and
# write evals/JUDGE_CALIBRATION.md. Fails below 90% good/bad agreement or 80% on any criterion.
# JUDGE=llm LLM=anthropic scores Claude as the judge instead of the rule-based one.
judge-calibration:
	investigate judge-calibrate --judge $(or $(JUDGE),rules)

# Same golden cases across models: accuracy, cost per run, p50/p95 model-call latency, summary quality.
# Models whose API key isn't set are listed as skipped, with no numbers. Writes evals/COMPARISON.md and
# evals/comparison.json only (never evals/latest.json, the publish gate). Prices: evals/prices.yaml.
# e.g. make compare MODELS=mock,anthropic:claude-sonnet-5-5,openai:gpt-5,gemini:gemini-2.5-pro
compare:
	investigate compare $(if $(MODELS),--models $(MODELS),)

test:
	pytest -q

lint:
	ruff check src tests
	mypy src --ignore-missing-imports
