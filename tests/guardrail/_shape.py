"""Shape signals: what the size thresholds cannot see (the ``shape`` metrics).

Every review threshold says "too big". The cheapest way under one is to
scatter the code: a helper with one caller, a function that only forwards its
arguments, a module one other module imports. This scan records those, so the
pull-request report can show what a change added. They are context for a
reviewer and never findings: no threshold, no ``[budgets]`` key, nothing here
blocks. A helper with one caller is fine when it has a name and a reason of its
own; the count is a prompt to imagine deleting it.

Static and deliberately incomplete. A caller is a place the AST shows naming a
first-party function: a bare name, an imported name, a module attribute,
``self.method`` or ``Class.method``. A name is read in its own scope: an import
inside a function binds it there only, and a parameter or a local assignment
hides whatever the module calls by that name, a comprehension's variable only
inside the comprehension (its first iterable is read outside it), and a default
argument is read where the function is defined. A class body runs top to
bottom: a name it binds is read by the statements below it, the defaults and
decorators of its methods among them, and never inside a method. A name bound
two ways in one scope names nothing. Where callers cannot be seen, a function
is left unjudged, not guessed at: a public method (called through instances), a
decorated function (called by a framework) and a nested function (it has one
scope by construction) carry no ``callers`` count. Tests are not callers: a
function only tests call was extracted for the tests. Python-only; other
languages report no per-function shape.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from tests.guardrail._private_access import _dotted, _import_base, _is_private

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Comprehension = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
# How far a re-exported name is followed (``pkg.f`` -> ``pkg.mod.f`` -> ...).
_ALIAS_HOPS = 8


@dataclass(frozen=True)
class _Def:
    qualname: str
    node: _Function
    kind: str  # "function" (module level), "method" or "nested"


@dataclass
class _Class:
    methods: dict[str, str] = field(default_factory=dict)
    bases: list[str] = field(default_factory=list)  # as written, resolved later


@dataclass
class _Module:
    name: str
    tree: ast.Module
    # A name bound at module level -> the dotted thing it names.
    is_package: bool = False
    bindings: dict[str, str] = field(default_factory=dict)
    imported: set[str] = field(default_factory=set)  # the bindings that are imports
    used: set[str] = field(default_factory=set)  # the bindings some code names


def _shallow(node: ast.AST) -> Iterator[ast.AST]:
    """The nodes of one scope: *node*'s descendants, not entering a function,
    class or lambda."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        yield child
        if not isinstance(child, _Function | ast.ClassDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(child))


def _imports(node: ast.AST, module: str, is_package: bool) -> dict[str, str | None]:
    """Name -> the dotted thing it names, for each import statement in one scope.

    None where two imports give one name different targets (``if fast: from a
    import parse`` / ``else: from b import parse``): which one runs is not known.
    """
    targets: dict[str, set[str]] = {}
    for child in _shallow(node):
        if isinstance(child, ast.Import):
            for alias in child.names:
                top = alias.name.split(".")[0]
                bound = alias.name if alias.asname else top
                targets.setdefault(alias.asname or top, set()).add(bound)
        elif isinstance(child, ast.ImportFrom):
            base = _import_base(child, module, is_package)
            for alias in child.names if base else []:
                targets.setdefault(alias.asname or alias.name, set()).add(f"{base}.{alias.name}")
    return {name: min(found) if len(found) == 1 else None for name, found in targets.items()}


def _loop_variables(node: ast.AST) -> set[str]:
    """The names a comprehension's ``for`` clauses bind."""
    generators = node.generators if isinstance(node, _Comprehension) else []
    return {n.id for g in generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}


def _assigned(node: ast.AST) -> set[str]:
    """Names one scope binds by assignment: targets of ``=``, ``for``, ``with``,
    ``except``, ``:=``.

    A comprehension's variable is not one of them: it is bound inside the
    comprehension only. Nor is a name that is only annotated (``parse:
    Callable``), except in a function, where the annotation makes it a local.
    """
    nodes = list(_shallow(node))
    unbound = {id(n) for c in nodes if isinstance(c, ast.comprehension) for n in ast.walk(c.target)}
    if not isinstance(node, _Function):
        unbound |= {id(c.target) for c in nodes if isinstance(c, ast.AnnAssign) and not c.value}
    names: set[str] = set()
    elsewhere: set[str] = set()
    for child in nodes:
        if isinstance(child, ast.Name) and not isinstance(child.ctx, ast.Load):
            if id(child) not in unbound:
                names.add(child.id)
        elif isinstance(child, ast.ExceptHandler) and child.name:
            names.add(child.name)
        elif isinstance(child, ast.Global | ast.Nonlocal):
            elsewhere.update(child.names)
    return names - elsewhere


