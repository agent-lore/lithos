# Case studies

Reports from Lithos deployments, written by the people who run them. Each one
describes one installation: what it is used for, how much it holds, what was
measured and how, and what the numbers do and do not show.

A case study is evidence about one scenario. It is not a benchmark of Lithos
and it does not replace the golden sets under `evals/`.

| Date | Case study | Scenario | Headline |
|---|---|---|---|
| 2026-12 | [A Portuguese vault on Lithos](2026-12-portuguese-vault/README.md) | Self-hosted, one owner, 46 agents configured, 14,300 notes mostly in Brazilian Portuguese | Changing only the embedding model to a multilingual one took hybrid search from 44 to 57 of 71 questions, with none lost. Same index size and latency. |

## Adding one

Put it in a dated folder (`YYYY-MM-short-name/`) with a `README.md` and any data
files it cites. Leave out anything private: note titles, paths, query text, host
and agent names. State the Lithos version, the hardware, the corpus size and the
limits of the method.
