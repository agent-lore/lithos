# tests/guardrail — the architecture-docs generators

This directory is not a normal test suite. **The `test_*.py` files are
generators**: running them (re)writes `docs/generated/` as a side effect, and the
`assert`s are the guardrails that keep those committed views honest. `make
diagrams` is just `pytest tests/guardrail/ -q`; `make test` runs the same tests,
so any test run rewrites `docs/generated/` — commit the result if it changed.

Read this before editing anything here; most of it is not deducible from the code.

## What is committed, and what is only measured

`docs/generated/` holds the views that change when the **architecture** changes:
the component and domain diagrams, the per-component pages, the index. They are
committed and drift-checked.

The **metrics snapshot is not committed.** Whole-repo totals (source lines, test
lines, the test ratio) change in nearly every commit, so a committed snapshot
made every pair of pull requests conflict — and even a clean textual merge of
two snapshots is wrong, because totals do not add. The snapshot is a pure
function of the tree and the analyzer version, so it is measured where needed:

- `pytest tests/guardrail` writes `.guardrail/metrics.json` and `metrics.md`
  for local reading. The directory ignores itself; never commit it or add its
  files to `docs/generated/` (`test_generated_manifest` rejects them there).
- `scripts/measure.py` measures the working tree, another directory (`--root`),
  or any revision (`--rev`). CI measures a pull request's base and head in the
  same job, with the same analyzer, and diffs them.
- The guardrail hub measures every mainline commit and keeps the history.
- `scripts/coverage_evidence.py` keeps what the tests run of each function
  (covered and total lines and branches, from a coverage.py report) in
  `.guardrail/coverage.json`, and can attach it to a commit as a git note for
  the hub. It is evidence for a refactor: nothing reads it as a threshold. See
  `docs/quality-guide.md`.

The budgets test computes its metrics fresh, so none of the gating depends on a
committed file.

## The invariant: deterministic, byte-identical output

CI's `Diagram drift` job fails on any diff between committed `docs/generated/`
and a fresh regeneration. So every generator **must** produce byte-identical
output for identical input:

- **Sort every collection before emitting.** Sets and dict iteration order leak
  otherwise. When two renders disagree byte-for-byte, an unsorted collection is
  the first suspect.
- **No wall-clock, git sha, absolute path, or hostname** in any artifact.
  Record analyzer/dependency versions as deterministic measurement provenance. Round ratios; `json.dumps(..., indent=2, sort_keys=True)`.
- **No implicit string concatenation** when splitting a long string for line
  width — GitHub code quality flags it (it reads as a missing comma in lists).
  Join the pieces with explicit `+` (plain prefix on placeholder-less pieces);
  the hub's drift normalizer folds `+`-joined plain and f-string pieces, so
  this never registers as kit drift.
- Determinism is tested (e.g. `test_metrics_snapshot` renders twice and asserts
  byte-equality). Keep those tests passing.

## No importing the target package at generation time

Everything is **static analysis** — `ast` plus the project's dependency graph.
Importing the package would drag its heavy runtime dependencies into test
collection and risk side effects.
`build_import_graph()` in `_common.py` is the single graph builder and is
`lru_cache`d; reuse it, don't rebuild. It dispatches on `[project] language`:
grimp's import graph for Python (the default), the quoted-`#include` graph from
`_cpp_graph.py` for `language = "cpp"` — both expose the same surface
(`.modules` + `find_modules_directly_imported_by`), so generators stay
language-blind. Python-only views (domain model, public API, class/function
counts) report zeros or are omitted for C++; cyclomatic complexity for C++
comes from `lizard` (pin its version — a snapshot embeds its
counting rules, which differ from the Python AST visitor's, so compare
complexity within a language, not across); the layering contract swaps
import-linter for a no-upward-tier-edge check on the include graph.

## Config is the source of truth, not the code

Project identity and every scan list live in `docs/architecture.toml`. **Never
hardcode the package name or its src path** — read `[project]` (`root_package`,
`src_layout`) via `load_architecture()`. The completeness/orphan/manifest tests
fail until the config matches reality, which is the point: adding a module,
component, store, or tool means editing the toml.

Config sections: `[project]`, `[components]`, `[tiers]`, `[domain]`,
`[tool_catalog]`, `[containers]`, `[cpp]`, `[budgets]`, `[component_docs]`,
`[seams]`, `[conventions]`.

For C++ projects, `[cpp] virtual_includes` maps generated include-path prefixes
(e.g. protobuf headers emitted into the build dir) to synthetic modules so a
generated seam still appears as a component instead of vanishing as "external".

The **tool catalog** (`[tool_catalog]`) and **container view** (`[containers]`)
are optional adapters: their driver tests skip and their artifacts are omitted
when the section is absent, and their Lithos-specific bits (tool prefix, tool
floor, closure var, the `StorageConfig` anchor) are config, not code. The other
views run from `[project]` + `[components]`/`[tiers]` + `[domain]` alone.

