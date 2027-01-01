"""Semantic policy regression tests shared with installed kits."""

from __future__ import annotations

import re
import tomllib
from copy import deepcopy

from scripts.quality import (
    BUDGET_ACTUALS,
    EXCEPTIONS_DIR,
    NEAR_LIMIT,
    REMOVED_BUDGETS,
    UNUSED_HEADROOM,
    budget_state,
    exception_state,
    merge_exception_files,
    policy_config,
    policy_errors,
    removed_budget_note,
    render_report,
    report,
    seam_module_of,
    shape_changes,
    suggested_limit,
    violations,
)


def snapshot(score: int = 11) -> dict:
    return {
        "measurement": {
            "definitions": {"complexity": 1},
            "language": "python",
            "scope": {"source_root": "src/pkg"},
            "tools": {},
        },
        "functions": {"pkg.work": {"complexity": score, "length": 20, "path": "src/pkg.py"}},
        "modules": {},
        "graph": {"edges": [], "component_cycles": []},
        "components": {},
        "review": policy_config({"review": {"enforce_worsened": True}}),
    }


def test_worsening_existing_function_cannot_hide_below_global_maximum() -> None:
    result = report(snapshot(11), snapshot(18))
    assert result["violations"][0]["status"] == "worsened"
    assert result["blocked"][0]["target"] == "pkg.work"


def test_bounded_exception_accepts_growth_only_up_to_its_limit() -> None:
    old, new = snapshot(), snapshot(18)
    new["review"]["exceptions"] = [
        {
            "metric": "function_complexity",
            "target": "pkg.work",
            "limit": 18,
            "reason": "One cohesive parser",
            "review": "PR #42",
        }
    ]
    assert not report(old, new)["blocked"]
    new["functions"]["pkg.work"]["complexity"] = 19
    assert report(old, new)["blocked"]


def _accepted(score: int, limit: int) -> dict:
    """A snapshot whose one function is accepted by an exception with ``limit``."""
    new = snapshot(score)
    new["review"]["exceptions"] = [
        {
            "metric": "function_complexity",
            "target": "pkg.work",
            "limit": limit,
            "reason": "One cohesive parser",
            "review": "PR #42",
        }
    ]
    return new


def test_exception_states_by_how_much_room_the_limit_leaves() -> None:
    states = {
        value: exception_state(value, 20, 10) for value in (None, 10, 11, 15, 16, 17, 18, 20, 21)
    }

    assert states == {
        None: "retired",  # the target is gone
        10: "retired",  # back at its threshold: the exception is not needed
        11: "unused_headroom",
        15: "unused_headroom",  # exactly 75% of the limit
        16: None,
        17: None,
        18: "near_limit",  # exactly 90% of the limit
        20: "near_limit",
        21: "lapsed",
    }
    assert exception_state(11, None, None) is None  # a dependency exception has no limit


def test_lowering_is_suggested_only_when_the_headroom_is_unused() -> None:
    roomy = report(snapshot(15), _accepted(15, 20))["suggestions"]
    fitting = report(snapshot(17), _accepted(17, 20))["suggestions"]
    tight = report(snapshot(20), _accepted(20, 20))["suggestions"]

    assert roomy == [
        "Review lowering function_complexity exception for pkg.work to 18: "
        + "15 is at most 75% of its limit 20."
    ]
    assert fitting == []  # headroom the exception was given is not a finding
    assert tight == []


def test_a_limit_is_never_suggested_as_its_own_replacement() -> None:
    # 3 against a limit of 4 is exactly 75%, and no whole limit puts 3 strictly
    # between the two marks, so there is nothing lower to suggest.
    assert suggested_limit(3) == 4
    assert exception_state(3, 4, 2) is None
    assert exception_state(3, 5, 2) == "unused_headroom"  # 4 is lower, and then quiet

    old, new = snapshot(3), _accepted(3, 4)
    for side in (old, new):
        side["review"]["limits"]["function_complexity"] = 2

    assert report(old, new)["suggestions"] == []


def test_the_suggested_limit_is_one_nobody_would_then_ask_to_change() -> None:
    # From 1, not from the default thresholds: a repo may set a lower one.
    for value in range(1, 3000):
        assert exception_state(value, suggested_limit(value), 0) is None, value
    assert (suggested_limit(12), suggested_limit(14), suggested_limit(318)) == (14, 17, 366)
    assert UNUSED_HEADROOM < 1 / 1.15 < NEAR_LIMIT


def test_retired_exception_is_suggested_for_removal_without_none_comparison() -> None:
    old, new = snapshot(), snapshot(3)
    new["review"]["exceptions"] = [
        {
            "metric": "function_complexity",
            "target": "pkg.work",
            "limit": 18,
            "reason": "Cohesion",
            "review": "PR #42",
        }
    ]
    result = report(old, new)
    assert result["violations"][0]["status"] == "resolved"
    assert "removing exception" in result["suggestions"][0]


def test_metric_definition_change_does_not_claim_improvement() -> None:
    old, new = snapshot(), snapshot(3)
    new["measurement"]["definitions"]["complexity"] = 2
    result = report(old, new)
    assert result["violations"][0]["status"] == "unverified"
    assert result["blocked"][0]["metric"] == "comparability"


