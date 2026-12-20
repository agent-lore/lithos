"""Configuration management for Lithos."""

import logging
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from lithos.errors import ConfigurationError

logger = logging.getLogger(__name__)

# Canonical LCMA note_type values — must match VALID_NOTE_TYPES in frontmatter_codec.py
_LCMA_NOTE_TYPES = frozenset(
    {"observation", "agent_finding", "summary", "concept", "task_record", "hypothesis"}
)

# Default rerank weights keyed by scout name (minus scout_ prefix).
#
# Lexical is weighted at or above vector so exact-term-match notes are not
# structurally dominated by semantically-adjacent vector hits on a cold KB
# (see #179). Previously vector=0.25, lexical=0.18 which gave vector-only
# candidates a built-in edge of ~0.07 on top of any normalisation noise.
# Weights must sum to 1.0 — enforced by LcmaConfig validator.
_DEFAULT_RERANK_WEIGHTS: dict[str, float] = {
    "vector": 0.21,
    "lexical": 0.22,
    "exact_alias": 0.10,
    "tags_recency": 0.07,
    "freshness": 0.04,
    "provenance": 0.04,
    "task_context": 0.04,
    "graph": 0.13,
    "coactivation": 0.10,
    "source_url": 0.05,
}

_DEFAULT_NOTE_TYPE_PRIORS: dict[str, float] = {
    "agent_finding": 0.6,
    "concept": 0.45,
    "hypothesis": 0.5,
    "observation": 0.5,
    "summary": 0.55,
    "task_record": 0.35,
}


class ServerConfig(BaseModel):
    """Server configuration."""

    transport: Literal["stdio", "http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    watch_files: bool = True


class StorageConfig(BaseModel):
    """Storage paths configuration."""

    data_dir: Path = Path("./data")
    knowledge_subdir: str = "knowledge"
    max_content_size_bytes: int = 1_000_000

    @property
    def knowledge_path(self) -> Path:
        """Get absolute path to knowledge directory."""
        return self.data_dir / self.knowledge_subdir

    @property
    def tantivy_path(self) -> Path:
        """Get path to Tantivy index."""
        return self.data_dir / ".tantivy"

    @property
    def chroma_path(self) -> Path:
        """Get path to ChromaDB data."""
        return self.data_dir / ".chroma"

    @property
    def graph_path(self) -> Path:
        """Get path to graph cache."""
        return self.data_dir / ".graph"

    @property
    def lithos_store_path(self) -> Path:
        """Get path to .lithos/ store directory (SQLite DBs, receipts, migrations)."""
        return self.data_dir / ".lithos"

    @property
    def coordination_db_path(self) -> Path:
        """Get path to coordination database."""
        return self.lithos_store_path / "coordination.db"

    @property
    def edges_db_path(self) -> Path:
        """Get path to LCMA edges database."""
        return self.lithos_store_path / "edges.db"

    @property
    def stats_db_path(self) -> Path:
        """Get path to LCMA stats database."""
        return self.lithos_store_path / "stats.db"


class SearchConfig(BaseModel):
    """Search configuration."""

    embedding_model: str = "all-MiniLM-L6-v2"
    semantic_threshold: float = 0.3
    max_results: int = 50
    chunk_size: int = 500
    chunk_max: int = 1000
    # Device for the SentenceTransformer embedder. ``"auto"`` (the default)
    # lets sentence-transformers pick — CUDA when available, else CPU —
    # matching the historical behaviour. Explicit values (``"cpu"``,
    # ``"cuda"``, ``"cuda:0"``, …) are passed straight through. Tests force
    # ``"cpu"`` to avoid the GPU-memory accumulation that piles up across
    # function-scoped fixture rebuilds; see issue #272.
    device: str = "auto"


class CoordinationConfig(BaseModel):
    """Coordination configuration."""

    claim_default_ttl_minutes: int = 60
    claim_max_ttl_minutes: int = 480
    # Refuse a write whose ``agent`` is not in the registry
    # (``agent_not_registered``): agents register once with
    # ``lithos_agent_register`` and reuse their id. Off, a well-formed new id
    # is created on its first write. Malformed and case-variant ids are
    # refused either way.
    require_registered_agents: bool = True


class TelemetryConfig(BaseModel):
    """OpenTelemetry configuration."""

    enabled: bool = False
    endpoint: str | None = None  # OTLP HTTP endpoint, e.g. "http://otel-collector:4318"
    console_fallback: bool = False  # Print spans to stdout when no endpoint
    service_name: str = "lithos"
    # OTEL deployment.environment (e.g. "dev", "staging", "production")
    environment: str | None = None
    export_interval_ms: int = 30_000  # Metrics export interval


class IndexConfig(BaseModel):
    """Index configuration."""

    rebuild_on_start: bool = False
    watch_debounce_ms: int = 500


class EventsConfig(BaseModel):
    """Internal event bus configuration."""

    enabled: bool = True
    event_buffer_size: int = 500
    subscriber_queue_size: int = 100

    # SSE delivery surface
    sse_enabled: bool = True
    max_sse_clients: int = 50


#: Reasoning-effort values accepted by the OpenAI Chat Completions API and
#: OpenRouter's ``reasoning_effort`` pass-through. ``none`` disables reasoning.
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})

