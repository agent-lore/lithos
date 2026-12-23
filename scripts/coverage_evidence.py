#!/usr/bin/env python3
"""Per-function test coverage as evidence: what the tests run, never a gate.

Before a function is refactored, someone has to know whether the tests execute
it. coverage.py already counts that per function; this script keeps those
counts and nothing else:

- ``normalize`` cuts a ``coverage json`` report down to covered and total
  lines and branches, per file and per function of the measured source.
- ``publish`` attaches that to a commit as a git note and pushes the notes ref.
  Nothing is committed to the tree, so no pull request edits a shared file. The
  guardrail hub reads the note when it fetches the repo.
- ``show`` prints the counts, from a local file or from a commit's note.
- ``compare`` lists the functions whose counts a change moved.

No threshold reads these numbers and nothing here fails a build over them.

Usage:
    python scripts/coverage_evidence.py normalize REPORT [--out FILE]
    python scripts/coverage_evidence.py publish [--file FILE] [--commit REV]
    python scripts/coverage_evidence.py show [--file FILE | --rev REV] [PATH ...]
    python scripts/coverage_evidence.py compare (--base FILE | --base-rev REV)
"""

from __future__ import annotations

import argparse
import json
import pathlib
import secrets
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

KIT_HOME = pathlib.Path(__file__).resolve().parents[1]
FORMAT = 1
# Every instance's notes live under this prefix, so one refspec fetches them.
NOTES = "refs/notes/guardrail/"
# Where a note about to be pushed is built, so the notes kept here are not sent.
# Each publish adds a name of its own: linked worktrees share their refs.
OUTGOING = "refs/notes/guardrail-outgoing/"
LOCAL_FILE = "coverage.json"
PUSH_ATTEMPTS = 5
# What `git ls-remote --exit-code` returns when the remote has no ref by that name.
NO_SUCH_REF = 2
ROWS_SHOWN = 40
# A note is made by the job that ran the tests, not by a person.
_IDENTITY = ("-c", "user.name=guardrail-kit", "-c", "user.email=guardrail-kit@localhost")

Counts = Mapping[str, Any]


class EvidenceError(Exception):
    """The report, the note or git cannot give what was asked for."""


def _project() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """The measured project's root, its source root and its local output dir."""
    sys.path.insert(0, str(KIT_HOME))
    from tests.guardrail import _common

    return _common.REPO_ROOT, _common.SRC_ROOT, _common.LOCAL_DIR