def test_policy_threshold_change_is_not_source_regression() -> None:
    old, new = snapshot(), snapshot()
    old["review"]["limits"]["function_complexity"] = 20
    assert report(old, new)["violations"][0]["status"] == "unchanged"


def test_review_is_nonblocking_by_default_but_invariants_are_enforced() -> None:
    old, new = snapshot(3), snapshot(15)
    assert not report(old, new)["blocked"]
    new["review"]["policies"]["function_complexity"] = "invariant"
    assert report(old, new)["blocked"]


def test_invalid_and_duplicate_exceptions_fail_validation() -> None:
    config = snapshot()["review"]
    config["exceptions"] = [
        {
            "metric": "function_complexity",
            "target": "pkg.work",
            "limit": 9,
            "reason": "",
            "review": "",
        }
    ] * 2
    errors = policy_errors(config)
    assert any("Duplicate" in e for e in errors)
    assert any("reason" in e for e in errors)
    assert any("threshold" in e for e in errors)


def test_changed_imports_with_same_component_pair_are_visible() -> None:
    old, new = snapshot(), snapshot()
    old["graph"]["edges"] = [{"source": "A", "target": "B", "imports": ["pkg.a -> pkg.b"]}]
    new["graph"]["edges"] = [{"source": "A", "target": "B", "imports": ["pkg.a2 -> pkg.b"]}]
    result = report(old, new)
    assert [r["status"] for r in result["structure"]] == ["removed", "added"]


def test_context_violations_are_visible_but_not_gated() -> None:
    old, new = snapshot(3), snapshot()
    new["review"]["enforce_new"] = True
    new["review"]["policies"]["function_complexity"] = "context"
    assert violations(new)[0]["policy"] == "context"
    assert not report(old, new)["blocked"]


def test_cycle_membership_changes_and_component_moves_are_reported() -> None:
    old = snapshot()
    old["graph"]["component_cycles"] = [["A", "B"]]
    old["modules"] = {"pkg.work": {"component": "A", "lines": 20}}
    new = deepcopy(old)
    new["graph"]["component_cycles"] = [["B", "C"]]
    new["modules"]["pkg.work"]["component"] = "C"
    result = report(old, new)
    assert sum(r["kind"] == "component_cycles" for r in result["structure"]) == 2
    assert any(r["kind"] == "module" and r["status"] == "changed" for r in result["structure"])


def test_resolved_invariant_is_not_blocked_and_shows_measured_after_value() -> None:
    old, new = snapshot(11), snapshot(3)
    new["review"]["policies"]["function_complexity"] = "invariant"
    result = report(old, new)
    assert result["violations"][0]["after"] == 3
    assert not result["blocked"]


def test_new_violation_shows_actual_base_even_when_it_was_below_threshold() -> None:
    result = report(snapshot(3), snapshot(11))
    assert result["violations"][0]["before"] == 3
    assert result["violations"][0]["status"] == "new"


def test_partial_provenance_cannot_establish_comparability() -> None:
    old, new = snapshot(), snapshot(3)
    old["measurement"] = new["measurement"] = {"analyzer_version": "1"}
    assert report(old, new)["violations"][0]["status"] == "unverified"


def test_legacy_missing_metadata_is_not_reported_as_added_edges_or_module_moves() -> None:
    old, new = snapshot(), snapshot()
    old["graph"].pop("edges")
    new["graph"]["edges"] = [{"source": "A", "target": "B", "imports": ["a -> b"]}]
    old["modules"] = {"pkg.work": {"lines": 20}}
    new["modules"] = {"pkg.work": {"lines": 20, "component": "A"}}
    result = report(old, new)
    assert not result["diagram"]
    assert not result["structure"]
    assert any("unavailable" in warning for warning in result["warnings"])


def _edge(source: str, target: str) -> dict:
    return {"source": source, "target": target, "imports": [f"pkg.{source} -> pkg.{target}"]}


def _edge_snapshots(**review: object) -> tuple[dict, dict]:
    """A base with one dependency and a head that adds ``Web -> Store``."""
    old, new = snapshot(3), snapshot(3)
    old["graph"]["edges"] = [_edge("Web", "Core")]
    new["graph"]["edges"] = [_edge("Web", "Core"), _edge("Web", "Store")]
    new["review"] = policy_config({"review": review})
    return old, new


def _edge_exception(target: str = "Web -> Store") -> dict:
    return {
        "metric": "component_edge",
        "target": target,
        "reason": "The page reads the store directly",
        "review": "PR #7",
    }


def test_new_dependency_is_reported_but_not_gated_by_default() -> None:
    old, new = _edge_snapshots()
    result = report(old, new)
    assert [(r["target"], r["status"]) for r in result["edges"]] == [("Web -> Store", "new")]
    assert not result["blocked"]


def test_enforced_new_dependency_blocks_until_an_exception_accepts_it() -> None:
    old, new = _edge_snapshots(enforce_new_edges=True)
    assert [r["target"] for r in report(old, new)["blocked"]] == ["Web -> Store"]
    # the Markdown report escapes the arrow, so repo-supplied names cannot inject markup
    rendered = render_report(report(old, new))
    assert "new dependency Web -&gt; Store (review; unaccepted)" in rendered
    assert '`target = "Web -> Store"`' in rendered  # verbatim, so it can be pasted

    new["review"]["exceptions"] = [_edge_exception()]
    assert not policy_errors(new["review"])
    result = report(old, new)
    assert not result["blocked"]
    assert result["edges"][0]["accepted"]


