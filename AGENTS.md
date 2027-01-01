# Lithos Quick Guide

## Project Overview

Lithos is a local, privacy-first MCP server that provides a shared knowledge base for AI agents. Knowledge is stored as Obsidian-compatible Markdown files with YAML frontmatter, searchable via Tantivy (full-text) and ChromaDB (semantic). A NetworkX knowledge graph tracks `[[wiki-link]]` relationships. Agents coordinate via SQLite-backed task claiming and findings.

## Tech Stack

- **Python 3.10+** with `src/lithos/` layout (hatchling build)
- **FastMCP** for the MCP server interface (stdio and SSE transports)
- **Tantivy** for full-text search, **ChromaDB + sentence-transformers** for semantic search
- **NetworkX** for knowledge graph, **watchdog** for file sync
- **Pydantic + pydantic-settings** for configuration
- **Click** for CLI
- **Docker** multi-stage build in `docker/`

## Done Criteria (Required)

A change is **not done** unless all five are green:

1. Unit tests: `make test`
2. Integration tests: `make test-integration`
3. Lint + format: `make lint`
4. Type check: `make typecheck`
5. All checks (1, 3, 4): `make check`

## Code Conventions

- **Pyright** for type checking (standard mode)
- **Ruff** for linting and formatting (line-length 100, double quotes, spaces)
- Lint rules: E, F, I (isort), UP, B, SIM, RUF
- Async throughout: tests use `pytest-asyncio` with `asyncio_mode = "auto"`
- All MCP tools prefixed `lithos_` (e.g., `lithos_write`, `lithos_search`, `lithos_task_create`)
- Config via `LithosConfig` pydantic-settings model; env vars use `LITHOS_` prefix
- Tests use temp directories via `test_config` fixture; always clean up

## Architecture guardrails & generated docs

`docs/generated/` holds generated views of the code — component diagram, domain
model, MCP tool catalog, container/data-store view, and per-component drill-down
pages (indexed by `docs/generated/README.md`) — produced by `tests/guardrail/` and
drift-checked in CI:

- `make diagrams` regenerates everything (it just runs `pytest tests/guardrail/ -q`).
  Note `make test` runs the same tests, so a test run rewrites `docs/generated/`
  as a side effect — commit the result if it changed.
- The CI job `Diagram drift` fails when the committed files disagree with what
  the code generates. Fix: `make diagrams`, commit. The same job measures the
  PR's base and head and runs the quality review; `make metrics-diff CHECK=1` is
  the local equivalent.
- The architecture-metrics snapshot is **not** committed: it is measured on
  demand (`scripts/measure.py`) and written locally to the git-ignored
  `.guardrail/`. Never add `metrics.json`/`metrics.md` to `docs/generated/`.
- `docs/architecture.toml` is the source of truth for components, tiers, and
  domain-model scanning. Adding a new module or component? The guardrail orphan
  checks will fail until you map it there.
- Directional import rules (Entrypoints → Core → Foundation) are enforced by
  import-linter (`pyproject.toml [tool.importlinter]`); the `lithos.lcma` seam
  by `tests/test_module_boundaries.py`.

## Agent skills

### Issue tracker

Issues and PRDs live as GitHub issues on `agent-lore/lithos` (use `gh`). See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical roles (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`) using default label strings. See `docs/agents/triage-labels.md`.

### Evals

Golden sets and run documents live under `evals/` (`evals/POLICY.md` is the
promotion rule; `evals/edges/` the typed-edge set; `evals/retrieval/` the
search-vs-retrieve set). Slices that hold personal data are not in this repo:
they live in the private `agent-lore/lithos-evals` repo, checked out beside
this one at `../lithos-evals`, and `lithos eval retrieve-score` takes both
roots with repeated `--cases`/`--labels`.

### Runbooks

Operator procedures live in `docs/runbooks/` (e.g. evaluating and migrating the adjudication LLM: `docs/runbooks/llm-model-migration.md`).

### Domain docs

Single-context — one `CONTEXT.md` + `docs/adr/` at the repo root (created lazily). See `docs/agents/domain.md`.

## Guardrail policy

Guardrails support maintainability; passing a metric alone is not evidence of
good design. Dependency restrictions, cycle limits, and private-access contracts
are architectural invariants. Size, complexity, and dependency counts are review
thresholds: do not split cohesive code, extract a helper, or add a forwarding
layer just to meet a number. Refactor when the result is a deeper module: more
behaviour behind a smaller interface, which callers and tests use without knowing
what is inside. That can mean extracting a piece with its own name and its own
reason to change, or merging small modules that only make sense read together.
Imagine deleting the new piece: if its code would simply move back into its one
caller, nothing was separated. Do not extract a function only so that a test can
reach it: test through the interface. The thresholds only say "too big", so a
change that adds modules, functions and dependencies while moving no number is
not an improvement.

`[policies]` classifies the accepted budgets; `[review]` holds per-entity thresholds
and optional gates on new/worsened findings and new cross-component dependencies,
each judged against the PR base. If keeping code together is clearer, add **one
file** under `docs/architecture-exceptions/` (metric, target, reason, review, and a
limit for numeric metrics) in the same PR — one file per exception, so parallel
PRs never edit the same lines. `[budgets]` holds ratchets: repository-wide counts
that no per-entity check covers (cycles, private reaches across seams), set to
today's count and lowered as it falls. What `[review]` judges per function,
module or dependency is not a budget. Never automatically raise budgets or bypass
an invariant. See `docs/quality-guide.md` for the migration and evidence contracts.

A module that passed a threshold because shallow ones were merged into it is
accepted the same way, and the merge is the reason. An exception file is a
decision already made, as an architecture decision record is: an architecture
review reads `docs/architecture-exceptions/` and the components and tiers in
`docs/architecture.toml` before proposing a change, and reopens a decision only
by saying what has changed. `tests/guardrail/AGENTS.md` has the full policy.
