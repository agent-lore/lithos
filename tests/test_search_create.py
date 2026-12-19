"""Tests for the SearchEngine.create() async factory."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sentence_transformers import SentenceTransformer

from lithos.config import LithosConfig
from lithos.errors import EmbeddingModelMismatchError
from lithos.search import ChromaIndex, SearchEngine, canonical_model_name


@pytest.mark.asyncio
async def test_create_loads_embedding_model_eagerly(test_config: LithosConfig) -> None:
    """create() returns an engine with the embedding model already loaded."""
    with patch("lithos.search.SentenceTransformer", return_value=MagicMock()) as ctor:
        engine = await SearchEngine.create(test_config)

    assert engine.is_semantic_model_loaded(), "embedding model should be loaded by create()"
    ctor.assert_called_once()


@pytest.mark.asyncio
async def test_create_propagates_model_load_failure(test_config: LithosConfig) -> None:
    """create() surfaces an exception raised while loading the embedding model."""

    def _boom(*_args, **_kwargs):
        raise RuntimeError("model load failed")

    with (
        patch("lithos.search.SentenceTransformer", side_effect=_boom),
        pytest.raises(RuntimeError, match="model load failed"),
    ):
        await SearchEngine.create(test_config)


@pytest.mark.asyncio
async def test_create_quarantines_corrupt_semantic_store(test_config: LithosConfig) -> None:
    """create() quarantines an unreadable Chroma store and proceeds with a clean one."""
    chroma_path: Path = test_config.storage.chroma_path
    chroma_path.mkdir(parents=True, exist_ok=True)
    sentinel_file = chroma_path / "broken.sqlite3"
    sentinel_file.write_bytes(b"not a real sqlite db")

    # First probe fails (corrupt), second probe (after quarantine) succeeds.
    probe_responses = iter([(False, "broken store"), (True, None)])

    def _fake_probe(self, timeout_seconds: float = 10.0):
        return next(probe_responses)

    with (
        patch("lithos.search.SentenceTransformer", return_value=MagicMock()),
        patch("lithos.search.ChromaIndex.probe_store", _fake_probe),
    ):
        engine = await SearchEngine.create(test_config)

    # The original store directory should be replaced by a fresh one and a
    # quarantined backup directory should now sit alongside it.
    siblings = list(chroma_path.parent.iterdir())
    backup_dirs = [p for p in siblings if p.name.startswith(f"{chroma_path.name}.corrupt-")]
    assert backup_dirs, "expected a quarantined backup directory after corrupt probe"
    assert chroma_path.exists(), "fresh chroma path should exist after quarantine"
    assert engine.is_semantic_model_loaded()


# ---------------------------------------------------------------------------
# Embedding-model marker: the index records which model built its vectors
# ---------------------------------------------------------------------------

OTHER_MODEL = "some-org/another-embedding-model"


def _model_marker(config: LithosConfig) -> Path:
    return config.storage.chroma_path / ".embedding_model"


async def _create(config: LithosConfig, **kwargs: bool) -> SearchEngine:
    with patch("lithos.search.SentenceTransformer", return_value=MagicMock()):
        return await SearchEngine.create(config, **kwargs)


@pytest.mark.asyncio
async def test_create_records_the_embedding_model_of_a_new_index(
    test_config: LithosConfig,
) -> None:
    await _create(test_config)

    assert _model_marker(test_config).read_text() == test_config.search.embedding_model


@pytest.mark.asyncio
async def test_create_adopts_an_index_with_no_recorded_model(test_config: LithosConfig) -> None:
    """An index built before the marker existed is taken to match the configuration."""
    await _create(test_config)
    _model_marker(test_config).unlink()

    await _create(test_config)

    assert _model_marker(test_config).read_text() == test_config.search.embedding_model


@pytest.mark.asyncio
async def test_create_refuses_an_index_built_with_another_model(test_config: LithosConfig) -> None:
    await _create(test_config)
    _model_marker(test_config).write_text(OTHER_MODEL)

    with (
        patch("lithos.search.SentenceTransformer", return_value=MagicMock()) as model_ctor,
        pytest.raises(EmbeddingModelMismatchError) as excinfo,
    ):
        await SearchEngine.create(test_config)

    message = str(excinfo.value)
    assert OTHER_MODEL in message
    assert test_config.search.embedding_model in message
    assert "lithos reindex --clear" in message
    assert excinfo.value.recorded == OTHER_MODEL
    # Refused before the model load, and the index is left as it was.
    model_ctor.assert_not_called()
    assert _model_marker(test_config).read_text() == OTHER_MODEL


@pytest.mark.asyncio
async def test_clearing_an_unchecked_index_records_the_configured_model(
    test_config: LithosConfig,
) -> None:
    """The explicit rebuild path: open without the check, clear, and the index
    belongs to the configured model."""
    await _create(test_config)
    _model_marker(test_config).write_text(OTHER_MODEL)

    engine = await _create(test_config, check_embedding_model=False)
    assert _model_marker(test_config).read_text() == OTHER_MODEL

    engine.clear_all()

    assert _model_marker(test_config).read_text() == test_config.search.embedding_model


@pytest.mark.asyncio
async def test_create_adopts_an_index_whose_marker_is_empty(test_config: LithosConfig) -> None:
    await _create(test_config)
    _model_marker(test_config).write_text("\n")

    await _create(test_config)

    assert _model_marker(test_config).read_text() == test_config.search.embedding_model


@pytest.mark.asyncio
async def test_create_opens_an_unrecorded_index_it_cannot_write_the_marker_to(
    test_config: LithosConfig,
) -> None:
    """Adopting an index is opportunistic: a read-only store is still searchable."""
    await _create(test_config)
    _model_marker(test_config).unlink()

    with patch.object(ChromaIndex, "_record_model", side_effect=PermissionError("read-only store")):
        engine = await _create(test_config)

    assert engine.is_semantic_model_loaded()
    assert not _model_marker(test_config).exists()


@pytest.mark.asyncio
async def test_an_index_that_cannot_be_cleared_stops_the_rebuild(
    test_config: LithosConfig,
) -> None:
    """A rebuild that went on would leave the old vectors under the new model."""
    await _create(test_config)
    _model_marker(test_config).write_text(OTHER_MODEL)
    engine = await _create(test_config, check_embedding_model=False)

    with (
        patch.object(
            engine._chroma.client, "delete_collection", side_effect=RuntimeError("store busy")
        ),
        pytest.raises(RuntimeError, match="store busy"),
    ):
        engine.clear_all()

    assert _model_marker(test_config).read_text() == OTHER_MODEL


@pytest.mark.asyncio
async def test_a_failed_first_rebuild_leaves_an_unrecorded_index_unrecorded(
    test_config: LithosConfig,
) -> None:
    """An index from before the marker, rebuilt for a new model, whose clear
    fails: its old vectors must not end up labelled with the new model."""
    await _create(test_config)
    _model_marker(test_config).unlink()

    engine = await _create(test_config, check_embedding_model=False)
    assert not _model_marker(test_config).exists()

    with (
        patch.object(
            engine._chroma.client, "delete_collection", side_effect=RuntimeError("store busy")
        ),
        pytest.raises(RuntimeError, match="store busy"),
    ):
        engine.clear_all()

    assert not _model_marker(test_config).exists()


@pytest.mark.asyncio
async def test_clearing_an_index_that_has_no_collection_yet_succeeds(
    test_config: LithosConfig,
) -> None:
    engine = await _create(test_config)
    engine._chroma.client.delete_collection("knowledge")

    engine.clear_all()

    assert _model_marker(test_config).read_text() == test_config.search.embedding_model


@pytest.mark.asyncio
async def test_a_model_that_fails_to_load_is_not_recorded(test_config: LithosConfig) -> None:
    """A mistyped model name must not become the recorded model of a new index,
    or the corrected name would be refused."""
    with (
        patch("lithos.search.SentenceTransformer", side_effect=OSError("no such model")),
        pytest.raises(OSError, match="no such model"),
    ):
        await SearchEngine.create(test_config)

    assert not _model_marker(test_config).exists()

    await _create(test_config)
    assert _model_marker(test_config).read_text() == test_config.search.embedding_model


@pytest.mark.asyncio
async def test_adopting_an_index_that_holds_vectors_warns(
    test_config: LithosConfig, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing says which model built a populated index from before the marker,
    so the operator is told it was taken on trust and how to rebuild it."""
    await _create(test_config)
    _model_marker(test_config).unlink()

    with (
        patch.object(ChromaIndex, "count_chunks", return_value=3),
        caplog.at_level("WARNING", logger="lithos.search"),
    ):
        await _create(test_config)

    assert _model_marker(test_config).read_text() == test_config.search.embedding_model
    assert "no record of the embedding model" in caplog.text
    assert "lithos reindex --clear" in caplog.text


