"""Shared, dependency-free policy and revision analysis for CI and the hub."""

from __future__ import annotations

import json
import re
import tomllib
from typing import Any

ENTITY_LIMITS = {"function_complexity": 10, "function_length": 75, "module_lines": 800}
# A cross-component dependency is an entity too, but it has no number: it is
# either present or absent, and it is judged against the base revision.
EDGE_METRIC = "component_edge"
MODES = {"invariant", "review", "context"}
_ENFORCEMENT = ("enforce_new", "enforce_worsened", "enforce_new_edges")
# Where accepted findings live, one TOML file each (relative to the kit root).
EXCEPTIONS_DIR = "docs/architecture-exceptions/"
# How much room an exception's limit should leave. At NEAR_LIMIT of the limit
# or more, little room is left: an early warning, since the value stays
# accepted up to and including the limit. At UNUSED_HEADROOM or less, the limit
# no longer says anything about the code. In between, nothing needs deciding.
NEAR_LIMIT = 0.9
UNUSED_HEADROOM = 0.75
# The room a suggested limit leaves above the value, in percent: enough to land
# between the two marks.
MARGIN_PERCENT = 15
# How many new helpers or modules the report's context section names per list.
SHAPE_DETAIL_CAP = 8

# One entry per declarable [budgets] key: a repository-wide count (or a
# statistic) that no per-entity check covers, and how to read it from a
# snapshot. A budget is a ratchet, see ``budget_state``. The hub reads this map
# too, so it keeps no copy of it.
#
# ``cross_component_module_edges`` stays although dependencies are judged one
# by one: [review] sees a dependency appear, never an existing one deepen.
# ``tier_skipping_edges`` and ``complexity_p90`` are a property of the whole
# graph and a statistic; neither has an entity an exception could name.
# The suppression counts (checks switched off in place, and tests that never
# run) are debts nothing else reviews: each is small, and only the total says
# whether they are piling up.
BUDGET_ACTUALS: dict[str, Any] = {
    "complexity_p90": lambda m: m["complexity"]["p90"],
    "component_cycles": lambda m: len(m["graph"]["component_cycles"]),
    "cross_component_module_edges": lambda m: m["graph"]["cross_component_module_edges"],
    "cross_module_private_refs": lambda m: m["seams"]["cross_module_private_refs"],
    "lint_suppressions": lambda m: m["suppressions"]["lint_suppressions"],
    "module_cycles": lambda m: m["graph"]["module_cycle_count"],
    "no_cover_pragmas": lambda m: m["suppressions"]["no_cover_pragmas"],
    "skipped_tests": lambda m: m["suppressions"]["skipped_tests"],
    "tests_private_imports": lambda m: m["seams"]["tests_private_imports"],
    "tier_skipping_edges": lambda m: m["graph"]["tier_skipping_edges"],
    "type_ignores": lambda m: m["suppressions"]["type_ignores"],
}
# Budgets that are gone, and the [review] metric that judges each one instead.
# Each was one number for several entities: it ignored the exception files that
# accept one of them, and every pull request that moved it edited the same line.
# The ceilings over the largest function or module went in kit 1.7.5; the counts
# of over-threshold functions and modules and of dependencies in kit 1.9.1.
REMOVED_BUDGETS = {
    "cross_component_edges": EDGE_METRIC,
    "functions_over_10": "function_complexity",
    "functions_over_75_lines": "function_length",
    "max_function_complexity": "function_complexity",
    "max_module_lines": "module_lines",
    "modules_over_800_lines": "module_lines",
}
_CEILINGS = {"max_function_complexity", "max_module_lines"}
# The summary counts that carry a threshold in their name. They count at the
# default threshold whatever [review] sets.
_FIXED_COUNTS = {
    "function_complexity": "functions_over_10",
    "function_length": "functions_over_75_lines",
    "module_lines": "modules_over_800_lines",
}


def budget_actual(metrics: dict[str, Any], key: str) -> int:
    """Measured value for a ``[budgets]`` key. Raises KeyError for unknown keys."""
    return int(BUDGET_ACTUALS[key](metrics))


def budget_state(actual: int | None, limit: int) -> str:
    """Where a ``[budgets]`` count stands against its limit.

    A budget is a ratchet: it sits at the measured count and follows it down.

    ``held``: at the limit, which is where a ratchet belongs.
    ``slack``: the count fell and the limit did not follow: lower it.
    ``breach``: over the limit.
    ``unmeasured``: the key has no supported measurement.

    The pull-request report and the guardrail hub both ask this function, so
    they cannot disagree about whether a budget needs changing.
    """
    if actual is None:
        return "unmeasured"
    if actual > limit:
        return "breach"
    return "slack" if actual < limit else "held"


def _replacement(metric: str, mode: str) -> str:
    """What the rule that replaced a removed key does with a finding,
    under its policy here."""
    edge = metric == EDGE_METRIC
    if mode == "invariant":
        what = "every new dependency" if edge else "every one over its threshold"
        return (
            f"[policies] {metric} is an invariant here: {what} blocks, whatever the "
            + "[review] gates, and no exception file accepts one."
        )
    if mode == "context":
        what = "new dependencies" if edge else "the ones over their threshold"
        return f"[policies] {metric} is context here: {what} are reported and never block."
    if edge:
        judged, accepted = "judges each new dependency in the pull request that adds it", "one"
    else:
        judged, accepted = "judges each one against its threshold", "one with a limit of its own"
    return f"[review] {metric} {judged}, and one file in {EXCEPTIONS_DIR} accepts " + f"{accepted}."


