"""Semantic policy regression tests shared with installed kits."""

from __future__ import annotations

import re
import tomllib
from copy import deepcopy

from scripts.quality import (
    merge_exception_files,
    policy_config,
    policy_errors,
    render_report,
    report,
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
