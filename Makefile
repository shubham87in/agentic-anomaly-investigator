.PHONY: install seed demo eval eval-check eval-baseline test lint

install:
	pip install -e ".[dev]"

seed:
	investigate seed

demo: seed
	investigate ask "Why did sales look weird on 2026-10-14?" --trace

# Run the golden cases; fails below the 90% floor. LLM=anthropic scores Claude instead of the mock.
eval:
	investigate eval

# The CI regression gate: also fails if any metric drops below evals/baselines/<model>.json.
eval-check:
	investigate eval --check-baseline --require-baseline

# Deliberately record this run as the model's new baseline (review the diff before committing).
eval-baseline:
	investigate eval --update-baseline

test:
	pytest -q

lint:
	ruff check src tests
	mypy src --ignore-missing-imports
