"""Tests for event emission from the WatchIntake Module (ADR-0007)."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from lithos.events import NOTE_CREATED, NOTE_DELETED, NOTE_RENAMED, NOTE_UPDATED
from lithos.knowledge import KnowledgeManager
from lithos.server import LithosServer
from lithos.watch_intake import WATCHER_AGENT

pytestmark = pytest.mark.integration


class TestFileWatcherEventEmission:
    """Test that WatchIntake emits events for file operations with the
    ``agent="watcher"`` sentinel (ADR-0007)."""

    async def test_file_create_emits_note_created(self, server: LithosServer) -> None:
        """A brand-new .md file appearing on disk triggers note.created with agent=\"watcher\".

        Pins the create-side attribution: an externally-written file that
        is not yet in ``KnowledgeManager._index._id_to_path`` produces
        ``NOTE_CREATED`` (not ``NOTE_UPDATED``), and the event carries the
        watcher sentinel.

        Also pins the canonical payload shape — ``{id, title, path}`` — that
        ``CorpusIntake.write`` emits, so subscribers (e.g. lithos-loom's
        ``LithosNoteStream``) can resolve the note from either producer.
        """
        queue = server.event_bus.subscribe(event_types=[NOTE_CREATED])

        new_file = server.config.storage.knowledge_path / "brand-new-watcher.md"
        new_file.write_text("---\ntitle: Brand New Watcher Doc\nagent: external\n---\nHello.\n")

        await server.watch_intake.upsert_from_disk(new_file)

        expected_id = server.knowledge.get_id_by_path(Path("brand-new-watcher.md"))
        assert expected_id is not None

        event = queue.get_nowait()
        assert event.type == NOTE_CREATED
        assert event.agent == WATCHER_AGENT
        assert event.payload["id"] == expected_id
        assert event.payload["title"] == "Brand New Watcher Doc"
        assert event.payload["path"] == "brand-new-watcher.md"
        assert event.tags == []

    async def test_file_modify_emits_note_updated(self, server: LithosServer) -> None:
        """A file create/modify triggers note.updated event with agent="watcher".

        Pins the canonical ``{id, title, path}`` payload shape so the watcher
        emit cannot drift from ``CorpusIntake.write``'s contract again.
        """
        doc = (
            await server.knowledge.create(
                title="Watcher Event Doc",
                content="Content for watcher event test.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        queue = server.event_bus.subscribe(event_types=[NOTE_UPDATED])

        file_path = server.config.storage.knowledge_path / doc.path
        await server.watch_intake.upsert_from_disk(file_path)

        event = queue.get_nowait()
        assert event.type == NOTE_UPDATED
        assert event.agent == WATCHER_AGENT
        assert event.payload["id"] == doc.id
        assert event.payload["title"] == doc.title
        assert event.payload["path"] == str(doc.path)
        assert event.tags == list(doc.metadata.tags)

    async def test_file_modify_propagates_tags_to_event(self, server: LithosServer) -> None:
        """WatchIntake mirrors CorpusIntake.write by setting event.tags
        from the document's frontmatter, so tag-filtered EventBus
        subscribers receive watcher-originated events.
        """
        doc = (
            await server.knowledge.create(
                title="Tagged Watcher Doc",
                content="Tagged content for the watcher tag-propagation test.",
                agent="test-agent",
                tags=["alpha", "beta"],
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        queue = server.event_bus.subscribe(event_types=[NOTE_UPDATED])

        file_path = server.config.storage.knowledge_path / doc.path
        await server.watch_intake.upsert_from_disk(file_path)

        event = queue.get_nowait()
        assert event.type == NOTE_UPDATED
        assert event.agent == WATCHER_AGENT
        assert set(event.tags) == {"alpha", "beta"}

    async def test_tag_filtered_subscriber_receives_watcher_event(
        self, server: LithosServer
    ) -> None:
        """End-to-end pin for #297's downstream concern: a subscriber with
        ``tags=["alpha"]`` actually receives a watcher-originated
        ``NOTE_UPDATED`` for a doc carrying that tag, not just that
        ``event.tags`` is populated. ``EventBus._matches`` filters on
        ``event.tags`` (events.py:265-269), so this test exercises the full
        delivery path that tag-filtered consumers depend on.
        """
        doc = (
            await server.knowledge.create(
                title="Tag-filtered Watcher Doc",
                content="Body for tag-filter delivery test.",
                agent="test-agent",
                tags=["alpha", "beta"],
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        queue = server.event_bus.subscribe(
            event_types=[NOTE_UPDATED],
            tags=["alpha"],
        )

        file_path = server.config.storage.knowledge_path / doc.path
        await server.watch_intake.upsert_from_disk(file_path)

        event = queue.get_nowait()
        assert event.type == NOTE_UPDATED
        assert event.agent == WATCHER_AGENT
        assert "alpha" in event.tags

    async def test_file_delete_emits_note_deleted(self, server: LithosServer) -> None:
        """A file deletion triggers note.deleted event with agent="watcher"."""
        doc = (
            await server.knowledge.create(
                title="Watcher Delete Doc",
                content="Content to be deleted.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        queue = server.event_bus.subscribe(event_types=[NOTE_DELETED])

        file_path = server.config.storage.knowledge_path / doc.path
        file_path.unlink()

        await server.watch_intake.delete_from_disk(file_path)

        event = queue.get_nowait()
        assert event.type == NOTE_DELETED
        assert event.agent == WATCHER_AGENT
        assert event.payload["path"] == str(doc.path)

    async def test_stale_delete_event_keeps_replaced_file(self, server: LithosServer) -> None:
        """A deleted event for a path that exists again is an update, not a delete.

        git replaces a tracked file with unlink + create, so the watcher sees
        deleted then created. Handling the stale deleted event must not remove
        the new file from disk nor drop the document.
        """
        doc = (
            await server.knowledge.create(
                title="Replaced By Git Doc",
                content="Old content.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        file_path = server.config.storage.knowledge_path / doc.path
        replaced = file_path.read_text().replace("Old content.", "New content.")
        file_path.unlink()
        file_path.write_text(replaced)

        deleted = server.event_bus.subscribe(event_types=[NOTE_DELETED])
        updated = server.event_bus.subscribe(event_types=[NOTE_UPDATED])
        await server.watch_intake.delete_from_disk(file_path)

        assert file_path.exists()
        assert "New content." in file_path.read_text()
        assert server.knowledge.get_id_by_path(doc.path) == doc.id
        assert deleted.empty()
        # The new content was picked up: exactly one note.updated for the doc.
        event = updated.get_nowait()
        assert event.payload["id"] == doc.id
        assert event.agent == WATCHER_AGENT
        assert updated.empty()

    async def test_watcher_delete_passes_unlink_false(self, server: LithosServer) -> None:
        """The watcher path asks KnowledgeManager.delete not to touch the file.

        The stale-event check and the delete call are not atomic: a file can
        reappear between them. ``unlink=False`` is what keeps the watcher from
        removing it, so pin the call site.
        """
        doc = (
            await server.knowledge.create(
                title="Watcher Unlink False Doc",
                content="Removed by another tool.",
                agent="test-agent",
                path="watched",
            )
        ).document
        file_path = server.config.storage.knowledge_path / doc.path
        file_path.unlink()

        with patch.object(server.knowledge, "delete", wraps=server.knowledge.delete) as delete_spy:
            await server.watch_intake.delete_from_disk(file_path)

        delete_spy.assert_awaited_once_with(doc.id, unlink=False)
        assert server.knowledge.get_id_by_path(doc.path) is None

    async def test_note_without_id_stays_one_document(self, server: LithosServer) -> None:
        """A note with no ``id`` in its frontmatter is one document, however often
        the watcher re-reads it.

        The id used to be random per parse, so each modify (and each half of a
        git-style unlink + create) added a document and left the previous id
        behind in search and in the graph.
        """
        rel = Path("no-id-note.md")
        note = server.config.storage.knowledge_path / rel
        note.write_text("---\ntitle: No Id Note\n---\nFirst.\n")
        await server.watch_intake.upsert_from_disk(note)
        first_id = server.knowledge.get_id_by_path(rel)
        assert first_id is not None
        indexed_before = server.search.count_documents()
        nodes_before = server.graph.node_count()

        note.write_text("---\ntitle: No Id Note\n---\nSecond.\n")
        await server.watch_intake.upsert_from_disk(note)

        note.unlink()
        note.write_text("---\ntitle: No Id Note\n---\nThird.\n")
        await server.watch_intake.delete_from_disk(note)
        await server.watch_intake.upsert_from_disk(note)

        assert server.knowledge.get_id_by_path(rel) == first_id
        assert server.search.count_documents() == indexed_before
        assert server.graph.has_node(first_id)
        assert server.graph.node_count() == nodes_before

    async def test_note_without_id_is_in_the_startup_scan(self, server: LithosServer) -> None:
        """The startup scan and the watcher agree on a note with no ``id``.

        The scan used to skip it, so the note was indexed only once something
        touched it, and a rescan dropped it again.
        """
        rel = Path("scan-no-id-note.md")
        note = server.config.storage.knowledge_path / rel
        note.write_text("---\ntitle: Scan No Id\n---\nBody.\n")
        await server.watch_intake.upsert_from_disk(note)
        watched_id = server.knowledge.get_id_by_path(rel)
        assert watched_id is not None

        server.knowledge.rescan()

        assert server.knowledge.get_id_by_path(rel) == watched_id

    async def test_path_taken_by_another_id_drops_previous_document(
        self, server: LithosServer
    ) -> None:
        """When the file at a known path now declares another id, the document
        that used to live there is dropped from the index, Search and the graph."""
        doc = (
            await server.knowledge.create(
                title="Identity Swap Doc",
                content="Same path, new identity.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)
        indexed_before = server.search.count_documents()

        file_path = server.config.storage.knowledge_path / doc.path
        new_id = "11111111-2222-4333-8444-555555555555"
        text = file_path.read_text()
        assert doc.id in text
        file_path.write_text(text.replace(doc.id, new_id))

        await server.watch_intake.upsert_from_disk(file_path)

        assert server.knowledge.get_id_by_path(doc.path) == new_id
        assert not server.knowledge.has_document(doc.id)
        assert server.search.count_documents() == indexed_before
        assert not server.graph.has_node(doc.id)
        assert server.graph.has_node(new_id)

    async def test_duplicate_id_copy_getting_its_own_id_keeps_the_document(
        self, server: LithosServer
    ) -> None:
        """Two files declare the same id; one of them is the document. When the
        other file gets an id of its own, the document stays."""
        doc = (
            await server.knowledge.create(
                title="Id Owner",
                content="The document.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        owner_path = server.config.storage.knowledge_path / doc.path
        # "0-" sorts before the slug, so the scan sees the copy first and the
        # original keeps the id (last one scanned wins).
        copy_path = owner_path.with_name("0-" + owner_path.name)
        copy_path.write_text(owner_path.read_text())
        server.knowledge.rescan()
        copy_rel = copy_path.relative_to(server.config.storage.knowledge_path)
        assert server.knowledge.get_id_by_path(doc.path) == doc.id
        assert server.knowledge.get_id_by_path(copy_rel) == doc.id

        new_id = "22222222-3333-4444-8555-666666666666"
        copy_path.write_text(copy_path.read_text().replace(doc.id, new_id))
        deleted = server.event_bus.subscribe(event_types=[NOTE_DELETED])
        await server.watch_intake.upsert_from_disk(copy_path)
        # The document still exists at the owner's path: nothing was released.
        assert deleted.empty()

        assert server.knowledge.get_id_by_path(copy_rel) == new_id
        assert server.knowledge.has_document(doc.id)
        assert server.knowledge.get_id_by_path(doc.path) == doc.id
        assert server.graph.has_node(doc.id)

    async def test_delete_emits_after_knowledge_delete_completes(
        self, server: LithosServer
    ) -> None:
        """Verification test for ADR-0007: NOTE_DELETED fires AFTER
        KnowledgeManager.delete has cleared the indices.

        Pins the corrected ordering — capture-before-mutate (path→id
        resolved inside the lock), emit-after-mutate (event delivered to
        subscriber while the id is already absent from
        ``get_id_by_path`` and ``_meta_cache``). The previously-claimed
        emit-before-delete invariant is retracted.
        """
        doc = (
            await server.knowledge.create(
                title="Ordering Verification Doc",
                content="Pins ADR-0007 ordering.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        queue = server.event_bus.subscribe(event_types=[NOTE_DELETED])

        file_path = server.config.storage.knowledge_path / doc.path
        file_path.unlink()

        await server.watch_intake.delete_from_disk(file_path)

        # Subscriber consumes the event with a valid payload["id"]…
        event = queue.get_nowait()
        assert event.type == NOTE_DELETED
        assert event.agent == WATCHER_AGENT
        assert event.payload["id"] == doc.id

        # …while KnowledgeManager already reports the id as removed.
        assert server.knowledge.get_id_by_path(doc.path) is None
        assert doc.id not in server.knowledge._index._meta_cache

    async def test_non_markdown_file_emits_no_event(self, server: LithosServer) -> None:
        """Non-markdown files produce no event."""
        queue = server.event_bus.subscribe()

        await server.watch_intake.upsert_from_disk(
            server.config.storage.knowledge_path / "ignored.txt"
        )

        assert queue.empty()

    async def test_outside_root_file_emits_no_event(self, server: LithosServer) -> None:
        """Files outside knowledge root produce no event."""
        queue = server.event_bus.subscribe()

        await server.watch_intake.upsert_from_disk(Path("/tmp/outside.md"))

        assert queue.empty()

    async def test_event_emission_failure_does_not_crash_watcher(
        self, server: LithosServer
    ) -> None:
        """If event emission raises, upsert_from_disk still succeeds."""
        doc = (
            await server.knowledge.create(
                title="Watcher Resilience Doc",
                content="Content for resilience test.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        # Replace event_bus.emit with a mock that raises
        server.event_bus.emit = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        file_path = server.config.storage.knowledge_path / doc.path
        # Should not raise even though emit fails
        await server.watch_intake.upsert_from_disk(file_path)

    async def test_delete_emission_failure_does_not_crash_watcher(
        self, server: LithosServer
    ) -> None:
        """If event emission raises on delete, delete_from_disk still succeeds."""
        doc = (
            await server.knowledge.create(
                title="Watcher Delete Resilience",
                content="Content for delete resilience test.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        file_path = server.config.storage.knowledge_path / doc.path
        file_path.unlink()

        server.event_bus.emit = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        # Should not raise even though emit fails
        await server.watch_intake.delete_from_disk(file_path)

    async def test_file_rename_preserves_doc_id_and_emits_renamed(
        self, server: LithosServer
    ) -> None:
        """An external rename keeps the doc id and emits ``note.renamed`` (#202)."""
        doc = (
            await server.knowledge.create(
                title="Renamable Doc",
                content="Body that survives a rename.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        original_id = doc.id
        knowledge_path = server.config.storage.knowledge_path
        src_path = knowledge_path / doc.path
        dest_rel = doc.path.with_name("renamed-doc.md")
        dest_path = knowledge_path / dest_rel
        src_path.rename(dest_path)

        queue = server.event_bus.subscribe(event_types=[NOTE_RENAMED])
        await server.watch_intake.rename_on_disk(src_path, dest_path)

        # Path mapping is now under the destination, doc id unchanged.
        assert server.knowledge.get_id_by_path(dest_rel) == original_id
        # The old path is no longer in the path → id mapping.
        assert server.knowledge.get_id_by_path(doc.path) is None
        # The renamed event fired with both paths.
        event = queue.get_nowait()
        assert event.type == NOTE_RENAMED
        assert event.agent == WATCHER_AGENT
        assert event.payload["id"] == original_id
        assert event.payload["src_path"] == str(doc.path)
        assert event.payload["dest_path"] == str(dest_rel)

    async def test_file_rename_updates_graph_path(self, server: LithosServer) -> None:
        """Renamed files end up in the graph under the new path lookup (#202)."""
        doc = (
            await server.knowledge.create(
                title="Graph Rename Doc",
                content="Linked from elsewhere via [[graph-rename-doc]] won't matter for path lookup.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        knowledge_path = server.config.storage.knowledge_path
        src_path = knowledge_path / doc.path
        dest_rel = doc.path.with_name("graph-renamed.md")
        dest_path = knowledge_path / dest_rel
        src_path.rename(dest_path)

        await server.watch_intake.rename_on_disk(src_path, dest_path)

        # Old path lookup gone, new path lookup wired to the same node.
        assert server.graph._path_to_node.get(str(doc.path)) is None
        assert server.graph._path_to_node.get(str(dest_rel)) == doc.id

    async def test_renaming_note_without_id_releases_the_id_of_the_old_path(
        self, server: LithosServer
    ) -> None:
        """An id-less note takes a new path-derived id when it is renamed. The
        id of the old path is released from the corpus index, Search and the
        graph, and ``note.renamed`` carries the id the note has now."""
        knowledge_path = server.config.storage.knowledge_path
        src_rel = Path("no-id-before.md")
        dest_rel = Path("no-id-after.md")
        src_path = knowledge_path / src_rel
        dest_path = knowledge_path / dest_rel
        src_path.write_text("---\ntitle: No Id Rename\n---\nBody.\n")
        await server.watch_intake.upsert_from_disk(src_path)
        old_id = server.knowledge.get_id_by_path(src_rel)
        assert old_id is not None
        indexed_before = server.search.count_documents()
        nodes_before = server.graph.node_count()

        src_path.rename(dest_path)
        queue = server.event_bus.subscribe(event_types=[NOTE_RENAMED])
        await server.watch_intake.rename_on_disk(src_path, dest_path)

        new_id = server.knowledge.get_id_by_path(dest_rel)
        assert new_id is not None
        assert new_id != old_id
        assert server.knowledge.get_id_by_path(src_rel) is None
        assert not server.knowledge.has_document(old_id)
        assert server.search.count_documents() == indexed_before
        assert not server.graph.has_node(old_id)
        assert server.graph.has_node(new_id)
        assert server.graph.node_count() == nodes_before
        # Reconcile reads the corpus through scan_corpus, which raises when a
        # known document cannot be read.
        assert [d.id for d in await server.knowledge.scan_corpus()] == [new_id]
        event = queue.get_nowait()
        assert event.payload["id"] == new_id
        assert event.payload["src_path"] == str(src_rel)
        assert event.payload["dest_path"] == str(dest_rel)

    async def test_rename_over_another_document_releases_it_from_the_views(
        self, server: LithosServer
    ) -> None:
        """A file renamed over the path of another document replaces it: the
        overwritten document leaves the corpus index, Search and the graph, and
        ``note.deleted`` fires for it before ``note.renamed`` for the moved one."""
        kept = (
            await server.knowledge.create(
                title="Rename Winner",
                content="This file is moved over the other one.",
                agent="test-agent",
                path="watched",
            )
        ).document
        overwritten = (
            await server.knowledge.create(
                title="Rename Loser",
                content="This file is overwritten by the move.",
                agent="test-agent",
                path="watched",
            )
        ).document
        for doc in (kept, overwritten):
            server.search.index(KnowledgeManager.to_indexable(doc))
            server.graph.add_document(doc)
        indexed_before = server.search.count_documents()

        knowledge_path = server.config.storage.knowledge_path
        src_path = knowledge_path / kept.path
        dest_path = knowledge_path / overwritten.path
        src_path.replace(dest_path)
        queue = server.event_bus.subscribe(event_types=[NOTE_DELETED, NOTE_RENAMED])
        await server.watch_intake.rename_on_disk(src_path, dest_path)

        deleted = queue.get_nowait()
        assert deleted.type == NOTE_DELETED
        assert deleted.agent == WATCHER_AGENT
        assert deleted.payload == {"id": overwritten.id, "path": str(overwritten.path)}
        renamed = queue.get_nowait()
        assert renamed.type == NOTE_RENAMED
        assert renamed.payload["id"] == kept.id
        assert queue.empty()

        assert server.knowledge.get_id_by_path(overwritten.path) == kept.id
        assert not server.knowledge.has_document(overwritten.id)
        assert server.search.count_documents() == indexed_before - 1
        assert not server.graph.has_node(overwritten.id)
        assert server.graph.has_node(kept.id)

    async def test_released_id_emits_note_deleted_when_the_file_changes_identity(
        self, server: LithosServer
    ) -> None:
        """A path whose file now declares another id releases the previous id.
        ``note.deleted`` fires for it, so subscribers keyed by note id (the
        enrich worker's edges and stats) clean up, before the update for the
        id the file carries now."""
        doc = (
            await server.knowledge.create(
                title="Released Id Event Doc",
                content="Same path, new identity.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.search.index(KnowledgeManager.to_indexable(doc))
        server.graph.add_document(doc)

        file_path = server.config.storage.knowledge_path / doc.path
        new_id = "33333333-4444-4555-8666-777777777777"
        file_path.write_text(file_path.read_text().replace(doc.id, new_id))

        queue = server.event_bus.subscribe(event_types=[NOTE_DELETED, NOTE_UPDATED])
        await server.watch_intake.upsert_from_disk(file_path)

        deleted = queue.get_nowait()
        assert deleted.type == NOTE_DELETED
        assert deleted.agent == WATCHER_AGENT
        assert deleted.payload == {"id": doc.id, "path": str(doc.path)}
        updated = queue.get_nowait()
        assert updated.type == NOTE_UPDATED
        assert updated.payload["id"] == new_id
        assert queue.empty()

    async def test_renaming_note_without_id_emits_note_deleted_for_the_old_id(
        self, server: LithosServer
    ) -> None:
        """Renaming an id-less note before its id is persisted releases the id
        derived from the old path: ``note.deleted`` fires for it, with the old
        path, and ``note.renamed`` carries the new id."""
        knowledge_path = server.config.storage.knowledge_path
        src_rel = Path("no-id-event-before.md")
        dest_rel = Path("no-id-event-after.md")
        src_path = knowledge_path / src_rel
        dest_path = knowledge_path / dest_rel
        src_path.write_text("---\ntitle: No Id Rename Event\n---\nBody.\n")
        await server.watch_intake.upsert_from_disk(src_path)
        old_id = server.knowledge.get_id_by_path(src_rel)
        assert old_id is not None

        src_path.rename(dest_path)
        queue = server.event_bus.subscribe(event_types=[NOTE_DELETED, NOTE_RENAMED])
        await server.watch_intake.rename_on_disk(src_path, dest_path)

        new_id = server.knowledge.get_id_by_path(dest_rel)
        deleted = queue.get_nowait()
        assert deleted.type == NOTE_DELETED
        assert deleted.payload == {"id": old_id, "path": str(src_rel)}
        renamed = queue.get_nowait()
        assert renamed.type == NOTE_RENAMED
        assert renamed.payload["id"] == new_id
        assert queue.empty()

    async def test_rename_of_a_note_with_an_id_emits_no_note_deleted(
        self, server: LithosServer
    ) -> None:
        """A note that declares its id keeps it across a rename: nothing is
        released and no ``note.deleted`` fires."""
        doc = (
            await server.knowledge.create(
                title="Kept Id Rename",
                content="Declares its id.",
                agent="test-agent",
                path="watched",
            )
        ).document
        knowledge_path = server.config.storage.knowledge_path
        src_path = knowledge_path / doc.path
        dest_path = src_path.with_name("kept-id-renamed.md")
        src_path.rename(dest_path)

        queue = server.event_bus.subscribe(event_types=[NOTE_DELETED])
        await server.watch_intake.rename_on_disk(src_path, dest_path)

        assert server.knowledge.has_document(doc.id)
        assert queue.empty()

    async def test_file_change_update_rebuilds_graph_edges(self, server: LithosServer) -> None:
        """upsert_from_disk rebuilds graph edges when a file is modified."""
        target_alpha = (
            await server.knowledge.create(
                title="Target Alpha",
                content="Alpha target document.",
                agent="test-agent",
                path="watched",
            )
        ).document
        target_beta = (
            await server.knowledge.create(
                title="Target Beta",
                content="Beta target document.",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.graph.add_document(target_alpha)
        server.graph.add_document(target_beta)

        source = (
            await server.knowledge.create(
                title="Source Doc",
                content="Links to [[target-alpha]].",
                agent="test-agent",
                path="watched",
            )
        ).document
        server.graph.add_document(source)

        assert server.graph.has_edge(source.id, target_alpha.id)

        # Update the file on disk to link to target-beta instead, but skip graph.add_document
        # to simulate a file-watcher-only update path
        await server.knowledge.update(
            id=source.id,
            agent="test-agent",
            content="Now links to [[target-beta]].",
        )

        file_path = server.config.storage.knowledge_path / source.path
        await server.watch_intake.upsert_from_disk(file_path)

        assert not server.graph.has_edge(source.id, target_alpha.id)
        assert server.graph.has_edge(source.id, target_beta.id)
