"""Cross-module private-symbol access scan (the ``seams`` metrics).

Two seam-hygiene rules, mechanized:

* src: module A reaching for module B's ``_private`` names — via direct import
  (``from b import _x``), module-attribute access (``b._x``), or attribute
  access on a value whose annotation names a class imported from B
  (``server._emit`` where ``server: LithosServer``, including
  ``TYPE_CHECKING``-only imports and string forward references);
* tests: the test suite importing ``_private`` names from the source package —
  such tests break on refactors that change no behaviour.

Both counts are optional ``[budgets]`` ratchets (``cross_module_private_refs``,
``tests_private_imports``). Python-only: cpp instances report a zeroed section
(underscore privacy is not a C++ convention). Dunders are never private here,
and same-module access never counts — the scan targets *cross-seam* reaches.

A module may span several files. ``[seams.modules]`` in architecture.toml names
the files that form one, and a private name shared among them is internal: it
is reported (``internal_private_refs``) and not counted. Anything outside the
declared module reaching in still counts, and so does every test: a test that
imports a private name breaks on a refactor that changes no behaviour, whichever
module it belongs to.
"""

from __future__ import annotations

import ast
import pathlib
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any

from scripts.quality import seam_module_of

from tests.guardrail._common import (
    CONFIG_IS_BORROWED,
    LANGUAGE,
    REPO_ROOT,
    load_architecture,
    module_paths,
)

