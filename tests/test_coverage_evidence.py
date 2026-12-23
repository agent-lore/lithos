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


# What gcovr, lcov and llvm-cov write for a C++ test run. The function records
# name a lambda apart from the function it is written in, and are not read.
TRACEFILE = """\
TN:
SF:src/core/engine.cpp
FN:4,Engine::run()
FN:6,Engine::run()::{lambda()#1}::operator()() const
FNDA:3,Engine::run()
DA:4,3
DA:5,3
DA:6,0
DA:7,3,2e06e62ddaa9cc1409ff4fda40d456aa
DA:12,0
BRDA:5,0,0,2
BRDA:5,0,1,-
BRDA:12,0,0,-
LF:5
LH:3
end_of_record
SF:src/core/engine.h
DA:3,1
end_of_record
SF:/usr/include/c++/13/vector
DA:1,9
end_of_record
"""
SPANS = {
    "src/core/engine.cpp": [("Engine::stop()", 12, 14), ("Engine::run()", 4, 8)],
    "src/core/engine.h": [("Engine::size() const", 3, 3), ("Engine::unused()", 9, 9)],
}


def _cut(tmp_path: Path, text: str = TRACEFILE, **more: Any) -> dict[str, Any]:
    source = tmp_path / "src"
    return coverage_evidence.normalize_tracefile(text, SPANS, tmp_path, source, tmp_path, **more)


def test_a_tracefile_is_cut_into_the_functions_the_analyzer_measures(tmp_path: Path) -> None:
    evidence = _cut(tmp_path, tool="gcovr 8.9")

    assert evidence == {
        "format": 1,
        "tool": "gcovr 8.9",
        "files": {
            "src/core/engine.cpp": {
                "lines": [3, 5],
                "branches": [1, 3],
                "functions": {
                    # The lambda's line is the function's: it is written inside it.
                    "Engine::run()": {"line": 4, "lines": [3, 4], "branches": [1, 2]},
                    "Engine::stop()": {"line": 12, "lines": [0, 1], "branches": [0, 1]},
                },
            },
            "src/core/engine.h": {
                "lines": [1, 1],
                "branches": [0, 0],
                # ``unused`` has no instrumented line: nothing is known of it.
                "functions": {
                    "Engine::size() const": {"line": 3, "lines": [1, 1], "branches": [0, 0]}
                },
            },
        },
    }
    assert coverage_evidence.parse(json.dumps(evidence)) == evidence


def test_a_tracefile_without_branch_records_claims_no_branches(tmp_path: Path) -> None:
    lines_only = "\n".join(r for r in TRACEFILE.splitlines() if not r.startswith("BRDA"))

    evidence = _cut(tmp_path, lines_only)

    assert evidence["tool"] == "an lcov tracefile"
    assert evidence["files"]["src/core/engine.cpp"] == {
        "lines": [3, 5],
        "functions": {
            "Engine::run()": {"line": 4, "lines": [3, 4]},
            "Engine::stop()": {"line": 12, "lines": [0, 1]},
        },
    }


def test_a_file_measured_by_two_test_binaries_is_added_up(tmp_path: Path) -> None:
    again = "SF:src/core/engine.cpp\nDA:6,2\nDA:12,0\nBRDA:5,0,1,4\nend_of_record\n"

    run = _cut(tmp_path, TRACEFILE + again)["files"]["src/core/engine.cpp"]["functions"]

    assert run["Engine::run()"] == {"line": 4, "lines": [4, 4], "branches": [2, 2]}
    assert run["Engine::stop()"] == {"line": 12, "lines": [0, 1], "branches": [0, 1]}


def test_a_name_written_twice_in_one_file_is_told_apart_by_its_line(tmp_path: Path) -> None:
    spans = {"src/core/engine.cpp": [("helper()", 12, 12), ("helper()", 4, 5)]}
    source = tmp_path / "src"

    evidence = coverage_evidence.normalize_tracefile(TRACEFILE, spans, tmp_path, source, tmp_path)

    assert evidence["files"]["src/core/engine.cpp"]["functions"] == {
        "helper()": {"line": 4, "lines": [2, 2], "branches": [1, 2]},
        "helper()@12": {"line": 12, "lines": [0, 1], "branches": [0, 1]},
    }


