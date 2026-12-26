"""Suppressions: checks switched off in place, counted from the source text.

A ``# type: ignore``, a ``# noqa``, a ``# pragma: no cover`` and a skipped
test are each a small accepted debt with no review date. One of them is
usually right (a gap in a third-party stub, a branch no test can reach); the
count is what nothing else watches. It is read from comments and decorators
only, so no linter, type checker or test run is involved and the snapshot stays
a pure function of the tree.

What counts as what:

* ``type_ignores``: ``# type: ignore`` and ``# pyright: ignore`` (with or
  without codes), and a rule switched off for a whole file
  (``# pyright: reportX=false``, ``# mypy: ignore-errors``). Python only.
* ``lint_suppressions``: ``# noqa`` (also ``# ruff: noqa``, ``# flake8: noqa``),
  ``# pylint: disable`` and ``# nosec``. In C++: ``NOLINT``, ``NOLINTNEXTLINE``
  and ``NOLINTBEGIN``. ``# fmt: off`` is layout, not a check, and is not counted.
  One Python comment counts once a kind, however many tools it names.
* ``no_cover_pragmas``: ``# pragma: no cover`` and ``# pragma: no branch``. In
  C++: the ``LCOV_EXCL_`` and ``GCOVR_EXCL_`` markers that open an exclusion.
* ``skipped_tests``: tests that never run or are expected to fail, whatever the
  machine: ``pytest.mark.skip`` and an ``xfail`` with no condition, on a test,
  on its class, in the ``pytestmark`` of its class or module, or in a
  ``pytest.param``; the ``unittest`` equivalents; a test whose body opens with
  ``pytest.skip`` or ``self.skipTest``. A test counts once however many of
  those switch it off, and nothing written inside it counts again. One
  ``pytest.param`` counts once too. In C++: a GoogleTest named ``DISABLED_``.
* ``conditional_skips``: a skip that depends on the run (``skipif``, an
  ``xfail`` with a condition, a ``pytest.skip`` or ``skipTest`` further down a
  test or under an ``if``, ``importorskip``, ``GTEST_SKIP``). Reported as
  context and never a budget: a test that needs a tool this machine lacks is
  not the same debt.

The comment counts cover the measured source, per module: every file under the
source root, generated and vendored ones included. Skips are counted in the
project's own tests. A marker inside a string literal is not a comment and is
not counted.

Known limits. Undercounts: a mark built by a call and kept under another name
(``slow = pytest.mark.skip(reason=...)``, then ``@slow``) counts once, as
conditional, where it is built; names are followed only through the module's
own ``import ... as``, ``from pytest import ...`` and a plain module-level
alias such as ``skip = pytest.mark.skip``. A ``pytestmark`` reaches the tests
of the class that assigns it, not those of a subclass written elsewhere.
``raise unittest.SkipTest`` is not read, and a skip in ``setUp`` counts once,
as conditional, not once a test. One overcount: a ``pytest.param`` kept in a
list outside its test still counts where that test is off, unless the whole
module is. A file whose markers cannot be read (not UTF-8, or not Python that
parses) is left out and counted in ``unreadable_files``.
"""

from __future__ import annotations

import ast
import io
import pathlib
import re
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from tests.guardrail._common import LANGUAGE, REPO_ROOT

# The repository-wide counts a [budgets] entry can ratchet.
KINDS = ("type_ignores", "lint_suppressions", "no_cover_pragmas", "skipped_tests")
# Counts this language has no equivalent of: absent from the snapshot and
# reported as unmeasured, never as zero.
UNSUPPORTED = ("type_ignores",) if LANGUAGE == "cpp" else ()

