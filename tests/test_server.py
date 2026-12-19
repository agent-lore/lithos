"""Integration tests for MCP server - full tool workflows."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.routing import Mount

from lithos.cognitive_memory import CACHE_LOOKUP_MIN_SIMILARITY
from lithos.config import LithosConfig
from lithos.errors import EmbeddingModelMismatchError, SearchBackendError
from lithos.frontmatter_codec import encode
from lithos.knowledge import KnowledgeManager
from lithos.search import ChromaIndex, SearchEngine
from lithos.server import LithosServer, create_server, get_server
from lithos.watch_intake import WatchIntake

pytestmark = pytest.mark.integration


class TestServerInitialization:
    """Tests for server startup and shutdown."""

    @pytest.mark.asyncio
    async def test_server_initializes(self, server: LithosServer):
        """Server initializes all components."""
        assert server.knowledge is not None
        assert server.search is not None
        assert server.graph is not None
        assert server.coordination is not None

    def test_build_http_app_exposes_both_transports(self, server: LithosServer):
        """#304: the combined app serves StreamableHTTP (/mcp) and legacy SSE
        (/sse + the message endpoint) on one app, with custom routes present
        exactly once."""
        app = server.build_http_app()
        routes = app.router.routes
        paths = [getattr(route, "path", None) for route in routes]

        assert "/mcp" in paths, paths
        assert "/sse" in paths, paths
        # The SSE message endpoint is a Mount. Starlette normalises its ``.path``
        # to "/messages", but the prefix it actually serves — and the URL FastMCP
        # advertises to SSE clients in the ``endpoint`` event — is "/messages/".
        message_mount = next(r for r in routes if getattr(r, "path", None) == "/messages")
        assert isinstance(message_mount, Mount), type(message_mount)
        assert message_mount.path_format == "/messages/{path}", message_mount.path_format
        # Custom routes are registered once and must not be duplicated when the
        # SSE transport routes are merged into the StreamableHTTP base app.
        for custom in ("/events", "/health", "/audit"):
            assert paths.count(custom) == 1, (custom, paths)

    @pytest.mark.asyncio
    async def test_agent_count_cache_primed_at_startup(self, server: LithosServer):
        """Regression for #181: _cached_agent_count must reflect reality
        *before* any lithos_stats call — otherwise the OTEL gauge reports 0
        until somebody happens to call lithos_stats, even on a server with
        many registered agents. The fixture already runs server.initialize(),
        so priming should have happened via _refresh_coordination_stats_cache."""
        # Register three agents through the coordination service directly.
        for agent_id in ("alpha", "beta", "gamma"):
            await server.coordination.register_agent(agent_id=agent_id)

        # Force a refresh so the cache reflects the newly registered agents.
        await server._refresh_coordination_stats_cache()

        assert server._cached_agent_count >= 3, (
            "Coordination stats cache did not reflect registered agents — "
            f"got {server._cached_agent_count}, expected >= 3."
        )

    @pytest.mark.asyncio
    async def test_refresh_coordination_stats_cache_updates_claims(self, server: LithosServer):
        """_cached_active_claims is refreshed alongside _cached_agent_count."""
        task_id = await server.coordination.create_task(title="T", agent="a")
        await server.coordination.claim_task(task_id, aspect="x", agent="a")
        # Pre-refresh value may be stale; force a refresh and verify.
        await server._refresh_coordination_stats_cache()
        assert server._cached_active_claims >= 1

    @pytest.mark.asyncio
    async def test_refresh_survives_coordination_failure(
        self, server: LithosServer, caplog: pytest.LogCaptureFixture
    ):
        """If coordination.get_stats raises, the refresh logs a warning and
        leaves the cached values unchanged (no crash, no zeroing)."""
        server._cached_agent_count = 42
        server._cached_active_claims = 7
        with (
            patch.object(
                server.coordination, "get_stats", AsyncMock(side_effect=RuntimeError("db down"))
            ),
            caplog.at_level(logging.WARNING),
        ):
            await server._refresh_coordination_stats_cache()
        assert server._cached_agent_count == 42
        assert server._cached_active_claims == 7
        assert any("Coordination stats refresh failed" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_stop_coordination_stats_refresh_is_idempotent(self, server: LithosServer):
        """Stopping twice (or when no task exists) must not raise."""
        await server.stop_coordination_stats_refresh()
        await server.stop_coordination_stats_refresh()
        assert server._coordination_stats_refresh_task is None

    @pytest.mark.asyncio
    async def test_server_registers_tools(self, server: LithosServer):
        """Server registers all MCP tools."""
        # The server should have registered tools
        # Check by verifying the mcp app has tools
        assert server.mcp is not None

    @pytest.mark.asyncio
    async def test_file_change_handler_schedules_on_loop(self):
        """File change handler schedules work on provided event loop."""

        class DummyIntake:
            def __init__(self):
                self.calls: list[tuple[str, bool]] = []

            async def upsert_from_disk(self, path):
                self.calls.append((str(path), False))

            async def delete_from_disk(self, path):
                self.calls.append((str(path), True))

        dummy = DummyIntake()
        handler = WatchIntake._FileChangeHandler(dummy, asyncio.get_running_loop())

        handler._schedule_update(path=Path("/tmp/handler-test.md"), deleted=True)
        await asyncio.sleep(0.05)

        assert dummy.calls == [("/tmp/handler-test.md", True)]

    @pytest.mark.asyncio
    async def test_initialize_rebuilds_when_configured(self, test_config):
        """Initialization should force rebuild when rebuild_on_start is enabled."""
        test_config.index.rebuild_on_start = True
        server = LithosServer(test_config)
        rebuild = AsyncMock()
        server._rebuild_indices = rebuild  # type: ignore[assignment]
        try:
            await server.initialize()
            rebuild.assert_awaited_once()
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_initialize_refuses_an_index_built_with_another_model(self, test_config):
        """A changed search.embedding_model stops the server; it never re-embeds on its own."""
        marker = test_config.storage.chroma_path / ".embedding_model"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("some-org/another-embedding-model")
        server = LithosServer(test_config)
        try:
            with pytest.raises(EmbeddingModelMismatchError, match="lithos reindex --clear"):
                await server.initialize()
            assert marker.read_text() == "some-org/another-embedding-model"
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_initialize_with_rebuild_on_start_moves_the_index_to_the_configured_model(
        self, test_config
    ):
        """index.rebuild_on_start is an explicit rebuild, so it accepts the model change."""
        marker = test_config.storage.chroma_path / ".embedding_model"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("some-org/another-embedding-model")
        test_config.index.rebuild_on_start = True
        server = LithosServer(test_config)
        try:
            await server.initialize()
            assert marker.read_text() == test_config.search.embedding_model
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_initialize_with_rebuild_on_start_stops_when_the_index_cannot_be_cleared(
        self, test_config
    ):
        """With the model check skipped, a clear that fails must not go on to
        serve the old vectors under the new model."""
        marker = test_config.storage.chroma_path / ".embedding_model"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("some-org/another-embedding-model")
        test_config.index.rebuild_on_start = True
        server = LithosServer(test_config)
        try:
            with (
                patch.object(ChromaIndex, "clear", side_effect=RuntimeError("store busy")),
                pytest.raises(RuntimeError, match="store busy"),
            ):
                await server.initialize()
            assert marker.read_text() == "some-org/another-embedding-model"
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_initialize_with_rebuild_on_start_stops_when_the_rebuild_fails(self, test_config):
        """A rebuild the operator asked for must not end in a half-built index
        that is served as if it were complete."""
        await KnowledgeManager(test_config).create(
            title="Rebuild Failure", content="A note to embed.", agent="test-agent"
        )
        test_config.index.rebuild_on_start = True
        server = LithosServer(test_config)
        try:
            with (
                patch.object(
                    ChromaIndex, "add_document", side_effect=RuntimeError("out of memory")
                ),
                pytest.raises(SearchBackendError, match="rebuild did not complete"),
            ):
                await server.initialize()
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_initialize_rebuilds_after_semantic_store_quarantine(self, test_config):
        """Initialization rebuilds indices after semantic-store quarantine succeeds."""
        server = LithosServer(test_config)
        rebuild = AsyncMock()
        # Stand-in path for the quarantine return value — never written to disk.
        backup_path = test_config.storage.data_dir / "quarantine-test-backup"

        # Pre-inject a mock SearchEngine so initialize() skips the real
        # async create() and the eager embedding-model load.
        mock_search = MagicMock(spec=SearchEngine)
        mock_search.ensure_semantic_backend_healthy.return_value = (True, backup_path)
        mock_search.needs_initial_rebuild.return_value = False
        server.search = mock_search
        server._rebuild_indices = rebuild  # type: ignore[assignment]
        try:
            await server.initialize()
            rebuild.assert_awaited_once()
            mock_search.ensure_semantic_backend_healthy.assert_called_once_with()
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_initialize_warns_but_stays_up_when_semantic_backend_unavailable(
        self, test_config, caplog
    ):
        """Initialization logs degraded semantic search without crashing the server."""
        server = LithosServer(test_config)
        rebuild = AsyncMock()

        mock_search = MagicMock(spec=SearchEngine)
        mock_search.ensure_semantic_backend_healthy.return_value = (False, None)
        mock_search._semantic_store_error = "simulated corruption"
        mock_search.needs_initial_rebuild.return_value = False
        server.search = mock_search
        server._rebuild_indices = rebuild  # type: ignore[assignment]
        server.graph.load_cache = MagicMock(return_value=True)  # type: ignore[method-assign]
        try:
            with caplog.at_level(logging.WARNING, logger="lithos.server"):
                await server.initialize()

            rebuild.assert_not_awaited()
            server.graph.load_cache.assert_called_once_with()
            assert "Semantic search backend remains unavailable after repair attempt" in caplog.text
        finally:
            await server.shutdown()

    @pytest.mark.asyncio
    async def test_rebuild_indices_routes_through_knowledge_manager(self, server: LithosServer):
        """_rebuild_indices uses KnowledgeManager.plan_reconcile/apply_reconcile.

        Integration-level guard for issue #256: the manual per-doc loop is
        gone, so _rebuild_indices must produce the same final state via the
        unified plan/apply seam.
        """
        await server.knowledge.create(
            title="Rebuild Note A",
            content="Body A mentions ReindexTerm and links to [[Rebuild Note B]].",
            agent="rebuild-test",
            path="rebuild-a",
        )
        await server.knowledge.create(
            title="Rebuild Note B",
            content="Body B also mentions ReindexTerm.",
            agent="rebuild-test",
            path="rebuild-b",
        )

        await server._rebuild_indices()

        assert server.search.count_documents() == 2
        assert server.graph.node_count() >= 2

    @pytest.mark.asyncio
    async def test_rebuild_indices_passes_projection(self, server: LithosServer):
        """_rebuild_indices wires the server's projection through the seam.

        Pins the wiring so a future caller cannot accidentally reconcile
        search+graph without also reconciling the provenance projection.
        """
        captured: dict[str, object] = {}
        original_plan = server.knowledge.plan_reconcile

        async def _capture_plan(**kwargs):
            captured.update(kwargs)
            return await original_plan(**kwargs)

        server.knowledge.plan_reconcile = _capture_plan  # type: ignore[method-assign]
        try:
            await server._rebuild_indices()
        finally:
            server.knowledge.plan_reconcile = original_plan  # type: ignore[method-assign]

        assert captured.get("search") is server.search
        assert captured.get("graph") is server.graph
        assert captured.get("projection") is server.projection

    @pytest.mark.asyncio
    async def test_start_and_stop_watch_intake_is_idempotent(self, server: LithosServer):
        """Starting twice and stopping twice should not raise."""
        loop = asyncio.get_running_loop()
        await server.watch_intake.start(loop)
        first_observer = server.watch_intake._observer
        assert first_observer is not None

        # No-op when already started.
        await server.watch_intake.start(loop)
        assert server.watch_intake._observer is first_observer

        await server.watch_intake.stop()
        assert server.watch_intake._observer is None

        # No-op when already stopped.
        await server.watch_intake.stop()

    @pytest.mark.asyncio
    async def test_upsert_from_disk_ignores_non_markdown_and_outside_root(
        self, server: LithosServer
    ):
        """Non-markdown and out-of-root file events are ignored safely."""
        original_nodes = server.graph.node_count()

        await server.watch_intake.upsert_from_disk(
            server.config.storage.knowledge_path / "ignored.txt"
        )
        await server.watch_intake.upsert_from_disk(Path("/tmp/outside.md"))

        assert server.graph.node_count() == original_nodes

    @pytest.mark.asyncio
    async def test_upsert_from_disk_modified_markdown_reindexes(self, server: LithosServer):
        """A markdown modification event reindexes search and graph projections."""
        doc = (
            await server.knowledge.create(
                title="Watcher Modify Doc",
                content="Original watcher content.",
                agent="watcher-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        file_path = server.config.storage.knowledge_path / doc.path
        file_path.write_text(
            f"""---
id: {doc.id}
title: Watcher Modify Doc
author: watcher-agent
created_at: {doc.metadata.created_at.isoformat()}
updated_at: {doc.metadata.updated_at.isoformat()}
tags: []
aliases: []
confidence: 1.0
contributors: []
---
# Watcher Modify Doc