def _parameter_names(args: ast.arguments) -> set[str]:
    named = (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg)
    return {a.arg for a in named if a is not None}


def parameters(fn: _Function, method: bool = False) -> int:
    """How many parameters a caller can pass (``self``/``cls`` of a method excluded)."""
    args = fn.args
    named = [*args.posonlyargs, *args.args]
    if method and named and named[0].arg in {"self", "cls"}:
        named = named[1:]
    return len(named) + len(args.kwonlyargs) + bool(args.vararg) + bool(args.kwarg)


def _only_call(fn: _Function) -> ast.Call | None:
    """The call that is the whole of *fn*'s body (a docstring aside), if it is one."""
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # the docstring
    if len(body) != 1 or not isinstance(body[0], ast.Return | ast.Expr):
        return None
    value = body[0].value
    if isinstance(value, ast.Await):
        value = value.value
    return value if isinstance(value, ast.Call) else None


def forwards(fn: _Function) -> bool:
    """Whether *fn* is one call that passes on nothing but its own parameters.

    ``def save(self, row): return self._store.save(row)`` forwards;
    ``return self._store.save(row, retries=3)``, ``return len(self._rows)`` and
    ``return raw.decode().strip()`` add something of their own and do not.
    """
    call = _only_call(fn)
    # The thing called must be named outright: ``_git(repo).strip()`` works on a result.
    if call is None or _dotted(call.func) is None:
        return False
    own = _parameter_names(fn.args)
    passed = [a.value if isinstance(a, ast.Starred) else a for a in call.args]
    passed += [keyword.value for keyword in call.keywords]
    return all(isinstance(value, ast.Name) and value.id in own for value in passed)


@dataclass(frozen=True)
class _At:
    """Where the walk is: whose code, who is doing the naming,
    and what local names mean."""

    module: _Module
    prefix: str  # the qualified name definitions here are nested under
    scope: str  # the outermost function (or class, or module) doing the naming
    cls: str | None  # the class ``self`` belongs to
    local: Mapping[str, str | None]  # None: a parameter or a local variable
    # What the class body being read has bound so far. Only code written
    # directly in that body sees it: no function, lambda or comprehension inside.
    in_class: Mapping[str, str | None] = field(default_factory=dict)

    def hiding(self, names: Iterable[str]) -> _At:
        """Inside a lambda or a comprehension, which binds *names* and
        leaves any class body."""
        return replace(self, local={**self.local, **dict.fromkeys(names)}, in_class={})