DETAIL_CAP = 30


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _dotted(expr: ast.expr) -> str | None:
    """``a.b.c`` for a pure Name/Attribute chain, else None."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _dotted(expr.value)
        return f"{base}.{expr.attr}" if base is not None else None
    return None


def _import_base(node: ast.ImportFrom, module: str | None, is_package: bool) -> str | None:
    """Absolute dotted base a ``from … import`` refers to (None if unresolvable)."""
    if node.level == 0:
        return node.module
    if module is None:
        return None  # relative import outside the scanned package (test files)
    parts = module.split(".")
    if not is_package:
        parts = parts[:-1]
    drop = node.level - 1
    if drop:
        if drop >= len(parts):
            return None
        parts = parts[: len(parts) - drop]
    base = ".".join(parts)
    return f"{base}.{node.module}" if node.module else base


def _chain_module(value: ast.expr, aliases: dict[str, str], internal: set[str]) -> str | None:
    """Internal module named by an expression chain, after alias substitution."""
    chain = _dotted(value)
    if chain is None:
        return None
    parts = chain.split(".")
    mapped = aliases.get(parts[0])
    if mapped is None:
        return None
    dotted = ".".join([mapped, *parts[1:]])
    return dotted if dotted in internal else None


def _anno_heads(anno: ast.expr) -> list[str]:
    """Class-name heads an annotation may resolve a value to.

    Containers (``list[X]`` …) are deliberately not descended: a value
    annotated ``list[X]`` is a list, and attribute access on it never reaches
    ``X``. Optional/Union/``|``/Annotated wrappers are transparent.
    """
    if isinstance(anno, ast.Name):
        return [anno.id]
    if isinstance(anno, ast.Attribute):
        chain = _dotted(anno)
        return [chain] if chain else []
    if isinstance(anno, ast.Constant) and isinstance(anno.value, str):
        try:
            inner = ast.parse(anno.value, mode="eval").body
        except SyntaxError:
            return []
        return _anno_heads(inner)
    if isinstance(anno, ast.BinOp) and isinstance(anno.op, ast.BitOr):
        return _anno_heads(anno.left) + _anno_heads(anno.right)
    if isinstance(anno, ast.Subscript):
        head = anno.value
        head_name = head.id if isinstance(head, ast.Name) else ""
        elts = list(anno.slice.elts) if isinstance(anno.slice, ast.Tuple) else [anno.slice]
        if head_name in {"Optional", "Union"}:
            return [h for e in elts for h in _anno_heads(e)]
        if head_name == "Annotated" and elts:
            return _anno_heads(elts[0])
    return []


def _resolve_head(
    head: str,
    symbol_imports: dict[str, str],
    aliases: dict[str, str],
    internal: set[str],
) -> tuple[str, str] | None:
    """Annotation head -> (source module, class name), when internally imported."""
    if "." not in head:
        source = symbol_imports.get(head)
        return (source, head) if source else None
    prefix, _, cls = head.rpartition(".")
    parts = prefix.split(".")
    mapped = aliases.get(parts[0])
    if mapped is None:
        return None
    dotted = ".".join([mapped, *parts[1:]])
    return (dotted, cls) if dotted in internal else None


_Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _Names:
    """What the names visible in one scope stand for."""

    aliases: dict[str, str]  # name -> the internal module it names
    symbols: dict[str, str]  # public name -> the internal module it was imported from
    bindings: dict[str, tuple[str, str]]  # annotated name -> (module, class)


_Comprehension = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
# A node of one scope, with the names a comprehension or lambda around it rebinds.
_Marked = tuple[ast.AST, frozenset[str]]


def _rebound(node: ast.AST) -> set[str]:
    """Names *node* binds for what is inside it only: loop variables,
    lambda parameters."""
    if isinstance(node, _Comprehension):
        targets = [n for g in node.generators for n in ast.walk(g.target)]
        return {n.id for n in targets if isinstance(n, ast.Name)}
    if isinstance(node, ast.Lambda):
        return {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}
    return set()


def _read_outside(node: ast.AST) -> list[ast.AST]:
    """The parts of *node* Python evaluates before its own names exist.

    A comprehension's first iterable and a lambda's defaults belong to the
    enclosing scope: in ``[api.id for api in api._clients()]`` the last ``api``
    is still the outer one.
    """
    if isinstance(node, _Comprehension):
        return [node.generators[0].iter]
    if isinstance(node, ast.Lambda):
        return [d for d in (*node.args.defaults, *node.args.kw_defaults) if d is not None]
    return []


def _scope_nodes(roots: list[ast.AST]) -> list[_Marked]:
    """The nodes of one scope under *roots*: a nested function is
    listed, never entered."""
    found: list[_Marked] = []
    stack: list[_Marked] = [(root, frozenset()) for root in roots]
    outside: dict[int, frozenset[str]] = {}  # a part read with its enclosing names
    while stack:
        node, hidden = stack.pop()
        hidden = outside.get(id(node), hidden)
        found.append((node, hidden))
        if not isinstance(node, _Function):
            outside.update((id(part), hidden) for part in _read_outside(node))
            inside = hidden | _rebound(node)
            stack.extend((child, inside) for child in ast.iter_child_nodes(node))
    return found


def _head(expr: ast.expr) -> str | None:
    """The name an attribute chain starts from (``a`` in ``a.b.c``)."""
    while isinstance(expr, ast.Attribute):
        expr = expr.value
    return expr.id if isinstance(expr, ast.Name) else None


def _one(candidates: dict[str, set]) -> dict:
    """Names with exactly one meaning; a name bound two ways in a
    scope means neither."""
    return {name: min(found) for name, found in candidates.items() if len(found) == 1}


def _without(names: dict, hidden: set[str]) -> dict:
    return {name: value for name, value in names.items() if name not in hidden}


def _parameters(scope: ast.AST) -> list[ast.arg]:
    if not isinstance(scope, _Function):
        return []
    args = scope.args
    named = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    return [a for a in named if a is not None]


@dataclass
class _Scan:
    """One source file, read scope by scope: a name means what its own scope says.

    A parameter, a local variable or a local import hides the outer meaning of
    its name in the function's body, so two functions that each call a
    parameter ``client`` are not confused, whichever comes first. A function's
    signature (decorators, annotations, defaults) is read in the scope that
    defines it, and a comprehension's variable hides a name only inside the
    comprehension: its first iterable, like a lambda's defaults, is read
    outside it.
    """

    internal: set[str]
    module: str | None
    is_package: bool
    annotations: bool
    hits: Counter[str] = field(default_factory=Counter)

    def scope(self, node: ast.AST, outer: _Names) -> None:
        function = isinstance(node, _Function)
        # A signature is read where the function is defined: in ``def send(api:
        # api.Remote)`` the annotation's ``api`` is the outer one,
        # the body's the parameter.
        signature = [*node.decorator_list, node.args, node.returns] if function else []
        header = _scope_nodes([part for part in signature if part is not None])
        body = _scope_nodes(list(node.body) if function else list(ast.iter_child_nodes(node)))
        nodes = [found for found, _ in body]
        aliases, symbols, imported = self._imports(nodes)
        parameters = {a.arg for a in _parameters(node)}
        stored = {
            n.id
            for n, rebound in body
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in rebound
        }
        hidden = imported | stored | parameters
        names = _Names(
            {**_without(outer.aliases, hidden), **aliases},
            {**_without(outer.symbols, hidden), **symbols},
            _without(outer.bindings, hidden),
        )
        if self.annotations:
            names = replace(
                names, bindings={**names.bindings, **self._annotated(node, nodes, outer, names)}
            )
        self._attributes(header, outer)
        self._attributes(body, names)
        for child in nodes:
            if isinstance(child, _Function):
                self.scope(child, names)

    def _imports(self, nodes: list[ast.AST]) -> tuple[dict[str, str], dict[str, str], set[str]]:
        """This scope's module aliases and public symbols,
        and every name its imports bind.

        Import-level hits are counted here: a private name imported is a reach
        wherever the import statement sits.
        """
        aliases: dict[str, set[str]] = {}
        symbols: dict[str, set[str]] = {}
        bound: set[str] = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    # plain `import a.b` binds `a`; the chain resolver walks the rest
                    top = alias.name.split(".")[0]
                    bound.add(alias.asname or top)
                    if alias.name in self.internal:
                        target = alias.name if alias.asname else top
                        aliases.setdefault(alias.asname or top, set()).add(target)
            elif isinstance(node, ast.ImportFrom):
                bound.update(alias.asname or alias.name for alias in node.names)
                self._import_from(node, aliases, symbols)
        return _one(aliases), _one(symbols), bound

    def _import_from(
        self, node: ast.ImportFrom, aliases: dict[str, set[str]], symbols: dict[str, set[str]]
    ) -> None:
        base = _import_base(node, self.module, self.is_package)
        internal = self.internal
        if base is None or (base not in internal and base.rpartition(".")[0] not in internal):
            return
        for alias in node.names:
            full, name = f"{base}.{alias.name}", alias.asname or alias.name
            if full in internal:
                aliases.setdefault(name, set()).add(full)
                if _is_private(alias.name) and full != self.module:
                    self.hits[full] += 1
            elif base in internal:
                if not _is_private(alias.name):
                    symbols.setdefault(name, set()).add(base)
                elif base != self.module:
                    self.hits[full] += 1

    def _annotated(
        self, scope: ast.AST, nodes: list[ast.AST], outer: _Names, names: _Names
    ) -> dict[str, tuple[str, str]]:
        """Names this scope annotates with a class of one internal module.

        A parameter's annotation is read with the outer names, a variable's
        with this scope's.
        """
        pairs = [(a.arg, a.annotation, outer) for a in _parameters(scope) if a.annotation]
        pairs += [
            (n.target.id, n.annotation, names)
            for n in nodes
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        ]
        found: dict[str, set[tuple[str, str]]] = {}
        for name, annotation, seen in pairs:
            resolved = {
                r
                for head in _anno_heads(annotation)
                if (r := _resolve_head(head, seen.symbols, seen.aliases, self.internal))
            }
            if len({module for module, _ in resolved}) == 1:
                found.setdefault(name, set()).add(min(resolved))
        return _one(found)

    def _attributes(self, marked: list[_Marked], names: _Names) -> None:
        """Attribute-level hits: a module's private attribute,
        then an annotated instance's."""
        for node, rebound in marked:
            if not (isinstance(node, ast.Attribute) and _is_private(node.attr)):
                continue
            if _head(node.value) in rebound:
                continue  # a loop variable or a lambda's parameter, not the outer name
            target_module = _chain_module(node.value, names.aliases, self.internal)
            if target_module is not None:
                if target_module != self.module:
                    self.hits[f"{target_module}.{node.attr}"] += 1
            elif isinstance(node.value, ast.Name) and node.value.id in names.bindings:
                source, cls = names.bindings[node.value.id]
                if source != self.module:
                    self.hits[f"{source}.{cls}.{node.attr}"] += 1


