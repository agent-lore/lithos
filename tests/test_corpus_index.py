"""Direct unit tests for :class:`lithos.corpus_index.CorpusIndex`.

CorpusIndex is a pure in-memory projection — no disk, no async — so these tests
drive its public surface directly, without a KnowledgeManager. They pin the
behaviour KnowledgeManager relies on: document lifecycle, provenance
classification/auto-resolve, source-URL collision counting, whole-corpus
rebuild, and the ``provenance_neighbours`` BFS relocated here in PR4b.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lithos.corpus_index import CachedMeta, CorpusIndex, ScannedNote
from lithos.frontmatter_codec import KnowledgeMetadata

MISSING_SOURCE_WARNING = "derived_from_ids contains missing document: {}"


def _meta(idx: CorpusIndex, *, title: str = "", path: str = "n.md", **fm: object) -> CachedMeta:
    """Build a CachedMeta the cheap way, from a frontmatter dict."""
    fm.setdefault("title", title)
    return CachedMeta.from_frontmatter(dict(fm), Path(path), seq=idx.next_seq())


def _add(
    idx: CorpusIndex,
    doc_id: str,
    *,
    title: str,
    sources: list[str] | None = None,
    path: str | None = None,
    norm_url: str | None = None,
    **fm: object,
) -> list[str]:
    """Register a document and return the create-path warnings."""
    rel = path or f"{doc_id}.md"
    cached = _meta(idx, title=title, path=rel, **fm)
    return idx.add_document(doc_id, cached, title=title, norm_url=norm_url, sources=sources or [])


# ---------------------------------------------------------------------------
# provenance_neighbours — the BFS relocated from tools/read_search.py (PR4b)
# ---------------------------------------------------------------------------


def _chain_a_b_c() -> CorpusIndex:
    """A derives from B, B derives from C (added in dependency order)."""
    idx = CorpusIndex()
    _add(idx, "C", title="Cee")
    _add(idx, "B", title="Bee", sources=["C"])
    _add(idx, "A", title="Aay", sources=["B"])
    return idx


def test_provenance_neighbours_sources_single_hop():
    # Arrange
    idx = _chain_a_b_c()

    # Act
    result = idx.provenance_neighbours("A", "sources", 1)

    # Assert
    assert result == [{"id": "B", "title": "Bee"}]


def test_provenance_neighbours_sources_multi_hop_is_transitive():
    # Arrange
    idx = _chain_a_b_c()

    # Act
    depth2 = idx.provenance_neighbours("A", "sources", 2)
    depth3 = idx.provenance_neighbours("A", "sources", 3)

    # Assert — depth 2 reaches C through B; depth 3 finds nothing further
    assert depth2 == [{"id": "B", "title": "Bee"}, {"id": "C", "title": "Cee"}]
    assert depth3 == depth2


def test_provenance_neighbours_derived_direction_walks_reverse_edges():
    # Arrange
    idx = _chain_a_b_c()

    # Act
    one_hop = idx.provenance_neighbours("C", "derived", 1)
    two_hop = idx.provenance_neighbours("C", "derived", 2)

    # Assert
    assert one_hop == [{"id": "B", "title": "Bee"}]
    assert two_hop == [{"id": "A", "title": "Aay"}, {"id": "B", "title": "Bee"}]


def test_provenance_neighbours_excludes_start_and_sorts_by_id():
    # Arrange — one doc derived from two sources
    idx = CorpusIndex()
    _add(idx, "src-z", title="Zed")
    _add(idx, "src-a", title="Ann")
    _add(idx, "doc", title="Doc", sources=["src-z", "src-a"])

    # Act
    result = idx.provenance_neighbours("doc", "sources", 1)

    # Assert — start excluded, output sorted by id
    ids = [n["id"] for n in result]
    assert ids == ["src-a", "src-z"]
    assert "doc" not in ids


def test_provenance_neighbours_sources_skips_dangling_reference():
    # Arrange — a note pointing at a source that was never created
    idx = CorpusIndex()
    _add(idx, "A", title="Aay", sources=["ghost"])

    # Act
    result = idx.provenance_neighbours("A", "sources", 2)

    # Assert — the has_document guard drops the dangling id
    assert result == []
    assert idx.unresolved_sources("A") == ["ghost"]


def test_provenance_neighbours_empty_when_no_provenance():
    # Arrange
    idx = CorpusIndex()
    _add(idx, "solo", title="Solo")

    # Act / Assert
    assert idx.provenance_neighbours("solo", "sources", 3) == []
    assert idx.provenance_neighbours("solo", "derived", 3) == []


def test_provenance_neighbours_dedupes_diamond():
    # Arrange — diamond: A derives from B and C; both derive from D
    idx = CorpusIndex()
    _add(idx, "D", title="Dee")
    _add(idx, "B", title="Bee", sources=["D"])
    _add(idx, "C", title="Cee", sources=["D"])
    _add(idx, "A", title="Aay", sources=["B", "C"])

    # Act — D reachable via both B and C, must appear once
    result = idx.provenance_neighbours("A", "sources", 3)

    # Assert
    ids = [n["id"] for n in result]
    assert ids == ["B", "C", "D"]


# ---------------------------------------------------------------------------
# Document lifecycle
# ---------------------------------------------------------------------------


def test_add_document_registers_across_indexes():
    # Arrange
    idx = CorpusIndex()

    # Act
    warnings = _add(idx, "A", title="Alpha", path="alpha.md")

    # Assert
    assert warnings == []
    assert idx.has_document("A")
    assert idx.relpath_of("A") == Path("alpha.md")
    assert idx.id_by_slug("alpha") == "A"
    assert idx.id_by_relpath(Path("alpha.md")) == "A"
    assert idx.title_by_id("A") == "Alpha"
    assert idx.get_cached_meta("A") is not None


def test_add_document_warns_on_dangling_source():
    # Arrange / Act
    idx = CorpusIndex()
    warnings = _add(idx, "A", title="Alpha", sources=["nope"])

    # Assert
    assert warnings == [MISSING_SOURCE_WARNING.format("nope")]
    assert idx.has_unresolved_source("nope")


def test_add_document_auto_resolves_prior_danglers():
    # Arrange — B references A before A exists
    idx = CorpusIndex()
    _add(idx, "B", title="Bee", sources=["A"])
    assert idx.has_unresolved_source("A")

    # Act — creating A promotes B's reference to resolved
    _add(idx, "A", title="Aay")

    # Assert
    assert not idx.has_unresolved_source("A")
    assert idx.derived_docs("A") == {"B"}


def test_remove_document_clears_indexes_and_reorphans_derived():
    # Arrange — B derives from A
    idx = CorpusIndex()
    _add(idx, "A", title="Aay")
    _add(idx, "B", title="Bee", sources=["A"])
    assert idx.derived_docs("A") == {"B"}

    # Act — removing the source A re-orphans B's reference
    idx.remove_document("A")

    # Assert
    assert not idx.has_document("A")
    assert idx.id_by_slug("aay") is None
    assert idx.get_cached_meta("A") is None
    assert idx.derived_docs("A") == set()
    assert idx.has_unresolved_source("A")


def test_replace_provenance_swaps_sources_and_reports_missing():
    # Arrange — A derives from B
    idx = CorpusIndex()
    _add(idx, "B", title="Bee")
    _add(idx, "C", title="Cee")
    _add(idx, "A", title="Aay", sources=["B"])
    assert idx.derived_docs("B") == {"A"}

    # Act — repoint A at C plus a missing id
    warnings = idx.replace_provenance("A", ["C", "gone"])

    # Assert
    assert idx.doc_sources("A") == ["C", "gone"]
    assert idx.derived_docs("B") == set()  # old reverse edge dropped
    assert idx.derived_docs("C") == {"A"}
    assert warnings == [MISSING_SOURCE_WARNING.format("gone")]


# ---------------------------------------------------------------------------
# rebuild — whole-corpus scan
# ---------------------------------------------------------------------------


def _note(doc_id: str, title: str, **fm: object) -> ScannedNote:
    return ScannedNote(
        doc_id=doc_id,
        title=title,
        frontmatter={"title": title, **fm},
        rel_path=Path(f"{doc_id}.md"),
    )


def test_rebuild_populates_indexes_and_provenance_from_scan():
    # Arrange — two notes, one derived from the other. rebuild() normalizes
    # derived_from_ids through the lenient UUID validator (unlike add_document),
    # so the ids must be real UUIDs to survive the scan.
    a_id = "11111111-1111-4111-8111-111111111111"
    b_id = "22222222-2222-4222-8222-222222222222"
    idx = CorpusIndex()
    scanned = [
        _note(a_id, "Aay"),
        _note(b_id, "Bee", derived_from_ids=[a_id]),
    ]

    # Act
    idx.rebuild(scanned)

    # Assert — core maps + cross-pass provenance wiring
    assert idx.has_document(a_id) and idx.has_document(b_id)
    assert idx.id_by_slug("bee") == b_id
    assert idx.get_cached_meta(b_id) is not None
    assert idx.doc_sources(b_id) == [a_id]
    assert idx.derived_docs(a_id) == {b_id}
    assert idx.provenance_neighbours(b_id, "sources", 1) == [{"id": a_id, "title": "Aay"}]


def test_rebuild_clears_prior_state():
    # Arrange
    idx = CorpusIndex()
    idx.rebuild([_note("A", "Aay"), _note("B", "Bee")])

    # Act — a second scan with a smaller corpus
    idx.rebuild([_note("A", "Aay")])

    # Assert — the dropped note is gone, no accumulation
    assert idx.has_document("A")
    assert not idx.has_document("B")
    assert idx.id_by_slug("bee") is None


def test_rebuild_counts_source_url_collisions_first_writer_wins():
    # Arrange — two notes claiming the same source_url
    url = "https://example.com/page"
    idx = CorpusIndex()

    # Act
    idx.rebuild(
        [
            _note("first", "First", source_url=url),
            _note("second", "Second", source_url=url),
        ]
    )

    # Assert — one duplicate counted, first note keeps ownership
    assert idx.duplicate_url_count == 1
    from lithos.frontmatter_codec import normalize_url

    assert idx.source_url_owner(normalize_url(url)) == "first"


# ---------------------------------------------------------------------------
# Bare-date frontmatter (#407) — the scan path must never see raw date objects
# ---------------------------------------------------------------------------


def test_from_frontmatter_stringifies_bare_dates():
    from datetime import date, datetime

    cached = CachedMeta.from_frontmatter(
        {
            "created": date(2026, 7, 30),
            "published": datetime(2026, 7, 30, 10, 15),
            "tags": [date(2026, 7, 30), "real-tag"],
        },
        Path("n.md"),
        seq=1,
    )
    assert cached.extra["created"] == "2026-07-30"
    assert cached.extra["published"] == "2026-07-30T10:15:00"
    assert cached.tags == ["2026-07-30", "real-tag"]


def test_bare_date_metadata_indexes_and_matches_string_query():
    """The v0.4.0 regression (#407): a ``datetime.date`` in extra crashed
    ``index_doc`` (JSON bucket key) and with it the whole startup rebuild.
    After normalisation it indexes and matches the quoted string form."""
    from datetime import date

    idx = CorpusIndex()
    _add(idx, "D", title="Dated", created=date(2026, 7, 30))

    assert idx.metadata_candidate_ids({"created": "2026-07-30"}) == {"D"}


def test_rebuild_survives_bare_date_frontmatter():
    from datetime import date

    idx = CorpusIndex()
    idx.rebuild(
        [
            ScannedNote(
                doc_id="D",
                title="Dated",
                frontmatter={"id": "D", "title": "Dated", "created": date(2026, 7, 30)},
                rel_path=Path("d.md"),
            )
        ]
    )
    assert idx.has_document("D")
    assert idx.metadata_candidate_ids({"created": "2026-07-30"}) == {"D"}


def test_rebuild_survives_date_mapping_keys_and_mixed_key_types():
    """#407 review: nested date keys and mixed-type keys crashed the startup
    rebuild even after scalar dates were normalised."""
    from datetime import date

    idx = CorpusIndex()
    idx.rebuild(
        [
            ScannedNote(
                doc_id="K",
                title="Keyed",
                frontmatter={"custom": {date(2026, 7, 30): "value"}},
                rel_path=Path("k.md"),
            ),
            ScannedNote(
                doc_id="M",
                title="Mixed",
                frontmatter={"custom": {"alpha": "one", 7: "seven"}},
                rel_path=Path("m.md"),
            ),
        ]
    )
    assert idx.has_document("K")
    assert idx.has_document("M")
    cached = idx.get_cached_meta("K")
    assert cached is not None and cached.extra["custom"] == {"2026-07-30": "value"}


# ---------------------------------------------------------------------------
# List fields stored as a scalar — the scan path heals them as the decode does
# ---------------------------------------------------------------------------


def test_from_frontmatter_heals_scalar_tags_and_entities():
    cached = CachedMeta.from_frontmatter(
        {"tags": "java, techlead , ai", "entities": "Lovelace, Ada"}, Path("n.md"), seq=1
    )
    assert cached.tags == ["java", "techlead", "ai"]
    # Only tags split on commas: a comma can be part of an entity name.
    assert cached.entities == ["Lovelace, Ada"]


@pytest.mark.parametrize("raw", ["", None, "a, b", "solo", 2026, {"a": 1}, ["x", "y"]])
def test_from_frontmatter_reads_list_fields_like_the_full_decode(raw: object):
    """The startup scan and ``KnowledgeMetadata.from_dict`` are the two YAML
    ingestion points; a note must carry the same tags and entities through
    either, or a tag filter that works until a restart stops working after it."""
    fm = {"id": "S", "title": "Scalar", "tags": raw, "entities": raw}

    cached = CachedMeta.from_frontmatter(dict(fm), Path("s.md"), seq=1)
    decoded = KnowledgeMetadata.from_dict(dict(fm))

    assert cached.tags == decoded.tags
    assert cached.entities == decoded.entities
    assert isinstance(cached.tags, list) and isinstance(cached.entities, list)


def test_rebuild_indexes_scalar_tags_and_entities():
    idx = CorpusIndex()
    idx.rebuild(
        [
            ScannedNote(
                doc_id="S",
                title="Scalar",
                frontmatter={"id": "S", "title": "Scalar", "tags": "java, techlead"},
                rel_path=Path("s.md"),
            ),
            ScannedNote(
                doc_id="E",
                title="Empty",
                frontmatter={"id": "E", "title": "Empty", "tags": "", "entities": "Lithos"},
                rel_path=Path("e.md"),
            ),
        ]
    )
    assert idx.candidate_ids(
        tags=["techlead"], author=None, metadata_match=None, exclude_status=None
    ) == {"S"}
    assert idx.entities_candidate_ids(["Lithos"]) == {"E"}


# ---------------------------------------------------------------------------
# match_id_prefix — the sorted id mirror behind note prefix resolution (83257ced)
# ---------------------------------------------------------------------------


def test_match_id_prefix_after_add_and_remove():
    idx = CorpusIndex()
    _add(idx, "aaaa-1", title="One")
    _add(idx, "aaaa-2", title="Two")
    _add(idx, "bbbb-1", title="Three")

    assert idx.match_id_prefix("aaaa", 5) == ["aaaa-1", "aaaa-2"]
    assert idx.match_id_prefix("aaaa", 1) == ["aaaa-1"]

    idx.remove_document("aaaa-1")
    assert idx.match_id_prefix("aaaa", 5) == ["aaaa-2"]


def test_match_id_prefix_covers_watcher_set_path_ids():
    """A hand-authored file's new id arrives via set_path, not add_document —
    the prefix mirror must still pick it up (and stay idempotent on renames)."""
    idx = CorpusIndex()
    idx.set_path("cccc-9", Path("hand-authored.md"))
    idx.set_path("cccc-9", Path("renamed.md"))

    assert idx.match_id_prefix("cccc", 5) == ["cccc-9"]


def test_match_id_prefix_after_rebuild_reflects_only_the_scan():
    idx = CorpusIndex()
    _add(idx, "dddd-1", title="Stale")

    idx.rebuild(
        [
            ScannedNote(
                doc_id="eeee-1",
                title="Fresh",
                frontmatter={"title": "Fresh"},
                rel_path=Path("fresh.md"),
            )
        ]
    )

    assert idx.match_id_prefix("dddd", 5) == []
    assert idx.match_id_prefix("eeee", 5) == ["eeee-1"]


# ---------------------------------------------------------------------------
# Scope resolution — the in-memory scope that search/retrieve push into the backends
# ---------------------------------------------------------------------------


def _scope(idx: CorpusIndex, **filters: object) -> set[str] | None:
    """Resolve a search scope the way ``KnowledgeManager.scope_ids`` does."""
    return idx.candidate_ids(
        tags=filters.pop("tags", None),  # type: ignore[arg-type]
        author=None,
        metadata_match=None,
        exclude_status=None,
        **filters,  # type: ignore[arg-type]
    )


def _scoped_corpus() -> CorpusIndex:
    idx = CorpusIndex()
    _add(idx, "a1", title="A1", path="agents/robot-a/one.md", tags=["memory"])
    _add(idx, "a2", title="A2", path="agents/robot-a/two.md")
    _add(idx, "b1", title="B1", path="agents/robot-b/one.md", tags=["memory"])
    _add(idx, "x1", title="X1", path="agentsx/one.md", tags=["memory"])
    _add(idx, "r1", title="R1", path="root.md")
    return idx


def test_scope_ids_none_without_scoping_filters():
    assert _scope(_scoped_corpus()) is None
    assert _scope(_scoped_corpus(), path_prefix="") is None


def test_scope_ids_path_prefix_is_a_plain_string_prefix():
    idx = _scoped_corpus()
    assert _scope(idx, path_prefix="agents/robot-a/") == {"a1", "a2"}
    # Not directory-aligned: matches both robots, but never "agentsx/".
    assert _scope(idx, path_prefix="agents/robot-") == {"a1", "a2", "b1"}
    assert _scope(idx, path_prefix="agents/") == {"a1", "a2", "b1"}
    assert _scope(idx, path_prefix="nowhere/") == set()


def test_scope_ids_namespaces_use_explicit_frontmatter_namespace():
    idx = _scoped_corpus()
    _add(idx, "e1", title="E1", path="inbox/e1.md", namespace="agents/robot-a")
    assert _scope(idx, namespaces=["agents/robot-a"]) == {"a1", "a2", "e1"}
    assert _scope(idx, namespaces=["agents/robot-a", "default"]) == {"a1", "a2", "e1", "r1"}
    # An empty list admits nothing, matching the retrieve gate.
    assert _scope(idx, namespaces=[]) == set()


def test_scope_ids_intersects_every_filter():
    idx = _scoped_corpus()
    assert _scope(idx, path_prefix="agents/", tags=["memory"]) == {"a1", "b1"}
    assert _scope(idx, namespaces=["agents/robot-a"], tags=["memory"]) == {"a1"}
    assert _scope(idx, path_prefix="agents/robot-b/", namespaces=["agents/robot-a"]) == set()


def test_scope_ids_follow_rename_and_removal():
    idx = _scoped_corpus()
    moved = _meta(idx, title="A2", path="agents/robot-b/two.md")
    idx.reindex_document("a2", moved)
    assert _scope(idx, path_prefix="agents/robot-a/") == {"a1"}
    assert _scope(idx, path_prefix="agents/robot-b/") == {"b1", "a2"}
    assert _scope(idx, namespaces=["agents/robot-b"]) == {"b1", "a2"}

    idx.remove_document("b1")
    assert _scope(idx, path_prefix="agents/robot-b/") == {"a2"}
    assert _scope(idx, namespaces=["agents/robot-b"]) == {"a2"}


def test_scope_ids_after_rebuild_reflect_only_the_scan():
    idx = _scoped_corpus()
    idx.rebuild(
        [
            ScannedNote("z2", "Z2", {"title": "Z2"}, Path("agents/robot-a/z2.md")),
            ScannedNote("z1", "Z1", {"title": "Z1"}, Path("agents/robot-a/z1.md")),
            ScannedNote("y1", "Y1", {"title": "Y1"}, Path("other/y1.md")),
        ]
    )
    assert _scope(idx, path_prefix="agents/robot-a/") == {"z1", "z2"}
    assert _scope(idx, namespaces=["agents/robot-a"]) == {"z1", "z2"}
    assert _scope(idx, path_prefix="agents/robot-b/") == set()


def test_scope_ids_never_scan_the_metadata_cache(monkeypatch):
    class _NoScan(dict):
        def _refuse(self, *args, **kwargs):
            raise AssertionError("scope resolution must use indexes, not a cache scan")

        __iter__ = items = values = keys = _refuse

    idx = _scoped_corpus()
    monkeypatch.setattr(idx, "_meta_cache", _NoScan(idx._meta_cache))
    assert _scope(idx, path_prefix="agents/", namespaces=["agents/robot-a"], tags=["memory"]) == {
        "a1"
    }