def test_a_file_named_two_ways_is_one_file(tmp_path: Path) -> None:
    # One test binary names it from the project, another by its full path.
    full = tmp_path / "src" / "core" / "engine.cpp"
    text = f"SF:src/core/engine.cpp\nDA:4,1\nDA:5,0\nSF:{full}\nDA:4,0\nDA:5,1\n"

    evidence = _cut(tmp_path, text)

    assert list(evidence["files"]) == ["src/core/engine.cpp"]
    assert evidence["files"]["src/core/engine.cpp"]["lines"] == [2, 2]


@pytest.mark.parametrize(
    ("beside", "kept"),
    [
        # Two methods written on line 4: its count does not say which of them ran.
        ([("A::on()", 4, 4), ("A::off()", 4, 4)], []),
        # The second begins where the first ends, and each has lines of its own.
        ([("first()", 4, 6), ("second()", 6, 7)], ["first()", "second()"]),
        # One written inside the other is counted in both, as before.
        (
            [("outer()", 4, 8), ("outer()::Local::inner()", 6, 6)],
            ["outer()", "outer()::Local::inner()"],
        ),
        # Three begin on line 4 and one goes on: only that one has lines of its own.
        ([("on()", 4, 4), ("off()", 4, 4), ("run()", 4, 6)], ["run()"]),
    ],
)
def test_a_function_with_no_line_of_its_own_gets_no_figures(
    tmp_path: Path, beside: list[tuple[str, int, int]], kept: list[str]
) -> None:
    spans = {"src/core/engine.cpp": beside}
    source = tmp_path / "src"

    evidence = coverage_evidence.normalize_tracefile(TRACEFILE, spans, tmp_path, source, tmp_path)

    measured = evidence["files"]["src/core/engine.cpp"]
    assert sorted(measured["functions"]) == sorted(kept)
    assert measured["lines"] == [3, 5]  # the file's own counts are as they were


