"""Pytest configuration and fixtures."""

import os

# Hide the GPU from the test process before importing anything that
# transitively imports torch (lithos.search → sentence_transformers →
# torch). With a GPU visible, PyTorch lazily initialises a CUDA context
# on first probe (``torch.cuda.is_available()``, sentence-transformers'
# device-detect path) and cuDNN/cuBLAS reserve ~4 GiB on the device
# even when every model is constructed with ``device="cpu"``. Issue
# #272 covers the long form. ``setdefault`` keeps this overridable: a
# developer who really wants a GPU for a debug session can set
# ``CUDA_VISIBLE_DEVICES=0`` explicitly before running pytest.
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")

import gc
import logging
import shutil
import tempfile
import threading
from collections.abc import AsyncGenerator, Generator
from pathlib import Path

import pytest
import pytest_asyncio

from lithos.config import (
    CoordinationConfig,
    LithosConfig,
    SearchConfig,
    StorageConfig,
    _reset_config,
    set_config,
)
from lithos.coordination import CoordinationService
from lithos.graph import KnowledgeGraph
from lithos.knowledge import KnowledgeManager
from lithos.logging_config import _HANDLER_MARKER
from lithos.search import SearchEngine
from lithos.server import LithosServer

# Env vars that the LithosConfig model_validator reads.
_LITHOS_ENV_VARS = (
    "LITHOS_DATA_DIR",
    "LITHOS_PORT",
    "LITHOS_HOST",
    "LITHOS_OTEL_ENABLED",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
)


def _aiosqlite_worker_threads() -> list[threading.Thread]:
    """Return all currently-alive aiosqlite worker threads.

    aiosqlite's Connection class subclasses threading.Thread; its instances
    are named after the class (``Connection``) when not given an explicit
    name, so we filter by target-class name.
    """
    workers: list[threading.Thread] = []
    for t in threading.enumerate():
        if not t.is_alive():
            continue
        # aiosqlite.core.Connection sets name to class name by default
        cls_name = type(t).__name__
        if cls_name == "Connection" and type(t).__module__.startswith("aiosqlite"):
            workers.append(t)
    return workers


