"""Lithos CLI - Command-line interface."""

import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click

from lithos.config import LithosConfig, load_config, set_config
from lithos.errors import EmbeddingModelMismatchError
from lithos.logging_config import setup_logging
from lithos.telemetry import setup_telemetry, shutdown_telemetry

logger = logging.getLogger(__name__)


class _LithosGroup(click.Group):
    """Report an embedding-model mismatch as a CLI error, not a traceback."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except EmbeddingModelMismatchError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_LithosGroup)
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to config file (YAML)",
)
@click.option(
    "--data-dir",
    "-d",
    type=click.Path(path_type=Path),
    help="Data directory path",
)
@click.option(
    "--telemetry-console",
    is_flag=True,
    default=False,
    help="Route OTEL metrics + spans to stdout (local debugging without a collector)",
)
@click.pass_context
def cli(
    ctx: click.Context,
    config: Path | None,
    data_dir: Path | None,
    telemetry_console: bool,
) -> None:
    """Lithos - Local shared knowledge base for AI agents."""
    ctx.ensure_object(dict)

    # Load configuration (load_config reads LITHOS_* env vars)
    cfg = load_config(str(config)) if config else load_config()

    # Override data directory if specified
    if data_dir:
        cfg.storage.data_dir = data_dir

    # --telemetry-console: ensure telemetry runs in console-fallback mode so
    # metrics/spans land on stdout even when no OTLP collector is configured.
    # This is a DX shortcut for local debugging — see also #164. Must be applied
    # before setup_telemetry() reads the config below.
    if telemetry_console:
        cfg.telemetry.enabled = True
        cfg.telemetry.console_fallback = True
        click.echo("Telemetry console-fallback enabled (metrics + spans will print to stdout).")

    set_config(cfg)
    ctx.obj["config"] = cfg

    # Observability belongs to the whole CLI, not just ``serve``. Both calls
    # used to live in the serve command body, so every other command ran with
    # no-op providers: `lithos reconcile` — the operator's repair tool — emitted
    # none of the spans and metrics its code path raises. Setting up here also
    # means construction-time log records land in a configured root logger
    # rather than being dropped.
    setup_logging()
    setup_telemetry(cfg)
    ctx.call_on_close(shutdown_telemetry)


@cli.command()
@click.option(
    "--transport",
    "-t",
    type=click.Choice(["stdio", "http"]),
    default="stdio",
    help="Transport type (default: stdio). 'http' serves both /mcp and /sse.",
)
@click.option(
    "--host",
    default="127.0.0.1",
    help="Host for the HTTP transport (default: 127.0.0.1)",
)
@click.option(
    "--port",
    "-p",
    type=int,
    default=8765,
    help="Port for the HTTP transport (default: 8765)",
)
@click.option(
    "--watch/--no-watch",
    default=True,
    help="Watch for file changes (default: enabled)",
)
@click.pass_context
def serve(
    ctx: click.Context,
    transport: str,
    host: str,
    port: int,
    watch: bool,
) -> None:
    """Start the Lithos MCP server."""
    from lithos.server import create_server

    config: LithosConfig = ctx.obj["config"]

    server = create_server(config)

    async def run_server() -> None:
        # Initialize server
        click.echo("Initializing Lithos...")
        logger.info(
            "lithos server initializing: transport=%s data_dir=%s watch=%s",
            transport,
            config.storage.data_dir,
            watch,
            extra={
                "transport": transport,
                "data_dir": str(config.storage.data_dir),
                "watch": watch,
            },
        )
        try:
            await server.initialize()
        except Exception:
            # A failed startup still holds the stores it opened, and their
            # worker threads keep the process alive after the error is
            # reported: a supervisor would see a live server that never serves.
            await server.shutdown()
            raise
        logger.info("lithos server initialized: data_dir=%s", config.storage.data_dir)

        # Start file watcher if enabled (ADR-0007).
        if watch:
            click.echo("Starting file watcher...")
            await server.watch_intake.start(asyncio.get_running_loop())
            logger.info("file watcher started: knowledge_path=%s", config.storage.knowledge_path)

        click.echo(f"Starting MCP server ({transport} transport)...")
        logger.info("MCP server starting: transport=%s", transport)

        if transport == "stdio":
            await server.mcp.run_stdio_async(show_banner=False)
        else:
            # Run the HTTP transport, which exposes both /mcp (StreamableHTTP)
            # and /sse (legacy SSE) on the same port (#304).
            # Uvicorn loggers propagate to the root logger, which already has the
            # JSON handler installed by setup_logging() in the ``cli`` group callback.
            click.echo(f"Listening on http://{host}:{port} (/mcp StreamableHTTP, /sse legacy)")
            await server.serve_http(
                host=host,
                port=port,
                uvicorn_config={
                    "log_config": {
                        "version": 1,
                        "disable_existing_loggers": False,
                        "loggers": {
                            # handlers=[] prevents uvicorn from attaching its own
                            # StreamHandler; propagate=True routes records to the
                            # root logger's JSON handler instead, avoiding double-emission.
                            "uvicorn": {"handlers": [], "level": "INFO", "propagate": True},
                            "uvicorn.error": {"handlers": [], "level": "INFO", "propagate": True},
                            "uvicorn.access": {"handlers": [], "level": "INFO", "propagate": True},
                        },
                    },
                },
            )

    try:
        asyncio.run(run_server())
    except KeyboardInterrupt:
        click.echo("\nShutting down...")
        logger.info("lithos server shutting down (KeyboardInterrupt)")
        # shutdown() aggregates stop_coordination_stats_refresh,
        # stop_enrich_worker, watch_intake.stop, and the graph cache flush
        # (ADR-0007) — one call, no risk of forgetting a subsystem.
        asyncio.run(server.shutdown())
        logger.info("lithos server stopped")


@cli.command()
@click.option(
    "--clear/--no-clear",
    default=False,
    help="Clear indices before rebuilding (default: no)",
)
@click.pass_context
def reindex(ctx: click.Context, clear: bool) -> None:
    """Rebuild search indices from knowledge files."""
    from lithos.knowledge import markdown_files
    from lithos.pipeline import build_pipeline

    config: LithosConfig = ctx.obj["config"]

    async def do_reindex() -> int:
        # Built through the shared factory so the graph is wired exactly as the
        # server wires it — one EdgeStore backing both the projection and the
        # intake (ADR-0006 Slice 1, #263).
        # --clear is the explicit rebuild, so it may open an index that was
        # built with another embedding model; the clear re-records it.
        pipeline = await build_pipeline(config, check_embedding_model=not clear)
        search, graph = pipeline.search, pipeline.graph
        try:
            if clear:
                click.echo("Clearing existing indices...")
                logger.info("reindex: clearing existing indices clear=True")

            # --clear forces a full rebuild; otherwise plan_reconcile is the
            # single source of truth for what needs touching.
            knowledge_path = config.storage.knowledge_path
            files = markdown_files(knowledge_path)

            click.echo(f"Found {len(files)} markdown files")
            logger.info("reindex started: file_count=%d clear=%s", len(files), clear)

            # Shares one seam with the server's startup rebuild. rescan=False:
            # this manager was built moments ago and scanned on construction —
            # only the server's long-lived manager can be stale.
            result = await pipeline.rebuild_views(clear=clear, rescan=False)

            indexed = result.search.scanned if result.search else 0
            errors = len(result.search.failed) if result.search else 0
            if result.search:
                for failure in result.search.failed:
                    click.echo(
                        f"\nError indexing {failure.backend} backend: {failure.detail}", err=True
                    )
                    logger.error(
                        "reindex error: backend=%s error=%s",
                        failure.backend,
                        failure.detail,
                    )

            click.echo(f"\nIndexed {indexed} documents")
            logger.info("reindex complete: indexed=%d errors=%d", indexed, errors)
            if errors:
                click.echo(f"Errors: {errors}", err=True)

            # Show stats
            stats = search.get_stats()
            click.echo(f"Total chunks: {stats.get('chroma_chunk_count', 0)}")
            click.echo(f"Graph nodes: {graph.node_count()}")
            click.echo(f"Graph edges: {graph.edge_count()}")
            return errors
        finally:
            await pipeline.aclose()

    # A failed rebuild must not look like a finished one: `run.sh reindex`
    # starts the stack again only when this command succeeds.
    if asyncio.run(do_reindex()):
        raise click.ClickException(
            "The rebuild did not complete, so the index is incomplete. "
            "Fix the cause reported above and run it again."
        )


def _echo_salience_distribution(label: str, dist: dict[str, float], floor: float) -> None:
    click.echo(
        f"{label:>6}: n={int(dist['count'])} mean={dist['mean']:.3f} "
        f"below_floor={dist['fraction_below_floor'] * 100:.1f}% "
        f"p50={dist['p50']:.3f} p90={dist['p90']:.3f} (floor={floor:.3f})"
    )


@cli.command(name="recalibrate-salience")
@click.option(
    "--floor",
    type=click.FloatRange(0.0, 1.0),
    default=None,
    help="Floor to lift collapsed rows to, in [0, 1] (default: config lcma.salience_floor).",
)
@click.option(
    "--dry-run/--no-dry-run",
    default=False,
    help="Report the distribution and how many rows would be lifted, without writing.",
)
@click.pass_context
def recalibrate_salience(ctx: click.Context, floor: float | None, dry_run: bool) -> None:
    """One-time backfill: lift decay-collapsed salience rows to the floor.

    Corrects the historical salience collapse (task e7d8ef60) where a floor-less daily
    decay drove most nodes to ~0. Run once — on staging first, then prod. Idempotent, so
    re-running is safe. Nodes carrying explicit negative feedback (misleading /
    chronically ignored) are deliberately left below the floor.
    """
    # Routed through the cognitive_memory facade so the CLI stays off the
    # lithos.lcma import seam (ADR-0005 / test_module_boundaries).
    from lithos.cognitive_memory import recalibrate_salience as run_recalibrate

    config: LithosConfig = ctx.obj["config"]
    resolved_floor = config.lcma.salience_floor if floor is None else floor

    async def do_recalibrate() -> None:
        before, after, count = await run_recalibrate(config, resolved_floor, dry_run=dry_run)
        _echo_salience_distribution("Before", before, resolved_floor)
        if dry_run:
            click.echo(f"\n[dry-run] would lift {count} rows; no writes performed.")
            return
        assert after is not None
        _echo_salience_distribution("After", after, resolved_floor)
        click.echo(f"\nLifted {count} rows to floor {resolved_floor:.3f}.")
        logger.info(
            "recalibrate-salience complete: floor=%.3f lifted=%d",
            resolved_floor,
            count,
        )

    asyncio.run(do_recalibrate())


@cli.command()
@click.option(
    "--fix/--no-fix",
    default=False,
    help="Attempt to fix issues (default: no)",
)
@click.pass_context
def validate(ctx: click.Context, fix: bool) -> None:
    """Validate knowledge base integrity."""
    import frontmatter

    from lithos.graph import KnowledgeGraph
    from lithos.knowledge import KnowledgeManager, markdown_files

    config: LithosConfig = ctx.obj["config"]
    config.ensure_directories()

    knowledge = KnowledgeManager(config)
    graph = KnowledgeGraph(config)

    async def do_validate() -> None:
        knowledge_path = config.storage.knowledge_path
        files = markdown_files(knowledge_path)

        click.echo(f"Validating {len(files)} files...\n")

        issues: list[tuple[str, str, str]] = []  # (file, issue_type, message)

        # Check each file
        for file_path in files:
            relative_path = file_path.relative_to(knowledge_path)

            try:
                doc, _ = await knowledge.read(path=str(relative_path))

                # The decoded document always has an id (path-derived when the
                # frontmatter has none), so ask the frontmatter itself.
                if not frontmatter.load(str(file_path)).metadata.get("id"):
                    issues.append((str(relative_path), "missing_id", "No UUID in frontmatter"))

                if not doc.title:
                    issues.append((str(relative_path), "missing_title", "No title in frontmatter"))

                if not doc.metadata.author:
                    issues.append(
                        (str(relative_path), "missing_author", "No author in frontmatter")
                    )

                # Add to graph for link checking
                graph.add_document(doc)

            except Exception as e:
                issues.append((str(relative_path), "parse_error", str(e)))

        broken_links = graph.get_broken_links()
        for _source_id, source_title, target in broken_links:
            issues.append((source_title, "broken_link", f"Link to '{target}' not found"))

        ambiguous = graph.get_ambiguous_links()
        for filename, paths in ambiguous:
            issues.append((filename, "ambiguous", f"Multiple files match: {', '.join(paths)}"))

        if issues:
            click.echo("Issues found:\n")

            by_type: dict[str, list[tuple[str, str]]] = {}
            for file, issue_type, message in issues:
                if issue_type not in by_type:
                    by_type[issue_type] = []
                by_type[issue_type].append((file, message))

            for issue_type, items in sorted(by_type.items()):
                click.echo(f"  {issue_type.upper()} ({len(items)}):")
                for file, message in items[:10]:  # Show first 10
                    click.echo(f"    - {file}: {message}")
                if len(items) > 10:
                    click.echo(f"    ... and {len(items) - 10} more")
                click.echo()

            click.echo(f"Total issues: {len(issues)}")

            if fix:
                click.echo("\nAttempting fixes...")
                fixed = await _fix_issues(knowledge, issues)
                click.echo(f"Fixed {fixed} issues")
        else:
            click.echo("No issues found")

    async def _fix_issues(
        knowledge: KnowledgeManager,
        issues: list[tuple[str, str, str]],
    ) -> int:
        """Attempt to fix issues."""
        fixed = 0

        for file, issue_type, _ in issues:
            if issue_type == "missing_id":
                # Add UUID to file
                try:
                    doc, _ = await knowledge.read(path=file)
                    # Re-save will add ID if missing
                    await knowledge.update(
                        id=doc.id,
                        agent="lithos-cli",
                    )
                    fixed += 1
                except Exception:
                    pass

        return fixed

    asyncio.run(do_validate())


@cli.command()
@click.pass_context
def stats(ctx: click.Context) -> None:
    """Show knowledge base statistics."""
    from lithos.coordination import CoordinationService
    from lithos.graph import KnowledgeGraph
    from lithos.knowledge import KnowledgeManager
    from lithos.search import SearchEngine

    config: LithosConfig = ctx.obj["config"]

    knowledge = KnowledgeManager(config)
    graph = KnowledgeGraph(config)
    coordination = CoordinationService(config)

    async def show_stats() -> None:
        search = await SearchEngine.create(config)
        await coordination.initialize()

        graph.load_cache()

        # Get counts
        _, total_docs = await knowledge.list_all(limit=0)
        search_stats = search.get_stats()
        coord_stats = await coordination.get_stats()
        tags = await knowledge.get_all_tags()

        click.echo("Lithos Statistics")
        click.echo("=" * 40)
        click.echo(f"Documents:     {total_docs}")
        click.echo(f"Search chunks: {search_stats.get('chunks', 0)}")
        click.echo(f"Graph nodes:   {graph.node_count()}")
        click.echo(f"Graph edges:   {graph.edge_count()}")
        click.echo(f"Tags:          {len(tags)}")
        click.echo(f"Agents:        {coord_stats.get('agents', 0)}")
        click.echo(f"Active tasks:  {coord_stats.get('active_tasks', 0)}")
        click.echo(f"Open claims:   {coord_stats.get('open_claims', 0)}")
        click.echo()
        click.echo(f"Data directory: {config.storage.data_dir}")

    asyncio.run(show_stats())


@cli.command()
@click.argument("query")
@click.option(
    "--semantic/--fulltext",
    default=False,
    help="Use semantic search (default: fulltext)",
)
@click.option(
    "--limit",
    "-n",
    type=int,
    default=5,
    help="Number of results (default: 5)",
)
@click.pass_context
def search(ctx: click.Context, query: str, semantic: bool, limit: int) -> None:
    """Search the knowledge base."""
    from lithos.search import SearchEngine

    config: LithosConfig = ctx.obj["config"]

    async def run() -> list[Any]:
        engine = await SearchEngine.create(config)
        if semantic:
            click.echo(f"Semantic search: {query}\n")
            sem = engine.semantic_search(query, limit=limit)
            for i, r in enumerate(sem, 1):
                click.echo(f"{i}. {r.title} (similarity: {r.similarity:.2f})")
                click.echo(f"   Path: {r.path}")
                click.echo(f"   {r.snippet[:100]}...\n")
            return list(sem)
        click.echo(f"Full-text search: {query}\n")
        ft = engine.full_text_search(query, limit=limit)
        for i, r in enumerate(ft, 1):
            click.echo(f"{i}. {r.title} (score: {r.score:.2f})")
            click.echo(f"   Path: {r.path}")
            click.echo(f"   {r.snippet[:100]}...\n")
        return list(ft)

    results = asyncio.run(run())

    if not results:
        click.echo("No results found.")


@cli.command()
@click.option(
    "--scope",
    "-s",
    type=click.Choice(["all", "indices", "graph", "provenance_projection"]),
    default="all",
    help="Reconcile scope (default: all)",
)
@click.option(
    "--dry-run/--no-dry-run",
    default=False,
    help="Compute diffs without applying any repairs (default: no)",
)
@click.option(
    "--json-output/--no-json-output",
    default=False,
    help="Output result as JSON (default: no)",
)
@click.pass_context
def reconcile(ctx: click.Context, scope: str, dry_run: bool, json_output: bool) -> None:
    """Reconcile derived projections (indices, graph) against the markdown corpus.

    This is an operator/admin command.  It repairs drift in search indices and the
    wiki-link graph cache without ever mutating markdown source files.
    """
    import json

    from lithos.cli_reconcile import reconcile as _reconcile

    config: LithosConfig = ctx.obj["config"]
    config.ensure_directories()

    async def run() -> None:
        result = await _reconcile(
            scope=scope,  # type: ignore[arg-type]
            dry_run=dry_run,
            config=config,
        )

        if json_output:
            click.echo(json.dumps(result, indent=2))
            return

        dry_label = " [DRY RUN]" if dry_run else ""
        click.echo(f"Reconcile{dry_label}: scope={result['scope']}")
        click.echo(f"  status:   {result['status']}")
        click.echo(f"  supported:{' yes' if result['supported'] else ' no'}")
        s = result["summary"]
        click.echo(
            f"  summary:  scanned={s['scanned']} repaired={s['repaired']}"
            f" failed={s['failed']} skipped={s['skipped']}"
        )

        if result["actions"]:
            click.echo("  actions:")
            for action in result["actions"]:
                click.echo(f"    - {action}")

        if result["failures"]:
            click.echo("  failures:", err=True)
            for failure in result["failures"]:
                click.echo(f"    - {failure}", err=True)

        non_ok = result["status"] not in ("ok", "noop")
        sys.exit(1 if (result["supported"] is not False and non_ok) else 0)

    asyncio.run(run())


@cli.command(name="extract-entities")
@click.option(
    "--dry-run/--no-dry-run",
    default=False,
    help="Report what would change without writing (default: no)",
)
@click.option(
    "--force/--no-force",
    default=False,
    help="Re-extract every document, ignoring curation markers (default: no)",
)
@click.pass_context
def extract_entities_cmd(ctx: click.Context, dry_run: bool, force: bool) -> None:
    """Re-extract entity frontmatter across the corpus (#313).

    Unlike `reconcile`, this MUTATES markdown source files: it replaces the
    `entities` list and stamps `entities_extractor` provenance.

    Default mode honours the curation contract — only documents with no
    entities or a stale extractor marker are touched; agent-curated entities
    (no marker) are preserved. Use --force once to bootstrap a corpus written
    before extractor provenance existed.
    """
    from lithos.cognitive_memory import ENRICH_AGENT, ENTITY_EXTRACTOR_VERSION, extract_entities
    from lithos.events import EVENT_ORIGIN_ENRICH
    from lithos.intake import NoteUpdateRequest
    from lithos.knowledge import KnowledgeManager
    from lithos.pipeline import Pipeline, build_pipeline

    config: LithosConfig = ctx.obj["config"]
    config.ensure_directories()

    async def run() -> None:
        # A dry run only reads, so it stays cheap: no pipeline, hence no
        # embedding-model load and no edges.db created as a side effect of
        # asking a read-only question.
        pipeline = None if dry_run else await build_pipeline(config)
        try:
            await _extract(pipeline)
        finally:
            if pipeline is not None:
                # Release the aiosqlite handle even if extraction raised —
                # a leaked worker thread is the #172 "event loop is closed" hang.
                await pipeline.aclose()

    async def _extract(pipeline: "Pipeline | None") -> None:
        knowledge = pipeline.knowledge if pipeline else KnowledgeManager(config)

        _, total = await knowledge.list_all(limit=0)
        docs, _ = (await knowledge.list_all(limit=total)) if total else ([], 0)
        click.echo(f"Scanning {len(docs)} documents (force={force}, dry_run={dry_run})")

        updated = skipped_curated = skipped_current = unchanged = 0
        before_count = after_count = 0
        for i, doc in enumerate(docs, 1):
            if i % 100 == 0:
                click.echo(f"  {i}/{len(docs)}...")

            marker = doc.metadata.entities_extractor
            if not force and doc.metadata.entities:
                if marker is None:
                    skipped_curated += 1
                    continue
                if marker >= ENTITY_EXTRACTOR_VERSION:
                    skipped_current += 1
                    continue

            extracted = extract_entities(doc.content, config.lcma.entity_max_per_doc)
            # Barren note (nothing before, nothing extractable): leave the
            # frontmatter pristine rather than stamping a marker — mirrors the
            # enrichment worker's contract.
            if not extracted and not doc.metadata.entities:
                unchanged += 1
                continue
            if extracted == doc.metadata.entities and marker == ENTITY_EXTRACTOR_VERSION:
                unchanged += 1
                continue

            before_count += len(doc.metadata.entities)
            after_count += len(extracted)
            updated += 1
            if pipeline is not None:
                # Route through CorpusIntake, not KnowledgeManager.update: the
                # direct call skipped the Search/graph re-index and emitted no
                # event, manufacturing Drift (task 681ac952). PR1a fixed this on
                # the enrich worker's path; this CLI copy was the other half.
                # origin marks the write as enrich-originated so a running
                # worker drops the event instead of re-enqueueing the node.
                result = await pipeline.intake.note_update(
                    ENRICH_AGENT,
                    NoteUpdateRequest(
                        id=doc.id,
                        entities=extracted,
                        entities_extractor=ENTITY_EXTRACTOR_VERSION,
                    ),
                    origin=EVENT_ORIGIN_ENRICH,
                )
                if result.status != "updated":
                    click.echo(f"  failed to update {doc.id}: {result.message}", err=True)

        label = "would update" if dry_run else "updated"
        click.echo(f"\n{label}: {updated}")
        click.echo(f"skipped (agent-curated): {skipped_curated}")
        click.echo(f"skipped (current extractor): {skipped_current}")
        click.echo(f"unchanged: {unchanged}")
        if updated:
            click.echo(
                f"entities on touched docs: {before_count} -> {after_count}"
                f" (mean {before_count / updated:.1f} -> {after_count / updated:.1f} per doc)"
            )

    asyncio.run(run())


@cli.group()
def inspect() -> None:
    """Inspect agent state, tasks, documents, and backend health."""


@inspect.command(name="health")
@click.pass_context
def inspect_health(ctx: click.Context) -> None:
    """Show backend health (single signal via SearchEngine.health())."""
    from lithos.search import HealthStatus, Healthy, SearchEngine

    config: LithosConfig = ctx.obj["config"]

    async def probe() -> tuple[HealthStatus, int, int]:
        engine = await SearchEngine.create(config)
        return engine.health(), engine.count_documents(), engine.count_chunks()

    status, doc_count, chunk_count = asyncio.run(probe())

    click.echo("Backend health")
    click.echo("=" * 30)
    if isinstance(status, Healthy):
        click.echo("  ✓  search: ok")
        click.echo(f"     documents: {doc_count}")
        click.echo(f"     chunks:    {chunk_count}")
        sys.exit(0)
    click.echo(f"  ✗  search: unavailable: {status.reason}")
    sys.exit(1)


@inspect.command(name="agents")
@click.option(
    "--include-archived",
    is_flag=True,
    default=False,
    help="Also list archived agents (hidden by default).",
)
@click.pass_context
def inspect_agents(ctx: click.Context, include_archived: bool) -> None:
    """List registered agents and their last-seen time."""
    from lithos.coordination import CoordinationService

    config: LithosConfig = ctx.obj["config"]

    async def run() -> None:
        coord = CoordinationService(config)
        await coord.initialize()
        agents = await coord.list_agents(include_archived=include_archived)

        click.echo(f"Agents ({len(agents)} total)\n{'=' * 50}")
        if not agents:
            click.echo("  No agents registered.")
            return

        for agent in agents:
            last_seen = (
                agent.last_seen_at.strftime("%Y-%m-%d %H:%M:%S") if agent.last_seen_at else "never"
            )
            click.echo(f"  {agent.id}")
            click.echo(f"    name:      {agent.name or '—'}")
            click.echo(f"    type:      {agent.type or '—'}")
            click.echo(f"    last seen: {last_seen}")
            if agent.archived_at:
                click.echo(f"    archived:  {agent.archived_at.strftime('%Y-%m-%d %H:%M:%S')}")

    asyncio.run(run())


@inspect.command(name="tasks")
@click.option(
    "--all", "show_all", is_flag=True, default=False, help="Show all tasks, not just open ones"
)
@click.pass_context
def inspect_tasks(ctx: click.Context, show_all: bool) -> None:
    """List coordination tasks (open by default)."""
    from lithos.coordination import CoordinationService

    config: LithosConfig = ctx.obj["config"]

    async def run() -> None:
        coord = CoordinationService(config)
        await coord.initialize()

        task_statuses = await coord.get_task_status(include_all=show_all)

        label = "all" if show_all else "open"
        click.echo(f"Tasks ({len(task_statuses)} {label})\n{'=' * 50}")
        if not task_statuses:
            click.echo("  No tasks found.")
            return

        for ts in task_statuses:
            click.echo(f"  [{ts.status.upper()}] {ts.title}")
            click.echo(f"    id:     {ts.id}")
            if ts.claims:
                for claim in ts.claims:
                    expires = claim.expires_at.strftime("%H:%M:%S")
                    click.echo(f"    claim:  {claim.agent} → {claim.aspect} (expires {expires})")

    asyncio.run(run())


@inspect.command(name="doc")
@click.argument("identifier")
@click.option("--content/--no-content", default=False, help="Show full content (default: no)")
@click.pass_context
def inspect_doc(ctx: click.Context, identifier: str, content: bool) -> None:
    """Inspect a knowledge document by ID or path."""
    from lithos.knowledge import KnowledgeManager

    config: LithosConfig = ctx.obj["config"]

    async def run() -> None:
        knowledge = KnowledgeManager(config)

        # Try by ID first, then by path
        try:
            if len(identifier) == 36 and identifier.count("-") == 4:
                doc, truncated = await knowledge.read(id=identifier)
            else:
                doc, truncated = await knowledge.read(path=identifier)
        except Exception as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)

        click.echo(f"Document: {doc.title}")
        click.echo("=" * 50)
        click.echo(f"  id:      {doc.id}")
        click.echo(f"  path:    {doc.path}")
        click.echo(f"  author:  {doc.metadata.author or '—'}")
        click.echo(f"  tags:    {', '.join(doc.metadata.tags) if doc.metadata.tags else '—'}")
        created = (
            doc.metadata.created_at.strftime("%Y-%m-%d %H:%M") if doc.metadata.created_at else "—"
        )
        updated = (
            doc.metadata.updated_at.strftime("%Y-%m-%d %H:%M") if doc.metadata.updated_at else "—"
        )
        click.echo(f"  created: {created}")
        click.echo(f"  updated: {updated}")
        click.echo(f"  size:    {len(doc.content)} chars")

        if content:
            click.echo("\nContent:")
            click.echo("-" * 50)
            click.echo(doc.content)
            if truncated:
                click.echo("\n[content truncated]")

    asyncio.run(run())


@cli.command()
@click.option(
    "--agent",
    "-a",
    default=None,
    help="Filter entries by agent ID",
)
@click.option(
    "--since",
    "-s",
    default=None,
    help="Only show entries after this ISO-8601 timestamp (e.g. 2026-01-01T00:00:00)",
)
@click.option(
    "--limit",
    "-n",
    type=int,
    default=50,
    help="Maximum number of entries to show (default: 50)",
)
@click.option(
    "--doc",
    default=None,
    help="Filter entries by document ID",
)
@click.pass_context
def audit(
    ctx: click.Context, agent: str | None, since: str | None, limit: int, doc: str | None
) -> None:
    """Show the read-access audit log.

    Displays documents that have been read or returned in search results,
    with the agent that triggered each access.
    """
    import asyncio

    from lithos.coordination import CoordinationService

    config: LithosConfig = ctx.obj["config"]

    async def run() -> None:
        service = CoordinationService(config)
        await service.initialize()
        entries = await service.get_audit_log(agent_id=agent, after=since, limit=limit, doc_id=doc)

        if not entries:
            click.echo("No audit log entries found.")
            return

        click.echo(f"{'ID':>6}  {'TIMESTAMP':<27}  {'AGENT':<20}  {'OP':<14}  DOC ID")
        click.echo("-" * 95)
        for e in entries:
            ts = e.timestamp.isoformat() if e.timestamp else "unknown"
            click.echo(f"{e.id:>6}  {ts:<27}  {e.agent_id:<20}  {e.operation:<14}  {e.doc_id}")

    asyncio.run(run())


# ---------------------------------------------------------------------------
# lithos eval — LLM eval suite (docs/plans/llm-eval-suite.md)
# ---------------------------------------------------------------------------

_SINCE_UNITS = {"d": 86400, "h": 3600, "m": 60}


def _parse_since(value: str) -> datetime:
    """``7d`` / ``12h`` / ``30m`` → the UTC instant that far in the past."""
    text = value.strip().lower()
    if len(text) < 2 or text[-1] not in _SINCE_UNITS or not text[:-1].isdigit():
        raise click.BadParameter("expected <N>d, <N>h or <N>m (e.g. 7d)", param_hint="--since")
    return datetime.now(UTC) - timedelta(seconds=int(text[:-1]) * _SINCE_UNITS[text[-1]])


@cli.group(name="eval")
def eval_group() -> None:
    """LLM eval suite: fixtures from the call log and per-model reports."""


@eval_group.command(name="export")
@click.option("--since", default="7d", show_default=True, help="Window back from now: <N>d|h|m.")
@click.option("--model", default=None, help="Only calls made by this model id.")
@click.option("--shadow", is_flag=True, default=False, help="Export shadow-mode calls instead.")
@click.option("--limit", type=click.IntRange(min=1), default=None, help="At most this many cases.")
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write JSONL here instead of stdout.",
)
@click.pass_context
def eval_export(
    ctx: click.Context,
    since: str,
    model: str | None,
    shadow: bool,
    limit: int | None,
    out: Path | None,
) -> None:
    """Export replayable calls as golden-set cases (JSONL, one case per line).

    Reads stats.db and the llm-calls blob store under the data directory;
    safe to run beside a live server, or point -d at a copy.
    """
    import json

    from lithos.cognitive_memory import export_llm_calls

    config: LithosConfig = ctx.obj["config"]
    cases, missing = asyncio.run(
        export_llm_calls(config, since=_parse_since(since), model=model, shadow=shadow, limit=limit)
    )
    lines = [json.dumps(case, ensure_ascii=False, sort_keys=True) for case in cases]
    if out is None:
        for line in lines:
            click.echo(line)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    summary = f"{len(cases)} cases exported"
    if missing:
        summary += f" ({missing} calls skipped: blob missing)"
    click.echo(summary, err=True)


@eval_group.command(name="log-report")
@click.option("--since", default="7d", show_default=True, help="Window back from now: <N>d|h|m.")
@click.option("--shadow", is_flag=True, default=False, help="Report shadow-mode calls instead.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON instead of text.")
@click.pass_context
def eval_log_report(ctx: click.Context, since: str, shadow: bool, as_json: bool) -> None:
    """Summarise the call log per model: outcome rates, tokens, latency, edges per call."""
    import json

    from lithos.cognitive_memory import llm_call_log_report

    config: LithosConfig = ctx.obj["config"]
    summaries, text = asyncio.run(
        llm_call_log_report(config, since=_parse_since(since), shadow=shadow)
    )
    click.echo(json.dumps(summaries, indent=2) if as_json else text)


def _llm_config_for_eval(
    *,
    model: str,
    base_url: str | None,
    api_key_env: str,
    reasoning_effort: str | None,
    temperature: float | None,
    max_output_tokens: int | None,
    timeout: float | None,
    extra_body: str | None,
    confidence_floor: float | None,
) -> Any:
    """LlmConfig for one eval run; unset options keep the config defaults."""
    import json
    import os

    from lithos.config import LlmConfig

    fields: dict[str, Any] = {"model": model, "base_url": base_url}
    key = os.environ.get(api_key_env)
    if key:
        fields["api_key"] = key
    if reasoning_effort is not None:
        fields["reasoning_effort"] = reasoning_effort
    if temperature is not None:
        fields["temperature"] = temperature
    if max_output_tokens is not None:
        fields["max_output_tokens"] = max_output_tokens
    if timeout is not None:
        fields["timeout_seconds"] = timeout
    if extra_body is not None:
        try:
            fields["extra_body"] = json.loads(extra_body)
        except ValueError as exc:
            raise click.BadParameter(
                f"not a JSON object: {exc}", param_hint="--extra-body"
            ) from exc
    if confidence_floor is not None:
        fields["confidence_floor"] = confidence_floor
    return LlmConfig(**fields)


@eval_group.command(name="run")
@click.option("--artefact", type=click.Choice(["edges"]), default="edges", show_default=True)
@click.option(
    "--cases",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("evals/edges/cases.jsonl"),
    show_default=True,
)
@click.option(
    "--labels",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="labels.jsonl (default: labels.jsonl beside --cases when it exists).",
)
@click.option(
    "--prices",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("evals/prices.toml"),
    show_default=True,
)
@click.option(
    "--runs-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("evals/runs"),
    show_default=True,
)
@click.option("--model", required=True, help="Model id as the endpoint names it.")
@click.option(
    "--base-url", default=None, help="OpenAI-compatible /v1 endpoint (not needed with --recorded)."
)
@click.option(
    "--api-key-env",
    default="OPENROUTER_API_KEY",
    show_default=True,
    help="Environment variable holding the API key (never pass the key itself).",
)
@click.option("--reasoning-effort", default=None, help="none|minimal|low|medium|high|xhigh|max.")
@click.option("--temperature", type=float, default=None)
@click.option("--max-output-tokens", type=click.IntRange(min=1), default=None)
@click.option("--timeout", type=float, default=None, help="Seconds per call.")
@click.option("--extra-body", default=None, help="JSON object merged into every request.")
@click.option("--confidence-floor", type=click.FloatRange(0.0, 1.0), default=None)
@click.option("--limit", type=click.IntRange(min=1), default=None, help="First N cases only.")
@click.option("--concurrency", type=click.IntRange(min=1), default=4, show_default=True)
@click.option(
    "--recorded",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Score recorded completions ({case_id, completion} JSONL) instead of calling an endpoint.",
)
@click.option(
    "--json", "as_json", is_flag=True, default=False, help="Print the run document as JSON."
)
def eval_run(
    artefact: str,
    cases: Path,
    labels: Path | None,
    prices: Path,
    runs_dir: Path,
    model: str,
    base_url: str | None,
    api_key_env: str,
    reasoning_effort: str | None,
    temperature: float | None,
    max_output_tokens: int | None,
    timeout: float | None,
    extra_body: str | None,
    confidence_floor: float | None,
    limit: int | None,
    concurrency: int,
    recorded: Path | None,
    as_json: bool,
) -> None:
    """Run a golden set against a model and write evals/runs/<ts>-<model>.json.

    Reuses the production prompt builder, client and parser; writes nothing
    but the run file. Compare two runs with `lithos eval compare`.
    """
    import json

    from lithos.cognitive_memory import run_llm_eval

    if base_url is None and recorded is None:
        raise click.UsageError("--base-url is required unless --recorded is given")
    if labels is None and (cases.parent / "labels.jsonl").exists():
        labels = cases.parent / "labels.jsonl"
    llm_config = _llm_config_for_eval(
        model=model,
        base_url=base_url,
        api_key_env=api_key_env,
        reasoning_effort=reasoning_effort,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        timeout=timeout,
        extra_body=extra_body,
        confidence_floor=confidence_floor,
    )
    marks = {"ok": ".", "partial": "p", "empty": "e", "parse_error": "P", "error": "E"}

    def progress(outcome: str) -> None:
        click.echo(marks.get(outcome, "?"), nl=False, err=True)

    try:
        path, document, summary = asyncio.run(
            run_llm_eval(
                artefact=artefact,
                cases_path=cases,
                labels_path=labels,
                prices_path=prices,
                runs_dir=runs_dir,
                llm_config=llm_config,
                limit=limit,
                concurrency=concurrency,
                recorded_path=recorded,
                progress=None if as_json else progress,
            )
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if not as_json:
        click.echo("", err=True)
    click.echo(json.dumps(document, indent=1) if as_json else summary)
    click.echo(f"run written: {path}", err=True)


@eval_group.command(name="compare")
@click.argument("incumbent", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("candidate", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--gate", is_flag=True, default=False, help="Apply evals/POLICY.md; exit 1 when not promotable."
)
@click.option(
    "--policy",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("evals/POLICY.md"),
    show_default=True,
)
def eval_compare(incumbent: Path, candidate: Path, gate: bool, policy: Path) -> None:
    """Side-by-side metrics for two run files; --gate adds the promotion verdict."""
    from lithos.cognitive_memory import compare_llm_eval_runs

    try:
        text, promotable = compare_llm_eval_runs(
            incumbent, candidate, apply_gate=gate, policy_path=policy if gate else None
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(text)
    if gate and not promotable:
        sys.exit(1)


@eval_group.command(name="retrieve-pool")
@click.option(
    "--queries",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="queries.jsonl: {query_id, query, caller, slice, scope?, source?} per line.",
)
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    required=True,
    help="cases.jsonl to write (overwritten).",
)
@click.option("--depth", type=click.IntRange(min=1), default=10, show_default=True)
@click.option(
    "--text-chars",
    type=click.IntRange(min=50),
    default=600,
    show_default=True,
    help="Head of each pooled note's text kept for the labeller.",
)
@click.pass_context
def eval_retrieve_pool(
    ctx: click.Context, queries: Path, out: Path, depth: int, text_chars: int
) -> None:
    """Run a query set through hybrid, semantic and retrieve; write the pooled cases.

    Point --data-dir at a COPY of a data directory, never one a server has
    open. Retrieval runs without writing receipts or coactivation, and no
    enrich worker is started, so the copy is left as it was.
    """
    from lithos.cognitive_memory import pool_retrieval_eval
    from lithos.pipeline import build_pipeline

    config: LithosConfig = ctx.obj["config"]
    if not config.lcma.enabled:
        raise click.ClickException("LCMA is disabled in this config; retrieve cannot run")

    async def run() -> int:
        pipeline = await build_pipeline(config)
        pipeline.graph.load_cache()
        await pipeline.memory.start(enrich=False)
        try:
            return await pool_retrieval_eval(
                memory=pipeline.memory,
                search=pipeline.search,
                knowledge=pipeline.knowledge,
                queries_path=queries,
                out_path=out,
                data_dir=config.storage.data_dir,
                depth=depth,
                text_chars=text_chars,
                progress=lambda case_id: click.echo(f"pooled {case_id}", err=True),
            )
        finally:
            await pipeline.memory.stop()
            await pipeline.aclose()

    try:
        n = asyncio.run(run())
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"wrote {n} cases to {out}")


@eval_group.command(name="retrieve-score")
@click.option(
    "--cases",
    "cases_paths",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    multiple=True,
    required=True,
    help="cases.jsonl; repeat for the public and private roots.",
)
@click.option(
    "--labels",
    "labels_paths",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    multiple=True,
    required=True,
    help="labels.jsonl; repeat per root.",
)
@click.option(
    "--runs-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("evals/runs"),
    show_default=True,
)
@click.option("--k", type=click.IntRange(min=1), default=10, show_default=True)
@click.option(
    "--floor",
    type=click.FloatRange(0.0, 1.0),
    default=0.35,
    show_default=True,
    help="The caller's relevance floor to read the sweep at (robot recall uses 0.35).",
)
@click.option(
    "--json", "as_json", is_flag=True, default=False, help="Print the run document as JSON."
)
def eval_retrieve_score(
    cases_paths: tuple[Path, ...],
    labels_paths: tuple[Path, ...],
    runs_dir: Path,
    k: int,
    floor: float,
    as_json: bool,
) -> None:
    """Score pooled cases against their labels; write evals/runs/<ts>-retrieval.json."""
    import json

    from lithos.cognitive_memory import score_retrieval_eval

    try:
        path, document, text = score_retrieval_eval(
            cases_paths=list(cases_paths),
            labels_paths=list(labels_paths),
            runs_dir=runs_dir,
            k=k,
            floor=floor,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(document, indent=1) if as_json else text)
    click.echo(f"run written to {path}", err=True)


def main() -> None:
    """Main entry point."""
    cli()


if __name__ == "__main__":
    main()
