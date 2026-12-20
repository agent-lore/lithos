"""Standard error types for Lithos.

This module defines the error hierarchy used across all Lithos components.
New error types should extend ``LithosError`` so callers can catch at the
appropriate level of specificity.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class LithosError(Exception):
    """Base error for all Lithos operations."""


class ConfigurationError(LithosError):
    """Invalid configuration whose details must not pass through pydantic.

    Deliberately NOT a ``ValueError``: raised from inside a pydantic
    validator, a ``ValueError`` is wrapped into a ``ValidationError`` whose
    structured forms (``.errors()`` / ``.json()``) capture the raw offending
    input — the entire config tree for a model validator, the field's own
    value for a field validator. Either way that can echo secrets such as
    ``lcma.llm.api_key``. This class propagates unwrapped, carrying only its
    (value-free) message.
    """


class SearchBackendError(LithosError):
    """One or more search backends failed.

    Attributes:
        backend_errors: Mapping of backend name to the exception raised,
            e.g. ``{"tantivy": RuntimeError("...")}`` for a single failure or
            ``{"tantivy": exc1, "chroma": exc2}`` when both backends fail.

    Distinguishing this from an empty result is the key contract: callers that
    receive ``SearchBackendError`` know the query *could not* be executed, not
    merely that no matching documents exist.
    """

    def __init__(self, message: str, backend_errors: dict[str, Exception]) -> None:
        super().__init__(message)
        self.backend_errors: dict[str, Exception] = backend_errors

    def __str__(self) -> str:
        detail = ", ".join(f"{backend}: {exc}" for backend, exc in self.backend_errors.items())
        return f"{super().__str__()} [{detail}]"


class SlugCollisionError(ValueError, LithosError):
    """Raised when a slug would collide with an existing document's slug.

    Attributes:
        slug: The slug that caused the collision.
        existing_id: The doc_id that already owns the slug.
    """

    def __init__(self, slug: str, existing_id: str) -> None:
        super().__init__(f"Slug {slug!r} already in use by document {existing_id!r}")
        self.slug = slug
        self.existing_id = existing_id


class IndexingError(LithosError):
    """All search backends failed during a write operation (index or remove).

    Attributes:
        backend_errors: Mapping of backend name to the exception raised.

    Partial failures (one backend succeeds) are logged as warnings and do not
    raise; this error is reserved for *total* failure where no backend could
    complete the operation.
    """

    def __init__(self, message: str, backend_errors: dict[str, Exception]) -> None:
        super().__init__(message)
        self.backend_errors: dict[str, Exception] = backend_errors

    def __str__(self) -> str:
        detail = ", ".join(f"{backend}: {exc}" for backend, exc in self.backend_errors.items())
        return f"{super().__str__()} [{detail}]"


class EmbeddingModelMismatchError(LithosError):
    """The semantic index was built with another embedding model than the configured one.

    Vectors from two models are not comparable, so the index is not opened: the
    operator either restores the setting or rebuilds the index. Rebuilding is
    never done implicitly, because on a large corpus it takes hours.

    Attributes:
        recorded: Model the index's vectors were built with.
        configured: Model ``search.embedding_model`` names now.
        store_path: Directory of the semantic index.
    """

    def __init__(self, *, recorded: str, configured: str, store_path: Path) -> None:
        super().__init__(
            f"The semantic index at {store_path} was built with embedding model "
            f"{recorded!r}, but search.embedding_model is now {configured!r}. "
            "Embeddings from different models cannot be compared, so Lithos will "
            "not open this index. Either set search.embedding_model "
            f"(LITHOS_SEARCH__EMBEDDING_MODEL) back to {recorded!r}, or rebuild the "
            "index for the new model: stop the server and run "
            "`lithos reindex --clear` (Docker: `docker/run.sh <env> reindex`)."
        )
        self.recorded = recorded
        self.configured = configured
        self.store_path = store_path


class CorpusScanError(LithosError):
    """An authoritative corpus scan could not read every known document.

    Raised by :meth:`~lithos.knowledge.KnowledgeManager.scan_corpus` when the
    number of documents read back is short of the number the metadata cache
    says exist — i.e. at least one note was unreadable during the scan.

    Distinguishing this from a genuinely smaller corpus is the key contract:
    reconcile treats its scan as the authoritative snapshot and *deletes*
    derived state for anything absent from it, so applying a plan built from a
    partial scan would silently drop the search-index entries, graph nodes, and
    ``derived_from`` edges of documents that still exist. Callers must fail or
    skip rather than reconcile against an incomplete corpus.

    Attributes:
        expected: Documents the metadata cache says exist.
        read: Documents actually read back.
    """

    def __init__(self, expected: int, read: int) -> None:
        self.expected = expected
        self.read = read
        super().__init__(
            f"corpus scan incomplete: read {read} of {expected} documents "
            f"({expected - read} unreadable)"
        )


class CoordinationError(LithosError):
    """A coordination operation failed validation.

    Carries a stable ``code`` and human ``message`` so the MCP layer can map it
    onto the standard ``{"status": "error", "code", "message"}`` envelope without
    re-deriving the reason. ``extra`` carries documented code-specific
    supplementary envelope keys (e.g. ``current_updated_at`` on
    ``version_conflict``); it must not name the canonical keys.
    """

    def __init__(self, code: str, message: str, *, extra: dict[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.extra: dict[str, Any] = extra or {}
        super().__init__(message)


class AgentIdError(LithosError):
    """An agent id was refused: malformed, a case variant of a registered id,
    or unregistered on a write.

    Deliberately NOT a ``CoordinationError`` subclass: every write path checks
    its ``agent``, including tools that do not map ``CoordinationError``, and
    the tool seam maps this one unconditionally so the caller always gets the
    message telling it which id to use. ``code`` is one of
    ``invalid_agent_id``, ``agent_id_case_mismatch`` or
    ``agent_not_registered``; ``extra`` carries ``existing_id``,
    ``suggested_id`` or ``similar_ids``. ``agent_id`` is the refused id, for
    the server's log and span (it is not added to the envelope).
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        agent_id: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.agent_id = agent_id
        self.extra: dict[str, Any] = extra or {}
        super().__init__(message)


