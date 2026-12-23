"""scripts/coverage_evidence.py: per-function coverage kept as a commit's git note.

The git cases run against a bare repository standing in for the remote, with
two clones of it: the job that publishes and a reader that only fetches.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import coverage_evidence  # pyright: ignore[reportMissingImports]


def _summary(lines: tuple[int, int], branches: tuple[int, int]) -> dict[str, Any]:
    return {
        "covered_lines": lines[0],
        "num_statements": lines[1],
        "covered_branches": branches[0],
        "num_branches": branches[1],
        "percent_covered": 50.0,
    }


def _report(branch_coverage: bool = True) -> dict[str, Any]:
    """What ``coverage json`` writes, cut to the fields the script reads."""
    return {
        "meta": {"version": "7.18.0", "branch_coverage": branch_coverage},
        "files": {
            "src/mini/core.py": {
                "summary": _summary((5, 8), (1, 4)),
                "executed_lines": [1, 2, 3],
                "functions": {
                    "": {"start_line": 1, "summary": _summary((2, 2), (0, 0))},
                    "Parser.parse": {"start_line": 9, "summary": _summary((0, 3), (0, 2))},
                    "double": {"start_line": 4, "summary": _summary((3, 3), (1, 2))},
                },
            },
            "tests/test_core.py": {"summary": _summary((4, 4), (0, 0)), "functions": {}},
        },
    }


def _evidence(**functions: tuple[int, int]) -> dict[str, Any]:
    rows = {
        name: {"line": 10 * (index + 1), "lines": list(pair), "branches": [0, 2]}
        for index, (name, pair) in enumerate(functions.items())
    }
    files = {"src/mini/core.py": {"lines": [5, 8], "branches": [1, 4], "functions": rows}}
    return {"format": 1, "tool": "coverage.py 7.18.0", "files": files}


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    done = subprocess.run(
        ["git", *identity, *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _clone(remote: Path, into: Path) -> Path:
    _git(remote.parent, "clone", "--quiet", str(remote), str(into))
    return into


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "--quiet", "-m", name)
    _git(repo, "push", "--quiet", "origin", "HEAD:main")
    return _git(repo, "rev-parse", "HEAD")


def _written(directory: Path, evidence: dict[str, Any]) -> Path:
    path = directory / "evidence.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return path


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--quiet", "--bare", "--initial-branch", "main")
    return bare


def test_a_report_is_cut_to_counts_for_the_measured_source(tmp_path: Path) -> None:
    source = tmp_path / "src" / "mini"

    evidence = coverage_evidence.normalize(_report(), tmp_path, source, tmp_path)

    assert evidence == {
        "format": 1,
        "tool": "coverage.py 7.18.0",
        "files": {
            "src/mini/core.py": {
                "lines": [5, 8],
                "branches": [1, 4],
                "functions": {
                    "Parser.parse": {"line": 9, "lines": [0, 3], "branches": [0, 2]},
                    "double": {"line": 4, "lines": [3, 3], "branches": [1, 2]},
                },
            }
        },
    }


def test_a_run_without_branch_measurement_claims_no_branches(tmp_path: Path) -> None:
    source = tmp_path / "src" / "mini"

    evidence = coverage_evidence.normalize(_report(False), tmp_path, source, tmp_path)

    assert "branches" not in evidence["files"]["src/mini/core.py"]
    assert evidence["files"]["src/mini/core.py"]["functions"]["double"] == {
        "line": 4,
        "lines": [3, 3],
    }


def test_a_report_without_functions_is_refused(tmp_path: Path) -> None:
    report = _report()
    del report["files"]["src/mini/core.py"]["functions"]

    with pytest.raises(coverage_evidence.EvidenceError, match="per-function"):
        coverage_evidence.normalize(report, tmp_path, tmp_path / "src" / "mini", tmp_path)


def test_a_published_note_is_read_by_a_clone_that_only_fetches(
    tmp_path: Path, remote: Path
) -> None:
    job = _clone(remote, tmp_path / "job")
    commit = _commit(job, "a.py")
    evidence = _evidence(double=(3, 3))

    ref = coverage_evidence.publish(job, _written(tmp_path, evidence), "HEAD", "origin")

    reader = _clone(remote, tmp_path / "reader")
    assert ref == "refs/notes/guardrail/coverage"
    assert coverage_evidence.read_note(reader, commit) is None
    assert coverage_evidence.read_note(reader, commit, "origin") == evidence
    assert _git(job, "status", "--porcelain") == ""


def test_a_push_that_loses_a_race_starts_again_from_the_remote_s_notes(
    tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _clone(remote, tmp_path / "job")
    first = _commit(job, "a.py")
    second = _commit(job, "b.py")
    other = _clone(remote, tmp_path / "other")
    earlier = _written(tmp_path, _evidence(double=(1, 3)))
    real, pushes = coverage_evidence._call, []

    def racing(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[0] == "push" and not pushes:
            pushes.append(args)
            coverage_evidence.publish(other, earlier, first, "origin")
        return real(*args, cwd=cwd)

    monkeypatch.setattr(coverage_evidence, "_call", racing)
    later = tmp_path / "later"
    later.mkdir()
    coverage_evidence.publish(job, _written(later, _evidence(double=(3, 3))), second, "origin")

    reader = _clone(remote, tmp_path / "reader")
    assert coverage_evidence.read_note(reader, first, "origin") == _evidence(double=(1, 3))
    assert coverage_evidence.read_note(reader, second) == _evidence(double=(3, 3))


def test_two_publishers_sharing_a_git_directory_both_get_their_note_there(
    tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Linked worktrees share their refs. One publisher is held just before its
    # push while the other prepares its note, then finishes before the other pushes.
    job = _clone(remote, tmp_path / "job")
    first = _commit(job, "a.py")
    second = _commit(job, "b.py")
    linked = tmp_path / "linked"
    _git(job, "worktree", "add", "--quiet", "--detach", str(linked))
    earlier = _written(tmp_path, _evidence(double=(1, 3)))
    later = tmp_path / "later"
    later.mkdir()
    real = coverage_evidence._call
    held, prepared, finished = threading.Event(), threading.Event(), threading.Event()

    def interleaved(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[0] == "push" and cwd == job and not held.is_set():
            held.set()
            prepared.wait(30)
        elif args[0] == "push" and cwd == linked and not prepared.is_set():
            prepared.set()
            finished.wait(30)
        return real(*args, cwd=cwd)

    def publish_first() -> None:
        try:
            coverage_evidence.publish(job, earlier, first, "origin")
        finally:
            finished.set()

    monkeypatch.setattr(coverage_evidence, "_call", interleaved)
    one = threading.Thread(target=publish_first)
    one.start()
    assert held.wait(30)
    coverage_evidence.publish(linked, _written(later, _evidence(double=(3, 3))), second, "origin")
    one.join(30)

    reader = _clone(remote, tmp_path / "reader")
    assert coverage_evidence.read_note(reader, first, "origin") == _evidence(double=(1, 3))
    assert coverage_evidence.read_note(reader, second) == _evidence(double=(3, 3))
    assert _git(job, "for-each-ref", "refs/notes/guardrail-outgoing") == ""


def test_a_publisher_that_finishes_late_keeps_the_notes_another_put_here_since(
    tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Linked worktrees share their refs. The second publisher starts and ends
    # between the first one's push and its update of the notes they share.
    job = _clone(remote, tmp_path / "job")
    first = _commit(job, "a.py")
    second = _commit(job, "b.py")
    linked = tmp_path / "linked"
    _git(job, "worktree", "add", "--quiet", "--detach", str(linked))
    later = tmp_path / "later"
    later.mkdir()
    after = _written(later, _evidence(double=(3, 3)))
    real = coverage_evidence._call

    def overtaken(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        done = real(*args, cwd=cwd)
        if args[0] == "push" and cwd == job:
            coverage_evidence.publish(linked, after, second, "origin")
        return done

    monkeypatch.setattr(coverage_evidence, "_call", overtaken)
    coverage_evidence.publish(job, _written(tmp_path, _evidence(double=(1, 3))), first, "origin")

    for clone in (job, linked):
        assert coverage_evidence.read_note(clone, first) == _evidence(double=(1, 3))
        assert coverage_evidence.read_note(clone, second) == _evidence(double=(3, 3))


def test_a_note_this_clone_cannot_keep_is_published_and_the_clone_says_it_is_behind(
    tmp_path: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    job = _clone(remote, tmp_path / "job")
    commit = _commit(job, "a.py")
    evidence = _evidence(double=(3, 3))
    stale = job / ".git" / "refs" / "notes" / "guardrail" / "coverage.lock"
    stale.parent.mkdir(parents=True)
    stale.write_text("", encoding="utf-8")  # left by a git process that died

    ref = coverage_evidence.publish(job, _written(tmp_path, evidence), "HEAD", "origin")

    warned = capsys.readouterr().err
    reader = _clone(remote, tmp_path / "reader")
    assert coverage_evidence.read_note(reader, commit, "origin") == evidence
    assert coverage_evidence.read_note(job, commit) is None
    assert f"the note is on origin, but {ref} in this clone was not updated" in warned
    assert "coverage.lock" in warned  # git's own words


def test_a_push_the_remote_refuses_is_reported_in_git_s_own_words(
    tmp_path: Path, remote: Path
) -> None:
    job = _clone(remote, tmp_path / "job")
    _commit(job, "a.py")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho notes are not welcome here >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    with pytest.raises(coverage_evidence.EvidenceError, match="notes are not welcome here"):
        coverage_evidence.publish(
            job, _written(tmp_path, _evidence(double=(3, 3))), "HEAD", "origin"
        )


@pytest.mark.parametrize("name", ["--upload-pack=touch pwned", "-x", ""])
def test_a_remote_name_can_never_become_a_git_option(
    tmp_path: Path, remote: Path, name: str
) -> None:
    job = _clone(remote, tmp_path / "job")
    commit = _commit(job, "a.py")
    file = _written(tmp_path, _evidence(double=(3, 3)))

    with pytest.raises(coverage_evidence.EvidenceError, match="invalid remote"):
        coverage_evidence.publish(job, file, "HEAD", name)
    if name:
        with pytest.raises(coverage_evidence.EvidenceError, match="invalid remote"):
            coverage_evidence.read_note(job, commit, name)


def test_a_relative_file_is_the_one_in_the_directory_the_command_ran_in(
    tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _clone(remote, tmp_path / "job")
    commit = _commit(job, "a.py")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _written(elsewhere, _evidence(double=(3, 3)))
    monkeypatch.chdir(elsewhere)

    coverage_evidence.publish(job, Path("evidence.json"), "HEAD", "origin")

    assert coverage_evidence.read_note(job, commit) == _evidence(double=(3, 3))


def test_text_nested_too_deep_to_parse_is_refused_as_not_evidence() -> None:
    with pytest.raises(coverage_evidence.EvidenceError, match="not JSON"):
        coverage_evidence.parse("[" * 100_000)


def test_each_instance_of_a_monorepo_has_a_notes_ref_of_its_own(
    tmp_path: Path, remote: Path
) -> None:
    job = _clone(remote, tmp_path / "job")
    (job / "server").mkdir()

    assert coverage_evidence.notes_ref(job / "server").endswith("/in/server/coverage")


def test_a_file_that_is_not_evidence_is_never_attached(tmp_path: Path, remote: Path) -> None:
    job = _clone(remote, tmp_path / "job")
    _commit(job, "a.py")
    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps(_report()), encoding="utf-8")

    with pytest.raises(coverage_evidence.EvidenceError, match="format 1"):
        coverage_evidence.publish(job, raw, "HEAD", "origin")

    assert _git(remote, "for-each-ref", "refs/notes") == ""


def test_compare_lists_the_functions_whose_counts_moved() -> None:
    base = _evidence(double=(1, 3), parse=(2, 2))
    head = _evidence(double=(3, 3), parse=(2, 2), added=(0, 4))

    rows = coverage_evidence.changed(base, head)
    table = "\n".join(coverage_evidence.render_changes(rows))

    assert [(function, old is None) for _, function, old, _ in rows] == [
        ("added", True),
        ("double", False),
    ]
    assert "| `src/mini/core.py` `double` | 1/3 | 3/3 | 0/2 | 0/2 |" in table
    assert "| `src/mini/core.py` `added` | new | 0/4 | new | 0/2 |" in table
    assert "parse" not in table and "not reported" not in table


def test_a_function_the_head_no_longer_reports_stays_in_the_comparison() -> None:
    # The only test that loaded the module is gone: without `source` set,
    # coverage.py then leaves the whole file out of the report.
    base = _evidence(double=(3, 3), parse=(2, 2))
    head = {"format": 1, "tool": "coverage.py 7.18.0", "files": {}}

    rows = coverage_evidence.changed(base, head)
    table = "\n".join(coverage_evidence.render_changes(rows))

    assert [(function, new) for _, function, _, new in rows] == [("double", None), ("parse", None)]
    assert "| `src/mini/core.py` `double` | 3/3 | not reported | 0/2 | not reported |" in table
    assert "No function's test coverage changed" not in table
    assert "the function is gone, or no test loads its file any more" in table


@pytest.mark.parametrize(
    "broken",
    [
        {"src/mini/core.py": {"functions": {}}},
        {"src/mini/core.py": {"lines": [1], "functions": {}}},
        {"src/mini/core.py": {"lines": [1, 2], "branches": [3, 2]}},
        {"src/mini/core.py": {"lines": [1, 2], "functions": {"double": {"line": 4}}}},
        {"src/mini/core.py": {"lines": [1, 2], "functions": ["double"]}},
        {"src/mini/core.py": "all of it"},
    ],
)
def test_evidence_without_its_counts_is_refused_before_it_is_shown_or_published(
    tmp_path: Path, remote: Path, broken: dict[str, Any]
) -> None:
    job = _clone(remote, tmp_path / "job")
    _commit(job, "a.py")
    file = _written(tmp_path, {"format": 1, "tool": "another tool", "files": broken})

    with pytest.raises(coverage_evidence.EvidenceError, match="covered/total line counts"):
        coverage_evidence.publish(job, file, "HEAD", "origin")

    assert coverage_evidence.main(["show", "--file", str(file), "src/mini/core.py"]) == 2
    assert _git(remote, "for-each-ref", "refs/notes") == ""


def test_a_remote_that_withdrew_its_notes_has_none_whatever_this_clone_still_holds(
    tmp_path: Path, remote: Path
) -> None:
    job = _clone(remote, tmp_path / "job")
    commit = _commit(job, "a.py")
    ref = coverage_evidence.publish(
        job, _written(tmp_path, _evidence(double=(3, 3))), "HEAD", "origin"
    )
    _git(remote, "update-ref", "-d", ref)

    assert coverage_evidence.read_note(job, commit, "origin") is None
    # The local notes are left alone: a developer's own are not the remote's to delete.
    assert coverage_evidence.read_note(job, commit) == _evidence(double=(3, 3))


def test_publishing_does_not_send_back_notes_the_remote_withdrew(
    tmp_path: Path, remote: Path
) -> None:
    job = _clone(remote, tmp_path / "job")
    first = _commit(job, "a.py")
    second = _commit(job, "b.py")
    file = _written(tmp_path, _evidence(double=(3, 3)))
    ref = coverage_evidence.publish(job, file, first, "origin")
    _git(remote, "update-ref", "-d", ref)

    coverage_evidence.publish(job, file, second, "origin")

    reader = _clone(remote, tmp_path / "reader")
    assert coverage_evidence.read_note(reader, first, "origin") is None
    assert coverage_evidence.read_note(reader, second) == _evidence(double=(3, 3))
    assert coverage_evidence.read_note(job, first) is None
    assert _git(job, "for-each-ref", "refs/notes") == _git(reader, "for-each-ref", "refs/notes")


def test_a_report_without_start_lines_claims_none(tmp_path: Path) -> None:
    report = _report()
    for row in report["files"]["src/mini/core.py"]["functions"].values():
        del row["start_line"]

    evidence = coverage_evidence.normalize(report, tmp_path, tmp_path / "src" / "mini", tmp_path)

    assert evidence["files"]["src/mini/core.py"]["functions"]["double"] == {
        "lines": [3, 3],
        "branches": [1, 2],
    }
    shown = coverage_evidence.show(evidence, ["src/mini"])
    assert "src/mini/core.py double  lines 3/3  branches 1/2" in shown


def test_show_lists_a_file_by_function_and_says_what_the_run_never_loaded() -> None:
    evidence = _evidence(double=(3, 3))

    lines = coverage_evidence.show(evidence, ["src/mini/core.py", "src/mini/gone.py"])

    assert lines[0] == "measured by coverage.py 7.18.0"
    assert lines[1] == "src/mini/core.py:10 double  lines 3/3  branches 0/2"
    assert lines[2].startswith("src/mini/gone.py: not in the report")
    assert coverage_evidence.show(evidence, []) == [
        "measured by coverage.py 7.18.0",
        "src/mini/core.py  lines 5/8  branches 1/4",
    ]


def test_the_command_prints_a_comparison_and_reports_a_missing_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _written(tmp_path, _evidence(double=(1, 3)))
    after = tmp_path / "after"
    after.mkdir()
    head = _written(after, _evidence(double=(3, 3)))

    done = coverage_evidence.main(["compare", "--base", str(base), "--file", str(head)])
    printed = capsys.readouterr().out
    missing = coverage_evidence.main(["show", "--file", str(tmp_path / "none.json")])

    assert done == 0
    assert "### Test coverage of the functions this change touched" in printed
    assert "`double` | 1/3 | 3/3 |" in printed
    assert missing == 2
    assert "cannot read" in capsys.readouterr().err
