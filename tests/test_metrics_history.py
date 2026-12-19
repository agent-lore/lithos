"""Unit tests for scripts/metrics_history.py.

The pure extraction/rendering helpers are tested over synthetic snapshots. The
``iter_snapshots`` walker is tested with ``_git`` and ``_measure`` monkeypatched
to exercise normal history, commits that cannot be measured, and malformed
snapshots — so the walk's parse/skip logic is covered without a real repo or a
real analyzer run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import metrics_history as mh  # pyright: ignore[reportMissingImports]

_SNAP_A = (
    "aaaaaaa",
    "2026-01-01",
    {"graph": {"cross_component_edges": 63}, "items": [1, 2]},
)
_SNAP_B = (
    "bbbbbbb",
    "2026-02-01",
    {"graph": {"cross_component_edges": 60}, "items": [1, 2, 3]},
)


def test_extract_scalar_and_list_count() -> None:
    _, _, metrics = _SNAP_B
    assert mh.extract(metrics, "graph.cross_component_edges") == 60
    assert mh.extract(metrics, "items.count") == 3


def test_extract_missing_key_is_none() -> None:
    _, _, metrics = _SNAP_A
    assert mh.extract(metrics, "graph.nope") is None
    assert mh.extract(metrics, "absent.path") is None


def test_extract_greedy_dotted_module_keys() -> None:
    metrics = {"modules": {"pkg.core": {"sloc": 120, "max_complexity": 7}}}
    assert mh.extract(metrics, "modules.pkg.core.sloc") == 120
    assert mh.extract(metrics, "modules.pkg.core.max_complexity") == 7
    assert mh.extract(metrics, "modules.pkg.gone.sloc") is None


def test_extract_greedy_prefers_longest_joined_key() -> None:
    # the package module "pkg" is a sibling key of "pkg.core" in the modules
    # map — the longest joined run must win or the package entry shadows it
    metrics = {"modules": {"pkg": {"sloc": 10}, "pkg.core": {"sloc": 120}}}
    assert mh.extract(metrics, "modules.pkg.core.sloc") == 120
    assert mh.extract(metrics, "modules.pkg.sloc") == 10


def test_emit_csv_shape() -> None:
    csv = mh.emit_csv([_SNAP_A, _SNAP_B], ["graph.cross_component_edges", "items.count"])
    lines = csv.strip().splitlines()
    assert lines[0] == "sha,timestamp,graph.cross_component_edges,items.count"
    assert lines[1] == "aaaaaaa,2026-01-01,63,2"
    assert lines[2] == "bbbbbbb,2026-02-01,60,3"


def test_emit_csv_missing_value_is_blank() -> None:
    csv = mh.emit_csv([_SNAP_A], ["graph.nope"])
    assert csv.strip().splitlines()[1] == "aaaaaaa,2026-01-01,"


def test_emit_mermaid_has_chart_per_key() -> None:
    out = mh.emit_mermaid([_SNAP_A, _SNAP_B], ["graph.cross_component_edges"])
    assert "xychart-beta" in out
    assert "## graph.cross_component_edges" in out
    assert 'x-axis ["aaaaaaa", "bbbbbbb"]' in out
    assert "line [63, 60]" in out


def test_emit_mermaid_missing_value_is_not_fabricated_zero() -> None:
    out = mh.emit_mermaid([_SNAP_A], ["graph.nope"])
    assert "Chart omitted" in out
    assert "line [0]" not in out


def test_emit_handles_empty_history() -> None:
    assert mh.emit_csv([], ["k"]) == "sha,timestamp,k\n"
    assert mh.emit_mermaid([], ["k"]).startswith("## k")


def _fake_history(
    monkeypatch: pytest.MonkeyPatch, log_out: str, measured: Mapping[str, object]
) -> list[tuple[str, ...]]:
    """Stand in for git and the analyzer: ``log`` returns ``log_out`` (newest
    first, as git prints it); measuring ``sha`` returns ``measured[sha]`` (a
    str), or raises it if it is an Exception. Returns the recorded git calls."""
    calls: list[tuple[str, ...]] = []

    def fake_git(*args: str) -> str:
        calls.append(args)
        assert args[0] == "log", f"unexpected git args: {args}"
        return log_out

    def fake_measure(sha: str) -> str:
        result = measured[sha]
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, str)
        return result

    monkeypatch.setattr(mh, "_git", fake_git)
    monkeypatch.setattr(mh, "_measure", fake_measure)
    return calls


def test_iter_snapshots_measures_first_parent_history_oldest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_out = "bbbbbbb 2026-02-01\naaaaaaa 2026-01-01\n"
    shows = {
        "aaaaaaa": json.dumps({"graph": {"cross_component_edges": 63}}),
        "bbbbbbb": json.dumps({"graph": {"cross_component_edges": 60}}),
    }
    calls = _fake_history(monkeypatch, log_out, shows)
    snaps = mh.iter_snapshots()
    assert "--first-parent" in calls[0] and f"-n{mh.DEFAULT_LIMIT}" in calls[0]
    assert [(sha, date) for sha, date, _ in snaps] == [
        ("aaaaaaa", "2026-01-01"),
        ("bbbbbbb", "2026-02-01"),
    ]
    assert snaps[0][2]["graph"]["cross_component_edges"] == 63


def test_iter_snapshots_keeps_an_unmeasurable_commit_as_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_out = "bbbbbbb 2026-02-01\naaaaaaa 2026-01-01\n"
    shows = {
        "aaaaaaa": subprocess.CalledProcessError(2, "measure.py"),
        "bbbbbbb": json.dumps({"graph": {"cross_component_edges": 60}}),
    }
    _fake_history(monkeypatch, log_out, shows)
    assert [sha for sha, _, _ in mh.iter_snapshots()] == ["aaaaaaa", "bbbbbbb"]
    assert mh.iter_snapshots()[0][2] == {}


def test_iter_snapshots_preserves_malformed_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_out = "bbbbbbb 2026-02-01\naaaaaaa 2026-01-01\n"
    shows = {
        "aaaaaaa": "{not valid json",
        "bbbbbbb": json.dumps({"graph": {"cross_component_edges": 60}}),
    }
    _fake_history(monkeypatch, log_out, shows)
    assert [sha for sha, _, _ in mh.iter_snapshots()] == ["aaaaaaa", "bbbbbbb"]
    assert mh.iter_snapshots()[0][2] == {}


def test_iter_snapshots_empty_history(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_history(monkeypatch, "", {})
    assert mh.iter_snapshots() == []


def test_iter_snapshots_zero_limit_walks_the_whole_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_history(monkeypatch, "", {})
    mh.iter_snapshots(limit=0)
    assert not [arg for arg in calls[0] if arg.startswith("-n")]