`test_agent_instructions` is the one check here that is not about the code,
and it generates nothing. At the repository root (the nearest directory at or
above this instance that holds `.git`) `AGENTS.md` holds the agent
instructions and `CLAUDE.md` is the one line `@AGENTS.md`, because Codex does
not follow an `@` import. They are two files: a pair where one is a link to
the other is refused, and so are a link to nothing and an `AGENTS.md` that
is only imports. It is skipped where there is no `.git`, and
`[conventions] agent_instructions = false` turns it off. See
`docs/quality-guide.md`.

## The registry is the manifest

Every file under `docs/generated/` must be produced by a generator **and**
accounted for in `_index.all_expected_paths()`. `test_generated_manifest`
asserts the directory equals the registry, so an orphaned or renamed artifact is
a failure, not a silently rotting file.

**Ordering is handled by `conftest.py`:** a session-scoped autouse fixture
writes every registered artifact before any test runs, so a single
`make diagrams` succeeds even from an empty `docs/generated/` and the
index/manifest checks never depend on pytest's alphabetical file order. The
driver tests then re-render byte-identically and keep their assertions — if
you add an artifact, add it to `conftest._generate_all()` too.

## Adding a new artifact

1. Write a pure `render_*() -> str` in a `_*.py` helper. Wrap the body in
   `with_header(...)` for Markdown; **do not** for JSON (an HTML comment breaks
   the parse — that's why `write()` doesn't add the header itself).
2. Add a driver `test_*.py` that calls `write("name.md", render_*())`.
3. Register it: append an `Artifact(...)` in `_index.artifacts()` (or extend
   `component_page_paths()` for a whole family), and add the same write to
   `conftest._generate_all()` so fresh runs emit it before validation.
4. `make diagrams` now emits it and CI drift-gates it automatically.

## Guardrail policy: invariants and review thresholds

Guardrails support maintainability and architectural quality. Passing the
metrics alone is not evidence of a good change.

- **Architectural invariants:** dependency restrictions and explicitly
  prohibited cycles express design decisions. Preserve them unless the PR
  explicitly revises the architecture and explains why.
- **Review thresholds:** file/function length, complexity, and dependency counts
  prompt design review, unless the project explicitly designates one as an
  invariant. Do not split files, extract helpers, or add forwarding layers solely
  to satisfy a number. Refactor when the result is a deeper module: more behaviour
  behind a smaller interface, which callers and tests use without knowing what
  is inside. That can mean extracting a piece with its own name and its own
  reason to change. It can equally mean merging small modules that only make
  sense read together. A layer that only forwards, a function pulled out just to
  be tested, and a helper extracted for one caller are suspect. Imagine
  deleting the new piece: if its code would simply move back into its one
  caller, nothing was separated; if the complexity would reappear in several
  callers, it is earning its keep.

If there is no clean seam and separation would scatter related logic, increase
coupling, or reduce comprehensibility, keep the code together and accept the
finding: one file under `docs/architecture-exceptions/` in the same PR, saying
what the code is and why it is clearer whole. A module that passed a threshold
because several shallow ones were merged into it is accepted the same way, and
the merge is the reason. Keep the acceptance proportionate; remove or tighten
exceptions after improvements.

The thresholds only ever say "too big". No threshold says "too scattered", so
that half of the judgment is yours: a change that adds modules, functions and
dependencies while moving no number is not an improvement. The pull-request
report helps you see it. Under **What this change adds** it names the new
functions only one place calls, the new functions that only pass their
arguments on, and the new modules one other module imports; where a finding
got smaller in the same change, it names the helpers added for that function
alone. That section is context: it has no threshold, blocks nothing, and none
of its counts can be a budget. A helper with one caller is fine when it has a
name and a reason of its own.

Decisions are read before they are made again. An exception file is a recorded
decision; so is an architecture decision record, where the project keeps them
(`docs/adr/`). An architecture review does not re-propose a split that an
exception file declined, and a guardrail finding does not reopen what an ADR
settled, as if either were new. Reopening one is its own decision: name the
record, and say what has changed (the condition it names has come true, or
there is evidence it did not have). Until it is revised it stays in force.

`[policies]` assigns `invariant`, `review`, or `context` to budget keys and
entity metrics (`function_complexity`, `function_length`, `module_lines`,
`component_edge`). Cycle budgets default to invariant; other metrics default to
review. Only invariants block generation. `scripts/metrics_diff.py --check` can
additionally enforce `[review] enforce_new`, `enforce_worsened`, and
`enforce_new_edges` against the base revision.
See `docs/quality-guide.md` for exceptions and baseline migration.
CI must **never** auto-rewrite budgets, and agents must not silently bypass
checks or raise budgets just to make a build pass. `test_budget_keys_are_known`
catches a typo'd key so a budget can't be silently disabled.