def test_dependency_present_at_base_is_never_a_finding() -> None:
    # The ratchet is relative: the total edge count is irrelevant, only what
    # this change adds. An unchanged graph has nothing to accept.
    _, new = _edge_snapshots(enforce_new_edges=True)
    result = report(deepcopy(new), new)
    assert result["edges"] == [] and not result["blocked"]


def test_removed_dependency_is_reported_and_its_exception_retired() -> None:
    new, old = _edge_snapshots(enforce_new_edges=True)  # reversed: head drops the edge
    old["review"], new["review"] = (
        new["review"],
        policy_config({"review": {"enforce_new_edges": True}, "exceptions": [_edge_exception()]}),
    )
    result = report(old, new)
    assert [(r["target"], r["status"]) for r in result["edges"]] == [("Web -> Store", "removed")]
    assert not result["blocked"]
    assert any("removing exception component_edge" in s for s in result["suggestions"])


def test_dependency_enforcement_needs_edge_detail_at_the_base() -> None:
    old, new = _edge_snapshots(enforce_new_edges=True)
    del old["graph"]["edges"]
    result = report(old, new)
    assert {"target": "baseline", "metric": "component_edge"} in result["blocked"]


def test_dependency_exception_takes_no_limit() -> None:
    config = policy_config({"exceptions": [{**_edge_exception(), "limit": 3}]})
    assert any("takes no limit" in e for e in policy_errors(config))


def test_exception_files_merge_with_inline_exceptions() -> None:
    inline = {
        "metric": "function_complexity",
        "target": "pkg.work",
        "limit": 18,
        "reason": "Cohesion",
        "review": "PR #42",
    }
    text = (
        'metric = "component_edge"\ntarget = "Web -> Store"\n'
        + 'reason = "The page reads the store directly"\nreview = "PR #7"\n'
    )
    arch = merge_exception_files({"exceptions": [inline]}, {"web-store.toml": text})

    config = policy_config(arch)
    assert not policy_errors(config)
    assert [e["target"] for e in config["exceptions"]] == ["pkg.work", "Web -> Store"]
    assert config["exceptions"][1]["file"] == "web-store.toml"


def test_merging_no_exception_files_leaves_the_architecture_untouched() -> None:
    arch = {"budgets": {"component_cycles": 0}}
    assert merge_exception_files(arch, {}) is arch


def test_unreadable_or_duplicate_exception_file_fails_validation() -> None:
    good = (
        'metric = "component_edge"\ntarget = "Web -> Store"\n'
        + 'reason = "Direct read"\nreview = "PR #7"\n'
    )
    arch = merge_exception_files({}, {"a.toml": good, "b.toml": good, "c.toml": "not = [toml"})
    errors = policy_errors(policy_config(arch))
    assert any("Duplicate exception" in e for e in errors)
    assert any("Unreadable exception file c.toml" in e for e in errors)


def test_blocked_report_names_each_finding_and_its_exception_file() -> None:
    rendered = render_report(report(snapshot(11), snapshot(18)))
    assert "#### Why this change is blocked" in rendered
    assert "`pkg.work` `function_complexity` is worsened at 18 (threshold 10)" in rendered
    assert '`metric = "function_complexity"`' in rendered
    assert "`limit = 18` or more" in rendered
    # a worsened finding is not a move, so the rename hint stays out of it
    assert "moved or renamed" not in rendered


def test_new_finding_guidance_explains_that_a_move_counts_as_new() -> None:
    old, new = snapshot(3), snapshot(18)
    new["review"] = policy_config({"review": {"enforce_new": True}})
    rendered = render_report(report(old, new))
    assert "is new at 18" in rendered
    assert "moved or renamed" in rendered


def test_unblocked_report_has_no_blocked_section() -> None:
    rendered = render_report(report(snapshot(11), snapshot(11)))
    assert "Why this change is blocked" not in rendered


def test_invariant_breach_guidance_never_offers_an_exception() -> None:
    old, new = snapshot(3), snapshot(3)
    new["review"] = policy_config(
        {"budgets": {"module_cycles": 0}, "policies": {"module_cycles": "invariant"}}
    )
    new["review"]["actuals"] = {"module_cycles": 1}
    rendered = render_report(report(old, new))
    assert "The repository breaks the invariant `module_cycles`" in rendered
    assert "architecture-exceptions" not in rendered.split("Why this change is blocked")[1]


def _budgeted(limit: int, actual: int | None, mode: str = "invariant") -> dict:
    """A snapshot with one budget, ``module_cycles``, and its measured count."""
    new = snapshot(3)
    new["review"] = policy_config(
        {"budgets": {"module_cycles": limit}, "policies": {"module_cycles": mode}}
    )
    if actual is not None:
        new["review"]["actuals"] = {"module_cycles": actual}
    return new


def test_a_budget_is_a_ratchet_held_at_the_measured_count() -> None:
    states = {actual: budget_state(actual, 3) for actual in (None, 0, 2, 3, 4)}

    assert states == {None: "unmeasured", 0: "slack", 2: "slack", 3: "held", 4: "breach"}
    assert budget_state(0, 0) == "held"


