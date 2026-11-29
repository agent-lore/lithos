# Search and Retrieval Reference

## Four Search Tools — Full Decision Matrix

| Scenario | Tool |
|----------|------|
| "Does a doc about X already exist?" (before writing) | `lithos_cache_lookup(query="X")` — similarity match |
| "Does a doc from this URL exist?" | `lithos_cache_lookup(source_url="https://...")` — exact match |
| "Find docs about X" (the default, during task work too) | `lithos_search(query="X")` |
| "Find docs about X in project Y" | `lithos_list(content_query="X", tags=["project:Y"])` |
| "What surrounds X?" (associations, not the answer) | `lithos_retrieve(query="X")` |
| Bind completion feedback to task Z | `lithos_retrieve(query="...", task_id="Z", agent_id="<id>")` |
| "What's related to this document?" | `lithos_related(id="<uuid>")` |

---

## `lithos_cache_lookup` — "Does this already exist?"

Use **before creating new knowledge**, especially when you have a source URL:

```
lithos_cache_lookup(
    source_url="https://example.com/article",   # exact dedup via normalized URL index
    max_age_hours=168,                           # 1 week
    min_confidence=0.5
)
```

It answers one of two questions, depending on what you pass:

| Call | Question | How it matches |
|------|----------|----------------|
| `source_url=...` | Is a note from **this URL** stored? | URL index only. A URL miss is a clean miss: nothing similar is returned. `query` is optional |
| `source_url=...`, `query=...`, `semantic_fallback=True` | This URL, **or** a note close to `query`? | URL first; semantic search only if no note from that URL is stored |
| `query=...` only | Does a note **about this** exist? | Semantic search; only notes with cosine similarity ≥ `min_similarity` (default 0.7) count |

- **Read `match` on every result.** `"source_url"` means the note is from that exact source. `"semantic"` means it is only similar, and `score` holds its similarity (a note queried by its own title scores ~0.8–0.9). It is `null` on a clean miss
- **Tune the floor** with `min_similarity`: raise it (~0.85) to catch only near-duplicates, lower it (~0.6) to catch anything on the topic
- Only evaluates up to `limit` candidates (default 3) — quick existence check, not comprehensive
- **Three outcomes**: `hit=True` (fresh, returns full content), `stale_exists=True` (expired, returns `stale_id`), clean miss
- **Key pattern**: If `stale_exists=True` with `match="source_url"`, pass `stale_id` as `id` to `lithos_write` to UPDATE rather than create a duplicate. With `match="semantic"`, the stale note is only similar — `lithos_read` it and update it only if it covers the same thing

---

## `lithos_search` — "Find documents matching this query"

The default for finding knowledge, whether exploring or during task work. On 115 labelled queries (2026-11-28, `evals/runs/20261128-retrieve-vs-search.md` in the Lithos repo) hybrid scored nDCG@10 0.76, semantic 0.60 and `lithos_retrieve` 0.45; hybrid led every general slice at 177 ms median (retrieve 216 ms).

```
lithos_search(query="inbox processing pipeline", mode="hybrid", limit=5)
```

Four modes:

| Mode | When to use |
|------|-------------|
| `hybrid` (default) | Best general-purpose — merges BM25 + cosine similarity via RRF |
| `fulltext` | Exact keyword matching or Tantivy query syntax |
| `semantic` | Meaning matters more than exact words |
| `graph` | Discover related docs by following wiki-links |

- `graph` mode takes `seed_ids=[...]` (starting documents) and `graph_depth` (1–3)
- `entities=["..."]` filters results to docs whose extracted entities contain every listed value (exact match)
- A caller that must get nothing when nothing fits uses `mode="semantic"` with `threshold`. 0.35 is validated on one-sentence robot memories only; on general knowledge queries it rejected none of the queries that had no relevant note, so calibrate on your own queries first

`lithos_search` does not apply LCMA access-scope gating (`access_scope` is advisory, not a security boundary), does not record retrieval for salience, and writes no receipt, so task-completion feedback cannot bind to its results.

---

## `lithos_retrieve` — "What surrounds this topic?"

Use when you want the neighbourhood rather than the answer (associations, context around a topic), or a receipt to bind task feedback to. For finding the answer, `lithos_search` ranks better: beside the lexical and vector scouts, retrieve's association scouts (coactivation, graph, source URL, tags/recency, provenance) mostly return notes unrelated to the query, and the rerank does not push them out. The comparison will be re-run once the coactivation scout is reworked.

```
lithos_retrieve(query="inbox error handling patterns", task_id="...", agent_id="<id>", limit=10)
```

- Runs 10 scouts across multiple backends with Terrace 1 reranking
- Enforces access scopes (`agent_private`, `task` visibility)
- Writes audit receipts — the returned `receipt_id` can be passed to `lithos_task_complete(receipt_id=...)` to bind cited/misleading feedback to this exact retrieval; without it, completion uses your latest receipt for the task, matched on `agent_id`
- `task_id` activates the task_context scout (extra retrieval dimension)
- **Requires LCMA enabled** — returns `{status: "error", code: "lcma_disabled"}` when off; fall back to `lithos_search` yourself

### Scout Weights (for tuning queries)

**Phase A (parallel):**
- `lexical` (0.22) — BM25 full-text via Tantivy (highest weight)
- `vector` (0.21) — semantic similarity via ChromaDB
- `exact_alias` (0.10) — title/alias exact match
- `graph` (0.13) — wiki-link traversal from Phase A seeds
- `coactivation` (0.10) — docs co-retrieved with Phase A results
- `tags_recency` (0.07) — only fires if tags or path_prefix provided
- `source_url` (0.05) — docs sharing source URLs with Phase A results
- `freshness` (0.04) — only fires if query contains "update", "refresh", "recheck", "verify", or "latest"
- `task_context` (0.04) — only fires if `task_id` provided
- `provenance` (0.04) — follows `derived_from_ids` chains

### Practical Retrieval Tips
- Include `task_id` when working within a task
- Use "latest" or "update" in queries when you want fresh content
- Write good titles — they affect exact_alias matching
- Use `[[wiki-links]]` in content — they feed the graph scout
- Cite useful nodes on task completion — coactivation edges strengthen over time

---

## `lithos_list` with `content_query` — "Filter + search together"

Use when searching within a constrained subset:

```
lithos_list(
    content_query="error handling",
    tags=["project:influx"],
    path_prefix="projects/influx/"
)
```

- `tags`, `author`, `path_prefix` are pushed down into the Tantivy query
- `since`, `title_contains` applied as post-filters
- `metadata_match={...}` filters on free-form note metadata — AND across keys; a key matches when the stored value equals it, or is a list containing it (scalar query values only)
- `entities=["..."]` exact-match entity filter
- More efficient than `lithos_search` + manual filtering for constrained queries

---

## `lithos_related` — "What's connected to this doc?"

```
lithos_related(id="doc-uuid", include=["links", "provenance", "edges"])
```

Returns three relationship types:
- **links**: wiki-link graph traversal (BFS depth 1–3)
- **provenance**: `derived_from_ids` chains
- **edges**: typed LCMA edges (flat)
- Plus `related_ids` — deduped union of all referenced IDs

For edge queries **not** centred on one document (e.g. all `contradicts` edges in a namespace), use `lithos_edge_list(from_id=..., to_id=..., type=..., namespace=...)` — all filters optional, AND semantics.

Resolve a `contradicts` edge with:
```
lithos_conflict_resolve(edge_id="...", resolution="accepted_dual|superseded|refuted|merged", resolver="<id>")
```
(`winner_id` required when `resolution="superseded"`.)