def scan_tree(
    tree: ast.Module,
    internal: set[str],
    module: str | None = None,
    is_package: bool = False,
    annotations: bool = True,
) -> Counter[str]:
    """Private cross-module reach targets in one parsed source, with counts.

    ``internal`` is the full set of first-party module names; ``module`` the
    dotted name of the scanned source (None for test files — disables
    same-module exemption and relative-import resolution, both meaningless
    there). ``annotations=False`` turns off the annotated-instance level.
    """
    scan = _Scan(internal, module, is_package, annotations)
    scan.scope(tree, _Names({}, {}, {}))
    return scan.hits


def _details(pairs: Counter[tuple[str, str]]) -> list[str]:
    entries = [
        (count, f"{importer} -> {target}" + (f" (x{count})" if count > 1 else ""))
        for (importer, target), count in pairs.items()
    ]
    return [text for _, text in sorted(entries, key=lambda e: (-e[0], e[1]))][:DETAIL_CAP]


def _reaches(pairs: Counter[tuple[str, str]], internal: set[str]) -> list[dict[str, Any]]:
    """Every reach in full, by the module reached into.

    The detail lists are capped and worded for a reader. This one is for
    whoever groups reaches into decisions: all the tests that import one
    module's private names are one question about that module's interface.
    """
    rows = [
        {"from": importer, "into": _owner(target, internal), "name": target, "count": n}
        for (importer, target), n in pairs.items()
    ]
    return sorted(rows, key=lambda row: (row["into"], row["from"], row["name"]))