# A Python directive opens a comment, or a part of one after a further hash
# sign: one comment can hold a type suppression and then a lint suppression.
# A hash inside a word (a URL fragment) opens nothing.
_PART = re.compile(r"(?:^|\s)#")
_PYTHON = {
    "type_ignores": re.compile(
        r"(type:\s*ignore\b|pyright:\s*ignore\b"
        + r"|pyright:[\w=,\s]*\breport\w+\s*=\s*(false|none)\b"
        + r"|mypy:\s*(ignore-errors|disable-error-code)\b)"
    ),
    "lint_suppressions": re.compile(
        r"(noqa\b|(ruff|flake8):\s*noqa\b|pylint:\s*disable\b|nosec\b)", re.IGNORECASE
    ),
    "no_cover_pragmas": re.compile(r"pragma:?\s*no\s*(cover|branch)\b", re.IGNORECASE),
}
# Most files hold none: a word every marker contains, or the attribute every
# skip is reached through, decides whether a file is worth tokenizing or
# parsing at all.
_PYTHON_HINT = re.compile(r"ignore|pyright|disable|noqa|nosec|pragma", re.IGNORECASE)
_SKIP_HINT = re.compile(
    r"\.(skip|xfail|importorskip|expectedFailure)"
    + r"|^[ \t]*from[ \t]+(pytest|unittest)[ \t]+import",
    re.MULTILINE,
)
# clang-tidy and the coverage tools find their markers anywhere in a comment.
# The markers that close a block (NOLINTEND, ..._EXCL_STOP) open nothing.
_CPP = {
    "lint_suppressions": re.compile(r"\bNOLINT(?:NEXTLINE|BEGIN)?(?![A-Z])"),
    "no_cover_pragmas": re.compile(r"\b(?:LCOV|GCOVR?)_EXCL_(?!\w*STOP)\w+"),
}
# Comments and the literals a comment marker could hide in, in source order.
# A block comment or raw string that is never closed runs to the end of the
# file, as a compiler reads it: searching for its end from every opener again
# would take time quadratic in the file. A character literal is short, so the
# apostrophe in a digit separator (``1'000``) or in prose does not open one.
_CPP_TOKEN = re.compile(
    r"//[^\n]*"
    + r"|/\*.*?(?:\*/|\Z)"
    + r'|R"([^()\\\s]{0,16})\(.*?(?:\)\1"|\Z)'
    + r'|"(?:\\.|[^"\\\n])*"'
    + r"|'(?:\\.[^\n']{0,8}|[^'\\\n]{1,4})'",
    re.DOTALL,
)
_CPP_DISABLED = re.compile(
    r"\bTEST(?:_F|_P)?\s*\(\s*(?:DISABLED_\w+\s*,\s*\w+|\w+\s*,\s*DISABLED_\w+)\s*\)"
)
_CPP_RUNTIME_SKIP = re.compile(r"\bGTEST_SKIP\s*\(")


def _python_comments(text: str) -> list[str]:
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    return [token.string for token in tokens if token.type == tokenize.COMMENT]


def _cpp_comments(text: str) -> list[str]:
    found = (match.group() for match in _CPP_TOKEN.finditer(text))
    return [token for token in found if token.startswith(("//", "/*"))]


def comment_counts(text: str, language: str = "python") -> Counter[str]:
    """How many suppressions of each kind the comments of one source hold."""
    counts: Counter[str] = Counter()
    if language == "cpp":
        for comment in _cpp_comments(text):
            for kind, marker in _CPP.items():
                counts[kind] += len(marker.findall(comment))
        return counts
    for comment in _python_comments(text) if _PYTHON_HINT.search(text) else ():
        parts = [part.strip() for part in _PART.split(comment)]
        for kind, marker in _PYTHON.items():
            # Once a comment: the same line silenced for two linters is one decision.
            counts[kind] += any(marker.match(part) for part in parts)
    return counts