def _what_an_invariant_loses(metric: str, config: dict) -> str:
    """Why deleting a removed key that was an invariant is a
    decision, not a clean-up."""
    lead = "It was declared an invariant, so it blocked. "
    total = "a rule per function, module or dependency is not the same rule as a total. "
    ask = "get an explicit decision first."
    mode = policy_mode(config, metric)
    if mode == "invariant":
        return (
            f"{lead}Its replacement blocks too, whatever the gates, but {total}"
            + f"Deleting the key may change what blocks: {ask}"
        )
    if mode == "context":
        return (
            f"{lead}Its replacement never blocks here, whatever the gates, so "
            + f"deleting the key removes that block: {ask} Do not change a policy or "
            + "switch a gate yourself to make this pass."
        )
    gates = ("enforce_new_edges",) if metric == EDGE_METRIC else ("enforce_new", "enforce_worsened")
    known = [gate for gate in gates if isinstance(config.get(gate), bool)]
    here = ", ".join(f"{gate} is {'on' if config[gate] else 'off'}" for gate in known)
    return (
        f"{lead}Its replacement blocks only where "
        + " or ".join(gates)
        + " is on"
        + (f" (here {here})" if here else "")
        + f", and {total}Deleting the key may change what blocks: check the gates "
        + f"and {ask} Do not switch a gate yourself to make this pass."
    )


def removed_budget_note(key: str, config: dict | None = None) -> str | None:
    """What to do about a removed ``[budgets]`` key (None: the key was not removed).

    With the review ``config``, the note describes the replacement under the
    policy it has there, and a key that was declared an invariant also says
    what deleting it would change.
    """
    metric = REMOVED_BUDGETS.get(key)
    if metric is None:
        return None
    declared = config or {}
    note = (
        f"Budget {key} was removed in kit "
        + f"{'1.7.5' if key in _CEILINGS else '1.9.1'}: delete it from [budgets] and "
        + f"[policies]. {_replacement(metric, policy_mode(declared, metric))}"
    )
    if declared.get("policies", {}).get(key) == "invariant":
        note += " " + _what_an_invariant_loses(metric, declared)
    return note


def threshold_warnings(config: dict) -> list[str]:
    """One warning per [review] threshold that the fixed summary counts ignore."""
    limits = config.get("limits", {})
    return [
        f"[review] {metric} is {limits[metric]}, but the summary count {count} and the "
        + f"trend charts still count at {ENTITY_LIMITS[metric]}."
        for metric, count in sorted(_FIXED_COUNTS.items())
        if metric in limits and limits[metric] != ENTITY_LIMITS[metric]
    ]


def merge_exception_files(architecture: dict, files: dict[str, str]) -> dict:
    """Add one-exception-per-file TOML texts to the inline ``[[exceptions]]``.

    ``files`` maps a file name to its text (callers do the I/O). Each file is
    one exception table. A file that cannot be read as one still produces an
    entry, so ``policy_errors`` reports it instead of silently dropping it.
    """
    inline = architecture.get("exceptions", [])
    merged = list(inline) if isinstance(inline, list) else inline
    if not isinstance(merged, list):
        return architecture
    for name in sorted(files):
        try:
            merged.append({**tomllib.loads(files[name]), "file": name})
        except tomllib.TOMLDecodeError as exc:
            merged.append({"file": name, "error": str(exc)})
    return {**architecture, "exceptions": merged} if files else architecture


def seam_module_of(module: str, declared: dict) -> str | None:
    """The declared multi-file module that holds ``module`` (None:
    it is one on its own).

    ``[seams.modules]`` names the files that form one module, as dotted names;
    a package name covers everything under it.
    """
    if not isinstance(declared, dict):
        return None
    for name, prefixes in sorted(declared.items()):
        for prefix in prefixes if isinstance(prefixes, list) else []:
            if isinstance(prefix, str) and (module == prefix or module.startswith(prefix + ".")):
                return name
    return None


_DOTTED_NAME = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*")


def _seam_errors(config: dict) -> list[str]:
    """What is wrong with ``[seams]``: an unknown setting, a malformed entry,
    a file claimed twice."""
    errors = []
    if config.get("unknown_seam_settings"):
        errors.append(f"Unknown [seams] settings: {config['unknown_seam_settings']}")
    declared = config.get("seam_modules", {})
    if not isinstance(declared, dict):
        return [*errors, "[seams.modules] must be a table: name = [dotted module names]"]
    owner: dict[str, str] = {}
    for name, prefixes in sorted(declared.items()):
        if (
            not isinstance(prefixes, list)
            or not prefixes
            or not all(isinstance(prefix, str) and prefix for prefix in prefixes)
        ):
            errors.append(f"[seams.modules] {name} must list its files as dotted module names")
            continue
        for prefix in prefixes:
            if not _DOTTED_NAME.fullmatch(prefix):
                errors.append(
                    f"[seams.modules] {name}: {prefix!r} is not a dotted module name "
                    + "(write pkg.module, not a file path)"
                )
            for other, claimed_by in owner.items():
                nested = (
                    prefix == other
                    or prefix.startswith(other + ".")
                    or other.startswith(prefix + ".")
                )
                if nested and claimed_by != name:
                    errors.append(
                        f"{prefix} is in two [seams.modules] entries: {claimed_by} " + f"and {name}"
                    )
            owner[prefix] = name
    return errors


