"""Search engine - Tantivy full-text and ChromaDB semantic search."""

from __future__ import annotations

import asyncio
import collections
import gc
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import chromadb
import networkx as nx
import numpy as np
import tantivy
from chromadb.config import Settings as ChromaSettings
from sentence_transformers import SentenceTransformer
from sentence_transformers.util import ORIGINAL_TRANSFORMER_MODELS

from lithos.config import LithosConfig, get_config
from lithos.errors import EmbeddingModelMismatchError, IndexingError, SearchBackendError
from lithos.telemetry import lithos_metrics, traced

if TYPE_CHECKING:
    from chromadb.api import ClientAPI

    from lithos.graph import KnowledgeGraph

logger = logging.getLogger(__name__)

# Semantic search inside a doc-id scope (5002185d) picks the cheapest strategy.
# A ``where``-filtered Chroma query is slow on a persistent store: measured with
# text queries on 100k chunks (chromadb 1.4.1), ~140 ms for a 70-chunk scope
# (filtered HNSW explores far to find so few allowed chunks), ~60 ms at best
# around 6k chunks, and ~140 ms again at 45k (binding the id list). So:
# - a scope of at most SCOPE_DIRECT_MAX_DOCS docs has its chunks listed (~10 ms
#   at 5 docs, ~30 ms at 200); if they number at most SCOPE_DIRECT_MAX_CHUNKS
#   they are ranked exactly in-process from their stored embeddings (~11 ms at
#   70 chunks; Chroma's ``get`` costs ~20-40 us per chunk);
# - otherwise an unfiltered pool is widened (~2 ms at 9 chunks, ~20 ms at 480),
#   which serves a scope over ~4% of the corpus in a few rounds;
# - failing that, a scope of at most SCOPE_PREFILTER_MAX_IDS ids is pre-filtered.
#   Each id is one SQLite variable, and the largest working list is 32,762 ids
#   (SQLite's 32,766 limit less Chroma's own parameters). A larger scope, only
#   possible on a corpus over this size, keeps widening.
SCOPE_DIRECT_MAX_DOCS = 200
SCOPE_DIRECT_MAX_CHUNKS = 2_000
SCOPE_PREFILTER_MAX_IDS = 30_000
_SCOPE_UNFILTERED_POOL_MAX = 500
_SCOPE_WIDEN_FACTOR = 4

_TANTIVY_RESERVED_CHAR_RE = re.compile(r'([+\-!(){}\[\]^"~*?:\\/|&\'`<>=])')
# Tantivy reads these uppercase words as operators wherever they stand alone:
# ``NOT x`` excludes x, and a bare ``IN`` is a syntax error.
_TANTIVY_OPERATOR_WORD_RE = re.compile(r"\b(AND|OR|NOT|IN)\b")
# The query grammar splits terms on ASCII whitespace only: a no-break space
# fails to parse.
_WHITESPACE_RE = re.compile(r"\s+")


def _literalize_tantivy_query(query: str) -> str:
    """Escape Tantivy metacharacters in natural-language input.

    This keeps BM25 tokenization on the indexed fields while preventing paper
    titles and other ordinary prose from being parsed as explicit Tantivy
    syntax: every reserved character is escaped, an operator word is escaped
    by its first letter (``\\NOT`` is the term "not"), and every whitespace
    character becomes a plain space. Input with no letter or digit has no term
    to search for, and Tantivy rejects two or more such tokens, so it becomes
    the empty query.
    """
    if not any(ch.isalnum() for ch in query):
        return ""
    escaped = _TANTIVY_RESERVED_CHAR_RE.sub(r"\\\1", _WHITESPACE_RE.sub(" ", query))
    return _TANTIVY_OPERATOR_WORD_RE.sub(r"\\\1", escaped)


@dataclass
class SearchResult:
    """A search result."""

    id: str
    title: str
    snippet: str
    score: float
    path: str
    source_url: str = ""
    updated_at: str = ""
    is_stale: bool = False


@dataclass
class SemanticResult:
    """A semantic search result."""

    id: str
    title: str
    snippet: str
    similarity: float
    path: str
    source_url: str = ""
    updated_at: str = ""
    is_stale: bool = False


@dataclass(frozen=True)
class IndexableDocument:
    """The slice of a note the search seam consumes.

    Distinct from :class:`~lithos.knowledge.KnowledgeDocument` (the manager-
    facing type carrying frontmatter, links, and lifecycle). The fields here
    are exactly those Tantivy and Chroma write — coercions (None → "",
    Path → str, list → tuple) live in
    :meth:`~lithos.knowledge.KnowledgeManager.to_indexable`, the single
    translation point. See :doc:`CONTEXT.md` and ADR 0002.
    """

    id: str
    title: str
    content: str
    path: str
    author: str
    tags: tuple[str, ...]
    source_url: str
    updated_at: str
    expires_at: str
    entities: tuple[str, ...] = ()

    @property
    def full_content(self) -> str:
        """Title + body, the form Tantivy stores in its ``content`` field."""
        return f"# {self.title}\n\n{self.content}"


@dataclass(frozen=True)
class ReconcileAction:
    """One action a search-engine reconcile would take.

    ``backend`` names the affected backend (``tantivy`` or ``chroma``);
    ``action`` is the operation (currently always ``full_rebuild``);
    ``reason`` is the drift signal that prompted it.
    """

    backend: str
    action: str
    reason: str


@dataclass(frozen=True)
class ReconcileFailure:
    """A backend that errored while applying a reconcile action."""

    backend: str
    detail: str


@dataclass(frozen=True)
class SearchReconcilePlan:
    """The dry-run output of :meth:`SearchEngine.plan_reconcile_to`.

    Carries enough context that applying it is mechanical: the list of
    actions plus the corpus snapshot used to build them.
    """

    actions: tuple[ReconcileAction, ...]
    docs: tuple[IndexableDocument, ...]
    scanned: int

    @property
    def is_noop(self) -> bool:
        """True when no drift was detected."""
        return not self.actions


@dataclass(frozen=True)
class SearchReconcileResult:
    """The outcome of applying a :class:`SearchReconcilePlan`."""

    actions: tuple[ReconcileAction, ...]
    repaired: int
    failed: tuple[ReconcileFailure, ...]
    scanned: int


@dataclass(frozen=True)
class Healthy:
    """The search engine is operational."""


@dataclass(frozen=True)
class Unhealthy:
    """The search engine is degraded; ``reason`` is a short human-readable string."""

    reason: str


HealthStatus = Healthy | Unhealthy
"""Sealed shape returned by :meth:`SearchEngine.health`.

Agents see one signal — either everything is operational, or it's not and
there is a reason. Subsystem-specific diagnostics (which backend failed,
the underlying exception) are operator concerns surfaced via logs and
telemetry, not via this return type.
"""


def _compute_is_stale(expires_at_str: str) -> bool:
    """Compute staleness from an expires_at ISO string."""
    if not expires_at_str:
        return False
    try:
        expires_dt = datetime.fromisoformat(expires_at_str)
        if expires_dt.tzinfo is None:
            expires_dt = expires_dt.replace(tzinfo=UTC)
        else:
            expires_dt = expires_dt.astimezone(UTC)
        return datetime.now(UTC) > expires_dt
    except ValueError:
        return False


