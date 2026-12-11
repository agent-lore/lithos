# A Portuguese vault on Lithos: one setting took hybrid search from 44 to 57 of 71

2026-12-10. Fernando Gomes ([@fhgomes](https://github.com/fhgomes)), Lithos user since v0.2.1. Measurements and analysis were run with Claude Code and went through a separate methodology review before this version was written.

Related: #470 (what the study exposed in the docs and the Docker path), #467 and #468 (watcher fix), #469 (notes without a frontmatter id).

> **The short version.** On a vault that is not in English, the default embedding model adds nothing to Lithos search. Changing one setting to a multilingual model of the same vector size found the right note for 13 more questions out of 71 and lost none. Same index size, same search latency, a slower first index build.

![Right note in the top 10, of 71 questions, by search mode and embedding model](top10-by-model.svg)

## At a glance

Same Lithos build, same 758-note corpus, 71 questions. Only `search.embedding_model` changes.

| | Default model<br>`all-MiniLM-L6-v2` | Multilingual model<br>`granite-embedding-107m-multilingual` | Change |
|---|---|---|---|
| **Hybrid search**, right note in the top 10 | 44 of 71 (62%) | **57 of 71 (80%)** | **13 gained, 0 lost** (p = 0.0002) |
| **Semantic search**, right note in the top 10 | 35 of 71 (49%) | **55 of 71 (77%)** | 22 gained, 2 lost (p < 0.0001) |
| Questions asked in other words than the note uses | 6 of 19 | **14 of 19** | 8 gained, 0 lost |
| English question for a Portuguese note | 5 of 9 | **8 of 9** | 3 gained, 0 lost |
| Questions in the note's own words | 13 of 13 | 13 of 13 | no change |
| Index size on disk | 57 MB | 57 MB | same (both models have 384 dimensions) |
| Search latency, hybrid, median | 152 ms | 149 ms | same |
| First index build, 755 notes on CPU | 24 min | 62 min | 2.6 times slower |
| Memory after indexing | 0.9 GB | 1.3 GB | 0.4 GB more |

Full-text search alone finds 44 of 71. So with the default model on this vault, hybrid is full-text with extra work. With the multilingual model, hybrid is 13 questions better than full-text.

![Hybrid search by question type and embedding model](top10-by-question-type.svg)

## Is this you?

- Your notes are not in English, or are a mix of languages.
- Your agents search before they answer, and they miss notes you know exist, mostly when they ask in other words than the note uses.
- You run Lithos with the default search configuration.

If so, the embedding model is the first thing to check. Nothing else has to change: the notes, the full-text index, the tools and the agents stay as they are.

## Try it on your vault

What we ran, reduced to the steps that matter. Work on a copy of the data directory.

```bash
# 1. The Docker image is offline by default and ships only the default model.
#    Download the new model once into a cache directory on the host.
docker run --rm -e HF_HUB_OFFLINE=0 -e TRANSFORMERS_OFFLINE=0 -e HF_HOME=/hf \
  -v "$PWD/hf-cache:/hf" --entrypoint python <lithos-image> -c \
  "from sentence_transformers import SentenceTransformer as S; S('ibm-granite/granite-embedding-107m-multilingual')"

# 2. Start Lithos with that cache and the model set. An empty index is built on first boot.
docker run -d -e HF_HOME=/hf -e LITHOS_DATA_DIR=/data \
  -e LITHOS_SEARCH__EMBEDDING_MODEL=ibm-granite/granite-embedding-107m-multilingual \
  -v "$PWD/hf-cache:/hf" -v "$PWD/data-copy:/data" -p 127.0.0.1:8766:8765 \
  <lithos-image> python -m lithos.cli serve --transport http --host 0.0.0.0 --port 8765
```

3. Write down 20 questions whose answer note you know. Include some that do not reuse the note's words.
4. Send each one to `lithos_search` on both servers, in `hybrid` and in `fulltext` mode, and check where the right note lands.

If hybrid finds no more than full-text with your current model, you are where we were. We did not test changing the model on an existing index; both of our runs started from an empty data directory (see #473).

## Where it helped, and where it did not

| | Result |
|---|---|
| **Helped** | Questions asked in other words (6 to 14 of 19) and questions in another language than the note (5 to 8 of 9). All 13 gained questions are in the top 5 of the semantic arm. |
| **No change** | Questions that reuse the note's words (13 of 13 either way) and one-term lookups (14 of 15 either way). Full-text already answers these. |
| **Still hard** | Task-style questions that never name the topic: 6 to 8 of 15. |
| **Not established** | First place. The right note is ranked first for 31 questions with the default model and 35 with the multilingual one (5 gained, 1 lost, p = 0.22). |

## The deployment behind the numbers

| | |
|---|---|
| Setup | self-hosted, one owner, Lithos in Docker with `--watch`, vault synced by git |
| Agents | 46 configured in an agent gateway, 17 allowed to reach Lithos, plus interactive coding sessions |
| What they do | search before answering or writing (`lithos_search`, hybrid), write notes, coordinate through tasks and findings |
| Vault | 14,328 Markdown notes, 49.8 MB, mostly Brazilian Portuguese |
| Index | 14,296 documents, 89,007 chunks |
| Search use | 28,241 logged search results in ten weeks |
| In production since | v0.2.1, April 2026 |

## Read this before quoting the numbers

- The 71 questions were written by an LLM from the notes. They are not real agent queries, and almost half were built to share few words with the note.
- The A/B ran on a 758-note subset, 5% of the vault. On the full vault only the default model was measured (hybrid 42 of 71).
- One vault, one language pair, one multilingual model inside Lithos. It was the best of six configurations in a pre-screen on the same questions.

The rest of this page is the full study: environment, corpus, question set, procedure, every table, the limits in order of weight, and how the method compares with the retrieval eval under `evals/retrieval/`.

---

## 1. Summary

This is a case study of one deployment, not a benchmark of Lithos. The question set is synthetic and the A/B corpus is a 5% subset of the vault. Section 11 lists the limits. Section 12 compares the method with the upstream retrieval eval, which is stronger than ours on most points.

**Shown, on 71 questions and a 758-note subset**

- Same Lithos build and same corpus, with only `search.embedding_model` changed from `all-MiniLM-L6-v2` to `ibm-granite/granite-embedding-107m-multilingual`: hybrid search finds the gold note in the top 10 for 57 questions instead of 44. 13 questions gained, none lost (exact sign test, p = 0.00024). Grouped by gold note, 11 groups gained and none lost (p = 0.001).
- The gain sits in the questions that share few words with the note: paraphrase 6 to 14 of 19, cross-language 5 to 8 of 9. Lexical and canonical questions do not change.
- With the default model, hybrid search finds the same number of gold notes as full-text alone: 44 and 44 on the subset, 42 and 42 on the full vault.
- First place is not established: 31 to 35 questions, 5 gained and 1 lost, p = 0.22.
- A property of the fusion step, read in the code and consistent with every case in the data: a note found by only one arm below rank 5 does not reach the hybrid top 10 when `limit` is 10 (0 of 6 kept).

**Suggested, not shown**

- That the gain holds at full vault size. With the default model, the subset is easier than the full vault (semantic arm: 35 against 22 of 71).
- That the effect comes from multilingual training in general. Only one multilingual model ran inside Lithos.
- That the swap costs 2.6 to 4.2 times more CPU time at indexing. Both figures are single measurements on a shared host.

**Not shown**

- Anything about real agent queries. The questions were written by an LLM, and their class mix is ours.
- Graded relevance, answer quality, `lithos_retrieve`, or the effect of changing the model on an existing index.

## 2. Context and use case

A self-hosted, single-owner deployment. One Lithos instance serves agents and interactive coding sessions over an Obsidian vault that is mostly Brazilian Portuguese, with some English.

| Item | Value |
|---|---|
| Clients | agents behind a self-hosted agent gateway, on two runtimes; interactive Claude Code sessions over `/mcp`; shell helpers that call `/mcp` statelessly (a) |
| Agents | 46 configured, 17 allowed to reach Lithos by tool policy (a) |
| Tool surface | 6 of the 39 tools for most agents: `lithos_search`, `lithos_read`, `lithos_related`, `lithos_tags`, `lithos_write`, `lithos_note_update`. One curator agent also has `lithos_delete` (a) |
| Search use | agents call `lithos_search` in hybrid mode before they answer or write. The access log holds 28,241 `search_result` rows from 3 agent ids between 2026-10-02 and 2026-12-10 (a) |
| Not used | `lithos_retrieve`. The `receipts` table has no rows (a) |
| Humans | one owner, editing the same vault in Obsidian |
| How notes arrive | the vault is a git repository synced between a desktop and the server, so many note changes reach the watcher as git checkouts and not as tool calls (a) |

(a) Reported by the operator from the hosts. Not part of the benchmark data files and not re-derived in the review.

Why retrieval matters here: agents are told to search before answering. If the right note is not in the top 10, the agent answers without it or writes a duplicate.

## 3. Environment

### 3.1 Software

| Item | Value |
|---|---|
| Lithos | v0.6.0 (`d2c49bb`) plus five local commits in watcher intake, frontmatter decoding and the knowledge store (`watch_intake.py`, `frontmatter_codec.py`, `knowledge.py`). None of them changes `src/lithos/search.py` |
| Relation to `main` | 22 commits behind `1ff053b`. `src/lithos/search.py` is identical between `v0.6.0` and `1ff053b` (`git diff --quiet`). The only change to the search tool in those commits is docstrings and logging |
| Runtime | Python 3.12 (image `python:3.12-slim`), sentence-transformers 5.6.0, torch 2.13.0 on CPU, chromadb 1.4.1, tantivy 0.25.1, mcp 1.28.1 (lock file at `v0.6.0`) |
| Search settings | code defaults: `semantic_threshold` 0.3, `chunk_size` 500, `chunk_max` 1000. The staging runs set only the embedding model and the device. The production configuration was not re-checked. The harness passed no `threshold` |
| Transport | `serve --transport http`, JSON-RPC over `POST /mcp` |

### 3.2 Hosts

| | Production | A/B staging |
|---|---|---|
| Machine | KVM VPS, 4 vCPU (AMD EPYC 9354P), 16 GB RAM (a) | second KVM VPS, 8 vCPU (AMD EPYC), 24 GB RAM, shared with other workloads (a) |
| OS | Ubuntu 26.04, Docker 29.10 (a) | Ubuntu 24.04 (a) |
| Container limits | 4 GB memory (a) | 3 vCPU, 3 GB memory, `OMP_NUM_THREADS=3`, `MKL_NUM_THREADS=3` |
| Model loading | image default | `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, model cache seeded in a mounted volume |
| Device | CPU | CPU (`LITHOS_SEARCH__DEVICE=cpu`) |

### 3.3 Embedding models

Revisions are the Hugging Face repository heads, checked on 2026-12-10. All were last modified before the runs.

| Model | Revision | Dim | Max sequence (tokens) | Languages on the model card |
|---|---|---|---|---|
| `sentence-transformers/all-MiniLM-L6-v2` (Lithos default) | `1110a24` | 384 | 256 | `en` |
| `ibm-granite/granite-embedding-107m-multilingual` | `d6cffd3` | 384 | 512 | 12, including `pt` |
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | `e8f8c21` | 384 | 128 | 50 |
| `intfloat/multilingual-e5-small` | `614241f` | 384 | 512 | 94 |
| `sentence-transformers/paraphrase-multilingual-mpnet-base-v2` | `4328cf2` | 768 | 128 | 50 |

Only the first two ran inside Lithos. The others appear in the pre-screen (section 9).

## 4. Corpus

All volumes are from the vault commit the gold labels were checked against (2026-12-08). The size statistics of the subset cover 757 of its 758 files.

| | Full vault | A/B subset |
|---|---|---|
| Markdown files | 14,328 | 758 |
| Total size | 49.8 MB | 4.6 MB |
| File size, median / p90 / p99 / largest | 2.2 kB / 5.1 kB / 37.6 kB / 284 kB | 2.6 kB / 14.4 kB / 49.3 kB / 205 kB |
| Files up to 1 kB / 1 to 5 kB / 5 to 30 kB / over 30 kB | 708 / 12,157 / 1,264 / 199 | 140 / 382 / 216 / 19 |
| Automated CVE feed notes | 10,831 (75.6%), median 2.0 kB | 40 (5.3%) |
| Other notes | 3,497, median 2.8 kB, p90 16.0 kB | 718 |
| Files that match a gold label | 81 (0.6%) | 81 (10.7%) |
| Indexed by Lithos at run time | 14,296 documents, 89,007 chunks (run record) | 755 documents (run record) |

The notes outside the CVE feed are project notes, playbooks, decision records, daily logs, meeting and talk transcripts, and agent profiles. Most are in Brazilian Portuguese. The CVE feed is short, uniform and machine-written.

**How the subset was built.** Every gold note, every rival note of the canonical class (41 files, 4 of them also gold), 600 other notes taken at regular intervals from the sorted file list with a 30 kB size cap, and 40 CVE notes. The list is fixed and was the same for both A/B runs.

The subset is not a random sample. Gold notes are 19 times denser in it than in the full vault, and it holds about a fifth of the non-CVE notes. Section 8.6 measures how much easier that makes it.

## 5. Question set

71 questions. Each has a gold label and a class. The questions and labels were written by an LLM (Claude) reading the notes, in two rounds: 41 questions first (lexical, paraphrase, cross-language), then 30 more (canonical, hop). They are not real agent queries. `lithos_search` does not record query text, and this deployment has no receipts to sample from.

| Class | n | Definition | Median query length (words) | Share of the question's content words found in the gold note (median) |
|---|---|---|---|---|
| lexical | 13 | uses words that appear in the note, often in its title | 5 | 1.00 |
| paraphrase | 19 | same need in other words, in Portuguese | 10 | 0.25 |
| cross-language | 9 | question in English for a Portuguese note, or the reverse | 7 | 0.50 |
| canonical | 15 | one distinctive term. The gold note is the short note that defines the topic. Three or more rival notes (daily logs, transcripts, reports) mention the term as often or more | 1 | 1.00 |
| hop | 15 | a task the note applies to, written to share no content word with the note's title or first paragraph | 21 | 0.18 |

The last column was computed after the fact with a simple tokenizer and a stop-word list. It confirms that the classes do what they claim. It also shows that 34 of the 71 questions (paraphrase and hop) were built so that lexical matching has little to work with. The totals in this document depend on that mix.

Other properties a reader should know:

- **Gold labels are path prefixes.** For 61 questions the prefix matches one file. For 8 it matches two, for 1 it matches three, and for 1 it matches a folder of 26 notes. A hit is any returned path that starts with the prefix.
- **Labels are binary and sparse.** One relevant target per question. Other returned notes were never judged.
- **Questions are not independent.** The 71 questions cover 47 distinct gold groups: 32 groups with one question, 7 with two, 7 with three, 1 with four. A typical group of three is one note asked in lexical, paraphrase and cross-language form. Paired tests below are given per question and per group.
- **Canonical class.** In 9 or 10 of the 15 questions at least one rival note mentions the term more often than the gold note (the count depends on how spelling variants are treated).
- **Hop class.** An automated check finds 12 of 15 with no shared content word with the note's title, first heading or first paragraph. Three share one to three words.

**Made-up examples.** These illustrate the classes on an invented home-baking vault. None is a real question.

| Class | Example question | Gold note in the example |
|---|---|---|
| lexical | `cronograma de alimentação do levain` | a note titled "Cronograma de alimentação do levain" |
| paraphrase | `como manter o fermento natural vivo quando eu viajo por duas semanas` (how do I keep the starter alive while I travel for two weeks) | the same feeding-schedule note |
| cross-language | `how often should I feed the sourdough starter` | the same note, written in Portuguese |
| canonical | `autólise` | a short note that defines autolysis. Rivals: baking-day logs that mention it more often |
| hop | `Vou assar amanhã cedo e a cozinha está a 14 graus; posso deixar a massa na bancada a noite toda?` (I bake early tomorrow and the kitchen is at 14 degrees; can the dough stay on the counter overnight?) | a note with a fermentation time table by temperature, whose title and first paragraph share no content word with the question |

## 6. Procedure

1. **Production arm.** The 71 questions were sent to the live production instance (full vault, default model) on 2026-12-09.
2. **A/B arms.** A staging container built from the same source as production (v0.6.0 plus the five local commits) was started twice from an empty data directory holding a copy of the 758-note subset. The first boot built the full-text and vector indexes. One run used the default model, the other set `LITHOS_SEARCH__EMBEDDING_MODEL=ibm-granite/granite-embedding-107m-multilingual`. Nothing else differed.
3. **Calls.** For each question, one `tools/call` to `lithos_search` per mode (`hybrid`, `fulltext`, `semantic`) with `limit: 10`, no `threshold`, no filters. One pass per configuration, no repeats.
4. **Scoring.** The rank of a question is the position of the first returned `path` that matches its gold prefix, after lower-casing and stripping the extension. No match in the 10 results is a miss.
5. **Re-derivation.** For this document every rank was recomputed from the stored result lists and compared with the published rank table. There were no differences. The full-text result lists of the two staging runs are identical for all 71 questions, which is the expected behaviour for an arm that does not use the embedding model.

One detail matters for reading the full-text arm. `lithos_search` with `mode="fulltext"` passes the query to Tantivy as query syntax. The full-text leg inside `hybrid` escapes the query first (literal mode). So the full-text arm here is not exactly the full-text leg of hybrid. One question (H15, the only one with an unpaired apostrophe) returned zero results in `fulltext` mode on both corpora while hybrid returned ten. See observation 5 in section 10.

## 7. Metrics

- **Top 1, top 3, top 5, top 10**: number of questions whose gold note is at or above that rank. With one target per question this is success at k.
- **MRR**: mean of 1/rank of the gold note, 0 for a miss, over all 71 questions.
- **nDCG@10, binary**: gain 1 at the rank of the first gold note, ideal DCG 1. This is not the graded nDCG of the upstream eval and must not be compared with it.
- **P@3, P@5**: computed as upstream does, counting only gold notes as relevant. With one gold note per question P@3 cannot exceed about 0.33. One question has a folder-level label and can score higher.
- **Unlabelled share**: the share of returned top-10 slots that hold a note without any label. Upstream reports this so that a thin pool shows. Ours is 90% or more in every arm.

Uncertainty:

- Counts out of 71 carry a 95% Wilson interval.
- Paired comparisons use an exact two-sided sign test on the questions whose outcome changed, and a bootstrap 95% interval for the difference (10,000 resamples). Both are given per question and per gold group.
- Classes have 9 to 19 questions. They are reported as counts only.

## 8. Results

### 8.1 A/B on the 758-note subset

| Mode | Model | Top 1 | Top 3 | Top 5 | Top 10 | Top 10 share (95% CI) | MRR | nDCG@10 binary | P@3 | P@5 | Unlabelled |
|---|---|---|---|---|---|---|---|---|---|---|---|
| fulltext | n/a | 31 | 40 | 43 | 44 | 0.62 (0.50 to 0.72) | 0.509 | 0.536 | 0.207 | 0.138 | 92% |
| hybrid | MiniLM (default) | 31 | 39 | 41 | 44 | 0.62 (0.50 to 0.72) | 0.501 | 0.530 | 0.202 | 0.130 | 93% |
| hybrid | Granite multilingual | 35 | 47 | 51 | 57 | 0.80 (0.70 to 0.88) | 0.596 | 0.646 | 0.244 | 0.163 | 90% |
| semantic | MiniLM (default) | 19 | 31 | 33 | 35 | 0.49 (0.38 to 0.61) | 0.355 | 0.389 | 0.160 | 0.104 | 94% |
| semantic | Granite multilingual | 33 | 46 | 52 | 55 | 0.77 (0.66 to 0.86) | 0.576 | 0.625 | 0.239 | 0.166 | 90% |

### 8.2 Paired comparisons

| Comparison | Metric | Gained / lost | p (questions) | Gained / lost by gold group | p (groups) | Difference | 95% CI, questions | 95% CI, groups |
|---|---|---|---|---|---|---|---|---|
| hybrid, MiniLM to Granite | top 10 | 13 / 0 | 0.00024 | 11 / 0 | 0.00098 | +13 | +7 to +20 | +6.8 to +19.2 |
| | top 1 | 5 / 1 | 0.22 | 5 / 1 | 0.22 | +4 | 0 to +9 | 0.0 to +8.6 |
| | MRR | | | | | +0.095 | +0.048 to +0.148 | +0.047 to +0.141 |
| semantic, MiniLM to Granite | top 10 | 22 / 2 | 0.00004 | 18 / 2 | 0.0004 | +20 | +12 to +29 | +11.3 to +28.1 |
| | top 1 | 18 / 4 | 0.0043 | 15 / 1 | 0.0005 | +14 | +6 to +22 | +7.5 to +20.7 |
| fulltext to hybrid MiniLM | top 10 | 1 / 1 | 1.0 | 1 / 1 | 1.0 | 0 | -3 to +3 | -2.9 to +3.0 |
| | top 1 | 4 / 4 | 1.0 | 4 / 4 | 1.0 | 0 | -6 to +6 | -5.7 to +5.6 |
| fulltext to hybrid Granite | top 10 | 13 / 0 | 0.00024 | 12 / 0 | 0.0005 | +13 | +7 to +20 | +7.3 to +18.9 |
| | top 1 | 6 / 2 | 0.29 | 6 / 2 | 0.29 | +4 | -1 to +10 | -1.1 to +9.5 |

Reading:

- The model swap adds gold notes to the hybrid top 10 and removes none. The interval for the size of the gain is wide: 7 to 20 questions of 71.
- With the default model, hybrid and full-text are indistinguishable on this set, in the top 10 and in first place. The one question hybrid gained over full-text is H15, the question where `fulltext` mode returned nothing (section 6). So the count for the two rows that start from full-text may be off by one.
- No comparison establishes a change in first place for hybrid.
- The table holds 8 of the 12 sign tests we ran in total. The other four involve the other system mentioned in section 10. With a Holm correction over all 12, the three top-10 gains in the table and the semantic top-1 gain stay below 0.05.

### 8.3 By class

Gold note in top 1 / top 3 / top 10.

| Class | n | fulltext | hybrid MiniLM | hybrid Granite | semantic MiniLM | semantic Granite |
|---|---|---|---|---|---|---|
| lexical | 13 | 12 / 13 / 13 | 9 / 11 / 13 | 11 / 13 / 13 | 7 / 9 / 9 | 10 / 12 / 12 |
| paraphrase | 19 | 6 / 6 / 6 | 6 / 6 / 6 | 6 / 8 / 14 | 1 / 5 / 5 | 6 / 9 / 15 |
| cross-language | 9 | 1 / 4 / 6 | 3 / 4 / 5 | 4 / 6 / 8 | 3 / 4 / 5 | 5 / 6 / 8 |
| canonical | 15 | 10 / 14 / 14 | 9 / 13 / 14 | 10 / 14 / 14 | 7 / 11 / 12 | 7 / 12 / 12 |
| hop | 15 | 2 / 3 / 5 | 4 / 5 / 6 | 4 / 6 / 8 | 1 / 2 / 4 | 5 / 7 / 8 |

Paired, hybrid MiniLM to hybrid Granite, top 10: lexical 0 gained and 0 lost, paraphrase 8 and 0 (p = 0.008), cross-language 3 and 0 (p = 0.25), canonical 0 and 0, hop 2 and 0 (p = 0.5). Only the paraphrase class supports a claim on its own.

By round: the 41 questions of the first round go from 24 to 35 (11 gained, 0 lost). The 30 added later go from 20 to 22 (2 gained, 0 lost).

Eleven questions are missed by every Lithos arm on the subset: 3 paraphrase, 1 cross-language, 1 canonical, 6 hop.

### 8.4 Where the gain comes from

The 13 gained questions, by rank of the gold note:

| Rank | 1 | 2 | 3 | 4 | 5 | 6 to 10 |
|---|---|---|---|---|---|---|
| semantic arm, Granite | 6 | 3 | 0 | 3 | 1 | 0 |
| hybrid, Granite | 1 | 3 | 0 | 4 | 0 | 5 |

All 13 are in the top 5 of the semantic arm. In hybrid, 8 are. In the MiniLM run, 11 of the 13 were found by neither arm. The other two were found by one arm only, at ranks 7 and 9, and did not reach the hybrid top 10.

So the gain comes from the semantic arm, and the fusion step places a semantic-only hit at about twice its semantic rank. The next section shows why.

### 8.5 Fusion behaviour

`hybrid_search` asks each backend for `limit` results, merges the two lists with reciprocal rank fusion (k = 60) and keeps the first `limit`. Two consequences follow from the arithmetic. Both are visible in the data.

**A note in both lists always outranks a note in one list.** The lowest score for a note in both top-10 lists is 2/70 = 0.029. The highest score for a note in one list is 1/61 = 0.016. So a note that full-text ranks first and the semantic arm does not return is placed below every note that appears in both lists.

| Corpus and model | Full-text first, hybrid not first | Of those, gold absent from the semantic top 10 | Hybrid first, full-text not first | Net change in first place |
|---|---|---|---|---|
| subset, MiniLM | 4 | 3 | 4 | 0 |
| subset, Granite | 2 | 2 | 6 | +4 |
| full vault, MiniLM | 5 | 4 | 6 | +1 |

In 9 of the 11 demotions the semantic arm had missed the gold note. Eight of the 11 are lexical questions. On the 13 lexical questions the gold note is first in 12 with full-text, 9 with hybrid and MiniLM, and 11 with hybrid and Granite. A semantic arm that returns the gold note more often produces fewer demotions.

**With `limit` 10, each arm contributes about its top 5.** When the two lists do not overlap, the fused list alternates between them. A note found by one arm only at rank r lands near position 2r.

| Corpus and model | Gold found by one arm only at rank 1 to 5: kept in hybrid top 10 | At rank 6 to 10: kept |
|---|---|---|
| subset, MiniLM | 11 of 11 | 0 of 2 |
| subset, Granite | 18 of 18 | 0 of 3 |
| full vault, MiniLM | 21 of 21 | 0 of 1 |

With Granite on the subset, full-text finds 44 gold notes, the semantic arm 55, either of them 60, and hybrid 57.

### 8.6 Full vault, default model

| Mode | Top 1 | Top 3 | Top 5 | Top 10 | Top 10 share (95% CI) | MRR | nDCG@10 binary |
|---|---|---|---|---|---|---|---|
| fulltext | 23 | 40 | 41 | 42 | 0.59 (0.48 to 0.70) | 0.441 | 0.479 |
| hybrid | 24 | 38 | 40 | 42 | 0.59 (0.48 to 0.70) | 0.427 | 0.467 |
| semantic | 14 | 17 | 18 | 22 | 0.31 (0.21 to 0.42) | 0.226 | 0.245 |

Hybrid against full-text on the full vault: top 10, 1 gained and 1 lost. Top 1, 6 gained and 5 lost.

By class, top 10, hybrid: lexical 13 of 13, paraphrase 6 of 19, cross-language 5 of 9, canonical 14 of 15, hop 4 of 15.

The same model and questions on the two corpora show how much easier the subset is:

| Mode (MiniLM) | Full vault, top 1 / top 10 | Subset, top 1 / top 10 |
|---|---|---|
| fulltext | 23 / 42 | 31 / 44 |
| hybrid | 24 / 42 | 31 / 44 |
| semantic | 14 / 22 | 19 / 35 |

The semantic arm is the one the A/B changes, and it is the arm that the subset helps most. The Granite model was not run on the full vault. Its result there is unknown.

The CVE feed is 76% of the vault but is rare in the production results for these questions: 12 of 696 returned notes in full-text mode, 44 of 651 in semantic mode, 25 of 710 in hybrid. The extra difficulty of the full vault comes mostly from the other 3,500 notes.

### 8.7 Semantic threshold

The harness used the default `semantic_threshold` of 0.3 for both models.

| | MiniLM | Granite |
|---|---|---|
| Questions (of 71) where the semantic arm returned fewer than 10 results | 8 | 0 |
| Questions where it returned none | 1 | 0 |

None of the 13 questions gained in hybrid is among those 8, so the hybrid gain is not a threshold effect. In the semantic arm at most 1 of the 22 gains could be. Similarity scores were not recorded, so we cannot say where a relevance floor would sit for either model on this vault. A floor tuned with one model should not be assumed to hold with another.

### 8.8 Cost

| | MiniLM | Granite | Source |
|---|---|---|---|
| First-boot index of the subset, 3 vCPU | about 24 min | about 62 min | run record, one measurement each |
| Encoding throughput in the pre-screen | 6.7 notes/s | 1.6 notes/s | pre-screen log |
| Container memory after indexing | 0.9 GB | 1.2 to 1.3 GB | run record |
| Index on disk (`.chroma` + `.tantivy`) | 57 MB | 57 MB | run record |
| Hybrid latency, median / p90 | 152 / 357 ms | 149 / 344 ms | result files, one pass |
| Semantic latency, median / p90 | 135 / 379 ms | 93 / 334 ms | result files, one pass |

The staging host was shared and its load changed between runs. The two indexing measurements give ratios of 2.6 and 4.2. Part of the 4.2 is the longer sequence limit (512 tokens against 256). Latency is client-side over loopback HTTP and shows no difference we would claim. Both models have 384 dimensions.

## 9. Model pre-screen

Before the A/B, six configurations were compared outside Lithos to pick one model. For each question, 418 candidate notes (every gold and rival note plus 300 notes at regular intervals) were ranked by cosine similarity, using the first 1,500 characters of each note body. `sentence-transformers` 5.6.0, CPU, no search system involved.

| Model | Dim | Max sequence | Notes/s | Top 1 | Top 10 | MRR | Paraphrase top 10 (19) | Hop top 10 (15) |
|---|---|---|---|---|---|---|---|---|
| all-MiniLM-L6-v2 | 384 | 256 | 6.7 | 22 | 38 | 0.377 | 6 | 3 |
| paraphrase-multilingual-MiniLM-L12-v2 | 384 | 128 | 10.0 | 24 | 43 | 0.426 | 11 | 4 |
| multilingual-e5-small, no prefixes | 384 | 512 | 1.9 | 29 | 45 | 0.498 | 11 | 3 |
| multilingual-e5-small, `query: ` and `passage: ` | 384 | 512 | 1.9 | 33 | 50 | 0.551 | 13 | 4 |
| paraphrase-multilingual-mpnet-base-v2 | 768 | 128 | 2.5 | 28 | 54 | 0.542 | 13 | 7 |
| granite-embedding-107m-multilingual | 384 | 512 | 1.6 | 45 | 61 | 0.724 | 16 | 8 |

Two cautions:

- **Truncation is confounded with model quality.** A 1,500-character input is cut at each model's sequence limit. The two 128-token models saw roughly the first third of the text. Inside Lithos, chunks target 500 characters, so this handicap would not apply. The order of the multilingual models in this table should not be read as a ranking.
- **The pre-screen used the same 71 questions as the A/B.** Choosing the best of six configurations and then measuring it on the same questions biases the A/B gain upward. The size of that bias cannot be estimated from the data, because the pre-screen kept only aggregates.

How well the pre-screen predicted the result inside Lithos, for the two models that ran in both:

| | Pre-screen | Lithos semantic | Lithos hybrid |
|---|---|---|---|
| MiniLM, top 10 | 38 | 35 | 44 |
| Granite, top 10 | 61 | 55 | 57 |
| Difference | +23 | +20 | +13 |
| MiniLM, top 1 | 22 | 19 | 31 |
| Granite, top 1 | 45 | 33 | 35 |
| Difference | +23 | +14 | +4 |

It predicted the direction, and the size for the semantic arm in the top 10. It overstated first place, and it overstates the effect on hybrid, where full-text already covers the lexical and canonical questions.

## 10. Observations

Each item says what it rests on. Items marked "data" hold for this question set and corpus only.

1. **Default model on Portuguese text: no recall gain from the semantic arm.** Hybrid and full-text find the same number of gold notes, 44 and 44 on the subset and 42 and 42 on the full vault, with a paired interval of about 3 questions either way. The model card of `all-MiniLM-L6-v2` lists English only. (data, model card)
2. **A multilingual model of the same dimension recovers questions that neither arm found before.** 13 gained, 0 lost in the top 10, concentrated in paraphrase and cross-language questions. (data)
3. **Fusion at depth `limit` drops single-arm hits below rank 5** and places a semantic-only hit at about twice its semantic rank. (code, data: 0 of 6 kept, 50 of 50 kept at ranks 1 to 5)
4. **A first-place full-text match that the semantic arm misses is ranked below every note present in both lists.** This is where hybrid loses first place to full-text on lexical questions. (code, data: 9 of 11 demotions)
5. **`mode="fulltext"` can return an empty list for a natural-language query.** The tool passes the query as Tantivy syntax, and the code path for a parse failure returns an empty list with a server-side warning. One of 71 questions, the only one with an unpaired apostrophe, returned nothing on both corpora with no error in the response. We did not read the server log, so the cause is inferred from the code. (code, data: 1 question)
6. **The semantic threshold is relative to the model.** At 0.3 the default model returned fewer than 10 results for 8 of 71 questions and the multilingual model for none. (data) The `lithos_search` docstring and the specification give the default as 0.5, while `SearchConfig.semantic_threshold` is 0.3. (code)
7. **Canonical notes are found but not always first.** The gold note is in the top 10 for 14 of 15 canonical questions in every hybrid and full-text arm, and first for 8 to 10. The model swap does not change this class in the top 10. (data)
8. **Hop questions stay hard.** Best result 8 of 15. Six of the 15 are missed by every arm. (data)
9. **Changing the model in the Docker image needs a step the docs do not mention.** The image sets `HF_HUB_OFFLINE=1` and bakes only the default model. A Dockerfile comment says to override the flag. The README and the configuration docs do not mention it, and do not say that the default model is English-only. (code, docs)
10. **There is no setting for query and document prefixes.** In the pre-screen, `multilingual-e5-small` scored 50 with prefixes and 45 without. (code, pre-screen)
11. **The index does not record which model built it.** The Chroma collection metadata holds only the distance space. We did not test changing the model on an existing index. Both A/B runs started from an empty directory. (code, not tested)
12. **A search-only deployment has nothing to build a golden set from.** `lithos_search` writes `search_result` rows without the query text. Receipts are written only by `lithos_retrieve`, so `eval_retrieval_queries.py from-receipts` has no input here. (code)
13. **A note whose frontmatter does not parse is missing from search with no signal to the caller.** One gold note (question C15) has an unquoted colon in its `title`. It is in neither index, and every search for its topic returns the derivative notes instead. The other system in the comparison repaired the frontmatter on import and ranked the note first. (data: 1 note, confirmed by a scoped search on production)

For context only: on the same subset, another open-source system (gbrain v0.60.816.0) found 45 of 71 with keyword search alone, against 44 for Lithos full-text (paired: 3 gained, 4 lost). Its hybrid mode with a different multilingual model found 49. The two systems differ in embedding model and chunking, so this is not a head-to-head.

## 11. Limits

In order of how much they restrict the conclusions.

1. **Synthetic questions and an arbitrary class mix.** Written by an LLM from the notes. Almost half were built to avoid the note's words. The totals say nothing about the queries agents actually send.
2. **The A/B corpus is 5% of the vault, with every gold note in it.** With the same model, the semantic arm finds 35 gold notes on the subset and 22 on the full vault. The multilingual model was not measured at full size.
3. **The model was selected on the same questions it was evaluated on**, and 11 of the 13 gains come from the 41 first-round questions that motivated the test.
4. **One binary gold label per question, no pooling, one LLM labeller, no blind human sample.** 90% or more of the returned notes are unjudged. A returned note that also answers the question counts as a miss. Three labels are folder-level.
5. **Questions share gold notes.** Handled with group-level tests, which agree with the question-level ones.
6. **The full-text arm is not the full-text leg of hybrid** (section 6). This affects one question that we know of.
7. **One run per configuration.** No repeats, no variance estimate for the vector index. Cost figures are single measurements on a busy host.
8. **Three of the 758 subset files were not indexed, and one of them is a gold note.** The gold note of question C15 has a frontmatter `title` with an unquoted colon, which is not valid YAML. Lithos does not index a file whose frontmatter fails to parse, so C15 is a miss in every Lithos arm on both corpora for an ingestion reason, not a ranking one. A scoped search on production confirms the note is absent from the index. The other two files were not identified.
9. **One vault, one language pair, one owner.** The LLM that wrote the questions belongs to the same model family that ran the measurements.
10. **Retrieval only.** No answer quality, no `lithos_retrieve`, no graph or coordination features.

## 12. Relation to the upstream retrieval eval

The upstream golden set (`evals/retrieval/`, decision run `20261128-retrieve-vs-search.md`) concluded that hybrid search is the default, on 115 real queries over an English vault of 7,779 notes. This study does not contradict that. It covers a case that set does not: a non-English vault with the default model.

| | Upstream eval (2026-11-28) | This study |
|---|---|---|
| Queries | 115, from receipts, agent transcripts and spoken turns | 71, written by an LLM from the notes |
| Corpus | copies of production and staging, 7,779 and 5,783 notes | a 758-note subset for the A/B; the full vault for the default model only |
| Language | English | Brazilian Portuguese, some English |
| Judged pairs | 2,252, every pooled query-note pair | 71 gold labels; other returned notes unjudged |
| Grades | relevant / related / not | binary |
| Label quality | blind proposals, blind human sample of 100, adjudication | one LLM labeller, no human sample |
| Metrics | graded nDCG@10, P@3, P@5, MRR, latency, relevance floor | success at k, MRR, binary nDCG@10; no floor analysis |
| Methods compared | hybrid, semantic, retrieve | fulltext, hybrid, semantic, for two embedding models |
| Design | one snapshot, methods compared | paired A/B with one factor changed |

What converts to the upstream format today, and what does not:

| Upstream file | Status |
|---|---|
| `queries.jsonl` | Convertible: id, text, class as `slice`, empty `scope`. The text is private, so it would be a private slice. There is no real `source`. |
| `cases.jsonl` | Not convertible. We stored paths, not note ids, scores or text heads, and did not run semantic at threshold 0 or `lithos_retrieve`. It has to be pooled again with `lithos eval retrieve-pool` on a copy of each data directory. |
| `labels.jsonl` | Only the gold notes, as `relevant`, once paths are mapped to ids. The rest of the pool needs grading. From the stored results the pool is about 1,470 query-note pairs for hybrid and semantic over both models. A Portuguese-reading reviewer is needed for the blind sample. |
| Run document | Would come from `lithos eval retrieve-score` after the two steps above. |

Two things we ran into while mapping:

- The harness has fixed methods (`hybrid`, `semantic`, `retrieve`) and requires unique case ids across the files it loads. Comparing two embedding models means two case files with the same ids, scored in separate calls. There is no full-text method.
- Query text for a search-only deployment has to come from outside Lithos (gateway logs or agent transcripts).

What we can do next, if it is useful to the project: index two copies of the full vault at one commit, one per model, pool both with the upstream harness, grade the pool to the upstream labelling standard with a blind human sample, record scores, and contribute the run document. The pooled cases contain note text and would stay in a private slice.

## 13. Reproduction notes

Shareable, in this folder:

- `ranks_by_question.json`: rank of the first gold note per question id and arm, 0 for a miss.
- `groups_by_question.json`: question id to an opaque gold-group id.
- The totals, intervals, paired tests, per-class counts and fusion tables of sections 8.1 to 8.3, 8.5 and 8.6 can be recomputed from the two files above (exact two-sided sign test, Wilson intervals, bootstrap with 10,000 resamples, seed 7). The rank distribution of section 8.4 can be read from the rank file. The script we used is available on request.

Scripts used for the runs (generic, not included here, available on request):

- `lithos_run.py`: sends a question file to `lithos_search` over `POST /mcp` in the three modes and stores the returned paths and the client-side latency.
- `score_v2.py`: rank of the first gold match, success at 1, 3, 5 and 10, MRR, by class.
- `prescreen.py`: the model comparison of section 9. Arguments: vault directory, question file, model, optional query and document prefixes.
- `lithos_staging.sh`: starts the staging container with a given embedding model, the resource limits and the offline model cache.

Not shared: the question file, the gold paths, the subset file list and the returned result lists. They name private notes. P@3, P@5, the unlabelled share, the threshold counts and the latency percentiles were computed from the result lists and cannot be recomputed from the shared files.

To repeat the A/B on another vault: fix a commit, copy the corpus into an empty data directory, start the server once per model with `LITHOS_SEARCH__EMBEDDING_MODEL` set and a pre-seeded Hugging Face cache, wait for the first-boot index, run the question file, score. To measure the full-text leg of hybrid exactly, call `mode="hybrid"` with `threshold=1.0`: the semantic arm then returns nothing and the result is the escaped full-text leg. We did not run this.

## Appendix A. Rank of the gold note per question

`-` means not in the top 10. Group is the gold group of section 5: questions with the same group share a gold note. Columns 4 to 6 are the full vault with the default model. Columns 7 to 11 are the A/B subset.

| Id | Class | Group | Full FT | Full hybrid | Full semantic | FT | Hybrid MiniLM | Semantic MiniLM | Hybrid Granite | Semantic Granite |
|---|---|---|---|---|---|---|---|---|---|---|
| L01 | lexical | g01 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| L02 | lexical | g02 | 2 | 3 | - | 1 | 1 | 1 | 1 | 1 |
| L03 | lexical | g03 | 1 | 1 | - | 1 | 1 | 1 | 1 | 2 |
| L04 | lexical | g04 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| L05 | lexical | g05 | 1 | 2 | - | 1 | 3 | - | 1 | 1 |
| L06 | lexical | g06 | 1 | 2 | - | 1 | 1 | 2 | 1 | 1 |
| L07 | lexical | g07 | 2 | 6 | - | 2 | 7 | - | 2 | 2 |
| L08 | lexical | g08 | 2 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| L09 | lexical | g09 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| L10 | lexical | g10 | 1 | 3 | 10 | 1 | 1 | 2 | 1 | 1 |
| L11 | lexical | g11 | 1 | 4 | - | 1 | 4 | - | 2 | - |
| L12 | lexical | g12 | 1 | 1 | - | 1 | 1 | 1 | 1 | 1 |
| L13 | lexical | g13 | 1 | 1 | - | 1 | 2 | - | 1 | 1 |
| P01 | paraphrase | g01 | - | - | - | - | - | - | 8 | 4 |
| P02 | paraphrase | g03 | - | - | - | - | - | - | - | 9 |
| P03 | paraphrase | g05 | - | - | - | - | - | - | 8 | 4 |
| P04 | paraphrase | g06 | - | - | - | - | - | - | 6 | 4 |
| P05 | paraphrase | g04 | - | - | - | - | - | - | 2 | 1 |
| P06 | paraphrase | g09 | - | - | - | - | - | - | - | - |
| P07 | paraphrase | g14 | - | - | - | - | - | - | 2 | 1 |
| P08 | paraphrase | g15 | - | - | - | - | - | - | 4 | 2 |
| P09 | paraphrase | g16 | 1 | 2 | - | 1 | 1 | 2 | 1 | 1 |
| P10 | paraphrase | g07 | 2 | 3 | - | 1 | 1 | 2 | 1 | 5 |
| P11 | paraphrase | g17 | - | - | - | - | - | - | 6 | 2 |
| P12 | paraphrase | g12 | 3 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| P13 | paraphrase | g11 | - | - | - | - | - | - | - | 8 |
| P14 | paraphrase | g18 | - | - | - | - | - | - | - | - |
| P15 | paraphrase | g19 | - | - | - | - | - | - | - | - |
| P16 | paraphrase | g02 | - | - | - | - | - | - | 4 | 1 |
| P17 | paraphrase | g20 | 1 | 1 | 5 | 1 | 1 | 3 | 1 | 2 |
| P18 | paraphrase | g21 | 1 | 1 | 6 | 1 | 1 | 2 | 1 | 1 |
| P19 | paraphrase | g22 | 1 | 1 | - | 1 | 1 | - | 1 | - |
| E01 | cross-language | g01 | - | - | - | 7 | - | - | 1 | 1 |
| E02 | cross-language | g05 | - | - | - | - | - | - | 10 | 5 |
| E03 | cross-language | g06 | - | - | - | - | - | - | - | - |
| E04 | cross-language | g03 | - | - | - | - | - | 9 | 4 | 1 |
| E05 | cross-language | g09 | 5 | 8 | - | 5 | 7 | - | 3 | 4 |
| E06 | cross-language | g07 | 2 | 1 | 9 | 2 | 1 | 3 | 1 | 1 |
| E07 | cross-language | g15 | 2 | 1 | 1 | 2 | 2 | 1 | 2 | 2 |
| E08 | cross-language | g04 | 2 | 2 | - | 2 | 1 | 1 | 1 | 1 |
| E09 | cross-language | g10 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| C01 | canonical | g23 | 3 | 3 | - | 3 | 2 | 1 | 3 | 2 |
| C02 | canonical | g24 | 2 | 3 | - | 2 | 2 | 8 | 1 | 2 |
| C03 | canonical | g25 | 1 | 1 | 3 | 1 | 1 | 2 | 2 | - |
| C04 | canonical | g15 | 2 | 3 | - | 2 | 4 | - | 2 | 1 |
| C05 | canonical | g26 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| C06 | canonical | g27 | 1 | 1 | 7 | 1 | 2 | 3 | 1 | 3 |
| C07 | canonical | g28 | 2 | 1 | 1 | 1 | 1 | 1 | 1 | 3 |
| C08 | canonical | g29 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| C09 | canonical | g30 | 1 | 1 | - | 1 | 1 | - | 1 | 1 |
| C10 | canonical | g31 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| C11 | canonical | g32 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| C12 | canonical | g33 | 2 | 1 | 1 | 1 | 1 | 2 | 1 | 2 |
| C13 | canonical | g34 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| C14 | canonical | g35 | 2 | 2 | 2 | 2 | 2 | 2 | 3 | - |
| C15 | canonical | g36 | - | - | - | - | - | - | - | - |
| H01 | hop | g37 | - | - | - | - | - | - | - | 9 |
| H02 | hop | g23 | 2 | 3 | - | 1 | 1 | 4 | 1 | 1 |
| H03 | hop | g38 | 3 | 3 | - | 2 | 1 | 2 | 1 | 2 |
| H04 | hop | g15 | - | - | - | - | - | - | - | - |
| H05 | hop | g39 | - | - | - | - | - | - | - | - |
| H06 | hop | g27 | - | - | - | - | - | - | - | - |
| H07 | hop | g40 | - | - | - | - | - | - | 2 | 1 |
| H08 | hop | g41 | 2 | 3 | - | 1 | 1 | - | 1 | 1 |
| H09 | hop | g42 | - | - | - | - | - | - | - | - |
| H10 | hop | g43 | - | - | - | - | - | - | - | - |
| H11 | hop | g44 | - | - | - | - | - | - | - | - |
| H12 | hop | g34 | - | - | - | - | - | - | 4 | 2 |
| H13 | hop | g45 | 9 | - | - | 4 | 1 | 5 | 1 | 1 |
| H14 | hop | g46 | - | - | - | 5 | 10 | - | 9 | - |
| H15 | hop | g47 | - | 4 | 2 | - | 3 | 1 | 2 | 1 |