def _call(*args: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise EvidenceError("git executable not found") from exc


def _failure(args: Sequence[str], done: subprocess.CompletedProcess[str]) -> EvidenceError:
    command = next((a for a in args if not a.startswith("-") and "=" not in a), args[0])
    detail = done.stderr.strip() or done.stdout.strip()
    return EvidenceError(f"git {command} failed: {detail}")


def _git(*args: str, cwd: pathlib.Path, check: bool = True) -> str | None:
    """A git command's output, or None where it failed and ``check`` is off."""
    done = _call(*args, cwd=cwd)
    if done.returncode == 0:
        return done.stdout
    if check:
        raise _failure(args, done)
    return None


def _fetch_notes(root: pathlib.Path, remote: str, ref: str, into: str = "") -> bool:
    """Make ``into`` (``ref`` itself by default) the remote's ``ref``.

    False: the remote has none, and nothing here was touched.
    """
    if not remote or remote.startswith("-"):
        raise EvidenceError(f"invalid remote {remote!r}")
    listed = _call("ls-remote", "--exit-code", remote, ref, cwd=root)
    if listed.returncode == NO_SUCH_REF:
        return False
    if listed.returncode:
        raise _failure(["ls-remote"], listed)
    _git("fetch", "--quiet", "--no-tags", remote, f"+{ref}:{into or ref}", cwd=root)
    return True


def notes_ref(root: pathlib.Path) -> str:
    """The notes ref of the kit instance at ``root``.

    A repository with several instances (a monorepo) gets one ref per
    instance, named by where the instance sits in it.
    """
    prefix = (_git("rev-parse", "--show-prefix", cwd=root) or "").strip().strip("/")
    return NOTES + (f"in/{prefix}/coverage" if prefix else "coverage")


def _pair(summary: Mapping[str, Any], covered: str, total: str) -> list[int]:
    pair = [summary.get(covered), summary.get(total)]
    if any(type(n) is not int for n in pair):
        raise EvidenceError(f"the report has no {covered}/{total} counts")
    return [int(n or 0) for n in pair]


def _counts(summary: Mapping[str, Any], branches: bool) -> dict[str, Any]:
    counts: dict[str, Any] = {"lines": _pair(summary, "covered_lines", "num_statements")}
    if branches:
        counts["branches"] = _pair(summary, "covered_branches", "num_branches")
    return counts


def _located(row: Mapping[str, Any], counts: dict[str, Any]) -> dict[str, Any]:
    """``counts`` with the line the function starts on, where the report gives it."""
    line = row.get("start_line")
    return {"line": line, **counts} if type(line) is int else counts


def normalize(
    report: Mapping[str, Any], root: pathlib.Path, source: pathlib.Path, cwd: pathlib.Path
) -> dict[str, Any]:
    """The evidence in a coverage.py JSON report: counts, no line numbers run.

    Only files under ``source`` are kept, named relative to ``root`` as the
    metrics snapshot names them. ``cwd`` is where the report's relative file
    names start: the directory the tests ran in.
    """
    meta = report.get("meta") or {}
    branches = bool(meta.get("branch_coverage"))
    files: dict[str, Any] = {}
    regions = False
    for name, entry in sorted((report.get("files") or {}).items()):
        path = (cwd / name).resolve()
        if not path.is_relative_to(source.resolve()):
            continue
        regions = regions or "functions" in entry
        functions = {
            function: _located(row, _counts(row["summary"], branches))
            for function, row in sorted((entry.get("functions") or {}).items())
            # coverage.py files a module's top-level code under the empty name.
            if function
        }
        counts = _counts(entry["summary"], branches)
        files[path.relative_to(root.resolve()).as_posix()] = {**counts, "functions": functions}
    if files and not regions:
        raise EvidenceError("no per-function data in the report: coverage.py 7.6 or newer")
    tool = f"coverage.py {meta.get('version', 'unknown')}"
    return {"format": FORMAT, "tool": tool, "files": files}


def _is_pair(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(type(n) is int for n in value)
        and 0 <= value[0] <= value[1]
    )


def _counted(row: object) -> bool:
    """Whether ``row`` has covered/total lines, and branches as a pair if at all."""
    if not isinstance(row, dict) or not _is_pair(row.get("lines")):
        return False
    return "branches" not in row or _is_pair(row["branches"])


def parse(text: str) -> dict[str, Any]:
    """Evidence read back from a file or a note, refused when it is not that."""
    try:
        evidence = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise EvidenceError(f"not JSON: {exc}") from exc
    if not isinstance(evidence, dict) or evidence.get("format") != FORMAT:
        raise EvidenceError(f"not coverage evidence in format {FORMAT}")
    files = evidence.get("files")
    if not isinstance(files, dict):
        raise EvidenceError("coverage evidence without files")
    for path, entry in files.items():
        functions = entry.get("functions", {}) if isinstance(entry, dict) else None
        if not _counted(entry) or not isinstance(functions, dict):
            raise EvidenceError(f"{path}: no covered/total line counts")
        if not all(_counted(row) for row in functions.values()):
            raise EvidenceError(f"{path}: a function without covered/total line counts")
    return evidence


def read_note(root: pathlib.Path, rev: str, remote: str = "") -> dict[str, Any] | None:
    """The evidence attached to ``rev`` (None: that commit has none).

    With ``remote`` the answer is the remote's: its notes ref is fetched
    first, and where it has none, neither has the commit, whatever notes this
    clone still holds (they are left alone).
    """
    ref = notes_ref(root)
    if remote and not _fetch_notes(root, remote, ref):
        return None
    commit = _commit(root, rev)
    text = _git("notes", "--ref", ref, "show", commit, cwd=root, check=False)
    return None if text is None else parse(text)


def _commit(root: pathlib.Path, rev: str) -> str:
    """``rev`` as a commit id, without letting it become a git option."""
    if not rev or rev.startswith("-") or any(c.isspace() for c in rev):
        raise EvidenceError(f"invalid revision {rev!r}")
    wanted = f"{rev}^{{commit}}"
    resolved = _git("rev-parse", "--verify", "--quiet", wanted, cwd=root, check=False)
    # A full id names a commit this clone may not hold; its note is still readable.
    return resolved.strip() if resolved else rev


def _adopt(root: pathlib.Path, ref: str, pushed: str) -> str:
    """Move this clone's ``ref`` to the notes just pushed, unless it has them.

    A publisher that shares this git directory can push after this one and
    move the ref first. Its notes are built on these, so the ref stays there.
    Returns git's own words where the ref could not be moved, else "".
    """
    refused = ""
    for _ in range(PUSH_ATTEMPTS):
        found = _git("rev-parse", "--verify", "--quiet", ref, cwd=root, check=False)
        held = (found or "").strip()
        included = ("merge-base", "--is-ancestor", pushed, held)
        if held and _call(*included, cwd=root).returncode == 0:
            return ""
        moved = _call("update-ref", ref, pushed, held, cwd=root)
        if moved.returncode == 0:
            return ""
        refused = moved.stderr.strip() or "git update-ref failed"
    return refused


def publish(root: pathlib.Path, file: pathlib.Path, rev: str, remote: str) -> str:
    """Attach ``file`` to ``rev`` as its note and push the notes ref.

    What is pushed is the remote's own notes plus this one, built on a ref
    that only this call uses: a note this clone still holds and the remote
    withdrew is not sent back, and two publishers that share a git directory
    (linked worktrees) cannot push each other's work. Another push to the
    same ref can land in between (two merges, two jobs), so each attempt
    starts again from the remote's notes. A push refused for any other reason
    fails every attempt, and git's own words are reported. Afterwards this
    clone's notes hold what was pushed; where they cannot be updated the note
    is published all the same, and a warning on stderr says they are behind.
    """
    file = file.resolve()
    parse(file.read_text(encoding="utf-8"))
    ref = notes_ref(root)
    commit = _commit(root, rev)
    outgoing = OUTGOING + secrets.token_hex(8)
    refused = ""
    try:
        for _ in range(PUSH_ATTEMPTS):
            if not _fetch_notes(root, remote, ref, outgoing):
                _git("update-ref", "-d", outgoing, cwd=root)
            note = ("notes", "--ref", outgoing, "add", "--force", "--file", str(file))
            _git(*_IDENTITY, *note, commit, cwd=root)
            pushed = _call("push", "--quiet", remote, f"{outgoing}:{ref}", cwd=root)
            if pushed.returncode == 0:
                behind = _adopt(root, ref, outgoing)
                if behind:
                    told = f"coverage_evidence: the note is on {remote}, but {ref} "
                    print(told + f"in this clone was not updated: {behind}", file=sys.stderr)
                return ref
            refused = pushed.stderr.strip()
    finally:
        _git("update-ref", "-d", outgoing, cwd=root, check=False)
    tried = f"cannot push {ref} to {remote} after {PUSH_ATTEMPTS} attempts"
    raise EvidenceError(f"{tried}: {refused}")


def _functions(evidence: Mapping[str, Any]) -> Iterator[tuple[str, str, Counts]]:
    """``(path, function, counts)`` for every function, in file and line order."""
    for path, entry in sorted(evidence["files"].items()):
        rows = entry.get("functions") or {}
        for function, counts in sorted(rows.items(), key=lambda r: (r[1].get("line") or 0, r[0])):
            yield path, function, counts


def _cell(counts: Counts | None, key: str) -> str:
    pair = None if counts is None else counts.get(key)
    return "-" if not pair else f"{pair[0]}/{pair[1]}"


def _run_of(counts: Counts) -> str:
    return f"lines {_cell(counts, 'lines')}  branches {_cell(counts, 'branches')}"


def _under(path: str, wanted: Sequence[str]) -> bool:
    return any(path == w or path.startswith(w + "/") for w in wanted)


def show(evidence: Mapping[str, Any], paths: Sequence[str]) -> list[str]:
    """Covered/total lines and branches: per file, or per function of ``paths``."""
    lines = [f"measured by {evidence.get('tool', 'an unnamed tool')}"]
    files = evidence["files"]
    if not paths:
        return lines + [f"{path}  {_run_of(files[path])}" for path in sorted(files)]
    wanted = [p.rstrip("/") for p in paths]
    for path, function, counts in _functions(evidence):
        if _under(path, wanted):
            where = f"{path}:{counts['line']}" if "line" in counts else path
            lines.append(f"{where} {function}  {_run_of(counts)}")
    absent = [w for w in wanted if not any(_under(path, [w]) for path in files)]
    lines += [f"{w}: not in the report (the test run never loaded it)" for w in absent]
    return lines


Change = tuple[str, str, Counts | None, Counts | None]


def changed(base: Mapping[str, Any], head: Mapping[str, Any]) -> list[Change]:
    """``(path, function, before, after)`` wherever the two differ.

    ``before`` is None for a function only ``head`` reports, and ``after``
    for one only ``base`` does: deleted, or no longer loaded by any test. The
    second is unknown, not zero, and must not vanish from the comparison.
    """

    def measured(counts: Counts) -> tuple[Any, Any]:
        return counts.get("lines"), counts.get("branches")

    before = {(path, function): counts for path, function, counts in _functions(base)}
    rows: list[Change] = []
    for path, function, counts in _functions(head):
        old = before.pop((path, function), None)
        if old is None or measured(old) != measured(counts):
            rows.append((path, function, old, counts))
    rows += [(path, function, old, None) for (path, function), old in before.items()]
    return sorted(rows, key=lambda row: row[:2])


def _before_after(old: Counts | None, new: Counts | None, key: str) -> list[str]:
    before = "new" if old is None else _cell(old, key)
    return [before, "not reported" if new is None else _cell(new, key)]


def render_changes(rows: Sequence[Change]) -> list[str]:
    """A Markdown table of what ``changed`` found. Context for a reviewer only."""
    if not rows:
        return ["No function's test coverage changed."]
    lines = [
        "| Function | Lines run, before | after | Branches run, before | after |",
        "| --- | --- | --- | --- | --- |",
    ]
    for path, function, old, new in rows[:ROWS_SHOWN]:
        cells = [f"`{path}` `{function}`"]
        cells += _before_after(old, new, "lines") + _before_after(old, new, "branches")
        lines.append("| " + " | ".join(cells) + " |")
    if len(rows) > ROWS_SHOWN:
        lines.append(f"\n{len(rows) - ROWS_SHOWN} more functions are not shown.")
    if any(new is None for *_, new in rows):
        gone = "`not reported`: the function is gone, or no test loads its file any more."
        lines.append("\n" + gone)
    return lines


def _load(root: pathlib.Path, file: pathlib.Path | None, rev: str, remote: str) -> dict[str, Any]:
    if rev:
        evidence = read_note(root, rev, remote)
        if evidence is None:
            raise EvidenceError(f"no coverage is recorded for {rev}")
        return evidence
    path = file or _project()[2] / LOCAL_FILE
    try:
        return parse(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvidenceError(f"cannot read {path}: {exc.strerror}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    local = "the evidence file (default: .guardrail/" + LOCAL_FILE + ")"
    fetch = "fetch the notes from this remote first"

    one = commands.add_parser("normalize", help="cut a coverage.py JSON report down")
    one.add_argument("report", type=pathlib.Path, help="output of `coverage json`")
    one.add_argument("--out", type=pathlib.Path, help=local)

    two = commands.add_parser("publish", help="attach the evidence to a commit and push")
    two.add_argument("--file", type=pathlib.Path, help=local)
    two.add_argument("--commit", default="HEAD", help="the commit the tests ran on")
    two.add_argument("--remote", default="origin")

    three = commands.add_parser("show", help="print covered/total lines and branches")
    three.add_argument("--file", type=pathlib.Path, help=local)
    three.add_argument("--rev", default="", help="read this commit's note instead")
    three.add_argument("--fetch", default="", metavar="REMOTE", help=fetch)
    three.add_argument("paths", nargs="*", help="files or directories to list by function")

    four = commands.add_parser("compare", help="what a change did to coverage")
    base = four.add_mutually_exclusive_group(required=True)
    base.add_argument("--base", type=pathlib.Path, help="evidence file from before")
    base.add_argument("--base-rev", default="", help="the commit whose note is the base")
    four.add_argument("--file", type=pathlib.Path, help=local)
    four.add_argument("--fetch", default="", metavar="REMOTE", help=fetch)
    return parser


def _run(args: argparse.Namespace) -> list[str]:
    root, source, local_dir = _project()
    if args.command == "normalize":
        report = json.loads(args.report.read_text(encoding="utf-8"))
        evidence = normalize(report, root, source, pathlib.Path.cwd())
        out = args.out or local_dir / LOCAL_FILE
        if args.out is None:
            from scripts.measure import self_ignoring

            self_ignoring(local_dir)
        text = json.dumps(evidence, indent=1, sort_keys=True) + "\n"
        out.write_text(text, encoding="utf-8", newline="\n")
        return [f"{len(evidence['files'])} files -> {out}"]
    if args.command == "publish":
        ref = publish(root, args.file or local_dir / LOCAL_FILE, args.commit, args.remote)
        return [f"attached to {args.commit} on {ref}"]
    if args.command == "show":
        return show(_load(root, args.file, args.rev, args.fetch), args.paths)
    head = _load(root, args.file, "", "")
    if args.base_rev:
        base = read_note(root, args.base_rev, args.fetch)
        if base is None:
            return [f"No coverage is recorded for the base ({args.base_rev})."]
    else:
        base = _load(root, args.base, "", "")
    title = "### Test coverage of the functions this change touched"
    return [title, "", *render_changes(changed(base, head))]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        lines = _run(args)
    except (EvidenceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"coverage_evidence: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