def test_lowering_a_budget_is_suggested_only_when_the_count_fell_below_it() -> None:
    held = report(snapshot(3), _budgeted(3, 3))
    slack = report(snapshot(3), _budgeted(3, 2))
    context = report(snapshot(3), _budgeted(3, 2, "context"))

    assert held["suggestions"] == []  # a ratchet at its count is where it belongs
    assert slack["suggestions"] == [
        "Review lowering budget module_cycles to 2: the count is below its limit of 3, "
        + "and a budget follows the count down."
    ]
    assert context["suggestions"] == []
    assert [row["state"] for row in slack["budgets"]] == ["slack"]


def test_a_removed_ceiling_says_what_replaced_it_and_blocks_nothing() -> None:
    new = snapshot(3)
    new["review"] = policy_config(
        {"budgets": {"max_module_lines": 950}, "policies": {"max_module_lines": "review"}}
    )

    result = report(snapshot(3), new)

    assert not policy_errors(new["review"])  # an older config still measures
    assert not result["blocked"]
    assert any(
        "max_module_lines was removed in kit 1.7.5" in w and "[review] module_lines" in w
        for w in result["warnings"]
    )
    assert not set(REMOVED_BUDGETS) & set(BUDGET_ACTUALS)


def test_a_count_an_older_kit_stored_for_a_removed_ceiling_is_ignored() -> None:
    new = snapshot(3)
    new["review"] = policy_config({"budgets": {"max_module_lines": 800}})
    new["review"]["actuals"] = {"max_module_lines": 595}  # as kit 1.7.4 measured it

    result = report(snapshot(3), new)

    assert result["suggestions"] == []  # never "lower it to 595"
    assert [(row["actual"], row["state"]) for row in result["budgets"]] == [(None, "unmeasured")]
    assert any("was removed in kit 1.7.5" in w for w in result["warnings"])


def test_a_removed_ceiling_declared_invariant_blocks_with_the_way_out() -> None:
    new = snapshot(3)
    new["review"] = policy_config(
        {"budgets": {"max_module_lines": 950}, "policies": {"max_module_lines": "invariant"}}
    )

    result = report(snapshot(3), new)

    # An invariant nothing measures any more must not pass silently.
    (blocked,) = result["blocked"]
    assert (blocked["target"], blocked["metric"]) == ("measurement", "max_module_lines")
    text = render_report(result)
    assert "delete it from [budgets] and [policies]" in text
    # Deleting it is a decision: the per-module rule blocks only where a gate is on.
    assert "It was declared an invariant, so it blocked." in text
    assert "enforce_new or enforce_worsened is on (here enforce_new is off" in text


def test_the_removal_note_follows_the_policy_of_the_rule_that_replaced_the_key() -> None:
    """The replacement is gated and accepts exceptions only under a review policy."""

    def note(replacement: str, key: str = "cross_component_edges") -> str:
        policies = {key: "invariant", REMOVED_BUDGETS[key]: replacement}
        return removed_budget_note(key, policy_config({"policies": policies})) or ""

    reviewed, pinned, shown = note("review"), note("invariant"), note("context")
    assert "blocks only where enforce_new_edges is on" in reviewed
    assert "docs/architecture-exceptions/ accepts one" in reviewed
    # An invariant replacement blocks whatever the gate, and takes no exception file.
    assert "[policies] component_edge is an invariant here" in pinned
    assert "every new dependency blocks, whatever the [review] gates" in pinned
    assert "Its replacement blocks too, whatever the gates" in pinned
    # A context replacement never blocks, gate or no gate.
    assert "[policies] component_edge is context here" in shown
    assert "Its replacement never blocks here, whatever the gates" in shown
    for text in (pinned, shown):
        assert "enforce_new_edges" not in text and EXCEPTIONS_DIR not in text
        assert "get an explicit decision first" in text
    assert "every one over its threshold blocks" in note("invariant", "max_module_lines")


def test_the_replacement_policy_decides_what_blocks_once_the_key_is_deleted() -> None:
    def blocked(replacement: str, gate: bool) -> list:
        new = snapshot(3)
        new["graph"]["edges"] = [{"source": "Api", "target": "Store", "imports": ["a -> b"]}]
        new["review"] = policy_config(
            {"policies": {"component_edge": replacement}, "review": {"enforce_new_edges": gate}}
        )
        return [row["target"] for row in report(snapshot(3), new)["blocked"]]

    assert blocked("invariant", gate=False) == ["Api -> Store"]
    assert blocked("context", gate=True) == []
    assert blocked("review", gate=False) == []
    assert blocked("review", gate=True) == ["Api -> Store"]