@pytest.fixture(autouse=True)
def _detect_aiosqlite_thread_leaks(request: pytest.FixtureRequest) -> Generator[None, None, None]:
    """Fail tests that leak aiosqlite worker threads.

    Aiosqlite spawns a non-daemon worker thread per Connection, joined only
    via ``await db.close()``. A leaked connection keeps the thread alive
    past test teardown, eventually blocking process exit on CI (#172).

    Only active when LITHOS_DETECT_THREAD_LEAKS=1 to keep normal runs fast.
    """
    if os.environ.get("LITHOS_DETECT_THREAD_LEAKS") != "1":
        yield
        return

    before = {t.ident for t in _aiosqlite_worker_threads()}
    yield
    after = _aiosqlite_worker_threads()
    leaked = [t for t in after if t.ident not in before]
    if leaked:
        # Some leaked Connection objects become collectible only after the test
        # frame unwinds; give them one GC cycle before declaring a leak.
        gc.collect()
        after_gc = _aiosqlite_worker_threads()
        leaked = [t for t in after_gc if t.ident not in before]
    if leaked:
        names = ", ".join(t.name for t in leaked)
        pytest.fail(
            f"{request.node.nodeid} leaked {len(leaked)} aiosqlite worker thread(s): {names}",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _evict_lithos_log_handlers() -> Generator[None, None, None]:
    """Drop Lithos-marked root-logger handlers before and after each test.

    Regression guard for #173: when a test invokes the CLI via Click's
    ``CliRunner``, the CLI calls ``setup_logging()``, which attaches a
    ``StreamHandler`` pinned to the runner's captured ``sys.stderr``.
    When the runner finishes, it closes the captured buffer, but the
    handler remains on the root logger with a closed stream reference.
    Any later log emit raises ``ValueError: I/O operation on closed
    file``, surfacing as a flaky test. Evicting our handler between
    tests isolates that state.
    """
    root = logging.getLogger()

    def _evict() -> None:
        root.handlers = [h for h in root.handlers if not getattr(h, _HANDLER_MARKER, False)]

    _evict()
    yield
    _evict()


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """Create a temporary directory for test data."""
    tmp = Path(tempfile.mkdtemp())
    yield tmp
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture
def test_config(
    temp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[LithosConfig, None, None]:
    """Create test configuration with temporary directories.

    Clears all LITHOS_* env vars that the model_validator would read, so
    constructor arguments are always respected.
    """
    for var in _LITHOS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    # Pin the embedder to CPU for tests. The function-scoped ``server``
    # fixture rebuilds the SentenceTransformer per test; on CUDA hosts
    # PyTorch's caching allocator and ChromaDB workspaces accumulate
    # ~20 GB of VRAM across a full integration run (issue #272). Tests
    # don't need a GPU — MiniLM-L6 on CPU embeds the few short docs
    # each test produces in well under a second.
    # Tests write under many made-up agent ids without registering them;
    # tests/test_agent_id_checks.py covers the check switched on.
    config = LithosConfig(
        storage=StorageConfig(data_dir=temp_dir),
        search=SearchConfig(device="cpu"),
        coordination=CoordinationConfig(require_registered_agents=False),
    )
    config.ensure_directories()
    set_config(config)
    yield config
    _reset_config()  # Use _reset_config() not set_config(None) — the latter now raises TypeError


@pytest.fixture
def knowledge_manager(test_config: LithosConfig) -> KnowledgeManager:
    """Create knowledge manager for testing."""
    return KnowledgeManager(test_config)


@pytest_asyncio.fixture
async def search_engine(test_config: LithosConfig) -> SearchEngine:
    """Create search engine for testing."""
    return await SearchEngine.create(test_config)


@pytest.fixture
def knowledge_graph(test_config: LithosConfig) -> KnowledgeGraph:
    """Create knowledge graph for testing."""
    return KnowledgeGraph(test_config)


@pytest_asyncio.fixture
async def coordination_service(
    test_config: LithosConfig,
) -> AsyncGenerator[CoordinationService, None]:
    """Create coordination service for testing."""
    service = CoordinationService(test_config)
    await service.initialize()
    yield service


@pytest_asyncio.fixture
async def server(test_config: LithosConfig) -> AsyncGenerator[LithosServer, None]:
    """Create server for integration testing."""
    srv = LithosServer(test_config)
    await srv.initialize()
    yield srv
    await srv.shutdown()


# Sample test data
@pytest.fixture
def sample_markdown() -> str:
    """Sample markdown content for testing."""
    return """This is a test document with some content.

It has multiple paragraphs and [[wiki-links]] to other documents.

## Section One

Some text about topic A with a link to [[another-doc|Another Document]].

## Section Two

More content here about topic B.
"""


@pytest.fixture
def sample_documents() -> list[dict]:
    """Sample documents for bulk testing."""
    return [
        {
            "title": "Python Best Practices",
            "content": "Use type hints, write tests, follow PEP 8. See [[testing-guide]] for more.",
            "tags": ["python", "best-practices"],
        },
        {
            "title": "Testing Guide",
            "content": "Write Python unit tests with pytest. Use fixtures for setup. Mock external dependencies.",
            "tags": ["testing", "python"],
        },
        {
            "title": "Docker Deployment",
            "content": "Use multi-stage builds. Keep images small. Use docker-compose for local dev.",
            "tags": ["docker", "deployment"],
        },
        {
            "title": "API Design",
            "content": "REST APIs should be stateless. Use proper HTTP methods. Version your APIs.",
            "tags": ["api", "design"],
        },
        {
            "title": "Database Optimization",
            "content": "Index frequently queried columns. Use connection pooling. Avoid N+1 queries.",
            "tags": ["database", "performance"],
        },
    ]
