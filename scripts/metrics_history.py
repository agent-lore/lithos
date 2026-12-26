#!/usr/bin/env python3
"""Measure the metric time series over the mainline commit history.

The snapshot is a pure function of a commit's tree, so the history is measured
rather than stored: this walks first-parent history (one point per mainline
commit), measures each commit with ``scripts/measure.py``, and emits CSV or a
Mermaid ``xychart-beta`` per metric. Every point comes from this kit's
analyzer, so the series has no breaks at kit upgrades. Measurements are cached
under ``.guardrail/history/<kit version>/`` (uncommitted), so only new commits
cost anything on later runs.

Usage:
    python scripts/metrics_history.py [--format csv|mermaid] [--keys k1,k2,...]
                                      [--limit N]

Keys are dotted paths into the snapshot; a list-valued path is summarized by
appending ``.count`` (same convention as scripts/metrics_diff.py).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any

try:
    from scripts.measure import KIT_HOME, kit_version, self_ignoring
except ModuleNotFoundError:
    from measure import KIT_HOME, kit_version, self_ignoring

DEFAULT_LIMIT = 50

# One canonical trend-key list, shared verbatim with the hub's web.TREND_KEYS
# (a hub test asserts equality, so edit both together).
DEFAULT_KEYS = [
    "graph.cross_component_edges",
    "graph.cross_component_module_edges",
    "graph.component_cycles.count",
    "graph.module_cycle_count",
    "graph.tier_skipping_edges",
    "size.modules_over_800.count",
    "size.max_module_lines",
    "size.total_sloc",
    "complexity.functions_over_10",
    "complexity.p90",
    "complexity.max",
    "seams.cross_module_private_refs",
    "seams.tests_private_imports",
    "suppressions.type_ignores",
    "suppressions.lint_suppressions",
    "suppressions.no_cover_pragmas",
    "suppressions.skipped_tests",
    "quality.branch_coverage.value",
    "quality.mutation.value",
]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _measure(sha: str) -> str:
    """Snapshot JSON of one commit: measured once per kit version, then cached."""
    cache = self_ignoring(KIT_HOME / ".guardrail") / "history" / kit_version() / f"{sha}.json"
    if not cache.is_file():
        cache.parent.mkdir(parents=True, exist_ok=True)
        partial = cache.with_suffix(".partial")
        subprocess.run(
            [
                sys.executable,
                str(KIT_HOME / "scripts" / "measure.py"),
                "--rev",
                sha,
                "--out",
                str(partial),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        os.replace(partial, cache)
    return cache.read_text(encoding="utf-8")


def iter_snapshots(limit: int = DEFAULT_LIMIT) -> list[tuple[str, str, dict]]:
    """(full sha, timestamp, metrics dict) per first-parent commit, oldest first.

    ``limit`` keeps the newest N commits (0 = the whole history). A commit
    that cannot be measured — before the kit was adopted, or broken source —
    stays in the series as an empty gap and is retried on the next run.
    """
    count = [f"-n{limit}"] if limit > 0 else []
    # "." keeps the walk to this kit instance's subtree in a monorepo.
    log = _git("log", "--first-parent", "--format=%H %cI", *count, "--", ".").splitlines()
    snapshots: list[tuple[str, str, dict]] = []
    for line in reversed(log):
        sha, date = line.split(maxsplit=1)
        try:
            metrics = json.loads(_measure(sha))
        except subprocess.CalledProcessError:
            metrics = {}  # retain the commit as a not-measurable gap
        except json.JSONDecodeError:
            metrics = {}  # retain the commit as an invalid-data gap
        snapshots.append((sha, date, metrics if isinstance(metrics, dict) else {}))
    return snapshots


def extract(metrics: dict, dotted_key: str) -> Any:
    """Value at a dotted path (``.count`` on a list-valued path -> length).

    Keys that themselves contain dots — module names under ``modules.`` — are
    matched greedily, longest joined run first: at each dict level the longest
    dot-joined run of remaining segments that IS a key there is consumed
    (so ``modules.pkg.mod.sloc`` finds the ``pkg.mod`` entry even though the
    package module ``pkg`` is a sibling key).
    """
    capabilities = metrics.get("measurement", {}).get("capabilities", {})
    if capabilities.get(dotted_key, capabilities.get(dotted_key.split(".")[0])) == "unsupported":
        return None
    value: Any = metrics
    parts = dotted_key.split(".")
    i = 0
    while i < len(parts):
        if parts[i] == "count" and isinstance(value, list):
            return len(value)
        if not isinstance(value, dict):
            return None
        for j in range(len(parts), i, -1):
            joined = ".".join(parts[i:j])
            if joined in value:
                value = value[joined]
                i = j
                break
        else:
            return None
    return value


def emit_csv(snapshots: list[tuple[str, str, dict]], keys: list[str]) -> str:
    lines = ["sha,timestamp," + ",".join(keys)]
    lines.extend(
        f"{sha},{date},"
        + ",".join(str(extract(m, k) if extract(m, k) is not None else "") for k in keys)
        for sha, date, m in snapshots
    )
    return "\n".join(lines) + "\n"


def emit_mermaid(snapshots: list[tuple[str, str, dict]], keys: list[str]) -> str:
    blocks: list[str] = []
    labels = ", ".join(f'"{sha}"' for sha, _, _ in snapshots)
    for key in keys:
        values = [extract(m, key) for _, _, m in snapshots]
        if any(v is None for v in values):
            blocks.append(
                f"## {key}\n\nChart omitted: missing or unsupported measurements; "
                + "see CSV for gaps."
            )
            continue
        points = ", ".join(str(v) for v in values)
        blocks.append(
            "\n".join(
                [
                    f"## {key}",
                    "",
                    "```mermaid",
                    "xychart-beta",
                    f'    title "{key}"',
                    f"    x-axis [{labels}]",
                    f"    line [{points}]",
                    "```",
                ]
            )
        )
    return "\n\n".join(blocks) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("csv", "mermaid"), default="csv")
    parser.add_argument(
        "--keys",
        default=",".join(DEFAULT_KEYS),
        help="comma-separated dotted paths into the snapshot",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"newest N mainline commits (default {DEFAULT_LIMIT}; 0 = all)",
    )
    args = parser.parse_args(argv)
    keys = [k.strip() for k in args.keys.split(",") if k.strip()]

    snapshots = iter_snapshots(args.limit)
    if not snapshots:
        print("metrics_history: no commit history here", file=sys.stderr)
        return 1

    emit = emit_csv if args.format == "csv" else emit_mermaid
    sys.stdout.write(emit(snapshots, keys))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