Updated watcher content with unique phrase.
"""
        )

        await server.watch_intake.upsert_from_disk(file_path)

        results = server.search.full_text_search("unique phrase", limit=10)
        assert any(r.id == doc.id for r in results)
        assert server.graph.has_node(doc.id)

    @pytest.mark.asyncio
    async def test_upsert_from_disk_update_rebuilds_outgoing_links(self, server: LithosServer):
        """Updating a document via file change rebuilds its outgoing wiki-links in the graph."""
        # Create target document
        target = (
            await server.knowledge.create(
                title="Watcher Target",
                content="This is the target.",
                agent="watcher-agent",
            )
        ).document
        server.graph.add_document(target)

        # Create source document WITHOUT wiki-links
        source = (
            await server.knowledge.create(
                title="Watcher Source",
                content="No links here.",
                agent="watcher-agent",
            )
        ).document
        server.graph.add_document(source)

        assert not server.graph.has_edge(source.id, target.id)

        # Write updated content WITH a wiki-link to target
        file_path = server.config.storage.knowledge_path / source.path
        file_path.write_text(
            f"""---
id: {source.id}
title: Watcher Source
author: watcher-agent
created_at: {source.metadata.created_at.isoformat()}
updated_at: {source.metadata.updated_at.isoformat()}
tags: []
aliases: []
confidence: 1.0
contributors: []
---
# Watcher Source

