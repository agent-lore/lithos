# Reviewing code quality

The kit records structural measurements and review evidence. It does not assign
one overall quality score. Repository size, language, scope, and measurement rules
matter when interpreting a trend.

## Policies and exceptions

`[budgets]` holds repository-wide counts, each a ratchet (see "A budget is a
ratchet" below). `[policies]` classifies each budget or
entity threshold as `invariant`, `review`, or `context`. Cycle budgets default to
`invariant`; other keys default to `review`. Explicit dependency contracts remain
invariants. An invariant breach fails generation; review findings remain visible
without requiring a mechanical refactor. This changes the old behavior where
every aggregate ceiling blocked CI: explicitly mark any other mandatory budgets
as invariants when upgrading.

```toml
[policies]
component_cycles = "invariant"
module_cycles = "invariant"
cross_module_private_refs = "invariant"
function_complexity = "review"
function_length = "review"
module_lines = "review"
tier_skipping_edges = "context"

[review]
function_complexity = 10
function_length = 75
module_lines = 800
enforce_new = false
enforce_worsened = false

[[exceptions]]
metric = "function_complexity"
target = "my_package.parser.parse"
limit = 18
reason = "The alternatives belong to one cohesive grammar; extraction obscures it."
review = "PR #123"
```

Exceptions match an exact function/module identity and an individual metric.
They apply only to review policies, require a reason and review reference, and
accept only values at or below their recorded limit. They do not raise the
repository-wide ceiling or hide measured worsening. Reports suggest removing
retired exceptions or reducing unused headroom; they never edit configuration.

How much room a limit leaves decides whether an exception needs attention. The
pull-request report and the guardrail hub apply the same rule
(`exception_state` in `scripts/quality.py`):

| State | When | What to do |
|---|---|---|
| `lapsed` | the value is over the limit | The finding is unaccepted again: decide again |
| `near_limit` | the value is at 90% of the limit or more | Nothing yet: an early warning. The value stays accepted up to and including the limit |
| *(none)* | the value is between 75% and 90% of the limit | Nothing |
| `unused_headroom` | the value is at 75% of the limit or less, and a lower limit exists | Lower the limit; the report names one |
| `retired` | the target is gone, or back at or under its threshold | Remove the exception |

A new limit of the value plus 15%, rounded up, lands in the quiet band. Give
more headroom only where the reason says why the code will grow. A value under
4 (possible only with a custom threshold) has no whole limit inside the band:
the limit that rule gives is kept, and nothing lower is suggested.
Names/paths identify entities: a rename is reported as removal plus addition.
Review those pairs together instead of claiming automatic debt reduction.

### One file per exception

Prefer a file under `docs/architecture-exceptions/` to an inline `[[exceptions]]`
table. Each `.toml` file there is one exception (the same keys, at the top
level), so two pull requests accepting different findings add different files
and never conflict:

```toml
# docs/architecture-exceptions/parser-parse-complexity.toml
metric = "function_complexity"
target = "my_package.parser.parse"
limit = 18
reason = "The alternatives belong to one cohesive grammar; extraction obscures it."
review = "PR #123"
```

Inline tables and files are merged; the same `(metric, target)` in both is an
error, and so is a file that does not parse. The file name is free.

### What function length counts

`function_length` is a function's own lines: its span, less the lines of any
function defined inside it, which is measured under its own name. Each line
counts once, in the innermost function that holds it, as each branch does for
`function_complexity`. A factory that defines its handlers inside it is then as
long as its wiring, and a file full of handlers is still judged by
`module_lines`. A C++ function's length is its span.

Kits before 1.9.11 counted the whole span. An exception written to accept a
factory's span reads `retired` after the upgrade: remove it.

### A budget is a ratchet

`[budgets]` is for repository-wide counts that no per-entity check covers:
cycles and private reaches across seams. Set one to today's count and lower it
as the count falls. The pull-request report and the guardrail hub apply the
same rule (`budget_state` in `scripts/quality.py`):

| State | When | What to do |
|---|---|---|
| `held` | the count is at the budget | Nothing: this is where a ratchet belongs |
| `slack` | the count is below the budget | Lower the budget to the count; the report names it |
| `breach` | the count is over the budget | An invariant blocks; a review budget is reported |
| `unmeasured` | the key has no supported measurement | Fix or delete the key |

Only a pull request that improves the count edits the line. Two that each
lower it merge to a budget one above the count, which the next report calls
`slack`.

Do not declare a count that `[review]` already judges one entity at a time. It
is a second copy of those findings: it ignores the exception files that accept
one of them, and every pull request that adds an accepted one must edit the
same line. Let the base-relative checks carry that ratchet:

| Instead of declaring | Rely on |
|---|---|
| `functions_over_10` | `function_complexity` with `enforce_new` / `enforce_worsened` |
| `functions_over_75_lines` | `function_length` with `enforce_new` / `enforce_worsened` |
| `modules_over_800_lines` | `module_lines` with `enforce_new` / `enforce_worsened` |
| `cross_component_edges` | `component_edge` with `enforce_new_edges` |

`tier_skipping_edges` is not in that table. A new dependency is not the only
way to get one: reassigning a component to another tier can make an existing
dependency skip a tier without adding an edge, and no per-dependency check
sees that. It stays a budget.

`component_edge` is a cross-component dependency, named `"Source -> Target"`.
With `enforce_new_edges = true`, a dependency the base revision did not have
blocks the pull request until it is removed or accepted by an exception, which
takes a reason and a review reference but no `limit`:

```toml
# docs/architecture-exceptions/web-to-telemetry.toml
metric = "component_edge"
target = "Web -> Telemetry"
reason = "Provider setup is process lifecycle, so the entrypoint owns it."
review = "PR #212"
```

The exception stays as the record of why the dependency exists; the report
suggests removing it once the dependency is gone. Seam counts
(`cross_module_private_refs`, `tests_private_imports`) and cycle counts have no
entity-level check: those are the budgets, as invariants at today's count.

### A module that spans several files

The seam counts treat one Python file as one module. A module with one
caller-facing interface can sensibly span several: an interface file and a
private adapter, say. Without telling the kit, the adapter's `_Store` imported
by its sibling counts against `cross_module_private_refs`, and the cheapest
ways to make the number pass are the wrong ones: make the internal name public,
or fold everything into one file. Declare the module instead:

```toml
[seams.modules]
# name = the files that form one module, as dotted names (a package covers everything under it)
retrieval = ["pkg.retrieval", "pkg._retrieval_index"]
```

- A private name shared **among the files of one entry** is internal. It is
  reported (`seams.internal_private_refs`, and listed in `.guardrail/metrics.md`)
  and not counted.
- **Anything outside the entry reaching in still counts**, exactly as before, and
  so does the declared module reaching into anyone else.
- **Tests are not part of any declared module.** `tests_private_imports` is
  unchanged: a test that imports a private name breaks on a refactor that
  changes no behaviour, whichever module the name belongs to. Test through the
  interface.
- A file belongs to at most one entry. A file in two, an entry that is not a list
  of dotted module names (`pkg.store`, never `pkg/store.py`), and an unknown
  `[seams]` setting are policy errors; a well-formed name that matches no source
  file fails `test_declared_multi_file_modules_name_real_files` and is a warning
  in the report.
- A declaration applies to the revision that holds it. Measuring an older tree
  with a config supplied from outside (`measure.py --config`, as the hub does for
  commits from before the kit) ignores it, so declaring a module later never
  rewrites an earlier commit's count.
- Declaring or changing an entry appears in the pull-request report as a
  configuration change (`seam_modules`), so the exemption is reviewed, never
  silent. A repo that declares nothing measures exactly what it measured before.

Declare a module when the files are one thing to their callers: they are read
together, change together, and only one of them is meant to be imported from
outside. Do not declare one to make a reach between two real modules disappear;
that reach is the finding.

The ceilings over the largest function or module (`max_module_lines`,
`max_function_complexity`) were removed in kit 1.7.5. `[review]` judges each
function and module against its own threshold and an exception file accepts
one with a limit of its own, so a ceiling over all of them was one number for
several entities: it blocked nothing under a review policy, it ignored the
exceptions, and it was raised whenever any of them grew. Delete the keys from
`[budgets]` and `[policies]`; the report and the kit's own tests say so until
they are gone.

The counts of what `[review]` judges one at a time (`functions_over_10`,
`functions_over_75_lines`, `modules_over_800_lines`, `cross_component_edges`)
were removed as budget keys in kit 1.9.1, for the same reason and with the
same message. The numbers themselves are still measured; they are
no longer something a repo can pin.

Deleting a removed key is a clean-up **unless it was declared `invariant`**.
An invariant blocked. Its replacement blocks only where the matching gate is
on (`enforce_new` or `enforce_worsened` for functions and modules,
`enforce_new_edges` for dependencies), and a rule per function, module or
dependency is not the same rule as a total: one caps how many there are, the
other judges each new or grown one. That holds under the replacement's default
`review` policy. Where `[policies]` gives the replacement metric itself another
mode, the gates do not apply: as an `invariant` it blocks whatever they say and
takes no exception file, and as `context` it never blocks. The report says
which case applies and which gates are on. Check them and decide explicitly, in
the pull request that deletes the key, whether the gate goes on or the rule
becomes advisory; never switch a gate or change a policy just to make a check
pass.

The budget keys that remain:

| Key | Why it is a budget |
|---|---|
| `component_cycles`, `module_cycles` | A cycle belongs to no one function or module; invariants by default |
| `cross_module_private_refs`, `tests_private_imports` | Private reaches across seams, counted for the repository |
| `cross_component_module_edges` | An existing dependency deepening: `[review]` sees a dependency appear, never grow |
| `tier_skipping_edges` | A property of the whole component graph |
| `complexity_p90` | A statistic over every function, not a count of offenders |
| `type_ignores`, `lint_suppressions`, `no_cover_pragmas`, `skipped_tests` | Checks switched off in place: each is small, and only the total says whether they are piling up (kit 1.9.9) |

### Suppression counts

A `# type: ignore`, a `# noqa`, a `# pragma: no cover` and a skipped test each
switch a check off where it fired. One of them is often right: a gap in a
third-party stub, a branch no test can reach, a test waiting on a fix. None has
a review date, so nothing notices when they accumulate. The snapshot counts
them (`suppressions`), from comments and decorators only: no linter, type
checker or test run is involved.

| Key | Counts |
|---|---|
| `type_ignores` | `# type: ignore` and `# pyright: ignore`, with or without codes, and a rule switched off for a whole file (`# pyright: reportX=false`, `# mypy: ignore-errors`). Python only: a C++ project has no such count, and a budget for it reads `unmeasured` |
| `lint_suppressions` | `# noqa` (also `# ruff: noqa`, `# flake8: noqa`), `# pylint: disable`, `# nosec`. C++: `NOLINT`, `NOLINTNEXTLINE`, `NOLINTBEGIN` |
| `no_cover_pragmas` | `# pragma: no cover`, `# pragma: no branch`. C++: the `LCOV_EXCL_` and `GCOVR_EXCL_` markers that open an exclusion |
| `skipped_tests` | Tests that never run, or are expected to fail, on any machine: `pytest.mark.skip` and an `xfail` with no condition (on the test, its class, the `pytestmark` of its class or module, or a `pytest.param`), the `unittest` equivalents, and a test whose body opens with `pytest.skip` or `self.skipTest`. A test counts once however many of those apply, and nothing written inside it counts again; a `pytest.param` counts once too (one kept in a list outside a test that is off still counts). C++: a GoogleTest named `DISABLED_` |

What is counted where:

- The three comment counts cover the measured source (the modules of the
  snapshot), not the tests. `suppressions.modules` names the modules that hold
  any. One comment counts once a kind, and a marker inside a string literal is
  not counted. `# fmt: off` is layout, not a check, and is not counted.
- That is every file under the source root: there is no setting that leaves
  generated or vendored files out (a `_pb2.py`, a copied-in library), here or
  for the size metrics. A budget declared at today's count includes them, and
  regenerating such a file can move it; `suppressions.modules` shows whether
  one of them holds the count.
- Skips are counted in the project's own tests (`suppressions.test_files`).
- Names are followed only as far as the test file's own `import pytest as pt`,
  `from pytest import mark, skip` and a plain module-level alias such as
  `skip = pytest.mark.skip`. A mark built by a call and kept under another name
  (`later = pytest.mark.skip(reason="...")`, then `@later`) counts once, as
  conditional, where it is built: an undercount of `skipped_tests`.
- A file whose markers cannot be read (not UTF-8, or not Python that parses,
  as test data sometimes is on purpose) is left out and counted in
  `suppressions.unreadable_files`, so the figures are known to be partial.
- A skip that depends on the run is reported as `conditional_skips` and is not
  a budget: `skipif`, an `xfail` with a condition, a `pytest.skip` behind an
  `if` or further down a test, `importorskip`, `GTEST_SKIP`. A test that needs
  a tool this machine lacks is not the same debt as one switched off.

Each of the four keys can be declared in `[budgets]` at today's count and
lowered as it falls, like any other ratchet. They are opt-in (a repo that
declares none is told nothing) and `review` by default, so an increase is
reported and does not block. This is a count that should fall, not a rule that
suppressions are bad: the PR that needs one more raises the line by one and
says why, and that is the review. Do not remove a suppression that is right, or
restructure code, to move the count.

The summary counts with a threshold in their name (`functions_over_10`,
`functions_over_75_lines`, `modules_over_800_lines`) and the trend charts count
at the default thresholds whatever `[review]` sets. Findings use the configured
threshold. The report warns when the two differ.

Set `[project] layering = "open"` (default) to permit downward dependencies across
multiple tiers. Use `"adjacent"` only when direct dependencies must stay within a
tier or the immediately lower tier. Python import-linter still enforces the
configured dependency restrictions; C++ enforces downward direction directly.

## Upgrade and changed-code enforcement

1. Install the new kit, including `scripts/quality.py`, `scripts/measure.py`,
   `_measurement.py`, and `docs/quality-guide.md`.
2. From kit 1.7 the snapshot is no longer committed: `git rm
   docs/generated/metrics.json docs/generated/metrics.md` (the manifest test
   fails until they are gone) and switch the Makefile and CI wiring to
   `scripts/measure.py` (`guardrail-hub apply` prints the current snippets).
3. Review policy classifications, measurement scope, and existing exceptions.
   Delete the budget keys the kit removed: the ceilings (kit 1.7.5) and the
   counts `[review]` judges per entity (kit 1.9.1). Move rationale comments
   into exception files: one per module or function they explain.
4. Enable `enforce_new`, `enforce_worsened`, and/or `enforce_new_edges` if these
   review findings must block PRs until addressed or explicitly excepted.
5. In PR CI, measure both sides and compare them:

   ```sh
   python scripts/measure.py --rev "$BASE_SHA" --out base.json || echo '{}' > base.json
   python scripts/measure.py --out head.json
   python scripts/metrics_diff.py base.json head.json --markdown --check
   ```

   Use the immutable PR base commit, not the moving branch tip.

Both sides are measured in the same job by the same analyzer, each with its own
revision's `architecture.toml`, so there is no committed baseline to establish
or keep fresh. The comparison applies the head thresholds to both revisions. A
threshold change is therefore a policy decision rather than an invented source
regression. A language or measurement-scope change between the two revisions
(the source root, source suffixes, test exclusions, analyzer definitions or
tools) still prevents verified new/worsened/resolved judgments, and enabled
gates fail with a baseline message. The one exception is the `[domain]`
include/exclude lists: they decide which models the domain diagram scans and
change no function, module or dependency finding, so editing them (as the
domain completeness test requires for every new model module) keeps the two
revisions comparable. The report still warns that the measurement scope
changed, and history charts mark the boundary, because domain counts on either
side of it are not like for like. A base that cannot be measured at all (the PR
that first adopts the kit) compares against an empty snapshot.

A snapshot contains all measured functions, module ownership, dependency edges
and their importing modules, domain fields/relationships, accepted policies, and
measurement provenance. Source/config hashes and versions are deterministic;
commit identities and committer timestamps come from Git, never from the
snapshot itself.

## Revision review and trends

Open a repository's **Compare revisions and review changes** link. Choose any two
commit refs; JSON is available at `/repos/NAME/changes.json?base=REF&head=REF`.
The view shows added/removed dependencies, changed import evidence, component and
module moves, domain changes, individual violations, what the change added
(see the next section), and policy/budget decisions.
Green diagram edges are added, red dashed edges are removed, and amber edges
have changed importing modules. Malformed or
missing revision data produces an unavailable message, never an inferred gain.

Trend points preserve full commit identity and timestamps. Their spacing is
ordinal, so multiple commits in the same second remain distinct. Missing data and
measurement boundaries break lines. The cross-repo view shows observations
without interpolation; language, scope, and definitions must agree before values
are compared. Hotspots label the legacy unnormalized fallback separately from
churn density multiplied by current module complexity. They are review priorities,
not predictions or progress scores.

## What a change added: context, never a finding

Every threshold says "too big", so the cheapest way under one is to scatter the
code: helpers with one caller, functions that only pass their arguments on, a
module one other module imports. The comparison shows that under **What this
change adds**:

- Where a finding got smaller, the new functions only its target calls (directly
  or through another new helper), the new functions defined inside it, or the
  new modules only that module imports. The number moved; this is where the
  code went.
- Other new functions with one caller, new functions that only forward, and new
  modules with one importer, in one line.
- The longest parameter list among the new functions.

Nothing in the section blocks, no threshold applies to it, and none of its
counts can be declared in `[budgets]`. It is a prompt for the deletion test:
imagine deleting the new piece. If its code would simply move back into its one
caller, nothing was separated; if the complexity would reappear in several
callers, it is earning its keep. A helper with one caller is often right.

The measurement behind it (`shape` in the snapshot, and `line`, `params`,
`callers`, `caller` and `forwards` on each function) is static and deliberately
incomplete:

- A caller is a place the source names the function: a call, or passing it
  along. Tests are not callers.
- A function is judged only where every caller can be seen. A public method
  (called through instances), a decorated function (called by a framework) and
  a nested function carry no `callers` count.
- Python only. A C++ instance reports who imports each module and nothing per
  function.

Across a whole repository most judged functions have one caller; that is what
ordinary decomposition looks like. The totals are there to trend, not to
minimise.

## Per-function test coverage

Whether the tests run a function decides how safe it is to refactor. A project
that already measures coverage with coverage.py can keep that answer per
function, without committing anything. It takes coverage.py 7.6 or newer;
7.13.1 adds the line each function starts on, and 7.18 reports a name defined
more than once in a file (overloads, a property and its setter) one definition
at a time. The hub quotes a repeated name's figures only when it can tell the
definitions apart by line, so with an older version those have none:

```bash
coverage run --branch -m pytest
coverage json -o .guardrail/coverage-report.json
python scripts/coverage_evidence.py normalize .guardrail/coverage-report.json --tests "pytest"
python scripts/coverage_evidence.py show src/<package>/<file>.py
```

`normalize` keeps covered and total lines and branches for each file and
function under the source root, in `.guardrail/coverage.json` (never
committed). `show` prints them. Set `relative_files = true` under
`[tool.coverage.run]`, and name the package in `source` so that a file the
tests never load is reported with zeroes instead of being left out.

Say which tests ran with `--tests`, in your own words and on one line (at
most 120 characters): the pytest command, or the name of the suite. A run
rarely holds every test a project has. One that leaves the integration suite
out shows whatever only that suite reaches as not run, and a reader who does
not know which run it was takes that for untested. The label travels with the
counts, and `show` and the hub print it beside them.

### A C++ project

A project with `language = "cpp"` measures coverage with its compiler, so
`normalize` takes an lcov tracefile, which gcovr, lcov and llvm-cov can all
write:

```bash
cmake -B build/coverage -DCMAKE_BUILD_TYPE=Debug -DCMAKE_CXX_FLAGS="--coverage -O0"
cmake --build build/coverage && ctest --test-dir build/coverage
gcovr --root . --filter src/ --lcov build/coverage/coverage.info build/coverage
python scripts/coverage_evidence.py normalize build/coverage/coverage.info \
    --tool "gcovr <version>" --tests "ctest, host build"
python scripts/coverage_evidence.py show src/<file>.cpp src/<file>.h
```

Only the tracefile's line and branch records are read. Which lines are which
function comes from the kit's own analyzer, so a function has the name and
the first line the metrics snapshot gives it, and a lambda's lines count
towards the function it is written in. A tracefile does not say what wrote
it: name the tool with `--tool`.

A tracefile names files as the build saw them, usually by full path. Run
`normalize` in the checkout the coverage build ran in: in CI that is the same
job, and the same container. One made elsewhere names no file of this
project, and `normalize` refuses it instead of writing evidence that says
nothing was measured. The file it writes names files from the project root,
so that one can go anywhere.

Read the figures with the build in mind:

- A function with no instrumented line gets no figures: an inline function
  or a template the test build never used, or code that build compiles out.
- Two functions written on one line share that line's count, which does not
  say which of them ran. Neither gets figures unless it has a line of its
  own. A function that begins on the line another ends cannot be told from
  one written inside it, and is counted as that.
- A file the test build does not compile is not in the report, which the hub
  shows as unknown, never as untested.
- GCC counts the branches it adds for exception handling. gcovr's
  `--exclude-throw-branches` leaves them out; say in `--tool` if you use it,
  because the totals are not comparable with a run that does not.

To see what a change did, keep the counts from before and compare:

```bash
python scripts/coverage_evidence.py compare --base before.json
python scripts/coverage_evidence.py compare --base-rev origin/main --fetch origin
```

It lists the functions whose counts moved: edited, new, or newly run. This is
context for a reviewer. It never fails, and no threshold reads these numbers.

### Publishing it for the hub

The hub never runs a project's tests, so it knows a function's coverage only
if the project's CI says so. On each push to the default branch, after the
tests, CI attaches the counts to that commit as a git note:

```bash
python scripts/coverage_evidence.py publish
```

The note goes on `refs/notes/guardrail/coverage` (in a monorepo, one ref per
kit instance: `refs/notes/guardrail/in/<subdirectory>/coverage`). The tree is
not touched, so no pull request edits a shared file and a commit's measurement
stays a function of its tree. The job needs permission to push that ref
(`contents: write` on GitHub Actions); give it to a job that only publishes,
and pass the file from the test job as an artifact. `--fetch origin` on `show`
and `compare` reads the notes back; a plain `git fetch` does not bring them.

The hub quotes a note's figures for a file only while the file is unchanged
since the commit the tests ran on. Otherwise it reports the coverage as stale
and gives no number. Another tool can publish the same evidence: a JSON object
with `"format": 1`, a `tool` name, optionally `tests` (one line saying which
tests ran), and `files`, each path (relative to the kit instance) holding
`lines` and optionally `branches` as `[covered, total]`, and `functions` by
name with the same two pairs and, where known, the `line` each starts on.
`lines` is required on every file and function. A second definition of a
name is keyed `name@<line>`.

## Optional test-effectiveness evidence

Test/source line ratio is a volume statistic; the kit's own test tooling is
excluded. The dashboard instead makes evidence availability and measurement scope
visible. Coverage and mutation tooling is opt-in and runs in the target project's
normal test environment. The hub never executes commands from a monitored repo.

Set `[quality] evidence_path = "docs/quality-evidence.json"`. After running the
relevant tests, normalize their results to this JSON contract:

```json
{
  "source_hash": "copy measurement.source_hash from the tested snapshot",
  "branch_coverage": {
    "covered": 18,
    "total": 20,
    "tool": "coverage.py <version>",
    "scope": "changed branches in parser.py against <base commit>",
    "reference": "CI run URL or committed test report"
  },
  "mutation": {
    "covered": 7,
    "total": 10,
    "tool": "mutation tool <version>",
    "scope": "selected parser functions; 10 valid mutants, 7 killed",
    "reference": "CI run URL or committed mutation report"
  }
}
```

For branch coverage, count executed eligible branches, not lines. For mutation,
count killed mutants out of valid evaluated mutants, excluding invalid mutants.
Describe exclusions, the changed-code baseline, and selected functions in scope.
Only supply the hash of source actually tested; this is an evidence declaration,
not proof that a test runner executed. Source changes make the evidence `stale`;
missing, invalid, and zero-denominator reports never become a percentage. Commit
the evidence file; the next measurement of that commit picks it up. The file
must remain inside the project root and be smaller than 2 MB. No new coverage/mutation tools
or thresholds are imposed on adopting projects.

## Validate usefulness with outcomes

Record a few selected interventions and observations in architecture.toml:

```toml
[[quality.outcomes]]
intervention = "Simplify parser error handling"
measure = "confirmed parser regressions per 20 changes"
before = 4
after = 1
baseline = "20 changes ending at <commit>"
followup = "20 changes ending at <commit>"
reference = "Issue/PR or incident evidence"
```

Use comparable exposure/windows and link the evidence. Useful measures include
confirmed regressions, reverts, or components touched by comparable tasks. These
are recorded observations, not automatically inferred causal effects. The report
shows them next to structural changes so reviewers can ask whether the intervention
helped. Track guardrail-triggered review decisions and regeneration effort during
a pilot before tightening gates across the fleet.

Diagrams remain in each project's Git history. Snapshots do not: they are
measured from that history on demand, and the guardrail hub keeps a local cache
of them. A separate metrics repository and automated fleet upgrades are outside
this change.

## Agent instructions: one entry point

This is a convention, not a quality measurement. The kit holds it in place
because the kit is in every repository. Codex reads `AGENTS.md` and does not
follow an `@` import; Claude Code reads `CLAUDE.md` and does. So a repository
keeps its agent instructions in `AGENTS.md`, and its `CLAUDE.md` is the one
line `@AGENTS.md`. `tests/guardrail/test_agent_instructions.py` (kit 1.9.10)
fails when, at the repository root:

- `AGENTS.md` is missing or empty, or every line of it is an import, which
  gives Codex nothing to read;
- `CLAUDE.md` is missing, or holds anything but that line (white space around
  it is ignored);
- the two names are one file, because one is a link to the other;
- either name is a link whose target is not there.

A linked pair gets its own fix: delete the link and create `CLAUDE.md` as a
file of its own. Writing `@AGENTS.md` to either name of a linked pair writes
it over the instructions, so the check never suggests that there. A link to
nothing is reported alone, with one fix, which is to delete it: the other
advice comes on the next run, once no write can go through the link.

The repository root is the nearest directory at or above the kit instance that
holds `.git`, so every instance in a monorepo is judged by the one pair of
files at its top. A tree with no `.git` above it is skipped. Nothing is
measured: the snapshot, the hub and the pull-request report do not see it.

A repository that organises its instructions another way turns the check off:

```toml
[conventions]
agent_instructions = false
```

Absent means on. The test beside it fails on any other key under
`[conventions]`, and on a value that is not `true` or `false`.
