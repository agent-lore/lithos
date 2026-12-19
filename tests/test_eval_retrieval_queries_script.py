"""scripts/eval_retrieval_queries.py — query set from a receipts copy."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from lithos.config import LithosConfig, StorageConfig
from lithos.lcma.stats import StatsStore

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import eval_retrieval_queries  # noqa: E402


async def _receipt(store: StatsStore, **over) -> None:
    base = dict(
        receipt_id=over.pop("receipt_id"),
        query=over.pop("query"),
        limit=over.pop("limit", 5),
        namespace_filter=over.pop("namespace_filter", None),
        scouts_fired=["scout_vector"],
        candidates_considered=3,
        final_nodes=[],
        conflicts_surfaced=[],
        surface_conflicts=False,
        temperature=0.5,
        terrace_reached=1,
        agent_id=over.pop("agent_id"),
        task_id=None,
    )
    await store.insert_receipt(**base)


@pytest.mark.asyncio
async def test_from_receipts_dedupes_and_scopes(tmp_path: Path) -> None:
    config = LithosConfig(storage=StorageConfig(data_dir=tmp_path))
    config.ensure_directories()
    store = StatsStore(config)
    await store.open()
    try:
        await _receipt(store, receipt_id="r1", query="HEMA events diary", agent_id="hema", limit=10)
        await _receipt(
            store, receipt_id="r2", query="hema  events DIARY", agent_id="hema", limit=10
        )
        await _receipt(
            store, receipt_id="r3", query="upcoming HEMA events", agent_id="hema", limit=3
        )
        await _receipt(
            store,
            receipt_id="r4",
            query="Morrow goals",
            agent_id="codex",
            namespace_filter=["research"],
        )
        await _receipt(store, receipt_id="r5", query="influx noise", agent_id="influx")
    finally:
        await store.close()

    out = tmp_path / "queries.jsonl"
    assert (
        eval_retrieval_queries.main(
            [
                "from-receipts",
                str(config.storage.stats_db_path),
                "--agent",
                "hema",
                "--agent",
                "codex",
                "--per-agent",
                "5",
                "--slice",
                "codex=agents",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["caller"] for r in rows] == ["hema", "hema", "codex"]  # influx not asked for
    # Latest receipt first; r1 is folded into r2, the later spelling of one query.
    hema = [(r["source"]["receipt_id"], r["query"]) for r in rows if r["caller"] == "hema"]
    assert hema == [("r3", "upcoming HEMA events"), ("r2", "hema  events DIARY")]
    codex = next(r for r in rows if r["caller"] == "codex")
    assert codex["slice"] == "agents"
    assert codex["scope"] == {"namespace_filter": ["research"]}
    assert codex["source"]["receipt_id"] == "r4" and codex["source"]["limit"] == 5
    assert {r["query_id"] for r in rows} == {"hema-001", "hema-002", "codex-001"}

    out2 = tmp_path / "one.jsonl"
    eval_retrieval_queries.main(
        [
            "from-receipts",
            str(config.storage.stats_db_path),
            "--agent",
            "hema",
            "--per-agent",
            "1",
            "--out",
            str(out2),
        ]
    )
    assert len(out2.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_from_receipts_orders_by_timestamp_then_by_insertion(tmp_path: Path) -> None:
    """``ts`` has one-second resolution, so receipts routinely tie. The timestamp
    decides first; within one second the later insert is the later receipt."""
    config = LithosConfig(storage=StorageConfig(data_dir=tmp_path))
    config.ensure_directories()
    store = StatsStore(config)
    await store.open()
    try:
        await _receipt(store, receipt_id="r1", query="HEMA events diary", agent_id="hema")
        await _receipt(store, receipt_id="r2", query="hema  events DIARY", agent_id="hema")
        await _receipt(store, receipt_id="r3", query="upcoming HEMA events", agent_id="hema")
    finally:
        await store.close()
    with sqlite3.connect(config.storage.stats_db_path) as db:
        db.execute("UPDATE receipts SET ts = '2026-01-02 00:00:00' WHERE id IN ('r1', 'r2')")
        db.execute("UPDATE receipts SET ts = '2026-01-01 00:00:00' WHERE id = 'r3'")

    rows = eval_retrieval_queries.queries_from_receipts(
        config.storage.stats_db_path, agents=["hema"], since=None, per_agent=5, slices={}
    )

    # r1 and r2 share a second: r2 was written later, so its spelling stands for
    # the duplicated query. r3 was written last but carries the oldest timestamp.
    assert [(r["source"]["receipt_id"], r["query"]) for r in rows] == [
        ("r2", "hema  events DIARY"),
        ("r3", "upcoming HEMA events"),
    ]