@pytest.mark.asyncio
async def test_adopting_an_empty_index_does_not_warn(
    test_config: LithosConfig, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger="lithos.search"):
        await _create(test_config)

    assert "no record of the embedding model" not in caplog.text


@pytest.mark.parametrize(
    ("recorded", "configured"),
    [
        ("sentence-transformers/all-MiniLM-L6-v2", "all-MiniLM-L6-v2"),
        ("all-MiniLM-L6-v2", "sentence-transformers/all-MiniLM-L6-v2"),
    ],
)
@pytest.mark.asyncio
async def test_create_accepts_another_spelling_of_the_same_model(
    test_config: LithosConfig, recorded: str, configured: str
) -> None:
    """The library loads a bare name from its own organisation, so both
    spellings are one model and the index stays valid."""
    config = test_config.model_copy(
        update={"search": test_config.search.model_copy(update={"embedding_model": configured})}
    )
    await _create(config)
    _model_marker(config).write_text(recorded)

    engine = await _create(config)

    assert engine.is_semantic_model_loaded()
    assert _model_marker(config).read_text() == recorded


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        ("all-MiniLM-L6-v2", "sentence-transformers/all-MiniLM-L6-v2"),
        ("sentence-transformers/all-MiniLM-L6-v2", "sentence-transformers/all-MiniLM-L6-v2"),
        ("ibm-granite/granite-embedding-107m-multilingual",) * 2,
        # A plain transformers model is not one of the library's own.
        ("bert-base-uncased", "bert-base-uncased"),
    ],
)
def test_canonical_model_name_follows_the_library(name: str, canonical: str) -> None:
    assert canonical_model_name(name) == canonical


def test_canonical_model_name_leaves_a_local_path_alone(tmp_path: Path) -> None:
    local_model = tmp_path / "all-MiniLM-L6-v2"
    local_model.mkdir()

    assert canonical_model_name(str(local_model)) == str(local_model)


def test_canonical_model_name_agrees_with_what_the_library_loads() -> None:
    """Pins the rule to the library: if it stops prefixing bare names, this fails."""
    loaded: list[str] = []

    def _capture(self, model_name_or_path, *args, **kwargs):
        loaded.append(model_name_or_path)
        raise RuntimeError("stop before loading")

    with (
        patch.object(SentenceTransformer, "_load_modules", _capture),
        pytest.raises(RuntimeError, match="stop before loading"),
    ):
        SentenceTransformer("all-MiniLM-L6-v2", device="cpu")

    assert loaded == [canonical_model_name("all-MiniLM-L6-v2")]