def test_deleting_a_removed_invariant_is_a_decision_not_a_clean_up() -> None:
    """A total that blocked is replaced by a per-entity rule that blocks only
    where its gate is on."""

    def head(architecture: dict) -> dict:
        new = snapshot(3)
        new["graph"]["edges"] = [{"source": "Api", "target": "Store", "imports": ["a -> b"]}]
        new["review"] = policy_config(architecture)
        return new

    pinned = {
        "budgets": {"cross_component_edges": 1},
        "policies": {"cross_component_edges": "invariant"},
    }
    base = snapshot(3)

    declared = report(base, head(pinned))
    text = render_report(declared)
    assert [row["metric"] for row in declared["blocked"]] == ["cross_component_edges"]
    assert "It was declared an invariant, so it blocked." in text
    assert "blocks only where enforce_new_edges is on (here enforce_new_edges is off)" in text
    assert "get an explicit decision first" in text
    # Deleted as if it were a clean-up: the new dependency is reported
    # and nothing blocks.
    deleted = report(base, head({}))
    assert [(e["target"], e["status"]) for e in deleted["edges"]] == [("Api -> Store", "new")]
    assert deleted["blocked"] == []
    # What keeps it blocking is the gate, and switching that on is somebody's decision.
    gated = report(base, head({"review": {"enforce_new_edges": True}}))
    assert [row["target"] for row in gated["blocked"]] == ["Api -> Store"]
    # A key that was only ever reviewed loses nothing, and its note says no such thing.
    reviewed = policy_config({"budgets": {"cross_component_edges": 1}})
    assert "invariant" not in (removed_budget_note("cross_component_edges", reviewed) or "")


def test_the_counts_review_judges_per_entity_are_no_longer_budgets() -> None:
    replaced_by = {
        "functions_over_10": "function_complexity",
        "functions_over_75_lines": "function_length",
        "modules_over_800_lines": "module_lines",
        "cross_component_edges": "component_edge",
    }
    new = snapshot(3)
    new["review"] = policy_config({"budgets": dict.fromkeys(replaced_by, 40)})
    new["review"]["actuals"] = dict.fromkeys(replaced_by, 12)  # as kit 1.9.0 measured them

    result = report(snapshot(3), new)
    warnings = "\n".join(result["warnings"])

    assert not policy_errors(new["review"])  # an older config still measures
    assert not result["blocked"] and result["suggestions"] == []  # never "lower it to 12"
    assert {row["state"] for row in result["budgets"]} == {"unmeasured"}
    for key, metric in replaced_by.items():
        assert f"Budget {key} was removed in kit 1.9.1" in warnings, key
        assert f"[review] {metric} judges each" in warnings, key
    assert "judges each new dependency in the pull request that adds it" in warnings
    # What is left has no per-entity check: nothing an exception file could name.
    assert set(BUDGET_ACTUALS) == {
        "complexity_p90",
        "component_cycles",
        "cross_component_module_edges",
        "cross_module_private_refs",
        "lint_suppressions",
        "module_cycles",
        "no_cover_pragmas",
        "skipped_tests",
        "tests_private_imports",
        "tier_skipping_edges",
        "type_ignores",
    }


SUPPRESSIONS = {
    "conditional_skips": 4,
    "lint_suppressions": 2,
    "no_cover_pragmas": 1,
    "skipped_tests": 0,
    "type_ignores": 7,
    "unreadable_files": 0,
    "modules": {},
    "test_files": {},
}


def _suppressing(budgets: dict[str, int], actuals: dict[str, int]) -> dict:
    new = snapshot(3)
    new["suppressions"] = dict(SUPPRESSIONS)
    new["review"] = policy_config({"budgets": budgets}) | {"actuals": actuals}
    return new


def test_each_suppression_count_is_a_budget_read_from_the_snapshot() -> None:
    measured = _suppressing({}, {})

    counts = {key: BUDGET_ACTUALS[key](measured) for key in SUPPRESSIONS if key in BUDGET_ACTUALS}

    # A skip that depends on the run is context: nothing ratchets it.
    assert counts == {
        "lint_suppressions": 2,
        "no_cover_pragmas": 1,
        "skipped_tests": 0,
        "type_ignores": 7,
    }
    assert "conditional_skips" not in BUDGET_ACTUALS


def test_a_repo_that_declares_no_suppression_budget_is_told_nothing() -> None:
    result = report(snapshot(3), _suppressing({}, {}))

    assert (result["budgets"], result["warnings"], result["suggestions"]) == ([], [], [])
    assert not result["blocked"]


def test_a_suppression_budget_is_a_review_ratchet_that_never_blocks_by_default() -> None:
    over = report(
        snapshot(3), _suppressing({"type_ignores": 5, "skipped_tests": 2}, {"type_ignores": 7})
    )
    rows = {row["key"]: (row["state"], row["policy"]) for row in over["budgets"]}

    assert rows["type_ignores"] == ("breach", "review")
    assert not over["blocked"]  # reported for review; only an invariant blocks
    # No actual: this language has no such count (C++ and type suppressions).
    assert rows["skipped_tests"] == ("unmeasured", "review")
    assert "Budget skipped_tests has no supported measurement." in over["warnings"]


def test_a_custom_threshold_warns_that_the_summary_counts_ignore_it() -> None:
    new = snapshot(3)
    new["review"] = policy_config({"review": {"function_complexity": 15}})

    custom = report(snapshot(3), new)["warnings"]
    default = report(snapshot(3), snapshot(3))["warnings"]

    assert custom == [
        "[review] function_complexity is 15, but the summary count functions_over_10 "
        + "and the trend charts still count at 10."
    ]
    assert default == []


_CODE_SPAN = re.compile(r"(`+) ?(.*?) ?\1")


def _pasted_exception(rendered: str) -> dict:
    """The TOML a contributor copies out of the guidance, as an exception table."""
    lines = [
        span
        for _, span in _CODE_SPAN.findall(rendered.split("Why this change is blocked")[1])
        if span.startswith(("metric = ", "target = ", "limit = "))
    ]
    return {**tomllib.loads("\n".join(lines)), "reason": "kept whole", "review": "PR #9"}