# --------------------------------------------------------------------------- #
# Skipped tests
# --------------------------------------------------------------------------- #
_ALWAYS = ("mark.skip", "unittest.skip", "unittest.expectedFailure")
_DEPENDS = ("mark.skipif", "unittest.skipIf", "unittest.skipUnless", "pytest.importorskip")
_XFAIL = ("mark.xfail",)
# Calls that end the test they are in. ``skipTest`` is the ``unittest`` method,
# whatever the test case is called there.
_OUTRIGHT = ("pytest.skip", "pytest.xfail", "skipTest")
_EVERY = (*_ALWAYS, *_DEPENDS, *_XFAIL, *_OUTRIGHT)
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
# The modules whose names a test file's imports are followed for.
_FROM = ("pytest", "unittest")


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed([*parts, node.id])) if isinstance(node, ast.Name) else ""


def _names(node: ast.expr, wanted: tuple[str, ...]) -> bool:
    name = _dotted(node.func if isinstance(node, ast.Call) else node)
    return any(name == want or name.endswith("." + want) for want in wanted)


def _spell_out_aliases(tree: ast.Module) -> set[int]:
    """Rewrite the module's own names for pytest and its skips to what they
    stand for, so every later check reads one spelling. Returns the alias
    definitions, which are not themselves a skip.

    Followed: ``import pytest as pt``, ``from pytest import mark, skip`` and a
    plain module-level ``skip = pytest.mark.skip``. Nothing more general.
    """

    def spell_out(aliases: dict[str, str]) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in aliases:
                node.id = aliases[node.id]

    imported: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported |= {a.asname: a.name for a in node.names if a.asname and a.name in _FROM}
        elif isinstance(node, ast.ImportFrom) and node.module in _FROM and not node.level:
            imported |= {a.asname or a.name: f"{node.module}.{a.name}" for a in node.names}
    spell_out(imported)
    assigned: dict[str, str] = {}
    definitions: set[int] = set()
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Attribute):
            continue
        target = node.targets[0]
        if (
            len(node.targets) == 1
            and isinstance(target, ast.Name)
            and target.id != "pytestmark"
            and _names(node.value, _EVERY)
        ):
            assigned[target.id] = _dotted(node.value)
            definitions.add(id(node.value))
    spell_out(assigned)
    return definitions


def _always(mark: ast.expr) -> bool:
    """Whether a mark switches its test off on every run."""
    if _names(mark, _ALWAYS):
        return True
    if not _names(mark, _XFAIL):
        return False
    if not isinstance(mark, ast.Call):
        return True
    return not mark.args and all(keyword.arg != "condition" for keyword in mark.keywords)


def _marks(value: ast.expr | None) -> list[ast.expr]:
    """The marks in a ``pytestmark`` or ``marks=`` value: one, or a list of them."""
    if value is None:
        return []
    return list(value.elts) if isinstance(value, ast.List | ast.Tuple) else [value]


def _outright(statement: ast.stmt) -> list[ast.expr]:
    """The statement, if it is a bare call that ends its test (``_OUTRIGHT``)."""
    call = statement.value if isinstance(statement, ast.Expr) else None
    return [call] if isinstance(call, ast.Call) and _names(call, _OUTRIGHT) else []


def _pytestmark(body: list[ast.stmt]) -> list[ast.expr]:
    """The unconditional marks in the ``pytestmark`` a module or a class assigns
    in its own body: they switch off every test under it."""
    off: list[ast.expr] = []
    for node in body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):  # pytestmark: list = [...]
            targets, value = [node.target], node.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            off += [mark for mark in _marks(value) if _always(mark)]
    return off


def _module_wide(tree: ast.Module) -> list[ast.expr]:
    """What switches off every test of the module: its ``pytestmark``, or
    ``pytest.skip(..., allow_module_level=True)`` as a statement of the module
    itself."""
    return _pytestmark(tree.body) + [call for node in tree.body for call in _outright(node)]


def _tests(body: list[ast.stmt], off: list[ast.expr]) -> Iterable[tuple[ast.stmt, list[ast.expr]]]:
    """Every test function under ``body``, with what switches it off on every run."""
    for node in body:
        if not isinstance(node, (ast.ClassDef, *_FUNCTION)):
            continue
        own = off + [mark for mark in node.decorator_list if _always(mark)]
        if isinstance(node, ast.ClassDef):
            yield from _tests(node.body, own + _pytestmark(node.body))
        elif node.name.startswith("test"):
            # A skip the body opens with: nothing can run before it. One further
            # down may sit behind an early return, so it depends on the run.
            first = node.body[1:2] if ast.get_docstring(node) is not None else node.body[:1]
            yield node, own + [call for statement in first for call in _outright(statement)]


