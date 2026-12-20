# Lithos

**Shared memory for AI agents.**

A local, privacy-first knowledge base that enables heterogeneous AI agents to share knowledge and coordinate work.

## The Problem

When agents cannot share what they know, every agent starts from zero. Work is duplicated, discoveries are lost, and coordination breaks down. Lithos solves this by providing a **persistent, shared knowledge layer** that compounds in value over time.

## What It Is

Lithos is an MCP server that provides a shared knowledge store for AI agents running on your local infrastructure. Knowledge is stored as human-readable Markdown files (compatible with Obsidian) while providing fast full-text and semantic search for agents.

## Who It's For

Lithos is the **Knowledge Layer** for teams running AI agents in production.

Just as Alation coined the term "Knowledge Layer" for enterprise data governance, Lithos provides the equivalent for AI agent systems: a structured, searchable, shared memory that **compounds in value** the more it is used. Each agent interaction enriches the knowledge base, making every subsequent agent smarter and faster.

- Teams running multiple AI agents (Agent Zero, OpenClaw, Claude Code, custom agents)
- Developers who want agents to share discoveries and avoid duplicate work
- Anyone who needs agent knowledge to be inspectable and version-controlled

## Key Features

- **📁 Markdown-first**: All knowledge stored as Obsidian-compatible `.md` files
- **🔍 Fast search**: Tantivy full-text + ChromaDB semantic search
- **🕸️ Knowledge graph**: NetworkX-powered relationships via `[[wiki-links]]`
- **🤝 Multi-agent coordination**: Task claiming, findings sharing, status tracking
- **🧠 Research cache**: One-call freshness check so agents skip redundant research — returns hit/miss/stale with update guidance
- **🔗 URL deduplication**: Automatic detection and prevention of duplicate notes from the same source URL
- **🧬 Provenance tracking**: Declare which notes a synthesis is derived from and query lineage across the knowledge base
- **🏷️ Free-form metadata**: Attach arbitrary JSON metadata to notes and tasks, then filter by it with `lithos_list` / `lithos_task_list` `metadata_match` (scalar equality or array membership, AND across keys). Notes are filtered through an in-memory inverted index (no full scan); task filtering is evaluated inside SQLite (no Python post-scan)
- **🔌 MCP interface**: Works with any MCP-compatible agent or tool
- **🏠 Local & private**: No cloud dependencies, you own your data

## Quickstart

### Agent Zero

Agent Zero running inside docker on the same machine running lithos

```json
{
  "mcpServers": {
    "lithos": {
      "url": "http://host.docker.internal:8765/sse"
    }
  }
}
```

### OpenClaw

Update `mcporter.json` Probably in `~/.openclaw/workspace/config/mcporter.json`

Use `localhost` if running on the same machine as OpenClaw, otherwise the name or IP address of the server.

```json
{
  "mcpServers": {
    "lithos": {
      "baseUrl": "http://<your hostname>:8765/sse"
    }
  },
  "imports": []
}
```

### Claude code

```bash
claude mcp add --transport sse lithos http://localhost:8765/sse
```

### MCP endpoints

The HTTP server (`lithos serve --transport http`, the Docker default) exposes
**both** MCP transports on the same port, so any compliant client can connect
without a bridge:

| Endpoint | Transport | Use with |
|---|---|---|
| `GET http://localhost:8765/sse` | Legacy SSE | Agent Zero, OpenClaw, older clients |
| `POST http://localhost:8765/mcp` | StreamableHTTP (MCP 2025-03-26+, stateless) | Claude Desktop, Hermes Agent, newer clients |

Clients that speak StreamableHTTP should point at `/mcp`:

```bash
claude mcp add --transport http lithos http://localhost:8765/mcp
```

## Documentation

- [CLI Reference](docs/cli.md) — installing and using the `lithos` command-line tool
- [Specification](docs/SPECIFICATION.md) — full technical specification
- [LCMA Design](docs/lcma-design.md) — design notes
- [Case studies](docs/case-studies/README.md) — reports from deployments: what they hold, what was measured and how
- [Generated architecture docs](docs/generated/README.md) — diagrams, metrics, tool catalog, container view, and per-component drill-downs generated from the code, drift-checked in CI (`make diagrams`)

## Metadata Filtering

Lithos supports arbitrary metadata on both notes and tasks.

- Notes: `lithos_write(metadata={...})` stores free-form metadata in frontmatter. `lithos_read` returns it under `metadata.extra`; `lithos_list` returns it as each item's `metadata`.
- Tasks: `lithos_task_create(metadata={...})` stores initial metadata; `lithos_task_update(metadata={...})` applies a per-key merge patch.
- Note update semantics: omit or `null` preserves existing metadata, `{}` clears all metadata, and `{"key": null}` deletes one key.
- Task update semantics: omit or `null` preserves existing metadata, `{}` is a no-op, and `{"key": null}` deletes one key.
- Filtering: `metadata_match` is AND-across-keys. Each `key: value` matches when the stored value equals the scalar query value or is an array containing it. Query values must be strings, numbers, or booleans.