class AmbiguousIdPrefixError(LithosError):
    """A short id prefix matched more than one task or note (task 83257ced).

    Deliberately NOT a ``CoordinationError`` subclass: it is raised from both
    the coordination and knowledge resolvers, and the tool seam maps it
    unconditionally — subclassing would make the mapping depend on
    ``except``-clause ordering. Never resolved silently; the caller must
    retry with a longer prefix or a full id from ``candidates``.

    Attributes:
        kind: ``"task"`` or ``"note"`` — the namespace searched.
        prefix: The ambiguous prefix as supplied.
        candidates: Capped list of ``{"id": ..., "title": ...}`` matches.
        field: Parameter name the prefix arrived in (e.g. ``from_task_id``).
    """

    def __init__(
        self,
        kind: str,
        prefix: str,
        candidates: list[dict[str, str]],
        *,
        field: str | None = None,
    ) -> None:
        self.kind = kind
        self.prefix = prefix
        self.candidates = candidates
        self.field = field
        where = f" ({field})" if field else ""
        self.message = (
            f"{kind.capitalize()} id prefix '{prefix}'{where} is ambiguous: "
            f"{len(candidates)} or more matches. Retry with a longer prefix or a "
            f"full id from candidates."
        )
        super().__init__(self.message)


class CognitiveMemoryError(LithosError):
    """Base error for any failure originating inside CognitiveMemory.

    Catch this to handle "the cognitive memory subsystem could not satisfy
    the request" without caring which sub-component failed.
    """


class ScoutFailure(CognitiveMemoryError):
    """A single retrieval scout's backend raised.

    Caught inside the retrieve orchestrator so one bad scout does not kill the
    whole retrieve. Carried as an exception type (rather than a bare log line) so
    the boundary can both log it with context and report degraded mode — the
    failed scout surfaces in the envelope's ``degraded``/``failed_scouts`` fields
    and bumps the ``lcma_scout_failures`` counter.

    Attributes:
        scout: The canonical scout name (e.g. ``"scout_vector"``).
        cause: The underlying exception the scout raised.
    """

    def __init__(self, scout: str, cause: BaseException) -> None:
        super().__init__(f"scout {scout!r} failed: {cause}")
        self.scout = scout
        self.cause = cause


class RetrieveTimeout(CognitiveMemoryError):
    """Retrieve exceeded its configured wall-clock budget.

    Reserved for the Phase A gather timeout (when LcmaConfig grows the knob).
    Defined now so #258/#259/#260 — and a future timeout slice — share one
    base hierarchy.
    """


class LlmError(CognitiveMemoryError):
    """Background LLM synthesis call failed (transport, HTTP, or malformed body).

    Raised only inside the ``lithos-enrich`` worker; enrichment catches it and
    completes the item without synthesis — an LLM outage must never fail or
    requeue the surrounding enrich work.
    """
