"""scripts/measure.py: the analyzer pointed at a tree other than its own project.

The end-to-end case measures a tiny synthetic project in a subprocess (the
analyzer binds its target at import, one tree per process) — the same call CI
makes for a pull request's base revision and the hub makes for every commit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import measure  # pyright: ignore[reportMissingImports]

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

ARCHITECTURE = """\
[project]
root_package = "mini"
src_layout = "src"

[components]
Core = ["mini.core"]
Api = ["mini.api", "mini"]

[tiers]
Entrypoints = ["Api"]
Core = ["Core"]

[budgets]
component_cycles = 0

[domain]
include_modules = []
exclude_modules = []
"""

SOURCES = {
    "src/mini/__init__.py": "",
    "src/mini/core.py": "def double(x: int) -> int:\n    return 2 * x\n",
    "src/mini/api.py": (
        "from mini.core import double\n\n\ndef handle(x: int) -> int:\n    return " + "double(x)\n"
    ),
    "tests/test_core.py": "def test_nothing() -> None:\n    assert True\n",
}


def _write_project(root: Path, architecture: bool = True) -> Path:
    for rel, content in SOURCES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if architecture:
        (root / "docs").mkdir()
        (root / "docs" / "architecture.toml").write_text(ARCHITECTURE, encoding="utf-8")
    return root


def _measure(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_kit_version_is_read_from_this_kit() -> None:
    version = measure.kit_version()

    assert version and all(part.isdigit() for part in version.split("."))


def test_self_ignoring_directory_cannot_be_committed(tmp_path: Path) -> None:
    directory = measure.self_ignoring(tmp_path / ".guardrail")

    assert (directory / ".gitignore").read_text(encoding="utf-8") == "*\n"


def test_export_rejects_a_revision_that_looks_like_an_option(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid revision"):
        measure.export_revision("--output=/tmp/x", tmp_path)


def test_measures_a_foreign_tree_without_touching_it(tmp_path: Path) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project")
    before = sorted(p.relative_to(project) for p in project.rglob("*"))

    result = _measure("--root", str(project), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    assert snapshot["measurement"]["analyzer_version"] == measure.kit_version()
    assert snapshot["size"]["total_modules"] == 3
    assert snapshot["modules"]["mini.core"]["path"] == "src/mini/core.py"
    assert [(e["source"], e["target"]) for e in snapshot["graph"]["edges"]] == [("Api", "Core")]
    assert sorted(p.relative_to(project) for p in project.rglob("*")) == before


FACTORY = """\
def register(app):
    @app.tool(
        name="first",
    )
    def first(x):
        if x:
            return 1
        return 2

    class Local:
        def method(self):
            return 3

    async def second():
        return 4

    return app
