.PHONY: install seed demo eval test lint

install:
	pip install -e ".[dev]"

seed:
	investigate seed

demo: seed
	investigate ask "Why did sales look weird on 2026-10-14?" --trace

eval:
	investigate eval

test:
	pytest -q

lint:
	ruff check src tests
	mypy src --ignore-missing-imports