### A budget is a ratchet

`[budgets]` is for repository-wide counts that no per-entity check covers:
cycles (`component_cycles`, `module_cycles`), private reaches across seams
(`cross_module_private_refs`, `tests_private_imports`) and checks switched off
in place (`type_ignores`, `lint_suppressions`, `no_cover_pragmas`,
`skipped_tests`: opt-in, and a count that should fall, not a rule that a
suppression is wrong). Set one to today's
count and lower it as the count falls. `held` at the measured value is where a
budget belongs; when the count drops below it (`slack`) the report names the
new value; an increase breaks it, which is the point. The line is edited only
by a PR that improves the count.

The private-reach counts take one file as one module. Where a module spans
several files, say so in `[seams.modules]` (`name = ["pkg.a", "pkg._a_store"]`):
a private name shared among those files is then internal, reported but not
counted, while anything outside reaching in still counts and tests always do.
Do not make an internal name public, or fold files together, to move the count.
See `docs/quality-guide.md`.

What `[review]` already judges one entity at a time is not a budget. A count
such as `functions_over_10 = 46` or `cross_component_edges = 46` was a second
copy of those findings: it ignored the exception files that accept one of
them, and every PR that added an accepted one had to edit the same line, so
parallel PRs conflicted. A new over-threshold function or module, a worsened
one, or a new cross-component dependency is a finding in the PR that
introduces it, whatever the total was. Those counts (`functions_over_10`,
`functions_over_75_lines`, `modules_over_800_lines`, `cross_component_edges`)
were removed as budget keys in kit 1.9.1, and the ceilings over the largest
function or module (`max_module_lines`, `max_function_complexity`) in kit
1.7.5: delete them from `[budgets]` and `[policies]`. Where one was declared
`invariant`, deleting it is a decision, not a clean-up: the replacement blocks
only where its gate is on, so check the gates the report names and get the
decision made explicitly. The keys that remain are
the cycle counts, the two private-reach counts, `cross_component_module_edges`
(an existing dependency deepening, which no per-entity check sees),
`tier_skipping_edges`, `complexity_p90` and the four suppression counts.

Accept a finding by adding **one file** under `docs/architecture-exceptions/`
(any name, `.toml`): `metric`, `target`, `reason`, `review`, plus `limit` for
the numeric metrics. One file per exception means two PRs accepting different
things never touch the same lines. Do not stack rationale comments above
`[budgets]`; the exception file is where the reason lives.

## Module map

| File | Produces / provides |
|------|---------------------|
| `_common.py` | shared plumbing: paths (the measured tree is `GUARDRAIL_ROOT`, default this repo), `load_architecture` (toml + exception files), `component_of`, `module_name_of`, memoized `build_import_graph`, `write`, `write_local`, `with_header` |
| `_diagram_toolkit.py` | `architecture.md` (component diagram, grimp) + `domain_model.md` (AST class scan) |
| `_metrics_toolkit.py` / `_metrics_render.py` | compute metrics / render the snapshot as JSON + Markdown (written to `.guardrail/`, never committed) |
| `_private_access.py` | `seams` metrics: cross-module `_private` reaches in src + tests importing src privates (python-only; optional budgets `cross_module_private_refs`, `tests_private_imports`); private names shared inside a `[seams.modules]` entry are reported, not counted |
| `_shape.py` | `shape` metrics, context only: each function's start line, parameter count, whether it only forwards, and how many places in the source name it (python-only, and only where every caller can be seen); each module's importers. Never a finding or a budget |
| `_suppressions.py` | `suppressions` metrics: type, lint and coverage suppressions per module (from comments) and tests switched off (from decorators); skips that depend on the run are context. No tool is run. Optional budgets `type_ignores`, `lint_suppressions`, `no_cover_pragmas`, `skipped_tests` |
| `_tool_catalog.py` | `tool_catalog.md` (AST scan of `@*.tool()`-decorated handlers) |
| `_containers.py` | `containers.md` (data stores, declared but anchored to `StorageConfig`) |
| `_cpp_graph.py` | quoted-`#include` graph for `language = "cpp"` (grimp duck-type) |
| `_component_pages.py` | `components/<Component>.md` drill-down pages |
| `_index.py` | artifact registry + `README.md` index |
| `test_*.py` | one driver per artifact, plus manifest + budget guards, and `test_agent_instructions.py` (the repository's `CLAUDE.md` is the one line `@AGENTS.md`) |

For the project-level view of this system (the CI gate, when to edit the toml),
see the "Architecture guardrails & generated docs" section of the repo-root
`AGENTS.md`.
