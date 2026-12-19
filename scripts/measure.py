#!/usr/bin/env python3
"""Measure a source tree and print its architecture-metrics snapshot as JSON.

The snapshot is a pure function of the tree and the analyzer version, so it is
computed on demand instead of being committed: for the working tree, for
another directory (``--root``), or for any revision (``--rev``, exported with
``git archive`` — the working tree is never touched). CI measures the pull
request's base and head in the same job with the same analyzer; the guardrail
hub runs this script over every mainline commit to build the metric history.

The analysis is static: the measured package is located, never imported.

Usage:
    python scripts/measure.py [--root DIR | --rev REV] [--config FILE] [--out FILE]
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile

KIT_HOME = pathlib.Path(__file__).resolve().parents[1]


def kit_version() -> str:
    """Version of this copy of the kit — the analyzer version of a snapshot."""
    installed = KIT_HOME / "tests" / "guardrail" / "KIT_VERSION"
    # The canonical kit directory keeps VERSION at its top instead.
    path = installed if installed.is_file() else KIT_HOME / "VERSION"
    return path.read_text(encoding="utf-8").strip()


def self_ignoring(directory: pathlib.Path) -> pathlib.Path:
    """Create ``directory`` so that git ignores everything in it, itself included."""
    directory.mkdir(parents=True, exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8", newline="\n")
    return directory


def export_revision(rev: str, dest: pathlib.Path) -> None:
    """Extract ``rev``'s copy of the current directory's subtree into ``dest``."""
    if not rev or rev.startswith("-"):
        raise ValueError(f"invalid revision {rev!r}")
    archive = subprocess.run(
        ["git", "archive", "--format=tar", rev], capture_output=True, check=True
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


def snapshot_json() -> str:
    """Measure the tree GUARDRAIL_ROOT names (default: the kit's own project)."""
    # The kit resolves its target when first imported, so the environment must
    # be final by now. Kit home goes first on sys.path so `tests.guardrail` is
    # THIS kit even when the measured tree has a `tests` package of its own.
    sys.path.insert(0, str(KIT_HOME))
    from tests.guardrail import _common, _metrics_render, _metrics_toolkit

    wanted = pathlib.Path(os.environ.get("GUARDRAIL_ROOT") or KIT_HOME).resolve()
    if wanted != _common.REPO_ROOT:
        raise RuntimeError("the analyzer is already bound to another tree in this process")
    if not _common.SRC_ROOT.is_dir():
        # Zero modules would read as a measurement; the layout moved, or the
        # config belongs to another revision. Either way it is a gap.
        where = _common.SRC_ROOT.relative_to(_common.REPO_ROOT).as_posix()
        raise RuntimeError(f"the source root {where}/ is not in the measured tree")
    return _metrics_render.render_metrics_json(_metrics_toolkit.compute_metrics())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--root", type=pathlib.Path, help="measure this directory")
    target.add_argument("--rev", help="measure this git revision of the current directory")
    parser.add_argument(
        "--config",
        type=pathlib.Path,
        help="architecture.toml to apply when the measured tree has none of its own",
    )
    parser.add_argument("--out", type=pathlib.Path, help="write here instead of stdout")
    args = parser.parse_args(argv)

    try:
        with contextlib.ExitStack() as stack:
            root = args.root
            if args.rev:
                root = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory()))
                export_revision(args.rev, root)
            if root is not None:
                os.environ["GUARDRAIL_ROOT"] = str(root.resolve())
            if args.config is not None:
                os.environ["GUARDRAIL_CONFIG"] = str(args.config.resolve())
            text = snapshot_json()
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        print(f"measure: cannot export {args.rev}: {detail}", file=sys.stderr)
        return 2
    except Exception as exc:  # any analyzer failure is one reportable outcome
        print(f"measure: cannot measure: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