def test_copied_dependency_exception_accepts_the_finding() -> None:
    old, new = _edge_snapshots(enforce_new_edges=True)
    exception = _pasted_exception(render_report(report(old, new)))
    assert exception["target"] == "Web -> Store"
    new["review"]["exceptions"] = [exception]
    assert not policy_errors(new["review"])
    assert not report(old, new)["blocked"]


def test_copied_function_exception_accepts_the_finding_and_keeps_dunder_names() -> None:
    old, new = snapshot(3), snapshot(18)
    new["functions"] = {"pkg.Model.__init__": new["functions"].pop("pkg.work")}
    new["review"] = policy_config({"review": {"enforce_new": True}})
    rendered = render_report(report(old, new))
    assert "`pkg.Model.__init__`" in rendered  # a code span, so never bold "init"
    exception = _pasted_exception(rendered)
    assert exception == {**exception, "target": "pkg.Model.__init__", "limit": 18}
    new["review"]["exceptions"] = [exception]
    assert not policy_errors(new["review"])
    assert not report(old, new)["blocked"]


def test_code_span_outgrows_backticks_in_a_name() -> None:
    old, new = snapshot(3), snapshot(18)
    new["functions"] = {"pkg.`odd`": new["functions"].pop("pkg.work")}
    new["review"] = policy_config({"review": {"enforce_new": True}})
    rendered = render_report(report(old, new))
    assert '``target = "pkg.`odd`"``' in rendered


def test_invariant_function_gets_no_exception_or_rename_hint() -> None:
    old, new = snapshot(3), snapshot(18)
    new["review"] = policy_config(
        {"review": {"enforce_new": True}, "policies": {"function_complexity": "invariant"}}
    )
    rendered = render_report(report(old, new))
    blocked = rendered.split("Why this change is blocked")[1]
    assert "`pkg.work` breaks the invariant `function_complexity`" in blocked
    assert "moved or renamed" not in blocked
    assert "architecture-exceptions" not in blocked


def test_classifying_a_domain_module_keeps_revisions_comparable() -> None:
    old, new = snapshot(11), snapshot(18)
    old["measurement"]["scope"]["domain"] = {"include_modules": ["pkg.models"]}
    new["measurement"]["scope"]["domain"] = {"include_modules": ["pkg.models", "pkg.findings"]}
    result = report(old, new)
    assert result["violations"][0]["status"] == "worsened"  # still judged, not "unverified"
    assert {"target": "baseline", "metric": "comparability"} not in result["blocked"]


def test_a_different_source_root_still_breaks_comparability() -> None:
    old, new = snapshot(11), snapshot(18)
    new["measurement"]["scope"] = {**new["measurement"]["scope"], "source_root": "src/other"}
    assert report(old, new)["violations"][0]["status"] == "unverified"


# --- shape: what a change added that no size threshold sees ------------------ #
def _shaped(functions: dict, modules: dict | None = None) -> dict:
    """A measured snapshot with shape detail: ``functions`` and ``modules`` as given."""
    result = snapshot()
    result["review"] = policy_config({"review": {"enforce_new": True, "enforce_worsened": True}})
    result["functions"] = {
        name: {"complexity": 3, "length": 10, "path": "src/pkg.py", "params": 1, **stats}
        for name, stats in functions.items()
    }
    result["modules"] = modules or {}
    result["shape"] = {}
    return result


def _helper(caller: str, **stats: int) -> dict:
    return {"callers": 1, "caller": caller, **stats}


def test_a_split_that_resolves_a_finding_shows_where_the_code_went() -> None:
    old = _shaped({"pkg.work": {"length": 90, "callers": 2}})
    new = _shaped(
        {
            "pkg.work": {"length": 30, "callers": 2},
            "pkg._load": _helper("pkg.work", params=2),
            "pkg._check": _helper("pkg.work", params=7),
            "pkg._check_one": _helper("pkg._check"),  # reached through another new helper
        }
    )

    result = report(old, new)
    text = render_report(result)

    assert [(row["status"], row["after"]) for row in result["violations"]] == [("resolved", 30)]
    (relieved,) = result["shape"]["relieved"]
    assert relieved["target"] == "pkg.work"
    assert relieved["added"] == ["pkg._check", "pkg._check_one", "pkg._load"]
    assert "#### What this change adds" in text
    assert (
        "function_length went from 90 to 30, and 3 new functions are called only " + "from it"
        in text
    )
    assert "the number moved and the design did not" in text
    assert "Longest parameter list among the 3 new functions: 7, on `pkg._check`." in text
    assert "Also new" not in text  # every helper is already named with its finding
    assert not result["blocked"]


def _nested(**stats: int) -> dict:
    """A function defined inside another: nothing counts its callers."""
    return {"module": "pkg", **stats}