def edge_name(edge: dict) -> str:
    return f"{edge['source']} -> {edge['target']}"


def policy_mode(config: dict, key: str) -> str:
    default = "invariant" if key in {"component_cycles", "module_cycles"} else "review"
    return config.get("policies", {}).get(key, default)


def policy_config(architecture: dict) -> dict:
    review = architecture.get("review", {})
    seams = architecture.get("seams", {})
    seams = seams if isinstance(seams, dict) else {"": seams}
    return {
        "unknown_settings": sorted(set(review) - set(ENTITY_LIMITS) - set(_ENFORCEMENT)),
        "unknown_seam_settings": sorted(set(seams) - {"modules"}),
        "seam_modules": seams.get("modules", {}),
        "budgets": architecture.get("budgets", {}),
        "policies": architecture.get("policies", {}),
        "limits": {key: review.get(key, value) for key, value in ENTITY_LIMITS.items()},
        "exceptions": architecture.get("exceptions", []),
        **{key: review.get(key, False) for key in _ENFORCEMENT},
    }


def policy_errors(config: dict) -> list[str]:
    errors = []
    if not isinstance(config, dict):
        return ["Review configuration must be a table"]
    for name in ("budgets", "policies", "limits", "actuals"):
        if not isinstance(config.get(name, {}), dict):
            return [f"{name} must be a table"]
    if not isinstance(config.get("exceptions", []), list):
        return ["exceptions must be an array of tables"]
    if config.get("unknown_settings"):
        errors.append(f"Unknown review settings: {config['unknown_settings']}")
    for key, limit in config.get("budgets", {}).items():
        if type(limit) is not int or limit < 0:
            errors.append(f"Invalid budget {key}={limit!r}")
    known = set(config.get("budgets", {})) | set(ENTITY_LIMITS) | {EDGE_METRIC}
    for key, mode in config.get("policies", {}).items():
        if key not in known or mode not in MODES:
            errors.append(f"Invalid policy {key}={mode!r}")
    for key, limit in config.get("limits", {}).items():
        if type(limit) is not int or limit < 0:
            errors.append(f"Invalid threshold {key}={limit!r}")
    for key in _ENFORCEMENT:
        if type(config.get(key, False)) is not bool:
            errors.append(f"{key} must be a boolean")
    seen = set()
    for exc in config.get("exceptions", []):
        if not isinstance(exc, dict):
            errors.append("Each exception must be a table")
            continue
        if exc.get("error"):
            errors.append(f"Unreadable exception file {exc.get('file')}: {exc['error']}")
            continue
        metric, target = exc.get("metric"), exc.get("target")
        identity = (metric, target)
        if (
            (metric not in ENTITY_LIMITS and metric != EDGE_METRIC)
            or not isinstance(target, str)
            or not target
        ):
            errors.append(f"Invalid exception target: {identity}")
            continue
        if identity in seen:
            errors.append(f"Duplicate exception: {identity}")
        seen.add(identity)
        if policy_mode(config, metric) != "review":
            errors.append(f"Exceptions require a review policy: {identity}")
        if metric == EDGE_METRIC:
            if "limit" in exc:
                errors.append(f"A dependency exception takes no limit: {identity}")
        elif (
            type(exc.get("limit")) is not int
            or exc["limit"] < config.get("limits", ENTITY_LIMITS)[metric]
        ):
            errors.append(f"Exception limit must be at least the threshold: {identity}")
        for field in ("reason", "review"):
            if not isinstance(exc.get(field), str) or not exc[field].strip():
                errors.append(f"Exception {identity} needs {field}")
    return errors + _seam_errors(config)


def _exceptions(config: dict) -> dict[tuple, dict]:
    return {(e.get("metric"), e.get("target")): e for e in config.get("exceptions", [])}


def violations(metrics: dict, config: dict | None = None) -> list[dict]:
    config = config if config is not None else metrics.get("review", {})
    exceptions = _exceptions(config)
    rows = []
    for metric, section, field in (
        ("function_complexity", "functions", "complexity"),
        ("function_length", "functions", "length"),
        ("module_lines", "modules", "lines"),
    ):
        limit = config.get("limits", {}).get(metric, ENTITY_LIMITS[metric])
        for target, stats in sorted(metrics.get(section, {}).items()):
            actual = stats.get(field)
            if not isinstance(actual, int) or actual <= limit:
                continue
            exc = exceptions.get((metric, target), {})
            mode = policy_mode(config, metric)
            rows.append(
                {
                    "metric": metric,
                    "target": target,
                    "actual": actual,
                    "limit": limit,
                    "policy": mode,
                    "accepted": mode == "review" and actual <= exc.get("limit", -1),
                    "exception_limit": exc.get("limit"),
                    "reason": exc.get("reason", ""),
                    "review": exc.get("review", ""),
                    "path": stats.get("path", ""),
                }
            )
    return rows


