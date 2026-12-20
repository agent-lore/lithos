"""CognitiveMemory — agent-facing surface of LCMA as a Module facade.

See docs/adr/0005-cognitive-memory-module.md.

Issue #255 landed the seam and lifecycle ordering. Issue #257 migrated
``retrieve`` into the Module; #258 added ``node_stats`` and the
``edge_*`` methods; #259 added ``reinforce_*``; #260 adds
``cache_lookup`` and ``conflict_resolve``. The corresponding MCP
handlers in ``LithosServer`` are all one-line envelope wrappers
around these methods.

Method ordering convention: lifecycle methods first (``create``,
``attach_coordination``, ``start``, ``stop``), then public agent-facing
methods grouped by domain (retrieve / edges / reinforcement /
cache + conflict resolve).
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import itertools
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lithos.envelopes import error_envelope, invalid_input_envelope
from lithos.errors import CoordinationError, SearchBackendError
from lithos.events import (
    EVENT_ORIGIN_ENRICH,
    TASK_COMPLETED,
    LithosEvent,
    make_edge_upserted_event,
)
from lithos.frontmatter_codec import normalize_datetime
from lithos.intake import EdgeRequest, NoteUpdateRequest
from lithos.lcma.call_log import BLOB_SUBDIR, BlobStore
from lithos.lcma.edge_reinforce import RELATED_TO_STRENGTHEN_DELTA, reinforce_related_edge
from lithos.lcma.enrich import ENRICH_AGENT, EnrichWorker

# Re-exported for callers outside the lcma boundary (ADR-0005): the CLI
# extract-entities command shares the enrichment worker's extractor (#313).
from lithos.lcma.entities import ENTITY_EXTRACTOR_VERSION, extract_entities
from lithos.lcma.eval.cases import check_labels_cover_cases, load_cases, load_labels
from lithos.lcma.eval.compare import (
    evidence_mismatch,
    format_comparison,
    format_run_summary,
    gate,
    load_policy,
)
from lithos.lcma.eval.export import export_cases
from lithos.lcma.eval.prices import load_prices
from lithos.lcma.eval.report import format_report, summarize_calls
from lithos.lcma.eval.retrieval import cases as retrieval_cases
from lithos.lcma.eval.retrieval import pool as retrieval_pool
from lithos.lcma.eval.retrieval import report as retrieval_report
from lithos.lcma.eval.runner import (
    build_run_document,
    load_run,
    results_from_recorded,
    run_cases,
    write_run,
)
from lithos.lcma.stats import StatsStore
from lithos.telemetry import get_tracer, lithos_metrics

if TYPE_CHECKING:
    from lithos.config import LithosConfig, LlmConfig
    from lithos.coordination import CoordinationService
    from lithos.events import EventBus
    from lithos.graph import KnowledgeGraph
    from lithos.intake import CorpusIntake
    from lithos.knowledge import KnowledgeDocument, KnowledgeManager
    from lithos.provenance import ProvenanceProjection
    from lithos.search import SearchEngine

logger = logging.getLogger(__name__)

__all__ = [
    "CACHE_LOOKUP_MIN_SIMILARITY",
    "ENRICH_AGENT",
    "ENTITY_EXTRACTOR_VERSION",
    "CognitiveMemory",
    "NodeStats",
    "extract_entities",
    "recalibrate_salience",
]


# Default values for ``node_stats`` columns. Used both when a node is
# known to the corpus but has no row in ``node_stats`` yet, and as the
# column-default backstop when shaping a row pulled from the table.
# Keeping the canonical defaults next to the dataclass guarantees the
# wire shape returned by :meth:`CognitiveMemory.node_stats` matches the
# legacy MCP handler exactly.
_NODE_STATS_DEFAULTS: dict[str, Any] = {
    "salience": 0.5,
    "retrieval_count": 0,
    "cited_count": 0,
    "last_retrieved_at": None,
    "last_used_at": None,
    "ignored_count": 0,
    "misleading_count": 0,
    "decay_rate": 0.0,
    "spaced_rep_strength": 0.0,
    "last_decay_applied_at": None,
}


@dataclass(frozen=True)
class NodeStats:
    """Per-node retrieval / salience stats returned by :meth:`CognitiveMemory.node_stats`."""

    node_id: str
    salience: float
    retrieval_count: int
    cited_count: int
    last_retrieved_at: str | None
    last_used_at: str | None
    ignored_count: int
    misleading_count: int
    decay_rate: float
    spaced_rep_strength: float
    last_decay_applied_at: str | None


@dataclass(frozen=True)
class TaskCompletion:
    """Outcome of :meth:`CognitiveMemory.complete_task`.

    ``updated_at`` is the committed stamp from the coordination layer, echoed
    verbatim (#420). ``unblocked`` lists the dependents this completion made
    ready, so an orchestrator need not re-poll ``lithos_task_ready``.
    """

    task_id: str
    updated_at: str
    unblocked: tuple[str, ...]


def _as_int(value: object, default: int) -> int:
    """Coerce a raw ``object`` cell from ``StatsStore.get_node_stats`` to ``int``."""
    if value is None:
        return default
    return int(value)  # type: ignore[arg-type]


def _as_float(value: object, default: float) -> float:
    """Coerce a raw ``object`` cell from ``StatsStore.get_node_stats`` to ``float``."""
    if value is None:
        return default
    return float(value)  # type: ignore[arg-type]


def _as_optional_str(value: object) -> str | None:
    """Coerce a raw ``object`` cell to ``str`` or ``None`` (nullable timestamp)."""
    if value is None:
        return None
    return str(value)


# Default similarity floor on ``cache_lookup``'s semantic path. Measured with
# MiniLM on the live corpus (task d0392561): a note queried by its own title
# scores 0.82-0.89, a note citing it ~0.76, related-but-different papers
# 0.60-0.67, and the nearest unrelated note 0.40-0.54.
CACHE_LOOKUP_MIN_SIMILARITY = 0.7

# A ``cache_lookup`` candidate: doc id and its similarity (``None`` for a URL match).
_CacheCandidate = tuple[str, float | None]


def _validate_cache_lookup(
    *,
    has_query: bool,
    has_source_url: bool,
    semantic_fallback: bool,
    min_similarity: float,
    max_age_hours: float | None,
    min_confidence: float,
    limit: int,
) -> dict[str, Any] | None:
    """Return the ``invalid_input`` envelope for a bad ``cache_lookup`` call, else ``None``."""
    if not has_query and not has_source_url:
        return invalid_input_envelope("query is required unless source_url is given.")
    if semantic_fallback and not has_query:
        return invalid_input_envelope("semantic_fallback=True requires a query.")
    if max_age_hours is not None and max_age_hours <= 0:
        return invalid_input_envelope("max_age_hours must be positive.")
    if limit < 1:
        return invalid_input_envelope("limit must be >= 1.")
    if not (0.0 <= min_confidence <= 1.0):
        return invalid_input_envelope("min_confidence must be between 0.0 and 1.0.")
    if not (0.0 <= min_similarity <= 1.0):
        return invalid_input_envelope("min_similarity must be between 0.0 and 1.0.")
    return None


def _cache_envelope(
    *,
    document: KnowledgeDocument | None = None,
    stale_id: str | None = None,
    match: str | None = None,
    score: float | None = None,
) -> dict[str, Any]:
    """Shape a ``cache_lookup`` hit (``document``), stale reference (``stale_id``) or clean miss."""
    return {
        "hit": document is not None,
        "document": _cache_document(document) if document is not None else None,
        "stale_exists": stale_id is not None,
        "stale_id": stale_id,
        "match": match,
        "score": score,
    }


def _cache_document(doc: KnowledgeDocument) -> dict[str, Any]:
    meta = doc.metadata
    return {
        "id": doc.id,
        "title": doc.title,
        "content": doc.content,
        "confidence": meta.confidence,
        "updated_at": meta.updated_at.isoformat(),
        "expires_at": meta.expires_at.isoformat() if meta.expires_at else None,
        "tags": meta.tags,
        "source_url": meta.source_url,
    }


def _record_cache_lookup(started: float, outcome: str, *, match: str | None) -> None:
    lithos_metrics.cache_lookup_duration.record((time.perf_counter() - started) * 1000)
    lithos_metrics.cache_lookups.add(1, {"outcome": outcome, "match": match or "none"})


class CognitiveMemory:
    """Module facade over LCMA's agent-facing surface (ADR-0005).

    The public seam is the seven-argument ``create(config, knowledge, search,
    graph, projection, event_bus, intake)`` factory. ADR-0005 / issue #255
    originally specified the six-argument shape; ADR-0006 Slice 1 (issue
    #263) adds ``CorpusIntake`` so that :meth:`edge_upsert` can route
    through ``intake.assert_edge``. The Module owns the ``StatsStore``
    lifecycle and the ``EnrichWorker``.

    ``EnrichWorker`` requires a ``CoordinationService`` that is not part of
    the Module's logical dependency set. The transitional
    :meth:`attach_coordination` setter accepts it for the worker
    construction step inside :meth:`start`. When ``coordination`` becomes a
    Module concern (per ADR-0005's "Anticipated evolution" section) the
    setter goes away.
    """

    def __init__(
        self,
        config: LithosConfig,
        knowledge: KnowledgeManager,
        search: SearchEngine,
        graph: KnowledgeGraph,
        projection: ProvenanceProjection,
        event_bus: EventBus,
        intake: CorpusIntake,
    ) -> None:
        self._config = config
        self._knowledge = knowledge
        self._search = search
        self._graph = graph
        self._projection = projection
        self._event_bus = event_bus
        self._intake = intake

        # Transitional: see class docstring.
        self._coordination: CoordinationService | None = None

        # Module-internal stores. ``StatsStore`` is constructed eagerly but
        # opened in :meth:`start` per issue #255 ("start() opens the
        # internal StatsStore and starts the EnrichWorker").
        self._stats_store: StatsStore = StatsStore(config)
        self._enrich_worker: EnrichWorker | None = None
        self._started: bool = False

    @classmethod
    async def create(
        cls,
        config: LithosConfig,
        knowledge: KnowledgeManager,
        search: SearchEngine,
        graph: KnowledgeGraph,
        projection: ProvenanceProjection,
        event_bus: EventBus,
        intake: CorpusIntake,
    ) -> CognitiveMemory:
        """Construct the Module eagerly.

        StatsStore open and EnrichWorker start are deferred to
        :meth:`start`. Returning from ``create`` guarantees the Module is
        fully wired but not yet running — callers must invoke
        :meth:`start` before issuing work, and (when LCMA is enabled)
        must call :meth:`attach_coordination` before :meth:`start`.
        """
        return cls(
            config=config,
            knowledge=knowledge,
            search=search,
            graph=graph,
            projection=projection,
            event_bus=event_bus,
            intake=intake,
        )

    def attach_coordination(self, coordination: CoordinationService) -> None:
        """Attach the CoordinationService required to build EnrichWorker.

        Transitional: ADR-0005's six-arg ``create`` does not include
        ``coordination``, but ``EnrichWorker.__init__`` requires it. The
        server calls this between :meth:`create` and :meth:`start`.
        Removed when coordination consolidates into the Module per
        ADR-0005's "Anticipated evolution" section.
        """
        self._coordination = coordination

    async def start(self, *, enrich: bool = True) -> None:
        """Open the StatsStore and start the EnrichWorker.

        Raises ``RuntimeError`` if called twice without an intervening
        :meth:`stop`, or if LCMA is enabled but :meth:`attach_coordination`
        was not called. When ``config.lcma.enabled`` is ``False`` the
        StatsStore is still opened (its receipts / working-memory tables
        are read by un-migrated handlers) but no ``EnrichWorker`` is
        constructed.

        ``enrich=False`` opens the stores and marks the module started
        without constructing the EnrichWorker. Offline tooling that opens a
        copy of a data directory to replay queries (``lithos eval
        retrieve-pool``) uses it: the worker's drain and sweep loops would
        otherwise run decay, consolidation and LLM edge inference against
        the copy.
        """
        if self._started:
            raise RuntimeError("CognitiveMemory.start() called twice")
        await self._stats_store.open()
        if self._config.lcma.enabled and self._coordination is None:
            raise RuntimeError(
                "CognitiveMemory.start(): coordination not attached. "
                "Call attach_coordination(...) before start() when LCMA is enabled."
            )
        if self._config.lcma.enabled and enrich:
            assert self._coordination is not None
            self._enrich_worker = EnrichWorker(
                config=self._config.lcma,
                event_bus=self._event_bus,
                stats_store=self._stats_store,
                projection=self._projection,
                knowledge=self._knowledge,
                coordination=self._coordination,
                intake=self._intake,
                search=self._search,
            )
            await self._enrich_worker.start()
        self._started = True

    async def run_schema_migrations(self) -> None:
        """Run the LCMA schema migrations against the wired ``KnowledgeManager``.

        The :class:`MigrationRegistry` and ``run_migrations`` helpers are
        package-internal to ``lithos.lcma`` (issue #262). Server callers
        invoke this method instead of importing those symbols directly,
        keeping the lcma boundary locked.
        """
        # Local imports keep the lcma symbols inside this Module's compile
        # graph; nothing outside ``cognitive_memory`` / ``provenance`` /
        # ``lcma/*`` may import them.
        from lithos.lcma.migrations import MigrationRegistry, run_migrations

        registry_path = self._config.storage.lithos_store_path / "migrations" / "registry.json"
        registry = MigrationRegistry(registry_path)
        registry.initialize()
        run_migrations(self._knowledge, registry)

    async def get_receipt(self, receipt_id: str, task_id: str) -> dict[str, object] | None:
        """Fetch an LCMA retrieve receipt by id, scoped to *task_id*.

        Public wrapper over :meth:`StatsStore.get_receipt` so callers don't
        reach into the internal store (issue #262).
        """
        return await self._stats_store.get_receipt(receipt_id, task_id)

    async def get_latest_receipt(self, task_id: str, agent_id: str) -> dict[str, object] | None:
        """Return the most recent retrieve receipt for *task_id* / *agent_id*.

        Public wrapper over :meth:`StatsStore.get_latest_receipt` (issue #262).
        """
        return await self._stats_store.get_latest_receipt(task_id, agent_id)

    async def validate_task_feedback(
        self,
        *,
        task_id: str,
        agent: str,
        cited_nodes: list[str] | None,
        misleading_nodes: list[str] | None,
        receipt_id: str | None,
    ) -> dict[str, Any]:
        """Validate receipt and compute filtered node sets without side effects.

        Returns the validated data: keys ``cited``, ``misleading``, ``ignored``
        (each a list[str] or None) and ``skip`` (bool — True when feedback
        should be silently dropped). Raises
        :class:`~lithos.errors.CoordinationError` (``receipt_not_found``) when
        an explicit ``receipt_id`` is unknown or belongs to another task.

        :meth:`complete_task` calls this *before* the state transition so
        invalid feedback fails fast without completing the task; the paired
        :meth:`apply_task_feedback` runs *after* completion.
        """
        # -- Resolve receipt --
        receipt: dict[str, object] | None
        if receipt_id is not None:
            receipt = await self.get_receipt(receipt_id, task_id)
            if receipt is None:
                raise CoordinationError(
                    "receipt_not_found",
                    f"Receipt '{receipt_id}' not found or does not belong to task '{task_id}'.",
                )
        else:
            receipt = await self.get_latest_receipt(task_id, agent)
            if receipt is None:
                logger.warning(
                    "No receipt found for task=%s agent=%s — dropping all feedback",
                    task_id,
                    agent,
                )
                return {"skip": True, "cited": None, "misleading": None, "ignored": []}

        receipt_node_ids: set[str] = set()
        raw_ids = receipt.get("final_node_ids")
        if isinstance(raw_ids, list):
            receipt_node_ids = {str(nid) for nid in raw_ids}

        # -- Intersect with receipt node IDs --
        cited = list(receipt_node_ids & set(cited_nodes)) if cited_nodes is not None else None
        misleading = (
            list(receipt_node_ids & set(misleading_nodes)) if misleading_nodes is not None else None
        )

        # Log dropped IDs
        if cited_nodes is not None:
            dropped = set(cited_nodes) - receipt_node_ids
            for nid in dropped:
                logger.debug("Dropped cited node %s — not in receipt", nid)
        if misleading_nodes is not None:
            dropped = set(misleading_nodes) - receipt_node_ids
            for nid in dropped:
                logger.debug("Dropped misleading node %s — not in receipt", nid)

        # -- Intersect with existing knowledge (prevent writes for deleted notes) --
        existing_ids: set[str] = set()
        for nid in receipt_node_ids:
            if self._knowledge.get_cached_meta(nid) is not None:
                existing_ids.add(nid)

        if cited is not None:
            cited = [nid for nid in cited if nid in existing_ids]
        if misleading is not None:
            misleading = [nid for nid in misleading if nid in existing_ids]

        # -- Compute ignored: receipt nodes not in cited or misleading --
        cited_set = set(cited) if cited is not None else set()
        misleading_set = set(misleading) if misleading is not None else set()
        ignored = [
            nid
            for nid in receipt_node_ids
            if nid not in cited_set and nid not in misleading_set and nid in existing_ids
        ]

        return {"skip": False, "cited": cited, "misleading": misleading, "ignored": ignored}

    async def apply_task_feedback(self, validated: dict[str, Any]) -> None:
        """Apply reinforcement side-effects using pre-validated data.

        *validated* is the return value of :meth:`validate_task_feedback`.
        Runs after the task is completed (see :meth:`complete_task`).
        """
        if validated.get("skip"):
            return

        cited = validated["cited"]
        misleading = validated["misleading"]
        ignored = validated["ignored"]

        if cited:
            await self.reinforce_cited(cited)
            await self.reinforce_between(cited)

        if misleading:
            await self.reinforce_misleading(misleading)

        if ignored:
            await self.reinforce_ignored(ignored)

    async def complete_task(
        self,
        task_id: str,
        agent: str,
        *,
        outcome: str | None = None,
        cited_nodes: list[str] | None = None,
        misleading_nodes: list[str] | None = None,
        receipt_id: str | None = None,
        now: datetime | None = None,
    ) -> TaskCompletion:
        """Complete ``task_id`` and learn from the agent's retrieval feedback.

        Ordering is the contract: feedback is validated *before* the state
        transition (so a bad receipt leaves the task open and reinforces
        nothing), reinforcement is applied *after* it (so a task that is not
        open reinforces nothing), then ``task.completed`` is emitted and the
        newly ready dependents are collected. ``cited_nodes`` and
        ``misleading_nodes`` both ``None`` means no feedback was offered.

        Raises :class:`~lithos.errors.CoordinationError`: ``receipt_not_found``
        from validation, ``task_not_found`` when the task is missing or not open.
        """
        assert self._coordination is not None, (
            "CognitiveMemory.complete_task requires attach_coordination(...) before use."
        )
        validated: dict[str, Any] | None = None
        if cited_nodes is not None or misleading_nodes is not None:
            validated = await self.validate_task_feedback(
                task_id=task_id,
                agent=agent,
                cited_nodes=cited_nodes,
                misleading_nodes=misleading_nodes,
                receipt_id=receipt_id,
            )

        updated_at = await self._coordination.complete_task(
            task_id=task_id, agent=agent, outcome=outcome, now=now or datetime.now(UTC)
        )
        if updated_at is None:
            raise CoordinationError(
                "task_not_found", f"Task '{task_id}' not found or not in an open state."
            )

        if validated is not None:
            logger.info(
                "Applying task feedback reinforcement",
                extra={
                    "task_id": task_id,
                    "agent": agent,
                    "cited_count": len(validated.get("cited") or []),
                    "misleading_count": len(validated.get("misleading") or []),
                    "ignored_count": len(validated.get("ignored") or []),
                },
            )
            await self.apply_task_feedback(validated)

        await self._emit(
            LithosEvent(
                type=TASK_COMPLETED,
                agent=agent,
                payload={
                    "task_id": task_id,
                    "agent": agent,
                    "outcome": outcome,
                    "cited_nodes": json.dumps(cited_nodes),
                    "misleading_nodes": json.dumps(misleading_nodes),
                    "receipt_id": json.dumps(receipt_id),
                    "updated_at": updated_at,
                },
            )
        )
        unblocked = await self._coordination.newly_unblocked_by(task_id)
        return TaskCompletion(task_id=task_id, updated_at=updated_at, unblocked=tuple(unblocked))

    async def refresh_cached_counts(self) -> None:
        """Refresh the cached LCMA gauge values from the database.

        Public wrapper over :meth:`StatsStore.refresh_cached_counts` so the
        server can prime the cache before OTEL gauge registration without
        touching the internal store (issue #262).
        """
        await self._stats_store.refresh_cached_counts()

    def get_cached_enrich_queue_depth(self) -> int:
        """Return the cached enrich_queue unprocessed-row count (sync, cheap).

        OTEL observable-gauge callbacks must be synchronous; this method
        forwards to the cached value populated by
        :meth:`refresh_cached_counts` / the EnrichWorker drain loop
        (issue #262).
        """
        return self._stats_store.get_cached_enrich_queue_depth()

    def get_cached_coactivation_pairs(self) -> int:
        """Return the cached coactivation-pair count (sync, cheap)."""
        return self._stats_store.get_cached_coactivation_pairs()

    def get_cached_working_memory_active_tasks(self) -> int:
        """Return the cached active-working-memory-task count (sync, cheap)."""
        return self._stats_store.get_cached_working_memory_active_tasks()

    async def stop(self) -> None:
        """Stop the EnrichWorker and close the StatsStore. Idempotent."""
        if self._enrich_worker is not None:
            await self._enrich_worker.stop()
            self._enrich_worker = None
        await self._stats_store.close()
        self._started = False

    # ------------------------------------------------------------------
    # Retrieve (issue #257)
    # ------------------------------------------------------------------

    async def retrieve(
        self,
        query: str,
        *,
        limit: int = 10,
        namespace_filter: list[str] | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        surface_conflicts: bool = False,
        max_context_nodes: int | None = None,
        tags: list[str] | None = None,
        path_prefix: str | None = None,
        record: bool = True,
    ) -> dict[str, object]:
        """Run the parallel-terraced-scan retrieve pipeline.

        See ``docs/adr/0005-cognitive-memory-module.md`` and
        ``src/lithos/lcma/retrieve.py`` for the algorithm. This method is the
        public seam — the ``lithos_retrieve`` MCP handler is a thin envelope
        around it.

        Errors:
            - ``ScoutFailure`` is raised when a single scout's backend fails,
              then **caught, logged, and reported** at one documented boundary
              inside the retrieve orchestrator (``_run_retrieve_impl``). Callers
              never see the exception — the failed scout surfaces in the
              envelope's ``degraded``/``failed_scouts`` fields instead.
            - ``CognitiveMemoryError`` (other subtypes — e.g. RetrieveTimeout)
              **propagates** to the caller. The MCP envelope translates it to
              an error response.
            - ``RuntimeError`` is raised if called before :meth:`start`.
            - Any other exception (e.g. StatsStore I/O failure on receipt
              write) propagates; they are not part of the retrieve contract.

        Precondition:
            ``config.lcma.enabled`` is True. The ``lcma_disabled``
            short-circuit lives in the MCP handler envelope; this method
            asserts ``self._coordination is not None`` (which ``start()``
            enforces when LCMA is enabled).

        ``record=False`` (offline evaluation only) leaves the stats store
        untouched; see ``_run_retrieve_impl``.
        """
        if not self._started:
            raise RuntimeError("CognitiveMemory.retrieve called before start()")
        assert self._coordination is not None, (
            "CognitiveMemory.retrieve requires coordination; the MCP handler's "
            "lcma_disabled short-circuit must run before reaching this method."
        )

        # Local import keeps the orchestrator implementation a leaf module;
        # importing it at module load would create an import cycle through
        # lithos.lcma.scouts → lithos.search/knowledge.
        from lithos.lcma.retrieve import _run_retrieve_impl

        return await _run_retrieve_impl(
            query=query,
            search=self._search,
            knowledge=self._knowledge,
            graph=self._graph,
            coordination=self._coordination,
            edge_store=self._projection.edge_store,
            projection=self._projection,
            stats_store=self._stats_store,
            lcma_config=self._config.lcma,
            limit=limit,
            namespace_filter=namespace_filter,
            agent_id=agent_id,
            task_id=task_id,
            surface_conflicts=surface_conflicts,
            max_context_nodes=max_context_nodes,
            tags=tags,
            path_prefix=path_prefix,
            record=record,
        )

    # ------------------------------------------------------------------
    # Edges + node stats (issue #258)
    # ------------------------------------------------------------------

    async def node_stats(self, node_id: str) -> NodeStats | dict[str, Any]:
        """Return per-node retrieval stats.

        Returns the legacy error envelope ``{"status": "error",
        "code": "doc_not_found", "message": ...}`` when *node_id* is not
        known to the corpus, matching the wire shape today's
        ``lithos_node_stats`` MCP handler returns. Otherwise returns a
        :class:`NodeStats` dataclass — empty/default-valued when the
        ``node_stats`` table has no row for the node, populated from the
        row when it does.
        """
        if self._knowledge.get_cached_meta(node_id) is None:
            return {
                "status": "error",
                "code": "doc_not_found",
                "message": f"Node '{node_id}' not found in knowledge base.",
            }

        row = await self._stats_store.get_node_stats(node_id)
        if row is None:
            return NodeStats(node_id=node_id, **_NODE_STATS_DEFAULTS)
        # ``get_node_stats`` returns ``dict[str, object]`` (raw aiosqlite
        # row); coerce per-field so the dataclass shape stays honest.
        return NodeStats(
            node_id=node_id,
            salience=_as_float(row.get("salience"), 0.5),
            retrieval_count=_as_int(row.get("retrieval_count"), 0),
            cited_count=_as_int(row.get("cited_count"), 0),
            last_retrieved_at=_as_optional_str(row.get("last_retrieved_at")),
            last_used_at=_as_optional_str(row.get("last_used_at")),
            ignored_count=_as_int(row.get("ignored_count"), 0),
            misleading_count=_as_int(row.get("misleading_count"), 0),
            decay_rate=_as_float(row.get("decay_rate"), 0.0),
            spaced_rep_strength=_as_float(row.get("spaced_rep_strength"), 0.0),
            last_decay_applied_at=_as_optional_str(row.get("last_decay_applied_at")),
        )

    async def edge_upsert(
        self,
        *,
        agent: str,
        from_id: str,
        to_id: str,
        edge_type: str,
        weight: float,
        namespace: str,
        provenance_actor: str | None = None,
        provenance_type: str | None = None,
        evidence: str | None = None,
        conflict_state: str | None = None,
    ) -> str:
        """Upsert an asserted edge via ``CorpusIntake.assert_edge``.

        Thin wrapper per ADR-0006 Slice 1 (issue #263). The intake owns
        the agent registration, the atomic upsert, and the ``EDGE_UPSERTED``
        event emission. Returns the freshly-upserted ``edge_id``.
        """
        outcome = await self._intake.assert_edge(
            agent,
            EdgeRequest(
                from_id=from_id,
                to_id=to_id,
                edge_type=edge_type,
                weight=weight,
                namespace=namespace,
                provenance_actor=provenance_actor,
                provenance_type=provenance_type,
                evidence=evidence,
                conflict_state=conflict_state,
            ),
        )
        return outcome.edge_id

    async def edge_list(
        self,
        *,
        from_id: str | None = None,
        to_id: str | None = None,
        edge_type: str | None = None,
        namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """List edges through the projection's public read API (ADR-0004).

        Reads go through ``ProvenanceProjection.list_edges`` so the
        asserted-vs-derived predicate that lives in the projection
        applies uniformly. ADR-0004 designates the projection as the
        public read surface; only writes still reach through to the
        edge store (ADR-0005, see :meth:`edge_upsert` /
        :meth:`edge_delete`).
        """
        return await self._projection.list_edges(
            from_id=from_id,
            to_id=to_id,
            edge_type=edge_type,
            namespace=namespace,
        )

    async def get_edge(self, edge_id: str) -> dict[str, object] | None:
        """Return a single edge's current state (weight, conflict_state, …), or None.

        Public single-edge read-back through the projection (ADR-0004), so
        callers and tests read edge state through this interface instead of
        reaching into ``_projection`` / the edge store.
        """
        return await self._projection.get_edge(edge_id)

    async def edge_delete(self, *, edge_ids: list[str]) -> int:
        """Delete edges by id. Returns the number of rows deleted.

        No MCP surface today — provided for the four-method shape ADR-0005
        describes and for future asserted-edge retraction work (e.g.
        agent-driven contradictions). Writes through the public
        ``ProvenanceProjection.edge_store`` property; a projection-owned
        write API may replace the direct ``delete_edges`` call later.
        """
        return await self._projection.edge_store.delete_edges(edge_ids=edge_ids)

    # ------------------------------------------------------------------
    # Reinforcement (issue #259, ADR-0005)
    # ------------------------------------------------------------------
    #
    # All reinforcement state writes flow through the Module: the agent
    # passes *what it knows* (cited / ignored / misleading node ids) and
    # the Module applies the consequences against its owned StatsStore
    # and the projection's EdgeStore. Callers no longer thread stores by
    # hand. Edge writes reach the store through the public
    # ``ProvenanceProjection.edge_store`` property (these mutate rows the
    # projection does not own — ``related_to`` reinforcement, edge weakening).

    async def reinforce_cited(self, cited_ids: list[str]) -> None:
        """Boost stats for every cited node.

        For each *cited_id*:

        - ``cited_count += 1``
        - ``salience += 0.02``
        - ``spaced_rep_strength += 0.05``
        - ``last_used_at`` is refreshed.
        """
        logger.info(
            "CognitiveMemory.reinforce_cited: reinforcing",
            extra={"node_count": len(cited_ids)},
        )
        cited_boost = self._config.lcma.salience_cited_boost
        for node_id in cited_ids:
            await self._stats_store.increment_cited(node_id)
            await self._stats_store.update_salience(node_id, cited_boost)
            await self._stats_store.update_spaced_rep_strength(node_id, 0.05)
            await self._stats_store.update_last_used_at(node_id)
            logger.debug(
                "CognitiveMemory.reinforce_cited: node reinforced",
                extra={"node_id": node_id, "salience_delta": cited_boost, "spaced_rep_delta": 0.05},
            )

    async def reinforce_ignored(self, ignored_ids: list[str]) -> None:
        """Decay salience for chronically ignored nodes.

        For each *node_id*:

        - ``ignored_count += 1``
        - If ``ignored_count > 5`` **and** ``ignored_count > cited_count``,
          apply ``salience -= 0.02``.
        """
        logger.info(
            "CognitiveMemory.reinforce_ignored: applying ignored penalties",
            extra={"node_count": len(ignored_ids)},
        )
        for node_id in ignored_ids:
            await self._stats_store.increment_ignored(node_id)
            stats = await self._stats_store.get_node_stats(node_id)
            if stats is not None:
                ignored = stats["ignored_count"]
                cited = stats["cited_count"]
                assert isinstance(ignored, int)
                assert isinstance(cited, int)
                if ignored > 5 and ignored > cited:
                    ignored_penalty = self._config.lcma.salience_ignored_penalty
                    await self._stats_store.update_salience(node_id, -ignored_penalty)
                    logger.debug(
                        "CognitiveMemory.reinforce_ignored: decayed salience",
                        extra={
                            "node_id": node_id,
                            "ignored_count": ignored,
                            "cited_count": cited,
                            "salience_delta": -ignored_penalty,
                        },
                    )
            logger.debug(
                "CognitiveMemory.reinforce_ignored: incremented ignored count",
                extra={"node_id": node_id},
            )

    async def reinforce_between(self, cited_ids: list[str]) -> None:
        """Strengthen ``related_to`` edges between every pair of cited nodes.

        For each unique same-namespace pair, the existing ``related_to``
        edge is strengthened by +0.03; if no edge exists, one is created
        with weight 0.5 and ``provenance_type="reinforcement"``. Pairs are
        canonicalised so ``from_id <= to_id`` lexicographically — a single
        edge record per undirected relationship. Cross-namespace pairs
        are silently skipped.
        """
        logger.info(
            "CognitiveMemory.reinforce_between: strengthening edges",
            extra={"cited_count": len(cited_ids)},
        )
        edge_store = self._projection.edge_store

        # Resolve namespace per node from the meta cache.
        ns_map: dict[str, str] = {}
        for nid in cited_ids:
            cached = self._knowledge.get_cached_meta(nid)
            if cached is not None:
                ns_map[nid] = cached.namespace
            else:
                logger.debug(
                    "CognitiveMemory.reinforce_between: node has no cached meta, skipping",
                    extra={"node_id": nid},
                )

        for a, b in itertools.combinations(cited_ids, 2):
            ns_a = ns_map.get(a)
            ns_b = ns_map.get(b)
            if ns_a is None or ns_b is None:
                continue
            if ns_a != ns_b:
                logger.debug(
                    "Skipping cross-namespace pair (%s, %s): %s != %s",
                    a,
                    b,
                    ns_a,
                    ns_b,
                )
                continue

            from_id, to_id = (a, b) if a <= b else (b, a)
            namespace = ns_a

            edge_id, created = await reinforce_related_edge(
                edge_store,
                from_id,
                to_id,
                namespace,
                initial_weight=0.5,
                provenance_type="reinforcement",
            )
            if created:
                logger.debug(
                    "CognitiveMemory.reinforce_between: created new related_to edge",
                    extra={
                        "edge_id": edge_id,
                        "from_id": from_id,
                        "to_id": to_id,
                        "namespace": namespace,
                    },
                )
            else:
                logger.debug(
                    "CognitiveMemory.reinforce_between: strengthened existing edge",
                    extra={
                        "edge_id": edge_id,
                        "from_id": from_id,
                        "to_id": to_id,
                        "weight_delta": RELATED_TO_STRENGTHEN_DELTA,
                    },
                )

    async def reinforce_misleading(self, misleading_ids: list[str]) -> None:
        """Penalise misleading nodes and weaken their adjacent edges.

        Folds the two helpers that always fired together against the same
        node set in :meth:`apply_task_feedback`
        (``penalize_misleading`` + ``weaken_edges_for_bad_context``).

        For each *node_id*:

        - ``misleading_count += 1``
        - ``salience -= 0.05``
        - If ``misleading_count >= 3``, set ``status = 'quarantined'``
          via :meth:`CorpusIntake.note_update` (so the status flip re-indexes
          Search/graph and emits ``NOTE_UPDATED``; task 681ac952).

        After per-node penalties, every edge incident to *any* of the
        misleading nodes is weakened by ``-0.05`` exactly once (a shared
        edge between two misleading nodes is not double-counted).
        """
        logger.info(
            "CognitiveMemory.reinforce_misleading: applying misleading penalties",
            extra={"node_count": len(misleading_ids)},
        )
        misleading_penalty = self._config.lcma.salience_misleading_penalty
        for node_id in misleading_ids:
            await self._stats_store.increment_misleading(node_id)
            await self._stats_store.update_salience(node_id, -misleading_penalty)
            stats = await self._stats_store.get_node_stats(node_id)
            if stats is not None:
                misleading = stats["misleading_count"]
                assert isinstance(misleading, int)
                if misleading >= 3:
                    # Route through intake so the status flip re-indexes
                    # Search/graph and emits NOTE_UPDATED; the direct
                    # KnowledgeManager.update did neither (Drift, task 681ac952).
                    # ENRICH_AGENT stamps the event so the enrich worker drops
                    # it instead of re-enqueuing the quarantined node.
                    await self._intake.note_update(
                        ENRICH_AGENT,
                        NoteUpdateRequest(id=node_id, lcma_status="quarantined"),
                        origin=EVENT_ORIGIN_ENRICH,
                    )
                    logger.info(
                        "CognitiveMemory.reinforce_misleading: node quarantined",
                        extra={"node_id": node_id, "misleading_count": misleading},
                    )
            logger.debug(
                "CognitiveMemory.reinforce_misleading: node penalized",
                extra={"node_id": node_id, "salience_delta": -misleading_penalty},
            )

        edge_store = self._projection.edge_store
        seen: set[str] = set()
        for node_id in misleading_ids:
            edges_from = await edge_store.list_edges(from_id=node_id)
            edges_to = await edge_store.list_edges(to_id=node_id)
            for edge in [*edges_from, *edges_to]:
                eid = str(edge["edge_id"])
                if eid in seen:
                    continue
                seen.add(eid)
                await edge_store.adjust_weight(eid, -0.05)
                logger.debug(
                    "CognitiveMemory.reinforce_misleading: weakened edge",
                    extra={"edge_id": eid, "node_id": node_id, "weight_delta": -0.05},
                )
        logger.info(
            "CognitiveMemory.reinforce_misleading: edges weakened",
            extra={"node_count": len(misleading_ids), "edges_weakened": len(seen)},
        )

    # ------------------------------------------------------------------
    # Cache + conflict resolve (issue #260)
    # ------------------------------------------------------------------

    async def _emit(self, event: LithosEvent) -> None:
        """Emit an event, logging any failure without propagating."""
        try:
            await self._event_bus.emit(event)
        except Exception:
            logger.exception("Failed to emit %s event", event.type)

    async def cache_lookup(
        self,
        query: str | None = None,
        *,
        source_url: str | None = None,
        semantic_fallback: bool = False,
        min_similarity: float = CACHE_LOOKUP_MIN_SIMILARITY,
        max_age_hours: float | None = None,
        min_confidence: float = 0.5,
        limit: int = 3,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Check if fresh cached knowledge exists before doing expensive research.

        With ``source_url`` this is an identity check against the URL index.
        Only when no note from that URL passes ``tags`` does
        ``semantic_fallback`` add a semantic search; a stored but stale or
        low-confidence note from the URL is reported as such, not replaced by
        a neighbour. Without ``source_url`` it searches semantically and keeps
        candidates with similarity >= ``min_similarity``.

        Returns a hit envelope, a stale-reference envelope, or a clean miss,
        each carrying ``match`` (``"source_url"``, ``"semantic"`` or ``None``)
        and ``score`` (the similarity of a semantic match, else ``None``).
        Validation errors return ``{"status": "error", "code": ..., "message": ...}``.
        """
        if source_url is not None and not source_url.strip():
            source_url = None  # a blank URL means "no URL", not an identity check on ""
        logger.info(
            "lithos_cache_lookup query_len=%d source_url=%s semantic_fallback=%s",
            len(query or ""),
            source_url,
            semantic_fallback,
        )
        invalid = _validate_cache_lookup(
            has_query=bool(query and query.strip()),
            has_source_url=source_url is not None,
            semantic_fallback=semantic_fallback,
            min_similarity=min_similarity,
            max_age_hours=max_age_hours,
            min_confidence=min_confidence,
            limit=limit,
        )
        if invalid is not None:
            return invalid

        lookup_start = time.perf_counter()
        with get_tracer().start_as_current_span("lithos.cache_lookup") as span:
            span.set_attribute("lithos.tool", "lithos_cache_lookup")
            span.set_attribute("cache.source_url_used", source_url is not None)
            span.set_attribute("cache.semantic_fallback", semantic_fallback)
            try:
                match, candidates = await self._cache_lookup_candidates(
                    query,
                    source_url=source_url,
                    semantic_fallback=semantic_fallback,
                    min_similarity=min_similarity,
                    limit=limit,
                    tags=tags,
                )
            except SearchBackendError as exc:
                span.set_attribute("cache.search_error", True)
                _record_cache_lookup(lookup_start, "error_search_backend", match=None)
                return error_envelope(
                    "search_backend_error", f"Semantic search backend failed: {exc}"
                )

            hit, stale, evaluated = await self._evaluate_cache_candidates(
                candidates, min_confidence=min_confidence, max_age_hours=max_age_hours
            )
            span.set_attribute("cache.candidates_evaluated", evaluated)
            if hit is not None:
                outcome = "hit"
                envelope = _cache_envelope(document=hit[0], match=match, score=hit[1])
            elif stale is not None:
                outcome = "miss_stale"
                envelope = _cache_envelope(stale_id=stale[0], match=match, score=stale[1])
            else:
                outcome = "miss_clean"
                envelope = _cache_envelope()
            span.set_attribute("cache.hit", envelope["hit"])
            span.set_attribute("cache.stale_exists", envelope["stale_exists"])
            span.set_attribute("cache.match", envelope["match"] or "none")
            _record_cache_lookup(lookup_start, outcome, match=envelope["match"])
            return envelope

    async def _cache_lookup_candidates(
        self,
        query: str | None,
        *,
        source_url: str | None,
        semantic_fallback: bool,
        min_similarity: float,
        limit: int,
        tags: list[str] | None,
    ) -> tuple[str | None, list[_CacheCandidate]]:
        """Collect ``cache_lookup`` candidates and how they matched.

        Raises:
            SearchBackendError: The semantic path ran and its backend failed.
        """
        if source_url is not None:
            doc = await self._knowledge.find_by_source_url(source_url)
            if doc is not None and all(t in doc.metadata.tags for t in tags or ()):
                return "source_url", [(doc.id, None)]
            if not semantic_fallback:
                return None, []
        if not query:
            return None, []
        results = await asyncio.to_thread(
            self._search.semantic_search,
            query=query,
            limit=limit,
            threshold=min_similarity,
            tags=tags,
        )
        return "semantic", [(r.id, r.similarity) for r in results[:limit]]

    async def _evaluate_cache_candidates(
        self,
        candidates: list[_CacheCandidate],
        *,
        min_confidence: float,
        max_age_hours: float | None,
    ) -> tuple[tuple[KnowledgeDocument, float | None] | None, _CacheCandidate | None, int]:
        """Pick the best fresh candidate and the first stale one.

        Returns ``(hit, stale, evaluated)``. ``hit`` is the highest-confidence
        fresh doc with its score (ties go to the earlier, more similar
        candidate); ``stale`` is the first candidate rejected for staleness
        (``expires_at`` passed or older than ``max_age_hours``); ``evaluated``
        counts the candidates that could be read.
        """
        cutoff = (
            datetime.now(UTC) - timedelta(hours=max_age_hours)
            if max_age_hours is not None
            else None
        )
        fresh: list[tuple[KnowledgeDocument, float | None]] = []
        stale: _CacheCandidate | None = None
        evaluated = 0
        for doc_id, score in candidates:
            try:
                doc, _ = await self._knowledge.read(id=doc_id)
            except (FileNotFoundError, ValueError):
                continue
            evaluated += 1
            meta = doc.metadata
            if meta.confidence < min_confidence:
                continue
            too_old = cutoff is not None and normalize_datetime(meta.updated_at) < cutoff
            if meta.is_stale or too_old:
                if stale is None:
                    stale = (doc_id, score)
                continue
            fresh.append((doc, score))
        hit = max(fresh, key=lambda pair: pair[0].metadata.confidence) if fresh else None
        return hit, stale, evaluated

    async def conflict_resolve(
        self,
        edge_id: str,
        resolution: str,
        resolver: str,
        winner_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a contradiction between two notes.

        Sets ``conflict_state`` on a ``contradicts`` edge and, when superseded,
        records the supersedes link via ``KnowledgeManager.update``.
        """
        logger.info(
            "lithos_conflict_resolve edge_id=%s resolution=%s resolver=%s",
            edge_id,
            resolution,
            resolver,
        )
        tracer = get_tracer()
        # Component-level span: the tool-named span (and the lithos.tool
        # attribute) belongs to the MCP boundary, emitted by @tool_span().
        with tracer.start_as_current_span("lithos.memory.conflict_resolve"):
            valid_resolutions = {"accepted_dual", "superseded", "refuted", "merged"}
            if resolution not in valid_resolutions:
                return {
                    "status": "error",
                    "code": "invalid_input",
                    "message": (
                        f"Invalid resolution '{resolution}'. "
                        f"Must be one of: {', '.join(sorted(valid_resolutions))}"
                    ),
                }

            edge = await self.get_edge(edge_id)
            if edge is None:
                return {
                    "status": "error",
                    "code": "not_found",
                    "message": f"Edge '{edge_id}' not found",
                }

            if edge["type"] != "contradicts":
                return {
                    "status": "error",
                    "code": "invalid_input",
                    "message": (f"Edge '{edge_id}' is type '{edge['type']}', not 'contradicts'"),
                }

            from_id = str(edge["from_id"])
            to_id = str(edge["to_id"])

            loser_id: str | None = None
            if resolution == "superseded":
                if winner_id is None:
                    return {
                        "status": "error",
                        "code": "invalid_input",
                        "message": "winner_id is required when resolution is 'superseded'",
                    }
                if winner_id not in (from_id, to_id):
                    return {
                        "status": "error",
                        "code": "invalid_input",
                        "message": (
                            f"winner_id '{winner_id}' must be either "
                            f"from_id '{from_id}' or to_id '{to_id}'"
                        ),
                    }
                loser_id = to_id if winner_id == from_id else from_id

            # Check the resolver before anything changes: a refused id
            # (AgentIdError) must leave the edge and the winner untouched.
            assert self._coordination is not None, (
                "CognitiveMemory.conflict_resolve requires attach_coordination(...) before use."
            )
            await self._coordination.ensure_agent_known(resolver)

            updated = await self._projection.edge_store.update_conflict_resolution(
                edge_id,
                conflict_state=resolution,
                provenance_actor=resolver,
            )

            if not updated:
                return {
                    "status": "error",
                    "code": "update_failed",
                    "message": f"Edge '{edge_id}' could not be updated",
                }

            if resolution == "superseded" and winner_id is not None:
                # Route through intake so recording the supersedes link
                # re-indexes Search/graph and emits NOTE_UPDATED, instead of
                # the bypassing KnowledgeManager.update (Drift, task 681ac952).
                # Attributed to the real resolver — a genuine agent write, so
                # re-enrichment of the winner is legitimate, not a self-loop.
                await self._intake.note_update(
                    resolver,
                    NoteUpdateRequest(id=winner_id, supersedes=loser_id),
                )

            await self._emit(
                make_edge_upserted_event(
                    agent=resolver,
                    edge_id=edge_id,
                    from_id=from_id,
                    to_id=to_id,
                    edge_type="contradicts",
                    namespace=str(edge["namespace"]),
                    conflict_state=resolution,
                )
            )

            return {
                "status": "ok",
                "edge_id": edge_id,
                "conflict_state": resolution,
            }


async def recalibrate_salience(
    config: LithosConfig,
    floor: float,
    *,
    dry_run: bool = False,
) -> tuple[dict[str, float], dict[str, float] | None, int]:
    """Run the one-time salience floor backfill as a standalone maintenance op.

    Opens a :class:`StatsStore` for *config*, captures the before distribution, lifts
    decay-collapsed rows to *floor* (skipping explicit-negative-feedback nodes; unless
    *dry_run*), captures the after distribution, and closes — without starting the
    ``EnrichWorker``. Exposed here rather than in the CLI so entrypoints need not import
    ``lithos.lcma`` (ADR-0005 seam). Corrects the historical salience collapse
    (task ``e7d8ef60``).

    Returns ``(before, after_or_None, lifted_count)``; ``after`` is ``None`` for a dry
    run, where ``lifted_count`` is instead how many rows *would* be lifted.
    """
    store = StatsStore(config)
    await store.open()
    try:
        before = await store.salience_distribution(floor)
        if dry_run:
            would = await store.recalibrate_salience_floor(floor, dry_run=True)
            return before, None, would
        lifted = await store.recalibrate_salience_floor(floor)
        after = await store.salience_distribution(floor)
        return before, after, lifted
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# LLM eval suite — facade over lithos.lcma.eval for the CLI (ADR-0005 seam)
# ---------------------------------------------------------------------------


async def export_llm_calls(
    config: LithosConfig,
    *,
    since: datetime | None,
    model: str | None = None,
    shadow: bool = False,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Golden-set cases from the replayable call log; see ``lithos.lcma.eval.export``.

    Read-only on ``stats.db`` and the blob directory (WAL lets a live server keep
    writing). Returns ``(cases, rows_skipped_for_missing_blobs)``.
    """
    store = StatsStore(config)
    await store.open()
    try:
        blobs = BlobStore(config.storage.lithos_store_path / BLOB_SUBDIR)
        return await export_cases(
            store, blobs, since=since, model=model, shadow=shadow, limit=limit
        )
    finally:
        await store.close()


async def llm_call_log_report(
    config: LithosConfig, *, since: datetime | None, shadow: bool | None = False
) -> tuple[list[dict[str, Any]], str]:
    """Per-model summary of the call log plus its text rendering (the canary readout)."""
    store = StatsStore(config)
    await store.open()
    try:
        rows = await store.list_llm_calls(since=since, shadow=shadow)
    finally:
        await store.close()
    summaries = summarize_calls(rows)
    return summaries, format_report(summaries)


async def run_llm_eval(
    *,
    artefact: str,
    cases_path: Path,
    labels_path: Path | None,
    prices_path: Path | None,
    runs_dir: Path,
    llm_config: LlmConfig,
    limit: int | None = None,
    concurrency: int = 4,
    recorded_path: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[Path, dict[str, Any], str]:
    """Run (or score recorded completions for) a golden set; see ``lithos.lcma.eval.runner``.

    Returns the run file written under *runs_dir*, the run document, and its
    text summary. Never touches a store; the only I/O is the endpoint call
    and the run file.
    """
    if artefact != "edges":
        raise ValueError(f"unknown eval artefact {artefact!r} (only 'edges' exists)")
    cases = load_cases(cases_path, limit=limit)
    labels = load_labels(labels_path) if labels_path is not None else None
    if labels:
        problems = check_labels_cover_cases(labels, load_cases(cases_path))
        if problems:
            raise ValueError("labels do not match cases: " + "; ".join(problems[:5]))
    price = None
    if prices_path is not None and prices_path.exists():
        price = load_prices(prices_path).get(llm_config.model)
    if recorded_path is not None:
        recorded = {
            str(row["case_id"]): str(row["completion"])
            for row in (
                json.loads(line) for line in recorded_path.read_text().splitlines() if line.strip()
            )
        }
        results = results_from_recorded(cases, recorded)
    else:
        if llm_config.base_url is None:
            raise ValueError(
                "an endpoint (base_url) is required unless scoring recorded completions"
            )
        results = await run_cases(
            cases,
            llm_config,
            concurrency=concurrency,
            progress=(lambda r: progress(r.outcome)) if progress else None,
        )
    document = build_run_document(
        artefact=artefact,
        cases=cases,
        results=results,
        llm_config=llm_config,
        labels=labels,
        price=price,
        cases_path=cases_path,
        labels_path=labels_path,
        recorded=recorded_path is not None,
    )
    path = write_run(document, runs_dir)
    return path, document, format_run_summary(document)


def compare_llm_eval_runs(
    incumbent_path: Path, candidate_path: Path, *, apply_gate: bool, policy_path: Path | None
) -> tuple[str, bool | None]:
    """Markdown comparison of two run files, plus the gate verdict when asked (None otherwise)."""
    incumbent, candidate = load_run(incumbent_path), load_run(candidate_path)
    verdict = None
    if apply_gate:
        mismatch = evidence_mismatch(incumbent, candidate)
        if mismatch:
            raise ValueError(
                "refusing to gate runs over different evidence: " + "; ".join(mismatch)
            )
        policy = load_policy(policy_path) if policy_path is not None else None
        verdict = gate(incumbent["metrics"], candidate["metrics"], policy)
    text = format_comparison(incumbent, candidate, verdict)
    return text, (verdict.promotable if verdict is not None else None)


# ----------------------------------------------------------------------
# Retrieval eval (task b8a3f918): pool a query set, score a labelled pool
# ----------------------------------------------------------------------


def _lithos_version() -> str:
    try:
        return importlib.metadata.version("lithos-mcp")
    except importlib.metadata.PackageNotFoundError:  # source checkout without dist metadata
        return "unknown"


async def pool_retrieval_eval(
    *,
    memory: CognitiveMemory,
    search: SearchEngine,
    knowledge: KnowledgeManager,
    queries_path: Path,
    out_path: Path,
    data_dir: Path,
    depth: int = 10,
    text_chars: int = 600,
    progress: Callable[[str], None] | None = None,
) -> int:
    """Run every query through hybrid, semantic and retrieve and write the pooled cases.

    *memory* must be started; retrieval runs with ``record=False`` so the
    snapshot's stats store is left as it was, and as each query's ``caller``
    so agent-private notes are visible to retrieve exactly as they were to
    the caller. Returns the number of cases written. See
    ``lithos.lcma.eval.retrieval.pool``.
    """
    queries = retrieval_cases.load_queries(queries_path)
    _, note_count = await knowledge.list_all(limit=0)
    snapshot = retrieval_pool.snapshot_info(
        data_dir=str(data_dir), note_count=note_count, lithos_version=_lithos_version()
    )

    async def retrieve(
        query: str,
        *,
        limit: int,
        namespace_filter: list[str] | None,
        tags: list[str] | None,
        path_prefix: str | None,
        agent_id: str | None,
    ) -> dict[str, object]:
        return await memory.retrieve(
            query,
            limit=limit,
            namespace_filter=namespace_filter,
            tags=tags,
            path_prefix=path_prefix,
            agent_id=agent_id,
            record=False,
        )

    cases = await retrieval_pool.pool_queries(
        queries,
        search=search,
        knowledge=knowledge,
        retrieve=retrieve,
        snapshot=snapshot,
        depth=depth,
        text_chars=text_chars,
        progress=(lambda c: progress(c.case_id)) if progress else None,
    )
    retrieval_cases.write_jsonl(out_path, (retrieval_cases.case_to_dict(c) for c in cases))
    return len(cases)


def score_retrieval_eval(
    *,
    cases_paths: list[Path],
    labels_paths: list[Path],
    runs_dir: Path,
    k: int = 10,
    floor: float = 0.35,
) -> tuple[Path, dict[str, Any], str]:
    """Score one or more pooled case files against their labels; write the run document.

    Returns the run file, the document and its text report. Raises
    ``ValueError`` when a label points outside the loaded pools.
    """
    cases = retrieval_cases.load_retrieval_cases(cases_paths)
    labels = retrieval_cases.load_retrieval_labels(labels_paths)
    problems = retrieval_cases.check_labels_cover_cases(labels, cases)
    if problems:
        raise ValueError("labels do not match cases: " + "; ".join(problems[:5]))
    document = retrieval_report.build_run_document(
        cases=cases,
        labels=labels,
        cases_paths=cases_paths,
        labels_paths=labels_paths,
        k=k,
        floor=floor,
    )
    path = retrieval_report.write_run(document, runs_dir)
    return path, document, retrieval_report.format_report(document)
