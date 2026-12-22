"""Tests for search module - Tantivy and ChromaDB search."""

import concurrent.futures
import json
import logging
import random
import string
import threading
from datetime import UTC
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lithos.config import LithosConfig
from lithos.errors import IndexingError, SearchBackendError
from lithos.knowledge import KnowledgeManager
from lithos.search import (
    ChromaIndex,
    IndexableDocument,
    SearchEngine,
    TantivyIndex,
    chunk_text,
    reciprocal_rank_fusion,
)


class TestTextChunking:
    """Tests for text chunking algorithm."""

    def test_short_text_single_chunk(self):
        """Short text returns single chunk."""
        text = "This is a short paragraph."
        chunks = chunk_text(text, chunk_size=500)

        assert len(chunks) == 1
        assert chunks[0] == text

    def test_paragraph_boundary_chunking(self):
        """Chunks split at paragraph boundaries."""
        text = """First paragraph with some content.

Second paragraph with more content.

Third paragraph to complete the text."""

        chunks = chunk_text(text, chunk_size=50, chunk_max=100)

        # Should split into multiple chunks at paragraph boundaries
        assert len(chunks) >= 2
        # Each chunk should be a complete paragraph or set of paragraphs
        for chunk in chunks:
            assert not chunk.startswith("\n")
            assert not chunk.endswith("\n\n")

    def test_long_paragraph_sentence_split(self):
        """Very long paragraphs split at sentence boundaries."""
        long_para = "This is sentence one. " * 50  # ~1100 chars
        chunks = chunk_text(long_para, chunk_size=200, chunk_max=400)

        assert len(chunks) > 1
        # Each chunk should end with sentence boundary or be last chunk
        for chunk in chunks[:-1]:
            assert chunk.rstrip().endswith(".") or len(chunk) <= 400

    def test_empty_text(self):
        """Empty text returns empty list."""
        chunks = chunk_text("")
        assert chunks == []

    def test_whitespace_only(self):
        """Whitespace-only text returns empty list."""
        chunks = chunk_text("\n\n   ")
        assert chunks == []

    def test_chunk_size_respected(self):
        """Chunks don't exceed max size (approximately)."""
        text = "Word " * 500  # ~2500 chars
        chunks = chunk_text(text, chunk_size=200, chunk_max=300)

        for chunk in chunks:
            # Allow some overflow for sentence completion
            assert len(chunk) <= 400