def reciprocal_rank_fusion(ranked_lists: list[list[str]], k: int = 60) -> dict[str, float]:
    """Merge ranked lists of doc IDs using Reciprocal Rank Fusion.

    Args:
        ranked_lists: Each inner list is a ranking of doc IDs (best first).
        k: Constant that controls score smoothing (default: 60).

    Returns:
        Dict mapping doc_id -> RRF score (higher is better).
    """
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, doc_id in enumerate(ranked, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return scores


def chunk_text(text: str, chunk_size: int = 500, chunk_max: int = 1000) -> list[str]:
    """Split text into chunks at paragraph boundaries.

    Args:
        text: Text to chunk
        chunk_size: Target chunk size in characters
        chunk_max: Maximum chunk size

    Returns:
        List of text chunks
    """
    text = text.strip()
    if not text:
        return []

    if len(text) <= chunk_size:
        return [text]

    chunks: list[str] = []
    current_chunk: list[str] = []
    current_length = 0

    # Split by paragraphs first
    paragraphs = re.split(r"\n\n+", text)

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        para_len = len(para)

        # If single paragraph exceeds max, split by sentences or words
        if para_len > chunk_max:
            # Flush current chunk
            if current_chunk:
                chunks.append("\n\n".join(current_chunk))
                current_chunk = []
                current_length = 0

            # Try to split by sentences first
            sentences = re.split(r"(?<=[.!?])\s+", para)

            # If no sentence boundaries found (single long text), split by words
            if len(sentences) == 1 and len(para) > chunk_max:
                words = para.split()
                word_chunk: list[str] = []
                word_length = 0

                for word in words:
                    if word_length + len(word) + 1 > chunk_max and word_chunk:
                        chunks.append(" ".join(word_chunk))
                        word_chunk = []
                        word_length = 0
                    word_chunk.append(word)
                    word_length += len(word) + 1

                if word_chunk:
                    chunks.append(" ".join(word_chunk))
                continue

            # Split by sentences
            sent_chunk: list[str] = []
            sent_length = 0

            for sent in sentences:
                if sent_length + len(sent) > chunk_max and sent_chunk:
                    chunks.append(" ".join(sent_chunk))
                    sent_chunk = []
                    sent_length = 0
                sent_chunk.append(sent)
                sent_length += len(sent) + 1

            if sent_chunk:
                chunks.append(" ".join(sent_chunk))
            continue

        # Check if adding this paragraph exceeds target
        if current_length + para_len > chunk_size and current_chunk:
            chunks.append("\n\n".join(current_chunk))
            current_chunk = []
            current_length = 0

        current_chunk.append(para)
        current_length += para_len + 2  # +2 for paragraph separator

    # Flush remaining
    if current_chunk:
        chunks.append("\n\n".join(current_chunk))

    return chunks


class TantivyIndex:
    """Tantivy full-text search index."""

    SCHEMA_VERSION = "4"
    """Bumped when fields are added/removed. Triggers automatic rebuild."""

    WRITER_RETRY_ATTEMPTS = 8
    WRITER_RETRY_BASE_SECONDS = 0.05
    WRITER_RETRY_MAX_SECONDS = 1.0

    def __init__(self, index_path: Path):
        """Initialize Tantivy index.

        Args:
            index_path: Path to store index
        """
        self.index_path = index_path
        self._index: tantivy.Index | None = None
        self._schema: tantivy.Schema | None = None
        self._write_lock = threading.RLock()
        self.needs_rebuild: bool = False

    @property
    def _schema_version_path(self) -> Path:
        return self.index_path / ".schema_version"

    def _read_schema_version(self) -> str | None:
        """Read stored schema version, or None if missing."""
        try:
            return self._schema_version_path.read_text().strip()
        except (FileNotFoundError, OSError):
            return None

    def _write_schema_version(self) -> None:
        """Write current schema version to marker file."""
        self._schema_version_path.write_text(self.SCHEMA_VERSION)

    def _build_schema(self) -> tantivy.Schema:
        """Build Tantivy schema."""
        builder = tantivy.SchemaBuilder()
        # Use raw tokenizer for id to enable exact match deletion
        builder.add_text_field("id", stored=True, tokenizer_name="raw")
        builder.add_text_field("title", stored=True, tokenizer_name="en_stem")
        builder.add_text_field("content", stored=True, tokenizer_name="en_stem")
        builder.add_text_field("path", stored=True, tokenizer_name="raw")
        builder.add_text_field("author", stored=True, tokenizer_name="raw")
        builder.add_text_field("tags", stored=True, tokenizer_name="en_stem")
        builder.add_text_field("entities", stored=True, tokenizer_name="en_stem")
        builder.add_text_field("source_url", stored=True, tokenizer_name="raw")
        builder.add_text_field("updated_at", stored=True, tokenizer_name="raw")
        builder.add_text_field("expires_at", stored=True, tokenizer_name="raw")
        return builder.build()

    def open_or_create(self) -> None:
        """Open existing index or create new one.

        Schema version is checked first (fast path). If the marker is missing
        or mismatched, the index is deleted and recreated. An exception from
        ``tantivy.Index.open()`` serves as fallback for corruption or a
        skipped/corrupted marker.
        """
        self._schema = self._build_schema()
        self.index_path.mkdir(parents=True, exist_ok=True)

        stored_version = self._read_schema_version()
        if stored_version is not None and stored_version == self.SCHEMA_VERSION:
            # Fast path: version matches, try to open existing index
            try:
                self._index = tantivy.Index(self._schema, path=str(self.index_path))
                return
            except Exception as exc:
                logger.warning(
                    "Tantivy index at %s appears corrupted (%s). Recreating.",
                    self.index_path,
                    exc,
                )
        elif stored_version is not None:
            logger.info(
                "Schema version mismatch (stored=%s, current=%s). Rebuilding index.",
                stored_version,
                self.SCHEMA_VERSION,
            )
        else:
            logger.info(
                "No schema version marker found. Rebuilding index.",
            )

        # Recreate from scratch
        shutil.rmtree(self.index_path, ignore_errors=True)
        self.index_path.mkdir(parents=True, exist_ok=True)
        self._index = tantivy.Index(self._schema, path=str(self.index_path))
        self._write_schema_version()
        self.needs_rebuild = True

    @property
    def index(self) -> tantivy.Index:
        """Get index, opening if needed."""
        if self._index is None:
            self.open_or_create()
        return self._index  # type: ignore

    @property
    def schema(self) -> tantivy.Schema:
        if self._schema is None:
            self._schema = self._build_schema()
        return self._schema

    def _acquire_writer(self):
        """Acquire Tantivy's single writer with bounded LockBusy retry."""
        delay = self.WRITER_RETRY_BASE_SECONDS
        for attempt in range(self.WRITER_RETRY_ATTEMPTS + 1):
            try:
                return self.index.writer(heap_size=15_000_000)
            except Exception as exc:
                if "LockBusy" not in str(exc) or attempt >= self.WRITER_RETRY_ATTEMPTS:
                    raise
                logger.info(
                    "Tantivy writer lock busy; retrying",
                    extra={"attempt": attempt + 1, "delay_seconds": delay},
                )
                time.sleep(delay)
                delay = min(delay * 2, self.WRITER_RETRY_MAX_SECONDS)

        raise RuntimeError("unreachable: Tantivy writer retry loop exhausted")

    @staticmethod
    def _commit_and_merge(writer: tantivy.IndexWriter) -> None:
        """Commit, let the merges the commit scheduled finish, release the lock.

        Merges run on the writer's own threads. Dropping the writer right after
        ``commit()`` abandons them, so every write leaves one more segment
        behind and the index is never compacted. ``wait_merging_threads()``
        consumes the writer, which also releases Tantivy's writer lock.
        """
        writer.commit()
        writer.wait_merging_threads()

    def add_document(self, doc: IndexableDocument) -> None:
        """Add or update a document in the index."""
        with self._write_lock:
            writer = self._acquire_writer()

            writer.delete_documents("id", doc.id)

            writer.add_document(
                tantivy.Document(
                    id=doc.id,
                    title=doc.title,
                    content=doc.full_content,
                    path=doc.path,
                    author=doc.author,
                    tags=" ".join(doc.tags),
                    entities="\n".join(doc.entities),
                    source_url=doc.source_url,
                    updated_at=doc.updated_at,
                    expires_at=doc.expires_at,
                )
            )

            self._commit_and_merge(writer)
            # Reload to see changes immediately
            self.index.reload()

    def rebuild_from_docs(self, docs: Iterable[IndexableDocument]) -> None:
        """Clear the index and re-index *docs* in a single commit.

        Prefer this over calling ``clear()`` + ``add_document()`` in a loop to
        avoid O(n) writer acquisitions and commits.
        """
        with self._write_lock:
            writer = self._acquire_writer()
            writer.delete_all_documents()
            for doc in docs:
                writer.add_document(
                    tantivy.Document(
                        id=doc.id,
                        title=doc.title,
                        content=doc.full_content,
                        path=doc.path,
                        author=doc.author,
                        tags=" ".join(doc.tags),
                        entities="\n".join(doc.entities),
                        source_url=doc.source_url,
                        updated_at=doc.updated_at,
                        expires_at=doc.expires_at,
                    )
                )
            self._commit_and_merge(writer)
            self.index.reload()

    def remove_document(self, doc_id: str) -> None:
        """Remove a document from the index."""
        with self._write_lock:
            writer = self._acquire_writer()
            writer.delete_documents("id", doc_id)
            self._commit_and_merge(writer)
            # Reload to see changes immediately
            self.index.reload()

    def search(
        self,
        query: str,
        limit: int = 10,
        tags: list[str] | None = None,
        author: str | None = None,
        path_prefix: str | None = None,
        query_mode: Literal["syntax", "literal"] = "syntax",
        within_ids: Collection[str] | None = None,
    ) -> list[SearchResult]:
        """Search the index.

        Args:
            query: Search query
            limit: Maximum results
            tags: Filter by tags (AND)
            author: Filter by author
            path_prefix: Filter by path prefix
            query_mode: ``syntax`` for raw Tantivy syntax, ``literal`` for
                natural-language text that must be parser-safe
            within_ids: Restrict matching to these doc ids inside the query
                itself; BM25 scores are unchanged. An empty collection
                returns no results.

        Returns:
            List of search results
        """
        if within_ids is not None and not within_ids:
            return []
        self.index.reload()
        searcher = self.index.searcher()

        # Tags, author, and path_prefix are applied as post-filters below.
        # Including their values in the Tantivy query string is unsafe because
        # reserved characters like ``:`` and ``(`` are parsed as query syntax
        # rather than literal text (see GitHub #191 and #240).
        full_query = query if query_mode == "syntax" else _literalize_tantivy_query(query)

        # When filtering by tags, author, or path_prefix we may discard hits after
        # the fact, so request extra results to reduce the chance of returning
        # fewer than ``limit`` when matches do exist. Tantivy still caps this
        # at the number of documents in the index.
        effective_limit = limit * 5 if (tags or author or path_prefix) else limit

        try:
            parsed_query = self.index.parse_query(full_query, ["title", "content", "entities"])
            if within_ids is not None:
                scope = tantivy.Query.const_score_query(
                    tantivy.Query.term_set_query(self.schema, "id", list(within_ids)), 0.0
                )
                parsed_query = tantivy.Query.boolean_query(
                    [(tantivy.Occur.Must, parsed_query), (tantivy.Occur.Must, scope)]
                )
            results = searcher.search(parsed_query, effective_limit).hits
        except Exception as exc:
            # The analyzer can drop every token of literal input (a token longer
            # than its limit, such as a long CJK run): nothing to search for.
            if query_mode == "literal" and "Only excluding terms" in str(exc):
                logger.debug("Literal query has no searchable term: %r", query)
                return []
            logger.warning("Tantivy query parse/search failed: %s | query=%r", exc, full_query)
            return []

        search_results: list[SearchResult] = []
        for score, doc_address in results:
            doc = searcher.doc(doc_address)
            doc_path = doc.get_first("path")

            # Apply author filter
            if author is not None and str(doc.get_first("author") or "") != author:
                continue

            # Apply path prefix filter
            if path_prefix and not str(doc_path).startswith(path_prefix):
                continue

            # Apply tags filter (AND across requested tags).
            # Tags are stored as a single space-separated string via the
            # ``en_stem`` tokenizer; the stored field preserves the original
            # input, so we can compare tag values verbatim.
            if tags:
                doc_tags_raw = doc.get_first("tags") or ""
                doc_tag_set = set(str(doc_tags_raw).split())
                if not all(t in doc_tag_set for t in tags):
                    continue

            # Generate snippet from content
            content = doc.get_first("content") or ""
            snippet = self._generate_snippet(content, query)

            expires_at_str = doc.get_first("expires_at") or ""
            search_results.append(
                SearchResult(
                    id=doc.get_first("id") or "",
                    title=doc.get_first("title") or "",
                    snippet=snippet,
                    score=score,
                    path=str(doc_path),
                    source_url=doc.get_first("source_url") or "",
                    updated_at=doc.get_first("updated_at") or "",
                    is_stale=_compute_is_stale(expires_at_str),
                )
            )

            if len(search_results) >= limit:
                break

        return search_results

    def _generate_snippet(self, content: str, query: str, context_chars: int = 150) -> str:
        """Generate a snippet showing query terms in context."""
        return generate_snippet(content, query, context_chars)

    def count_docs(self) -> int:
        """Return the number of documents in the index."""
        self.index.reload()
        return self.index.searcher().num_docs

    def get_indexed_doc_ids(self) -> set[str]:
        """Return the set of doc_ids currently stored in the index."""
        try:
            self.index.reload()
            searcher = self.index.searcher()
            num = searcher.num_docs
            if num == 0:
                return set()
            # Match-all query via wildcard on the content field
            query = self.index.parse_query("*", ["content"])
            hits = searcher.search(query, num).hits
            ids: set[str] = set()
            for _score, doc_address in hits:
                doc = searcher.doc(doc_address)
                doc_id = doc.get_first("id")
                if doc_id:
                    ids.add(str(doc_id))
            return ids
        except Exception:
            logger.warning(
                "Tantivy get_indexed_doc_ids failed; treating index as empty (needs rebuild)",
                exc_info=True,
            )
            return set()

    def clear(self) -> None:
        """Clear the entire index."""
        with self._write_lock:
            writer = self._acquire_writer()
            writer.delete_all_documents()
            self._commit_and_merge(writer)
            self.index.reload()


def generate_snippet(content: str, query: str, context_chars: int = 150) -> str:
    """Generate a snippet showing query terms in context.

    Shared by ``SearchEngine`` and ``lithos_retrieve`` to guarantee
    identical snippet output for the same (content, query) pair.
    """
    terms = re.findall(r"\w+", query.lower())
    content_lower = content.lower()

    best_pos = len(content)
    for term in terms:
        pos = content_lower.find(term)
        if 0 <= pos < best_pos:
            best_pos = pos

    if best_pos == len(content):
        return content[: context_chars * 2] + "..." if len(content) > context_chars * 2 else content

    start = max(0, best_pos - context_chars)
    end = min(len(content), best_pos + context_chars)

    snippet = content[start:end]
    if start > 0:
        snippet = "..." + snippet
    if end < len(content):
        snippet = snippet + "..."

    return snippet


def _query_rows(
    results: chromadb.QueryResult,
) -> Iterable[tuple[Mapping[str, object] | None, str, float]]:
    """``(metadata, chunk text, distance)`` rows of a single-embedding Chroma query.

    A row's metadata can be ``None``: see :func:`_rows_with_metadata`.
    """
    if not results["ids"] or not results["ids"][0]:
        return []
    metadatas = results["metadatas"][0] if results["metadatas"] else None
    documents = results["documents"][0] if results["documents"] else None
    distances = results["distances"][0] if results["distances"] else None
    return [
        (
            metadatas[i] if metadatas else {},
            documents[i] if documents else "",
            distances[i] if distances else 1.0,
        )
        for i in range(len(results["ids"][0]))
    ]


def _rows_with_metadata(
    rows: Iterable[tuple[Mapping[str, object] | None, str, float]],
) -> Iterator[tuple[Mapping[str, object], str, float]]:
    """The rows that carry a document id.

    Chroma can return a chunk that was replaced while the query ran without
    its metadata. Skipping that row loses one candidate; reading it failed the
    whole search.
    """
    for metadata, document, distance in rows:
        if metadata and metadata.get("doc_id"):
            yield metadata, document, distance
        else:
            logger.debug("Semantic search: skipping a Chroma row without metadata")


# Read once at import: tests replace ``SentenceTransformer`` with a mock.
_HUB_ORGANIZATION = SentenceTransformer.default_huggingface_organization


def canonical_model_name(name: str) -> str:
    """The model sentence-transformers loads for *name*.

    The library reads a bare hub name as one of its own organisation's models,
    so ``all-MiniLM-L6-v2`` and ``sentence-transformers/all-MiniLM-L6-v2`` are
    one model. This applies the same rule, so that two spellings of one model
    compare equal. A local path, a name with an organisation and a plain
    transformers model are left as they are, as the library leaves them.
    """
    if (
        _HUB_ORGANIZATION is None
        or "/" in name
        or os.path.exists(name)
        or name.lower() in ORIGINAL_TRANSFORMER_MODELS
    ):
        return name
    return f"{_HUB_ORGANIZATION}/{name}"


def _chroma_client_settings() -> ChromaSettings:
    """Settings for every Chroma client Lithos opens.

    Chroma sends anonymized usage events (client start, collection add, query,
    delete) to PostHog unless told not to. Lithos keeps everything local, so
    telemetry is off. Chroma refuses a second client on the same path with
    different settings in one process, so every client uses these.
    """
    return ChromaSettings(anonymized_telemetry=False)


class ChromaIndex:
    """ChromaDB semantic search index."""

    def __init__(
        self,
        chroma_path: Path,
        model_name: str = "all-MiniLM-L6-v2",
        device: str = "auto",
    ):
        """Initialize ChromaDB index.

        Args:
            chroma_path: Path to store ChromaDB data
            model_name: Sentence transformer model name
            device: Device passed to SentenceTransformer. ``"auto"`` lets
                sentence-transformers pick (CUDA if available, else CPU);
                any other value (``"cpu"``, ``"cuda"``, ``"cuda:0"``, …) is
                forwarded verbatim. Tests force ``"cpu"`` to keep the GPU
                idle across function-scoped fixture rebuilds (issue #272).
        """
        self.chroma_path = chroma_path
        self.model_name = model_name
        self.device = device
        self._client: ClientAPI | None = None
        self._collection: chromadb.Collection | None = None
        self._model: SentenceTransformer | None = None
        self._model_lock: asyncio.Lock | None = None
        self._sync_model_lock = threading.Lock()

    @property
    def _model_marker_path(self) -> Path:
        return self.chroma_path / ".embedding_model"

    def recorded_model(self) -> str | None:
        """Name of the model this store's vectors were built with, or None if unrecorded."""
        try:
            return self._model_marker_path.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def _record_model(self) -> None:
        # Replaced whole: a marker cut short by a crash would read as
        # unrecorded, and the store would be adopted under any model.
        self.chroma_path.mkdir(parents=True, exist_ok=True)
        pending = self._model_marker_path.with_suffix(".tmp")
        pending.write_text(self.model_name, encoding="utf-8")
        os.replace(pending, self._model_marker_path)

    def check_model(self) -> None:
        """Refuse a store whose vectors were built with another embedding model.

        Names are compared as the library resolves them
        (:func:`canonical_model_name`), so two spellings of one model match. A
        store with no recorded model passes; see :meth:`adopt_model`.

        Raises:
            EmbeddingModelMismatchError: The recorded model is not ``model_name``.
        """
        recorded = self.recorded_model()
        if recorded is not None and canonical_model_name(recorded) != canonical_model_name(
            self.model_name
        ):
            raise EmbeddingModelMismatchError(
                recorded=recorded, configured=self.model_name, store_path=self.chroma_path
            )

    def adopt_model(self) -> None:
        """Record the configured model on a store that has none recorded.

        Such a store is new, or was built before the marker existed. Call this
        only once the model has loaded: a name that cannot be loaded must not
        become the recorded model of the index. A store that cannot be written
        to stays unrecorded and is used all the same.

        A store that already holds vectors is taken on trust, with a warning:
        nothing says which model built them.
        """
        if self.recorded_model() is not None:
            return
        chunks = self.count_chunks()
        try:
            self._record_model()
        except OSError as exc:
            logger.warning(
                "Could not record the embedding model of the semantic index at %s: %s",
                self.chroma_path,
                exc,
            )
            return
        if chunks:
            logger.warning(
                "The semantic index at %s holds %d chunks and no record of the embedding "
                "model that built them; it is now recorded as built with %r. If it was "
                "built with another model, rebuild it: `lithos reindex --clear`.",
                self.chroma_path,
                chunks,
                self.model_name,
            )
        else:
            logger.info("Semantic index records its embedding model: %s", self.model_name)

    def _load_model_sync(self) -> SentenceTransformer:
        """Load the embedding model exactly once across sync and async callers."""
        with self._sync_model_lock:
            if self._model is None:
                # ``"auto"`` preserves the historical behaviour (let
                # sentence-transformers pick CUDA when available, else CPU).
                # Any explicit value is forwarded verbatim — including
                # ``"cpu"`` for tests, per issue #272.
                if self.device == "auto":
                    self._model = SentenceTransformer(self.model_name)
                else:
                    self._model = SentenceTransformer(self.model_name, device=self.device)
            return self._model

    @property
    def model(self) -> SentenceTransformer:
        """Get embedding model, loading if needed (synchronous, for backward compatibility)."""
        return self._load_model_sync()

    async def ensure_model_loaded(self) -> None:
        """Ensure the embedding model is loaded, using a thread pool to avoid blocking."""
        # Lazily create the lock (safe: asyncio is single-threaded)
        if self._model_lock is None:
            self._model_lock = asyncio.Lock()
        async with self._model_lock:
            if self._model is None:
                await asyncio.to_thread(self._load_model_sync)

    def probe_store(self, timeout_seconds: float = 10.0) -> tuple[bool, str | None]:
        """Validate that the persisted Chroma store can be opened safely.

        The probe runs in a subprocess so a corrupted Chroma store cannot take
        down the active server process.
        """
        probe = """
import os
import chromadb
from chromadb.config import Settings

path = os.environ["LITHOS_CHROMA_PATH"]
client = chromadb.PersistentClient(path=path, settings=Settings(anonymized_telemetry=False))
collection = client.get_or_create_collection(
    name="knowledge",
    metadata={"hnsw:space": "cosine"},
)
collection.count()
"""
        env = os.environ.copy()
        env["LITHOS_CHROMA_PATH"] = str(self.chroma_path)
        try:
            completed = subprocess.run(
                [sys.executable, "-c", probe],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return False, f"probe timed out after {timeout_seconds:.1f}s"
        except Exception as exc:
            return False, f"probe failed to start: {exc}"

        if completed.returncode == 0:
            return True, None

        details = (completed.stderr or completed.stdout or "").strip()
        if details:
            details = details.splitlines()[-1]
        else:
            details = f"probe exited with code {completed.returncode}"
        return False, details

    def quarantine_store(self) -> Path | None:
        """Move an unreadable Chroma store aside and create a clean directory.

        Any in-process Chroma client is released first so that open file handles
        do not block the rename (notably on Windows) and so that subsequent
        access cannot keep operating against the now-renamed directory through a
        stale client reference.
        """
        if self._client is not None or self._collection is not None:
            logger.warning(
                "quarantine_store called while a Chroma client was still open; "
                "releasing it before renaming the store",
            )
        self._collection = None
        self._client = None
        # Force collection of any lingering chromadb internals (sqlite handles,
        # hnsw memory maps) before the rename so the directory is not held open.
        gc.collect()

        backup_path: Path | None = None
        if self.chroma_path.exists():
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            backup_path = self.chroma_path.with_name(f"{self.chroma_path.name}.corrupt-{timestamp}")
            suffix = 1
            while backup_path.exists():
                backup_path = self.chroma_path.with_name(
                    f"{self.chroma_path.name}.corrupt-{timestamp}-{suffix}"
                )
                suffix += 1
            self.chroma_path.rename(backup_path)

        self.chroma_path.mkdir(parents=True, exist_ok=True)
        return backup_path

    def health_check(self) -> None:
        """Cheap liveness probe of the embedding model.

        Asserts the model is loaded and exposes its expected attributes.
        Does **not** run a fresh ``encode`` — earlier this method invoked
        ``self.model.encode(["health check"])`` on every probe, which
        Docker HEALTHCHECKs and load-balancer liveness checks called every
        few seconds. Cold starts also paid the full model load. (#198)

        Raises ``RuntimeError`` if the model has not been loaded.
        """
        if self._model is None:
            raise RuntimeError("embedding model not loaded")
        # ``get_embedding_dimension`` is an O(1) attribute read on the loaded
        # model — exercises that the model is structurally usable without
        # doing any tensor work. (Renamed from ``get_sentence_embedding_dimension``
        # in sentence-transformers 5.4; the old name logs a FutureWarning on
        # every health probe and will be removed.)
        if self._model.get_embedding_dimension() is None:
            raise RuntimeError("embedding model has no sentence-embedding dimension")

    @property
    def client(self) -> ClientAPI:
        """Get ChromaDB client."""
        if self._client is None:
            self.chroma_path.mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(
                path=str(self.chroma_path), settings=_chroma_client_settings()
            )
        return self._client

    @property
    def collection(self) -> chromadb.Collection:
        """Get or create collection."""
        if self._collection is None:
            self._collection = self._open_collection()
        return self._collection

    def _open_collection(self) -> chromadb.Collection:
        return self.client.get_or_create_collection(  # type: ignore[return-value]
            name="knowledge",
            metadata={"hnsw:space": "cosine"},
        )

    def _chunk_id(self, doc_id: str, chunk_index: int) -> str:
        """Generate unique ID for a chunk."""
        return f"{doc_id}__chunk_{chunk_index}"

    @staticmethod
    def _chunk_doc_id(chunk_id: str) -> str:
        """Inverse of :meth:`_chunk_id`: the doc id a chunk belongs to."""
        return chunk_id.rpartition("__chunk_")[0]

    def add_document(
        self,
        doc: IndexableDocument,
        chunk_size: int = 500,
        chunk_max: int = 1000,
    ) -> int:
        """Add or update a document in the index.

        Args:
            doc: Document to add
            chunk_size: Target chunk size
            chunk_max: Maximum chunk size

        Returns:
            Number of chunks created
        """
        # Remove existing chunks for this document
        self.remove_document(doc.id)

        # Chunk the content. Chroma uses a plain title prefix (no leading
        # ``#``) to match the form the embedding model was tuned on; Tantivy
        # stores ``full_content`` with the ``# `` heading.
        full_text = f"{doc.title}\n\n{doc.content}"
        chunks = chunk_text(full_text, chunk_size, chunk_max)

        if not chunks:
            return 0

        # Generate embeddings
        embeddings = self.model.encode(chunks, show_progress_bar=False).tolist()

        # Prepare data for ChromaDB
        ids = [self._chunk_id(doc.id, i) for i in range(len(chunks))]
        metadatas: list[chromadb.Metadata] = [
            {
                "doc_id": doc.id,
                "chunk_index": i,
                "title": doc.title,
                "path": doc.path,
                "author": doc.author,
                "tags": ",".join(doc.tags),
                "source_url": doc.source_url,
                "updated_at": doc.updated_at,
                "expires_at": doc.expires_at,
            }
            for i in range(len(chunks))
        ]

        self.collection.add(
            ids=ids,
            embeddings=embeddings,
            documents=chunks,
            metadatas=metadatas,
        )

        return len(chunks)

    def remove_document(self, doc_id: str) -> None:
        """Remove all chunks for a document."""
        # Query for all chunks with this doc_id
        try:
            results = self.collection.get(
                where={"doc_id": doc_id},
                include=[],
            )
            if results["ids"]:
                self.collection.delete(ids=results["ids"])
        except Exception:
            pass

    def search(
        self,
        query: str,
        limit: int = 10,
        threshold: float = 0.5,
        tags: list[str] | None = None,
        author: str | None = None,
        path_prefix: str | None = None,
        within_ids: Collection[str] | None = None,
    ) -> list[SemanticResult]:
        """Semantic search.

        Args:
            query: Natural language query
            limit: Maximum results
            threshold: Minimum similarity (0-1)
            tags: Filter by tags
            author: Filter by author (exact match)
            path_prefix: Filter by path prefix
            within_ids: Rank only these doc ids, exactly as if the collection
                held nothing else; the strategy is chosen by scope size (see
                :data:`SCOPE_DIRECT_MAX_DOCS`). An empty scope returns no
                results.

        Returns:
            List of semantic results (deduplicated by document)
        """
        scope: set[str] | None = None if within_ids is None else set(within_ids)
        if scope is not None and not scope:
            return []

        query_embedding = self.model.encode([query], show_progress_bar=False).tolist()[0]
        filters = (limit, threshold, tags, author, path_prefix, scope)

        if scope is not None and len(scope) <= SCOPE_DIRECT_MAX_DOCS:
            where: chromadb.Where = {"doc_id": {"$in": sorted(scope)}}
            chunk_ids = self.collection.get(where=where, include=[])["ids"]
            if len(chunk_ids) <= SCOPE_DIRECT_MAX_CHUNKS:
                rows = self._rank_chunks(
                    query_embedding, chunk_ids, limit, cut=not (tags or author or path_prefix)
                )
                return self._collect(rows, *filters)

        # Over-fetch chunks: several can belong to one document.
        pool = limit * 3
        while True:
            results = self._query(query_embedding, pool)
            semantic_results = self._collect(_query_rows(results), *filters)
            if scope is None or len(semantic_results) >= limit:
                return semantic_results
            distances = results["distances"][0] if results["distances"] else []
            if len(distances) < pool:  # the pool already holds the whole collection
                return semantic_results
            # HNSW is approximate, so a tail below the threshold does not prove
            # no scoped chunk qualifies; only the scoped query can settle it.
            tail_below = bool(distances) and 1.0 - distances[-1] < threshold
            pool *= _SCOPE_WIDEN_FACTOR
            if len(scope) <= SCOPE_PREFILTER_MAX_IDS:
                if tail_below or pool > _SCOPE_UNFILTERED_POOL_MAX:
                    where = {"doc_id": {"$in": sorted(scope)}}
                    results = self._query(query_embedding, limit * 3, where)
                    return self._collect(_query_rows(results), *filters)
            elif tail_below:
                return semantic_results

    def _query(
        self, embedding: list[float], n_results: int, where: chromadb.Where | None = None
    ) -> chromadb.QueryResult:
        query_kwargs: dict = {
            "query_embeddings": [embedding],
            "n_results": n_results,
            "include": ["documents", "metadatas", "distances"],
        }
        if where is not None:
            query_kwargs["where"] = where
        return self.collection.query(**query_kwargs)

    def _rank_chunks(
        self,
        embedding: list[float],
        chunk_ids: list[str],
        limit: int,
        *,
        cut: bool,
    ) -> list[tuple[Mapping[str, object] | None, str, float]]:
        """Exact cosine ranking of ``chunk_ids``: each doc's best chunk, nearest first.

        ``cut`` keeps only the top ``limit`` docs; pass False when metadata filters
        applied afterwards can still drop some. A chunk replaced since
        ``chunk_ids`` were listed may be gone, or come back without metadata:
        it is skipped, and with ``cut`` the next ranked doc takes its place.
        """
        if not chunk_ids:
            return []
        stored = self.collection.get(ids=chunk_ids, include=["embeddings"])
        if not stored["ids"]:
            return []
        vectors = np.asarray(stored["embeddings"], dtype=np.float32)
        query_vector = np.asarray(embedding, dtype=np.float32)
        norms = np.linalg.norm(vectors, axis=1) * np.linalg.norm(query_vector)
        similarities = (vectors @ query_vector) / np.maximum(norms, 1e-12)

        best: dict[str, tuple[float, str]] = {}
        for chunk_id, similarity in zip(stored["ids"], similarities.tolist(), strict=True):
            doc_id = self._chunk_doc_id(chunk_id)
            if similarity > best.get(doc_id, (-2.0, ""))[0]:
                best[doc_id] = (similarity, chunk_id)
        ranked = sorted(best.values(), reverse=True)

        found: list[tuple[Mapping[str, object] | None, str, float]] = []
        start, batch = 0, (limit if cut else len(ranked))
        while start < len(ranked) and batch > 0:
            found.extend(self._ranked_rows(ranked[start : start + batch]))
            start += batch
            # Only a cut ranking refills the gaps a lost chunk left.
            batch = limit - len(found) if cut else 0
        return found

    def _ranked_rows(
        self, ranked: list[tuple[float, str]]
    ) -> list[tuple[Mapping[str, object] | None, str, float]]:
        """``(metadata, chunk text, distance)`` rows for ``(similarity, chunk id)``
        pairs, in order, leaving out a chunk that is gone or has no metadata."""
        detail = self.collection.get(
            ids=[chunk_id for _, chunk_id in ranked], include=["metadatas", "documents"]
        )
        ids = detail["ids"]
        metadatas = detail["metadatas"] or [None] * len(ids)
        documents = detail["documents"] or [""] * len(ids)
        rows = dict(zip(ids, zip(metadatas, documents, strict=True), strict=True))
        return [
            (metadata, document, 1.0 - similarity)
            for similarity, chunk_id in ranked
            for metadata, document in [rows.get(chunk_id, (None, ""))]
            if metadata and metadata.get("doc_id")
        ]

    def _collect(
        self,
        rows: Iterable[tuple[Mapping[str, object] | None, str, float]],
        limit: int,
        threshold: float,
        tags: list[str] | None,
        author: str | None,
        path_prefix: str | None,
        scope: set[str] | None,
    ) -> list[SemanticResult]:
        """Turn ``(metadata, chunk text, distance)`` rows, nearest first, into
        per-document hits passing every filter."""
        seen_docs: set[str] = set()
        semantic_results: list[SemanticResult] = []

        for metadata, document, distance in _rows_with_metadata(rows):
            doc_id = str(metadata["doc_id"])

            # Skip if already seen this document
            if doc_id in seen_docs:
                continue

            if scope is not None and doc_id not in scope:
                continue

            # Calculate similarity from distance (cosine distance to similarity)
            similarity = 1.0 - distance

            # Apply threshold
            if similarity < threshold:
                continue

            # Apply tag filter
            if tags:
                doc_tags = str(metadata.get("tags", "")).split(",")
                if not all(t in doc_tags for t in tags):
                    continue

            # Apply author filter
            if author and str(metadata.get("author", "")) != author:
                continue

            # Apply path prefix filter
            if path_prefix and not str(metadata.get("path", "")).startswith(path_prefix):
                continue

            seen_docs.add(doc_id)
            expires_at_str = str(metadata.get("expires_at", ""))
            semantic_results.append(
                SemanticResult(
                    id=doc_id,
                    title=str(metadata.get("title", "")),
                    snippet=document or "",
                    similarity=similarity,
                    path=str(metadata.get("path", "")),
                    source_url=str(metadata.get("source_url", "")),
                    updated_at=str(metadata.get("updated_at", "")),
                    is_stale=_compute_is_stale(expires_at_str),
                )
            )

            if len(semantic_results) >= limit:
                break

        return semantic_results

    def get_indexed_doc_ids(self) -> set[str]:
        """Return the set of unique doc_ids present in the collection."""
        try:
            result = self.collection.get(include=["metadatas"])
            metadatas = result.get("metadatas") or []
            return {str(m["doc_id"]) for m in metadatas if m and "doc_id" in m}
        except Exception:
            logger.warning(
                "ChromaDB get_indexed_doc_ids failed; treating index as empty (needs rebuild)",
                exc_info=True,
            )
            return set()

    def clear(self) -> None:
        """Clear the entire collection.

        An emptied store belongs to whichever model fills it next, so it is
        re-recorded under the configured one. This is how an explicit rebuild
        moves an index to a new embedding model.

        A store that cannot be emptied raises, and keeps the model it has: a
        rebuild that went on would leave old vectors under the new model.
        """
        # Opened first, so that a delete that fails is never "nothing to delete".
        self._open_collection()
        self.client.delete_collection("knowledge")
        self._collection = None
        self._record_model()

    def count_chunks(self) -> int:
        """Get total number of chunks."""
        return self.collection.count()


class SearchEngine:
    """Combined search engine with full-text and semantic search."""

    def __init__(
        self,
        config: LithosConfig | None = None,
        *,
        ft_backend: TantivyIndex | None = None,
        semantic_backend: ChromaIndex | None = None,
    ):
        """Initialize search engine.

        Internal constructor: prefer :meth:`create` so the embedding model is
        loaded eagerly and callers never observe a half-initialised engine.

        Args:
            config: Configuration. Uses global config if not provided.
            ft_backend: Pre-built full-text backend. When supplied, the engine
                adopts it without lazy-init. Tests use this to inject fakes
                that simulate backend failures without reaching into engine
                internals (issue #264).
            semantic_backend: Pre-built semantic backend. Same contract as
                ``ft_backend``.
        """
        self._config = config
        self._tantivy_idx: TantivyIndex | None = ft_backend
        self._chroma_idx: ChromaIndex | None = semantic_backend
        self._semantic_probe_lock = threading.Lock()
        self._semantic_store_checked = False
        self._semantic_store_healthy = True
        self._semantic_store_error: str | None = None

    @classmethod
    async def create(
        cls,
        config: LithosConfig | None = None,
        *,
        ft_backend: TantivyIndex | None = None,
        semantic_backend: ChromaIndex | None = None,
        check_embedding_model: bool = True,
    ) -> SearchEngine:
        """Construct a fully-initialised :class:`SearchEngine`.

        Opens both backends and awaits the embedding-model load before
        returning, so no caller ever observes an unloaded engine. A corrupt
        Chroma store is quarantined and replaced with a fresh one (preserving
        the behaviour of :meth:`ensure_semantic_backend_healthy`). Failure of
        the embedding-model load propagates to the caller.

        ``ft_backend`` / ``semantic_backend`` forward to the constructor —
        see :meth:`__init__` for the contract.

        A semantic index built with another embedding model than the configured
        one raises :class:`~lithos.errors.EmbeddingModelMismatchError` before the
        model is loaded. ``check_embedding_model=False`` is for a caller that is
        about to clear the index (``lithos reindex --clear``, a server started
        with ``index.rebuild_on_start``): the clear re-records it under the
        configured model.
        """
        engine = cls(config=config, ft_backend=ft_backend, semantic_backend=semantic_backend)

        # Open the Tantivy index (triggers schema-version check / rebuild).
        _ = engine._tantivy

        # Probe the persisted Chroma store; quarantine it if unreadable.
        engine.ensure_semantic_backend_healthy()

        # Open the Chroma client/collection so the first query does not pay
        # the open cost. Skip when the store is unhealthy — semantic search
        # will surface the error through the standard backend path.
        if engine._semantic_store_healthy:
            if check_embedding_model:
                engine._chroma.check_model()
            _ = engine._chroma.collection

        # Eagerly load the embedding model. Failure propagates so callers
        # see a clear error rather than a silently-degraded engine.
        await engine._chroma.ensure_model_loaded()

        # Not for a caller that is about to clear the index: the clear records
        # the model when it succeeds, and when it fails the old vectors must
        # not be left labelled with the new model.
        if engine._semantic_store_healthy and check_embedding_model:
            engine._chroma.adopt_model()

        return engine

    @property
    def config(self) -> LithosConfig:
        return self._config or get_config()

    @property
    def _tantivy(self) -> TantivyIndex:
        """Internal: Tantivy backend. Lazy-init for tests that bypass create()."""
        if self._tantivy_idx is None:
            self._tantivy_idx = TantivyIndex(self.config.storage.tantivy_path)
            self._tantivy_idx.open_or_create()
        return self._tantivy_idx

    @property
    def _chroma(self) -> ChromaIndex:
        """Internal: Chroma backend. Lazy-init for tests that bypass create()."""
        if self._chroma_idx is None:
            self._chroma_idx = ChromaIndex(
                self.config.storage.chroma_path,
                self.config.search.embedding_model,
                device=self.config.search.device,
            )
        return self._chroma_idx

    # ------------------------------------------------------------------
    # Public diagnostic surface (issue #264)
    # ------------------------------------------------------------------

    def is_semantic_model_loaded(self) -> bool:
        """Return ``True`` when the semantic backend's embedding model is loaded.

        ``SearchEngine.create`` awaits the model load before returning, so
        this is the contract observability point: after ``create()`` it
        must be ``True``. Tests assert this without reaching into backend
        internals (issue #264).
        """
        return self._chroma._model is not None

    @property
    def chroma_store_path(self) -> Path:
        """Filesystem path of the persisted Chroma store.

        Exposed for corruption / recovery tests that need to write marker
        files into the store directory. Read-only on the public surface
        (issue #264).
        """
        return self._chroma.chroma_path

    def mark_needs_rebuild(self, flag: bool) -> None:
        """Set the full-text backend's ``needs_rebuild`` flag.

        Used by tests and operations tooling that want to force a
        reconcile rebuild without recreating the index from scratch
        (issue #264). The flag is read back via :meth:`needs_initial_rebuild`.
        """
        self._tantivy.needs_rebuild = flag

    def ensure_semantic_backend_healthy(self) -> tuple[bool, Path | None]:
        """Repair a corrupted Chroma store before touching it in-process."""
        if self._semantic_store_checked:
            return self._semantic_store_healthy, None

        with self._semantic_probe_lock:
            if self._semantic_store_checked:
                return self._semantic_store_healthy, None

            healthy, error = self._chroma.probe_store()
            backup_path: Path | None = None

            if not healthy:
                logger.warning("Chroma store probe failed: %s", error)
                backup_path = self._chroma.quarantine_store()
                healthy, error = self._chroma.probe_store()
                if healthy:
                    logger.warning(
                        "Quarantined unreadable Chroma store%s and created a clean replacement",
                        f" at {backup_path}" if backup_path else "",
                    )
                else:
                    logger.error("Fresh Chroma store probe failed after quarantine: %s", error)

            self._semantic_store_checked = True
            self._semantic_store_healthy = healthy
            self._semantic_store_error = error
            return healthy, backup_path

    @traced("lithos.search.index")
    def index(self, doc: IndexableDocument) -> int:
        """Index an :class:`IndexableDocument` in both backends.

        Partial failures (one backend succeeds) are logged as warnings.
        If *both* backends fail the operation is considered a total failure and
        ``IndexingError`` is raised.

        Returns:
            Number of chunks created for semantic search.

        Raises:
            IndexingError: If every backend failed to index the document.
        """
        errors: dict[str, Exception] = {}

        try:
            self._tantivy.add_document(doc)
        except Exception as exc:
            logger.warning("Full-text indexing failed for doc %s: %s", doc.id, exc)
            lithos_metrics.fts_index_dropped.add(
                1, {"operation": "index", "reason": type(exc).__name__}
            )
            errors["tantivy"] = exc

        chunks = 0
        healthy, _ = self.ensure_semantic_backend_healthy()
        if healthy:
            try:
                chunks = self._chroma.add_document(
                    doc,
                    self.config.search.chunk_size,
                    self.config.search.chunk_max,
                )
            except Exception as exc:
                logger.warning("Semantic indexing failed for doc %s: %s", doc.id, exc)
                errors["chroma"] = exc
        else:
            logger.warning(
                "Skipping semantic indexing for doc %s because the Chroma store is unhealthy: %s",
                doc.id,
                self._semantic_store_error,
            )
            errors["chroma"] = RuntimeError(
                self._semantic_store_error or "semantic backend unavailable"
            )

        if len(errors) == 2:
            raise IndexingError(
                f"All backends failed to index document {doc.id!r}",
                errors,
            )

        logger.debug(
            "index: doc_id=%s chunks=%d backends_failed=%d",
            doc.id,
            chunks,
            len(errors),
            extra={"doc_id": doc.id, "chunks": chunks, "backends_failed": len(errors)},
        )
        return chunks

    @traced("lithos.search.remove")
    def remove(self, doc_id: str) -> None:
        """Remove a document from both search engines.

        Partial failures (one backend succeeds) are logged as warnings.
        If *both* backends fail, ``IndexingError`` is raised.

        Raises:
            IndexingError: If every backend failed to remove the document.
        """
        errors: dict[str, Exception] = {}

        try:
            self._tantivy.remove_document(doc_id)
        except Exception as exc:
            logger.warning("Full-text removal failed for doc %s: %s", doc_id, exc)
            lithos_metrics.fts_index_dropped.add(
                1, {"operation": "remove", "reason": type(exc).__name__}
            )
            errors["tantivy"] = exc

        healthy, _ = self.ensure_semantic_backend_healthy()
        if healthy:
            try:
                self._chroma.remove_document(doc_id)
            except Exception as exc:
                logger.warning("Semantic removal failed for doc %s: %s", doc_id, exc)
                errors["chroma"] = exc
        else:
            logger.warning(
                "Skipping semantic removal for doc %s because the Chroma store is unhealthy: %s",
                doc_id,
                self._semantic_store_error,
            )
            errors["chroma"] = RuntimeError(
                self._semantic_store_error or "semantic backend unavailable"
            )

        if len(errors) == 2:
            raise IndexingError(
                f"All backends failed to remove document {doc_id!r}",
                errors,
            )

    @traced("lithos.search.fulltext")
    def full_text_search(
        self,
        query: str,
        limit: int = 10,
        tags: list[str] | None = None,
        author: str | None = None,
        path_prefix: str | None = None,
        query_mode: Literal["syntax", "literal"] = "syntax",
        within_ids: Collection[str] | None = None,
    ) -> list[SearchResult]:
        """Full-text search using Tantivy.

        ``query_mode="syntax"`` preserves the historical explicit Tantivy
        query syntax contract. ``query_mode="literal"`` hardens natural-
        language callers by escaping parser metacharacters before execution.
        ``within_ids`` restricts matching to those doc ids (see
        :meth:`TantivyIndex.search`).

        Raises:
            SearchBackendError: If the Tantivy backend raises an exception.
                An empty result list means *no documents matched*; this error
                means the query could not be executed at all.
        """
        start = time.perf_counter()
        success = True
        try:
            results = self._tantivy.search(
                query=query,
                limit=limit,
                tags=tags,
                author=author,
                path_prefix=path_prefix,
                query_mode=query_mode,
                within_ids=within_ids,
            )
            logger.debug(
                "full_text_search: query_len=%d limit=%d query_mode=%s result_count=%d",
                len(query),
                limit,
                query_mode,
                len(results),
                extra={
                    "query_len": len(query),
                    "limit": limit,
                    "query_mode": query_mode,
                    "result_count": len(results),
                },
            )
            return results
        except Exception as exc:
            success = False
            logger.error("Full-text search failed: %s", exc)
            raise SearchBackendError(
                "Full-text search backend (tantivy) failed",
                {"tantivy": exc},
            ) from exc
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            lithos_metrics.search_ops.add(1, {"type": "fulltext"})
            lithos_metrics.search_duration.record(
                elapsed_ms, {"type": "fulltext", "success": success}
            )

    @traced("lithos.search.semantic")
    def semantic_search(
        self,
        query: str,
        limit: int = 10,
        threshold: float | None = None,
        tags: list[str] | None = None,
        author: str | None = None,
        path_prefix: str | None = None,
        within_ids: Collection[str] | None = None,
    ) -> list[SemanticResult]:
        """Semantic search using ChromaDB.

        Args:
            query: Natural language query
            limit: Maximum results
            threshold: Minimum similarity 0-1 (default: config value)
            tags: Filter by tags (AND)
            author: Filter by author
            path_prefix: Filter by path prefix
            within_ids: Restrict ranking to these doc ids (see
                :meth:`ChromaIndex.search`)

        Raises:
            SearchBackendError: If the ChromaDB backend raises an exception.
                An empty result list means *no documents matched*; this error
                means the query could not be executed at all.
        """
        if threshold is None:
            threshold = self.config.search.semantic_threshold
        start = time.perf_counter()
        success = True
        try:
            healthy, _ = self.ensure_semantic_backend_healthy()
            if not healthy:
                raise SearchBackendError(
                    "Semantic search backend (chroma) is unavailable",
                    {
                        "chroma": RuntimeError(
                            self._semantic_store_error or "semantic backend unavailable"
                        )
                    },
                )
            results = self._chroma.search(
                query=query,
                limit=limit,
                threshold=threshold,
                tags=tags,
                author=author,
                path_prefix=path_prefix,
                within_ids=within_ids,
            )
            logger.debug(
                "semantic_search: query_len=%d limit=%d threshold=%.2f result_count=%d",
                len(query),
                limit,
                threshold,
                len(results),
                extra={
                    "query_len": len(query),
                    "limit": limit,
                    "threshold": threshold,
                    "result_count": len(results),
                },
            )
            return results
        except Exception as exc:
            success = False
            logger.error("Semantic search failed: %s", exc)
            raise SearchBackendError(
                "Semantic search backend (chroma) failed",
                {"chroma": exc},
            ) from exc
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            lithos_metrics.search_ops.add(1, {"type": "semantic"})
            lithos_metrics.search_duration.record(
                elapsed_ms, {"type": "semantic", "success": success}
            )

    @traced("lithos.search.hybrid")
    def hybrid_search(
        self,
        query: str,
        limit: int = 10,
        threshold: float | None = None,
        tags: list[str] | None = None,
        author: str | None = None,
        path_prefix: str | None = None,
        within_ids: Collection[str] | None = None,
    ) -> list[SearchResult]:
        """Hybrid search combining full-text (Tantivy) and semantic (ChromaDB) via RRF.

        Calls both backends, extracts ranked doc ID lists, merges them with
        Reciprocal Rank Fusion (k=60), and returns SearchResult objects sorted
        by RRF score descending. ``within_ids`` scopes both backends.

        Raises:
            SearchBackendError: If every backend fails.  A single-backend failure
                is tolerated and logged — the other backend's results are returned.
        """
        start = time.perf_counter()
        success = True
        try:
            ft_results: list[SearchResult] = []
            sem_results: list[SemanticResult] = []
            ft_failed = False
            sem_failed = False

            try:
                ft_results = self._tantivy.search(
                    query=query,
                    limit=limit,
                    tags=tags,
                    author=author,
                    path_prefix=path_prefix,
                    query_mode="literal",
                    within_ids=within_ids,
                )
            except Exception as exc:
                logger.warning("Hybrid search: full-text backend failed: %s", exc)
                ft_failed = True

            healthy, _ = self.ensure_semantic_backend_healthy()
            if healthy:
                try:
                    sem_results = self._chroma.search(
                        query=query,
                        limit=limit,
                        threshold=threshold
                        if threshold is not None
                        else self.config.search.semantic_threshold,
                        tags=tags,
                        author=author,
                        path_prefix=path_prefix,
                        within_ids=within_ids,
                    )
                except Exception as exc:
                    logger.warning("Hybrid search: semantic backend failed: %s", exc)
                    sem_failed = True
            else:
                logger.warning(
                    "Hybrid search: semantic backend unavailable, falling back to full-text only: %s",
                    self._semantic_store_error,
                )
                sem_failed = True

            if ft_failed and sem_failed:
                raise SearchBackendError(
                    "All backends failed during hybrid search",
                    {},
                )

            ft_ids = [r.id for r in ft_results]
            sem_ids = [r.id for r in sem_results]

            rrf_scores = reciprocal_rank_fusion([ft_ids, sem_ids])

            # Build lookup maps for merging
            ft_by_id = {r.id: r for r in ft_results}
            sem_by_id = {r.id: r for r in sem_results}

            merged: list[SearchResult] = []
            for doc_id, rrf_score in sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True):
                if doc_id in ft_by_id:
                    r = ft_by_id[doc_id]
                    merged.append(
                        SearchResult(
                            id=r.id,
                            title=r.title,
                            snippet=r.snippet,
                            score=rrf_score,
                            path=r.path,
                            source_url=r.source_url,
                            updated_at=r.updated_at,
                            is_stale=r.is_stale,
                        )
                    )
                else:
                    s = sem_by_id[doc_id]
                    merged.append(
                        SearchResult(
                            id=s.id,
                            title=s.title,
                            snippet=s.snippet,
                            score=rrf_score,
                            path=s.path,
                            source_url=s.source_url,
                            updated_at=s.updated_at,
                            is_stale=s.is_stale,
                        )
                    )
                if len(merged) >= limit:
                    break

            logger.debug(
                "hybrid_search: query_len=%d limit=%d ft_count=%d sem_count=%d merged_count=%d",
                len(query),
                limit,
                len(ft_results),
                len(sem_results),
                len(merged),
                extra={
                    "query_len": len(query),
                    "limit": limit,
                    "ft_count": len(ft_results),
                    "sem_count": len(sem_results),
                    "merged_count": len(merged),
                },
            )
            return merged
        except SearchBackendError:
            success = False
            raise
        except Exception as exc:
            success = False
            logger.error("Hybrid search failed: %s", exc)
            raise SearchBackendError("Hybrid search failed", {}) from exc
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            lithos_metrics.search_ops.add(1, {"type": "hybrid"})
            lithos_metrics.search_duration.record(
                elapsed_ms, {"type": "hybrid", "success": success}
            )

    def clear_all(self) -> None:
        """Clear all indices."""
        self._tantivy.clear()
        healthy, _ = self.ensure_semantic_backend_healthy()
        if healthy:
            self._chroma.clear()

    def get_stats(self) -> dict[str, int]:
        """Get search index statistics."""
        healthy, _ = self.ensure_semantic_backend_healthy()
        return {
            "chroma_chunk_count": self._chroma.count_chunks() if healthy else 0,
        }

    @traced("lithos.search.graph")
    def graph_search(
        self,
        query: str,
        graph: KnowledgeGraph,
        seed_ids: list[str] | None = None,
        depth: int = 2,
        limit: int = 10,
        fuse_semantic: bool = True,
        tags: list[str] | None = None,
        author: str | None = None,
        path_prefix: str | None = None,
        threshold: float | None = None,
    ) -> list[SearchResult]:
        """Graph-traversal search using wiki-link topology.

        Standalone mode — does NOT affect hybrid/fulltext/semantic modes.

        Steps:
        1. If *seed_ids* are not provided, run a fast hybrid search to find seeds.
        2. BFS-traverse the wiki-link graph up to *depth* hops from every seed.
        3. Rank candidate documents by fusing three signals via RRF:
           - PageRank centrality on the induced subgraph
           - Semantic similarity to *query* (ChromaDB)
           - Proximity (fewer hops from a seed = better)
        4. Return the top-*limit* results as :class:`SearchResult` objects.

        Args:
            query: Natural language search query.
            graph: The :class:`~lithos.graph.KnowledgeGraph` to traverse.
            seed_ids: Starting document IDs.  If *None*, discovered via hybrid
                      search on *query*.
            depth: BFS hop depth (clamped to 1-3).
            limit: Maximum number of results to return.
            fuse_semantic: Whether to include semantic similarity as a ranking
                           signal.  Set to *False* in unit tests to avoid
                           loading the embedding model.
            tags: Accepted for API compatibility but **ignored** in graph mode.
            author: Accepted for API compatibility but **ignored** in graph mode.
            path_prefix: Accepted for API compatibility but **ignored** in graph mode.
            threshold: Accepted for API compatibility but **ignored** in graph mode.

        Returns:
            Ranked list of :class:`SearchResult` objects.
        """
        # Warn callers if they pass filter params that graph mode cannot honour.
        ignored = [
            p
            for p, v in {
                "tags": tags,
                "author": author,
                "path_prefix": path_prefix,
                "threshold": threshold,
            }.items()
            if v is not None
        ]
        if ignored:
            logger.warning("graph mode ignores filter params: %s", ignored)

        start = time.perf_counter()
        success = True
        try:
            depth = max(1, min(3, depth))

            # ── Step 1: resolve seeds ────────────────────────────────────────
            effective_seeds: list[str] = list(seed_ids) if seed_ids else []
            if not effective_seeds:
                try:
                    hybrid_hits = self.hybrid_search(query, limit=5)
                    effective_seeds = [r.id for r in hybrid_hits]
                except Exception:
                    logger.warning("graph_search: hybrid seed discovery failed", exc_info=True)

            if not effective_seeds:
                return []

            # ── Step 2: BFS traversal ────────────────────────────────────────
            visited: set[str] = set()
            hop_distance: dict[str, int] = {}

            queue: collections.deque[tuple[str, int]] = collections.deque()
            for sid in effective_seeds:
                if graph.has_node(sid):
                    visited.add(sid)
                    hop_distance[sid] = 0
                    queue.append((sid, 0))

            while queue:
                node_id, hop = queue.popleft()
                if hop >= depth:
                    continue
                link_info = graph.get_links(node_id, direction="both", depth=1)
                for linked in link_info.outgoing + link_info.incoming:
                    if linked.id not in visited and graph.has_node(linked.id):
                        visited.add(linked.id)
                        hop_distance[linked.id] = hop + 1
                        queue.append((linked.id, hop + 1))

            candidate_ids = list(visited)
            if not candidate_ids:
                return []

            # ── Step 3: compute ranking signals ──────────────────────────────

            # 3a. PageRank centrality on induced subgraph.
            # Snapshot (copy) the subgraph before computing PageRank so the
            # computation runs on an immutable graph — safe against concurrent
            # ingestion mutating the live DiGraph via asyncio.to_thread().
            centrality: dict[str, float] = {}
            try:
                subgraph = graph.get_subgraph(candidate_ids)
                if len(subgraph) > 1:
                    centrality = nx.pagerank(subgraph, alpha=0.85)
                else:
                    centrality = {nid: 1.0 for nid in candidate_ids}
            except Exception:
                logger.debug(
                    "graph_search: PageRank failed, falling back to in-degree", exc_info=True
                )
                try:
                    subgraph = graph.get_subgraph(candidate_ids)
                    centrality = nx.in_degree_centrality(subgraph)
                except Exception:
                    centrality = {}

            # 3b. Semantic similarity scores (optional)
            sem_by_id: dict[str, SemanticResult] = {}
            if fuse_semantic:
                try:
                    sem_results = self._chroma.search(
                        query,
                        limit=len(candidate_ids) + 10,
                        threshold=0.0,  # include all candidates regardless of similarity score —
                        # ranking is done via RRF, not threshold filtering
                    )
                    sem_by_id = {r.id: r for r in sem_results if r.id in visited}
                except Exception:
                    logger.debug("graph_search: semantic scoring failed", exc_info=True)

            # 3c. Build ranked lists for RRF fusion
            sorted_by_centrality = sorted(
                candidate_ids, key=lambda d: centrality.get(d, 0.0), reverse=True
            )
            sorted_by_semantic = sorted(
                candidate_ids,
                key=lambda d: sem_by_id[d].similarity if d in sem_by_id else 0.0,
                reverse=True,
            )
            # Proximity: lower hop distance = better rank (invert by negating)
            sorted_by_proximity = sorted(candidate_ids, key=lambda d: hop_distance.get(d, depth))

            rrf_inputs: list[list[str]] = [sorted_by_centrality, sorted_by_proximity]
            if fuse_semantic and sem_by_id:
                rrf_inputs.append(sorted_by_semantic)

            rrf_scores = reciprocal_rank_fusion(rrf_inputs)
            ranked_ids = sorted(rrf_scores, key=lambda d: rrf_scores[d], reverse=True)[:limit]

            # ── Step 4: build SearchResult objects ───────────────────────────
            results: list[SearchResult] = []
            for doc_id in ranked_ids:
                node_data = graph.get_node_data(doc_id)
                title = str(node_data.get("title", doc_id))
                path = str(node_data.get("path", ""))

                sem_r = sem_by_id.get(doc_id)
                snippet = sem_r.snippet if sem_r else ""
                source_url = sem_r.source_url if sem_r else ""
                updated_at = sem_r.updated_at if sem_r else ""
                is_stale = sem_r.is_stale if sem_r else False

                results.append(
                    SearchResult(
                        id=doc_id,
                        title=title,
                        snippet=snippet,
                        score=rrf_scores.get(doc_id, 0.0),
                        path=path,
                        source_url=source_url,
                        updated_at=updated_at,
                        is_stale=is_stale,
                    )
                )

            logger.debug(
                "graph_search: query_len=%d depth=%d seed_count=%d candidate_count=%d result_count=%d",
                len(query),
                depth,
                len(effective_seeds),
                len(candidate_ids),
                len(results),
                extra={
                    "query_len": len(query),
                    "depth": depth,
                    "seed_count": len(effective_seeds),
                    "candidate_count": len(candidate_ids),
                    "result_count": len(results),
                },
            )
            return results
        except Exception as exc:
            success = False
            logger.error("Graph search failed: %s", exc)
            raise SearchBackendError("Graph search failed", {"graph": exc}) from exc
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            lithos_metrics.search_ops.add(1, {"type": "graph"})
            lithos_metrics.search_duration.record(elapsed_ms, {"type": "graph", "success": success})

    def health(self) -> HealthStatus:
        """Return a single agent-facing health signal.

        Composes the existing Tantivy and Chroma probes plus an embedding-model
        liveness check. Subsystem-specific detail is logged at WARN/ERROR so
        operators retain the diagnostic, but only one signal crosses the seam.
        Does not raise.
        """
        failures: list[str] = []

        try:
            _ = self._tantivy.index  # triggers open_or_create if needed
        except Exception as exc:
            logger.error("Tantivy backend unavailable: %s", exc, exc_info=True)
            failures.append(f"tantivy: {exc}")

        healthy, _ = self.ensure_semantic_backend_healthy()
        if not healthy:
            reason = self._semantic_store_error or "chroma store unavailable"
            logger.warning("Chroma store probe reports unhealthy: %s", reason)
            failures.append(f"chroma: {reason}")
        else:
            try:
                _ = self._chroma.collection.count()
            except Exception as exc:
                logger.error("Chroma backend unavailable: %s", exc, exc_info=True)
                failures.append(f"chroma: {exc}")
            try:
                self._chroma.health_check()
            except Exception as exc:
                logger.error("Embedding model probe failed: %s", exc, exc_info=True)
                failures.append(f"embedding model: {exc}")

        if failures:
            return Unhealthy(reason="; ".join(failures))
        return Healthy()

    def count_documents(self) -> int:
        """Return the number of indexed documents in the full-text backend."""
        return self._tantivy.count_docs()

    def count_chunks(self) -> int:
        """Return the number of indexed chunks in the semantic backend.

        Returns 0 when the Chroma store is quarantined or otherwise unhealthy,
        matching the behaviour callers previously got via
        ``ensure_semantic_backend_healthy`` + ``chroma.count_chunks()``.
        """
        healthy, _ = self.ensure_semantic_backend_healthy()
        if not healthy:
            return 0
        return self._chroma.count_chunks()

    def needs_initial_rebuild(self) -> bool:
        """Whether the full-text index was just (re)created and needs to be filled.

        Set during :meth:`create` when the Tantivy schema-version check forces a
        recreate. Read by the server lifespan to decide whether to trigger an
        initial corpus rebuild. After the graph fold this becomes part of the
        :meth:`~lithos.knowledge.KnowledgeManager.plan_reconcile` result.
        """
        return self._tantivy.needs_rebuild

    def plan_reconcile_to(self, docs: Iterable[IndexableDocument]) -> SearchReconcilePlan:
        """Compute a :class:`SearchReconcilePlan` describing drift against *docs*.

        Internal to :class:`~lithos.knowledge.KnowledgeManager` — agents call
        ``KnowledgeManager.plan_reconcile``, which delegates here. Stores the
        snapshot of *docs* on the plan so that
        :meth:`apply_reconcile` is mechanical.
        """
        snapshot = tuple(docs)
        corpus_ids = {d.id for d in snapshot}
        actions: list[ReconcileAction] = []

        # --- Tantivy drift detection ---
        try:
            if self._tantivy.needs_rebuild:
                actions.append(
                    ReconcileAction(
                        backend="tantivy", action="full_rebuild", reason="schema_mismatch"
                    )
                )
            else:
                tantivy_ids = self._tantivy.get_indexed_doc_ids()
                if tantivy_ids != corpus_ids:
                    actions.append(
                        ReconcileAction(
                            backend="tantivy",
                            action="full_rebuild",
                            reason="doc_set_mismatch",
                        )
                    )
        except Exception as exc:
            logger.warning("Tantivy drift check failed: %s", exc)
            actions.append(
                ReconcileAction(backend="tantivy", action="full_rebuild", reason="check_failed")
            )

        # --- ChromaDB drift detection ---
        try:
            chroma_ids = self._chroma.get_indexed_doc_ids()
            if chroma_ids != corpus_ids:
                actions.append(
                    ReconcileAction(
                        backend="chroma", action="full_rebuild", reason="doc_set_mismatch"
                    )
                )
        except Exception as exc:
            logger.warning("ChromaDB drift check failed: %s", exc)
            actions.append(
                ReconcileAction(backend="chroma", action="full_rebuild", reason="check_failed")
            )

        return SearchReconcilePlan(actions=tuple(actions), docs=snapshot, scanned=len(snapshot))

    def apply_reconcile(self, plan: SearchReconcilePlan) -> SearchReconcileResult:
        """Execute *plan* against both backends; return per-action status.

        Idempotent — applying twice produces the same backend state. Per-backend
        failures surface via :attr:`SearchReconcileResult.failed`; one
        backend's failure does not block the other from being repaired.
        """
        repaired = 0
        failures: list[ReconcileFailure] = []

        for action in plan.actions:
            try:
                if action.backend == "tantivy":
                    self._tantivy.rebuild_from_docs(plan.docs)
                    repaired += 1
                elif action.backend == "chroma":
                    self._chroma.clear()
                    for doc in plan.docs:
                        self._chroma.add_document(doc)
                    repaired += 1
            except Exception as exc:
                logger.error("Failed to repair %s backend: %s", action.backend, exc)
                failures.append(ReconcileFailure(backend=action.backend, detail=str(exc)))

        return SearchReconcileResult(
            actions=plan.actions,
            repaired=repaired,
            failed=tuple(failures),
            scanned=plan.scanned,
        )