def _params(tree: ast.Module) -> Iterable[tuple[ast.Call, list[ast.expr]]]:
    """Every ``pytest.param``, with what switches its case off on every run."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _names(node, ("pytest.param",)):
            marks = [m for k in node.keywords if k.arg == "marks" for m in _marks(k.value)]
            yield node, [mark for mark in marks if _always(mark)]


def _python_skips(text: str) -> Counter[str]:
    if not _SKIP_HINT.search(text):
        return Counter()
    tree = ast.parse(text)
    used = _spell_out_aliases(tree)
    whole = _module_wide(tree)
    skipped = 0
    for test, off in _tests(tree.body, whole):
        skipped += bool(off)
        # A test that never runs is one skip: nothing written in it is another.
        used |= {id(node) for node in (*off, *(ast.walk(test) if off else ()))}
    for param, off in _params(tree):
        # One case, however many marks switch it off.
        skipped += bool(off) and not whole and id(param) not in used
        used |= {id(mark) for mark in off}
    # Every other mention of a skip is one that depends on the run.
    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    depends = sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call | ast.Attribute)
        and id(node) not in called
        and id(node) not in used
        and _names(node, _EVERY)
    )
    return Counter(skipped_tests=skipped, conditional_skips=depends)


def skip_counts(text: str, language: str = "python") -> Counter[str]:
    """Tests one test file switches off outright, and skips that depend on the run."""
    if language != "cpp":
        return _python_skips(text)
    code = _CPP_TOKEN.sub(" ", text)
    return Counter(
        skipped_tests=len(_CPP_DISABLED.findall(code)),
        conditional_skips=len(_CPP_RUNTIME_SKIP.findall(code)),
    )


# --------------------------------------------------------------------------- #
# What reading one file's markers can raise: bytes that are not UTF-8, or text
# Python cannot tokenize or parse (test data may be broken on purpose).
_UNREADABLE = (SyntaxError, ValueError, tokenize.TokenError, RecursionError)


def suppression_metrics(
    modules: Mapping[str, list[pathlib.Path]], test_files: list[pathlib.Path]
) -> dict[str, Any]:
    """The snapshot's ``suppressions`` section.

    Totals for the repository, then only the modules and test files that hold
    any, each with only the kinds it holds. A file whose markers cannot be read
    is left out of the counts and counted in ``unreadable_files``: one odd file
    makes the figures partial, never the tree unmeasurable.
    """
    totals: Counter[str] = Counter()
    unreadable = 0
    per_module: dict[str, dict[str, int]] = {}
    per_test_file: dict[str, dict[str, int]] = {}

    def read(path: pathlib.Path, count: Callable[[str, str], Counter[str]]) -> Counter[str]:
        nonlocal unreadable
        try:
            return count(path.read_text(encoding="utf-8"), LANGUAGE)
        except _UNREADABLE:
            unreadable += 1
            return Counter()

    for module, paths in sorted(modules.items()):
        counts: Counter[str] = Counter()
        for path in paths:
            counts += read(path, comment_counts)
        totals += counts
        if +counts:
            per_module[module] = dict(sorted((+counts).items()))
    for path in sorted(test_files):
        counts = read(path, skip_counts)
        totals += counts
        if +counts:
            name = path.relative_to(REPO_ROOT).as_posix()
            per_test_file[name] = dict(sorted((+counts).items()))
    measured = [kind for kind in (*KINDS, "conditional_skips") if kind not in UNSUPPORTED]
    return {
        **{kind: totals[kind] for kind in sorted(measured)},
        "unreadable_files": unreadable,
        "modules": per_module,
        "test_files": per_test_file,
    }