def test_lines_moved_into_functions_defined_inside_the_target_are_shown_too() -> None:
    old = _shaped({"pkg.work": {"length": 90, "callers": 2, "module": "pkg"}})
    new = _shaped(
        {
            "pkg.work": {"length": 30, "callers": 2, "module": "pkg"},
            "pkg.work.first_half": _nested(),
            "pkg.work.Local.second_half": _nested(),  # a method of a local class
        }
    )

    result = report(old, new)
    text = render_report(result)

    assert [(row["status"], row["after"]) for row in result["violations"]] == [("resolved", 30)]
    (relieved,) = result["shape"]["relieved"]
    assert relieved["added"] == ["pkg.work.Local.second_half", "pkg.work.first_half"]
    assert result["shape"]["single_caller"] == []  # a nested function is not a counted helper
    assert "function_length went from 90 to 30, and 2 new functions are defined inside it" in text


def test_helpers_called_from_the_target_and_defined_inside_it_are_one_line() -> None:
    old = _shaped({"pkg.work": {"length": 90, "callers": 2, "module": "pkg"}})
    new = _shaped(
        {
            "pkg.work": {"length": 30, "callers": 2, "module": "pkg"},
            "pkg.work.inner": _nested(),
            "pkg._load": {**_helper("pkg.work.inner"), "module": "pkg"},
        }
    )

    text = render_report(report(old, new))

    assert (
        "2 new functions are called only from it or defined inside it: "
        + "`pkg._load`, `pkg.work.inner`"
        in text
    )


def test_a_method_or_a_function_nested_in_a_function_that_stayed_is_not_paired() -> None:
    old = _shaped(
        {
            "pkg.work": {"length": 90, "callers": 2, "module": "pkg"},
            "pkg.other": {"callers": 2, "module": "pkg"},
        }
    )
    new = _shaped(
        {
            "pkg.work": {"length": 30, "callers": 2, "module": "pkg"},
            "pkg.other": {"callers": 2, "module": "pkg"},
            "pkg.other.inner": _nested(),  # its function's finding stayed
            "pkg.Store.save": _nested(),  # a method: its class is not a function
            # A module named as the function is: nothing in it is inside the function.
            "pkg.work.fresh": {"module": "pkg.work"},
        }
    )

    result = report(old, new)

    assert result["shape"]["relieved"] == []
    assert "What this change adds" not in render_report(result)


def test_a_change_that_adds_no_helper_gets_no_context_section() -> None:
    old = _shaped({"pkg.work": {"callers": 2}})
    new = _shaped({"pkg.work": {"callers": 2}, "pkg.also": {"callers": 3, "params": 9}})

    result = report(old, new)

    assert result["shape"]["new_functions"] == 1
    assert not result["shape"]["single_caller"] and not result["shape"]["relieved"]
    assert "What this change adds" not in render_report(result)
    assert "What this change adds" not in render_report(report(old, old))


def test_new_helpers_with_no_finding_behind_them_are_one_line() -> None:
    old = _shaped({"pkg.work": {"callers": 2}})
    new = _shaped(
        {
            "pkg.work": {"callers": 2},
            "pkg._step": _helper("pkg.work"),
            "pkg.Store.save": {"forwards": True},
        },
        {"pkg.extra": {"importers": 1, "importer": "pkg.main"}, "pkg.shared": {"importers": 4}},
    )

    result = report(old, new)
    text = render_report(result)

    assert result["shape"]["relieved"] == []
    assert (
        "- New: 1 function with one caller (`pkg._step`); 1 function that only passes "
        + "arguments on to another call (`pkg.Store.save`); 1 module imported by "
        + "one other module (`pkg.extra`)."
    ) in text
    assert "Imagine deleting" not in text
    assert "pkg.shared" not in text  # four importers: nothing to say


def test_a_module_split_into_one_only_it_imports_is_shown_with_its_finding() -> None:
    old = _shaped({}, {"pkg.big": {"lines": 900, "importers": 3}})
    new = _shaped(
        {},
        {
            "pkg.big": {"lines": 500, "importers": 3},
            "pkg.big_helpers": {"lines": 400, "importers": 1, "importer": "pkg.big"},
        },
    )

    result = report(old, new)

    assert result["shape"]["relieved"][0]["added"] == ["pkg.big_helpers"]
    text = render_report(result)
    assert (
        "- `pkg.big`: module_lines went from 900 to 500, and 1 new module is "
        + "imported only from it: `pkg.big_helpers`.\n"
    ) in text
    assert text.count("Imagine deleting each one") == 1  # said once, not per finding


def test_shape_is_context_that_never_blocks_and_can_never_be_a_budget() -> None:
    old = _shaped({"pkg.work": {"callers": 2}})
    new = _shaped(
        {"pkg.work": {"callers": 2}, **{f"pkg._h{i:02}": _helper("pkg.work") for i in range(15)}}
    )

    result = report(old, new)

    assert len(result["shape"]["single_caller"]) == 15 and not result["blocked"]
    assert "`pkg._h07` and 7 more" in render_report(result)  # eight named, the rest counted
    shape_counts = {"single_caller_functions", "forwarding_functions", "single_importer_modules"}
    assert not shape_counts & set(BUDGET_ACTUALS)
    assert any(
        "single_caller_functions has no supported measurement" in warning
        for warning in report(
            old, {**new, "review": policy_config({"budgets": {"single_caller_functions": 0}})}
        )["warnings"]
    )