## Tech Stack

| Component | Technology |
|-----------|------------|
| Storage | Markdown + YAML frontmatter |
| Full-text search | Tantivy |
| Semantic search | ChromaDB + sentence-transformers |
| Knowledge graph | NetworkX |
| Agent interface | MCP (FastMCP) |
| File sync | watchdog |

## Development Commands

```bash
# Install dependencies (uses uv; the ``dev`` dependency group is installed
# by default via uv, so no extra flag is required).
uv sync

# Run unit tests
uv run pytest -m "not integration" tests/ -q

# Run integration tests
uv run pytest -m integration tests/ -q

# Run all tests with coverage
uv run pytest tests/ --cov=lithos --cov-report=xml

# Lint
uv run ruff check .

# Format check
uv run ruff format --check src/ tests/

# Type check
uv run pyright src/

# Auto-fix lint + format
uv run ruff check --fix . && uv run ruff format src/ tests/

# Start server (stdio)
uv run lithos serve

# Start server (HTTP — serves both /mcp and /sse)
uv run lithos serve --transport http --port 8765

# Docker
cd docker && docker compose up -d --build

# run pointing at data dir
LITHOS_DATA_PATH="<DATA DIR PATH>" docker compose up -d --build

# stop
cd docker && docker compose down
```

## Docker: running multiple environments

Lithos ships with `docker/run.sh`, a thin wrapper around `docker compose`
that drives each environment from its own gitignored `.env.<name>` file
and a distinct compose project name (`-p lithos-<name>`). This lets you
run `prod`, `staging`, and `fuzz` side-by-side on one host without
container name, port, or volume collisions.

### Set up env files

Create one file per environment under `docker/`:

`docker/.env.prod`
```bash
LITHOS_ENVIRONMENT=production
LITHOS_DATA_PATH=/path/to/lithos/data
LITHOS_HOST_PORT=8765
LITHOS_CONTAINER_NAME=lithos
```

`docker/.env.staging`
```bash
LITHOS_ENVIRONMENT=staging
LITHOS_DATA_PATH=/path/to/lithos/data-staging
LITHOS_HOST_PORT=8766
LITHOS_CONTAINER_NAME=lithos-staging
```

`docker/.env.fuzz`
```bash
LITHOS_ENVIRONMENT=fuzz
LITHOS_DATA_PATH=/path/to/lithos/data-fuzz
LITHOS_HOST_PORT=8767
LITHOS_CONTAINER_NAME=lithos-fuzz
```

`LITHOS_ENVIRONMENT` becomes the OTEL `deployment.environment` resource
attribute, so metrics, traces, and logs are labelled per environment in
your observability stack.

### Use the launcher

```bash
cd docker

./run.sh prod                 # build & start production (default action = up)
./run.sh staging up           # same, explicit
./run.sh fuzz logs            # follow container logs
./run.sh staging status       # show running containers for this stack
./run.sh prod down            # stop & remove the stack
./run.sh fuzz restart         # down + up
./run.sh staging reindex      # stop, rebuild every index, start again
```

Each environment gets its own container (`lithos`, `lithos-staging`,
`lithos-fuzz`), its own host port, and its own data volume, so they can
all run concurrently. Running `./run.sh` with no arguments prints usage.

### Container logs

Docker keeps each container's log in rotated files: by default 5 files of
50 MB, after which the oldest is dropped. To keep more or less, set these in
`docker/.env.<env>`:

```bash
LITHOS_LOG_MAX_SIZE=50m   # size of one file (k, m or g)
LITHOS_LOG_MAX_FILE=5     # number of files kept
```

A running container keeps the settings it was created with: they take
effect on the next `./run.sh <env> restart`. That command removes the
container, and its Docker log with it, so save anything you need first
(`docker logs <container> > lithos-$(date +%F).log`).

With OTEL on, what Lithos logs through Python logging is also exported to
your log backend, as long as the collector is reachable, and kept for as
long as the backend's retention allows. Output written straight to
stdout or stderr, such as a traceback from a crash during startup, is only
in the Docker log.

These settings replace the Docker daemon's default logging driver for the
Lithos container. That makes no difference on the usual `json-file`
setup, but if your host forwards container logs through a daemon-wide
driver such as syslog or Fluentd, change the `logging` section of
`docker/docker-compose.yml` to match it.

## Embedding model

