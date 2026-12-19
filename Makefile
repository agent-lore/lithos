.PHONY: install fmt lint typecheck test test-integration test-all docker-build check diagrams metrics-history metrics-diff eval-smoke

install:
	uv sync

fmt:
	uv run ruff format src/ tests/ scripts/

lint:
	uv run ruff check src/ tests/ scripts/
	uv run ruff format --check src/ tests/ scripts/

typecheck:
	uv run pyright src/ scripts/ tests/guardrail/ tests/test_metrics_diff.py tests/test_metrics_history.py tests/test_quality.py tests/test_measure.py

test:
	uv run pytest -m "not integration" tests/ -q

test-integration:
	uv run pytest -m integration tests/ -q

test-all:
	uv run pytest tests/ -q

docker-build:
	docker build -t lithos:dev -f docker/Dockerfile .

# Regenerate the architecture & domain diagrams under docs/generated/, and the
# metrics snapshot under .guardrail/ (git-ignored, never committed). Run this
# after changing the code/models and commit docs/generated/; CI fails if the
# committed artifacts drift from the code (see .github/workflows/ci.yml).
diagrams:
	uv run pytest tests/guardrail/ -q

# Print the architecture-metrics trend, measured over the newest LIMIT mainline
# commits (default 50; 0 = all) and cached under .guardrail/history/.
# FORMAT=csv|mermaid (default csv).
metrics-history:
	uv run python scripts/metrics_history.py --format $(or $(FORMAT),csv) --limit $(or $(LIMIT),50)

# Measure BASE (default origin/main) and the working tree with the same
# analyzer and show the delta. CHECK=1 enforces the [review] policy exactly as
# PR CI does. A base that cannot be measured compares as empty.
# `set -e` + `trap` so the recipe exits with metrics_diff.py's status, not rm's.
metrics-diff:
	@set -e; base=$$(mktemp); head=$$(mktemp); trap 'rm -f "$$base" "$$head"' EXIT; \
	uv run python scripts/measure.py --rev $(or $(BASE),origin/main) --out "$$base" || echo '{}' > "$$base"; \
	uv run python scripts/measure.py --out "$$head"; \
	uv run python scripts/metrics_diff.py "$$base" "$$head" $(if $(CHECK),--check)

check: lint typecheck test

# Parser + scorer over the committed eval fixtures with recorded completions
# (no network). Already part of `make test`; this runs just that gate.
eval-smoke:
	uv run pytest tests/test_eval_smoke.py -q