class TestTantivyIndex:
    """Tests for Tantivy full-text search."""

    def _indexable_doc(self, doc_id: str, content: str | None = None) -> IndexableDocument:
        return IndexableDocument(
            id=doc_id,
            title=f"Doc {doc_id}",
            content=content or f"Unique concurrent content for {doc_id}.",
            path=f"{doc_id}.md",
            author="agent",
            tags=(),
            source_url="",
            updated_at="",
            expires_at="",
        )

    @staticmethod
    def _segment_count(index: TantivyIndex) -> int:
        return len(json.loads((index.index_path / "meta.json").read_text())["segments"])

    def test_single_document_writes_do_not_pile_up_segments(self, tmp_path: Path):
        """Each write lets its merges finish, so segments stay bounded.

        Dropping the writer right after ``commit()`` abandoned the scheduled
        merges: one segment per write, forever.
        """
        index = TantivyIndex(tmp_path / "tantivy")
        index.open_or_create()
        writes = 60

        for i in range(writes):
            index.add_document(self._indexable_doc(f"doc-{i}"))

        assert index.count_docs() == writes
        assert self._segment_count(index) < 20

    @pytest.mark.asyncio
    async def test_index_and_search(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Index document and find it via search."""
        doc = (
            await knowledge_manager.create(
                title="Python Tutorial",
                content="Learn Python programming with examples and exercises.",
                agent="agent",
                tags=["python", "tutorial"],
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("Python programming")

        assert len(results) >= 1
        assert any(r.id == doc.id for r in results)

    @pytest.mark.asyncio
    async def test_search_by_title(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Search matches document titles."""
        doc = (
            await knowledge_manager.create(
                title="Kubernetes Deployment Guide",
                content="Steps to deploy applications.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("Kubernetes")

        assert len(results) >= 1
        assert results[0].title == "Kubernetes Deployment Guide"

    @pytest.mark.asyncio
    async def test_search_by_content(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Search matches document content."""
        doc = (
            await knowledge_manager.create(
                title="Generic Title",
                content="This document discusses microservices architecture patterns.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("microservices architecture")

        assert len(results) >= 1
        assert any(r.id == doc.id for r in results)

    @pytest.mark.asyncio
    async def test_search_with_tag_filter(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Filter search results by tags."""
        doc1 = (
            await knowledge_manager.create(
                title="Python Web Framework",
                content="Building web apps with Python.",
                agent="agent",
                tags=["python", "web"],
            )
        ).document
        doc2 = (
            await knowledge_manager.create(
                title="Python Data Science",
                content="Data analysis with Python.",
                agent="agent",
                tags=["python", "data"],
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc1))
        search_engine.index(KnowledgeManager.to_indexable(doc2))

        # Search with tag filter
        results = search_engine.full_text_search("Python", tags=["web"])

        assert len(results) == 1
        assert results[0].id == doc1.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("title", "query"),
        [
            (
                "When LLMs Stop Following Steps: A Diagnostic Study",
                "When LLMs Stop Following Steps: A Diagnostic Study",
            ),
            ("Why Agents Don't 'Just Work'", "Why Agents Don't 'Just Work'"),
            ("Observability (for) Retrieval", "Observability (for) Retrieval"),
            ('He Said "Quote This"', 'He Said "Quote This"'),
            (r"Windows \ Paths for Agents", r"Windows \ Paths for Agents"),
            # Prod log, 2026-12: Influx retrieves joining a title and summary.
            (
                "Secure your repository in two minutes with gh secure",
                '"Secure your repository in two minutes with gh secure" | "Introduces '
                "`gh secure`, a free GitHub CLI extension for enabling core security "
                'settings on a public repository."',
            ),
            ("Rendering <html> Templates", "Rendering <html> Templates"),
            ("Ranges: x >= 5 and a <= b", "Ranges: x >= 5 and a <= b"),
            ("Why NOT Use Agents", "Why NOT Use Agents"),
            ("Tea AND Coffee OR Water IN Moderation", "Tea AND Coffee OR Water IN Moderation"),
            ("Non\u00a0breaking Space", "Non\u00a0breaking Space"),
        ],
    )
    async def test_full_text_search_literal_mode_handles_natural_language_punctuation(
        self,
        knowledge_manager: KnowledgeManager,
        search_engine: SearchEngine,
        caplog: pytest.LogCaptureFixture,
        title: str,
        query: str,
    ):
        """Regression for #240: literal-mode full-text search must not parse-fail."""
        doc = (
            await knowledge_manager.create(
                title=title,
                content=f"{title}\n\nSupporting discussion of the paper title.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        with caplog.at_level(logging.WARNING, logger="lithos.search"):
            results = search_engine.full_text_search(query, query_mode="literal")

        assert any(r.id == doc.id for r in results)
        assert not any(
            "Tantivy query parse/search failed" in record.getMessage() for record in caplog.records
        )

    @pytest.mark.parametrize(
        ("content", "query"),
        [
            # As operators: AND required "coffee", NOT excluded it, IN failed.
            ("Notes on the tea ceremony.", "tea AND coffee"),
            ("Notes on tea and coffee.", "tea NOT coffee"),
            ("Notes on the tea ceremony.", "tea IN coffee"),
            ("Notes on the tea ceremony.", "tea OR coffee"),
        ],
    )
    async def test_literal_mode_reads_operator_words_as_words(
        self,
        knowledge_manager: KnowledgeManager,
        search_engine: SearchEngine,
        content: str,
        query: str,
    ):
        """An uppercase operator word in prose is a word: no clause becomes
        required or excluded."""
        doc = (
            await knowledge_manager.create(title="Beverages", content=content, agent="agent")
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search(query, query_mode="literal")

        assert [r.id for r in results] == [doc.id]

    async def test_literal_mode_parses_any_prose(
        self, search_engine: SearchEngine, caplog: pytest.LogCaptureFixture
    ):
        """Literal mode never fails to parse: random prose mixing reserved
        characters, operator words, non-ASCII text and Unicode whitespace."""
        rng = random.Random(20261220)
        alphabet = (
            string.printable
            + "éüßçñ中文日本語🙂_²½—\u2013…«»“”\u2018\u2019\u0301"
            + "\u00a0\u2009\u200b\u3000\ufeff\u2028\u0085"
        )
        words = ["AND", "OR", "NOT", "IN", "TO", "and", "x"]
        with caplog.at_level(logging.WARNING, logger="lithos.search"):
            for _ in range(2000):
                parts = [
                    rng.choice(words)
                    if rng.random() < 0.25
                    else "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 6)))
                    for _ in range(rng.randint(1, 7))
                ]
                query = rng.choice([" ", "", "\t"]).join(parts)
                search_engine.full_text_search(query, query_mode="literal")
        failures = [
            r.getMessage() for r in caplog.records if "parse/search failed" in r.getMessage()
        ]
        assert failures == []

    @pytest.mark.parametrize(
        "query",
        [
            "",
            "   ",
            ". .",
            "- -",
            "\u2018 ;\u2018\u2019",
            "_ _",
            # The analyzer drops tokens over its length limit, leaving no term.
            "a" * 41 + " " + "b" * 41,
            "人工智能技术在现代社会中的应用 机器学习模型的训练与性能优化",
        ],
    )
    async def test_literal_mode_without_a_term_matches_nothing(
        self, search_engine: SearchEngine, caplog: pytest.LogCaptureFixture, query: str
    ):
        """Input with nothing to search for, no letter or digit or only tokens
        the analyzer drops: no hits, and no parse failure logged."""
        with caplog.at_level(logging.WARNING, logger="lithos.search"):
            assert search_engine.full_text_search(query, query_mode="literal") == []
        assert not caplog.records

    @pytest.mark.asyncio
    async def test_full_text_search_author_filter_treats_author_as_literal(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Author filters must not depend on Tantivy query syntax parsing."""
        target = (
            await knowledge_manager.create(
                title="Knowledge graph note",
                content="Building a knowledge graph from linked notes.",
                agent="team:alpha",
            )
        ).document
        other = (
            await knowledge_manager.create(
                title="Knowledge graph note two",
                content="Building a knowledge graph from linked notes.",
                agent="team:beta",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(target))
        search_engine.index(KnowledgeManager.to_indexable(other))

        results = search_engine.full_text_search(
            "knowledge graph",
            author="team:alpha",
            query_mode="literal",
        )
        result_ids = {r.id for r in results}

        assert target.id in result_ids
        assert other.id not in result_ids

    @pytest.mark.asyncio
    async def test_search_with_tag_containing_colon(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Regression for #191: tags with colons (e.g. ``project:foo``) must
        filter correctly instead of silently returning no results."""
        target = (
            await knowledge_manager.create(
                title="Knowledge graph construction",
                content="Notes on building a knowledge graph from wiki-links.",
                agent="agent",
                tags=["project:lithos-core", "priority:high"],
            )
        ).document
        other = (
            await knowledge_manager.create(
                title="Unrelated document",
                content="Notes on building a knowledge graph from wiki-links.",
                agent="agent",
                tags=["project:other-project"],
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(target))
        search_engine.index(KnowledgeManager.to_indexable(other))

        results = search_engine.full_text_search("knowledge graph", tags=["project:lithos-core"])
        result_ids = {r.id for r in results}

        assert target.id in result_ids
        assert other.id not in result_ids

    @pytest.mark.asyncio
    async def test_search_tag_filter_requires_all_tags(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Multiple tag filters behave as AND, including tags with colons."""
        match = (
            await knowledge_manager.create(
                title="Both tags match",
                content="Content describing a topic of interest.",
                agent="agent",
                tags=["project:lithos-core", "priority:high"],
            )
        ).document
        missing_priority = (
            await knowledge_manager.create(
                title="Only project tag",
                content="Content describing a topic of interest.",
                agent="agent",
                tags=["project:lithos-core"],
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(match))
        search_engine.index(KnowledgeManager.to_indexable(missing_priority))

        results = search_engine.full_text_search(
            "topic of interest",
            tags=["project:lithos-core", "priority:high"],
        )
        result_ids = {r.id for r in results}

        assert match.id in result_ids
        assert missing_priority.id not in result_ids

    @pytest.mark.asyncio
    async def test_search_no_results(self, search_engine: SearchEngine):
        """Search with no matches returns empty list."""
        results = search_engine.full_text_search("xyznonexistentterm123")
        assert results == []

    @pytest.mark.asyncio
    async def test_search_result_has_snippet(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Search results include relevant snippets."""
        doc = (
            await knowledge_manager.create(
                title="API Documentation",
                content="The REST API supports GET, POST, PUT, and DELETE methods for resource manipulation.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("REST API")

        assert len(results) >= 1
        assert "REST" in results[0].snippet or "API" in results[0].snippet

    @pytest.mark.asyncio
    async def test_document_update_in_index(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Updated document is re-indexed correctly."""
        doc = (
            await knowledge_manager.create(
                title="Original Title",
                content="Original content about databases.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        # Update document
        updated = (
            await knowledge_manager.update(
                id=doc.id,
                agent="agent",
                content="Updated content about caching strategies.",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(updated))

        # Old content should not match
        old_results = search_engine.full_text_search("databases")
        assert not any(r.id == doc.id for r in old_results)

        # New content should match
        new_results = search_engine.full_text_search("caching strategies")
        assert any(r.id == doc.id for r in new_results)

    @pytest.mark.asyncio
    async def test_document_removal_from_index(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Removed document no longer appears in search."""
        doc = (
            await knowledge_manager.create(
                title="Temporary Doc",
                content="This will be removed from the index.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        # Verify it's searchable
        results = search_engine.full_text_search("Temporary")
        assert any(r.id == doc.id for r in results)

        # Remove from index
        search_engine.remove(doc.id)

        # Should no longer appear
        results = search_engine.full_text_search("Temporary")
        assert not any(r.id == doc.id for r in results)

    def test_concurrent_ft_writes_are_serialized(self, tmp_path):
        """Concurrent writes through one TantivyIndex do not lose documents."""
        idx = TantivyIndex(tmp_path / "tantivy")
        idx.open_or_create()

        docs = [self._indexable_doc(f"doc-{i}") for i in range(12)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(idx.add_document, doc) for doc in docs]
            for future in futures:
                future.result(timeout=5)

        assert idx.get_indexed_doc_ids() == {doc.id for doc in docs}

    def test_ft_write_retries_external_lock_busy(self, tmp_path, monkeypatch):
        """A transient external writer lock is retried instead of dropping the write."""
        idx = TantivyIndex(tmp_path / "tantivy")
        idx.open_or_create()
        monkeypatch.setattr(idx, "WRITER_RETRY_ATTEMPTS", 20)
        monkeypatch.setattr(idx, "WRITER_RETRY_BASE_SECONDS", 0.01)
        monkeypatch.setattr(idx, "WRITER_RETRY_MAX_SECONDS", 0.02)

        external_writer = idx.index.writer(heap_size=15_000_000)
        doc = self._indexable_doc("eventual-doc", "eventual lock retry content")

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(idx.add_document, doc)
            threading.Event().wait(0.03)
            external_writer.commit()
            del external_writer
            future.result(timeout=5)

        assert idx.get_indexed_doc_ids() == {doc.id}


class TestChromaIndex:
    """Tests for ChromaDB semantic search."""

    @pytest.mark.asyncio
    async def test_semantic_search_similar_meaning(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Semantic search finds documents with similar meaning."""
        doc = (
            await knowledge_manager.create(
                title="Error Handling Best Practices",
                content="Always catch exceptions and provide meaningful error messages to users.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        # Search with semantically similar but different words
        results = search_engine.semantic_search("how to handle failures gracefully")

        assert len(results) >= 1
        # Should find the error handling doc even though "failures" != "exceptions"

    @pytest.mark.asyncio
    async def test_semantic_search_threshold(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Semantic search respects similarity threshold."""
        doc = (
            await knowledge_manager.create(
                title="Machine Learning Basics",
                content="Neural networks learn patterns from training data.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        # High threshold should filter out weak matches
        results = search_engine.semantic_search(
            "cooking recipes for dinner",  # Unrelated query
            threshold=0.8,
        )

        # Should not match unrelated content with high threshold
        assert not any(r.id == doc.id for r in results) or results[0].similarity < 0.8

    @pytest.mark.asyncio
    async def test_semantic_search_deduplication(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Semantic search deduplicates results by document."""
        # Create document with content that will create multiple chunks
        long_content = "\n\n".join(
            [
                "Paragraph about Python programming and best practices.",
                "Another section discussing Python code quality.",
                "More content related to Python development workflows.",
                "Final thoughts on Python ecosystem and tools.",
            ]
        )

        doc = (
            await knowledge_manager.create(
                title="Python Development",
                content=long_content,
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.semantic_search("Python programming", limit=10)

        # Should only return the document once, not once per chunk
        doc_ids = [r.id for r in results]
        assert doc_ids.count(doc.id) <= 1

    @pytest.mark.asyncio
    async def test_semantic_search_returns_similarity_score(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Semantic search results include similarity scores."""
        doc = (
            await knowledge_manager.create(
                title="Database Optimization",
                content="Index your database tables for faster queries.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.semantic_search("database performance tuning")

        assert len(results) >= 1
        assert 0 <= results[0].similarity <= 1


class TestSearchEngineIntegration:
    """Integration tests for combined search functionality."""

    @pytest.mark.asyncio
    async def test_index_multiple_documents(
        self,
        knowledge_manager: KnowledgeManager,
        search_engine: SearchEngine,
        sample_documents: list,
    ):
        """Index and search across multiple documents."""
        created_docs = []
        for doc_data in sample_documents:
            doc = (
                await knowledge_manager.create(
                    title=doc_data["title"],
                    content=doc_data["content"],
                    agent="test-agent",
                    tags=doc_data["tags"],
                )
            ).document
            search_engine.index(KnowledgeManager.to_indexable(doc))
            created_docs.append(doc)

        # Full-text search
        ft_results = search_engine.full_text_search("Python")
        assert len(ft_results) >= 2  # Should find Python-related docs

        # Semantic search
        sem_results = search_engine.semantic_search("how to write good code")
        assert len(sem_results) >= 1

    @pytest.mark.asyncio
    async def test_search_ranking(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """More relevant documents rank higher."""
        # Create docs with varying relevance to "Python testing"
        highly_relevant = (
            await knowledge_manager.create(
                title="Python Testing with Pytest",
                content="Comprehensive guide to testing Python applications using pytest framework.",
                agent="agent",
            )
        ).document
        somewhat_relevant = (
            await knowledge_manager.create(
                title="Python Basics",
                content="Introduction to Python programming. Testing is mentioned briefly.",
                agent="agent",
            )
        ).document
        not_relevant = (
            await knowledge_manager.create(
                title="JavaScript Guide",
                content="Learn JavaScript for web development.",
                agent="agent",
            )
        ).document

        search_engine.index(KnowledgeManager.to_indexable(highly_relevant))
        search_engine.index(KnowledgeManager.to_indexable(somewhat_relevant))
        search_engine.index(KnowledgeManager.to_indexable(not_relevant))

        results = search_engine.full_text_search("Python testing pytest")

        # Highly relevant should rank first
        assert len(results) >= 1
        assert results[0].id == highly_relevant.id

    @pytest.mark.asyncio
    async def test_clear_all_indices(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Clear all removes all indexed documents."""
        doc = (
            await knowledge_manager.create(
                title="To Be Cleared",
                content="This will be cleared from indices.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        # Verify indexed
        assert len(search_engine.full_text_search("cleared")) >= 1

        # Clear all
        search_engine.clear_all()

        # Should be empty
        assert len(search_engine.full_text_search("cleared")) == 0

    @pytest.mark.asyncio
    async def test_get_stats(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Get search index statistics."""
        doc = (
            await knowledge_manager.create(
                title="Stats Test",
                content="Document for testing statistics.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        stats = search_engine.get_stats()

        assert "chroma_chunk_count" in stats
        assert stats["chroma_chunk_count"] >= 1


class TestChromaIndexFilters:
    """Tests for author and path_prefix filters on SearchEngine.semantic_search()."""

    @pytest.mark.asyncio
    async def test_author_filter_includes_matching(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """SearchEngine.semantic_search() returns only docs by the specified author."""
        alice_doc = (
            await knowledge_manager.create(
                title="Alice's Research",
                content="Deep learning architectures and transformer models.",
                agent="alice",
            )
        ).document
        bob_doc = (
            await knowledge_manager.create(
                title="Bob's Research",
                content="Deep learning architectures and transformer models.",
                agent="bob",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(alice_doc))
        search_engine.index(KnowledgeManager.to_indexable(bob_doc))

        results = search_engine.semantic_search(
            "deep learning transformers", limit=10, threshold=0.0, author="alice"
        )
        result_ids = [r.id for r in results]

        assert alice_doc.id in result_ids
        assert bob_doc.id not in result_ids

    @pytest.mark.asyncio
    async def test_author_filter_excludes_all_when_no_match(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """semantic_search returns empty list when author filter matches nobody."""
        doc = (
            await knowledge_manager.create(
                title="Some Research",
                content="Machine learning and neural networks.",
                agent="charlie",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.semantic_search(
            "machine learning", limit=10, threshold=0.0, author="nobody"
        )
        assert results == []

    @pytest.mark.asyncio
    async def test_path_prefix_filter_includes_matching(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """SearchEngine.semantic_search() returns only docs under the given path prefix."""
        procedures_doc = (
            await knowledge_manager.create(
                title="Deployment Procedure",
                content="Steps for deploying microservices to production.",
                agent="agent",
                path="procedures",
            )
        ).document
        notes_doc = (
            await knowledge_manager.create(
                title="Deployment Notes",
                content="Steps for deploying microservices to production.",
                agent="agent",
                path="notes",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(procedures_doc))
        search_engine.index(KnowledgeManager.to_indexable(notes_doc))

        results = search_engine.semantic_search(
            "deploying microservices", limit=10, threshold=0.0, path_prefix="procedures"
        )
        result_ids = [r.id for r in results]

        assert procedures_doc.id in result_ids
        assert notes_doc.id not in result_ids

    @pytest.mark.asyncio
    async def test_author_and_path_prefix_combined(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """SearchEngine.semantic_search() applies author and path_prefix as AND filters."""
        match_doc = (
            await knowledge_manager.create(
                title="Alice Procedures Doc",
                content="Database optimisation and indexing strategies.",
                agent="alice",
                path="procedures",
            )
        ).document
        wrong_author_doc = (
            await knowledge_manager.create(
                title="Bob Procedures Doc",
                content="Database optimisation and indexing strategies.",
                agent="bob",
                path="procedures",
            )
        ).document
        wrong_path_doc = (
            await knowledge_manager.create(
                title="Alice Notes Doc",
                content="Database optimisation and indexing strategies.",
                agent="alice",
                path="notes",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(match_doc))
        search_engine.index(KnowledgeManager.to_indexable(wrong_author_doc))
        search_engine.index(KnowledgeManager.to_indexable(wrong_path_doc))

        results = search_engine.semantic_search(
            "database indexing",
            limit=10,
            threshold=0.0,
            author="alice",
            path_prefix="procedures",
        )
        result_ids = [r.id for r in results]

        assert match_doc.id in result_ids
        assert wrong_author_doc.id not in result_ids
        assert wrong_path_doc.id not in result_ids

    @pytest.mark.asyncio
    async def test_semantic_search_engine_wires_author_filter(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """SearchEngine.semantic_search() correctly wires author filter to ChromaIndex."""
        alice_doc = (
            await knowledge_manager.create(
                title="Alice's ML Notes",
                content="Reinforcement learning policy gradients and reward shaping.",
                agent="alice",
            )
        ).document
        bob_doc = (
            await knowledge_manager.create(
                title="Bob's ML Notes",
                content="Reinforcement learning policy gradients and reward shaping.",
                agent="bob",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(alice_doc))
        search_engine.index(KnowledgeManager.to_indexable(bob_doc))

        results = search_engine.semantic_search(
            "reinforcement learning", limit=10, threshold=0.0, author="alice"
        )
        result_ids = [r.id for r in results]

        assert alice_doc.id in result_ids
        assert bob_doc.id not in result_ids

    @pytest.mark.asyncio
    async def test_semantic_search_engine_wires_path_prefix_filter(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """SearchEngine.semantic_search() correctly wires path_prefix filter to ChromaIndex."""
        arch_doc = (
            await knowledge_manager.create(
                title="Architecture Doc",
                content="Event-driven architecture with message queues and async processing.",
                agent="agent",
                path="architecture",
            )
        ).document
        other_doc = (
            await knowledge_manager.create(
                title="Other Doc",
                content="Event-driven architecture with message queues and async processing.",
                agent="agent",
                path="scratch",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(arch_doc))
        search_engine.index(KnowledgeManager.to_indexable(other_doc))

        results = search_engine.semantic_search(
            "event-driven message queues", limit=10, threshold=0.0, path_prefix="architecture"
        )
        result_ids = [r.id for r in results]

        assert arch_doc.id in result_ids
        assert other_doc.id not in result_ids


class TestSearchEngineResiliency:
    """Tests for error propagation and partial-failure handling in SearchEngine."""

    def test_ensure_semantic_backend_quarantines_corrupt_store(
        self,
        test_config: LithosConfig,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A broken persisted Chroma store is moved aside before in-process access.

        Injects a pre-built semantic backend with a monkeypatched ``probe_store``
        so the test does not reach into engine internals (issue #264).
        """
        semantic = ChromaIndex(
            test_config.storage.chroma_path,
            test_config.search.embedding_model,
            device=test_config.search.device,
        )
        marker = semantic.chroma_path / "corrupt-marker.txt"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("bad-store")

        calls = {"count": 0}

        def _probe(timeout_seconds: float = 10.0):
            calls["count"] += 1
            if calls["count"] == 1:
                return False, "simulated corruption"
            return True, None

        monkeypatch.setattr(semantic, "probe_store", _probe)

        # Construct directly (no eager probe in ``create``) so the test
        # controls when ``ensure_semantic_backend_healthy`` runs.
        engine = SearchEngine(test_config, semantic_backend=semantic)

        healthy, backup = engine.ensure_semantic_backend_healthy()

        assert healthy is True
        assert backup is not None
        assert backup.exists()
        assert (backup / "corrupt-marker.txt").exists()
        assert engine.chroma_store_path.exists()
        assert not marker.exists()
        assert calls["count"] == 2

    def test_ensure_semantic_backend_caches_successful_probe(
        self,
        test_config: LithosConfig,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """The Chroma probe only runs once after a successful health check.

        Injects the semantic backend so the probe-cache test does not reach
        into engine internals (issue #264).
        """
        semantic = ChromaIndex(
            test_config.storage.chroma_path,
            test_config.search.embedding_model,
            device=test_config.search.device,
        )
        calls = {"count": 0}

        def _probe(timeout_seconds: float = 10.0):
            calls["count"] += 1
            return True, None

        monkeypatch.setattr(semantic, "probe_store", _probe)
        engine = SearchEngine(test_config, semantic_backend=semantic)

        first = engine.ensure_semantic_backend_healthy()
        second = engine.ensure_semantic_backend_healthy()

        assert first == (True, None)
        assert second == (True, None)
        assert calls["count"] == 1

    @pytest.mark.asyncio
    async def test_full_text_search_raises_on_backend_error(
        self,
        test_config: LithosConfig,
    ):
        """full_text_search raises SearchBackendError when Tantivy errors.

        Injects a real full-text backend whose ``search`` raises so the engine's
        error-wrapper runs end-to-end without reaching into engine internals
        (issue #264).
        """

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated tantivy failure")

        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        ft.search = _boom  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, ft_backend=ft)

        with pytest.raises(SearchBackendError) as exc_info:
            engine.full_text_search("anything")

        assert "tantivy" in exc_info.value.backend_errors
        assert isinstance(exc_info.value.backend_errors["tantivy"], RuntimeError)

    @pytest.mark.asyncio
    async def test_semantic_search_raises_on_backend_error(
        self,
        test_config: LithosConfig,
    ):
        """semantic_search raises SearchBackendError when ChromaDB errors.

        Injects a real semantic backend whose ``search`` raises so the engine's
        error-wrapper runs end-to-end without reaching into engine internals
        (issue #264).
        """

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated chroma failure")

        semantic = ChromaIndex(
            test_config.storage.chroma_path,
            test_config.search.embedding_model,
            device=test_config.search.device,
        )
        semantic.search = _boom  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, semantic_backend=semantic)

        with pytest.raises(SearchBackendError) as exc_info:
            engine.semantic_search("anything")

        assert "chroma" in exc_info.value.backend_errors
        assert isinstance(exc_info.value.backend_errors["chroma"], RuntimeError)

    @pytest.mark.asyncio
    async def test_semantic_search_raises_when_store_is_unhealthy(
        self, search_engine: SearchEngine, monkeypatch: pytest.MonkeyPatch
    ):
        """semantic_search reports backend unavailability when the store cannot be repaired."""

        def _unhealthy():
            search_engine._semantic_store_error = "simulated corruption"
            return False, None

        monkeypatch.setattr(search_engine, "ensure_semantic_backend_healthy", _unhealthy)

        with pytest.raises(SearchBackendError) as exc_info:
            search_engine.semantic_search("anything")

        assert "chroma" in exc_info.value.backend_errors
        assert "simulated corruption" in str(exc_info.value.backend_errors["chroma"])

    @pytest.mark.asyncio
    async def test_search_backend_error_is_lithos_error(self, test_config: LithosConfig):
        """SearchBackendError is a subclass of LithosError for broad catching."""
        from lithos.errors import LithosError

        def _boom(*args, **kwargs):
            raise RuntimeError("boom")

        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        ft.search = _boom  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, ft_backend=ft)

        with pytest.raises(LithosError):
            engine.full_text_search("anything")

    @pytest.mark.asyncio
    async def test_index_document_partial_failure_does_not_raise(
        self,
        knowledge_manager: KnowledgeManager,
        test_config: LithosConfig,
    ):
        """index() logs and continues when one backend fails."""

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        ft.add_document = _boom  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, ft_backend=ft)

        doc = (
            await knowledge_manager.create(
                title="Resilience Test",
                content="Testing partial backend failure during indexing.",
                agent="test-agent",
            )
        ).document
        # Should not raise even though the full-text backend is broken
        chunks = engine.index(KnowledgeManager.to_indexable(doc))
        # Semantic backend still works, so chunks > 0
        assert chunks >= 1

    @pytest.mark.asyncio
    async def test_index_document_total_failure_raises(
        self,
        knowledge_manager: KnowledgeManager,
        test_config: LithosConfig,
    ):
        """index() raises IndexingError when every backend fails."""

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        ft.add_document = _boom  # type: ignore[method-assign]
        semantic = ChromaIndex(
            test_config.storage.chroma_path,
            test_config.search.embedding_model,
            device=test_config.search.device,
        )
        semantic.add_document = _boom  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, ft_backend=ft, semantic_backend=semantic)

        doc = (
            await knowledge_manager.create(
                title="Total Failure Test",
                content="Both backends will fail for this document.",
                agent="test-agent",
            )
        ).document

        with pytest.raises(IndexingError) as exc_info:
            engine.index(KnowledgeManager.to_indexable(doc))

        assert "tantivy" in exc_info.value.backend_errors
        assert "chroma" in exc_info.value.backend_errors

    @pytest.mark.asyncio
    async def test_remove_document_partial_failure_does_not_raise(
        self,
        knowledge_manager: KnowledgeManager,
        test_config: LithosConfig,
    ):
        """remove() logs and continues when one backend fails."""

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        # Capture the real method before injecting failure so index() still
        # works during the seed; failure injection flips on for remove().
        real_remove = ft.remove_document
        engine = await SearchEngine.create(test_config, ft_backend=ft)

        doc = (
            await knowledge_manager.create(
                title="Remove Partial Failure",
                content="One backend will fail during removal.",
                agent="test-agent",
            )
        ).document
        engine.index(KnowledgeManager.to_indexable(doc))

        # Now inject the failure for the remove path only.
        _ = real_remove  # unused but documents the seam
        ft.remove_document = _boom  # type: ignore[method-assign]

        # Should not raise even though the full-text remove is broken
        engine.remove(doc.id)

    @pytest.mark.asyncio
    async def test_remove_document_total_failure_raises(self, test_config: LithosConfig):
        """remove() raises IndexingError when every backend fails."""

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        ft.remove_document = _boom  # type: ignore[method-assign]
        semantic = ChromaIndex(
            test_config.storage.chroma_path,
            test_config.search.embedding_model,
            device=test_config.search.device,
        )
        semantic.remove_document = _boom  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, ft_backend=ft, semantic_backend=semantic)

        with pytest.raises(IndexingError) as exc_info:
            engine.remove("fake-doc-id")

        assert "tantivy" in exc_info.value.backend_errors
        assert "chroma" in exc_info.value.backend_errors

    def test_health_returns_healthy_when_backends_available(self, search_engine: SearchEngine):
        """health() returns Healthy when both backends are up.

        Detailed Unhealthy paths are covered in tests/test_search_health.py;
        this is the regression sanity check on the engine fixture.
        """
        from lithos.search import Healthy

        assert isinstance(search_engine.health(), Healthy)

    def test_ft_index_open_or_create_recovers_from_corruption(self, tmp_path):
        """open_or_create recreates a corrupted index rather than raising."""
        from lithos.search import TantivyIndex

        index_path = tmp_path / "tantivy"
        index_path.mkdir()

        # Write junk to simulate a corrupted index
        (index_path / "meta.json").write_text("not valid json {{{")

        idx = TantivyIndex(index_path)
        # Should not raise — should wipe and recreate
        idx.open_or_create()
        assert idx._index is not None


class TestSchemaVersionDetection:
    """Tests for US-010: Schema mismatch detection and automatic rebuild."""

    def test_new_index_writes_schema_version(self, tmp_path):
        """Creating a new index writes schema version marker."""
        from lithos.search import TantivyIndex

        index_path = tmp_path / "tantivy"
        idx = TantivyIndex(index_path)
        idx.open_or_create()

        version_file = index_path / ".schema_version"
        assert version_file.exists()
        assert version_file.read_text().strip() == TantivyIndex.SCHEMA_VERSION

    def test_matching_version_no_rebuild(self, tmp_path):
        """Matching version: no rebuild needed."""
        from lithos.search import TantivyIndex

        index_path = tmp_path / "tantivy"
        idx1 = TantivyIndex(index_path)
        idx1.open_or_create()
        assert idx1.needs_rebuild is True  # First time = new index

        idx2 = TantivyIndex(index_path)
        idx2.open_or_create()
        assert idx2.needs_rebuild is False  # Same version, no rebuild

    def test_mismatched_version_triggers_rebuild(self, tmp_path):
        """Mismatched version marker triggers rebuild."""
        from lithos.search import TantivyIndex

        index_path = tmp_path / "tantivy"
        idx1 = TantivyIndex(index_path)
        idx1.open_or_create()

        # Tamper with the version marker
        (index_path / ".schema_version").write_text("old_version")

        idx2 = TantivyIndex(index_path)
        idx2.open_or_create()
        assert idx2.needs_rebuild is True
        # Version marker should be updated
        assert (index_path / ".schema_version").read_text().strip() == TantivyIndex.SCHEMA_VERSION

    def test_missing_version_triggers_rebuild(self, tmp_path):
        """Missing version marker triggers rebuild."""
        from lithos.search import TantivyIndex

        index_path = tmp_path / "tantivy"
        idx1 = TantivyIndex(index_path)
        idx1.open_or_create()

        # Remove the version marker
        (index_path / ".schema_version").unlink()

        idx2 = TantivyIndex(index_path)
        idx2.open_or_create()
        assert idx2.needs_rebuild is True

    def test_rebuild_index_still_functional(self, tmp_path):
        """After schema version rebuild, index is still functional."""
        from lithos.search import IndexableDocument, TantivyIndex

        index_path = tmp_path / "tantivy"
        idx = TantivyIndex(index_path)
        idx.open_or_create()

        # Simulate old schema by tampering
        (index_path / ".schema_version").write_text("1")

        idx2 = TantivyIndex(index_path)
        idx2.open_or_create()
        assert idx2.needs_rebuild is True

        # Index should work after rebuild — the backend now accepts the seam type.
        doc = IndexableDocument(
            id="test-id",
            title="Test",
            content="Test content.",
            path="test.md",
            author="agent",
            tags=(),
            source_url="",
            updated_at="",
            expires_at="",
        )
        idx2.add_document(doc)
        results = idx2.search("test")
        assert len(results) >= 1


class TestExpiresAtInSearch:
    """Tests for expires_at / is_stale in search index backends."""

    @pytest.mark.asyncio
    async def test_ft_expired_doc_is_stale(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Tantivy search returns is_stale=True for expired doc."""
        from datetime import datetime, timedelta

        doc = (
            await knowledge_manager.create(
                title="Expired Research",
                content="This research has expired and is stale.",
                agent="agent",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("expired research")
        assert len(results) >= 1
        match = [r for r in results if r.id == doc.id]
        assert len(match) == 1
        assert match[0].is_stale is True

    @pytest.mark.asyncio
    async def test_ft_fresh_doc_not_stale(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Tantivy search returns is_stale=False for fresh doc."""
        from datetime import datetime, timedelta

        doc = (
            await knowledge_manager.create(
                title="Fresh Research",
                content="This research is still fresh and valid.",
                agent="agent",
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("fresh research")
        assert len(results) >= 1
        match = [r for r in results if r.id == doc.id]
        assert len(match) == 1
        assert match[0].is_stale is False

    @pytest.mark.asyncio
    async def test_ft_no_expires_at_not_stale(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Tantivy search returns is_stale=False for doc without expires_at."""
        doc = (
            await knowledge_manager.create(
                title="No Expiry Research",
                content="This research has no expiry date set.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("no expiry research")
        assert len(results) >= 1
        match = [r for r in results if r.id == doc.id]
        assert len(match) == 1
        assert match[0].is_stale is False

    @pytest.mark.asyncio
    async def test_semantic_expired_doc_is_stale(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """ChromaDB search returns is_stale=True for expired doc."""
        from datetime import datetime, timedelta

        doc = (
            await knowledge_manager.create(
                title="Expired Semantic Doc",
                content="This document about machine learning has expired.",
                agent="agent",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.semantic_search("machine learning expired")
        match = [r for r in results if r.id == doc.id]
        assert len(match) == 1
        assert match[0].is_stale is True

    @pytest.mark.asyncio
    async def test_semantic_fresh_doc_not_stale(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """ChromaDB search returns is_stale=False for fresh doc."""
        from datetime import datetime, timedelta

        doc = (
            await knowledge_manager.create(
                title="Fresh Semantic Doc",
                content="This document about deep learning is still fresh.",
                agent="agent",
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.semantic_search("deep learning fresh")
        match = [r for r in results if r.id == doc.id]
        assert len(match) == 1
        assert match[0].is_stale is False

    @pytest.mark.asyncio
    async def test_semantic_no_expires_at_not_stale(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """ChromaDB search returns is_stale=False for doc without expires_at."""
        doc = (
            await knowledge_manager.create(
                title="No Expiry Semantic Doc",
                content="This document about neural networks has no expiry.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.semantic_search("neural networks no expiry")
        match = [r for r in results if r.id == doc.id]
        assert len(match) == 1
        assert match[0].is_stale is False


class TestHybridSearch:
    """Tests for hybrid search (RRF fusion of Tantivy + ChromaDB)."""

    def test_rrf_pure_function(self):
        """reciprocal_rank_fusion produces correct scores."""
        # Two lists with one common doc: common doc should rank highest
        list1 = ["common", "only_in_1"]
        list2 = ["common", "only_in_2"]
        scores = reciprocal_rank_fusion([list1, list2])

        assert "common" in scores
        assert "only_in_1" in scores
        assert "only_in_2" in scores
        # common appears in both lists so its score should be highest
        assert scores["common"] > scores["only_in_1"]
        assert scores["common"] > scores["only_in_2"]

        # Single list: doc at rank 1 → score = 1/(60+1)
        single = reciprocal_rank_fusion([["doc_a"]])
        assert abs(single["doc_a"] - 1.0 / 61) < 1e-9

        # Empty lists return empty dict
        assert reciprocal_rank_fusion([]) == {}
        assert reciprocal_rank_fusion([[]]) == {}

    @pytest.mark.asyncio
    async def test_hybrid_mode_returns_results(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """hybrid_search finds an indexed document."""
        doc = (
            await knowledge_manager.create(
                title="Hybrid Search Test",
                content="This document is about distributed systems and consensus algorithms.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.hybrid_search("distributed systems consensus")

        assert len(results) >= 1
        assert any(r.id == doc.id for r in results)
        # All scores should be positive RRF scores
        for r in results:
            assert r.score > 0

    @pytest.mark.asyncio
    async def test_fulltext_mode_via_engine(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """full_text_search still works independently."""
        doc = (
            await knowledge_manager.create(
                title="Fulltext Only Test",
                content="Searching with BM25 full text retrieval.",
                agent="agent",
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.full_text_search("BM25 full text")

        assert len(results) >= 1
        assert any(r.id == doc.id for r in results)

    @pytest.mark.asyncio
    async def test_hybrid_deduplicates_by_doc_id(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ):
        """Same doc appearing in both backends shows up only once in hybrid results."""
        doc = (
            await knowledge_manager.create(
                title="Deduplication Test",
                content="Python programming language features and best practices.",
                agent="agent",
                tags=["python"],
            )
        ).document
        search_engine.index(KnowledgeManager.to_indexable(doc))

        results = search_engine.hybrid_search("Python programming")

        # doc should appear at most once
        ids = [r.id for r in results]
        assert ids.count(doc.id) <= 1

    @pytest.mark.asyncio
    async def test_hybrid_uses_literal_mode_for_ft_leg(self, test_config: LithosConfig):
        """Hybrid search is a natural-language surface, not a raw Tantivy API.

        Injects a real full-text backend whose ``search`` is a spy, so the
        call-args check runs against the engine's natural call path without
        reaching into engine internals (issue #264).
        """
        ft = TantivyIndex(test_config.storage.tantivy_path)
        ft.open_or_create()
        ft_search_spy = MagicMock(return_value=[])
        ft.search = ft_search_spy  # type: ignore[method-assign]
        engine = await SearchEngine.create(test_config, ft_backend=ft)

        with patch.object(engine, "ensure_semantic_backend_healthy", return_value=(False, None)):
            engine.hybrid_search("When LLMs Stop Following Steps: A Diagnostic Study")

        assert ft_search_spy.call_args is not None
        assert ft_search_spy.call_args.kwargs["query_mode"] == "literal"


class _RecordingCollection:
    """Delegates to a real Chroma collection, recording each ``query`` call's kwargs."""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.queries: list[dict] = []

    def query(self, **kwargs):
        self.queries.append(kwargs)
        return self._inner.query(**kwargs)  # type: ignore[attr-defined]

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class _AnnMissCollection(_RecordingCollection):
    """Unfiltered queries drop ``hidden`` docs' chunks, as an approximate (HNSW) miss would."""

    def __init__(self, inner: object, hidden: set[str]) -> None:
        super().__init__(inner)
        self._hidden = hidden

    def query(self, **kwargs):
        if "where" in kwargs:
            return super().query(**kwargs)
        self.queries.append(kwargs)
        n = kwargs["n_results"]
        raw = self._inner.query(**{**kwargs, "n_results": n + 100})  # type: ignore[attr-defined]
        keep = [i for i, m in enumerate(raw["metadatas"][0]) if m["doc_id"] not in self._hidden][:n]
        return {
            key: [[raw[key][0][i] for i in keep]] if raw.get(key) else raw.get(key)
            for key in ("ids", "metadatas", "documents", "distances")
        }


def test_search_methods_keep_their_tracing_spans() -> None:
    for name in ("full_text_search", "semantic_search", "hybrid_search"):
        assert hasattr(getattr(SearchEngine, name), "__wrapped__"), name


class TestScopedSearch:
    """``within_ids`` ranks inside the scope instead of post-filtering a global pool (5002185d).

    The corpus is built so a whole-corpus pool is all distractors: many notes
    outside the scope match the query far better than the few inside it.
    """

    DISTRACTORS = 30

    @pytest.fixture
    async def crowded(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ) -> tuple[SearchEngine, set[str]]:
        for i in range(self.DISTRACTORS):
            doc = (
                await knowledge_manager.create(
                    title=f"Sky colour note {i}",
                    content=f"The sky is blue. A clear blue sky, sky observation number {i}.",
                    agent="agent",
                    path="notes",
                )
            ).document
            search_engine.index(KnowledgeManager.to_indexable(doc))
        scoped: set[str] = set()
        for title, content in [
            ("Gardening", "Dave enjoys gardening under the sky on weekends."),
            ("Tea", "Dave drinks green tea every morning."),
        ]:
            doc = (
                await knowledge_manager.create(
                    title=title, content=content, agent="agent", path="agents/robot-r"
                )
            ).document
            search_engine.index(KnowledgeManager.to_indexable(doc))
            scoped.add(doc.id)
        return search_engine, scoped

    @staticmethod
    def _record(engine: SearchEngine, monkeypatch: pytest.MonkeyPatch) -> _RecordingCollection:
        recorder = _RecordingCollection(engine._chroma.collection)
        monkeypatch.setattr(engine._chroma, "_collection", recorder)
        return recorder

    async def test_semantic_unscoped_pool_is_crowded_out(self, crowded) -> None:
        engine, scoped = crowded
        results = engine.semantic_search("the sky is blue", limit=1, threshold=0.0)
        assert results
        assert not {r.id for r in results} & scoped

    async def test_semantic_within_ids_ranks_inside_the_scope(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, scoped = crowded
        recorder = self._record(engine, monkeypatch)
        results = engine.semantic_search(
            "the sky is blue", limit=1, threshold=0.0, within_ids=scoped
        )
        assert [r.id for r in results] and results[0].id in scoped
        assert recorder.queries == []  # a small scope is ranked in-process

    async def test_direct_ranking_matches_chroma_similarities(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, scoped = crowded
        everything = scoped | {r.id for r in engine.full_text_search("sky", limit=100)}
        direct = engine.semantic_search("blue sky", limit=5, threshold=0.0, within_ids=everything)
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_CHUNKS", 0)
        recorder = self._record(engine, monkeypatch)
        queried = engine.semantic_search("blue sky", limit=5, threshold=0.0, within_ids=everything)
        assert recorder.queries
        assert [r.id for r in direct] == [r.id for r in queried]
        for d, f in zip(direct, queried, strict=True):
            assert d.similarity == pytest.approx(f.similarity, abs=1e-5)
            assert d.snippet == f.snippet

    async def test_direct_ranking_scores_each_doc_by_its_best_chunk(
        self,
        knowledge_manager: KnowledgeManager,
        search_engine: SearchEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        filler = "Quarterly invoices, ledgers and tax filings for the accounts team. " * 8
        scoped: set[str] = set()
        for i, (best, position) in enumerate([("blue sky", 3), ("green tea", 0), ("blue sky", 0)]):
            sections = [f"{filler} Section {i}.{j}." for j in range(4)]
            sections[position] = f"Observing the {best} today. " * 6
            doc = (
                await knowledge_manager.create(
                    title=f"Log {i}", content="\n\n".join(sections), agent="a", path="logs"
                )
            ).document
            assert search_engine.index(KnowledgeManager.to_indexable(doc)) > 1
            scoped.add(doc.id)

        direct = search_engine.semantic_search(
            "the blue sky", limit=3, threshold=0.0, within_ids=scoped
        )
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_CHUNKS", 0)
        monkeypatch.setattr("lithos.search._SCOPE_UNFILTERED_POOL_MAX", 0)
        filtered = search_engine.semantic_search(
            "the blue sky", limit=3, threshold=0.0, within_ids=scoped
        )

        assert [r.id for r in direct] == [r.id for r in filtered]
        assert "blue sky" in direct[0].snippet
        for d, f in zip(direct, filtered, strict=True):
            assert d.similarity == pytest.approx(f.similarity, abs=1e-5)
            assert d.snippet == f.snippet

    async def test_direct_ranking_applies_metadata_filters_before_the_limit(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, scoped = crowded
        everything = scoped | {r.id for r in engine.full_text_search("sky", limit=100)}
        recorder = self._record(engine, monkeypatch)
        results = engine.semantic_search(
            "the sky is blue",
            limit=1,
            threshold=0.0,
            path_prefix="agents/robot-r",
            within_ids=everything,
        )
        assert [r.id for r in results] and results[0].id in scoped
        assert recorder.queries == []

    async def test_direct_ranking_honours_the_threshold(self, crowded) -> None:
        engine, scoped = crowded
        assert engine.semantic_search("the sky is blue", threshold=0.99, within_ids=scoped) == []

    async def test_fulltext_within_ids_ranks_inside_the_scope(self, crowded) -> None:
        engine, scoped = crowded
        unscoped = engine.full_text_search("sky", limit=1)
        assert unscoped and unscoped[0].id not in scoped
        results = engine.full_text_search("sky", limit=1, within_ids=scoped)
        assert [r.id for r in results] and results[0].id in scoped

    async def test_fulltext_scoping_leaves_bm25_scores_unchanged(self, crowded) -> None:
        engine, scoped = crowded
        everything = {r.id: r.score for r in engine.full_text_search("sky", limit=100)}
        results = engine.full_text_search("sky", limit=5, within_ids=scoped)
        assert results
        for r in results:
            assert r.score == pytest.approx(everything[r.id])

    async def test_hybrid_within_ids_ranks_inside_the_scope(self, crowded) -> None:
        engine, scoped = crowded
        results = engine.hybrid_search("the sky is blue", limit=2, threshold=0.0, within_ids=scoped)
        assert results
        assert {r.id for r in results} <= scoped

    async def test_empty_scope_returns_nothing_without_querying(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, _ = crowded
        recorder = self._record(engine, monkeypatch)
        assert engine.semantic_search("sky", threshold=0.0, within_ids=set()) == []
        assert engine.full_text_search("sky", within_ids=set()) == []
        assert engine.hybrid_search("sky", threshold=0.0, within_ids=set()) == []
        assert recorder.queries == []

    async def test_scope_over_the_chunk_cap_skips_direct_ranking(
        self,
        knowledge_manager: KnowledgeManager,
        search_engine: SearchEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        paragraph = "The sky is blue. A clear blue sky over the hills, sky observation. " * 6
        doc = (
            await knowledge_manager.create(
                title="Long sky log",
                content="\n\n".join(f"{paragraph} Entry {j}." for j in range(5)),
                agent="agent",
                path="notes",
            )
        ).document
        assert search_engine.index(KnowledgeManager.to_indexable(doc)) > 1
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_CHUNKS", 1)
        recorder = self._record(search_engine, monkeypatch)

        results = search_engine.semantic_search(
            "blue sky", limit=1, threshold=0.0, within_ids={doc.id}
        )

        assert [r.id for r in results] == [doc.id]
        assert recorder.queries  # one doc, but more chunks than the cap

    async def test_broad_scope_is_served_by_an_unfiltered_query(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, scoped = crowded
        everything = scoped | {r.id for r in engine.full_text_search("sky", limit=100)}
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_DOCS", 0)
        recorder = self._record(engine, monkeypatch)
        results = engine.semantic_search(
            "the sky is blue", limit=1, threshold=0.0, within_ids=everything
        )
        assert results
        (call,) = recorder.queries
        assert "where" not in call
        assert call["n_results"] == 3

    async def test_narrow_scope_falls_back_to_the_prefilter(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, scoped = crowded
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_DOCS", 0)
        monkeypatch.setattr("lithos.search._SCOPE_UNFILTERED_POOL_MAX", 4)
        recorder = self._record(engine, monkeypatch)
        results = engine.semantic_search(
            "the sky is blue", limit=1, threshold=0.0, within_ids=scoped
        )
        assert [r.id for r in results] and results[0].id in scoped
        unfiltered, prefiltered = recorder.queries
        assert "where" not in unfiltered and unfiltered["n_results"] == 3
        assert prefiltered["where"] == {"doc_id": {"$in": sorted(scoped)}}
        assert prefiltered["n_results"] == 3

    async def test_tail_below_threshold_still_checks_the_scope(
        self, crowded, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unfiltered pool whose tail is below the threshold proves nothing:
        HNSW can miss a scoped chunk that qualifies, so the scoped query decides."""
        engine, scoped = crowded
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_DOCS", 0)
        recorder = _AnnMissCollection(engine._chroma.collection, hidden=scoped)
        monkeypatch.setattr(engine._chroma, "_collection", recorder)

        results = engine.semantic_search(
            "Dave drinks green tea every morning", limit=1, threshold=0.5, within_ids=scoped
        )

        assert [r.id for r in results] and results[0].id in scoped
        unfiltered, prefiltered = recorder.queries
        assert "where" not in unfiltered
        assert prefiltered["where"] == {"doc_id": {"$in": sorted(scoped)}}

    async def test_over_cap_scope_widens_until_short_scoped_notes_surface(
        self,
        knowledge_manager: KnowledgeManager,
        search_engine: SearchEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Doc share != chunk share: long out-of-scope notes own almost every chunk.

        Two one-chunk scoped notes among ten ~10-chunk distractors are 1/6 of the
        docs but ~2% of the chunks, so a pool sized by doc share holds only
        distractor chunks. Widening must keep going until a scoped note appears.
        """
        paragraph = "The sky is blue. A clear blue sky over the hills, sky observation. " * 6
        for i in range(10):
            doc = (
                await knowledge_manager.create(
                    title=f"Long sky log {i}",
                    content="\n\n".join(f"{paragraph} Entry {i}.{j}." for j in range(10)),
                    agent="agent",
                    path="notes",
                )
            ).document
            search_engine.index(KnowledgeManager.to_indexable(doc))
        scoped: set[str] = set()
        for title in ("Gardening", "Tea"):
            doc = (
                await knowledge_manager.create(
                    title=title,
                    content=f"Dave enjoys {title.lower()}.",
                    agent="agent",
                    path="agents/robot-r",
                )
            ).document
            search_engine.index(KnowledgeManager.to_indexable(doc))
            scoped.add(doc.id)
        monkeypatch.setattr("lithos.search.SCOPE_DIRECT_MAX_DOCS", 0)
        monkeypatch.setattr("lithos.search._SCOPE_UNFILTERED_POOL_MAX", 0)
        monkeypatch.setattr("lithos.search.SCOPE_PREFILTER_MAX_IDS", 1)
        recorder = self._record(search_engine, monkeypatch)

        results = search_engine.semantic_search(
            "the sky is blue", limit=1, threshold=0.0, within_ids=scoped
        )

        assert [r.id for r in results] and results[0].id in scoped
        assert all("where" not in call for call in recorder.queries)
        pools = [call["n_results"] for call in recorder.queries]
        assert len(pools) > 1 and pools == sorted(pools)


class _MetadataLostCollection(_RecordingCollection):
    """Returns no metadata for ``lost`` docs' chunks, as Chroma can for a chunk
    replaced while the query ran."""

    def __init__(self, inner: object, lost: set[str]) -> None:
        super().__init__(inner)
        self._lost = lost

    def _blank(self, metadatas: list) -> list:
        return [None if m and m["doc_id"] in self._lost else m for m in metadatas]

    def query(self, **kwargs):
        raw = super().query(**kwargs)
        return {**raw, "metadatas": [self._blank(raw["metadatas"][0])]}

    def get(self, **kwargs):
        raw = self._inner.get(**kwargs)  # type: ignore[attr-defined]
        if not raw.get("metadatas"):
            return raw
        return {**raw, "metadatas": self._blank(raw["metadatas"])}


class _VanishingCollection(_RecordingCollection):
    """Deletes the listed chunks just before their embeddings are read, as a
    write that replaces them between the id lookup and the fetch would."""

    def get(self, **kwargs):
        if "embeddings" in (kwargs.get("include") or []):
            self._inner.delete(ids=kwargs["ids"])  # type: ignore[attr-defined]
        return self._inner.get(**kwargs)  # type: ignore[attr-defined]


class TestChromaRowsWithoutMetadata:
    """A row without metadata is skipped, not a failed search (prod, 2026-12)."""

    @pytest.fixture
    async def two_docs(
        self, knowledge_manager: KnowledgeManager, search_engine: SearchEngine
    ) -> tuple[SearchEngine, str, str]:
        ids = []
        for title, content in [
            ("Blue sky", "The sky is blue on a clear day."),
            ("Sky colours", "At sunset the sky turns orange and red."),
        ]:
            doc = (
                await knowledge_manager.create(title=title, content=content, agent="agent")
            ).document
            search_engine.index(KnowledgeManager.to_indexable(doc))
            ids.append(doc.id)
        return search_engine, ids[0], ids[1]

    async def test_semantic_search_skips_a_row_without_metadata(
        self, two_docs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, nearest, other = two_docs
        lossy = _MetadataLostCollection(engine._chroma.collection, {nearest})
        monkeypatch.setattr(engine._chroma, "_collection", lossy)

        results = engine.semantic_search("the sky is blue", threshold=0.0)

        assert lossy.queries
        assert [r.id for r in results] == [other]

    async def test_scoped_search_skips_a_row_without_metadata(
        self, two_docs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The in-process ranking of a small scope reads metadata with ``get``."""
        engine, nearest, other = two_docs
        lossy = _MetadataLostCollection(engine._chroma.collection, {nearest})
        monkeypatch.setattr(engine._chroma, "_collection", lossy)

        results = engine.semantic_search(
            "the sky is blue", threshold=0.0, within_ids={nearest, other}
        )

        assert lossy.queries == []
        assert [r.id for r in results] == [other]

    async def test_scoped_search_fills_the_gap_a_lost_top_hit_leaves(
        self, two_docs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With ``limit=1`` and the nearest doc's metadata lost, the runner-up
        is returned, as the unscoped path does."""
        engine, nearest, other = two_docs
        lossy = _MetadataLostCollection(engine._chroma.collection, {nearest})
        monkeypatch.setattr(engine._chroma, "_collection", lossy)

        results = engine.semantic_search(
            "the sky is blue", limit=1, threshold=0.0, within_ids={nearest, other}
        )

        assert lossy.queries == []
        assert [r.id for r in results] == [other]

    async def test_scoped_search_survives_its_chunks_vanishing(
        self, two_docs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every scoped chunk deleted between the id lookup and the embedding
        fetch: no hits, not an error."""
        engine, nearest, other = two_docs
        vanishing = _VanishingCollection(engine._chroma.collection)
        monkeypatch.setattr(engine._chroma, "_collection", vanishing)

        results = engine.semantic_search(
            "the sky is blue", threshold=0.0, within_ids={nearest, other}
        )

        assert results == []
