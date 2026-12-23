"""Enforce the accepted architecture budgets in docs/architecture.toml.

A breach requires a design decision, not necessarily a refactor. Architectural
invariants require an explicit architecture revision to change; review
thresholds can be adjusted when keeping cohesive code together is clearer.
See AGENTS.md for the policy and document adjustments in the same PR.
"""

from __future__ import annotations

import pytest
from scripts.quality import (
    policy_config,
    policy_errors,
    policy_mode,
    removed_budget_note,
    violations,
)

from tests.guardrail import _metrics_toolkit as mt
from tests.guardrail._common import load_architecture

_BUDGETS: dict[str, int] = load_architecture().get("budgets", {})


@pytest.fixture(scope="module")
def metrics() -> dict:
    return mt.compute_metrics()


def test_budgets_are_declared() -> None:
    assert _BUDGETS, "docs/architecture.toml is missing its [budgets] section"


def test_budget_keys_are_known(metrics: dict) -> None:
    """A typo in a budget key must fail loudly, not silently disable the ratchet."""
    config = policy_config(load_architecture())
    removed = [note for key in _BUDGETS if (note := removed_budget_note(key, config))]
    assert not removed, "\n".join(removed)
    unknown = [key for key in _BUDGETS if not _is_known(metrics, key)]
    assert not unknown, (
        f"Unknown [budgets] keys in docs/architecture.toml: {unknown}. "
        + "Known keys are defined in scripts/quality.py::BUDGET_ACTUALS."
    )


def _is_known(metrics: dict, key: str) -> bool:
    try:
        mt.budget_actual(metrics, key)
    except KeyError:
        return False
    return True


@pytest.mark.parametrize("key", sorted(_BUDGETS))
def test_budgets_hold(metrics: dict, key: str) -> None:
    if removed_budget_note(key):
        return  # test_budget_keys_are_known says what to do about it
    actual = mt.budget_actual(metrics, key)
    budget = _BUDGETS[key]
    config = policy_config(load_architecture())
    if policy_mode(config, key) != "invariant":
        return  # review/context budgets are reported, not hard gates
    assert key in metrics["review"]["actuals"], f"Invariant {key} is unsupported for this language"
    assert actual <= budget, (
        f"Architecture budget breached: {key} = {actual}, budget = {budget}.\n"
        + "This budget is an architectural invariant: preserve the rule, or revise\n"
        + "it in docs/architecture.toml [budgets] in this PR and explain the\n"
        + "architecture change there. Do not split files or extract helpers solely\n"
        + "to satisfy a number. This run wrote .guardrail/metrics.md, which explains\n"
        + "each metric; see tests/guardrail/AGENTS.md. CI enforces the accepted\n"
        + "configuration."
    )


def test_policy_configuration(metrics: dict) -> None:
    assert not policy_errors(metrics["review"]), "\n".join(policy_errors(metrics["review"]))


def test_declared_multi_file_modules_name_real_files(metrics: dict) -> None:
    """A ``[seams.modules]`` entry that matches no file exempts
    nothing: fix the name."""
    errors = metrics["seams"]["module_errors"]
    assert not errors, "\n".join(errors)


def test_entity_invariants(metrics: dict) -> None:
    broken = [r for r in violations(metrics) if r["policy"] == "invariant"]
    assert not broken, f"Architectural invariants breached: {broken}"
