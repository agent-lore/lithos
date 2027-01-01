"""Deterministic architecture metrics computed statically from the code.

:func:`compute_metrics` returns one plain dict with every metric; the
renderers in :mod:`tests.guardrail._metrics_render` turn that single dict into
the snapshot's JSON (machine) and Markdown (human) forms, so the two can never
disagree. Neither is committed: see ``scripts/measure.py``.

Determinism contract (what makes the CI drift gate meaningful):

* everything derives from the working tree only — no timestamps or commit shas;
  analyzer/tool versions
  identify the measurement rules;
* every list is explicitly sorted before it reaches the dict;
* ratios are rounded to two decimals.

Budgets and policy classifications live in ``docs/architecture.toml``;
``test_metrics_budgets.py`` enforces invariants and the PR report
flags review thresholds.
"""

from __future__ import annotations

import ast
import math
import pathlib
from typing import Any

import networkx as nx
from scripts.quality import BUDGET_ACTUALS, budget_actual, policy_config

from tests.guardrail import _diagram_toolkit as dt
from tests.guardrail import _measurement, _private_access, _shape, _suppressions
from tests.guardrail._common import (
    CPP_SUFFIXES,
    LANGUAGE,
    REPO_ROOT,
    ROOT_PACKAGE,
    SRC_ROOT,
    build_import_graph,
    component_of,
    load_architecture,
    module_files,
    module_name_of,
    module_paths,
)

COMPLEXITY_THRESHOLD = 10
FUNCTION_LENGTH_THRESHOLD = 75
GOD_MODULE_LINES = 800

# Every addition so far has been purely additive (readers treat missing keys
# as gaps), so the version stays 1; bump it only on a structural break that
# old readers would misparse.
_SCHEMA_VERSION = 1


def _lower_median(values: list[int]) -> int:
    """Lower median (no interpolation, stays an int); 0 when empty."""
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def _nearest_rank_p90(values: list[int]) -> int:
    """Nearest-rank 90th percentile (the ceil(0.9*n)-th smallest); 0 when empty.

    Nearest-rank keeps the result an actual observed int — deterministic and
    budgetable ([budgets] values are integers).
    """
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[math.ceil(0.9 * len(ordered)) - 1]


# --------------------------------------------------------------------------- #
# Import-graph metrics (grimp + networkx)
# --------------------------------------------------------------------------- #
def _module_edges() -> list[tuple[str, str]]:
    graph = build_import_graph()
    return sorted(
        (module, imported)
        for module in graph.modules
        for imported in graph.find_modules_directly_imported_by(module)
    )


def _tier_rank(tiers: dict[str, list[str]]) -> dict[str, int]:
    """Component -> tier index, in declared (top-to-bottom) toml order."""
    return {comp: rank for rank, members in enumerate(tiers.values()) for comp in members}


def _graph_metrics(components: dict[str, list[str]], tiers: dict[str, list[str]]) -> dict[str, Any]:
    module_edges = _module_edges()
    # crossing keeps one entry PER module-level edge; comp_edges dedupes to
    # component pairs. Reporting both catches a PR that deepens an existing
    # component dependency without adding a new one.
    crossing = [
        (src, dst)
        for m, i in module_edges
        if (src := component_of(m, components)) is not None
        and (dst := component_of(i, components)) is not None
        and src != dst
    ]
    comp_edges = sorted(set(crossing))

    comp_graph = nx.DiGraph(comp_edges)
    comp_graph.add_nodes_from(components)
    component_cycles = sorted(
        sorted(scc) for scc in nx.strongly_connected_components(comp_graph) if len(scc) > 1
    )

    mod_graph = nx.DiGraph(module_edges)
    module_cycles = sorted(
        sorted(scc) for scc in nx.strongly_connected_components(mod_graph) if len(scc) > 1
    )

    rank = _tier_rank(tiers)
    tier_skipping = sorted(
        (src, dst)
        for src, dst in comp_edges
        if src in rank and dst in rank and rank[dst] - rank[src] >= 2
    )

    condensed = nx.condensation(comp_graph)
    longest_chain = int(nx.dag_longest_path_length(condensed))

    per_component: dict[str, dict[str, Any]] = {}
    for comp in sorted(components):
        fan_out = sum(1 for src, _ in comp_edges if src == comp)
        fan_in = sum(1 for _, dst in comp_edges if dst == comp)
        instability = round(fan_out / (fan_in + fan_out), 2) if fan_in + fan_out else 0.0
        per_component[comp] = {
            "fan_in": fan_in,
            "fan_out": fan_out,
            "instability": instability,
        }

    return {
        "component_cycles": component_cycles,
        "edges": [
            {
                "source": src,
                "target": dst,
                "imports": [
                    f"{m} -> {i}"
                    for m, i in module_edges
                    if component_of(m, components) == src and component_of(i, components) == dst
                ],
            }
            for src, dst in comp_edges
        ],
        "components": per_component,
        "cross_component_edges": len(comp_edges),
        "cross_component_module_edges": len(crossing),
        "longest_component_chain": longest_chain,
        "module_cycle_count": len(module_cycles),
        # The imports inside each cycle, in the order of ``module_cycles``:
        # breaking one of them is how the cycle is broken.
        "module_cycle_imports": [
            sorted({f"{m} -> {i}" for m, i in module_edges if m in scc and i in scc})
            for scc in module_cycles
        ],
        "module_cycles": module_cycles,
        "tier_skipping_edges": len(tier_skipping),
        "tier_skipping": [f"{src} -> {dst}" for src, dst in tier_skipping],
    }