def test_a_tracefile_from_another_checkout_is_refused_not_written_empty(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A coverage build in a container names its own paths: none is under this root.
    tmp_path = project
    elsewhere = "SF:/work/checkout/src/core/engine.cpp\nDA:4,3\nend_of_record\n"
    unmeasured = (
        "SF:src/core/engine.cpp\nend_of_record\n"
        + "SF:/usr/include/c++/13/vector\nDA:1,9\nend_of_record\n"
    )
    report, out = tmp_path / "coverage.info", tmp_path / "out.json"
    report.write_text(elsewhere, encoding="utf-8")

    with pytest.raises(coverage_evidence.EvidenceError, match="measured nothing under") as refused:
        _cut(tmp_path, elsewhere)
    with pytest.raises(coverage_evidence.EvidenceError, match="measured nothing under"):
        _cut(tmp_path, unmeasured)  # the file is named, and no line of it was instrumented
    status = coverage_evidence.main(["normalize", str(report), "--out", str(out)])

    assert str(tmp_path / "src") in str(refused.value)
    assert "/work/checkout/src/core/engine.cpp" in str(refused.value)
    assert status == 2 and not out.exists()
    assert "Normalize it in the checkout the tests ran in" in capsys.readouterr().err


def test_instrumented_lines_that_never_ran_are_evidence(tmp_path: Path) -> None:
    evidence = _cut(tmp_path, "SF:src/core/engine.cpp\nDA:4,0\nDA:5,0\nend_of_record\n")

    assert evidence["files"]["src/core/engine.cpp"]["lines"] == [0, 2]


@pytest.mark.parametrize(
    "text",
    ["", "TN:\nend_of_record\n", "DA:4,3\n", "SF:a.cpp\nDA:x,3\n", "SF:a.cpp\nBRDA:5,0,1\n"],
)
def test_text_that_is_not_a_tracefile_is_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(coverage_evidence.EvidenceError, match="not an lcov tracefile"):
        _cut(tmp_path, text)


def test_a_branch_written_as_an_expression_and_a_counter_that_overflowed(
    tmp_path: Path,
) -> None:
    # lcov 2 can name a branch by its expression, commas included, and mark a
    # block as exceptional; gcov prints a negative count for a counter that wrapped.
    text = (
        "SF:src/core/engine.cpp\nDA:4,-7\nDA:5,2\n"
        + "BRDA:5,e0,f(a, b) == true,1\nBRDA:5,e0,f(a, b) == false,-3\nend_of_record\n"
    )

    run = _cut(tmp_path, text)["files"]["src/core/engine.cpp"]["functions"]["Engine::run()"]

    assert run == {"line": 4, "lines": [1, 2], "branches": [1, 2]}


def test_the_command_says_when_a_report_is_neither_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty, marked = tmp_path / "empty.info", tmp_path / "report.json"
    empty.write_text("TN:\n", encoding="utf-8")
    marked.write_text(json.dumps(_report()), encoding="utf-8-sig")  # with a byte-order mark
    out = ["--out", str(tmp_path / "out.json")]

    nothing = coverage_evidence.main(["normalize", str(empty), *out])
    said = capsys.readouterr().err
    named = coverage_evidence.main(["normalize", str(marked), "--tool", "gcovr", *out])

    assert (nothing, named) == (2, 2)
    assert "neither a coverage.py JSON report nor an lcov tracefile" in said
    assert "--tool is for an lcov tracefile" in capsys.readouterr().err


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project for the command to measure, whose reports name files from its root."""
    placed = (tmp_path, tmp_path / "src", tmp_path / ".guardrail")
    monkeypatch.setattr(coverage_evidence, "_project", lambda: placed)
    monkeypatch.setattr(coverage_evidence, "_spans", lambda: SPANS)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _normalized_by_the_command(tmp_path: Path, report: str, *more: str) -> dict[str, Any]:
    given, out = tmp_path / "report", tmp_path / "out.json"
    given.write_text(report, encoding="utf-8")
    assert coverage_evidence.main(["normalize", str(given), "--out", str(out), *more]) == 0
    return json.loads(out.read_text(encoding="utf-8"))


def test_the_evidence_says_which_tests_ran_when_told(project: Path) -> None:
    # A run that leaves a suite out shows what only that suite reaches as not
    # run, so the label travels with the counts, on one line.
    ran = "pytest -m\n  'not integration'  tests/"

    python = _normalized_by_the_command(project, json.dumps(_report()), "--tests", ran)
    cpp = _normalized_by_the_command(project, TRACEFILE, "--tests", "ctest, host build")
    unsaid = _normalized_by_the_command(project, json.dumps(_report()))

    assert list(python["files"]) == ["src/mini/core.py"]

    assert python["tests"] == "pytest -m 'not integration' tests/"
    assert (cpp["tests"], cpp["tool"]) == ("ctest, host build", "an lcov tracefile")
    assert "tests" not in unsaid
    assert coverage_evidence.parse(json.dumps(python)) == python


def test_a_label_for_the_tests_is_a_line_not_a_log(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, out = project / "report.json", project / "out.json"
    report.write_text(json.dumps(_report()), encoding="utf-8")
    long = "pytest " + "tests/test_one.py " * 20

    done = coverage_evidence.main(["normalize", str(report), "--out", str(out), "--tests", long])

    assert done == 2
    assert "--tests is over 120 characters" in capsys.readouterr().err
    assert not out.exists()


def test_show_names_the_tests_that_ran() -> None:
    evidence = {**_evidence(double=(3, 3)), "tests": "pytest -m 'not integration'"}

    first = coverage_evidence.show(evidence, [])[0]

    assert first == "measured by coverage.py 7.18.0, running pytest -m 'not integration'"
    assert coverage_evidence.show(_evidence(), [])[0] == "measured by coverage.py 7.18.0"


def test_evidence_whose_label_for_the_tests_is_not_text_is_refused() -> None:
    with pytest.raises(coverage_evidence.EvidenceError, match="`tests` is not text"):
        coverage_evidence.parse(json.dumps({**_evidence(), "tests": ["unit"]}))


def test_a_tracefile_is_for_a_cpp_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Where the kit measures Python, a tracefile's lines cannot be cut into
    # its functions, and the command says which report to pass.
    from tests.guardrail import _common

    monkeypatch.setattr(_common, "LANGUAGE", "python")
    report = tmp_path / "coverage.info"
    report.write_text(TRACEFILE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    done = coverage_evidence.main(["normalize", str(report), "--out", str(tmp_path / "out.json")])

    assert done == 2
    assert "for a C++ project only" in capsys.readouterr().err


def test_a_report_of_another_checkout_s_files_is_refused(tmp_path: Path) -> None:
    report = _report()
    report["files"] = {f"/work/checkout/{name}": entry for name, entry in report["files"].items()}

    with pytest.raises(coverage_evidence.EvidenceError, match="measured nothing under"):
        coverage_evidence.normalize(report, tmp_path, tmp_path / "src" / "mini", tmp_path)
    with pytest.raises(coverage_evidence.EvidenceError, match="it names no file"):
        coverage_evidence.normalize({"meta": {}}, tmp_path, tmp_path / "src" / "mini", tmp_path)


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