def compatibility(old: dict, new: dict) -> list[str]:
    a, b = old.get("measurement", {}), new.get("measurement", {})
    if not a or not b:
        return [
            "Measurement provenance is missing; historical values are not verified " + "comparable."
        ]
    messages = []
    for key in ("analyzer_version", "definitions", "language", "scope", "config_hash", "tools"):
        if a.get(key) != b.get(key):
            messages.append(
                f"Measurement {key} changed; review this boundary before " + "interpreting trends."
            )
    return messages


# Which modules the domain diagram scans changes no function, module or
# dependency finding, and the domain completeness test requires every new model
# module to be classified, so that classification never breaks comparability.
_SCOPE_OUTSIDE_FINDINGS = ("domain",)


def _findings_scope(measurement: dict, key: str) -> Any:
    value = measurement[key]
    if key == "scope" and isinstance(value, dict):
        return {k: v for k, v in value.items() if k not in _SCOPE_OUTSIDE_FINDINGS}
    return value


def comparable(old: dict, new: dict) -> bool:
    a, b = old.get("measurement", {}), new.get("measurement", {})
    return bool(a and b) and all(
        key in a and key in b and _findings_scope(a, key) == _findings_scope(b, key)
        for key in ("definitions", "language", "scope", "tools")
    )


def exception_state(value: int | None, limit: int | None, threshold: int | None) -> str | None:
    """Why an accepted exception needs a decision (None: it needs none).

    ``retired``: the target is gone, or back at or under its threshold.
    ``lapsed``: the value is over the limit, so the finding is unaccepted again.
    ``near_limit``: the value is at ``NEAR_LIMIT`` of the limit or more (still
    accepted, up to and including the limit).
    ``unused_headroom``: the value is at ``UNUSED_HEADROOM`` of the limit or
    less, and ``suggested_limit`` names a lower one. For a value under 4 no
    whole limit sits strictly between the two marks, so the closest is kept.

    The pull-request report and the guardrail hub both ask this function, so
    they cannot disagree about whether a limit is too tight or too loose.
    """
    if value is None or (threshold is not None and value <= threshold):
        return "retired"
    if limit is None:
        return None
    if value > limit:
        return "lapsed"
    if value >= NEAR_LIMIT * limit:
        return "near_limit"
    if value <= UNUSED_HEADROOM * limit and suggested_limit(value) < limit:
        return "unused_headroom"
    return None