# --------------------------------------------------------------------------- #
# Size / shape metrics (text + ast)
# --------------------------------------------------------------------------- #
def _physical_lines(text: str) -> int:
    return len(text.splitlines())


# For C++ this misses /* */ block-comment bodies — an accepted approximation;
# the physical line count is the exact one.
_COMMENT_PREFIX = "//" if LANGUAGE == "cpp" else "#"


def _sloc(text: str) -> int:
    """Non-blank lines that are not pure line comments (docstrings count)."""
    return sum(
        1
        for line in text.splitlines()
        if (stripped := line.strip()) and not stripped.startswith(_COMMENT_PREFIX)
    )


def _size_metrics(components: dict[str, list[str]]) -> dict[str, Any]:
    per_component: dict[str, dict[str, Any]] = {
        comp: {
            "classes": 0,
            "functions": 0,
            "largest_module": "",
            "largest_module_lines": 0,
            "lines": 0,
            "modules": 0,
            "public_symbols": 0,
            "sloc": 0,
        }
        for comp in sorted(components)
    }
    total_lines = total_sloc = total_modules = 0
    over_800: list[str] = []
    max_module, max_lines = "", 0
    per_module: dict[str, dict[str, int]] = {}

    for module, paths in sorted(module_paths().items()):
        texts = [p.read_text(encoding="utf-8") for p in paths]
        lines = sum(_physical_lines(t) for t in texts)
        sloc = sum(_sloc(t) for t in texts)
        per_module[module] = {"lines": lines, "sloc": sloc}
        total_lines += lines
        total_sloc += sloc
        total_modules += 1
        if lines > GOD_MODULE_LINES:
            over_800.append(module)
        if lines > max_lines or (lines == max_lines and module < max_module):
            max_module, max_lines = module, lines

        comp = component_of(module, components)
        if comp is None:
            continue
        stats = per_component[comp]
        stats["modules"] += 1
        stats["lines"] += lines
        stats["sloc"] += sloc
        # Declaration counts come from the Python AST; C++ modules report zeros
        # (the keys stay so metrics.json keeps one schema across languages).
        for path, text in zip(paths, texts, strict=True):
            if path.suffix != ".py":
                continue
            tree = ast.parse(text, filename=str(path))
            stats["classes"] += sum(isinstance(n, ast.ClassDef) for n in ast.walk(tree))
            stats["functions"] += sum(
                isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) for n in ast.walk(tree)
            )
            stats["public_symbols"] += sum(
                1
                for n in tree.body
                if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and not n.name.startswith("_")
            )
        if lines > stats["largest_module_lines"]:
            stats["largest_module"], stats["largest_module_lines"] = module, lines

    return {
        "components": per_component,
        "max_module": max_module,
        "max_module_lines": max_lines,
        "modules_over_800": sorted(over_800),
        "per_module": per_module,
        "total_lines": total_lines,
        "total_modules": total_modules,
        "total_sloc": total_sloc,
    }