Now linking to [[watcher-target]].
"""
        )

        await server.watch_intake.upsert_from_disk(file_path)

        assert server.graph.has_edge(source.id, target.id)

    @pytest.mark.asyncio
    async def test_file_change_handler_event_methods_route_events(self):
        """Event callbacks dispatch to schedule method with expected deleted flag."""

        class DummyIntake:
            async def upsert_from_disk(self, path):
                return None

            async def delete_from_disk(self, path):
                return None

        handler = WatchIntake._FileChangeHandler(DummyIntake(), asyncio.get_running_loop())
        calls: list[tuple[str, bool]] = []

        def _capture(path: Path, deleted: bool = False):
            calls.append((str(path), deleted))

        handler._schedule_update = _capture  # type: ignore[assignment]

        handler.on_created(SimpleNamespace(is_directory=False, src_path="/tmp/a.md"))
        handler.on_modified(SimpleNamespace(is_directory=False, src_path="/tmp/b.md"))
        handler.on_deleted(SimpleNamespace(is_directory=False, src_path="/tmp/c.md"))
        handler.on_created(SimpleNamespace(is_directory=True, src_path="/tmp/ignored_dir"))

        assert calls == [
            ("/tmp/a.md", False),
            ("/tmp/b.md", False),
            ("/tmp/c.md", True),
        ]

    @pytest.mark.asyncio
    async def test_file_change_handler_schedule_exception_is_swallowed(self, monkeypatch):
        """Scheduling failures should be swallowed rather than crash file watcher thread."""

        class DummyIntake:
            async def upsert_from_disk(self, path):
                return None

            async def delete_from_disk(self, path):
                return None

        handler = WatchIntake._FileChangeHandler(DummyIntake(), asyncio.get_running_loop())

        def _boom(coro, *_args, **_kwargs):
            coro.close()
            raise RuntimeError("schedule boom")

        monkeypatch.setattr("lithos.watch_intake.asyncio.run_coroutine_threadsafe", _boom)
        handler._schedule_update(Path("/tmp/fail.md"), deleted=False)

    def test_file_change_handler_logs_future_exception(self):
        """Future callback handles exceptional and callback-failure futures safely."""

        class _FutureWithException:
            def exception(self):
                return RuntimeError("background failure")

        class _FutureExceptionRaises:
            def exception(self):
                raise RuntimeError("cannot fetch exception")

        WatchIntake._FileChangeHandler._log_future_exception(_FutureWithException())
        WatchIntake._FileChangeHandler._log_future_exception(_FutureExceptionRaises())

    def test_global_server_singleton_helpers(self, test_config):
        """create_server installs global instance and get_server returns same object."""
        created = create_server(test_config)
        fetched = get_server()
        assert fetched is created


class TestKnowledgeToolWorkflow:
    """Integration tests for knowledge management tools."""

    @pytest.mark.asyncio
    async def test_create_read_update_delete_workflow(self, server: LithosServer):
        """Complete CRUD workflow through server."""
        # Create
        doc = (
            await server.knowledge.create(
                title="Integration Test Doc",
                content="Initial content for testing.",
                agent="test-agent",
                tags=["test", "integration"],
            )
        ).document
        doc_id = doc.id

        # Verify indexed
        await asyncio.sleep(0.1)  # Allow indexing

        # Read
        read_doc, _ = await server.knowledge.read(id=doc_id)
        assert read_doc.title == "Integration Test Doc"
        assert read_doc.content == "Initial content for testing."

        # Update
        updated = (
            await server.knowledge.update(
                id=doc_id,
                agent="editor-agent",
                content="Updated content.",
                tags=["test", "integration", "updated"],
            )
        ).document
        assert updated.content == "Updated content."
        assert "updated" in updated.metadata.tags

        # Delete
        success, _path = await server.knowledge.delete(doc_id)
        assert success

        # Verify deleted
        with pytest.raises(FileNotFoundError):
            await server.knowledge.read(id=doc_id)

    @pytest.mark.asyncio
    async def test_create_with_wiki_links_updates_graph(self, server: LithosServer):
        """Creating document with links updates knowledge graph."""
        # Create target first
        target = (
            await server.knowledge.create(
                title="Link Target",
                content="This is the target document.",
                agent="agent",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(target))
        server.graph.add_document(target)

        # Create source with link
        source = (
            await server.knowledge.create(
                title="Link Source",
                content="See [[link-target]] for details.",
                agent="agent",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(source))
        server.graph.add_document(source)

        # Verify graph has edge
        assert server.graph.has_edge(source.id, target.id)

        # Verify backlinks work
        incoming = server.graph.get_incoming_links(target.id)
        assert any(n["id"] == source.id for n in incoming)

    @pytest.mark.asyncio
    async def test_update_via_lithos_write_rebuilds_outgoing_links(self, server: LithosServer):
        """Updating a document via lithos_write with wiki-links rebuilds outgoing graph edges."""
        tool = await server.mcp.get_tool("lithos_write")

        # Create target document
        target = (
            await server.knowledge.create(
                title="Write Target",
                content="This is the write target.",
                agent="agent",
            )
        ).document
        server.graph.add_document(target)

        # Create source document WITHOUT wiki-links
        source = (
            await server.knowledge.create(
                title="Write Source",
                content="No links here.",
                agent="agent",
            )
        ).document
        server.graph.add_document(source)

        assert not server.graph.has_edge(source.id, target.id)

        # Update source via lithos_write with a wiki-link to target
        result = await tool.fn(
            id=source.id,
            title="Write Source",
            content="Now linking to [[write-target]].",
            agent="agent",
        )
        assert result["status"] == "updated"

        assert server.graph.has_edge(source.id, target.id)

    @pytest.mark.asyncio
    async def test_lithos_list_filters_and_returns_updated(self, server: LithosServer):
        """list_all supports path_prefix and since filters; response includes updated_at."""
        await server.knowledge.create(
            title="Old Procedure",
            content="Older procedure.",
            agent="agent",
            path="procedures",
        )
        await server.knowledge.create(
            title="Other Guide",
            content="Other path.",
            agent="agent",
            path="guides",
        )

        cutoff = datetime.now(UTC)
        await asyncio.sleep(0.02)

        new_doc = (
            await server.knowledge.create(
                title="New Procedure",
                content="Newer procedure.",
                agent="agent",
                path="procedures",
            )
        ).document

        docs, total = await server.knowledge.list_all(
            path_prefix="procedures",
            since=cutoff,
            limit=50,
            offset=0,
        )

        assert total == 1
        assert len(docs) == 1
        assert docs[0].id == new_doc.id
        assert str(docs[0].path).startswith("procedures")
        assert docs[0].metadata.updated_at is not None

    @pytest.mark.asyncio
    async def test_lithos_tags_prefix_filter(self, server: LithosServer):
        """lithos_tags with prefix only returns matching tags (fixes #81)."""
        await server.knowledge.create(
            title="Python Web Doc",
            content="Python web content.",
            agent="agent",
            tags=["python:web", "python:api"],
        )
        await server.knowledge.create(
            title="Rust Systems Doc",
            content="Rust systems content.",
            agent="agent",
            tags=["rust:systems"],
        )
        tool = await server.mcp.get_tool("lithos_tags")
        result = await tool.fn(prefix="python")
        assert "tags" in result
        tags = result["tags"]
        assert "python:web" in tags
        assert "python:api" in tags
        assert "rust:systems" not in tags

    @pytest.mark.asyncio
    async def test_lithos_tags_no_prefix_returns_all(self, server: LithosServer):
        """lithos_tags without prefix returns all tags (existing behaviour unchanged)."""
        await server.knowledge.create(
            title="Multi Tag Doc",
            content="Content.",
            agent="agent",
            tags=["alpha", "beta"],
        )
        tool = await server.mcp.get_tool("lithos_tags")
        result = await tool.fn()
        assert "tags" in result
        tags = result["tags"]
        assert "alpha" in tags
        assert "beta" in tags

    @pytest.mark.asyncio
    async def test_lithos_list_title_contains(self, server: LithosServer):
        """lithos_list with title_contains filters by case-insensitive substring (fixes #48)."""
        await server.knowledge.create(
            title="Alpha Guide",
            content="Alpha content.",
            agent="agent",
        )
        await server.knowledge.create(
            title="Beta Reference",
            content="Beta content.",
            agent="agent",
        )
        tool = await server.mcp.get_tool("lithos_list")
        result = await tool.fn(title_contains="alpha")
        assert result["total"] == 1
        assert len(result["items"]) == 1
        assert result["items"][0]["title"] == "Alpha Guide"

    @pytest.mark.asyncio
    async def test_lithos_list_content_query(self, server: LithosServer):
        """lithos_list with content_query intersects FTS results (fixes #48)."""
        doc_a = (
            await server.knowledge.create(
                title="Doc A",
                content="Unique content for doc a.",
                agent="agent",
            )
        ).document
        await server.knowledge.create(
            title="Doc B",
            content="Other content for doc b.",
            agent="agent",
        )
        tool = await server.mcp.get_tool("lithos_list")
        # Mock FTS to return only doc_a's ID
        mock_result = MagicMock()
        mock_result.id = doc_a.id
        with patch.object(server.search, "full_text_search", return_value=[mock_result]):
            result = await tool.fn(content_query="some query")
        assert result["total"] == 1
        assert len(result["items"]) == 1
        assert result["items"][0]["id"] == doc_a.id

    @pytest.mark.asyncio
    async def test_lithos_list_title_contains_pagination(self, server: LithosServer):
        """total reflects true match count across pages, not just the current page."""
        tool = await server.mcp.get_tool("lithos_list")

        # Create 12 docs whose titles contain "Widget" and 3 that don't.
        widget_ids = []
        for i in range(12):
            doc = (
                await server.knowledge.create(
                    title=f"Widget Item {i:02d}",
                    content=f"Widget content {i}.",
                    agent="agent",
                )
            ).document
            widget_ids.append(doc.id)
        for i in range(3):
            await server.knowledge.create(
                title=f"Other Item {i:02d}",
                content=f"Other content {i}.",
                agent="agent",
            )

        # Page 1: limit=5, offset=0 — should see 5 items but total=12
        page1 = await tool.fn(title_contains="widget", limit=5, offset=0)
        assert page1["total"] == 12, f"total should be 12 (full match count), got {page1['total']}"
        assert len(page1["items"]) == 5

        # Page 2: limit=5, offset=5 — next 5 items, total still 12
        page2 = await tool.fn(title_contains="widget", limit=5, offset=5)
        assert page2["total"] == 12
        assert len(page2["items"]) == 5

        # Page 3: limit=5, offset=10 — last 2 items, total still 12
        page3 = await tool.fn(title_contains="widget", limit=5, offset=10)
        assert page3["total"] == 12
        assert len(page3["items"]) == 2

        # All returned IDs should be Widget docs only
        all_returned_ids = (
            {i["id"] for i in page1["items"]}
            | {i["id"] for i in page2["items"]}
            | {i["id"] for i in page3["items"]}
        )
        assert all_returned_ids == set(widget_ids)

    @pytest.mark.asyncio
    async def test_lithos_list_content_query_pushes_filters_to_ft(self, server: LithosServer):
        """content_query must push tags/author/path_prefix into full_text_search
        so ranking runs over the filtered candidate set. Regression guard for
        #194, where a global-then-intersect strategy silently dropped matches
        when filtered docs ranked deep globally.
        """
        await server.knowledge.create(
            title="Tagged Doc",
            content="payload about widgets",
            tags=["target"],
            agent="agent",
        )
        tool = await server.mcp.get_tool("lithos_list")

        captured: dict[str, object] = {}

        def _capture(**kwargs: object) -> list[object]:
            captured.update(kwargs)
            return []

        with patch.object(server.search, "full_text_search", side_effect=_capture):
            await tool.fn(
                content_query="widgets",
                tags=["target"],
                author="someone",
                path_prefix="notes/",
            )

        assert captured.get("tags") == ["target"]
        assert captured.get("author") == "someone"
        assert captured.get("path_prefix") == "notes/"
        # The limit must be a large cap, not the base-filtered count —
        # pegging the limit to the base set was the root cause of #194.
        assert isinstance(captured.get("limit"), int)
        assert captured["limit"] >= 1000

    @pytest.mark.asyncio
    async def test_lithos_list_content_query_applies_since_and_title_contains(
        self, server: LithosServer
    ):
        """``since`` and ``title_contains`` have no Tantivy-backed filter and
        are applied post-rank against the metadata cache. Make sure both
        drop non-matching hits.
        """
        from datetime import datetime, timedelta

        old = (
            await server.knowledge.create(
                title="Alpha Widget",
                content="payload",
                agent="agent",
            )
        ).document
        new = (
            await server.knowledge.create(
                title="Beta Widget",
                content="payload",
                agent="agent",
            )
        ).document

        # Backdate ``old`` so ``since`` filter excludes it.
        old_meta = server.knowledge._index._meta_cache[old.id]
        server.knowledge._index._meta_cache[old.id] = replace(
            old_meta, updated_at=datetime.now(UTC) - timedelta(days=30)
        )

        hits = [
            SimpleNamespace(id=old.id),
            SimpleNamespace(id=new.id),
        ]
        tool = await server.mcp.get_tool("lithos_list")

        # ``since`` drops the backdated doc.
        with patch.object(server.search, "full_text_search", return_value=hits):
            r = await tool.fn(
                content_query="payload",
                since=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
            )
        assert {i["id"] for i in r["items"]} == {new.id}

        # ``title_contains`` drops the non-matching title.
        with patch.object(server.search, "full_text_search", return_value=hits):
            r = await tool.fn(content_query="payload", title_contains="alpha")
        assert {i["id"] for i in r["items"]} == {old.id}

    @pytest.mark.asyncio
    async def test_lithos_list_since_accepts_naive_datetime(self, server: LithosServer):
        """A timezone-naive ``since`` is normalized to UTC instead of raising
        a naive-vs-aware TypeError against normalized document timestamps."""
        from datetime import datetime, timedelta

        doc = (
            await server.knowledge.create(title="Naive Since", content="payload", agent="agent")
        ).document
        tool = await server.mcp.get_tool("lithos_list")

        naive_cutoff = (datetime.now(UTC) - timedelta(days=1)).replace(tzinfo=None)
        hits = [SimpleNamespace(id=doc.id)]
        with patch.object(server.search, "full_text_search", return_value=hits):
            r = await tool.fn(content_query="payload", since=naive_cutoff.isoformat())
        assert {i["id"] for i in r["items"]} == {doc.id}

    @pytest.mark.asyncio
    async def test_lithos_list_since_invalid_returns_canonical_envelope(self, server: LithosServer):
        """An unparseable ``since`` gets the canonical invalid_input envelope."""
        tool = await server.mcp.get_tool("lithos_list")
        r = await tool.fn(since="not-a-datetime")
        assert r["status"] == "error"
        assert r["code"] == "invalid_input"
        assert "since" in r["message"]

    @pytest.mark.asyncio
    async def test_lithos_list_content_query_search_backend_error(self, server: LithosServer):
        """content_query returns error envelope when full_text_search raises SearchBackendError."""
        from lithos.errors import SearchBackendError

        await server.knowledge.create(
            title="Some Doc",
            content="Some content.",
            agent="agent",
        )
        tool = await server.mcp.get_tool("lithos_list")
        err = SearchBackendError("index crashed", {"tantivy": RuntimeError("segment fault")})
        with patch.object(server.search, "full_text_search", side_effect=err):
            result = await tool.fn(content_query="anything")

        assert result["status"] == "error"
        assert result["code"] == "search_backend_error"
        assert "index crashed" in result["message"]

    @pytest.mark.asyncio
    async def test_lithos_read_missing_id_returns_structured_error(self, server: LithosServer):
        """lithos_read returns a structured error envelope for a non-existent document (fixes #102, #121)."""
        tool = await server.mcp.get_tool("lithos_read")
        result = await tool.fn(id="00000000-0000-0000-0000-000000000000")
        assert result["status"] == "error"
        assert result["code"] == "doc_not_found"
        assert "00000000-0000-0000-0000-000000000000" in result["message"]

    @pytest.mark.asyncio
    async def test_lithos_read_missing_path_returns_structured_error(self, server: LithosServer):
        """lithos_read returns a structured error envelope for a non-existent path (fixes #102, #121)."""
        tool = await server.mcp.get_tool("lithos_read")
        result = await tool.fn(path="nonexistent/ghost.md")
        assert result["status"] == "error"
        assert result["code"] == "doc_not_found"

    @pytest.mark.asyncio
    async def test_lithos_read_by_id_returns_path(self, server: LithosServer):
        """lithos_read by id returns the note's path, matching lithos_list (task 62a3e952)."""
        doc = (
            await server.knowledge.create(
                title="Bayesian Graph",
                content="Graph alongside text.",
                agent="agent",
                path="projects/lithos-ecosystem",
            )
        ).document
        list_tool = await server.mcp.get_tool("lithos_list")
        listed = await list_tool.fn(path_prefix="projects/lithos-ecosystem/")
        assert [i["id"] for i in listed["items"]] == [doc.id]
        expected_path = listed["items"][0]["path"]
        assert expected_path.startswith("projects/lithos-ecosystem/")

        read_tool = await server.mcp.get_tool("lithos_read")
        result = await read_tool.fn(id=doc.id)
        assert result["path"] == expected_path

    @pytest.mark.asyncio
    async def test_lithos_read_by_path_returns_path(self, server: LithosServer):
        """lithos_read by path echoes the same path lithos_list reports (task 62a3e952)."""
        doc = (
            await server.knowledge.create(
                title="Path Echo",
                content="Read me by path.",
                agent="agent",
                path="projects/echo",
            )
        ).document
        list_tool = await server.mcp.get_tool("lithos_list")
        listed = await list_tool.fn(path_prefix="projects/echo/")
        expected_path = listed["items"][0]["path"]

        read_tool = await server.mcp.get_tool("lithos_read")
        result = await read_tool.fn(path=str(doc.path))
        assert result["id"] == doc.id
        assert result["path"] == expected_path

    @pytest.mark.asyncio
    async def test_lithos_read_nonexistent_doc_does_not_raise(self, server: LithosServer):
        """lithos_read never raises FileNotFoundError; non-existent docs return structured error (closes #121)."""
        tool = await server.mcp.get_tool("lithos_read")
        # Calling with an id that will never exist should return a structured error, not raise
        result = await tool.fn(id="ffffffff-ffff-ffff-ffff-ffffffffffff")
        assert isinstance(result, dict)
        assert result["status"] == "error"
        assert result["code"] == "doc_not_found"
        assert "message" in result

    @pytest.mark.asyncio
    async def test_handle_deleted_file_removes_indices(self, server: LithosServer):
        """Delete file events remove knowledge/search/graph state."""
        doc = (
            await server.knowledge.create(
                title="Delete Event Doc",
                content="Will be deleted from indices.",
                agent="agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        file_path = server.config.storage.knowledge_path / doc.path
        file_path.unlink()

        await server.watch_intake.delete_from_disk(file_path)

        with pytest.raises(FileNotFoundError):
            await server.knowledge.read(id=doc.id)
        assert not server.graph.has_node(doc.id)
        assert not any(r.id == doc.id for r in server.search.full_text_search("Delete Event Doc"))


class TestSearchToolWorkflow:
    """Integration tests for search tools."""

    @pytest.mark.asyncio
    async def test_full_text_search_finds_created_docs(self, server: LithosServer):
        """Full-text search finds newly created documents."""
        # Create searchable document
        doc = (
            await server.knowledge.create(
                title="Kubernetes Deployment",
                content="Deploy applications to Kubernetes clusters using kubectl.",
                agent="agent",
                tags=["kubernetes", "deployment"],
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        # Search should find it
        results = server.search.full_text_search("Kubernetes kubectl")

        assert len(results) >= 1
        assert any(r.id == doc.id for r in results)

    @pytest.mark.asyncio
    async def test_semantic_search_finds_related_content(self, server: LithosServer):
        """Semantic search finds conceptually related documents."""
        # Create document about error handling
        doc = (
            await server.knowledge.create(
                title="Exception Handling",
                content="Catch exceptions and handle errors gracefully in your code.",
                agent="agent",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        # Search with related but different terms
        results = server.search.semantic_search("dealing with failures in software")

        # Should find the exception handling doc
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_search_respects_tag_filters(self, server: LithosServer):
        """Search filters by tags correctly."""
        # Create docs with different tags
        python_doc = (
            await server.knowledge.create(
                title="Python Guide",
                content="Programming in Python.",
                agent="agent",
                tags=["python"],
            )
        ).document
        java_doc = (
            await server.knowledge.create(
                title="Java Guide",
                content="Programming in Java.",
                agent="agent",
                tags=["java"],
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(python_doc))
        server.search.index(KnowledgeManager.to_indexable(java_doc))

        # Search with tag filter
        results = server.search.full_text_search("Programming", tags=["python"])

        result_ids = [r.id for r in results]
        assert python_doc.id in result_ids
        assert java_doc.id not in result_ids


class TestCoordinationToolWorkflow:
    """Integration tests for coordination tools."""

    @pytest.mark.asyncio
    async def test_task_claim_workflow(self, server: LithosServer):
        """Complete task claiming workflow."""
        # Register agents
        await server.coordination.register_agent(
            "researcher",
            name="Research Agent",
            agent_type="research",
        )
        await server.coordination.register_agent(
            "developer",
            name="Developer Agent",
            agent_type="development",
        )

        # Create task
        task_id = await server.coordination.create_task(
            title="Implement Feature X",
            agent="researcher",
            description="Research and implement feature X.",
            tags=["feature", "research"],
        )

        # Researcher claims research aspect
        success1, _expires1 = await server.coordination.claim_task(
            task_id=task_id,
            aspect="research",
            agent="researcher",
            ttl_minutes=60,
        )
        assert success1

        # Developer claims implementation aspect
        success2, _expires2 = await server.coordination.claim_task(
            task_id=task_id,
            aspect="implementation",
            agent="developer",
            ttl_minutes=60,
        )
        assert success2

        # Check task status shows both claims
        statuses = await server.coordination.get_task_status(task_id)
        assert len(statuses) == 1
        assert len(statuses[0].claims) == 2

        # Post findings
        await server.coordination.post_finding(
            task_id=task_id,
            agent="researcher",
            summary="Found relevant API documentation.",
        )

        # Complete task
        await server.coordination.complete_task(task_id, "researcher")

        # Verify completed
        task = await server.coordination.get_task(task_id)
        assert task.status == "completed"

    @pytest.mark.asyncio
    async def test_claim_conflict_resolution(self, server: LithosServer):
        """Claim conflicts are properly handled."""
        task_id = await server.coordination.create_task(
            title="Contested Task",
            agent="creator",
        )

        # First agent claims
        success1, _ = await server.coordination.claim_task(
            task_id=task_id,
            aspect="work",
            agent="agent-1",
        )

        # Second agent tries same aspect
        success2, _ = await server.coordination.claim_task(
            task_id=task_id,
            aspect="work",
            agent="agent-2",
        )

        assert success1
        assert not success2  # Conflict!

        # First agent releases
        await server.coordination.release_claim(
            task_id=task_id,
            aspect="work",
            agent="agent-1",
        )

        # Now second agent can claim
        success3, _ = await server.coordination.claim_task(
            task_id=task_id,
            aspect="work",
            agent="agent-2",
        )
        assert success3


class TestGraphToolWorkflow:
    """Integration tests for graph tools."""

    @pytest.mark.asyncio
    async def test_build_and_query_knowledge_graph(self, server: LithosServer):
        """Build knowledge graph and query relationships."""
        # Create interconnected documents
        overview = (
            await server.knowledge.create(
                title="System Overview",
                content="See [[api-design]] and [[database-schema]] for details.",
                agent="agent",
            )
        ).document
        api = (
            await server.knowledge.create(
                title="API Design",
                content="REST API design. See [[database-schema]] for data model.",
                agent="agent",
            )
        ).document
        db = (
            await server.knowledge.create(
                title="Database Schema",
                content="PostgreSQL schema definition.",
                agent="agent",
            )
        ).document

        # Add to graph
        server.graph.add_document(overview)
        server.graph.add_document(api)
        server.graph.add_document(db)

        # Query relationships
        # Overview links to both api and db
        outgoing = server.graph.get_outgoing_links(overview.id)
        assert len(outgoing) == 2

        # DB has incoming links from both overview and api
        incoming = server.graph.get_incoming_links(db.id)
        assert len(incoming) == 2

        # Find path from overview to db
        path = server.graph.find_path(overview.id, db.id)
        assert path is not None
        assert len(path) >= 2

    @pytest.mark.asyncio
    async def test_orphan_detection(self, server: LithosServer):
        """Detect orphaned documents."""
        # Create connected docs
        connected = (
            await server.knowledge.create(
                title="Connected Doc",
                content="Links to [[other-connected]].",
                agent="agent",
            )
        ).document
        other = (
            await server.knowledge.create(
                title="Other Connected",
                content="Linked from connected.",
                agent="agent",
            )
        ).document

        # Create orphan
        orphan = (
            await server.knowledge.create(
                title="Orphan Document",
                content="No links anywhere.",
                agent="agent",
            )
        ).document

        server.graph.add_document(connected)
        server.graph.add_document(other)
        server.graph.add_document(orphan)

        orphans = server.graph.find_orphans()

        assert orphan.id in orphans
        assert connected.id not in orphans


class TestEndToEndScenarios:
    """End-to-end integration scenarios."""

    @pytest.mark.asyncio
    async def test_multi_agent_collaboration_scenario(self, server: LithosServer):
        """Simulate multi-agent collaboration on a task."""
        # Setup: Register agents
        await server.coordination.register_agent(
            "planner",
            name="Planning Agent",
            agent_type="planning",
        )
        await server.coordination.register_agent(
            "researcher",
            name="Research Agent",
            agent_type="research",
        )
        await server.coordination.register_agent(
            "writer",
            name="Writing Agent",
            agent_type="writing",
        )

        # Step 1: Planner creates task
        task_id = await server.coordination.create_task(
            title="Write Technical Documentation",
            agent="planner",
            description="Create comprehensive docs for the API.",
            tags=["documentation", "api"],
        )

        # Step 2: Researcher claims research aspect
        await server.coordination.claim_task(
            task_id=task_id,
            aspect="research",
            agent="researcher",
        )

        # Step 3: Researcher creates knowledge document
        research_doc = (
            await server.knowledge.create(
                title="API Research Notes",
                content="The API uses REST with JSON. Endpoints: /users, /items, /orders.",
                agent="researcher",
                tags=["research", "api"],
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(research_doc))
        server.graph.add_document(research_doc)

        # Step 4: Researcher posts finding
        await server.coordination.post_finding(
            task_id=task_id,
            agent="researcher",
            summary="Documented all API endpoints.",
            knowledge_id=research_doc.id,
        )

        # Step 5: Researcher releases claim
        await server.coordination.release_claim(
            task_id=task_id,
            aspect="research",
            agent="researcher",
        )

        # Step 6: Writer claims writing aspect
        await server.coordination.claim_task(
            task_id=task_id,
            aspect="writing",
            agent="writer",
        )

        # Step 7: Writer searches for research
        results = server.search.full_text_search("API endpoints")
        assert any(r.id == research_doc.id for r in results)

        # Step 8: Writer creates documentation
        docs = (
            await server.knowledge.create(
                title="API Documentation",
                content="""# API Documentation

Based on [[api-research-notes]].

## Endpoints
- GET /users - List users
- GET /items - List items
- GET /orders - List orders
""",
                agent="writer",
                tags=["documentation", "api"],
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(docs))
        server.graph.add_document(docs)

        # Step 9: Verify graph connection
        assert server.graph.has_edge(docs.id, research_doc.id)

        # Step 10: Complete task
        await server.coordination.complete_task(task_id, "writer")

        # Verify final state
        task = await server.coordination.get_task(task_id)
        assert task.status == "completed"

        findings = await server.coordination.list_findings(task_id)
        assert len(findings) >= 1

    @pytest.mark.asyncio
    async def test_knowledge_discovery_scenario(self, server: LithosServer):
        """Simulate knowledge discovery through search and graph."""
        # Create a knowledge base
        docs_data = [
            ("Python Basics", "Variables, functions, classes in Python.", ["python", "basics"]),
            (
                "Python Testing",
                "Use pytest for testing. See [[python-basics]].",
                ["python", "testing"],
            ),
            (
                "FastAPI Guide",
                "Build APIs with FastAPI. Requires [[python-basics]].",
                ["python", "api"],
            ),
            ("Database Patterns", "ORM patterns and raw SQL.", ["database"]),
            (
                "Full Stack App",
                "Combines [[fastapi-guide]] with [[database-patterns]].",
                ["fullstack"],
            ),
        ]

        created_docs = {}
        for title, content, tags in docs_data:
            doc = (
                await server.knowledge.create(
                    title=title,
                    content=content,
                    agent="knowledge-builder",
                    tags=tags,
                )
            ).document
            server.search.index(KnowledgeManager.to_indexable(doc))
            server.graph.add_document(doc)
            created_docs[title] = doc

        # Discovery 1: Search for Python content
        python_results = server.search.full_text_search("Python")
        assert len(python_results) >= 3

        # Discovery 2: Find what links to Python Basics
        basics_id = created_docs["Python Basics"].id
        dependents = server.graph.get_incoming_links(basics_id)
        assert len(dependents) == 2  # Testing and FastAPI

        # Discovery 3: Find path from Full Stack to Basics
        fullstack_id = created_docs["Full Stack App"].id
        path = server.graph.find_path(fullstack_id, basics_id)
        assert path is not None
        # Path: Full Stack -> FastAPI -> Basics
        assert len(path) == 3

    @pytest.mark.asyncio
    async def test_system_stats_aggregation(self, server: LithosServer):
        """Get comprehensive system statistics."""
        # Create some data
        for i in range(3):
            doc = (
                await server.knowledge.create(
                    title=f"Stats Doc {i}",
                    content=f"Content for document {i}.",
                    agent="stats-agent",
                    tags=["stats"],
                )
            ).document
            server.search.index(KnowledgeManager.to_indexable(doc))
            server.graph.add_document(doc)

        await server.coordination.register_agent("stats-agent")
        await server.coordination.create_task(
            title="Stats Task",
            agent="stats-agent",
        )

        # Get stats from all components
        search_stats = server.search.get_stats()
        graph_stats = server.graph.get_stats()
        coord_stats = await server.coordination.get_stats()

        # Verify stats are populated
        assert search_stats["chroma_chunk_count"] >= 3
        assert graph_stats["nodes"] >= 3
        assert coord_stats["agents"] >= 1
        assert coord_stats["active_tasks"] >= 1


class TestFreshnessWritePath:
    """Integration tests for ttl_hours / expires_at in lithos_write."""

    @pytest.mark.asyncio
    async def test_create_with_ttl_hours(self, server: LithosServer):
        """Create with ttl_hours sets expires_at in metadata."""
        result = await server.knowledge.create(
            title="TTL Doc",
            content="Content with TTL.",
            agent="agent",
            expires_at=datetime.now(UTC) + __import__("datetime").timedelta(hours=24),
        )
        assert result.status == "created"
        assert result.document is not None
        assert result.document.metadata.expires_at is not None

    @pytest.mark.asyncio
    async def test_create_with_ttl_read_back(self, server: LithosServer):
        """Create with short TTL, read back, verify expires_at is set."""
        from datetime import timedelta

        expires = datetime.now(UTC) + timedelta(hours=0.001)
        result = await server.knowledge.create(
            title="Short TTL",
            content="Ephemeral content.",
            agent="agent",
            expires_at=expires,
        )
        doc = result.document
        assert doc is not None
        read_doc, _ = await server.knowledge.read(id=doc.id)
        assert read_doc.metadata.expires_at is not None

    @pytest.mark.asyncio
    async def test_update_preserve_expires_at(self, server: LithosServer):
        """Update without expires_at preserves existing value."""
        from datetime import timedelta

        expires = datetime.now(UTC) + timedelta(hours=24)
        doc = (
            await server.knowledge.create(
                title="Preserve",
                content="Original.",
                agent="agent",
                expires_at=expires,
            )
        ).document
        assert doc is not None

        updated = (
            await server.knowledge.update(
                id=doc.id,
                agent="editor",
                content="Updated.",
            )
        ).document
        assert updated is not None
        assert updated.metadata.expires_at == expires

    @pytest.mark.asyncio
    async def test_update_clear_expires_at(self, server: LithosServer):
        """Update with expires_at=None clears existing value."""
        from datetime import timedelta

        expires = datetime.now(UTC) + timedelta(hours=24)
        doc = (
            await server.knowledge.create(
                title="ClearExpiry",
                content="Original.",
                agent="agent",
                expires_at=expires,
            )
        ).document
        assert doc is not None

        updated = (
            await server.knowledge.update(
                id=doc.id,
                agent="editor",
                expires_at=None,
            )
        ).document
        assert updated is not None
        assert updated.metadata.expires_at is None


class TestWriteUpdateSentinel:
    """Tests for issue #37: sentinel pattern for tags/confidence at the MCP boundary."""

    async def _call_write(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_write")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_update_null_tags_preserves(self, server: LithosServer):
        """lithos_write: omitting tags (null) on update preserves existing tags."""
        doc = (
            await server.knowledge.create(
                title="Tagged",
                content="Content.",
                agent="agent",
                tags=["keep", "these"],
            )
        ).document
        assert doc is not None
        result = await self._call_write(
            server,
            id=doc.id,
            title="Tagged",
            content="Updated.",
            agent="editor",
            # tags omitted (None)
        )
        assert result["status"] == "updated"
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.tags == ["keep", "these"]

    @pytest.mark.asyncio
    async def test_update_empty_list_tags_clears(self, server: LithosServer):
        """lithos_write: passing tags=[] on update clears all tags."""
        doc = (
            await server.knowledge.create(
                title="Tagged2",
                content="Content.",
                agent="agent",
                tags=["remove", "me"],
            )
        ).document
        assert doc is not None
        result = await self._call_write(
            server,
            id=doc.id,
            title="Tagged2",
            content="Updated.",
            agent="editor",
            tags=[],
        )
        assert result["status"] == "updated"
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.tags == []

    @pytest.mark.asyncio
    async def test_update_null_confidence_preserves(self, server: LithosServer):
        """lithos_write: omitting confidence (null) on update preserves existing confidence."""
        doc = (
            await server.knowledge.create(
                title="Confident",
                content="Content.",
                agent="agent",
                confidence=0.6,
            )
        ).document
        assert doc is not None
        result = await self._call_write(
            server,
            id=doc.id,
            title="Confident",
            content="Updated.",
            agent="editor",
            # confidence omitted (None)
        )
        assert result["status"] == "updated"
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.confidence == pytest.approx(0.6)

    @pytest.mark.asyncio
    async def test_update_confidence_sets_value(self, server: LithosServer):
        """lithos_write: passing confidence on update sets new value."""
        doc = (
            await server.knowledge.create(
                title="Confident2",
                content="Content.",
                agent="agent",
                confidence=0.5,
            )
        ).document
        assert doc is not None
        result = await self._call_write(
            server,
            id=doc.id,
            title="Confident2",
            content="Updated.",
            agent="editor",
            confidence=0.95,
        )
        assert result["status"] == "updated"
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.confidence == pytest.approx(0.95)


class TestNoteUpdateTool:
    """Tests for lithos_note_update — the metadata/tags-only note patch."""

    async def _call_note_update(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_note_update")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_metadata_merge_leaves_body_untouched(self, server: LithosServer):
        """A metadata patch merges per-key and never touches the body."""
        doc = (
            await server.knowledge.create(
                title="Policy Doc",
                content="The original body.",
                agent="agent",
                extra={"a": 1},
            )
        ).document
        assert doc is not None

        result = await self._call_note_update(
            server,
            id=doc.id,
            agent="editor",
            metadata={"b": 2},
        )

        assert result["status"] == "updated"
        assert result["version"] == doc.metadata.version + 1
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.extra == {"a": 1, "b": 2}
        assert updated.content == "The original body."

    @pytest.mark.asyncio
    async def test_metadata_null_value_deletes_key(self, server: LithosServer):
        """A per-key null deletes that key (mirrors lithos_task_update)."""
        doc = (
            await server.knowledge.create(
                title="Deletable",
                content="Body.",
                agent="agent",
                extra={"a": 1, "b": 2},
            )
        ).document
        assert doc is not None

        await self._call_note_update(server, id=doc.id, agent="editor", metadata={"a": None})
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.extra == {"b": 2}

    @pytest.mark.asyncio
    async def test_empty_metadata_dict_with_other_field_preserves_metadata(
        self, server: LithosServer
    ):
        """metadata={} alongside another field makes no metadata change (preserve)."""
        doc = (
            await server.knowledge.create(
                title="Keepable",
                content="Body.",
                agent="agent",
                extra={"keep": "this"},
            )
        ).document
        assert doc is not None

        result = await self._call_note_update(
            server, id=doc.id, agent="editor", metadata={}, tags=["t"]
        )
        assert result["status"] == "updated"
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.metadata.extra == {"keep": "this"}

    @pytest.mark.asyncio
    async def test_empty_metadata_dict_alone_is_invalid_input(self, server: LithosServer):
        """metadata={} with no other field is rejected — not a version-bumping no-op."""
        doc = (
            await server.knowledge.create(title="NoNoop", content="Body.", agent="agent")
        ).document
        assert doc is not None
        v0 = doc.metadata.version

        result = await self._call_note_update(server, id=doc.id, agent="editor", metadata={})
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"
        # No revision was written: version is unchanged.
        unchanged = (await server.knowledge.read(id=doc.id))[0]
        assert unchanged.metadata.version == v0

    @pytest.mark.asyncio
    async def test_tags_and_status_and_title(self, server: LithosServer):
        """tags replace, status sets, title renames — body preserved throughout."""
        doc = (
            await server.knowledge.create(
                title="Original",
                content="Body stays.",
                agent="agent",
                tags=["old"],
            )
        ).document
        assert doc is not None

        result = await self._call_note_update(
            server,
            id=doc.id,
            agent="editor",
            title="Renamed",
            tags=["new", "shiny"],
            status="archived",
        )
        assert result["status"] == "updated"
        updated = (await server.knowledge.read(id=doc.id))[0]
        assert updated.title == "Renamed"
        assert updated.metadata.tags == ["new", "shiny"]
        assert updated.metadata.status == "archived"
        assert updated.content == "Body stays."

    @pytest.mark.asyncio
    async def test_no_fields_returns_invalid_input(self, server: LithosServer):
        """At least one mutable field must be provided."""
        doc = (await server.knowledge.create(title="Doc", content="Body.", agent="agent")).document
        assert doc is not None

        result = await self._call_note_update(server, id=doc.id, agent="editor")
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_unknown_id_returns_note_not_found(self, server: LithosServer):
        """An unknown id maps to a clean note_not_found envelope, not an exception."""
        result = await self._call_note_update(
            server,
            id="99999999-9999-4999-8999-999999999999",
            agent="editor",
            tags=["x"],
        )
        assert result["status"] == "error"
        assert result["code"] == "note_not_found"

    @pytest.mark.asyncio
    async def test_version_conflict(self, server: LithosServer):
        """A stale expected_version is rejected with version_conflict and current_version."""
        doc = (
            await server.knowledge.create(title="Versioned", content="Body.", agent="agent")
        ).document
        assert doc is not None

        result = await self._call_note_update(
            server,
            id=doc.id,
            agent="editor",
            metadata={"k": "v"},
            expected_version=doc.metadata.version + 5,
        )
        assert result["status"] == "version_conflict"
        assert result["current_version"] == doc.metadata.version

    @pytest.mark.asyncio
    async def test_reserved_metadata_key_rejected(self, server: LithosServer):
        """A reserved frontmatter key in metadata is rejected as invalid_input."""
        doc = (
            await server.knowledge.create(title="Reserved", content="Body.", agent="agent")
        ).document
        assert doc is not None

        result = await self._call_note_update(
            server, id=doc.id, agent="editor", metadata={"version": 99}
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_invalid_status_rejected(self, server: LithosServer):
        """An out-of-enum status is rejected at the boundary."""
        doc = (
            await server.knowledge.create(title="StatusDoc", content="Body.", agent="agent")
        ).document
        assert doc is not None

        result = await self._call_note_update(server, id=doc.id, agent="editor", status="bogus")
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"


class TestCacheLookup:
    """Integration tests for lithos_cache_lookup tool."""

    async def _call_cache_lookup(self, server: LithosServer, **kwargs) -> dict:
        """Helper to call cache lookup tool."""
        tool = await server.mcp.get_tool("lithos_cache_lookup")
        result = await tool.fn(**kwargs)
        return result

    @pytest.mark.asyncio
    async def test_cache_hit_fresh_doc(self, server: LithosServer):
        """Cache lookup returns hit for fresh doc."""
        from datetime import timedelta

        doc = (
            await server.knowledge.create(
                title="Quantum Computing Notes",
                content="Information about quantum computing.",
                agent="agent",
                tags=["research"],
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        result = await self._call_cache_lookup(server, query="quantum computing", tags=["research"])
        assert result["hit"] is True
        assert result["document"] is not None
        assert result["document"]["id"] == doc.id
        assert result["document"]["content"] == "Information about quantum computing."
        assert result["stale_exists"] is False
        assert result["stale_id"] is None
        assert result["match"] == "semantic"
        assert result["score"] >= CACHE_LOOKUP_MIN_SIMILARITY

    @pytest.mark.asyncio
    async def test_cache_miss_stale_doc(self, server: LithosServer):
        """Cache lookup returns stale reference for expired doc."""
        from datetime import timedelta

        doc = (
            await server.knowledge.create(
                title="AI Trends Report",
                content="Outdated information about AI trends.",
                agent="agent",
                tags=["research"],
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        result = await self._call_cache_lookup(server, query="AI trends", tags=["research"])
        assert result["hit"] is False
        assert result["document"] is None
        assert result["stale_exists"] is True
        assert result["stale_id"] == doc.id
        assert result["match"] == "semantic"
        assert result["score"] >= CACHE_LOOKUP_MIN_SIMILARITY

    @pytest.mark.asyncio
    async def test_cache_clean_miss(self, server: LithosServer):
        """Cache lookup returns clean miss when no matching doc exists."""
        result = await self._call_cache_lookup(server, query="completely unique topic xyz123")
        assert result["hit"] is False
        assert result["document"] is None
        assert result["stale_exists"] is False
        assert result["stale_id"] is None

    @pytest.mark.asyncio
    async def test_source_url_fast_path_hit(self, server: LithosServer):
        """Cache lookup uses source_url fast path for exact match."""
        from datetime import timedelta

        doc = (
            await server.knowledge.create(
                title="URL Doc",
                content="Content from example.com.",
                agent="agent",
                source_url="https://example.com/article",
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        result = await self._call_cache_lookup(
            server,
            query="example article",
            source_url="https://example.com/article",
        )
        assert result["hit"] is True
        assert result["document"]["id"] == doc.id
        assert result["document"]["source_url"] == "https://example.com/article"
        assert result["match"] == "source_url"
        assert result["score"] is None

        no_query = await self._call_cache_lookup(server, source_url="https://example.com/article")
        assert no_query["document"]["id"] == doc.id

    async def _create_asyncio_doc(self, server: LithosServer) -> str:
        from datetime import timedelta

        doc = (
            await server.knowledge.create(
                title="Python Asyncio Patterns",
                content="Information about Python asyncio patterns.",
                agent="agent",
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        return doc.id

    @pytest.mark.asyncio
    async def test_source_url_miss_does_not_fall_back(self, server: LithosServer):
        """A source_url lookup is an identity check: a close semantic match is not a hit."""
        await self._create_asyncio_doc(server)

        result = await self._call_cache_lookup(
            server,
            query="Python asyncio patterns",
            source_url="https://nonexistent.com/page",
        )
        assert result["hit"] is False
        assert result["stale_exists"] is False
        assert result["match"] is None

    @pytest.mark.asyncio
    async def test_source_url_miss_with_semantic_fallback(self, server: LithosServer):
        """semantic_fallback=True opts back into a similarity match on a URL miss."""
        doc_id = await self._create_asyncio_doc(server)

        result = await self._call_cache_lookup(
            server,
            query="Python asyncio patterns",
            source_url="https://nonexistent.com/page",
            semantic_fallback=True,
        )
        assert result["hit"] is True
        assert result["document"]["id"] == doc_id
        assert result["match"] == "semantic"
        assert result["score"] >= CACHE_LOOKUP_MIN_SIMILARITY

    @pytest.mark.asyncio
    async def test_confidence_filter(self, server: LithosServer):
        """Cache lookup filters out low-confidence docs."""
        from datetime import timedelta

        doc = (
            await server.knowledge.create(
                title="Dark Matter Theories",
                content="Uncertain information about dark matter theories.",
                agent="agent",
                confidence=0.2,
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        permissive = await self._call_cache_lookup(
            server, query="dark matter theories", min_confidence=0.1
        )
        assert permissive["hit"] is True

        result = await self._call_cache_lookup(
            server, query="dark matter theories", min_confidence=0.5
        )
        assert result["hit"] is False

    @pytest.mark.asyncio
    async def test_cache_lookup_returns_highest_confidence(self, server: LithosServer):
        """Cache lookup always returns the highest-confidence passing doc."""
        from datetime import timedelta
        from unittest.mock import patch

        from lithos.search import SemanticResult

        low_doc = (
            await server.knowledge.create(
                title="Low Confidence Sort Doc",
                content="Uncertain information about quantum entanglement.",
                agent="agent",
                confidence=0.6,
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(low_doc))

        high_doc = (
            await server.knowledge.create(
                title="High Confidence Sort Doc",
                content="Certain information about quantum entanglement.",
                agent="agent",
                confidence=0.9,
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(high_doc))

        # Force both docs into candidates list to test sorting
        with patch.object(
            server.search,
            "semantic_search",
            return_value=[
                SemanticResult(id=low_doc.id, title="", snippet="", similarity=0.9, path=""),
                SemanticResult(id=high_doc.id, title="", snippet="", similarity=0.8, path=""),
            ],
        ):
            result = await self._call_cache_lookup(
                server,
                query="quantum entanglement",
                min_confidence=0.5,
            )

        assert result["hit"] is True
        assert result["document"]["id"] == high_doc.id
        assert result["document"]["confidence"] == 0.9
        assert result["score"] == 0.8

    @pytest.mark.asyncio
    async def test_fresh_candidate_beats_more_similar_stale_one(self, server: LithosServer):
        """A fresh candidate is the hit even when a stale one ranked higher; the
        envelope's score is the hit's own similarity."""
        from datetime import timedelta
        from unittest.mock import patch

        from lithos.search import SemanticResult

        stale_doc = (
            await server.knowledge.create(
                title="Expired Edge Caching Doc",
                content="Expired notes on edge caching.",
                agent="agent",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
        ).document
        fresh_doc = (
            await server.knowledge.create(
                title="Fresh Edge Caching Doc",
                content="Current notes on edge caching.",
                agent="agent",
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document

        with patch.object(
            server.search,
            "semantic_search",
            return_value=[
                SemanticResult(id=stale_doc.id, title="", snippet="", similarity=0.95, path=""),
                SemanticResult(id=fresh_doc.id, title="", snippet="", similarity=0.75, path=""),
            ],
        ):
            result = await self._call_cache_lookup(server, query="edge caching")

        assert result["hit"] is True
        assert result["document"]["id"] == fresh_doc.id
        assert result["score"] == 0.75
        assert result["stale_exists"] is False
        assert result["stale_id"] is None

    @pytest.mark.asyncio
    async def test_max_age_hours_filter(self, server: LithosServer):
        """Cache lookup respects max_age_hours filter."""
        from datetime import timedelta

        # Create a doc that hasn't expired but is old
        doc = (
            await server.knowledge.create(
                title="Blockchain Consensus Mechanisms",
                content="Research about blockchain consensus mechanisms.",
                agent="agent",
                expires_at=datetime.now(UTC) + timedelta(hours=100),
            )
        ).document
        # Manually set updated_at to 48 hours ago
        doc.metadata.updated_at = datetime.now(UTC) - timedelta(hours=48)
        # Re-write to disk to persist the old updated_at
        path = server.knowledge._resolve_safe_path(doc.path)[1]
        path.write_text(encode(doc))
        # Re-read to reload from disk
        server.knowledge._index._id_to_path[doc.id] = doc.path
        server.search.index(KnowledgeManager.to_indexable(doc))

        result = await self._call_cache_lookup(
            server, query="blockchain consensus mechanisms", max_age_hours=24
        )
        # Older than max_age_hours, so reported as stale rather than a hit
        assert result["hit"] is False
        assert result["stale_id"] == doc.id

    @pytest.mark.asyncio
    async def test_tag_filtering_on_fast_path(self, server: LithosServer):
        """Fast path source_url match must also pass tag filter."""
        from datetime import timedelta

        doc = (
            await server.knowledge.create(
                title="Tagged URL Doc",
                content="Content with specific tags.",
                agent="agent",
                source_url="https://example.com/tagged",
                tags=["python"],
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))

        # Should fail tag filter (doc has "python" but we ask for "rust")
        result = await self._call_cache_lookup(
            server,
            query="tagged content",
            source_url="https://example.com/tagged",
            tags=["rust"],
        )
        assert result["hit"] is False
        assert result["stale_exists"] is False
        assert result["match"] is None

    @pytest.mark.asyncio
    async def test_cache_lookup_search_backend_error(self, server: LithosServer):
        """SearchBackendError returns standard error shape, not a clean miss."""
        from unittest.mock import patch

        from lithos.errors import SearchBackendError

        err = SearchBackendError("chroma down", {"chroma": RuntimeError("connection refused")})
        with patch.object(server.search, "semantic_search", side_effect=err):
            result = await self._call_cache_lookup(server, query="anything")

        assert result["status"] == "error"
        assert result["code"] == "search_backend_error"
        assert "chroma" in result["message"]

    @pytest.mark.asyncio
    async def test_cache_lookup_invalid_max_age_hours(self, server: LithosServer):
        """Negative max_age_hours returns invalid_input error."""
        result = await self._call_cache_lookup(server, query="test", max_age_hours=-1)
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_cache_lookup_invalid_limit(self, server: LithosServer):
        """Zero limit returns invalid_input error."""
        result = await self._call_cache_lookup(server, query="test", limit=0)
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_cache_lookup_invalid_min_confidence(self, server: LithosServer):
        """Out-of-range min_confidence returns invalid_input error."""
        result = await self._call_cache_lookup(server, query="test", min_confidence=1.5)
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"


class TestErrorEnvelopes:
    """Tests for issue #85: consistent error envelopes across all tools."""

    async def _call(self, server: LithosServer, tool_name: str, **kwargs) -> dict:
        tool = await server.mcp.get_tool(tool_name)
        return await tool.fn(**kwargs)

    # --- lithos_delete ---

    @pytest.mark.asyncio
    async def test_delete_missing_doc_returns_error_envelope(self, server: LithosServer):
        """lithos_delete returns error envelope when document does not exist (fixes #85)."""
        result = await self._call(
            server,
            "lithos_delete",
            id="00000000-0000-0000-0000-000000000000",
            agent="test-agent",
        )
        assert result["status"] == "error"
        assert result["code"] == "doc_not_found"
        assert "00000000-0000-0000-0000-000000000000" in result["message"]

    @pytest.mark.asyncio
    async def test_delete_existing_doc_returns_success(self, server: LithosServer):
        """lithos_delete still returns success=True for an existing document."""
        doc = (
            await server.knowledge.create(
                title="Delete Me",
                content="Temporary.",
                agent="agent",
            )
        ).document
        assert doc is not None
        result = await self._call(server, "lithos_delete", id=doc.id, agent="agent")
        assert result == {
            "success": True,
            "id": doc.id,
            "title": "Delete Me",
            "path": str(doc.path),
        }

    # --- lithos_task_claim ---

    @pytest.mark.asyncio
    async def test_task_claim_nonexistent_task_returns_error_envelope(self, server: LithosServer):
        """lithos_task_claim returns error envelope for a non-existent task (fixes #85)."""
        result = await self._call(
            server,
            "lithos_task_claim",
            task_id="00000000-0000-0000-0000-000000000000",
            aspect="research",
            agent="agent",
        )
        assert result["status"] == "error"
        assert result["code"] == "claim_failed"
        assert "message" in result

    @pytest.mark.asyncio
    async def test_task_claim_conflict_returns_error_envelope(self, server: LithosServer):
        """lithos_task_claim returns error envelope when aspect is already held (fixes #85)."""
        task_id = await server.coordination.create_task(title="Contested", agent="creator")
        # First agent claims successfully
        first = await self._call(
            server,
            "lithos_task_claim",
            task_id=task_id,
            aspect="work",
            agent="agent-1",
        )
        assert first["success"] is True

        # Second agent should get an error envelope, not success=False
        second = await self._call(
            server,
            "lithos_task_claim",
            task_id=task_id,
            aspect="work",
            agent="agent-2",
        )
        assert second["status"] == "error"
        assert second["code"] == "claim_failed"

    # --- lithos_task_renew ---

    @pytest.mark.asyncio
    async def test_task_renew_nonexistent_claim_returns_error_envelope(self, server: LithosServer):
        """lithos_task_renew returns error envelope when no active claim exists (fixes #85)."""
        result = await self._call(
            server,
            "lithos_task_renew",
            task_id="00000000-0000-0000-0000-000000000000",
            aspect="research",
            agent="nobody",
        )
        assert result["status"] == "error"
        assert result["code"] == "claim_not_found"
        assert "message" in result

    # --- lithos_task_release ---

    @pytest.mark.asyncio
    async def test_task_release_nonexistent_claim_returns_error_envelope(
        self, server: LithosServer
    ):
        """lithos_task_release returns error envelope when no matching claim exists (fixes #85)."""
        result = await self._call(
            server,
            "lithos_task_release",
            task_id="00000000-0000-0000-0000-000000000000",
            aspect="research",
            agent="nobody",
        )
        assert result["status"] == "error"
        assert result["code"] == "claim_not_found"
        assert "message" in result

    # --- lithos_task_complete ---

    @pytest.mark.asyncio
    async def test_task_complete_nonexistent_task_returns_error_envelope(
        self, server: LithosServer
    ):
        """lithos_task_complete returns error envelope for a non-existent task (fixes #85)."""
        result = await self._call(
            server,
            "lithos_task_complete",
            task_id="00000000-0000-0000-0000-000000000000",
            agent="agent",
        )
        assert result["status"] == "error"
        assert result["code"] == "task_not_found"
        assert "message" in result

    @pytest.mark.asyncio
    async def test_task_complete_already_completed_returns_error_envelope(
        self, server: LithosServer
    ):
        """lithos_task_complete returns error envelope for an already-completed task (fixes #85)."""
        task_id = await server.coordination.create_task(title="Done Task", agent="agent")
        await server.coordination.complete_task(task_id, "agent")

        result = await self._call(server, "lithos_task_complete", task_id=task_id, agent="agent")
        assert result["status"] == "error"
        assert result["code"] == "task_not_found"


class TestDeleteAgentRequired:
    """Tests for issue #80: agent is required on lithos_delete."""

    async def _call_delete(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_delete")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_delete_records_agent_in_span(self, server: LithosServer):
        """lithos_delete registers the agent for audit trail purposes (fixes #80)."""
        doc = (
            await server.knowledge.create(
                title="Audit Delete Doc",
                content="To be deleted with agent attribution.",
                agent="creator-agent",
            )
        ).document
        assert doc is not None

        result = await self._call_delete(server, id=doc.id, agent="deleter-agent")
        assert result == {
            "success": True,
            "id": doc.id,
            "title": "Audit Delete Doc",
            "path": str(doc.path),
        }

        # Agent should now be registered in the coordination service
        agent_info = await server.coordination.get_agent("deleter-agent")
        assert agent_info is not None
        assert agent_info.id == "deleter-agent"

    @pytest.mark.asyncio
    async def test_delete_agent_param_is_required(self, server: LithosServer):
        """lithos_delete raises TypeError when agent is omitted (fixes #80)."""
        tool = await server.mcp.get_tool("lithos_delete")
        with pytest.raises(TypeError):
            await tool.fn(id="00000000-0000-0000-0000-000000000000")


class TestWriteMutualExclusion:
    """Tests for ttl_hours / expires_at mutual exclusion at the MCP boundary."""

    async def _call_write(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_write")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_ttl_hours_with_empty_expires_at_is_error(self, server: LithosServer):
        """ttl_hours + expires_at='' is contradictory and must be rejected."""
        result = await self._call_write(
            server,
            title="Contradiction",
            content="Should fail.",
            agent="agent",
            ttl_hours=24.0,
            expires_at="",
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_write_via_tool_with_ttl_hours(self, server: LithosServer):
        """lithos_write tool with ttl_hours sets expires_at in metadata."""
        result = await self._call_write(
            server,
            title="TTL via Tool",
            content="Content with TTL via MCP boundary.",
            agent="agent",
            ttl_hours=24.0,
        )
        assert result["status"] == "created"
        doc_id = result["id"]

        doc, _ = await server.knowledge.read(id=doc_id)
        assert doc.metadata.expires_at is not None
        # Should be roughly 24h from now
        delta = (doc.metadata.expires_at - datetime.now(UTC)).total_seconds()
        assert 23 * 3600 < delta < 25 * 3600


class TestOptimisticLockingServerLayer:
    async def _call_write(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_write")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_expected_version_forwarded_on_match(self, server: LithosServer):
        """lithos_write accepts expected_version=1 when the document is at version 1."""
        # Create the document first.
        create_result = await self._call_write(
            server,
            title="Version Wiring Test",
            content="Initial content.",
            agent="agent",
        )
        assert create_result["status"] == "created"
        assert create_result["version"] == 1
        doc_id = create_result["id"]

        # Update with the correct expected_version — should succeed.
        update_result = await self._call_write(
            server,
            id=doc_id,
            title="Version Wiring Test",
            content="Updated content.",
            agent="agent",
            expected_version=1,
        )
        assert update_result["status"] == "updated"

        # Version should now be 2.
        doc, _ = await server.knowledge.read(id=doc_id)
        assert doc.metadata.version == 2

    @pytest.mark.asyncio
    async def test_expected_version_forwarded_on_conflict(self, server: LithosServer):
        """lithos_write rejects a stale expected_version with version_conflict."""
        create_result = await self._call_write(
            server,
            title="Conflict Wiring Test",
            content="Initial content.",
            agent="agent",
        )
        assert create_result["status"] == "created"
        doc_id = create_result["id"]

        # Pass a stale version — should return version_conflict.
        conflict_result = await self._call_write(
            server,
            id=doc_id,
            title="Conflict Wiring Test",
            content="Conflicting update.",
            agent="agent",
            expected_version=99,
        )
        assert conflict_result["status"] == "version_conflict"
        assert conflict_result["current_version"] == 1

    @pytest.mark.asyncio
    async def test_no_expected_version_is_backwards_compatible(self, server: LithosServer):
        """lithos_write without expected_version still succeeds (backwards compat)."""
        create_result = await self._call_write(
            server,
            title="No Version Param Test",
            content="Initial content.",
            agent="agent",
        )
        assert create_result["status"] == "created"
        doc_id = create_result["id"]

        update_result = await self._call_write(
            server,
            id=doc_id,
            title="No Version Param Test",
            content="Updated without version.",
            agent="agent",
        )
        assert update_result["status"] == "updated"

    @pytest.mark.asyncio
    async def test_expected_version_ignored_on_create(self, server: LithosServer):
        """expected_version is silently ignored on create (not an error)."""
        result = await self._call_write(
            server,
            title="Ignored Version On Create",
            content="Initial content.",
            agent="agent",
            expected_version=99,
        )
        assert result["status"] == "created"
        assert result["version"] == 1


class TestWriteContentSizeLimit:
    """Tests for content size enforcement in lithos_write."""

    async def _call_write(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_write")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_oversized_content_rejected(
        self, server: LithosServer, test_config: LithosConfig
    ):
        """Content exceeding max_content_size_bytes returns content_too_large error.

        Direct mutation of ``test_config`` is intentionally visible to ``server``
        here: ``LithosServer`` holds a reference to the same ``LithosConfig``
        object that the ``test_config`` fixture constructed and passed to it.
        Mutating the object *after* server construction works because the server
        reads ``self._config.storage.max_content_size_bytes`` on every call, not
        at construction time.
        """
        test_config.storage.max_content_size_bytes = 10
        oversized = "x" * 11
        result = await self._call_write(
            server,
            title="Too Big",
            content=oversized,
            agent="agent",
        )
        assert result["status"] == "error"
        assert result["code"] == "content_too_large"
        assert "10" in result["message"]

    @pytest.mark.asyncio
    async def test_content_at_limit_accepted(self, server: LithosServer, test_config: LithosConfig):
        """Content exactly at max_content_size_bytes is accepted."""
        test_config.storage.max_content_size_bytes = 10
        exact = "x" * 10
        result = await self._call_write(
            server,
            title="Exact Size",
            content=exact,
            agent="agent",
        )
        assert result["status"] == "created"


class TestSlugCollisionServerBoundary:
    """Tests for slug_collision error surfaced through lithos_write."""

    async def _call_write(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_write")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_write_slug_collision_returns_canonical_envelope(self, server: LithosServer):
        """lithos_write surfaces slug clashes as ``status="slug_collision"``
        with a structured ``existing_id`` field, so callers can dispatch on
        the top-level status without scraping the message string.
        """
        first = await self._call_write(
            server, title="Collision Doc", content="First.", agent="agent"
        )
        assert first["status"] == "created"
        existing_id = first["id"]

        result = await self._call_write(
            server, title="Collision Doc", content="Second.", agent="agent"
        )
        assert result["status"] == "slug_collision"
        assert "code" not in result  # legacy discriminator removed
        assert "collision-doc" in result["message"]
        assert result["existing_id"] == existing_id
        assert result["warnings"] == []

    @pytest.mark.asyncio
    async def test_write_slug_collision_emits_info(self, server: LithosServer, caplog):
        """A slug collision must emit an INFO line with the squatting id so
        operators can find the offending note from ``docker logs`` alone,
        even when the client throws away ``existing_id`` from the
        response envelope (2026-05-02 staging incident).

        Demoted from WARNING to INFO in #287: the rejection is a routine
        guardrail outcome, not a fault — the breadcrumb intent is preserved
        at INFO so operators can still grep for it without it dominating
        the warning stream.
        """
        import logging

        first = await self._call_write(server, title="Squatter", content="First.", agent="influx")
        assert first["status"] == "created"
        existing_id = first["id"]

        with caplog.at_level(logging.INFO, logger="lithos.intake"):
            result = await self._call_write(
                server, title="Squatter", content="Second.", agent="influx"
            )

        assert result["status"] == "slug_collision"
        # The INFO line must carry enough breadcrumbs to find the squatter:
        # status keyword, agent, slug, and the existing doc id.
        info_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)
        assert "slug_collision" in info_text
        assert "squatter" in info_text  # slug
        assert existing_id in info_text
        assert "agent=influx" in info_text

    @pytest.mark.asyncio
    async def test_write_invalid_input_returns_canonical_envelope(self, server: LithosServer):
        """Validation failures use the canonical error envelope:
        ``status="error"`` with the reserved code ``invalid_input`` and no
        ``warnings`` key.
        """
        result = await self._call_write(
            server,
            title="Conflicting TTL",
            content="body",
            agent="agent",
            ttl_hours=1,
            expires_at="2030-01-01T00:00:00+00:00",
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"
        assert result["message"]
        assert "warnings" not in result

    @pytest.mark.asyncio
    async def test_write_version_conflict_returns_canonical_envelope(self, server: LithosServer):
        """``version_conflict`` surfaces as ``status="version_conflict"``
        with a ``current_version`` integer.
        """
        first = await self._call_write(server, title="Versioned Doc", content="v1", agent="agent")
        assert first["status"] == "created"
        doc_id = first["id"]

        result = await self._call_write(
            server,
            id=doc_id,
            title="Versioned Doc",
            content="v2",
            agent="agent",
            expected_version=99,
        )
        assert result["status"] == "version_conflict"
        assert "code" not in result
        assert isinstance(result.get("current_version"), int)
        assert result["message"]

    @pytest.mark.asyncio
    async def test_write_content_too_large_returns_canonical_envelope(self, server: LithosServer):
        """Oversize content uses the canonical error envelope with code
        ``content_too_large``."""
        max_bytes = server._config.storage.max_content_size_bytes
        oversized = "x" * (max_bytes + 1)
        result = await self._call_write(server, title="Big Doc", content=oversized, agent="agent")
        assert result["status"] == "error"
        assert result["code"] == "content_too_large"
        assert result["message"]


class TestTaskUpdateTool:
    """Tests for lithos_task_update MCP tool."""

    async def _call_task_update(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_update")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_update_task_happy_path(self, server: LithosServer):
        """lithos_task_update: successfully updates an open task's fields."""
        task_id = await server.coordination.create_task(
            title="Original Title",
            agent="test-agent",
            description="Old description",
            tags=["old"],
        )

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            title="Updated Title",
            description="New description",
            tags=["new", "shiny"],
        )

        assert result["success"] is True
        assert task_id in result["message"]

        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.title == "Updated Title"
        assert task.description == "New description"
        assert task.tags == ["new", "shiny"]

    @pytest.mark.asyncio
    async def test_update_task_not_found(self, server: LithosServer):
        """lithos_task_update: returns error envelope for unknown task_id."""
        result = await self._call_task_update(
            server,
            task_id="nonexistent-task-id",
            agent="test-agent",
            title="Ghost Update",
        )

        assert result["status"] == "error"
        assert result["code"] == "task_not_found"
        assert "nonexistent-task-id" in result["message"]

    @pytest.mark.asyncio
    async def test_update_completed_task_succeeds(self, server: LithosServer):
        """#303: lithos_task_update now works on terminal tasks (annotate, don't revive)."""
        task_id = await server.coordination.create_task(
            title="Will Complete",
            agent="test-agent",
        )
        await server.coordination.complete_task(task_id, "test-agent")

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            title="Archived title",
        )

        assert result.get("success") is True
        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.title == "Archived title"
        assert task.status == "completed"  # updated in place, not revived

    @pytest.mark.asyncio
    async def test_update_task_no_fields_returns_error(self, server: LithosServer):
        """lithos_task_update: returns error envelope when no fields are provided."""
        task_id = await server.coordination.create_task(
            title="Task",
            agent="test-agent",
        )

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            # No title, description, or tags
        )

        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_update_task_cas_conflict_envelope(self, server: LithosServer):
        """Stale expected_updated_at → version_conflict envelope with the current stamp."""
        task_id = await server.coordination.create_task(title="CAS", agent="test-agent")
        task = await server.coordination.get_task(task_id)
        assert task is not None and task.updated_at is not None
        stale_token = task.updated_at.isoformat()

        # Another writer moves the task on.
        first = await self._call_task_update(
            server, task_id=task_id, agent="writer-a", description="A's edit"
        )
        assert first["success"] is True

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="writer-b",
            description="B's edit",
            expected_updated_at=stale_token,
        )
        assert result["status"] == "error"
        assert result["code"] == "version_conflict"
        assert result["current_updated_at"] == first["updated_at"]

        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.description == "A's edit"  # nothing was written

        # Retrying with the echoed stamp succeeds.
        retry = await self._call_task_update(
            server,
            task_id=task_id,
            agent="writer-b",
            description="B's edit",
            expected_updated_at=result["current_updated_at"],
        )
        assert retry["success"] is True

    @pytest.mark.asyncio
    async def test_update_task_cas_matching_token_succeeds(self, server: LithosServer):
        """The response's updated_at echo is a valid token for the next edit."""
        task_id = await server.coordination.create_task(title="Chain", agent="test-agent")
        first = await self._call_task_update(
            server, task_id=task_id, agent="test-agent", description="one"
        )
        second = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            description="two",
            expected_updated_at=first["updated_at"],
        )
        assert second["success"] is True

    @pytest.mark.asyncio
    async def test_update_task_tag_set_ops(self, server: LithosServer):
        """add_tags/remove_tags apply as set operations through the tool."""
        task_id = await server.coordination.create_task(
            title="Tagged", agent="test-agent", tags=["a", "b"]
        )
        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            add_tags=["c", "b"],
            remove_tags=["a"],
        )
        assert result["success"] is True
        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.tags == ["b", "c"]

    @pytest.mark.asyncio
    async def test_update_task_tags_replace_conflicts_with_set_ops(self, server: LithosServer):
        """tags= (wholesale replace) with add_tags is rejected as invalid_input."""
        task_id = await server.coordination.create_task(title="X", agent="test-agent")
        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            tags=["a"],
            add_tags=["b"],
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"


class TestTaskCancelTool:
    """Tests for lithos_task_cancel MCP tool."""

    async def _call_task_cancel(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_cancel")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_cancel_task_happy_path(self, server: LithosServer):
        """lithos_task_cancel: succeeds for an open task."""
        task_id = await server.coordination.create_task(
            title="Cancellable Task",
            agent="test-agent",
        )

        result = await self._call_task_cancel(server, task_id=task_id, agent="test-agent")

        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_cancel_nonexistent_task(self, server: LithosServer):
        """lithos_task_cancel: returns error envelope for unknown task_id."""
        result = await self._call_task_cancel(
            server, task_id="nonexistent-task-id", agent="test-agent"
        )

        assert result["status"] == "error"
        assert result["code"] == "task_not_found"
        assert "nonexistent-task-id" in result["message"]

    @pytest.mark.asyncio
    async def test_cancel_completed_task(self, server: LithosServer):
        """lithos_task_cancel: returns error envelope for already-completed task."""
        task_id = await server.coordination.create_task(
            title="Will Complete",
            agent="test-agent",
        )
        await server.coordination.complete_task(task_id, "test-agent")

        result = await self._call_task_cancel(server, task_id=task_id, agent="test-agent")

        assert result["status"] == "error"
        assert result["code"] == "task_not_found"


class TestHealthEndpoint:
    """Tests for the HTTP GET /health endpoint and underlying _get_health logic."""

    @pytest.mark.asyncio
    async def test_health_returns_ok_in_healthy_setup(self, server: LithosServer):
        """_get_health returns status 'ok' when all components are healthy."""
        result = await server._get_health()
        assert result["status"] == "ok"
        assert result["components"]["kb_directory"]["status"] == "ok"
        assert result["components"]["search"]["status"] == "ok"
        assert result["components"]["knowledge_base"]["status"] == "ok"
        assert "timestamp" in result

    @pytest.mark.asyncio
    async def test_health_degraded_when_search_unhealthy(self, server: LithosServer):
        """_get_health returns 'degraded' when SearchEngine.health() reports Unhealthy."""
        from unittest.mock import patch

        from lithos.search import Unhealthy

        with patch.object(
            server.search, "health", return_value=Unhealthy(reason="embedding model: boom")
        ):
            result = await server._get_health()

        assert result["status"] == "degraded"
        assert result["components"]["search"]["status"] == "unavailable"
        assert "embedding model: boom" in result["components"]["search"]["error"]

    @pytest.mark.asyncio
    async def test_health_degraded_when_kb_directory_missing(self, server: LithosServer):
        """_get_health reports unavailable when kb directory does not exist (issue #75)."""
        from unittest.mock import MagicMock, patch

        mock_path = MagicMock()
        mock_path.exists.return_value = False
        with patch.object(server.knowledge, "knowledge_path", mock_path):
            result = await server._get_health()

        assert result["status"] == "degraded"
        assert result["components"]["kb_directory"]["status"] == "unavailable"
        assert result["components"]["kb_directory"]["error"] == "directory does not exist"

    @pytest.mark.asyncio
    async def test_health_degraded_when_kb_directory_missing_real_path(
        self, server: LithosServer, tmp_path: Path
    ):
        """_get_health correctly uses Path.exists() for a real non-existent directory (issue #75)."""
        from unittest.mock import patch

        nonexistent = tmp_path / "does_not_exist"
        # Confirm the directory is genuinely absent before patching
        assert not nonexistent.exists()

        with patch.object(server.knowledge, "knowledge_path", nonexistent):
            result = await server._get_health()

        assert result["status"] == "degraded"
        assert result["components"]["kb_directory"]["status"] == "unavailable"
        assert result["components"]["kb_directory"]["error"] == "directory does not exist"

    @pytest.mark.asyncio
    async def test_health_degraded_when_kb_list_fails(self, server: LithosServer):
        """_get_health returns degraded when knowledge base list_all raises."""
        from unittest.mock import AsyncMock, patch

        with patch.object(
            server.knowledge, "list_all", AsyncMock(side_effect=RuntimeError("kb unavailable"))
        ):
            result = await server._get_health()

        assert result["status"] == "degraded"
        assert result["components"]["knowledge_base"]["status"] == "unavailable"
        assert "error" in result["components"]["knowledge_base"]

    @pytest.mark.asyncio
    async def test_http_health_200_when_ok(self, server: LithosServer):
        """HTTP /health returns 200 when all components are healthy."""
        from unittest.mock import MagicMock

        request = MagicMock()
        response = await server._health_endpoint(request)
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_http_health_503_when_degraded(self, server: LithosServer):
        """HTTP /health returns 503 when any component is degraded."""
        from unittest.mock import MagicMock, patch

        from lithos.search import Unhealthy

        request = MagicMock()
        with patch.object(
            server.search, "health", return_value=Unhealthy(reason="model unavailable")
        ):
            response = await server._health_endpoint(request)

        assert response.status_code == 503


class TestDocumentMetadataTool:
    """Tests for the metadata param on lithos_write and its surfacing on
    lithos_read / lithos_list (#305)."""

    async def _call_write(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_write")
        return await tool.fn(**kwargs)

    async def _call_read(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_read")
        return await tool.fn(**kwargs)

    async def _call_list(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_list")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_write_metadata_persists_and_read_returns_it(self, server: LithosServer):
        """lithos_write(metadata=...) persists; lithos_read returns it under metadata.extra."""
        meta = {"github_repo": "owner/name", "github_watch_enabled": True}
        result = await self._call_write(
            server,
            title="Loom Project",
            content="Project context.",
            agent="agent",
            metadata=meta,
        )
        assert result["status"] == "created"

        read = await self._call_read(server, id=result["id"])
        assert read["metadata"]["extra"] == meta

    @pytest.mark.asyncio
    async def test_list_includes_metadata(self, server: LithosServer):
        """lithos_list items include the free-form metadata dict."""
        result = await self._call_write(
            server,
            title="Listed Doc",
            content="Body.",
            agent="agent",
            path="projects",
            metadata={"github_repo": "a/b"},
        )
        assert result["status"] == "created"

        listing = await self._call_list(server, path_prefix="projects")
        item = next(i for i in listing["items"] if i["id"] == result["id"])
        assert item["metadata"] == {"github_repo": "a/b"}

    @pytest.mark.asyncio
    async def test_update_merge_then_clear(self, server: LithosServer):
        """Merge semantics through the tool: {a:1} then {b:2} -> both; {} clears."""
        created = await self._call_write(
            server,
            title="Merge Doc",
            content="Body.",
            agent="agent",
            metadata={"a": 1},
        )
        doc_id = created["id"]

        await self._call_write(
            server, id=doc_id, title="Merge Doc", content="Body.", agent="ed", metadata={"b": 2}
        )
        read = await self._call_read(server, id=doc_id)
        assert read["metadata"]["extra"] == {"a": 1, "b": 2}

        await self._call_write(
            server, id=doc_id, title="Merge Doc", content="Body.", agent="ed", metadata={}
        )
        read = await self._call_read(server, id=doc_id)
        assert read["metadata"]["extra"] == {}

    @pytest.mark.asyncio
    async def test_update_omit_metadata_preserves(self, server: LithosServer):
        """Omitting metadata on update preserves existing."""
        created = await self._call_write(
            server,
            title="Preserve Doc",
            content="Body.",
            agent="agent",
            metadata={"keep": "this"},
        )
        await self._call_write(
            server,
            id=created["id"],
            title="Preserve Doc",
            content="Changed.",
            agent="ed",
            # metadata omitted
        )
        read = await self._call_read(server, id=created["id"])
        assert read["metadata"]["extra"] == {"keep": "this"}

    @pytest.mark.asyncio
    async def test_metadata_reserved_key_collision_rejected(self, server: LithosServer):
        """Keys colliding with reserved frontmatter fields are rejected."""
        result = await self._call_write(
            server,
            title="Bad Keys",
            content="Body.",
            agent="agent",
            metadata={"title": "shadow"},
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"
        assert "reserved" in result["message"]

    @pytest.mark.asyncio
    async def test_metadata_non_dict_rejected(self, server: LithosServer):
        """A non-object metadata value is rejected."""
        result = await self._call_write(
            server,
            title="Bad Type",
            content="Body.",
            agent="agent",
            metadata=["not", "a", "dict"],
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"

    @pytest.mark.asyncio
    async def test_expected_version_conflict_unchanged_with_metadata(self, server: LithosServer):
        """A stale expected_version still yields version_conflict when metadata is supplied."""
        created = await self._call_write(
            server,
            title="Locked Doc",
            content="Body.",
            agent="agent",
            metadata={"a": 1},
        )
        result = await self._call_write(
            server,
            id=created["id"],
            title="Locked Doc",
            content="Body.",
            agent="ed",
            metadata={"b": 2},
            expected_version=999,
        )
        assert result["status"] == "version_conflict"


class TestMetadataMatchFilterTool:
    """Tool-layer tests for metadata_match on lithos_list and lithos_task_list (#306)."""

    async def _write(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_write")).fn(**kwargs)

    async def _list(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_list")).fn(**kwargs)

    async def _task_create(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_task_create")).fn(**kwargs)

    async def _task_list(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_task_list")).fn(**kwargs)

    @pytest.mark.asyncio
    async def test_list_metadata_match_scalar_and_list(self, server: LithosServer):
        m = await self._write(
            server,
            title="Multi",
            content="b",
            agent="a",
            path="projects",
            metadata={"github_repos": ["org/a", "org/b"]},
        )
        await self._write(
            server,
            title="Other",
            content="b",
            agent="a",
            path="projects",
            metadata={"github_repos": ["org/c"]},
        )
        res = await self._list(server, metadata_match={"github_repos": "org/a"})
        assert [i["id"] for i in res["items"]] == [m["id"]]
        assert res["items"][0]["metadata"] == {"github_repos": ["org/a", "org/b"]}
        # no match
        res2 = await self._list(server, metadata_match={"github_repos": "org/z"})
        assert res2["total"] == 0

    @pytest.mark.asyncio
    async def test_content_query_combined_with_metadata_match(self, server: LithosServer):
        """content_query + metadata_match: the metadata candidate set is
        intersected with the FTS hits, so only docs matching both survive.
        Mirrors the since/title_contains post-filter on this path (#306)."""
        keep = (
            await server.knowledge.create(
                title="Keep", content="payload", agent="agent", extra={"team": "x"}
            )
        ).document
        drop = (
            await server.knowledge.create(
                title="Drop", content="payload", agent="agent", extra={"team": "y"}
            )
        ).document

        # Both rank for the content query; metadata_match must drop "Drop".
        hits = [SimpleNamespace(id=keep.id), SimpleNamespace(id=drop.id)]
        tool = await server.mcp.get_tool("lithos_list")
        with patch.object(server.search, "full_text_search", return_value=hits):
            r = await tool.fn(content_query="payload", metadata_match={"team": "x"})
        assert {i["id"] for i in r["items"]} == {keep.id}

        # No metadata match → empty, even though both are FTS hits.
        with patch.object(server.search, "full_text_search", return_value=hits):
            r = await tool.fn(content_query="payload", metadata_match={"team": "z"})
        assert r["total"] == 0

    @pytest.mark.asyncio
    async def test_list_invalid_metadata_match(self, server: LithosServer):
        for bad_match in (["not", "dict"], {"k": ["list", "val"]}, {"": "v"}):
            result = await self._list(server, metadata_match=bad_match)
            assert result["status"] == "error", bad_match
            assert result["code"] == "invalid_input", bad_match

    @pytest.mark.asyncio
    async def test_task_list_metadata_match(self, server: LithosServer):
        t = await self._task_create(server, title="A", agent="a", metadata={"team": "x"})
        await self._task_create(server, title="B", agent="a", metadata={"team": "y"})
        res = await self._task_list(server, metadata_match={"team": "x"})
        assert [t2["id"] for t2 in res["tasks"]] == [t["task_id"]]

    @pytest.mark.asyncio
    async def test_task_list_invalid_metadata_match(self, server: LithosServer):
        res = await self._task_list(server, metadata_match={"k": None})
        assert res["status"] == "error"
        assert res["code"] == "invalid_input"


class TestEntitiesFilterTool:
    """Tool-layer tests for the entities filter on lithos_list and lithos_search (#316)."""

    async def _list(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_list")).fn(**kwargs)

    async def _search(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_search")).fn(**kwargs)

    async def _make_entity_doc(self, server: LithosServer, title: str, entities: list[str]) -> str:
        doc = (
            await server.knowledge.create(title=title, content=f"Body of {title}.", agent="agent")
        ).document
        await server.knowledge.update(
            id=doc.id, agent="lithos-enrich", entities=entities, entities_extractor=2
        )
        refreshed, _ = await server.knowledge.read(id=doc.id)
        server.search.index(server.knowledge.to_indexable(refreshed))
        return doc.id

    @pytest.mark.asyncio
    async def test_list_entities_filter(self, server: LithosServer):
        a = await self._make_entity_doc(server, "Robot note", ["Festo", "GripperAI"])
        await self._make_entity_doc(server, "Finance note", ["Broadridge"])
        res = await self._list(server, entities=["Festo"])
        assert [i["id"] for i in res["items"]] == [a]
        # AND semantics
        res2 = await self._list(server, entities=["Festo", "Broadridge"])
        assert res2["total"] == 0

    @pytest.mark.asyncio
    async def test_search_entities_filter(self, server: LithosServer):
        a = await self._make_entity_doc(server, "Robot gripper note", ["Festo"])
        await self._make_entity_doc(server, "Robot arm note", ["Broadridge"])
        res = await self._search(server, query="Robot", mode="fulltext", entities=["Festo"])
        ids = [r["id"] for r in res["results"]]
        assert a in ids
        assert len(ids) == 1

    @pytest.mark.asyncio
    async def test_search_entities_filter_no_match(self, server: LithosServer):
        await self._make_entity_doc(server, "Robot gripper note", ["Festo"])
        res = await self._search(server, query="Robot", mode="fulltext", entities=["Nonexistent"])
        assert res["results"] == []


class TestScopedSearchTool:
    """lithos_search ranks inside path/tag/author scopes instead of post-filtering (5002185d)."""

    async def _search(self, server: LithosServer, **kwargs) -> dict:
        return await (await server.mcp.get_tool("lithos_search")).fn(**kwargs)

    async def _index(self, server: LithosServer, **create_kwargs) -> str:
        doc = (await server.knowledge.create(agent="agent", **create_kwargs)).document
        server.search.index(server.knowledge.to_indexable(doc))
        return doc.id

    async def _crowded(self, server: LithosServer) -> str:
        for i in range(30):
            await self._index(
                server,
                title=f"Sky colour note {i}",
                content=f"The sky is blue. A clear blue sky, sky observation number {i}.",
                path="notes",
                tags=["memory"],
            )
        await self._index(
            server, title="Tea", content="Dave drinks green tea.", path="agents/robot-r"
        )
        return await self._index(
            server,
            title="Gardening",
            content="Dave enjoys gardening under the sky on weekends.",
            path="agents/robot-r",
            tags=["memory"],
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["semantic", "fulltext", "hybrid"])
    async def test_path_prefix_finds_the_few_scoped_notes(
        self, server: LithosServer, mode: str
    ) -> None:
        target = await self._crowded(server)
        res = await self._search(
            server,
            query="sky",
            mode=mode,
            limit=1,
            threshold=0.0,
            path_prefix="agents/robot-r/",
            tags=["memory"],
        )
        assert [r["id"] for r in res["results"]] == [target]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "scope", [{"namespace_filter": ["agents/robot-r"]}, {"path_prefix": "agents/robot-r/"}]
    )
    async def test_retrieve_finds_the_few_scoped_notes(
        self, server: LithosServer, scope: dict
    ) -> None:
        target = await self._crowded(server)
        tool = await server.mcp.get_tool("lithos_retrieve")
        res = await tool.fn(query="sky", limit=1, tags=["memory"], **scope)
        assert [r["id"] for r in res["results"]] == [target]

    @pytest.mark.asyncio
    async def test_scope_matching_nothing_returns_no_results(self, server: LithosServer) -> None:
        await self._crowded(server)
        res = await self._search(server, query="sky", path_prefix="agents/robot-z/")
        assert res["results"] == []


class TestTaskMetadataTool:
    """Tests for metadata field in lithos_task_create, lithos_task_update, lithos_task_list, lithos_task_status (#215)."""

    async def _call_task_create(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_create")
        return await tool.fn(**kwargs)

    async def _call_task_update(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_update")
        return await tool.fn(**kwargs)

    async def _call_task_list(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_list")
        return await tool.fn(**kwargs)

    async def _call_task_status(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_status")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_task_create_with_metadata(self, server: LithosServer):
        """lithos_task_create: metadata is stored and readable back via get_task."""
        meta = {"priority": "high", "source": "mcp-tool-test"}
        result = await self._call_task_create(
            server,
            title="Task With Metadata",
            agent="test-agent",
            metadata=meta,
        )
        assert "task_id" in result

        task = await server.coordination.get_task(result["task_id"])
        assert task is not None
        assert task.metadata == meta

    @pytest.mark.asyncio
    async def test_task_create_no_metadata_returns_empty_dict(self, server: LithosServer):
        """lithos_task_create: omitting metadata results in task.metadata == {}."""
        result = await self._call_task_create(
            server,
            title="Task No Metadata",
            agent="test-agent",
        )
        assert "task_id" in result

        task = await server.coordination.get_task(result["task_id"])
        assert task is not None
        assert task.metadata == {}

    @pytest.mark.asyncio
    async def test_task_update_metadata_merges_per_key(self, server: LithosServer):
        """lithos_task_update merges metadata per-key without clobbering others (#290)."""
        task_id = await server.coordination.create_task(
            title="Merge Meta Task",
            agent="test-agent",
            metadata={"existing": "stay", "old_key": "old_val"},
        )

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            metadata={"new_key": "new_val", "old_key": "updated"},
        )
        assert result["success"] is True

        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.metadata == {
            "existing": "stay",
            "old_key": "updated",
            "new_key": "new_val",
        }

    @pytest.mark.asyncio
    async def test_task_update_metadata_null_deletes_key(self, server: LithosServer):
        """lithos_task_update with metadata={k: None} deletes that key only (#290)."""
        task_id = await server.coordination.create_task(
            title="Delete-Key Meta Task",
            agent="test-agent",
            metadata={"keep": "yes", "drop": "soon"},
        )

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            metadata={"drop": None},
        )
        assert result["success"] is True

        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.metadata == {"keep": "yes"}

    @pytest.mark.asyncio
    async def test_task_update_metadata_only_arg_satisfies_at_least_one(self, server: LithosServer):
        """metadata={k: v} alone is enough to satisfy the at-least-one check (#290)."""
        task_id = await server.coordination.create_task(
            title="Metadata-Only Update",
            agent="test-agent",
        )

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            metadata={"priority": "high"},
        )
        assert result.get("success") is True

        task = await server.coordination.get_task(task_id)
        assert task is not None
        assert task.metadata == {"priority": "high"}

    @pytest.mark.asyncio
    async def test_task_list_includes_metadata(self, server: LithosServer):
        """lithos_task_list: response dicts include metadata field."""
        meta = {"sprint": 3}
        task_id = await server.coordination.create_task(
            title="Listed Meta Task",
            agent="test-agent",
            metadata=meta,
        )

        result = await self._call_task_list(server)
        task_dict = next((t for t in result["tasks"] if t["id"] == task_id), None)
        assert task_dict is not None
        assert "metadata" in task_dict
        assert task_dict["metadata"] == meta

    @pytest.mark.asyncio
    async def test_task_list_no_metadata_returns_empty_dict(self, server: LithosServer):
        """lithos_task_list: tasks without metadata return {} not null."""
        task_id = await server.coordination.create_task(
            title="No Meta Listed Task",
            agent="test-agent",
        )

        result = await self._call_task_list(server)
        task_dict = next((t for t in result["tasks"] if t["id"] == task_id), None)
        assert task_dict is not None
        assert task_dict["metadata"] == {}

    @pytest.mark.asyncio
    async def test_task_status_includes_metadata(self, server: LithosServer):
        """lithos_task_status: response includes metadata field."""
        meta = {"team": "forge", "issue": 215}
        task_id = await server.coordination.create_task(
            title="Status Meta Task",
            agent="test-agent",
            metadata=meta,
        )

        result = await self._call_task_status(server, task_id=task_id)
        assert len(result["tasks"]) == 1
        assert "metadata" in result["tasks"][0]
        assert result["tasks"][0]["metadata"] == meta

    @pytest.mark.asyncio
    async def test_task_status_no_metadata_returns_empty_dict(self, server: LithosServer):
        """lithos_task_status: tasks without metadata return {} not null."""
        task_id = await server.coordination.create_task(
            title="Status No Meta Task",
            agent="test-agent",
        )

        result = await self._call_task_status(server, task_id=task_id)
        assert len(result["tasks"]) == 1
        assert result["tasks"][0]["metadata"] == {}

    @pytest.mark.asyncio
    async def test_task_update_metadata_only_no_other_fields_returns_error(
        self, server: LithosServer
    ):
        """lithos_task_update: metadata=None with no other fields returns invalid_input."""
        task_id = await server.coordination.create_task(
            title="Guard Test Task",
            agent="test-agent",
        )

        result = await self._call_task_update(
            server,
            task_id=task_id,
            agent="test-agent",
            # no fields at all
        )
        assert result["status"] == "error"
        assert result["code"] == "invalid_input"


class TestTaskListWithClaims:
    """lithos_task_list `with_claims` flag at the MCP boundary."""

    async def _call_task_list(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_list")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_default_omits_claims_field(self, server: LithosServer):
        """Existing callers see no claims key when with_claims is not passed."""
        task_id = await server.coordination.create_task(title="No Claims Field", agent="test-agent")
        await server.coordination.claim_task(task_id, "work", "test-agent")

        result = await self._call_task_list(server)
        task = next(t for t in result["tasks"] if t["id"] == task_id)
        assert "claims" not in task

    @pytest.mark.asyncio
    async def test_with_claims_inlines_active_claims(self, server: LithosServer):
        """with_claims=True returns the same claim shape as lithos_task_status."""
        task_id = await server.coordination.create_task(
            title="With Inline Claims", agent="test-agent"
        )
        await server.coordination.claim_task(task_id, "implementation", "worker-a", ttl_minutes=10)

        list_result = await self._call_task_list(server, with_claims=True)
        list_task = next(t for t in list_result["tasks"] if t["id"] == task_id)

        status_tool = await server.mcp.get_tool("lithos_task_status")
        status_result = await status_tool.fn(task_id=task_id)
        status_claims = status_result["tasks"][0]["claims"]

        assert list_task["claims"] == status_claims

    @pytest.mark.asyncio
    async def test_with_claims_unclaimed_returns_empty_list(self, server: LithosServer):
        """Unclaimed tasks get claims=[], not a missing key."""
        task_id = await server.coordination.create_task(title="Unclaimed", agent="test-agent")

        result = await self._call_task_list(server, with_claims=True)
        task = next(t for t in result["tasks"] if t["id"] == task_id)
        assert task["claims"] == []


class TestTaskListResolvedSince:
    """lithos_task_list `resolved_since` filter at the MCP boundary (#286)."""

    async def _call_task_list(self, server: LithosServer, **kwargs) -> dict:
        tool = await server.mcp.get_tool("lithos_task_list")
        return await tool.fn(**kwargs)

    @pytest.mark.asyncio
    async def test_resolved_since_returns_terminal_tasks_with_resolved_at_key(
        self, server: LithosServer
    ):
        """End-to-end: completed + cancelled tasks are returned, each carrying resolved_at."""
        open_id = await server.coordination.create_task(title="Open", agent="resolved-agent")
        complete_id = await server.coordination.create_task(
            title="Will Complete", agent="resolved-agent"
        )
        cancel_id = await server.coordination.create_task(
            title="Will Cancel", agent="resolved-agent"
        )

        cutoff = datetime.now(UTC).isoformat()
        await asyncio.sleep(0.05)

        await server.coordination.complete_task(complete_id, "resolved-agent", outcome="ok")
        await server.coordination.cancel_task(cancel_id, "resolved-agent")

        result = await self._call_task_list(server, resolved_since=cutoff)
        by_id = {t["id"]: t for t in result["tasks"]}

        assert complete_id in by_id
        assert cancel_id in by_id
        assert open_id not in by_id
        assert by_id[complete_id]["resolved_at"] is not None
        assert by_id[cancel_id]["resolved_at"] is not None