"""


def test_a_line_counts_once_in_the_innermost_function_that_holds_it(tmp_path: Path) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project")
    (project / "src/mini/core.py").write_text(FACTORY, encoding="utf-8")

    result = _measure("--root", str(project), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    lengths = {
        name.removeprefix("mini.core."): stats["length"]
        for name, stats in snapshot["functions"].items()
        if stats["module"] == "mini.core"
    }
    # The factory keeps its wiring: its own statements, the decorator of a
    # handler, the blank lines between them and the header of a local class.
    assert lengths == {
        "register": 9,
        "register.first": 4,
        "register.Local.method": 2,
        "register.second": 2,
    }
    assert sum(lengths.values()) == len(FACTORY.splitlines())
    assert snapshot["complexity"]["function_lengths"]["max_function"] == "mini.core.register"
    assert snapshot["measurement"]["definitions"]["complexity"] == 2


def test_suppressions_are_counted_in_the_source_and_skips_in_the_tests(tmp_path: Path) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project")
    (project / "src/mini/core.py").write_text(
        "import os  # noqa: F401\n\n\n"
        + "def double(x: int) -> int:  # pragma: no cover\n"
        + "    return 2 * x  # type: ignore[operator]\n",
        encoding="utf-8",
    )
    (project / "tests/test_core.py").write_text(
        "import pytest  # type: ignore\n\n\n"
        + "@pytest.mark.skip(reason='later')\n"
        + "def test_nothing() -> None:\n    assert True\n",
        encoding="utf-8",
    )

    result = _measure("--root", str(project), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    # The comment in the test file is outside the measured source.
    assert snapshot["suppressions"] == {
        "conditional_skips": 0,
        "lint_suppressions": 1,
        "no_cover_pragmas": 1,
        "skipped_tests": 1,
        "type_ignores": 1,
        "unreadable_files": 0,
        "modules": {
            "mini.core": {"lint_suppressions": 1, "no_cover_pragmas": 1, "type_ignores": 1}
        },
        "test_files": {"tests/test_core.py": {"skipped_tests": 1}},
    }
    # No budget is declared for them, so none is reported.
    assert snapshot["review"]["actuals"] == {"component_cycles": 0}


def test_measured_tree_is_located_never_imported_and_cannot_shadow_the_kit(
    tmp_path: Path,
) -> None:
    pytest.importorskip("grimp")
    project = tmp_path / "project"
    boom = "raise SystemExit('the measured tree was imported')\n"
    files = {
        # flat layout: the whole tree is the source base
        "docs/architecture.toml": ARCHITECTURE.replace('src_layout = "src"', 'src_layout = ""'),
        "mini/__init__.py": boom,
        "mini/core.py": SOURCES["src/mini/core.py"],
        "mini/api.py": SOURCES["src/mini/api.py"],
        # names the kit itself imports, present in the measured tree
        "tests/__init__.py": boom,
        "tests/guardrail/__init__.py": boom,
        "scripts/__init__.py": boom,
        "scripts/quality.py": boom,
        "grimp.py": boom,
        "networkx.py": boom,
    }
    for rel, content in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    result = _measure("--root", str(project), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    assert snapshot["size"]["total_modules"] == 3
    assert [(e["source"], e["target"]) for e in snapshot["graph"]["edges"]] == [("Api", "Core")]


def test_tree_without_the_source_root_is_a_failure_not_an_empty_measurement(
    tmp_path: Path,
) -> None:
    project = _write_project(tmp_path / "project")
    (project / "src").rename(project / "lib")  # the layout the config names is gone

    result = _measure("--root", str(project), cwd=tmp_path)

    assert result.returncode == 2
    assert "source root src/mini/ is not in the measured tree" in result.stderr


def test_package_missing_from_the_tree_never_resolves_to_an_installed_copy(
    tmp_path: Path,
) -> None:
    pytest.importorskip("grimp")
    # `json` is importable in every analyzer environment and absent from this
    # tree: the graph builder must refuse, not describe the standard library.
    project = tmp_path / "project"
    (project / "docs").mkdir(parents=True)
    (project / "docs" / "architecture.toml").write_text(
        ARCHITECTURE.replace("mini", "json"), encoding="utf-8"
    )
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        + "from tests.guardrail import _common; _common.build_import_graph()"
    )

    result = subprocess.run(
        [sys.executable, "-c", code, str(SCRIPTS.parent)],
        cwd=tmp_path,
        env={**os.environ, "GUARDRAIL_ROOT": str(project)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "root package 'json' is not in the measured tree" in result.stderr


def test_config_option_supplies_a_missing_architecture(tmp_path: Path) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project", architecture=False)
    config = tmp_path / "architecture.toml"
    config.write_text(ARCHITECTURE, encoding="utf-8")
    out = tmp_path / "snapshot.json"

    result = _measure(
        "--root", str(project), "--config", str(config), "--out", str(out), cwd=tmp_path
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["size"]["total_modules"] == 3


def test_a_borrowed_config_s_module_declaration_does_not_rewrite_the_tree_s_count(
    tmp_path: Path,
) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project", architecture=False)
    (project / "src/mini/_rows.py").write_text("class _Rows:\n    pass\n", encoding="utf-8")
    (project / "src/mini/core.py").write_text(
        "from mini._rows import _Rows\n\n\ndef double(x: int) -> int:\n    return 2 " + "* x\n",
        encoding="utf-8",
    )
    plain, declaring = tmp_path / "plain.toml", tmp_path / "declaring.toml"
    plain.write_text(ARCHITECTURE, encoding="utf-8")
    declaring.write_text(
        ARCHITECTURE + '\n[seams.modules]\nrows = ["mini.core", "mini._rows"]\n', encoding="utf-8"
    )

    def seams(config: Path) -> dict:
        out = tmp_path / f"{config.stem}.json"
        result = _measure(
            "--root", str(project), "--config", str(config), "--out", str(out), cwd=tmp_path
        )
        assert result.returncode == 0, result.stderr
        return json.loads(out.read_text(encoding="utf-8"))["seams"]

    # The config comes from another revision: what it exempts was
    # decided about that one.
    assert seams(plain)["cross_module_private_refs"] == 1
    assert seams(declaring)["cross_module_private_refs"] == 1
    assert seams(declaring)["internal_private_refs"] == 0


def test_a_cycle_lists_its_imports_and_a_reach_names_the_module_reached_into(
    tmp_path: Path,
) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project")
    (project / "src/mini/core.py").write_text(
        "def double(x: int) -> int:\n    from mini.api import handle\n\n"
        + "    return handle(x)\n\n\ndef _twice(x: int) -> int:\n    return 2 * x\n",
        encoding="utf-8",
    )
    (project / "src/mini/api.py").write_text(
        "from mini.core import _twice, double\n\n\ndef handle(x: int) -> int:\n"
        + "    return double(_twice(x))\n",
        encoding="utf-8",
    )
    (project / "tests/test_core.py").write_text(
        "from mini.core import _twice\n\n\ndef test_twice() -> None:\n"
        + "    assert _twice(1) == 2\n    assert _twice(2) == 4\n",
        encoding="utf-8",
    )
    out = tmp_path / "metrics.json"

    result = _measure("--root", str(project), "--out", str(out), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    snapshot = json.loads(out.read_text(encoding="utf-8"))
    graph, seams = snapshot["graph"], snapshot["seams"]
    assert graph["module_cycles"] == [["mini.api", "mini.core"]]
    assert graph["module_cycle_imports"] == [["mini.api -> mini.core", "mini.core -> mini.api"]]
    # Every reach, uncapped, under the module it reaches into (an import counts once).
    assert seams["cross_module_private_reaches"] == [
        {"from": "mini.api", "into": "mini.core", "name": "mini.core._twice", "count": 1}
    ]
    assert seams["cross_module_private_refs"] == 1
    assert seams["tests_private_reaches"] == [
        {"from": "tests/test_core.py", "into": "mini.core", "name": "mini.core._twice", "count": 1}
    ]
    assert seams["tests_private_imports"] == 1


def test_measures_a_revision_not_the_working_tree(tmp_path: Path) -> None:
    pytest.importorskip("grimp")
    project = _write_project(tmp_path / "project")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=project, capture_output=True, check=True)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "-m", "one")
    (project / "src" / "mini" / "extra.py").write_text("X = 1\n", encoding="utf-8")

    result = _measure("--rev", "HEAD", cwd=project)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["size"]["total_modules"] == 3  # extra.py is uncommitted


def test_unmeasurable_tree_fails_with_a_message_not_a_traceback(tmp_path: Path) -> None:
    project = _write_project(tmp_path / "project", architecture=False)

    result = _measure("--root", str(project), cwd=tmp_path)

    assert result.returncode == 2
    assert result.stderr.startswith("measure: cannot measure")
    assert "Traceback" not in result.stderr