def suggested_limit(value: int) -> int:
    """A limit that leaves ``value`` clear of both marks: ``MARGIN_PERCENT``
    above it, rounded up."""
    return -(-value * (100 + MARGIN_PERCENT) // 100)


def violation_changes(old: dict, new: dict) -> list[dict]:
    # Use the head policy on both revisions: lowering a threshold is a policy
    # change, not a source regression. Exceptions cannot hide measured worsening.
    config = new.get("review", {})
    before = {(r["metric"], r["target"]): r for r in violations(old, config)}
    after = {(r["metric"], r["target"]): r for r in violations(new, config)}
    rows = []
    reliable = comparable(old, new) and "functions" in old and "functions" in new
    for identity in sorted(before.keys() | after.keys()):
        a, b = before.get(identity), after.get(identity)
        if not reliable:
            status = "unverified"
        elif a is None:
            status = "new"
        elif b is None:
            status = "resolved"
        elif b["actual"] > a["actual"]:
            status = "worsened"
        elif b["actual"] < a["actual"]:
            status = "improved"
        else:
            status = "unchanged"
        row = dict(b or a or {})
        section, field = {
            "function_complexity": ("functions", "complexity"),
            "function_length": ("functions", "length"),
            "module_lines": ("modules", "lines"),
        }[identity[0]]
        before_value = old.get(section, {}).get(identity[1], {}).get(field)
        after_value = new.get(section, {}).get(identity[1], {}).get(field)
        row.update(status=status, before=before_value, after=after_value)
        rows.append(row)
    return rows


def edge_changes(old: dict, new: dict) -> list[dict]:
    """Cross-component dependencies added or removed since the base revision.

    The base-relative counterpart of a pinned ``cross_component_edges`` count:
    a new dependency is a finding in the PR that introduces it, whatever the
    total was. Nothing is inferred when either revision lacks edge detail.
    """
    if "edges" not in old.get("graph", {}) or "edges" not in new.get("graph", {}):
        return []
    config = new.get("review", {})
    exceptions = _exceptions(config)
    mode = policy_mode(config, EDGE_METRIC)
    before = {edge_name(e): e for e in old["graph"]["edges"]}
    after = {edge_name(e): e for e in new["graph"]["edges"]}
    rows = []
    for target in sorted(before.keys() ^ after.keys()):
        exc = exceptions.get((EDGE_METRIC, target), {})
        rows.append(
            {
                "metric": EDGE_METRIC,
                "target": target,
                "status": "new" if target in after else "removed",
                "policy": mode,
                "accepted": mode == "review" and bool(exc),
                "reason": exc.get("reason", ""),
                "review": exc.get("review", ""),
                "imports": (after.get(target) or before[target]).get("imports", []),
            }
        )
    return rows


def _set_changes(before: list, after: list, kind: str) -> list[dict]:
    a = {json.dumps(v, sort_keys=True): v for v in before}
    b = {json.dumps(v, sort_keys=True): v for v in after}
    return [
        {"kind": kind, "status": "removed" if key in a else "added", "item": a.get(key, b.get(key))}
        for key in sorted(a.keys() ^ b.keys())
    ]


def structure_changes(old: dict, new: dict) -> list[dict]:
    changes = []
    for section, field in (
        ("graph", "edges"),
        ("graph", "component_cycles"),
        ("graph", "module_cycles"),
        ("domain", "relationships"),
    ):
        a, b = old.get(section, {}), new.get(section, {})
        if field in a and field in b:
            changes.extend(_set_changes(a[field], b[field], field))
    for section, kind in (
        ("components", "component"),
        ("modules", "module"),
        ("domain_models", "model"),
    ):
        a, b = old.get(section), new.get(section)
        if not isinstance(a, dict) or not isinstance(b, dict):
            continue
        for key in sorted(a.keys() | b.keys()):
            av, bv = a.get(key), b.get(key)
            if kind == "module":
                if (
                    av is not None
                    and bv is not None
                    and ("component" not in av or "component" not in bv)
                ):
                    continue  # missing ownership metadata is not a component move
                av = av.get("component") if av is not None else None
                bv = bv.get("component") if bv is not None else None
            if av != bv:
                status = "added" if key not in a else "removed" if key not in b else "changed"
                changes.append(
                    {"kind": kind, "status": status, "item": key, "before": av, "after": bv}
                )
    return changes


def _relieved(changes: list[dict], helpers: dict[str, dict], modules: dict[str, dict]) -> list:
    """Findings that got smaller, each with what the change added for it alone.

    A function's new helpers are the new functions only it calls, directly or
    through another new helper, and the new ones defined inside it. A module's
    are the new modules only it imports.
    """

    def root(name: str) -> str:
        seen = set()
        while name in helpers and name not in seen:
            seen.add(name)
            name = helpers[name].get("caller", "")
        return name

    rows: dict[str, dict] = {}
    for change in changes:
        if change.get("status") not in ("resolved", "improved"):
            continue
        target, nested = change["target"], 0
        if change["metric"] == "module_lines":
            own = [name for name, stats in modules.items() if stats.get("importer") == target]
        else:
            own = [name for name in helpers if root(name) == target]
            nested = sum(1 for name in own if helpers[name].get("nested"))
        if own:
            fresh = {"target": target, "findings": [], "added": own, "nested": nested}
            row = rows.setdefault(target, fresh)
            row["findings"].append({k: change[k] for k in ("metric", "before", "after", "status")})
    return [rows[target] for target in sorted(rows)]


def _enclosing(name: str, stats: dict, functions: dict) -> str:
    """The function ``name`` is defined inside ("": none). Nothing counts a
    nested function's callers: it can be reached only from the one around it,
    which is where its lines were before."""
    module = stats.get("module", "")
    outer = name.rpartition(".")[0]
    while module and len(outer) > len(module):
        if outer in functions:
            return outer
        outer = outer.rpartition(".")[0]
    return ""


def shape_changes(old: dict, new: dict, changes: list[dict] | None = None) -> dict:
    """What the head adds that no size threshold sees: context, never a finding.

    Of the functions and modules that exist only at the head: the functions
    with exactly one caller in the source tree, the ones that only forward
    their arguments, the modules one other module imports, and the longest
    parameter list. ``relieved`` pairs each finding in ``changes`` that got
    smaller with the new helpers only its target uses: the number moved, and
    this is where the code went. A moved or renamed function counts as new, as
    it does for a finding. Nothing here blocks. Nothing is called new unless
    the base lists what it had: functions and modules are checked separately,
    and two revisions measured over different scopes are not compared at all.
    """

    def added_to(section: str) -> dict:
        before, after = old.get(section), new.get(section)
        if not (isinstance(before, dict) and isinstance(after, dict)):
            return {}
        if "shape" not in new or not comparable(old, new):
            return {}
        return {name: stats for name, stats in sorted(after.items()) if name not in before}

    added = added_to("functions")
    helpers = {name: stats for name, stats in added.items() if stats.get("callers") == 1}
    enclosed = {
        name: {"caller": outer, "nested": True}
        for name, stats in added.items()
        if (outer := _enclosing(name, stats, new["functions"]))
    }
    modules = {n: s for n, s in added_to("modules").items() if s.get("importers") == 1}
    measured = [(stats["params"], name) for name, stats in added.items() if "params" in stats]
    most = max((params for params, _ in measured), default=0)
    return {
        "new_functions": len(added),
        "single_caller": [
            {"target": name, "caller": stats.get("caller", ""), "params": stats.get("params")}
            for name, stats in helpers.items()
        ],
        "forwarding": [name for name, stats in added.items() if stats.get("forwards")],
        "single_importer": [
            {"target": name, "importer": stats.get("importer", "")}
            for name, stats in modules.items()
        ],
        "widest": (
            {"params": most, "target": min(name for params, name in measured if params == most)}
            if measured
            else None
        ),
        "relieved": _relieved(changes or [], dict(sorted((enclosed | helpers).items())), modules),
    }


def dependency_diagram(old: dict, new: dict) -> str:
    if "edges" not in old.get("graph", {}) or "edges" not in new.get("graph", {}):
        return ""
    before, after = old.get("graph", {}).get("edges", []), new.get("graph", {}).get("edges", [])
    pairs_a = {(e["source"], e["target"]) for e in before}
    pairs_b = {(e["source"], e["target"]) for e in after}
    evidence_a = {(e["source"], e["target"]): e for e in before}
    evidence_b = {(e["source"], e["target"]): e for e in after}
    names = sorted(set(old.get("components", {})) | set(new.get("components", {})))
    names = sorted(set(names) | {n for pair in pairs_a | pairs_b for n in pair})
    ids = {name: f"n{i}" for i, name in enumerate(names)}
    lines = ["graph TD"]
    for name in names:
        # Mermaid entity escapes avoid directives/HTML supplied by repo labels.
        label = "".join(c if c.isalnum() or c in " _.-" else f"#{ord(c)};" for c in name)
        lines.append(f'  {ids[name]}["{label}"]')
    for i, (src, dst) in enumerate(sorted(pairs_a | pairs_b)):
        lines.append(f"  {ids[src]} --> {ids[dst]}")
        if (src, dst) not in pairs_a:
            lines.append(f"  linkStyle {i} stroke:#198754,stroke-width:3px")
        elif (src, dst) not in pairs_b:
            lines.append(f"  linkStyle {i} stroke:#c62828,stroke-dasharray:5")
        elif evidence_a[(src, dst)] != evidence_b[(src, dst)]:
            lines.append(f"  linkStyle {i} stroke:#b26b00,stroke-width:3px")
    return "\n".join(lines)


def _configuration_changes(old: dict, new: dict) -> list[dict]:
    rows = []
    for field in ("budgets", "policies", "limits", "exceptions", "seam_modules", *_ENFORCEMENT):
        a, b = old.get("review", {}).get(field), new.get("review", {}).get(field)
        if field == "seam_modules":  # a snapshot from before kit 1.9.0 declares none
            a, b = a or {}, b or {}
        if a != b:
            rows.append({"key": field, "before": a, "after": b})
    return rows


def report(old: dict, new: dict) -> dict:
    warnings = compatibility(old, new)
    if "edges" not in old.get("graph", {}) or "edges" not in new.get("graph", {}):
        warnings.append(
            "Detailed dependency data is unavailable at one revision; no edge "
            + "comparison is inferred."
        )
    changes = violation_changes(old, new)
    config = new.get("review", {})
    blocked = [
        row
        for row in changes
        if row["after"] is not None
        and row["after"] > row["limit"]
        and (
            row["policy"] == "invariant"
            or (
                row["policy"] == "review"
                and not row["accepted"]
                and (
                    (row["status"] == "new" and config.get("enforce_new", False))
                    or (row["status"] == "worsened" and config.get("enforce_worsened", False))
                )
            )
        )
    ]
    if any(config.get(key) for key in ("enforce_new", "enforce_worsened")) and (
        not comparable(old, new) or "functions" not in old or "functions" not in new
    ):
        warnings.append(
            "Changed-code enforcement requires comparable function snapshots; "
            + "establish a baseline first."
        )
        blocked.append({"target": "baseline", "metric": "comparability"})
    edges = edge_changes(old, new)
    if config.get("enforce_new_edges", False):
        if not comparable(old, new) or "edges" not in old.get("graph", {}):
            warnings.append(
                "Dependency enforcement requires comparable edge detail at the base " + "revision."
            )
            blocked.append({"target": "baseline", "metric": EDGE_METRIC})
        blocked.extend(
            row
            for row in edges
            if row["status"] == "new" and row["policy"] == "review" and not row["accepted"]
        )
    blocked.extend(row for row in edges if row["status"] == "new" and row["policy"] == "invariant")
    active = {(row["metric"], row["target"]) for row in violations(new)} | {
        (EDGE_METRIC, edge_name(e)) for e in new.get("graph", {}).get("edges", [])
    }
    retired = [
        e for e in config.get("exceptions", []) if (e.get("metric"), e.get("target")) not in active
    ]
    suggestions = []
    for row in changes:
        state = (
            exception_state(row["after"], row["exception_limit"], row["limit"])
            if row["accepted"] and row["status"] != "resolved"
            else None
        )
        if state == "unused_headroom":
            suggestions.append(
                f"Review lowering {row['metric']} exception for {row['target']} "
                + f"to {suggested_limit(row['after'])}: {row['after']} is at most "
                + f"{UNUSED_HEADROOM:.0%} of its limit {row['exception_limit']}."
            )
    suggestions.extend(
        f"Review removing exception {e['metric']} for {e['target']}." for e in retired
    )
    warnings.extend(threshold_warnings(config))
    warnings.extend(new.get("seams", {}).get("module_errors", []))
    # A snapshot measured by an older kit may still carry a count for a key
    # that is no longer a budget: it is not one, whatever was stored.
    actuals = {
        key: value for key, value in config.get("actuals", {}).items() if key not in REMOVED_BUDGETS
    }
    budgets = [
        {
            "key": key,
            "limit": limit,
            "actual": actuals.get(key),
            "policy": policy_mode(config, key),
            "state": budget_state(actuals.get(key), limit),
        }
        for key, limit in sorted(config.get("budgets", {}).items())
    ]
    for row in budgets:
        key, state, mode = row["key"], row["state"], row["policy"]
        if state == "unmeasured":
            note = removed_budget_note(key, config)
            warnings.append(note or f"Budget {key} has no supported measurement.")
            if mode == "invariant":
                blocked.append({"target": "measurement", "metric": key, "note": note or ""})
        elif state == "breach" and mode == "invariant":
            blocked.append({"target": "repository", "metric": key})
        elif state == "slack" and mode != "context":
            suggestions.append(
                f"Review lowering budget {key} to {row['actual']}: the count is below "
                + f"its limit of {row['limit']}, and a budget follows the count down."
            )
    return {
        "budgets": budgets,
        "measurements": {"before": old.get("measurement", {}), "after": new.get("measurement", {})},
        "warnings": warnings,
        "violations": changes,
        "edges": edges,
        "structure": structure_changes(old, new),
        "shape": shape_changes(old, new, changes),
        "configuration": _configuration_changes(old, new),
        "evidence_changes": _set_changes(
            old.get("quality", {}).get("outcomes", []),
            new.get("quality", {}).get("outcomes", []),
            "outcome",
        ),
        "suggestions": suggestions,
        "blocked": blocked,
        "diagram": dependency_diagram(old, new),
        "quality": new.get("quality", {}),
    }


def _cell(value: Any) -> str:
    """One Markdown-safe table cell: repo-supplied names cannot inject markup."""
    if value is None:
        return "—"
    text = (
        json.dumps(value, sort_keys=True, ensure_ascii=False)
        if isinstance(value, (dict, list))
        else str(value)
    )
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "&#124;")
        .replace("`", "&#96;")
        .replace("\n", " ")
    )