class _Program:
    """Every first-party function, and where the source names each one."""

    def __init__(self, sources: Mapping[str, tuple[ast.Module, bool]]) -> None:
        self.modules = [
            _Module(name, tree, package) for name, (tree, package) in sorted(sources.items())
        ]
        self.by_name = {module.name: module for module in self.modules}
        self.defs: dict[str, list[_Def]] = {}
        self.classes: dict[str, _Class] = {}
        self.aliases: dict[str, str] = {}
        self.callers: dict[str, set[str]] = {}
        for module in self.modules:
            self._bind_imports(module)
            self._collect(module, module.tree, module.name, "function")
            self._drop_ambiguous(module)
        for module in self.modules:
            self._references(module.tree, _At(module, module.name, module.name, None, {}))
        for module in self.modules:
            self._count_reexports(module)

    # ── What is defined ───────────────────────────────────────────────────

    def _bind_imports(self, module: _Module) -> None:
        """Module-level imports bind module-wide; one inside a function is
        that function's."""
        for name, target in _imports(module.tree, module.name, module.is_package).items():
            if target is None:
                continue  # imported from two places: it names neither
            module.bindings[name] = target
            module.imported.add(name)
            self.aliases[f"{module.name}.{name}"] = target

    def _drop_ambiguous(self, module: _Module) -> None:
        """A module-level name that is also assigned could be either thing:
        it names nothing."""
        for name in _assigned(module.tree) & module.bindings.keys():
            del module.bindings[name]
            module.imported.discard(name)
            self.aliases.pop(f"{module.name}.{name}", None)

    def _collect(self, module: _Module, node: ast.AST, prefix: str, kind: str) -> None:
        """Record the functions and classes under *node*, named as the complexity
        scan names them."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _Function):
                qualname = f"{prefix}.{child.name}"
                self.defs.setdefault(qualname, []).append(_Def(qualname, child, kind))
                self._define(module, prefix, child.name, qualname)
                if prefix in self.classes:
                    self.classes[prefix].methods.setdefault(child.name, qualname)
                self._collect(module, child, qualname, "nested")
            elif isinstance(child, ast.ClassDef):
                qualname = f"{prefix}.{child.name}"
                bases = [chain for base in child.bases if (chain := _dotted(base))]
                self.classes[qualname] = _Class(bases=[f"{module.name}:{b}" for b in bases])
                self._define(module, prefix, child.name, qualname)
                self._collect(module, child, qualname, "method")
            else:
                self._collect(module, child, prefix, kind)

    def _define(self, module: _Module, prefix: str, name: str, qualname: str) -> None:
        """A function or class defined at module level binds its name there."""
        if prefix == module.name:
            module.bindings[name] = qualname
            module.imported.discard(name)

    # ── Where each is named ───────────────────────────────────────────────

    def _scope(self, module: _Module, node: ast.AST, qualname: str) -> dict[str, str | None]:
        """What each name bound under *node* names there; None for a
        parameter or a variable.

        *node* is a function, or holds one statement of a class body.
        """
        imports = _imports(node, module.name, module.is_package)
        nested = {
            d.name: f"{qualname}.{d.name}"
            for d in _shallow(node)
            if isinstance(d, _Function | ast.ClassDef)
        }
        parameters = _parameter_names(node.args) if isinstance(node, _Function) else set()
        hidden = parameters | _assigned(node) | (imports.keys() & nested.keys())
        return {**imports, **nested, **dict.fromkeys(hidden)}

    def _references(self, node: ast.AST, at: _At) -> None:
        for child in ast.iter_child_nodes(node):
            self._visit(child, at)

    def _visit(self, node: ast.AST, at: _At) -> None:
        """Record what *node* names, entering each scope it opens with
        that scope's names."""
        if isinstance(node, _Function):
            self._visit_function(node, at)
        elif isinstance(node, ast.ClassDef):
            self._visit_class(node, at)
        elif isinstance(node, ast.Lambda):
            self._visit(node.args, at)  # defaults are read where the lambda is written
            self._visit(node.body, at.hiding(_parameter_names(node.args)))
        elif isinstance(node, _Comprehension):
            self._visit_comprehension(node, at)
        elif not (isinstance(node, ast.Name | ast.Attribute) and self._named(node, at)):
            self._references(node, at)

    def _visit_comprehension(self, node: ast.AST, at: _At) -> None:
        """The first iterable is read outside the comprehension;
        everything else inside it."""
        inside = at.hiding(_loop_variables(node))
        generators = node.generators if isinstance(node, _Comprehension) else []
        for index, generator in enumerate(generators):
            self._visit(generator.iter, inside if index else at)
            for condition in generator.ifs:
                self._visit(condition, inside)
        for part in ast.iter_child_nodes(node):
            if not isinstance(part, ast.comprehension):
                self._visit(part, inside)

    def _visit_class(self, node: ast.ClassDef, at: _At) -> None:
        """A class body runs top to bottom: each statement reads what the
        ones above it bound.

        ``parse = str`` followed by ``def load(self, parse=parse)`` gives the
        default the class's ``parse``, not the module's function of that name.
        """
        qualname = f"{at.prefix}.{node.name}"
        header = replace(at, prefix=qualname, scope=qualname, cls=qualname)
        for part in ast.iter_child_nodes(node):
            if not isinstance(part, ast.stmt):  # decorators and bases: read outside the body
                self._visit(part, header)
        bound: dict[str, str | None] = {}
        for statement in node.body:
            self._visit(statement, replace(header, in_class=dict(bound)))
            alone = ast.Module(body=[statement], type_ignores=[])
            bound.update(self._scope(at.module, alone, qualname))

    def _visit_function(self, fn: _Function, at: _At) -> None:
        qualname = f"{at.prefix}.{fn.name}"
        outermost = at.scope in self.classes or at.scope == at.module.name
        # Decorators, defaults and annotations belong to the function, and are
        # read with the names of the scope it is defined in: ``parse=parse``.
        header = replace(at, prefix=qualname, scope=qualname if outermost else at.scope)
        for part in (*fn.decorator_list, fn.args, fn.returns):
            if part is not None:
                self._visit(part, header)
        inside = {**at.local, **self._scope(at.module, fn, qualname)}
        body = replace(header, local=inside, in_class={})
        for statement in fn.body:
            self._visit(statement, body)

    def _named(self, expr: ast.Name | ast.Attribute, at: _At) -> bool:
        """Record the function *expr* names, if it names one. A store names nothing."""
        chain = _dotted(expr)
        if chain is None or not isinstance(expr.ctx, ast.Load):
            return False
        parts = chain.split(".")
        for end in range(len(parts), 0, -1):  # ``helper.cache_clear`` names ``helper``
            target = self._lookup(parts[:end], at)
            if target is not None:
                if target != at.scope:  # recursion is not a caller
                    self.callers.setdefault(target, set()).add(at.scope)
                return True
        return False

    def _lookup(self, parts: list[str], at: _At) -> str | None:
        head, rest = parts[0], parts[1:]
        if head in {"self", "cls"} and at.cls is not None:
            return self._method(at.cls, rest[0]) if len(rest) == 1 else None
        # The nearest scope that binds the name decides; a local
        # variable ends the search.
        nearer = next((names for names in (at.in_class, at.local) if head in names), None)
        bound = at.module.bindings.get(head) if nearer is None else nearer[head]
        if bound is None:
            return None
        dotted = self._canonical(".".join([bound, *rest]))
        owner, _, attribute = dotted.rpartition(".")
        found = dotted if dotted in self.defs else self._method(owner, attribute)
        if found is not None and nearer is None:
            at.module.used.add(head)
        return found

    def _canonical(self, dotted: str) -> str:
        """Follow re-exports: the longest aliased prefix is replaced until none is."""
        for _ in range(_ALIAS_HOPS):
            if dotted in self.defs or dotted in self.classes:
                break
            parts = dotted.split(".")
            for end in range(len(parts), 0, -1):
                prefix = ".".join(parts[:end])
                if prefix in self.aliases:
                    dotted = ".".join([self.aliases[prefix], *parts[end:]])
                    break
            else:
                break
        return dotted

    def _method(self, cls: str, name: str) -> str | None:
        """``name`` as *cls* or the nearest first-party base class defines it."""
        seen: set[str] = set()
        pending = [self._canonical(cls)]
        while pending:
            current = pending.pop(0)
            if current in seen or current not in self.classes:
                continue
            seen.add(current)
            if name in self.classes[current].methods:
                return self.classes[current].methods[name]
            pending.extend(self._base(written) for written in self.classes[current].bases)
        return None

    def _base(self, written: str) -> str:
        """A base class as written (``module:chain``) -> the class it names."""
        module, _, chain = written.partition(":")
        head, _, rest = chain.partition(".")
        bound = self.by_name[module].bindings.get(head, head)
        return self._canonical(f"{bound}.{rest}" if rest else bound)

    def _count_reexports(self, module: _Module) -> None:
        """An import nothing in the module uses re-exports the name:
        the module is a caller."""
        for name in sorted(module.imported - module.used):
            target = self._canonical(module.bindings[name])
            if target in self.defs:
                self.callers.setdefault(target, set()).add(module.name)

    # ── What it adds up to ────────────────────────────────────────────────

    def judged(self, definition: _Def) -> bool:
        """Whether every caller of the function can be seen (see the
        module docstring)."""
        if definition.node.decorator_list or definition.kind == "nested":
            return False
        return definition.kind == "function" or _is_private(definition.node.name)

    def describe(self, definition: _Def) -> dict[str, Any]:
        row: dict[str, Any] = {
            "line": definition.node.lineno,
            "params": parameters(definition.node, method=definition.kind == "method"),
        }
        if forwards(definition.node):
            row["forwards"] = True
        if self.judged(definition):
            callers = sorted(self.callers.get(definition.qualname, ()))
            row["callers"] = len(callers)
            if len(callers) == 1:
                row["caller"] = callers[0]
        return row