def test_no_shape_is_inferred_from_a_snapshot_that_has_none() -> None:
    old = _shaped({"pkg.work": {"callers": 2}})
    new = _shaped({"pkg.work": {"callers": 2}, "pkg._step": _helper("pkg.work")})
    del new["shape"]

    assert shape_changes(old, new) == {
        "new_functions": 0,
        "single_caller": [],
        "forwarding": [],
        "single_importer": [],
        "widest": None,
        "relieved": [],
    }
    assert "What this change adds" not in render_report(report(old, new))


def test_nothing_is_called_new_unless_the_base_lists_what_it_had() -> None:
    modules = {"pkg.lone": {"importers": 1, "importer": "pkg.main"}}
    old = _shaped({"pkg.work": {"callers": 2}}, modules)
    new = _shaped({"pkg.work": {"callers": 2}, "pkg._step": _helper("pkg.work")}, modules)

    # A base that lists functions but no modules: pkg.lone is not new, only unlisted.
    del old["modules"]
    partial = shape_changes(old, new)
    assert [row["target"] for row in partial["single_caller"]] == ["pkg._step"]
    assert partial["single_importer"] == []
    # A different source root is a different thing measured: no additions are claimed.
    moved = deepcopy(new)
    moved["measurement"]["scope"] = {"source_root": "lib/pkg"}
    assert shape_changes(_shaped({}, {}), moved)["new_functions"] == 0
    assert shape_changes(_shaped({}, {}), moved)["single_importer"] == []


# --- [seams.modules]: a module that spans several files ----------------------- #
def _seams(table: object) -> dict:
    return policy_config({"seams": table})


def test_a_declared_module_holds_its_files_and_everything_under_a_package() -> None:
    declared = {"search": ["pkg.search", "pkg._search_index"], "store": ["pkg.store"]}

    assert seam_module_of("pkg.search", declared) == "search"
    assert seam_module_of("pkg.search.rank", declared) == "search"  # under the package
    assert seam_module_of("pkg._search_index", declared) == "search"
    assert (
        seam_module_of("pkg.searching", declared) is None
    )  # a prefix of the name, not of the path
    assert seam_module_of("pkg.other", declared) is None
    assert seam_module_of("pkg.search", {}) is None
    assert seam_module_of("pkg.search", {"bad": "pkg.search"}) is None  # malformed: not a list


def test_a_valid_seams_table_is_no_policy_error() -> None:
    config = _seams({"modules": {"search": ["pkg.search", "pkg._index"], "store": ["pkg.store"]}})

    assert config["seam_modules"] == {
        "search": ["pkg.search", "pkg._index"],
        "store": ["pkg.store"],
    }
    assert policy_errors(config) == []
    assert policy_errors(policy_config({})) == []  # no [seams] at all


def test_a_file_claimed_by_two_declared_modules_is_an_error_that_names_both() -> None:
    same = _seams({"modules": {"a": ["pkg.search"], "b": ["pkg.search"]}})
    nested = _seams({"modules": {"a": ["pkg.search"], "b": ["pkg.search.rank"]}})

    assert policy_errors(same) == ["pkg.search is in two [seams.modules] entries: a and b"]
    assert policy_errors(nested) == ["pkg.search.rank is in two [seams.modules] entries: a and b"]
    # The same file twice in one module is clumsy, not a conflict.
    assert policy_errors(_seams({"modules": {"a": ["pkg.search", "pkg.search.rank"]}})) == []


def test_a_malformed_seams_table_says_what_is_wrong() -> None:
    assert policy_errors(_seams({"module": {}})) == ["Unknown [seams] settings: ['module']"]
    assert policy_errors(_seams({"modules": ["pkg.a"]})) == [
        "[seams.modules] must be a table: name = [dotted module names]"
    ]
    for entry in ("pkg.a", [], ["pkg.a", 3], [""]):
        assert policy_errors(_seams({"modules": {"search": entry}})) == [
            "[seams.modules] search must list its files as dotted module names"
        ], entry
    assert policy_errors(_seams("on")) == ["Unknown [seams] settings: ['']"]


def test_a_module_must_be_named_as_a_dotted_name_not_a_path() -> None:
    for wrong in ("mini/store.py", "mini..store", ".mini", "mini.store.py ", "mini-store"):
        errors = policy_errors(_seams({"modules": {"rows": ["mini.core", wrong]}}))
        assert errors == [
            f"[seams.modules] rows: {wrong!r} is not a dotted module name "
            + "(write pkg.module, not a file path)"
        ], wrong
    # Well formed but absent is not a policy error: the measurement
    # reports it as a warning.
    assert policy_errors(_seams({"modules": {"rows": ["mini.core", "mini._missing"]}})) == []


def test_declaring_a_module_shows_in_the_report_as_a_configuration_change() -> None:
    old, new = snapshot(), snapshot()
    new["review"] = policy_config({"seams": {"modules": {"search": ["pkg.search", "pkg._index"]}}})
    new["seams"] = {"module_errors": ["[seams.modules] search: pkg._index matches no source file"]}

    result = report(old, new)

    assert {
        "key": "seam_modules",
        "before": {},
        "after": {"search": ["pkg.search", "pkg._index"]},
    } in (result["configuration"])
    assert "[seams.modules] search: pkg._index matches no source file" in result["warnings"]
    assert "Policy/configuration seam_modules" in render_report(result)
    # A base measured before the setting existed declares none: no change to report.
    del old["review"]["seam_modules"]
    assert "seam_modules" not in [row["key"] for row in report(old, snapshot())["configuration"]]