def _code(text: Any) -> str:
    """``text`` verbatim in a Markdown code span, so it can be copied exactly.

    Inside a code span nothing is interpreted (no entities, no emphasis), so
    a repo-supplied name like ``pkg.Model.__init__`` or ``Web -> Store``
    renders and copies as itself; the fence outgrows any backtick run inside.
    """
    text = str(text).replace("\n", " ")
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text[:1] in ("`", " ") or text[-1:] in ("`", " ") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _toml_assignment(key: str, value: Any) -> str:
    """One TOML line a contributor can paste: JSON strings are TOML basic strings."""
    rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, str) else str(value)
    return _code(f"{key} = {rendered}")


def _exception_eligible(row: dict) -> bool:
    """A review finding on a function, module or dependency:
    one an exception may accept."""
    return row.get("policy") == "review" and (
        row.get("metric") in ENTITY_LIMITS or row.get("metric") == EDGE_METRIC
    )


def _remedy(row: dict) -> str:
    """What a contributor can do about one blocked finding."""
    metric, target = row.get("metric"), row.get("target")
    if target == "baseline":
        return (
            f"{_code(metric)}: the base and head were not measured comparably (a "
            + "different analyzer, scope or definitions). Re-run the comparison "
            + "against a base measured the same way."
        )
    if target == "measurement":
        return (
            row.get("note")
            or f"Invariant budget {_code(metric)} has no supported measurement: fix "
            + "the key in [budgets]."
        )
    if not _exception_eligible(row):
        subject = "The repository" if target == "repository" else _code(target)
        return (
            f"{subject} breaks the invariant {_code(metric)}. Keep the rule, or revise "
            + "the architecture explicitly in docs/architecture.toml and explain "
            + "why in the PR."
        )
    exception = (
        f"one file in {_code(EXCEPTIONS_DIR)} containing "
        + f"{_toml_assignment('metric', metric)}, "
        + f"{_toml_assignment('target', target)}, a reason and a review reference"
    )
    if metric == EDGE_METRIC:
        return f"New dependency {_code(target)}: remove it, or accept it with {exception}."
    return (
        f"{_code(target)} {_code(metric)} is {row.get('status')} at {row.get('after')} "
        + f"(threshold {row.get('limit')}): refactor along a real seam, or accept "
        + f"it with {exception}, and {_toml_assignment('limit', row.get('after'))} "
        + "or more."
    )