# --------------------------------------------------------------------------- #
# Cyclomatic complexity (homegrown ast visitor; nested defs counted separately)
# --------------------------------------------------------------------------- #
def _iter_shallow(fn: ast.AST):
    """Child nodes of *fn*, not descending into nested function/class scopes."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _cyclomatic(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    score = 1
    for node in _iter_shallow(fn):
        if isinstance(
            node,
            ast.If
            | ast.For
            | ast.AsyncFor
            | ast.While
            | ast.ExceptHandler
            | ast.IfExp
            | ast.Assert,
        ):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.match_case):
            score += 1
        elif isinstance(node, ast.comprehension):
            score += 1 + len(node.ifs)
    return score


def _own_lines(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """How many lines of *fn* are in no function defined inside it.

    Each line counts once, in the innermost function that holds it, as each
    branch does for complexity: a closure factory is as long as its wiring,
    and each handler it defines is measured on its own. The decorators of a
    nested function are lines of the function around it.
    """
    lines = set(range(fn.lineno, (fn.end_lineno or fn.lineno) + 1))
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            lines.difference_update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        else:
            stack.extend(ast.iter_child_nodes(node))
    return len(lines)


def _function_complexities(tree: ast.Module, module: str) -> list[tuple[str, int, int]]:
    """(qualname, complexity, length) for every function/method in *module*.

    Length is the function's own lines (``_own_lines``): a function defined
    inside another is measured here too, under the outer one's name.
    """
    results: list[tuple[str, int, int]] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                qualname = f"{prefix}.{child.name}"
                results.append((qualname, _cyclomatic(child), _own_lines(child)))
                visit(child, qualname)
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}.{child.name}")
            else:
                visit(child, prefix)

    visit(tree, module)
    return results


def _cpp_definitions(paths: list[pathlib.Path]) -> list[tuple[pathlib.Path, Any]]:
    """Every C++ function definition in *paths*, with the file it is in, via lizard.

    lizard needs no compiler or build flags, keeping the cpp instance a pure
    text scan. Pin the lizard version: the snapshot embeds its counting rules.
    """
    # Only cpp instances need lizard installed (short import line so 88-width
    # reflow can't strand the ignore comment).
    import lizard  # pyright: ignore

    return [(path, fn) for path in paths for fn in lizard.analyze_file(str(path)).function_list]


Place = tuple[str, int]


def _cpp_function_complexities(
    module: str, paths: list[pathlib.Path]
) -> tuple[list[tuple[str, int, int]], list[Place]]:
    """(qualname, CCN, physical length) per C++ function definition, and where
    each one is written: the file (of the module's several) and its first line.

    lizard's counting rules differ from the Python AST visitor above, so
    compare complexity trends within a language, not across languages. Length
    is the physical span (``end_line - start_line + 1``): the Python measure
    also leaves out the functions defined inside one.
    """
    rows = sorted(
        (
            f"{module}.{fn.long_name}",
            int(fn.cyclomatic_complexity),
            int(fn.end_line - fn.start_line + 1),
            path.relative_to(REPO_ROOT).as_posix(),
            int(fn.start_line),
        )
        for path, fn in _cpp_definitions(paths)
    )
    return [row[:3] for row in rows], [row[3:] for row in rows]


def cpp_function_spans() -> dict[str, list[tuple[str, int, int]]]:
    """Per C++ source file (named from the repo root): each function's name as
    written, with its first and last line. What a line-by-line coverage report
    is cut into functions by (``scripts/coverage_evidence.py``)."""
    spans: dict[str, list[tuple[str, int, int]]] = {}
    for _module, paths in sorted(module_paths().items()):
        for path, fn in _cpp_definitions(paths):
            span = (str(fn.long_name), int(fn.start_line), int(fn.end_line))
            spans.setdefault(path.relative_to(REPO_ROOT).as_posix(), []).append(span)
    return spans


def _accumulate_complexity(stats: dict[str, Any], complexities: list[tuple[str, int, int]]) -> None:
    for qualname, score, _length in complexities:
        if score > COMPLEXITY_THRESHOLD:
            stats["functions_over_10"] += 1
        if score > stats["max_complexity"] or (
            score == stats["max_complexity"] and qualname < stats["max_function"]
        ):
            stats["max_complexity"], stats["max_function"] = score, qualname


def _merge_module_complexity(
    per_module: dict[str, dict[str, int]], module: str, complexities: list[tuple[str, int, int]]
) -> None:
    entry = per_module.setdefault(module, {"functions": 0, "max_complexity": 0})
    entry["functions"] += len(complexities)
    for _, score, _length in complexities:
        if score > entry["max_complexity"]:
            entry["max_complexity"] = score


def _record_functions(details, functions, module, paths, places=None):
    for index, (name, score, length) in enumerate(functions):
        identity = name
        occurrence = 1
        while identity in details:
            occurrence += 1
            identity = f"{name}#{occurrence}"
        details[identity] = {
            "complexity": score,
            "length": length,
            "module": module,
            "path": paths[0].relative_to(REPO_ROOT).as_posix(),
            "paths": [p.relative_to(REPO_ROOT).as_posix() for p in paths],
        }
        if places is not None:
            # A module of several files: which one the function is written in.
            details[identity]["file"], details[identity]["line"] = places[index]


def _complexity_metrics(components: dict[str, list[str]]) -> dict[str, Any]:
    per_component: dict[str, dict[str, Any]] = {
        comp: {"functions_over_10": 0, "max_complexity": 0, "max_function": ""}
        for comp in sorted(components)
    }
    per_module: dict[str, dict[str, int]] = {}
    all_functions: list[tuple[str, int, int]] = []
    details: dict[str, dict[str, Any]] = {}

    if LANGUAGE == "python":
        for path in sorted(SRC_ROOT.rglob("*.py")):
            module = module_name_of(path)
            comp = component_of(module, components)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            complexities = _function_complexities(tree, module)
            _record_functions(details, complexities, module, [path])
            all_functions.extend(complexities)
            _merge_module_complexity(per_module, module, complexities)
            if comp is not None:
                _accumulate_complexity(per_component[comp], complexities)
    else:
        for module, paths in sorted(module_paths().items()):
            comp = component_of(module, components)
            complexities, places = _cpp_function_complexities(module, paths)
            _record_functions(details, complexities, module, paths, places)
            all_functions.extend(complexities)
            _merge_module_complexity(per_module, module, complexities)
            if comp is not None:
                _accumulate_complexity(per_component[comp], complexities)

    top = sorted(all_functions, key=lambda item: (-item[1], item[0]))[:10]
    scores = [score for _, score, _ in all_functions]
    lengths = [length for _, _, length in all_functions]
    max_length = max(lengths, default=0)
    max_length_fn = min(
        (name for name, _, length in all_functions if length == max_length), default=""
    )
    return {
        "functions": details,
        "components": per_component,
        "function_lengths": {
            "max": max_length,
            "max_function": max_length_fn,
            "median": _lower_median(lengths),
            "over_75": sum(1 for length in lengths if length > FUNCTION_LENGTH_THRESHOLD),
            "p90": _nearest_rank_p90(lengths),
        },
        "functions_over_10": sum(1 for score in scores if score > COMPLEXITY_THRESHOLD),
        "max": max(scores, default=0),
        "median": _lower_median(scores),
        "p90": _nearest_rank_p90(scores),
        "per_module": per_module,
        "top_functions": [
            {"complexity": score, "length": length, "qualname": name} for name, score, length in top
        ],
        "total_functions": len(all_functions),
    }


# --------------------------------------------------------------------------- #
# Domain model / MCP tool surface / test ratio
# --------------------------------------------------------------------------- #
def _domain_metrics() -> dict[str, Any]:
    arch = load_architecture()
    domain = arch.get("domain", {})
    include = domain.get("include_modules") or [ROOT_PACKAGE]
    exclude = domain.get("exclude_modules", [])
    files = [
        f for f in dt._module_files(include) if not dt._excluded(dt.module_name_of(f), exclude)
    ]
    models = dt._discover_models(files)
    return {
        "associations": len(dt._associations(models)),
        "models": len(models),
        "relationships": [
            {"source": a.src, "target": a.dst, "cardinality": a.card, "field": a.label}
            for a in dt._associations(models)
        ],
        "details": {
            f"{model.module}.{model.name}": {
                "fields": {
                    name: ast.unparse(annotation) for name, annotation in dt._fields(model.node)
                }
            }
            for model in models
        },
        "models_without_docstrings": sum(1 for m in models if ast.get_docstring(m.node) is None),
    }


def _tool_files() -> list[pathlib.Path]:
    """Source files scanned for @…tool()-decorated MCP handlers.

    Driven by ``[tool_catalog].include_modules`` so the kit ports to another
    project (or one with no MCP surface -> empty list) without code changes.
    """
    modules = load_architecture().get("tool_catalog", {}).get("include_modules", [])
    return module_files(modules)


def _is_tool_decorator(dec: ast.expr) -> bool:
    func = dec.func if isinstance(dec, ast.Call) else dec
    return ast.unparse(func).endswith(".tool")


def _mcp_metrics() -> dict[str, Any]:
    tools = 0
    without_docstrings = 0
    for path in _tool_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                _is_tool_decorator(dec) for dec in node.decorator_list
            ):
                tools += 1
                if ast.get_docstring(node) is None:
                    without_docstrings += 1
    return {"tools": tools, "tools_without_docstrings": without_docstrings}


# The kit's own script tests, installed next to a project's tests: tooling,
# not the project's test suite (mirrored in _measurement's scope record).
_KIT_TEST_FILES = {
    "test_coverage_evidence.py",
    "test_measure.py",
    "test_metrics_diff.py",
    "test_metrics_history.py",
    "test_quality.py",
}


def _test_files() -> list[pathlib.Path]:
    """The project's own test files, in the project language (a C++ project's
    Python guardrail files under tests/ are tooling, not its test suite)."""
    tests_root = REPO_ROOT / "tests"
    suffixes = CPP_SUFFIXES if LANGUAGE == "cpp" else (".py",)
    return [
        p
        for p in sorted(tests_root.rglob("*"))
        if p.is_file()
        and p.suffix in suffixes
        and not p.relative_to(tests_root).as_posix().startswith("guardrail/")
        and p.relative_to(tests_root).as_posix() not in _KIT_TEST_FILES
    ]


def _test_metrics(src_lines: int) -> dict[str, Any]:
    test_lines = sum(_physical_lines(p.read_text(encoding="utf-8")) for p in _test_files())
    return {
        "ratio": round(test_lines / src_lines, 2) if src_lines else 0.0,
        "src_lines": src_lines,
        "test_lines": test_lines,
    }


# --------------------------------------------------------------------------- #
# Shape: what the size thresholds cannot see (context only, see _shape)
# --------------------------------------------------------------------------- #
def _attach_shape(
    functions: dict[str, dict[str, Any]], modules: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Add each function's and module's shape to its row; return the totals."""
    if LANGUAGE == "python":
        sources = {
            module: (
                ast.parse(paths[0].read_text(encoding="utf-8"), filename=str(paths[0])),
                paths[0].name == "__init__.py",
            )
            for module, paths in module_paths().items()
        }
        shapes = _shape.function_shapes(sources)
        for identity, stats in functions.items():
            # A second definition of a name is recorded as ``name#2``.
            name, _, occurrence = identity.partition("#")
            rows = shapes.get(name, [])
            index = int(occurrence or 1) - 1
            if index < len(rows):
                stats.update(rows[index])
    imported_by = _shape.importers(_module_edges())
    for module, stats in modules.items():
        by = imported_by.get(module, [])
        stats["importers"] = len(by)
        if len(by) == 1:
            stats["importer"] = by[0]
    return _shape.summary(functions, modules)