#: Request fields ``extra_body`` may not override: the model identity and the
#: prompt are owned by the engine, never by deployment config.
_EXTRA_BODY_RESERVED = frozenset({"model", "messages"})


class LlmConfig(BaseModel):
    """OpenAI-compatible chat-completions endpoint for background LLM synthesis (WS1).

    Synthesis is enabled iff ``base_url`` is set — one knob that cannot disagree
    with itself; unsetting it is the operational kill switch. An empty or
    whitespace-only ``base_url`` (common when deployment tooling exports blank
    env vars) normalises to ``None`` — i.e. disabled — rather than producing a
    client that fails on every call. The endpoint may be local (Ollama/
    llama.cpp/vLLM ``/v1`` shims keep privacy-first deployments whole) or a
    hosted API. Calls happen only inside the ``lithos-enrich`` background
    worker, never on the retrieve hot path.
    """

    # Defense in depth against echoing the api_key through ValidationErrors:
    # 1. All validation below is FIELD-level, never a model validator — a model
    #    validator's structured error (ValidationError.errors()/.json()) carries
    #    the entire raw input dict including the unwrapped api_key, and
    #    hide_input_in_errors only redacts the *printed* form. A field
    #    validator's error input is limited to that field's own value.
    # 2. hide_input_in_errors additionally redacts printed/str() forms.
    model_config = ConfigDict(hide_input_in_errors=True)

    base_url: str | None = None
    # validate_default: the "model required when enabled" check must also fire
    # when model is simply omitted (field validators skip defaults otherwise).
    model: str = Field(default="", validate_default=True)
    api_key: SecretStr | None = None
    timeout_seconds: float = Field(default=120.0, gt=0.0)
    # Cap on completion tokens per call. Reasoning models (gpt-5 family etc.)
    # spend completion budget on hidden reasoning BEFORE emitting text — a tight
    # cap truncates them into null/cut-off content (observed on gpt-5-mini at
    # 1024 with production prompts: 979/1024 spent). The cap is protective, not
    # a spend target, so a generous default costs nothing on non-reasoning
    # models.
    max_output_tokens: int = Field(default=4096, gt=0)
    # Budget bounds: a UTC-day *soft* token ceiling plus a per-drain-cycle call
    # cap. Admission is check-before-call with the actual spend recorded after
    # the call, so the ledger can overshoot the ceiling by at most the final
    # call's tokens (one in-process worker per stats.db; calls are sequential).
    # Exhaustion skips synthesis (observable via telemetry) — never blocks
    # the rest of enrichment.
    daily_token_budget: int = Field(default=250_000, ge=0)
    max_calls_per_drain: int = Field(default=10, ge=0)
    # Typed-edge inference: adjudications below the floor are discarded.
    confidence_floor: float = Field(default=0.6, ge=0.0, le=1.0)
    neighbour_k: int = Field(default=5, ge=1)
    # Candidate similarity band: near-duplicates (related_to's job) and
    # far-off pairs both waste adjudication tokens.
    min_similarity: float = Field(default=0.35, ge=0.0, le=1.0)
    max_similarity: float = Field(default=0.92, ge=0.0, le=1.0)
    # Characters of each note's text the adjudicator sees (title excluded): its
    # date/source line, summary head and, room permitting, the matching chunk.
    note_chars: int = Field(default=1200, gt=0)
    # OpenRouter app attribution, sent as HTTP-Referer / X-OpenRouter-Title.
    # OpenRouter keys an app on the referer URL, so each deployment needs its
    # own app_url (not just its own title) for its spend to be reported
    # separately. Other endpoints ignore both headers.
    app_url: str = "https://github.com/agent-lore/lithos"
    app_title: str = "lithos"
    # Request shaping for reasoning models. ``reasoning_effort`` is sent as the
    # top-level Chat Completions field (OpenAI and OpenRouter both accept it for
    # the gpt-5/gpt-6 families); ``none`` switches hidden reasoning off, which
    # is OpenAI's recommended starting point for a GPT-4.x-style workload on
    # GPT-6 Luna. Unset leaves the provider default in place. ``temperature``
    # is omitted from the request when None, and the client also omits it
    # whenever reasoning is on (OpenAI rejects sampling parameters alongside
    # reasoning). ``extra_body`` is merged last, verbatim, for provider knobs
    # the schema does not model (Ollama ``think``, vLLM ``chat_template_kwargs``,
    # OpenRouter ``provider`` routing); its env form is a JSON object.
    reasoning_effort: str | None = None
    temperature: float | None = Field(default=0.1, ge=0.0, le=2.0)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    # Replayable call log (eval suite E1): every adjudication call is stored
    # verbatim (stats.db llm_call_log + content-addressed blobs) for this many
    # days, then swept by the daily enrich sweep. 0 disables the log.
    call_log_retention_days: int = Field(default=30, ge=0)

    @property
    def enabled(self) -> bool:
        return self.base_url is not None

    @property
    def reasoning_on(self) -> bool:
        """True when the request asks the provider for hidden reasoning."""
        return self.reasoning_effort is not None and self.reasoning_effort != "none"

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _normalize_reasoning_effort(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            if stripped not in REASONING_EFFORTS:
                raise ValueError(
                    f"lcma.llm.reasoning_effort must be one of {sorted(REASONING_EFFORTS)}"
                )
            return stripped
        return value

    @field_validator("extra_body", mode="after")
    @classmethod
    def _check_extra_body_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        clash = _EXTRA_BODY_RESERVED & set(value)
        if clash:
            raise ValueError(f"lcma.llm.extra_body must not set {sorted(clash)}")
        return value

    @field_validator("base_url", mode="before")
    @classmethod
    def _normalize_base_url(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("base_url", mode="after")
    @classmethod
    def _check_base_url_scheme(cls, value: str | None) -> str | None:
        if value is not None and not value.lower().startswith(("http://", "https://")):
            raise ValueError("lcma.llm.base_url must be an http:// or https:// URL")
        return value

    @field_validator("api_key", mode="before")
    @classmethod
    def _check_api_key_header_safe(cls, value: object) -> object:
        """Reject api_key values that cannot travel safely in an HTTP header.

        Header-unsafe keys must never reach the client: h11 echoes the raw
        offending header bytes (``Authorization: Bearer <key>`` included) into
        its LocalProtocolError, and a non-ASCII key raises UnicodeEncodeError
        whose repr carries the full value. Outer whitespace is stripped —
        file-backed secrets commonly carry a trailing newline — and an
        empty/whitespace-only value normalises to None (disabled), matching
        base_url.

        Every rejection raises ConfigurationError, never ValueError: a
        ValueError here would become a ValidationError whose structured
        .errors()/.json() echo the offending value as the field input — the
        exact leak this validator exists to close. Messages are value-free
        for the same reason.
        """
        if value is None:
            return None
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if not isinstance(value, str):
            raise ConfigurationError("lcma.llm.api_key must be a string (offending value withheld)")
        stripped = value.strip()
        if not stripped:
            return None
        if not (stripped.isascii() and stripped.isprintable() and " " not in stripped):
            raise ConfigurationError(
                "lcma.llm.api_key contains whitespace, control, or non-ASCII "
                "characters (offending value withheld); only visible ASCII is supported"
            )
        return stripped

    @field_validator("model", mode="after")
    @classmethod
    def _check_model_present_when_enabled(cls, value: str, info: ValidationInfo) -> str:
        # base_url precedes model in field order, so it is already validated
        # and present in info.data (absent if it failed its own validation).
        if info.data.get("base_url") is not None and not value.strip():
            raise ValueError("lcma.llm.model is required when lcma.llm.base_url is set")
        return value

    @field_validator("app_url", "app_title", mode="after")
    @classmethod
    def _check_attribution_header_safe(cls, value: str, info: ValidationInfo) -> str:
        stripped = value.strip()
        if not (stripped and stripped.isascii() and stripped.isprintable()):
            raise ValueError(
                f"lcma.llm.{info.field_name} must be non-empty printable ASCII "
                "(it is sent as an HTTP header)"
            )
        if info.field_name == "app_url" and not stripped.lower().startswith(
            ("http://", "https://")
        ):
            raise ValueError("lcma.llm.app_url must be an http:// or https:// URL")
        return stripped

    @field_validator("max_similarity", mode="after")
    @classmethod
    def _check_similarity_band(cls, value: float, info: ValidationInfo) -> float:
        min_similarity = info.data.get("min_similarity")
        if min_similarity is not None and min_similarity >= value:
            raise ValueError("lcma.llm.min_similarity must be < max_similarity")
        return value


class LcmaConfig(BaseModel):
    """LCMA (Lithos Cognitive Memory Architecture) configuration subtree."""

    # Secret-bearing subtree (llm.api_key): see the note on LithosConfig's
    # model_config — every model that can be a construction entry point must
    # hide raw input in its own ValidationErrors.
    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = True
    enrich_drain_interval_minutes: int = 5
    rerank_weights: dict[str, float] = Field(default_factory=lambda: dict(_DEFAULT_RERANK_WEIGHTS))
    note_type_priors: dict[str, float] = Field(
        default_factory=lambda: dict(_DEFAULT_NOTE_TYPE_PRIORS)
    )
    temperature_default: float = 0.5
    temperature_edge_threshold: int = 50
    wm_eviction_days: int = 7
    max_enrich_attempts: int = 3
    decay_inactive_days: int = 7
    sweep_interval_hours: int = 24
    sweep_startup_delay_minutes: int = 10
    llm: LlmConfig = Field(default_factory=LlmConfig)
    # Max entities the extractor keeps per document; backstop against
    # citation/glossary explosions (#320). 0 disables the cap.
    entity_max_per_doc: int = Field(default=50, ge=0)

    # --- Salience recalibration (task e7d8ef60) -------------------------------
    # Time-based decay erodes salience toward this non-zero floor, not to zero, so an
    # idle-but-harmless note keeps a meaningful baseline instead of collapsing to a
    # uniform ~0 rerank penalty. Explicit negative feedback may still push below it.
    # The decay slope/cap and the reinforcement deltas were previously hardcoded
    # literals in enrich.py / cognitive_memory.py; they are exposed here so the
    # calibration harness (and WS6 metamemory) can tune them without a code change.
    salience_floor: float = Field(default=0.3, ge=0.0, le=1.0)
    salience_decay_per_day: float = Field(default=0.005, ge=0.0)
    salience_decay_daily_cap: float = Field(default=0.1, ge=0.0)
    salience_cited_boost: float = Field(default=0.02, ge=0.0)
    salience_consolidation_boost: float = Field(default=0.01, ge=0.0)
    salience_misleading_penalty: float = Field(default=0.05, ge=0.0)
    salience_ignored_penalty: float = Field(default=0.02, ge=0.0)

    # --- Rerank composite weights ----------------------------------------------
    # Added to the scout-weighted base score; these are outside the rerank_weights
    # bucket (which must sum to 1.0) and need not normalise.
    rerank_salience_weight: float = Field(default=0.1, ge=0.0)
    rerank_note_type_weight: float = Field(default=0.1, ge=0.0)
    rerank_usage_weight: float = Field(default=0.1, ge=0.0)

    # --- Usage signal (non-decaying popularity term, retrieve.py rerank) -------
    # log-scaled retrieval frequency + exponential recency, from live node_stats
    # counters already fetched during rerank. See lithos.lcma.salience.usage_score.
    usage_freq_weight: float = Field(default=0.6, ge=0.0)
    usage_recency_weight: float = Field(default=0.4, ge=0.0)
    usage_recency_halflife_days: float = Field(default=14.0, gt=0.0)
    usage_freq_norm_k: float = Field(default=20.0, gt=0.0)

    # NOTE (secret redaction): these MUST stay field validators. A model
    # validator on this class that raises ValueError produces a
    # ValidationError whose structured forms (.errors()/.json()) carry the
    # whole lcma input dict — including llm.api_key. A field validator's
    # error input is scoped to that field's own value.
    @field_validator("rerank_weights", mode="after")
    @classmethod
    def _fill_and_renormalize_rerank_weights(cls, value: dict[str, float]) -> dict[str, float]:
        valid_keys = set(_DEFAULT_RERANK_WEIGHTS.keys())
        unknown = set(value.keys()) - valid_keys
        if unknown:
            raise ValueError(
                f"Unknown rerank_weights keys: {sorted(unknown)}. "
                f"Allowed keys: {sorted(valid_keys)}"
            )
        # Fill missing keys with defaults and renormalize
        missing = valid_keys - set(value.keys())
        if missing:
            filled = {**value, **{key: _DEFAULT_RERANK_WEIGHTS[key] for key in missing}}
            total = sum(filled.values())
            if total <= 0:
                raise ValueError(
                    f"rerank_weights sum must be positive after filling missing keys, got {total:.4f}"
                )
            return {k: v / total for k, v in filled.items()}
        # All keys present — assert sum ≈ 1.0
        total = sum(value.values())
        if abs(total - 1.0) > 0.01:
            raise ValueError(f"rerank_weights must sum to ~1.0, got {total:.4f}")
        return value

    @field_validator("note_type_priors", mode="after")
    @classmethod
    def _fill_and_validate_note_type_priors(cls, value: dict[str, float]) -> dict[str, float]:
        unknown = set(value.keys()) - _LCMA_NOTE_TYPES
        if unknown:
            raise ValueError(
                f"Unknown note_type_priors keys: {sorted(unknown)}. "
                f"Allowed keys: {sorted(_LCMA_NOTE_TYPES)}"
            )
        # Fill missing keys with differentiated defaults
        return {**_DEFAULT_NOTE_TYPE_PRIORS, **value}


class LithosConfig(BaseSettings):
    """Main Lithos configuration."""

    # hide_input_in_errors: ValidationErrors are formatted by the OUTERMOST
    # validating model, so the root settings class must hide raw input or a
    # failed validation anywhere in the tree echoes sibling values — including
    # unwrapped secrets like lcma.llm.api_key — into logs/CI output.
    # env_ignore_empty: deployment tooling (docker compose pass-through with
    # empty defaults) exports blank env vars for unset settings; treat them as
    # unset instead of failing int/float parsing on "".
    model_config = SettingsConfigDict(
        env_prefix="LITHOS_",
        env_nested_delimiter="__",
        extra="ignore",
        hide_input_in_errors=True,
        env_ignore_empty=True,
    )

    server: ServerConfig = Field(default_factory=ServerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    coordination: CoordinationConfig = Field(default_factory=CoordinationConfig)
    index: IndexConfig = Field(default_factory=IndexConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    events: EventsConfig = Field(default_factory=EventsConfig)
    lcma: LcmaConfig = Field(default_factory=LcmaConfig)

    @model_validator(mode="after")
    def _apply_backward_compat_env_overrides(self) -> "LithosConfig":
        """Apply backward-compatible flat env var overrides.

        Handles: LITHOS_DATA_DIR, LITHOS_PORT, LITHOS_HOST,
        LITHOS_OTEL_ENABLED, OTEL_EXPORTER_OTLP_ENDPOINT, LITHOS_ENVIRONMENT

        Env vars are only applied when the corresponding field was **not**
        explicitly set via a constructor argument.  This means
        ``LithosConfig(storage=StorageConfig(data_dir=tmp))`` is respected
        even when ``LITHOS_DATA_DIR`` is set in the environment.

        Secret-redaction invariant: this validator (and any future model
        validator on this class or LcmaConfig) must never raise ValueError —
        the resulting ValidationError's .errors()/.json() would echo the whole
        raw config tree, including lcma.llm.api_key. Raise
        :class:`lithos.errors.ConfigurationError` instead.
        """
        if (data_dir := os.environ.get("LITHOS_DATA_DIR")) and (
            "data_dir" not in self.storage.model_fields_set
        ):
            self.storage.data_dir = Path(data_dir)
            logger.debug("Config env override: LITHOS_DATA_DIR=%s", data_dir)
        if (port := os.environ.get("LITHOS_PORT")) and ("port" not in self.server.model_fields_set):
            try:
                self.server.port = int(port)
                logger.debug("Config env override: LITHOS_PORT=%s", port)
            except ValueError:
                # ConfigurationError, NOT ValueError: a ValueError raised from
                # this root model validator becomes a ValidationError whose
                # .errors()/.json() capture the entire raw config tree —
                # including lcma.llm.api_key. ConfigurationError propagates
                # unwrapped, carrying only this message.
                raise ConfigurationError(
                    f"LITHOS_PORT must be a valid integer, got {port!r}"
                ) from None
        if (host := os.environ.get("LITHOS_HOST")) and ("host" not in self.server.model_fields_set):
            self.server.host = host
            logger.debug("Config env override: LITHOS_HOST=%s", host)
        if (otel_enabled := os.environ.get("LITHOS_OTEL_ENABLED")) and (
            "enabled" not in self.telemetry.model_fields_set
        ):
            self.telemetry.enabled = otel_enabled.lower() in ("1", "true")
            logger.debug("Config env override: LITHOS_OTEL_ENABLED=%s", otel_enabled)
        if (otlp_endpoint := os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")) and (
            "endpoint" not in self.telemetry.model_fields_set
        ):
            self.telemetry.endpoint = otlp_endpoint
            logger.debug("Config env override: OTEL_EXPORTER_OTLP_ENDPOINT=%s", otlp_endpoint)
        if (env_name := os.environ.get("LITHOS_ENVIRONMENT")) and (
            "environment" not in self.telemetry.model_fields_set
        ):
            self.telemetry.environment = env_name
            logger.debug("Config env override: LITHOS_ENVIRONMENT=%s", env_name)
        return self

    @classmethod
    def from_yaml(cls, path: Path) -> "LithosConfig":
        """Load configuration from YAML file."""
        if not path.exists():
            logger.warning(
                "Config file not found, using defaults: path=%s",
                path,
                extra={"config_path": str(path)},
            )
            return cls()

        with open(path) as f:
            data = yaml.safe_load(f) or {}

        logger.info("Config loaded from file: path=%s", path, extra={"config_path": str(path)})
        return cls(**data)

    def ensure_directories(self) -> None:
        """Create all required directories."""
        self.storage.knowledge_path.mkdir(parents=True, exist_ok=True)
        self.storage.tantivy_path.mkdir(parents=True, exist_ok=True)
        self.storage.chroma_path.mkdir(parents=True, exist_ok=True)
        self.storage.graph_path.mkdir(parents=True, exist_ok=True)
        self.storage.lithos_store_path.mkdir(parents=True, exist_ok=True)


# Global config instance (set during startup)
_config: LithosConfig | None = None


def load_config(path: str | None = None) -> LithosConfig:
    """Load configuration from file and/or environment.

    Args:
        path: Optional path to YAML config file

    Returns:
        Loaded configuration with environment overrides applied
    """
    # Start with defaults or load from file; env var overrides are applied
    # automatically via LithosConfig._apply_backward_compat_env_overrides.
    if path:
        config_path = Path(path)
        return LithosConfig.from_yaml(config_path) if config_path.exists() else LithosConfig()
    return LithosConfig()


def get_config() -> LithosConfig:
    """Get the global configuration instance."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def set_config(config: LithosConfig) -> None:
    """Set the global configuration instance."""
    if config is None:
        raise TypeError("config must be a LithosConfig instance, not None")
    global _config
    _config = config


def _reset_config() -> None:
    """Reset the global config to None. For testing only."""
    global _config
    _config = None
