# Changelog

## [Unreleased]

## [0.7.1] — 2026-12-22

One fix, worth taking on any server that has been running for a while.

### Fixed

- **The full-text index compacts itself again** (#493, #495). Every
  single-note write dropped the Tantivy writer right after the commit, which
  abandoned the segment merges the commit had scheduled, so an index gained
  about one segment per write and was never compacted. A long-running server
  ended up with thousands of segments, slow searches and writes, and growing
  memory: one index reached 13,683 segments for 20,356 documents. Writes now
  wait for their merges.

  No migration is needed: the first write after the upgrade merges the
  backlog. That one write is slow, about 5 s for 4,800 segments and 13 s for
  13,700, and a second process that writes to the index meanwhile (the CLI
  next to the server) can fail with `LockBusy`. On an index of 6,300
  documents in 4,802 segments, a search went from 122 ms to 1.4 ms and a
  write from about 700 ms to about 90 ms.

  On a small index about one write in seven merges the whole index and takes
  longer: about 0.6 s at 6,500 documents.

## [0.7.0] — 2026-12-20

Eleven weeks of work on `main` since 0.6.0:
- **Agent ids are checked on every write.** A write by an unregistered,
  malformed or case-variant id is refused with an error that names the id
  to use. Clients must register before their first write: read the
  behaviour changes before upgrading.
- **Typed-edge adjudication can be measured and changed safely.** Request
  knobs for reasoning models, a replayable call log, a golden set with human
  labels and a promotion gate (`lithos eval run` / `compare --gate`), and
  prompt v2, which names a relation correctly 84% of the time against 44%.
- **`lithos_cache_lookup` stops returning unrelated notes,** and says how it
  matched.
- **The embedding model is pinned to the index:** Lithos refuses to start on
  an index built with another model, and Docker selects the model with one
  variable.
- **The file watcher no longer deletes a note git replaced,** and a note
  without a frontmatter id is one document instead of a new ghost id per
  event.
- **Search survives** a Chroma row without metadata and prose that Tantivy
  cannot parse; Chroma's usage telemetry is off and the Docker log is capped.
- **`lithos_search` hybrid is the measured default** for knowledge search
  (retrieval eval harness and decision run); the agent skill now says search
  first.

The tool surface stays at 39.

### Behaviour changes — read before upgrading

Permitted by the pre-1.0 compatibility policy in `SPECIFICATION.md §1.4`.

- **Writes by an unregistered agent id are refused.** Any write used to
  register its `agent` on the spot, so a misspelt or one-off id became a
  permanent agent: one server reached 77 agents for about 25 real actors,
  half of them never registered. Every path that takes an agent id now
  checks it first, and nothing is written when it is refused:
  - `agent_not_registered`: the id is not registered. The response lists
    `similar_ids` (active ids sharing its first segment). Register once with
    `lithos_agent_register`, then reuse the id.
  - `agent_id_case_mismatch`: the id differs only in case from a
    registered one (`Garuda` when `garuda` exists); `existing_id` names the
    id to use. `lithos_agent_register` refuses such a new id too.
  - `invalid_agent_id`: an id is now kebab-case — lowercase letters,
    digits and hyphens, at most 64 characters. The response carries a
    `suggested_id`, or the `existing_id` when that is already registered.

  Ids already in the registry keep working, including archived and
  malformed ones, so existing deployments need no change. A client that
  writes under an id it never registered (on a fresh install, for example)
  must call `lithos_agent_register` first. To go back to registering
  well-formed ids on their first write, set `require_registered_agents:
  false` under `coordination:` in the config file (or the environment
  variable `LITHOS_COORDINATION__REQUIRE_REGISTERED_AGENTS=false`):

  ```yaml
  coordination:
    require_registered_agents: false
  ```

  Malformed and case-variant ids are refused either way. `lithos_edge_upsert`'s
  `provenance_actor` and `lithos_conflict_resolve`'s `resolver` are checked
  the same way: each must be a registered agent id. Every refusal is
  logged at WARNING (`lithos_write refused agent id 'x': agent_not_registered`),
  tagged on the tool span (`lithos.error_code`, `lithos.refused_agent_id`)
  and counted in `lithos.agent_id.refusals` (by `tool_name` and `code`), so
  after upgrading, the server log shows any client still writing under an
  unregistered id. Lithos registers its own ids at
  startup (`lithos-enrich`, `lithos-cli`, `lithos-edge-upsert`); the
  `lithos_edge_upsert` actor without a `provenance_actor` is now
  `lithos-edge-upsert`.
- **Docker: the container log is capped.** `docker/docker-compose.yml`
  had no logging settings, so Docker's json-file log grew without limit
  (one server wrote about 490 MB in three weeks). It now rotates at 5 files
  of 50 MB; set `LITHOS_LOG_MAX_SIZE` and `LITHOS_LOG_MAX_FILE` in
  `docker/.env.<env>` to change that. Older lines drop out of
  `docker logs`; with OTEL on, Python log records are also exported to the
  log backend, but output written straight to stdout or stderr is not. A
  running container picks this up when it is recreated
  (`./run.sh <env> restart`), which also deletes its current Docker log:
  save it first if you need it. The setting replaces the host's default
  logging driver for this container.
- **Lithos refuses to start on an index built with another embedding
  model.** The semantic index now records the model that built it
  (`.chroma/.embedding_model`). When `search.embedding_model` names another
  one, `lithos serve` and every CLI command that opens the semantic index
  stop with an error naming both models; before, the change went unnoticed
  and old and new vectors were mixed. Nothing is re-embedded implicitly:
  rebuild with `lithos reindex --clear` (Docker: `./run.sh <env> reindex`),
  or start once with `index.rebuild_on_start`. Names are compared as
  sentence-transformers resolves them, so `all-MiniLM-L6-v2` and
  `sentence-transformers/all-MiniLM-L6-v2` are one model. Upgrading needs
  no action: an existing index has no record and is taken to match the
  configured model (#473). The exception is changing the model in the same
  step as the upgrade: Lithos cannot tell, logs a warning and records the
  new name over the old vectors, so run `lithos reindex --clear` yourself.
- **`lithos reindex` exits non-zero when the rebuild does not complete.**
  It used to print the backend errors and exit 0. A server started with
  `index.rebuild_on_start` now fails to start in the same case, and any
  rebuild stops if the semantic index cannot be cleared; before, a failed
  clear was ignored. A rebuild Lithos starts on its own (schema change,
  missing graph cache) still logs a backend failure and continues.
- **`lithos_cache_lookup` with `source_url` no longer falls back to semantic
  search.** A URL miss is now a clean miss. Pass `semantic_fallback=True` to
  also accept a semantically close note.
- **`lithos_cache_lookup` by `query` needs real similarity.** Candidates must
  score at least `min_similarity` (cosine, default 0.7), so a lookup whose
  nearest note is unrelated is now a clean miss instead of a hit.
- **Two new response keys.** `match` (`"source_url"` / `"semantic"` / `null`)
  and `score` appear on every non-error `lithos_cache_lookup` response.
- **Typed-edge inference skips notes whose view is unchanged.** A new
  version of a note is adjudicated only when what the prompt shows of it
  (title, date, source, summary head) changed since its latest adjudication.
  Rewrites that change nothing shown — Influx's repair sweep did so daily,
  26% of staging's calls — no longer call the model. Existing ledger rows
  carry no view, so each note re-runs once more, on its next change.
- **Re-adjudication retracts inferred edges the new judgement doesn't
  support.** For each pair it judges, the latest judgement wins: a `none`,
  a confidence below the floor, or another type or direction removes the
  pair's other unconflicted inferred edges. Before, inferred edges only
  accumulated. Asserted, legacy and conflicted edges are never touched.
  Inferred edges' `evidence` now also records `inference_version`.
- **Typed-edge adjudication uses prompt v2** (`INFERENCE_VERSION` 2). Each
  call sends about 700 more prompt tokens. Notes are re-adjudicated under v2
  only when they next change; nothing re-runs the whole corpus.
- **`lcma.llm.snippet_chars` is renamed `note_chars`**
  (`LITHOS_LCMA__LLM__NOTE_CHARS`). It now caps each note's whole text and
  defaults to 1200; the old setting defaulted to 700. Golden-set cases and
  call-log requests use the new key.
- **Notes without a frontmatter `id` are documents, under an id derived from
  their path.** The startup scan used to skip them, so document counts rise
  on a knowledge directory that has such notes. The id is a UUIDv5 of the
  note's path relative to the knowledge directory, so it changes when the
  file is renamed. A Lithos write to the note, or `lithos validate --fix`,
  persists the id in the frontmatter and ends that. `SPECIFICATION.md §3.2`
  still lists `id` as required; this defines what happens when it is missing.

### Added — embedding model

- **Docker: choose the embedding model with one variable.**
  `LITHOS_SEARCH__EMBEDDING_MODEL` is now a build argument of
  `docker/Dockerfile` (the model baked into the image, which the image then
  runs with) and is passed through `docker/docker-compose.yml` to the build
  and to the server, so one line in `docker/.env.<env>` selects it.
  `LITHOS_SEARCH__DEVICE`, `HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE` are
  passed through as well; the image stays offline unless they are set to `0`.
- **`./run.sh <env> reindex`** stops the stack, runs `lithos reindex --clear`
  in a one-off container and starts the stack again.
- **Docs.** The README has an "Embedding model" section: the default is
  English-only, how to set another model, and how to rebuild the index for
  it (#470).

### Added — LLM synthesis

#### Adjudication prompt v2: date, source and summary head per note (task a06c08c0)

Prompt v1 showed each candidate one search chunk that often held only
Influx's relevance blurb, and only one candidate in ten showed a date or
source. v2 (`lithos.lcma.note_view`) shows every note as:

- an `Added <date> · Source: <domain> (<feed>)` line;
- its summary's Contributions and Result, then Method when it fits whole;
- for a candidate, what the matching chunk adds when room remains: the
  lines the summary doesn't already show, without Influx's archive path or
  profile-relevance sections.

The system prompt states the strict labelling standard and the direction
conventions for versions of the same item. The call log records each note's
view, so later prompt versions can be rendered from exported cases.

Golden set and labels v2 (`evals/edges/README.md`):

- **Note views:** every case now carries the v2 view of each note, attached
  by the new `scripts/eval_cases.py attach-notes`.
- **Mirrors:** 21 mirrored cases, made by `scripts/eval_cases.py mirror`,
  balance the scored directions at 23 `focus_to_candidate` and 21
  `candidate_to_focus`.
- **Re-check:** all labelled slots were re-checked in the v2 text, and 5
  labels changed.

Decision runs (`evals/runs/20261118-edges-prompt-v2.md`), all on Luna `low`:

- **Precision:** prompt v2 names a relation correctly 84% of the time,
  against 44% for v1.
- **Recall:** it finds 61% of the labelled relations, against 51%.
- **Direction:** it gets 24 of 26 directions right where the relation is
  right, against 11 of 21.
- **Cost:** 14% more per call.

`evals/POLICY.md` gained a **quality path** in the cost rule
(`quality_max_cost_increase = 0.25`): a candidate may cost up to 25% more
when relation agreement rises by at least 3 points and direction agreement by
at least 5. Prompt v2 passes on it.

#### `lithos eval run` / `compare --gate`, golden-set schema, promotion policy, smoke gate (eval suite E2/E3/E5/E7; tasks 70610498, 9ad0a592)

A model, reasoning setting, provider or prompt change can now be scored on a
fixed golden set before it reaches staging, and the decision is a rule, not a
probe.

- `lithos eval run --model M --base-url U [--reasoning-effort E] [--extra-body
  JSON] [--limit N]` runs `evals/edges/cases.jsonl` through the production
  prompt builder, client and parser and writes `evals/runs/<ts>-<model>.json`:
  relation and direction agreement with reviewed human labels and with the
  incumbent's reference judgements, contract-violation / parse-failure /
  partial / empty / error rates, confidence calibration, edges per call at the
  confidence floor, token split (hidden reasoning included), latency p50/p95
  and cost per 1,000 calls from `evals/prices.toml`. `--recorded file` scores
  recorded completions with no network.
- `lithos eval compare A B --gate` applies `evals/POLICY.md` (relation
  agreement within 3 points, direction within 5, no failure rate above the
  incumbent's, cost at least 30% lower or equal cost with higher agreement)
  and exits 1 on a "no". The thresholds live in that file's `toml` block.
  Direction agreement is measured over the ground truth's directed slots, so
  a candidate cannot empty it by answering `none`; run documents carry
  fingerprints of the cases, labels and coverage they scored, and `--gate`
  refuses runs over different evidence (a `--limit` trial against a full run).
- `evals/edges/cases.jsonl`: the first production golden set (task 4044f201),
  with 307 cases and 1,402 slots: 271 cases exported from the first five days
  of prod and staging traffic (influx notes only), 30 hand-built negatives
  (near-duplicates, same-source, unrelated) and 6 French-titled cases.
  Sampling, filters and known skews are in `evals/edges/README.md`. The
  smoke test replays every exported case's reference.
- `evals/edges/labels.jsonl`: the first human labels (task 4044f201).
  - **Coverage:** 181 slots across 60 cases, reviewed by Dave under a strict
    reading of the relation definitions and five recorded conventions. About
    10% of the slots were double-labelled blind, and the agreement is in the
    README.
  - **Incumbent preview:** gpt-5-mini's recorded answers agree with 26.7% of
    the relations; it names a relation on most pairs labelled `none`.
  - **Near-duplicates are now positives:** the five hand-built near-duplicate
    cases and seed-005 are tagged `positive:near_duplicate` and expected
    `supports`, where before they were negatives expecting `none`.
  - **New smoke test:** the labels must point at real slots, and each
    hand-built group must carry its expected relation.
  - **First decision runs** (`evals/runs/20261117-*`): gpt-6-luna at
    `reasoning_effort=low` is PROMOTABLE over gpt-5-mini. It costs $0.31 vs
    $2.76 per 1,000 calls, and its precision is 41% vs 15% at 48% vs 62%
    recall. At `none` it fails on parse errors. At `medium` it passes too,
    but its gain over `low` is within chance at 38% more cost.
  - **Direction `either`:** a directed label whose order the prompt text
    does not show scores its relation only. Four near-duplicate slots use it,
    leaving 20 scored directions. seed-005's candidate now says it is a
    repost, so its direction follows from the text.
  - **Gate rounding:** an agreement drop of exactly the policy maximum now
    passes; with 20 directed slots, one slot is exactly 5 points and float
    rounding used to fail it at some scores.
  - **Review sheet:** `scripts/eval_labels.py sheet` quotes the focus and
    candidate text exactly as the prompt sends them, instead of cutting at
    600 characters.
- `evals/edges/`: the case and label schema (`README.md`), a synthetic seed
  set (`evals/edges/seed/`) covering every relation plus deliberate
  negatives, and recorded completions that reproduce the constant-direction
  and malformed-output failure modes; `tests/test_eval_smoke.py` (also
  `make eval-smoke`) pins what the scorer must see in each, so a parser or
  scorer regression fails CI.
- `scripts/eval_labels.py sheet|import`: the labelling loop — a Markdown
  review sheet with proposed labels that a reviewer edits in place and imports
  back into `labels.jsonl`.

#### Replayable LLM call log and `lithos eval export` / `log-report` (eval suite E1, task 73b074f8)

Every typed-edge adjudication call is now recorded verbatim: the exact
messages sent and the raw completion as content-addressed blobs under
`.lithos/llm-calls/blobs/`, with a row per call in `stats.db`
(`llm_call_log`: node, document version, model, reasoning effort, token
split including hidden reasoning, latency, outcome, edges written). A later
note edit cannot change what a past call saw, so a judgement can be replayed
against a new model or prompt. Rows older than
`lcma.llm.call_log_retention_days` (default 30, 0 disables the log) and the
blobs they alone referenced are dropped by the daily enrich sweep.

- `lithos eval export --since 7d [--model M] [--limit N] [--out file]`
  turns usable calls into golden-set cases (JSONL): verbatim messages, the
  structured focus/candidate inputs, and the incumbent's judgements as the
  reference. Deduped on the request digest.
- `lithos eval log-report --since 7d [--json]` summarises the log per
  model: outcome rates, prompt/completion/reasoning tokens per call, latency
  p50/p95 and edges per call — the readout for a staging canary.

#### Request knobs for reasoning models (`lcma.llm.reasoning_effort`, `temperature`, `extra_body`)

Groundwork for the GPT-6 Luna migration and the LLM eval suite
(`docs/plans/llm-eval-suite.md`). OpenAI's migration guide recommends
starting a GPT-4.x-style workload on Luna with reasoning effort `none`;
until now the client had no way to say so.

- `lcma.llm.reasoning_effort` (`LITHOS_LCMA__LLM__REASONING_EFFORT`): one of
  `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, sent as the
  Chat Completions `reasoning_effort` field (OpenAI and OpenRouter). Unset
  keeps the provider default, so existing deployments are unchanged.
- `lcma.llm.temperature` (default 0.1, the previous hard-coded value): omitted
  from the request when unset, and always omitted while reasoning is on,
  because OpenAI rejects sampling parameters alongside reasoning.
- `lcma.llm.extra_body`: a JSON object merged last into every request for
  provider-specific fields (Ollama `think`, vLLM `chat_template_kwargs`,
  OpenRouter `provider` routing). It may not set `model` or `messages`.
- `LlmResult.reasoning_tokens` carries
  `usage.completion_tokens_details.reasoning_tokens` when the endpoint
  reports it, so cost reports can separate hidden reasoning from output.

### Added — retrieval evaluation

- **`lithos eval retrieve-pool`** runs a query set through `lithos_search`
  hybrid, semantic and `lithos_retrieve` against a copy of a data directory
  and writes the pooled cases for labelling. It opens the copy with the
  enrich worker stopped and retrieves with `record=False`, so pooling writes
  no receipt, working-memory, node-stats or coactivation row (#464).
- **`lithos eval retrieve-score`** scores case roots against their labels:
  graded nDCG@10, P@3, P@5, MRR, latency per method and per slice, and a
  relevance-floor sweep. Several `--cases`/`--labels` roots score together,
  so private slices kept outside this repository can join the public one
  (#464, #481).
- **The decision run** (`evals/runs/20261128-retrieve-vs-search.md`, #465):
  on 115 labelled queries, `lithos_search` hybrid scores nDCG@10 0.764,
  semantic 0.602 and `lithos_retrieve` 0.450, so hybrid search is the
  default for knowledge search. Robot recall keeps semantic search with a
  0.35 similarity floor.

### Fixed — cognitive memory

#### `lithos_cache_lookup` reports how it matched and stops returning unrelated notes (task d0392561)

On a `source_url` miss, `cache_lookup` fell back to `semantic_search` with
threshold 0.0 and filtered only by confidence and freshness. The nearest
note of any kind therefore came back as `hit: true`, and Influx writes
every note at confidence 1.0. The response also did not say whether the
hit was the URL or a neighbour. On 2026-10-07 the first Influx backfill of
the `morrow` profile wrote 0 of 54 notes for this reason: a Frontiers
robotics paper "hit" a Yale HRI paper, and a post on robot curiosity "hit"
a Mars Curiosity rover note. Agents following the skill's
`lithos_cache_lookup(query=...)` "does this exist?" check got a false yes
every time, and the stale pattern could steer them into overwriting an
unrelated note.

What changed:
- A `source_url` lookup is now an identity check against the URL index only
  (`semantic_fallback` opts back in).
- The semantic path keeps only candidates at or above `min_similarity`. The
  default of 0.7 comes from MiniLM cosine on the live corpus: a note queried
  by its own title scores 0.82–0.89, related-but-different papers 0.60–0.67,
  and the nearest unrelated note 0.40–0.54.
- Hit and stale responses say how they matched (`match`) and, for semantic
  matches, how closely (`score`).
- `query` is now optional when `source_url` is given, so
  `lithos_cache_lookup(source_url=...)` works as the skill documents. It was
  previously rejected for the missing argument.
- New `invalid_input` cases: no `query` and no `source_url`;
  `semantic_fallback` without `query`; `min_similarity` outside [0, 1].
- The `lithos.cache.lookups` counter gains a `match` attribute.
- Influx already verifies `source_url` client-side, so it is unaffected; that
  guard is now redundant.

The agent skill documents the identity vs similarity split and the `match`
check before updating `stale_id`; plugin 0.4.2 → 0.4.3.

### Fixed — file watcher

#### The watcher no longer deletes a note that another tool replaced (#467, #468)

Git replaces a changed tracked file with unlink + create, so the watcher
sees `deleted` then `created`. The `deleted` handler ran after the new file
was on disk and `KnowledgeManager.delete` unlinked it: on a git-synced
knowledge directory every note changed by a pull vanished from the working
tree. A `deleted` event for a path that exists is now handled as an update,
and the watcher path never unlinks a file
(`KnowledgeManager.delete(unlink=False)`).

#### A note without a frontmatter id is one document

A note with no `id` in its frontmatter was read in two incompatible ways.
The watcher indexed it under a new random id on every event and never
released the previous one, so each event left one more id in the corpus
index, in Search and in the graph: one vault had 22 ghost graph nodes over
9 notes within 12 hours of a full reconcile. The startup scan skipped the
note, so after a restart it was out of the index until something touched
the file, and reconcile reported `doc_set_mismatch`.

What changed:
- `decode` and the startup scan give such a note the same path-derived id
  (`frontmatter_codec.path_derived_id`).
- A path whose file changes identity releases the previous document from
  the corpus index (with its `source_url`), Search and the graph. That
  covers a rewritten frontmatter id, a renamed id-less note, and a file
  moved over another document. `note.deleted` fires for each released id,
  with the path it had, so subscribers keyed by note id (the enrich
  worker's edges and stats) clean up. `note.renamed` carries the id the note
  has after the rename.
- When two files declare the same id and the copy gets an id of its own,
  the document that owns the id keeps its index entry.
- `lithos validate` reads `missing_id` from the frontmatter itself. It now
  also reports a note with no `id` key (it caught only an empty `id:`), and
  `--fix` persists the path-derived id.

- `docs/SPECIFICATION.md` §3.2, §3.3 and §6.2 describe the path-derived id,
  when it becomes permanent, and the events a released id produces.

Known limits:
- The id that replaces a released one arrives as `note.updated` (or
  `note.renamed` on a rename), not as `note.created`. The enrich worker does
  not subscribe to `note.renamed`, so a renamed id-less note is enriched on
  its next update.
- When the file that owns a duplicated id is given another id, the other
  copy, which still declares the old id, stays out of the index, Search and
  the graph until the next rescan or the next file event on it.

### Fixed

- **Chroma no longer sends usage telemetry.** Chroma reports anonymized
  usage events (client start, collection create, add, query and delete) to
  PostHog unless it is told not to, and Lithos never told it: one
  deployment logged 356 PostHog send retries in three weeks. Every Chroma
  client Lithos opens, the store probe's included, now sets
  `anonymized_telemetry=False`, and the Docker image sets
  `ANONYMIZED_TELEMETRY=False` for any other Chroma use in the container.
- **A server startup failure is reported as itself when telemetry is off.**
  The no-op span rejected the status description the server passes while
  handling a startup error, so the real error was replaced by a `TypeError`.
- **`lithos serve` exits when startup fails.** A failure after the stores
  were opened reported the error and then hung: their worker threads kept
  the process alive, so a supervisor saw a live server that never served.
  The CLI now shuts the server down before it exits.
- **List fields stored as a scalar no longer break updates.** `tags`,
  `aliases`, `contributors` and `entities` were read with
  `data.get(key, [])`, which only defaults an absent key, so
  `contributors: ""` loaded as a string. `update` by any agent but the
  author then failed on `contributors.append`, so the enrich worker failed
  on the note every time, and a `tags` string was indexed one character
  per tag. Both YAML ingestion points (the full decode and the startup
  scan, which used to read a scalar `tags` or `entities` as no tags at all)
  now heal these fields the same way: an empty or null value is an empty
  list, any other scalar is one item, and `tags: a, b` is two tags. A
  mapping is read as an empty list and logged. The file is rewritten with
  real lists on its next update.
- **A semantic search that runs while a note is written no longer fails.**
  Chroma can return a chunk being replaced without its metadata, and one
  such row failed the whole search with `'NoneType' object has no attribute
  'get'`: edge inference skipped the note, or `lithos_retrieve` lost its
  vector scout. The row is now skipped. Seen 3 times on prod and twice on
  staging in December.
- **Literal-mode full-text search no longer fails on ordinary prose.** A
  backtick, `<`, `>` or `=`, a no-break space, or a query with no letter or
  digit was a Tantivy syntax error, so the lexical leg returned nothing:
  Influx retrieves quoting a command such as `` `gh secure` `` hit it 5
  times. An uppercase `AND`, `OR`, `NOT` or `IN` in prose was read as an
  operator (`Why NOT Use Agents` excluded every note containing "use"), or
  as a syntax error; literal mode now reads them as words. Syntax mode is
  unchanged.
- **A rejected update no longer corrupts the source-URL index.** An
  `update` that changed `source_url` and was then refused (a
  `derived_from_ids` naming the note itself, for example) left the note
  unchanged on disk but moved the URL in the index: another note could then
  claim the original URL, and a create with the new URL was refused as a
  duplicate. The update is now validated before any index changes (#456).
- **A directory named `*.md` is not read as a note.** The startup scan
  warned `Is a directory` on every start, and `lithos validate` and
  `lithos reindex` counted it as a file.

### Docs

- `docs/runbooks/llm-model-migration.md`: the end-to-end procedure for
  evaluating and migrating the adjudication LLM — roles and timeline,
  filling the call log, exporting and labelling the golden set, running and
  gating candidates (hosted or local), the staging canary and prod cutover,
  troubleshooting.
- `docs/case-studies/`: reports from deployments. The first one covers a
  self-hosted multi-agent vault that is mostly Brazilian Portuguese: 71
  questions, a paired A/B that changes only `search.embedding_model`
  (hybrid top 10 from 44 to 57 with a multilingual model of the same vector
  size), the limits of the method and how it maps to `evals/retrieval/`
  (#470).
- **The `lithos` agent skill says search first** (plugin 0.4.4, #466):
  `lithos_search` for answers, `lithos_retrieve` when you want a note's
  neighbourhood. The `lithos_search` and `lithos_retrieve` tool descriptions
  say the same.
- **`lithos_search`'s `threshold` default is documented as 0.3,** the value
  the code uses; the tool description and the SPECIFICATION said 0.5 (#478).
- **The `influx-inbox` agent skill** documents the force and tier overrides
  (0.2.0, #446) and reads the note id from `inbox_result.note_id` (0.2.1,
  #488).

### Internal

- Dependencies, all in the lock file: mcp 1.28.1 → 1.30.0 (#453), fsspec
  2026.2.0 → 2026.6.0 (#448), and security updates for six transitive
  packages: authlib, certifi, oauthlib, dnspython, filelock and setuptools
  (#479).
- Refactors with no behaviour change: the tool span and log preamble moved
  into `tool_span`, and `LithosServer.emit` is public (#459);
  `CognitiveMemory.complete_task` owns the task-completion sequence (#458).
- Guardrails: the architecture kit moved to 1.6.0, 1.7.1 and 1.7.3 (#455,
  #482, #490); PR CI now fails on new over-threshold findings (#483); a
  bounded function-length exception for `lithos.tools.tasks.register`
  (#457).
- CI tells the docs site to rebuild when `main` moves (#447).

## [0.6.0] — 2026-10-04

A week of work on `main` since 0.5.0:
- Scoped search and retrieve now rank inside the requested scope (task
  5002185d), so a small area such as a robot's memory notes is no longer
  crowded out, at low latency.
- Task edges can be deleted.
- OpenRouter attributes Lithos spend to its own app.
- The embedding health probe no longer logs a deprecation warning on every
  call.

The tool surface grows from 38 to 39 (`lithos_task_edge_delete`).

### Behaviour changes — read before upgrading

Permitted by the pre-1.0 compatibility policy in `SPECIFICATION.md §1.4`.

- **Scoped searches return different, better results.** `lithos_search` in
  `fulltext`/`semantic`/`hybrid` mode now returns in-scope matches when
  `path_prefix`, `tags`, `author` or `entities` is given. So does
  `lithos_retrieve`'s vector/lexical scouts with `namespace_filter`,
  `tags` or `path_prefix`. These matches used to be crowded out. Callers
  that over-fetched to work around this (a large `limit` or `threshold=0`)
  can drop the workaround.
- **Dependency floors.** `sentence-transformers>=5.4.0` (was 2.2.0) and
  `numpy>=1.22.5` are now declared. numpy was already installed via
  chromadb.
- **No migrations.** The new scope indexes are built in memory at startup,
  so rolling back to 0.5.0 is safe.

### Added — coordination API

#### `lithos_task_edge_delete`: task edges can now be removed (task bd66d57c)

Task edges could be created and listed but never removed, so every
mis-drawn `blocks`, `parent_child` or `waits_on_gate` edge was permanent —
and the `parent_exists` error told callers to "remove the existing
parent_child edge before re-parenting", which was impossible.
`lithos_task_edge_delete(from_task_id, to_task_id, type, agent)` is the
inverse of upsert: a hard delete keyed on the `(from, to, type)` unique
index, echoing the resolved endpoint ids + titles and the `type` removed,
or `edge_not_found` / `invalid_edge_type` as an error envelope. Readiness
and hierarchy are computed live, so dropping a blocking or gate edge can
make the dependent ready immediately — the sanctioned way to release a
waiter from an unwanted gate without falsely completing it — and dropping
a `parent_child` edge lets the child be re-parented. The `parent_exists`
message now names the tool. The agent skill (`task-graph.md`) documents
the new tool; plugin 0.4.1 → 0.4.2.

### Fixed — search

#### Scoped `lithos_search` ranks inside the scope (task 5002185d, part 1)

`lithos_search` used to fetch a small pool from the whole index (semantic
`limit×3` chunks, full-text `limit×5`) and only then drop hits outside the
requested `path_prefix`/`tags`/`author`/`entities`. A small area — a robot's
few memory notes among 100k chunks — was crowded out by better matches
elsewhere, so a scoped search for 3 results usually returned none. In
`fulltext`/`semantic`/`hybrid` modes those filters now resolve to one doc-id
scope from the in-memory corpus index (new namespace and sorted path
indexes, sub-linear) and the backends rank inside it: Tantivy with a
constant-score id filter (BM25 scores unchanged), and Chroma by the cheapest
strategy for the scope's size. A `where`-filtered Chroma query costs ~140 ms
on a tiny scope of a 100k-chunk persistent store, so a scope of up to 200 docs
and 2,000 chunks is ranked exactly in-process from its stored embeddings
(~20 ms for a robot's 57 chunks). A larger scope first widens an unfiltered
pool, which serves broad scopes in a few milliseconds, and then falls back to a
`doc_id $in` filter for scopes up to 30,000 docs (below the ~32.7k SQLite
bound-variable limit of the local store); a scope beyond that, only possible
on a bigger corpus, keeps widening until enough scoped notes surface or the
collection is exhausted. An empty scope returns no results without
querying. `path_prefix` keeps its plain string-prefix
semantics. Graph mode is unchanged. `SearchEngine.full_text_search` /
`semantic_search` / `hybrid_search` gain a `within_ids` argument and
`KnowledgeManager` a `scope_ids()` resolver.

#### Scoped `lithos_retrieve` ranks inside the scope (task 5002185d, part 2)

`lithos_retrieve`'s vector and lexical scouts had the same crowding problem:
they fetched `limit×3` hits from the whole index and only then applied
`namespace_filter` / `tags` / `path_prefix`, so a namespace of a few notes
rarely surfaced. Both scouts now resolve those filters to a doc-id scope
(`KnowledgeManager.scope_ids`) and rank inside it via `within_ids`. The
status and access-scope gate is unchanged.

### Added — LLM synthesis

#### OpenRouter app attribution

The synthesis client now sends `HTTP-Referer` and `X-OpenRouter-Title`, so
OpenRouter reports Lithos spend under its own app instead of "unknown".
Both come from `lcma.llm.app_url` (default
`https://github.com/agent-lore/lithos`) and `lcma.llm.app_title` (default
`lithos`), settable per deployment as `LITHOS_LCMA__LLM__APP_URL` /
`LITHOS_LCMA__LLM__APP_TITLE` (passed through by `docker-compose.yml`).
OpenRouter identifies an app by its referer URL, so give each environment
its own `app_url` to see prod and staging spend separately. Other
OpenAI-compatible endpoints ignore both headers.

### Fixed

- **Embedding health probe** (#438): sentence-transformers 5.4 renamed
  `get_sentence_embedding_dimension` to `get_embedding_dimension`. The old
  name logged a `FutureWarning` on every `/health` call (~12 lines/min on
  prod), so the probe now calls the new name, which raises the floor to
  `>=5.4.0`.

### Internal

- Dependencies: sentence-transformers 5.2.2 → 5.6.0 (#433); pyjwt 2.13.0 →
  2.15.0 (#434), urllib3 2.7.0 → 2.8.0 (#435) and oauthlib 3.3.1 → 4.0.0
  (#437), all indirect. Lithos code does not use oauthlib; it arrives via
  `requests-oauthlib`.
- Comment cleanup across `src/lithos` (#439): restating comments cut and
  three inaccurate ones corrected. No code changes.
- Docs: the 2026-09 state review and LCMA phase-4 direction (#431, #432).

## [0.5.0] — 2026-09-26

Seven weeks of work on `main` since 0.4.0: the LCMA phase-3 groundwork
(salience recalibration, an LLM-synthesis substrate and typed-edge
inference), agent-roster hygiene, optimistic concurrency on tasks,
short id prefixes everywhere, and the 2026-07 architecture-cleanup
roadmap. The tool surface grows from 37 to 38 (`lithos_agent_archive`).

### Behaviour changes — read before upgrading

Permitted by the pre-1.0 compatibility policy in `SPECIFICATION.md §1.4`.
Each is detailed in its own entry below.

- **Error codes tightened for unknown ids.** A 6–35-char task id that
  matches nothing now returns `task_not_found` on every task tool —
  including claim/renew/release, which returned `claim_failed` /
  `claim_not_found`, and status/edge_list/children/finding_list, which
  returned silently empty results. An id shorter than 6 chars that
  matches nothing exactly is `invalid_input`. `lithos_write` with an
  unknown `id` returns a `note_not_found` envelope instead of a
  protocol-level `ToolError`.
- **SSE consumers must handle `event: resync`.** `GET /events` now emits
  a `resync` control event when a reconnecting client's `Last-Event-ID`
  is not in the replay buffer (evicted, or from a previous server run).
  Clients that ignore it will silently miss events, exactly as before —
  the difference is that the gap is now announced.
- **`lcma.llm_provider` is removed**, replaced by the `lcma.llm` config
  block. The old field was never read by any code; a `LITHOS_LCMA__LLM_PROVIDER`
  env var now has no effect.
- **Salience decay stops at a floor** (`lcma.salience_floor`, default
  0.3) instead of decaying to zero, and a new usage signal enters
  reranking. Ranking on existing corpora shifts; run
  `lithos recalibrate-salience` once to lift collapsed rows.
- **Three idempotent startup migrations** on existing databases:
  `agents.archived_at` (+ a `lower(name)` index), `tasks.updated_at`
  (backfilled from `COALESCE(resolved_at, created_at)`, with legacy
  stamps normalised to the canonical serialised form), and the
  `llm_budget` / `edge_inference_log` ledger tables. Rolling back to
  0.4.0 is safe: the older code ignores the extra columns and tables.

### Added — LCMA phase 3 groundwork

#### Salience recalibration: decay-to-floor + usage signal (task e7d8ef60, #402)

Salience — the per-node retrieval-utility signal — had collapsed in prod
(avg 0.076, 86% of nodes ≤ 0.30) because a floor-less daily sweep decayed
every untouched node toward zero and nothing lifted the cold bulk corpus.
Time decay now bottoms out at `lcma.salience_floor` (explicit negative
feedback may still go below). A new non-decaying `usage_score` result
field — log-scaled retrieval frequency plus exponential recency, computed
from counters the rerank pre-fetch already reads, so zero extra queries —
separates learned quality (stored salience) from live popularity. The
previously hard-coded decay/reinforcement constants and composite weights
are now `LcmaConfig` fields (`salience_*`, `rerank_*`, `usage_*`). A new
`lithos recalibrate-salience` CLI command (idempotent; staging-first)
backfills collapsed databases. The pure math lives in `lithos/lcma/salience.py`.

#### LLM-synthesis substrate and typed-edge inference (task 7387506b, #405, #406)

The typed-edge graph was semantically empty in the 2026-07 audit (17%
coverage, two genuine relation types). Lithos can now ask an LLM to
adjudicate typed edges between semantically-close notes.

- **Config:** `lcma.llm` (`LlmConfig`) points at one generic
  OpenAI-compatible chat-completions endpoint — Ollama, llama.cpp, vLLM
  `/v1` shims locally, or a hosted API. **Enabled only when `base_url` is
  set; unset is a strict no-op.** `api_key` is a `SecretStr` hardened
  end-to-end: header-unsafe values are rejected with a value-free
  `ConfigurationError`, and transport errors are sanitised so the key
  can never echo into a log. Env: `LITHOS_LCMA__LLM__BASE_URL`,
  `..__MODEL`, `..__API_KEY`, `..__MAX_OUTPUT_TOKENS` (default 4096),
  `..__DAILY_TOKEN_BUDGET`, `..__MAX_CALLS_PER_DRAIN`,
  `..__CONFIDENCE_FLOOR`, `..__NEIGHBOUR_K`, `..__MIN_SIMILARITY` /
  `..__MAX_SIMILARITY`, `..__SNIPPET_CHARS`, `..__TIMEOUT_SECONDS`.
- **Client:** `lithos/lcma/llm.py`, async httpx, no SDK; JSON-object
  response format; every call recorded in a budget ledger (daily token
  budget) and an inference ledger (idempotency per node + doc version).
- **Worker:** the background enrich drain runs, per created/updated note,
  policy gate → top-K semantic neighbours → pure pre-filter (similarity
  band, same namespace, entity/tag overlap, already-inferred pairs
  skipped) → one LLM call adjudicating all candidates → judgements at or
  above the confidence floor written via `intake.assert_edge` as
  `provenance_type="inferred"`, `weight=confidence`,
  `evidence={rationale, model, confidence}`. Relation types:
  `supports`, `contradicts`, `refines`, `is_example_of`, `depends_on`,
  `analogy_to`. `contradicts` surfaces through the existing conflict
  machinery and is never auto-applied.
- **Cascade-proof:** inference writes stamp `origin=enrich`, so the
  worker drops its own `edge.upserted` events; edge-triggered drains
  never infer; edge writes do not bump the document version.
- **Metrics:** `lcma_llm_calls{outcome}`, token spend, and
  budget-exhaustion counters.

#### `lithos_retrieve` degraded-mode signal (task c36fbdb6, #396, #397)

Responses now always carry `degraded` (bool) and `failed_scouts` (the
canonical names of scouts that ran and raised), so a caller can tell
"one backend down, partial results" from "genuinely empty corpus".
Healthy retrieves gain `degraded: false, failed_scouts: []`; no existing
field changes. New alertable counter `lithos.lcma.scout.failures`,
labelled by scout — the signal that was missing during the 2026-06
ChromaDB outage that silently degraded semantic search for 33 minutes.
Scouts are now registered in one place with shared gating.

#### SSE replay-gap signal (task 87b45d1f, #400)

`EventBus.get_buffered_since` returned an empty list for three
indistinguishable cases — caught up, unknown id, evicted id — so a
reconnecting client that had missed events believed it was in sync. It
now returns `BufferedReplay(events, gapped)`, deciding continuity purely
by presence of the id in the ring, and the `GET /events` endpoint emits
`event: resync` (no `id:` line) when gapped. Presence-based detection is
what makes a reconnect across a server restart correct. New search and
graph conformance suites landed alongside.

### Added — coordination and knowledge API

#### Short id prefixes accepted everywhere; mutating responses echo the resolved id + title (task 83257ced)

Every tool parameter that takes a task or note id now also accepts an
**unambiguous short prefix** (min 6 chars, git-style) — the task lifecycle set,
task edges, `depends_on`/`parent_task_id`/`source_task_id` on create/spawn,
findings, and the note side (read/write/note_update/delete/related/node_stats).
Task prefixes resolve against tasks only, note prefixes against notes only.
An ambiguous prefix fails loudly with `ambiguous_id_prefix` carrying up to 5
`{id, title}` candidates — never a silent pick. Resolution is index-driven on
both sides (PK range scan / sorted in-memory mirror; SPECIFICATION §10.3).

Mutating responses now echo the resolved full id and title
(`task_id`/`title` on task mutations, endpoint ids+titles on edge upsert,
`title` on write/note_update, `id`/`title`/`path` on delete) so callers can
verify what they touched and transcripts retain full ids. Additive keys only.

Behaviour changes (full-length ids are always passed through unchanged):

- An id shorter than 6 chars matching nothing exactly is now `invalid_input`
  (was `task_not_found`/`doc_not_found`/`claim_failed`/silent-empty).
- A 6–35-char task id matching nothing is now `task_not_found` on every task
  tool — including claim/renew/release (were `claim_failed`/`claim_not_found`)
  and status/edge_list/children/finding_list (were silently empty).
- `lithos_write` with an unknown `id` now returns a `note_not_found` envelope
  (was an uncaught `FileNotFoundError` → protocol-level ToolError).

Review round (PR #412): id-bearing fields that *persist or filter* also
resolve, so a display prefix can never become silent wrong state. All are
lenient — an exact or unique-prefix hit resolves to the full id, ambiguity
errors, and anything else (forward references, free-form node ids and
correlation keys) passes through unchanged: `lithos_retrieve.task_id`,
`lithos_write.source_task`, `derived_from_ids`, finding `knowledge_id`, and
asserted-edge endpoints/filters/`winner_id`.

#### Tasks expose `updated_at`, a last-modified stamp bumped by every row write (#415)

Task records now carry `updated_at`, set on create (`= created_at`) and bumped
by every task-row mutation: any `lithos_task_update` (including metadata-only
merges — even `metadata={}`, which changes no keys but still writes the row),
complete/cancel (`= resolved_at`), and reopen. Claim operations
(claim/renew/release) touch only the claims table and never bump the stamp, so
lease heartbeats cannot masquerade as edits. The stamp is returned in
`lithos_task_get`/`lithos_task_list`/`lithos_task_status` (and the ready/
blocked/children pass-throughs), carried in the row-mutating event payloads
(`task.created`/`updated`/`completed`/`cancelled`/`reopened` — not
claimed/released), and echoed in the mutating tool responses so a writer can
record the exact stamp its own write produced without a racy re-read.
Consumers detecting "edited since X" compare stamps for equality. Existing
databases are migrated in place: the column is added at `initialize()` time
with a one-time backfill of `COALESCE(resolved_at, created_at)`.

#### `lithos_task_update` gains compare-and-set and tag set operations (task 6dbc3b80)

Two agents that each read a task, think, and write back can no longer
silently destroy each other's work. `lithos_task_update` accepts an optional
`expected_updated_at` token — the `updated_at` stamp from a prior read or
update echo, compared byte-for-byte. On mismatch nothing is written, no
event is emitted, and the tool returns the canonical error envelope
`{status: "error", code: "version_conflict", message, current_updated_at}`
so the caller can retry from the current stamp without re-reading. Without
the token, behavior is unchanged (last-writer-wins). Note the dialect
difference from the note side: notes keep their top-level
`status: "version_conflict"` write outcome; the task-side conflict is an
error envelope, matching every other task-tool failure.

Two review hardenings make the token collision-proof (#420): every
mutation of an existing task row — update (guarded or not), complete,
cancel, reopen — now reads the prior stamp inside its write transaction
and commits `max(now, prior + 1µs)` instead of the raw wall clock, so no
mutation can reuse or restore a previously issued stamp even when the
clock repeats or moves backward, and a CAS token is invalidated by ANY
intervening write; the committed stamp is echoed in responses and
events. And an idempotent startup migration normalizes legacy
SQLite-format `updated_at` values (`YYYY-MM-DD HH:MM:SS` from the #415
backfill) to the canonical serialized form, so tokens read from migrated
rows byte-round-trip instead of spuriously conflicting.

New `add_tags`/`remove_tags` parameters edit the tag list as set operations
(append without duplicates, drop removals, preserve order), applied
read-modify-write under `BEGIN IMMEDIATE` — so incremental tag edits from
stale reads compose instead of clobbering, which matters now that tags are
a dispatch mechanism (`trigger:` prefixes). They are mutually exclusive
with the wholesale `tags` replace and must not overlap each other.

#### Agent archive and name-collision warning (#423)

The agent roster could only grow: prod held 59 agents for ~15 actors,
most of them auto-registered by a single write and never seen again.

- **`lithos_agent_archive(id, agent)`** retires an agent from the roster.
  It keeps its history (tasks, claims, findings, access log still
  attribute to it) and stays readable via `lithos_agent_info`, but drops
  out of `lithos_agent_list` and the `agents` count in `lithos_stats`.
  Idempotent — the transition is one conditional `UPDATE`, so concurrent
  archives agree on a single stamp and a single event; self-archive
  follows the same contract. Unknown id → `{status: "error", code:
  "agent_not_found"}`. Emits `agent.archived` when newly archived.
- **Any activity resurrects.** Every write by the archived id
  (`ensure_agent_known`) and `lithos_agent_register` clear `archived_at`,
  so "archived" means exactly "no activity since archiving". Note this
  includes tool-name fallback ids such as `lithos_edge_upsert`, which an
  un-attributed edge upsert will bring back — by design.
- **`lithos_agent_list(include_archived=True)`** shows archived agents;
  every row (and `lithos_agent_info`) now carries `archived_at`, `null`
  while active. `lithos inspect agents --include-archived` matches.
- **`lithos_agent_register` warns on a name collision** — a non-empty
  `warnings` list names every other active agent with the same `name`
  (case-insensitive, via an expression index on `lower(name)`).
  Registration never blocks: distinct running instances legitimately
  share a display name. The response gains `warnings: []` on success.
- Startup migration adds `agents.archived_at` and the name index to an
  existing coordination.db, idempotently.

#### `lithos_read` returns the note's `path`

`lithos_read` omitted the note's path — neither top-level nor in
`metadata` — while `lithos_list`, `lithos_write` and `lithos_delete` all
report it, so a client reading by id could not learn where a note lives
(lithos-loom surfaced this as `path=""`). The response now carries
`path` beside `id` and `title`: the file path relative to `knowledge/`,
identical to what `lithos_list` returns, for reads by `id` and by `path`
alike. Additive — no existing key changes.

### Fixed

- **Bare YAML dates in frontmatter broke indexing (#407, #411).** PyYAML
  resolves an unquoted `created: 2026-07-30` to `datetime.date`. On 0.4.0
  any note carrying one under a non-reserved key was silently dropped
  from search (one reporter lost ~25% of a vault); after the corpus-index
  extraction the exception escaped `rebuild()` and stopped the server
  booting, and a bare date in `tags:` poisoned the whole Tantivy rebuild.
  Both YAML ingestion points now normalise `date`/`datetime` values to
  ISO-8601 strings, and the metadata bucket key is total (`default=str`),
  so hand-edited frontmatter can no longer abort the startup scan.
- **Docker: `LITHOS_LCMA__LLM__*` env vars are forwarded into the
  container (#409, #410).** The compose `environment:` whitelist never
  passed them, so LLM synthesis stayed silently disabled in
  compose-managed deployments. The whole family is now passed through;
  `LithosConfig` gained `env_ignore_empty=True` so blank pass-through
  defaults are treated as unset rather than failing int/float parsing.
- **`lcma.llm.max_output_tokens` default raised 1024 → 4096 (#410).**
  Reasoning models spend completion budget on hidden reasoning before
  emitting text; a production-shaped prompt consumed 979 of the 1024-token
  cap and 20 of 23 staging calls failed. The cap is protective, not a
  spend target, so the change costs nothing on non-reasoning models.
- **Guardrail review follow-ups (#380)** and three guardrail-kit
  adoptions (1.0.0, 1.3.2, 1.4.0 — #381, #382, #383).

### Internal — 2026-07 architecture-cleanup roadmap

No MCP behaviour change from any of these; each was drift-checked against
the generated architecture docs.

- **MCP tools extracted into `lithos.tools`** (#372, #373, #374): agents,
  memory/edges, findings/stats, notes, read/search and task tools each
  live in their own module; the monolithic `_register_tools` is gone.
  Tests migrated onto the shared `tests.helpers.call_tool` seam (#375).
- **Enrich, quarantine and supersede note writes route through Corpus
  intake** (#384); **edge-write policy consolidated** with a
  non-spoofable enrich loop-break (#385); **`derived_from` projection
  consolidated into `ProvenanceProjection`** (#386).
- **One composition root** for the component graph (#388); the Core-tier
  reconcile peer retired, completing ADR-0001 (#389).
- **Frontmatter codec** (`lithos.frontmatter_codec`, #390) and the
  **derived corpus index** (`lithos.corpus_index`, #393) extracted out of
  `KnowledgeManager`; provenance BFS given an owner and the scouts'
  cached-meta view collapsed (#394).
- **Shared `AsyncSqliteStore` base** for the edge and stats stores (#398);
  task-feedback validate/apply moved onto `CognitiveMemory` (#399).
- **Agent registry extracted from `coordination.py`** (#425): the `agents`
  table DDL, the `Agent` dataclass and the four registry operations now
  live in `lithos.agent_registry`; `CoordinationService` keeps thin
  delegators with the original signatures. The SQLite datetime codec
  moved to `lithos.sqlite_datetime` as public `parse_datetime` /
  `format_datetime`. Takes `coordination.py` from 3005 lines to 2823,
  clear of the 3050 stop-loss it was about to breach.
- **Architecture guardrails extended** (#379): `docs/generated/` grows
  from 2 artifacts to 21 — metrics with budgets and trends, the MCP tool
  catalog, C4 container and per-component views — all generated by
  `tests/guardrail/` and drift-checked in CI. Zero new runtime
  dependencies.
- **CI publishes only the agent-skill plugins touched by a push** (#414);
  the lithos skill went through 0.3.0 → 0.4.1 across this release
  (short-id backstop, `updated_at` change detection, agent-id lookup
  convention, task graph and 0.4.0 envelopes, the read response shape).
- **Dependency bumps** via Dependabot, including anyio 4.14.2.

---

## [0.4.0] — 2026-07-06

### BREAKING — MCP error envelopes normalized (0.4.0)

Every tool **failure** now uses one canonical envelope:

```json
{"status": "error", "code": "<stable_snake_case>", "message": "<sentence>"}
```

Validation failures carry the reserved code `invalid_input` — including
previously-raising paths such as unparseable datetime filters
(`lithos_list.since`, `lithos_agent_list.active_since`,
`lithos_finding_list.since`). Error envelopes no longer include a `warnings`
key. Precisely: every failure a handler can anticipate (validation and
operational) is returned as this envelope; protocol-level `ToolError`s remain
only for requests rejected by MCP schema validation before the handler runs,
and for unexpected internal exceptions (bugs).

Before / after for a rejected write:

```json
// before
{"status": "invalid_input", "message": "ttl_hours must be ...", "warnings": []}
// after
{"status": "error", "code": "invalid_input", "message": "ttl_hours must be ..."}
```

**What changed, by tool family:**

- `lithos_write` / `lithos_note_update`: boundary-validation rejections and the
  `invalid_input` / `content_too_large` / internal-`error` outcome passthroughs
  now use the canonical envelope (internal errors carry `code: "internal_error"`).
- `lithos_list`, `lithos_task_list`, `lithos_task_ready`, `lithos_task_blocked`:
  `metadata_match` validation rejections now use the canonical envelope.
- Everything else was already canonical and is unchanged.

**What deliberately did NOT change** — actionable write outcomes keep their own
top-level `status` (they carry payloads agents act on): `version_conflict`
(with `current_version`; read-merge-write retry loops keep branching on it),
`duplicate`, `slug_collision`, `path_collision`, all success envelopes, and the
`{"success": ...}` claim/release shapes. Error `code` strings are also
unchanged (`doc_not_found` vs `note_not_found` etc. keep their spellings).

**Migration:** replace any `status == "invalid_input"` branch with
`status == "error" and code == "invalid_input"`, and stop reading `warnings`
off error responses. This partially reverses the earlier pre-0.3 change that
promoted every write-error code to a top-level status — that promotion made
`status` an open set an agent had to enumerate just to detect failure; the
line now sits at "actionable outcome vs failure". Permitted by the pre-1.0
compatibility policy in `SPECIFICATION.md §1.4`.

### Added

- **Free-form metadata on knowledge notes (#305).** `lithos_write` accepts a `metadata` object of arbitrary key/value pairs (scalars or lists), persisted to YAML frontmatter via `KnowledgeMetadata.extra`. `lithos_read` returns it as `metadata.extra`; `lithos_list` includes it on each item. Update semantics mirror `tags`: omit/`null` preserves, `{}` clears, a non-empty dict is an additive per-key merge (per-key `null` deletes). Keys that collide with reserved frontmatter fields are rejected with the canonical error envelope (`status="error"`, `code="invalid_input"` — see the BREAKING entry above).
- **`metadata_match` filter on `lithos_list` and `lithos_task_list` (#306).** Filter by free-form metadata: AND across keys, where each `key: q` matches records whose stored value equals `q` or is a list containing `q` (e.g. `github_repos: ["org/a","org/b"]` matches `{"github_repos": "org/a"}`). Query values are scalars; matching is type-sensitive. `lithos_list` resolves it through an in-memory inverted index (no full scan); `lithos_task_list` pushes it into SQLite via `json_extract`/`json_each`. As part of this, `lithos_list`'s existing equality filters (`tags`, `author`) are now index-backed too.
- **`lithos_task_list` `with_claims` flag.** When set to `true`, each task in the response includes its active (non-expired) claims inline as a `claims` array (same shape as `lithos_task_status`). Defaults to `false`, so existing payloads are unchanged. Lets list views avoid an N+1 of `lithos_task_status` calls. Implementation issues a single batched `WHERE task_id IN (...)` query rather than one per task.

### Changed

- **`lithos_write` error envelopes are now canonical top-level statuses.** Each error code surfaces as `status="<code>"` (e.g. `status="slug_collision"`, `status="invalid_input"`) instead of `status="error"` plus a separate `code` field. Affects `slug_collision`, `invalid_input`, `content_too_large`, and `version_conflict`. `status="error"` is retained as a generic fallback. **MCP-boundary breaking change** — clients that dispatched on `(status, code)` need to dispatch on `status` alone. Permitted by the pre-1.0 compatibility policy in `SPECIFICATION.md §1.4`.
- **`slug_collision` envelopes now include a structured `existing_id` field** (the colliding document UUID) so clients can avoid scraping the message string.
- `WriteResult.error_code` is removed; `WriteResult.status` is the single source of truth and is one of `created` / `updated` / `duplicate` / `invalid_input` / `content_too_large` / `version_conflict` / `error`.

---

## [0.2.0] — 2026-04-12

### Added — LCMA MVP1 (Layered Cognitive Memory Architecture)

- **`lithos_retrieve`** — new cognitive retrieval tool that orchestrates parallel scouts
  (vector, lexical, provenance, task-context) with merge-and-normalize, Terrace 1
  reranking, and audit receipt logging on every call. Returns `reasons`, `scouts`,
  `salience`, `temperature`, `terrace_reached`, and `receipt_id` per result.
- **`lithos_edge_upsert`** — create or update typed edges in `edges.db`.
  Upsert key is `(from_id, to_id, type, namespace)`.
- **`lithos_edge_list`** — query edges from `edges.db` by optional filters
  (`from_id`, `to_id`, `type`, `namespace`).
- **`lithos_write` LCMA fields**: `note_type`, `namespace`, `access_scope`,
  `summaries`, `schema_version` — all optional and additive; existing documents
  are unaffected.
- **`edges.db`** and **`stats.db`** base tables for graph and statistics storage.
- **Receipts logging** — every `lithos_retrieve` call writes an audit receipt
  (`rcpt_*`) for full observability.
- **`lithos_health` removed from MCP surface** — health checks are now HTTP-only
  at `GET /health`.

### Added


- **Structured JSON logging** (`logging_config.py`): all log output is now
  emitted as single-line JSON objects with fields `timestamp`, `level`,
  `logger`, and `message`.  OTEL trace-context extras (`otelTraceID` etc.)
  appear automatically when tracing is active.
  - New dependency: `python-json-logger >= 3.0`.
  - Escape hatch: set `LITHOS_LOG_FORMAT=text` to revert to plain human-readable
    output (useful for local dev or stdio transport).
  - Timestamps always use ISO 8601 with colon-separated UTC offset (`+00:00`).

### Breaking Changes

- **`lithos_semantic` MCP tool removed.** Use `lithos_search` with `mode="semantic"`
  for pure semantic search, or the new default `mode="hybrid"` for best results.
- **`lithos_search` now defaults to hybrid mode.** Existing callers that relied on
  `lithos_search` for full-text-only results will now receive hybrid (BM25 + semantic
  RRF) results instead. Pass `mode="fulltext"` explicitly to restore the previous
  behaviour.
- **`similarity` key renamed to `score` in search results.** Callers migrating from
  `lithos_semantic` that read `result["similarity"]` must update to `result["score"]`.
  All three modes (`hybrid`, `fulltext`, `semantic`) now use a unified `score` field.

### Added

- `lithos_search` now accepts a `mode` parameter (`fulltext` | `semantic` | `hybrid`,
  default: `hybrid`).
- Hybrid search mode merges Tantivy (BM25) and ChromaDB (cosine similarity) results
  using Reciprocal Rank Fusion (RRF, k=60) for improved ranking quality.
- Unknown `mode` values now return a structured `{"status": "error", "code": "invalid_mode", ...}`
  dict instead of raising a `ValueError`.

### Fix: `lithos_read` returns structured error on missing document (issue #102)

Previously, `lithos_read` propagated a raw `FileNotFoundError` as an
MCP-level exception when the requested id or path did not exist.  This
is the most common failure path and a predictable condition, not a crash.

`lithos_read` now catches `FileNotFoundError` and returns a structured
error envelope:

```json
{ "status": "error", "code": "doc_not_found", "message": "..." }
```

### Fix: Consistent error envelopes across all tools (issue #85)

Error handling was inconsistent across tool categories:

- Coordination tools (`lithos_task_claim`, `lithos_task_renew`,
  `lithos_task_release`, `lithos_task_complete`) returned `{ success: false }`
  on failure.
- `lithos_delete` returned `{ success: false }` when the document was not found.

All failure paths now return a standard error envelope:

```json
{ "status": "error", "code": "...", "message": "..." }
```

| Tool | Error code |
|------|-----------|
| `lithos_delete` (not found) | `doc_not_found` |
| `lithos_task_claim` (task missing/closed/conflict) | `claim_failed` |
| `lithos_task_renew` (no active claim) | `claim_not_found` |
| `lithos_task_release` (no matching claim) | `claim_not_found` |
| `lithos_task_complete` (task missing/not open) | `task_not_found` |

**Breaking:** callers that checked `result.get("success") == False` on
coordination tools must be updated to check `result.get("status") == "error"`.
Success paths are unchanged.

### Breaking: `agent` is now required on `lithos_delete` (issue #80)

For audit-trail consistency, `agent` was optional on `lithos_delete` while
it was required on every other mutation tool (`lithos_write`,
`lithos_task_create`, `lithos_task_claim`, `lithos_task_complete`,
`lithos_finding_post`).

`agent` is now a **required** parameter on `lithos_delete`.  Callers that
omit it will receive a `TypeError` from the MCP layer.  This is a breaking
change intended to land before v1.0.
### Schema change — `version` field in frontmatter (issue #45)

PR #55 adds optimistic locking via a `version` integer field in the YAML
frontmatter of every knowledge document.

**Existing documents** written before this change will be treated as
`version: 1` on first read (the field defaults to `1` when absent). No
migration is needed; the field is added automatically the next time a
document is updated.

**New documents** will have `version: 1` written into their frontmatter
at creation time.

**Breaking (update calls only):** the `lithos_write` MCP tool now accepts
an optional `expected_version` parameter.  If provided and the document's
current version does not match, the call returns a `version_conflict`
error.  Callers that do not pass `expected_version` are unaffected.