Semantic and hybrid search embed your notes with a
[sentence-transformers](https://www.sbert.net/) model. The default,
`all-MiniLM-L6-v2`, is small and fast, and it is **English-only**. On
notes in another language it may add little to hybrid search over full-text
alone, so choose a multilingual model there. One deployment measured this
on a mostly Portuguese vault: see the
[case study](docs/case-studies/2026-12-portuguese-vault/README.md).

The model is one setting. In a config file (`lithos --config <file> ...`):

```yaml
search:
  embedding_model: <model>
```

Or in the environment: `LITHOS_SEARCH__EMBEDDING_MODEL=<model>`. With
`docker/run.sh`, put that line in `docker/.env.<env>`.

`<model>` is a sentence-transformers name such as
`ibm-granite/granite-embedding-107m-multilingual`. A name with no
organisation is one of the library's own models, so `all-MiniLM-L6-v2` and
`sentence-transformers/all-MiniLM-L6-v2` are the same model.

### Changing the model on an existing index

An index is only valid for the model that built it, so Lithos records the
model in the index and **refuses to start** when the setting names another
one. The error names both models. Nothing is re-embedded on its own:
rebuilding embeds every note again, which takes hours on a large vault
without a GPU. Do it when you are ready:

```bash
lithos reindex --clear                    # with the server stopped
lithos --config <file> reindex --clear    # the same, with a config file
./run.sh <env> reindex                    # Docker: stops the stack, rebuilds, starts it
```

`reindex` exits with an error if the rebuild does not complete, and
`run.sh` then leaves the stack down: fix the cause and run it again.
Full-text search does not use the model and is rebuilt alongside it.

One start of the server with this in the config file does the same, and
fails to start if the rebuild does not complete. Left on, it rebuilds at
every start:

```yaml
index:
  rebuild_on_start: true
```

**Changing the model while upgrading from a version without this check.**
An index built by an older Lithos has no record of its model, so the first
start takes it to match the setting. If you change the model in that same
step, Lithos cannot tell: it starts, logs a warning, and records the new
name over the old vectors. Run `lithos reindex --clear` yourself in that
case.

### Docker

The image contains one model and never contacts HuggingFace at run time.
With `run.sh`, the `LITHOS_SEARCH__EMBEDDING_MODEL` line in
`docker/.env.<env>` selects the model for both the image build and the
server, so `./run.sh <env> up` builds an image with that model in it.
Building by hand:

```bash
docker build -f docker/Dockerfile \
  --build-arg LITHOS_SEARCH__EMBEDDING_MODEL=<model> -t lithos:local .
```

To try a model without rebuilding the image, set `HF_HUB_OFFLINE=0` and
`TRANSFORMERS_OFFLINE=0` as well: the server then downloads it at startup,
and again each time the container is recreated.

After a model change the container exits with the error above, and the
compose restart policy keeps restarting it, until you run
`./run.sh <env> reindex` or put the setting back.

## Telemetry & Observability

Lithos emits OpenTelemetry metrics, traces, and logs when telemetry is enabled.
The **only** supported export path is **OTLP/HTTP push to a collector** — there
is no `/metrics` scrape endpoint on the Lithos process itself (see closed
issue [#164](https://github.com/agent-lore/lithos/issues/164) for the
rationale).

Telemetry goes only to the collector you configure. ChromaDB's own anonymized
usage telemetry, which it would otherwise send to PostHog, is turned off for
every Chroma client Lithos opens.

### How metrics reach your dashboards

```
  Lithos process
       │  OTLP/HTTP  (push every export_interval_ms, default 30 s)
       ▼
  OTEL Collector   ← lithos-observability/otel-collector/config.yml
       │  Prometheus exporter on :8889
       ▼
  Prometheus       ← lithos-observability/prometheus/prometheus.yml
       │
       ▼
  Grafana
```

Traces fan out to Tempo, logs to Loki, via the same collector.

### Configuration

```yaml
telemetry:
  enabled: false               # master switch
  endpoint: null               # OTLP base URL, e.g. http://otel-collector:4318
  console_fallback: false      # print spans/metrics to stdout when no endpoint
  service_name: lithos
  environment: null            # becomes OTEL deployment.environment
  export_interval_ms: 30000
```

Environment variables override `endpoint` per signal when needed:
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`,
`OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`.

### Local debugging without a collector

Pass `--telemetry-console` to `lithos` to route metrics and spans to stdout
via console exporters. This is equivalent to setting `telemetry.enabled=true` +
`telemetry.console_fallback=true` in config, and is the shortest path to "is my
instrumentation even firing?" when no collector is running.

It is a global option, so it works for any command — not just `serve`:

```bash
lithos --data-dir ./data --telemetry-console serve
lithos --data-dir ./data --telemetry-console reconcile
```

### Running the full observability stack locally

See `lithos-observability/` for a one-command Docker Compose stack (OTEL
Collector + Prometheus + Grafana + Tempo + Loki). Point Lithos at it with:

```bash
LITHOS_TELEMETRY__ENABLED=true \
LITHOS_TELEMETRY__ENDPOINT=http://localhost:4318 \
lithos serve
```