def function_shapes(sources: Mapping[str, tuple[ast.Module, bool]]) -> dict[str, list[dict]]:
    """Qualified name -> one row per definition of it, in source order.

    ``sources`` maps a module's dotted name to its parsed source and whether
    it is a package ``__init__``. A row always has ``line`` and ``params``;
    ``forwards`` when true; ``callers`` when the function is judged, with
    ``caller`` naming it when there is exactly one.
    """
    program = _Program(sources)
    return {
        qualname: [program.describe(d) for d in definitions]
        for qualname, definitions in sorted(program.defs.items())
    }


def importers(edges: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Module -> the first-party modules that import it, sorted (language-blind)."""
    found: dict[str, set[str]] = {}
    for module, imported in edges:
        if module != imported:
            found.setdefault(imported, set()).add(module)
    return {module: sorted(by) for module, by in sorted(found.items())}


def summary(functions: Mapping[str, Mapping[str, Any]], modules: Mapping[str, Mapping]) -> dict:
    """Repository-wide totals of the per-function and per-module shape rows."""
    most = max((stats.get("params", 0) for stats in functions.values()), default=0)
    widest = min((n for n, stats in functions.items() if stats.get("params") == most), default="")
    return {
        "forwarding_functions": sum(1 for s in functions.values() if s.get("forwards")),
        "functions_judged": sum(1 for s in functions.values() if "callers" in s),
        "max_parameters": most,
        "max_parameters_function": widest,
        "single_caller_functions": sum(1 for s in functions.values() if s.get("callers") == 1),
        "single_importer_modules": sum(1 for s in modules.values() if s.get("importers") == 1),
    }
