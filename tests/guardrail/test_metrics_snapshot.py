"""Measure the architecture metrics and write the local, uncommitted snapshot.

Writes ``.guardrail/metrics.json`` + ``metrics.md`` from one metrics dict. The
snapshot is NOT committed: whole-repo totals change in nearly every commit, so
a committed copy made every pair of pull requests conflict. It is a pure
function of the tree, so anything that needs one measures it —
``scripts/measure.py`` for a revision, CI for a pull request's base and head,
the guardrail hub for every mainline commit.
"""

from __future__ import annotations

import json

import pytest

from tests.guardrail import _metrics_render as render
from tests.guardrail import _metrics_toolkit as mt
from tests.guardrail._common import LANGUAGE, load_architecture, write_local


@pytest.fixture(scope="module")
def metrics() -> dict:
    return mt.compute_metrics()


def test_generate_metrics_snapshot(metrics: dict) -> None:
    budgets = load_architecture().get("budgets", {})
    json_out = write_local("metrics.json", render.render_metrics_json(metrics))
    md_out = write_local("metrics.md", render.render_metrics_md(metrics, budgets))
    assert json.loads(json_out.read_text(encoding="utf-8"))["schema"] == 1
    assert "# Architecture metrics" in md_out.read_text(encoding="utf-8")


def test_metrics_are_deterministic(metrics: dict) -> None:
    again = mt.compute_metrics()
    assert render.render_metrics_json(metrics) == render.render_metrics_json(again)


def test_every_component_has_metrics(metrics: dict) -> None:
    components = set(load_architecture()["components"])
    assert set(metrics["graph"]["components"]) == components
    assert set(metrics["size"]["components"]) == components
    assert set(metrics["complexity"]["components"]) == components


def test_metrics_sanity(metrics: dict) -> None:
    assert metrics["size"]["total_lines"] > 0
    assert metrics["size"]["total_sloc"] <= metrics["size"]["total_lines"]
    for comp, stats in metrics["graph"]["components"].items():
        assert 0.0 <= stats["instability"] <= 1.0, comp
    cx = metrics["complexity"]
    assert cx["median"] <= cx["p90"] <= cx["max"]
    fl = cx["function_lengths"]
    assert fl["median"] <= fl["p90"] <= fl["max"]
    assert len(metrics["modules"]) == metrics["size"]["total_modules"]
    # The MCP tool surface is an optional adapter: assert a positive count only
    # when this project declares one, else it must be exactly zero.
    if load_architecture().get("tool_catalog", {}).get("include_modules"):
        assert metrics["mcp"]["tools"] > 0
    else:
        assert metrics["mcp"]["tools"] == 0
    # Domain models are derived from the Python AST; C++ projects must report
    # exactly zero (the key stays for schema stability across languages).
    if LANGUAGE == "python":
        assert metrics["domain"]["models"] > 0
    else:
        assert metrics["domain"]["models"] == 0