def blocked_guidance(blocked: list[dict]) -> list[str]:
    """The report's closing section: why the change is blocked and what to do."""
    if not blocked:
        return []
    lines = ["", "#### Why this change is blocked", ""]
    lines.extend(f"- {_remedy(row)}" for row in blocked)
    if any(
        row.get("status") == "new"
        and row.get("metric") in ENTITY_LIMITS
        and _exception_eligible(row)
        for row in blocked
    ):
        lines.append(
            "- A moved or renamed function or module counts as new: if an exception "
            + "already covers it, change that exception's target instead of adding one."
        )
    lines.append(
        "- Split code only where there is a real seam; see docs/quality-guide.md and "
        + "the guardrail policy in AGENTS.md."
    )
    return lines


def _counted(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _named(items: list[str]) -> str:
    """Up to ``SHAPE_DETAIL_CAP`` names in code spans, then how many were left out."""
    shown = ", ".join(_code(item) for item in items[:SHAPE_DETAIL_CAP])
    left = len(items) - SHAPE_DETAIL_CAP
    return shown + (f" and {left} more" if left > 0 else "")


def _relieved_line(row: dict) -> str:
    target, added = _code(row["target"]), row["added"]
    moved = " and ".join(
        f"{f['metric']} went from {f['before']} to {f['after']}" for f in row["findings"]
    )
    nested, where = row.get("nested", 0), "only from it"
    if any(f["metric"] == "module_lines" for f in row["findings"]):
        what = _counted(len(added), "new module is imported", "new modules are imported")
    elif nested == len(added):
        what, where = _counted(nested, "new function is", "new functions are"), "defined inside it"
    else:
        what = _counted(len(added), "new function is called", "new functions are called")
        where += " or defined inside it" if nested else ""
    return f"- {target}: {moved}, and {what} {where}: {_named(added)}."


def shape_guidance(shape: dict) -> list[str]:
    """The report's context section: what the change scattered.
    Empty when it added none."""
    helpers, forwarding = shape.get("single_caller", []), shape.get("forwarding", [])
    modules, relieved = shape.get("single_importer", []), shape.get("relieved", [])
    if not (helpers or forwarding or modules or relieved):
        return []
    context = (
        "Context for review, never a finding: nothing here blocks, and no " + "threshold applies."
    )
    if relieved:
        context += (
            " Where a finding got smaller, the new pieces only its target uses are "
            + "listed with it. Imagine deleting each one: if its code would simply "
            + "move back, the number moved and the design did not."
        )
    lines = ["", "#### What this change adds", "", context, ""]
    lines.extend(_relieved_line(row) for row in relieved)
    told = {name for row in relieved for name in row["added"]}
    parts = []
    others = [row["target"] for row in helpers if row["target"] not in told]
    if others:
        parts.append(
            _counted(len(others), "function", "functions") + f" with one caller ({_named(others)})"
        )
    if forwarding:
        parts.append(
            _counted(len(forwarding), "function that only passes", "functions that only pass")
            + f" arguments on to another call ({_named(forwarding)})"
        )
    lone = [row["target"] for row in modules if row["target"] not in told]
    if lone:
        parts.append(
            _counted(len(lone), "module", "modules")
            + f" imported by one other module ({_named(lone)})"
        )
    if parts:
        lines.append(f"- {'Also new' if relieved else 'New'}: " + "; ".join(parts) + ".")
    widest = shape.get("widest")
    if widest:
        lines.append(
            "- Longest parameter list among the "
            + f"{_counted(shape['new_functions'], 'new function', 'new functions')}: "
            + f"{widest['params']}, on {_code(widest['target'])}."
        )
    return lines


def render_report(result: dict) -> str:
    lines = ["### Quality review", ""]
    lines.extend(f"- {_cell(w)}" for w in result["warnings"])
    lines += [
        "",
        "| Status | Metric | Target | Before | After | Policy | Exception |",
        "|---|---|---|---:|---:|---|---|",
    ]
    lines.extend(
        "| "
        + " | ".join(
            _cell(row[key]) for key in ("status", "metric", "target", "before", "after", "policy")
        )
        + " | "
        + (_cell(row["reason"]) + " (" + _cell(row["review"]) + ")" if row["accepted"] else "—")
        + " |"
        for row in result["violations"]
    )
    for row in result.get("edges", []):
        note = "unaccepted"
        if row["accepted"]:
            note = "accepted: " + _cell(row["reason"]) + " (" + _cell(row["review"]) + ")"
        lines.append(
            f"- {row['status']} dependency {_cell(row['target'])} ({row['policy']}; " + f"{note})"
            if row["status"] == "new"
            else f"- removed dependency {_cell(row['target'])}"
        )
    for row in result["budgets"]:
        if row["state"] == "breach":
            lines.append(
                f"- {row['policy']} budget {row['key']}: {row['actual']} exceeds "
                + f"{row['limit']}."
            )
    for row in result["structure"]:
        lines.append(f"- {row['kind']} {row['status']}: {_cell(row['item'])}")
        if "before" in row:
            lines.append(f"  {_cell(row['before'])} → {_cell(row['after'])}")
    for key in ("branch_coverage", "mutation"):
        evidence = result.get("quality", {}).get(key, {})
        lines.append(
            f"- {key}: {_cell(evidence.get('status', 'missing'))}; value "
            + f"{_cell(evidence.get('value'))}; scope "
            + f"{_cell(evidence.get('scope', 'not recorded'))}; evidence "
            + f"{_cell(evidence.get('reference', 'not recorded'))}"
        )
    for outcome in result.get("quality", {}).get("outcomes", []):
        lines.append(f"- Observed outcome: {_cell(outcome)} (observation, not causal proof)")
    for row in result["configuration"]:
        lines.append(
            f"- Policy/configuration {row['key']}: {_cell(row['before'])} → "
            + f"{_cell(row['after'])}"
        )
    lines.extend(f"- {_cell(s)}" for s in result["suggestions"])
    lines.extend(shape_guidance(result.get("shape", {})))
    lines.extend(blocked_guidance(result["blocked"]))
    return "\n".join(lines) + "\n"