# --------------------------------------------------------------------------- #
def compute_metrics() -> dict[str, Any]:
    arch = load_architecture()
    components: dict[str, list[str]] = arch["components"]
    tiers: dict[str, list[str]] = arch.get("tiers", {})

    size = _size_metrics(components)
    complexity = _complexity_metrics(components)
    # Merge the two per-module views into one trendable top-level map; size's
    # iteration defines the module set, so len(modules) == size.total_modules.
    size_per_module = size.pop("per_module")
    complexity_per_module = complexity.pop("per_module")
    modules = {
        module: {
            "component": component_of(module, components),
            "path": module_paths()[module][0].relative_to(REPO_ROOT).as_posix(),
            "functions": complexity_per_module.get(module, {}).get("functions", 0),
            "lines": stats["lines"],
            "max_complexity": complexity_per_module.get(module, {}).get("max_complexity", 0),
            "sloc": stats["sloc"],
        }
        for module, stats in size_per_module.items()
    }
    functions = complexity.pop("functions")
    shape = _attach_shape(functions, modules)
    provenance = _measurement.measurement()
    domain = _domain_metrics()
    result = {
        "measurement": provenance,
        "quality": _measurement.quality_evidence(provenance),
        "review": policy_config(arch),
        "components": {
            name: {
                "prefixes": prefixes,
                "tier": next((tier for tier, members in tiers.items() if name in members), ""),
            }
            for name, prefixes in components.items()
        },
        "functions": functions,
        "complexity": complexity,
        "domain_models": domain.pop("details"),
        "domain": domain,
        "graph": _graph_metrics(components, tiers),
        "mcp": _mcp_metrics(),
        "modules": modules,
        "schema": _SCHEMA_VERSION,
        "seams": _private_access.seams_metrics(),
        "shape": shape,
        "size": size,
        "suppressions": _suppressions.suppression_metrics(module_paths(), _test_files()),
        "tests": _test_metrics(size["total_lines"]),
    }
    # A count this language cannot measure has no actual: the report says
    # unmeasured, never zero.
    unmeasured = set(_suppressions.UNSUPPORTED)
    if LANGUAGE == "cpp":
        unmeasured |= {"cross_module_private_refs", "tests_private_imports"}
    result["review"]["actuals"] = {
        key: budget_actual(result, key)
        for key in arch.get("budgets", {})
        if key in BUDGET_ACTUALS and key not in unmeasured
    }
    return result