def _test_files() -> list[pathlib.Path]:
    """Test sources scanned for private src imports.

    ``tests/guardrail/`` is excluded: the kit's own tooling legitimately
    imports its private ``tests.guardrail._*`` siblings.
    """
    tests_root = REPO_ROOT / "tests"
    return sorted(
        p for p in tests_root.rglob("*.py") if "guardrail" not in p.relative_to(tests_root).parts
    )


def _owner(target: str, internal: set[str]) -> str:
    """The module a private target lives in: its longest dotted prefix that is one."""
    parts = target.split(".")
    for end in range(len(parts), 0, -1):
        if ".".join(parts[:end]) in internal:
            return ".".join(parts[:end])
    return target


def split_by_declared_module(
    pairs: Counter[tuple[str, str]], internal: set[str], declared: dict
) -> tuple[Counter[tuple[str, str]], Counter[tuple[str, str]]]:
    """(reaches across a seam, private names shared inside one declared module).

    A pair is ``(importing module, private target)``. It is internal when both
    ends are files of the same ``[seams.modules]`` entry; the second counter's
    importer is prefixed with that entry's name.
    """
    crossing: Counter[tuple[str, str]] = Counter()
    shared: Counter[tuple[str, str]] = Counter()
    for (importer, target), count in pairs.items():
        name = seam_module_of(importer, declared)
        if name is not None and name == seam_module_of(_owner(target, internal), declared):
            shared[(f"{name}: {importer}", target)] += count
        else:
            crossing[(importer, target)] += count
    return crossing, shared


def declaration_errors(internal: set[str], declared: dict) -> list[str]:
    """A ``[seams.modules]`` entry that names no source file is a typo,
    not an exemption."""
    if not isinstance(declared, dict):
        return []
    return [
        f"[seams.modules] {name}: {prefix} matches no source file"
        for name, prefixes in sorted(declared.items())
        for prefix in (prefixes if isinstance(prefixes, list) else [])
        if isinstance(prefix, str)
        and not any(m == prefix or m.startswith(prefix + ".") for m in internal)
    ]


def seams_metrics() -> dict[str, Any]:
    zeroed = {
        "cross_module_private_refs": 0,
        "cross_module_private_detail": [],
        "cross_module_private_reaches": [],
        "internal_private_refs": 0,
        "internal_private_detail": [],
        "module_errors": [],
        "tests_private_imports": 0,
        "tests_private_detail": [],
        "tests_private_reaches": [],
    }
    if LANGUAGE != "python":
        return zeroed

    internal = set(module_paths())
    # A borrowed config's declaration was made about another revision: applied
    # here it would rewrite this commit's count after the fact.
    seams = {} if CONFIG_IS_BORROWED else load_architecture().get("seams", {})
    declared = seams.get("modules", {}) if isinstance(seams, dict) else {}
    src_pairs: Counter[tuple[str, str]] = Counter()
    for module, paths in sorted(module_paths().items()):
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            counts = scan_tree(tree, internal, module=module, is_package=path.name == "__init__.py")
            for target, n in counts.items():
                src_pairs[(module, target)] += n

    test_pairs: Counter[tuple[str, str]] = Counter()
    for path in _test_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        counts = scan_tree(tree, internal, annotations=False)
        label = path.relative_to(REPO_ROOT).as_posix()
        for target, n in counts.items():
            test_pairs[(label, target)] += n

    src_pairs, shared = split_by_declared_module(src_pairs, internal, declared)
    return {
        "cross_module_private_refs": sum(src_pairs.values()),
        "cross_module_private_detail": _details(src_pairs),
        "cross_module_private_reaches": _reaches(src_pairs, internal),
        "internal_private_refs": sum(shared.values()),
        "internal_private_detail": _details(shared),
        "module_errors": declaration_errors(internal, declared),
        "tests_private_imports": sum(test_pairs.values()),
        "tests_private_detail": _details(test_pairs),
        "tests_private_reaches": _reaches(test_pairs, internal),
    }
