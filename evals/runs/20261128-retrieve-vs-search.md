# Is `lithos_retrieve` a better default than `lithos_search`? Decision run, 2026-11-28

Task b8a3f918. The working assumption since LCMA phase 2 has been that
`lithos_retrieve` (scouts + rerank) should be the default for knowledge
search. This is the first measurement. The run document is
`20261128T162112Z-retrieval.json`; `evals/retrieval/README.md` describes
the set and the labelling standard.

**Decision: switch the default to `lithos_search`.** Hybrid search is the
default for general knowledge queries. For robot recall, semantic search
with a 0.35 similarity floor is confirmed: it supplies nothing when
nothing fits, and it does so at 19 ms median on that slice against 207 ms
for retrieve, whose vector-scout similarity floors equally well but
inside a slower pipeline. That floor is a robot-slice
result; on the general slices it rejected none of the queries with no
relevant note, so no floor is recommended for general priming until one
is validated on that query population. `lithos_retrieve` stays available
for association-style exploration and is re-measured after K0.1
(c837b021) lands.

## What was scored

- **Queries:** 115, pooled at depth 10 on 2026-11-23 against fresh copies of
  prod (Lithos 0.6.0, 7779 notes) and, for the robot slice, staging (5783
  notes). Every method ran in-process on the copy, retrieve as the query's
  own caller with recording off, so the live stores were not touched and
  the agent-private gate behaved as in production.
- **Slices:** dave 27 (`lithos_search` calls from Claude Code transcripts),
  garuda 16 (planning agent), codex-agent-foundations 20, ai-agents-briefing
  6 and hema-events-scout 6 (receipt queries; the two briefing agents
  reword one question each, so their slices were trimmed), robot 40 (raw
  spoken turns from the romulus a5eval sessions, 24 answerable and 16
  filler).
- **Pool:** 2252 query–note pairs (about 20 per query); 115 cases. One case
  pooled only `influx` notes and is in this repo; the other 114 are in the
  private `lithos-evals` repo (`lithos/retrieval/`, commit `5778915`).
- **Labels:** 2252, all `reviewed`. Grades `relevant` 2 / `related` 1 /
  `not` 0: 229 relevant, 154 related, 1869 not. Provenance below.
- **Metrics:** nDCG@10 (graded), P@3, P@5, MRR (relevant only), latency
  p50/p90 on the same host, and a relevance-floor sweep read at 0.35.

## Headline

| method | nDCG@10 | P@3 | P@5 | MRR | p50 ms | p90 ms |
|---|---:|---:|---:|---:|---:|---:|
| **hybrid** (`lithos_search`) | **0.764** | **0.362** | **0.275** | **0.839** | 177 | 260 |
| semantic (`lithos_search`, `semantic_only`) | 0.602 | 0.310 | 0.226 | 0.714 | **7** | **24** |
| retrieve (`lithos_retrieve`) | 0.450 | 0.200 | 0.153 | 0.644 | 216 | 289 |

Populations differ by metric. nDCG@10 is a mean over the 96 queries whose
pool holds a note with positive gain (82 with a `relevant` note, 14 with
only `related` notes). MRR is over the 82 with a `relevant` note. P@3, P@5
and latency are over all 115 queries, so a query with nothing relevant in
its pool contributes 0 precision. The 33 queries with no relevant note in
the pool (20 robot, 13 general) also form the negative bucket of the floor
sweep.

Paired per query, hybrid beats retrieve on nDCG@10 on 86 of 96 queries,
loses on 8, ties on 2. The mean difference is +0.31 nDCG, bootstrap 95%
interval [0.27, 0.36]. Hybrid beats semantic 67–18 (+0.16, [0.12, 0.21]);
semantic beats retrieve 70–23 (+0.15, [0.10, 0.20]). Retrieve finds 53% of
the relevant notes in its top 10; semantic 64%; hybrid 79%. Of hybrid's
top relevant notes, retrieve has 48 in its top 3, 19 at ranks 4–10, and
misses 14 altogether.

## Per slice

| slice | n (rel) | hybrid | semantic | retrieve |
|---|---:|---:|---:|---:|
| dave | 27 (16) | **0.680** | 0.491 | 0.349 |
| garuda | 16 (15) | **0.716** | 0.456 | 0.435 |
| codex-agent-foundations | 20 (19) | **0.742** | 0.449 | 0.315 |
| ai-agents-briefing | 6 (6) | **0.800** | 0.626 | 0.508 |
| hema-events-scout | 6 (6) | **0.971** | 0.852 | 0.626 |
| robot | 40 (20) | 0.839 | **0.869** | 0.616 |

nDCG@10. Hybrid leads every general slice. On the robot slice semantic and
hybrid are level (semantic +0.03, interval [−0.05, 0.11]) and both beat
retrieve; robot memories are one-sentence facts, where lexical overlap adds
little over the embedding.

## Why retrieve loses

Retrieve's ranking is diluted by scouts that return notes unrelated to the
query. Share of each scout's returned notes that were labelled relevant,
over the whole pool:

| scout | notes returned | relevant |
|---|---:|---:|
| scout_vector | 223 | 44% |
| scout_lexical | 335 | 32% |
| scout_provenance | 30 | 7% |
| scout_graph | 206 | 4% |
| scout_tags_recency | 46 | 2% |
| scout_coactivation | 547 | **1%** |
| scout_source_url | 80 | 0% |

Coactivation is the single largest source of candidates and almost never
relevant: this is the popularity loop K0.1 (c837b021) is meant to break,
visible in the 2026-10-04 side-by-side that raised this task and now
measured on the full set. The two content scouts together carry retrieve's
hits; the rerank does not recover from the rest. The eight queries where
retrieve beats hybrid are association-style (`garuda-003` weekly
priorities, `dave-024` belief tracking, robot "Game of Thrones" turns),
which is the use retrieve should keep.

Both hybrid and retrieve return nothing on 5 robot filler turns ("Hmm",
"this"), where there is no lexical hit and the semantic threshold of 0.3
cuts everything; semantic at threshold 0 always fills, which is why its
floor matters.

## Relevance floor

For callers that supply a note only when it fits. Hit rate: share of
queries with a relevant note whose top result clears the floor and is
relevant. False supply: share of queries with nothing relevant where
something clears the floor anyway.

All 115 queries, floor 0.35:

| signal | hit rate | false supply |
|---|---:|---:|
| semantic similarity | 0.585 | 0.394 |
| retrieve composite score | 0.341 | 0.394 |
| retrieve's vector-scout similarity | 0.415 | 0.182 |

The aggregate hides two opposite results. Split by slice:

| signal | robot hit | robot false supply | general hit | general false supply |
|---|---:|---:|---:|---:|
| semantic similarity | 17/20 | **0/20** | 31/62 | **13/13** |
| retrieve composite score | 10/20 | 7/20 | 18/62 | 6/13 |
| retrieve's vector-scout similarity | 17/20 | 0/20 | 17/62 | 6/13 |

Robot slice (40 turns: 24 answerable, 16 filler). The positive bucket is
the 20 answerable turns whose relevant memory is in the pool; the negative
bucket is the 16 filler turns plus the 4 answerable turns whose answer is
not in the pool. Semantic similarity at 0.35 supplies a relevant memory on
17 of the 20 and nothing on any of the 20 negatives. Retrieve's composite
score cannot be floored: at 0.35 it supplies something on 7 of the 20
negatives while hitting half as often. Retrieve's internal vector
similarity ties semantic search on this slice (17/20 hit, 0/20 false
supply), but reaching it costs the whole retrieve pipeline: 207 ms median
on the robot slice against 19 ms for semantic search, about 11×.

General slices (75 queries: 62 with a relevant note, 13 without). The same
0.35 floor on semantic similarity rejects none of the 13 negatives and
passes a relevant top result on half of the positives. Knowledge-base
notes are long documents that score around 0.4 against most queries, so a
similarity floor does not separate "nothing fits" from "something fits"
there the way it does over one-sentence robot memories. A floor for
general priming would need its own calibration on that population, and
nothing here says 0.35 is it.

## Decision and what changes

1. **General knowledge queries: `lithos_search` (hybrid) is the default.**
   Best ranking on every general slice, 177 ms median.
2. **Robot recall: `lithos_search` with `semantic_only` and a 0.35
   similarity floor.** 19 ms median on the robot slice (207 ms for
   retrieve), clean floor; retrieve's vector-scout similarity ties on the
   floor but not on latency.
   Robot-companion already runs this (V53: semantic search, cue threshold
   0.35, deliberate 0.25, path-scoped), so this run confirms its setting
   on a labelled set rather than asking it to change; see task 179e87d9
   for the query-quality follow-ups that the robot slice surfaced. The
   floor is **not** recommended for general priming: on the general
   slices it passed every negative. A supply-only-if-relevant caller over
   the knowledge base needs a floor calibrated on its own queries first.
3. **`lithos_retrieve` is not the default.** It stays for association-style
   exploration ("what is connected to this") and as the subject of K0.1.
   Re-run this eval, same set and labels, when K0.1 lands; the comparison
   is `lithos eval retrieve-score` over the same `--cases`/`--labels` and
   the fingerprints in the run documents.
4. **Docs and skills** (`lithos` agent skill, `docs/`, robot-companion
   AGENTS.md) should say: search first; retrieve when you want the
   neighbourhood rather than the answer. Those edits are follow-ups to
   this PR.

The Morrow pilot (b7db6ba6) was waiting on this answer and is unblocked.

## Label provenance and caveats

- **Proposals:** every pair was first labelled blind (no proposals, no
  ranks) by nine Claude passes with a shared brief, two grades
  (relevant/not), on 2026-11-23.
- **Calibration:** Dave labelled 100 random pairs blind on 2026-11-27.
  Agreement with the proposals was 84% raw, Cohen's kappa 0.42, one-sided:
  14 of 16 disagreements were Dave relevant / proposal not, and Dave wrote
  `related`, not then a grade, five times. He then adjudicated the 20
  differing pairs with both grades visible: 94/100 exact and 97/100 on the
  relevant-versus-rest line. The adjudicated bar is the labelling standard
  in `evals/retrieval/README.md`; `related` replaced `superseded` as the
  gain-1 grade. The 97% figure is post-adjudication; the blind figure is
  84%.
- **Related pass:** the proposals never used `related`, so eleven Claude
  passes re-read the 1929 proposed-`not` pairs under the new standard with
  Dave's 20 adjudications as worked examples, moving 146 to `related` and
  one to `relevant` (`garuda-016`, the 2026-08-31 daily log recording the
  September roadmap). Rates ran 2–21% by slice; planning and briefing
  slices with dense same-period pools ran high. This tier moves nDCG only;
  P@k and MRR do not see it.
- **Status:** Dave's 100 labels are `reviewed` under labeller `dave`; the
  remaining 2152 are `reviewed` under `claude-code-dns` on the strength of
  the calibration. A second blind sample of ~50 fresh pairs after K0.1 is
  the cheap way to check drift.
- **Not measured:** result quality below rank 10, scope-filtered queries
  (every pooled query ran unscoped except as the caller did), Lithos
  versions other than 0.6.0, the effect of K0.1, and any floor value for
  general-slice priming (only 13 general negatives, and 0.35 rejected
  none of them).

Cost: no LLM calls; the pool took about four minutes per method on the
copies, the label passes about two hours of Claude time and about two
hours of Dave's.
