"""REQ-545 tests for the agent_orchestrator routing predicate + flag safety.

The full async generic-grounding branch is exercised by the live validation
gate (like the REQ-542 branch); these cover the pure routing decision and the
flag-default-off safety invariant.
"""
from __future__ import annotations

from backend import agent_orchestrator as ao


def test_generic_flag_defaults_off():
    # Default OFF -> prod/REQ-542 path unchanged until explicitly enabled.
    assert ao.GENERIC_GROUNDING_ENABLED is False


def test_use_generic_grounding_routing(monkeypatch):
    # Flag OFF: never routes to generic, regardless of step text.
    monkeypatch.setattr(ao, "GENERIC_GROUNDING_ENABLED", False)
    assert ao._use_generic_grounding("type_text", "Your answer") is False
    assert ao._use_generic_grounding("click", "the Rarely checkbox in the DCA row of the matrix") is False

    # Flag ON.
    monkeypatch.setattr(ao, "GENERIC_GROUNDING_ENABLED", True)
    # type_text always routes to generic (step-11 was the legacy-loop failure).
    assert ao._use_generic_grounding("type_text", "type your answer") is True
    assert ao._use_generic_grounding("type_text", "") is True
    # click routes to generic ONLY for genuine matrix-CELL semantics.
    assert ao._use_generic_grounding(
        "click", 'the "Rarely" checkbox in the "BCSQLS" row of the familiarity matrix') is True
    assert ao._use_generic_grounding("click", "select the option in column 4") is True
    # layout "row" prose (step 3) must NOT route to generic.
    assert ao._use_generic_grounding(
        "click", "Click the Clear form link, located in a navigation row that also contains Next") is False
    assert ao._use_generic_grounding("click", "Click Next in the bottom row") is False
    # simple CTA clicks stay on the proven REQ-542 path.
    assert ao._use_generic_grounding("click", "Click the Submit button") is False
    assert ao._use_generic_grounding("click", "Clear form") is False
    assert ao._use_generic_grounding("click", "") is False
    # other tools never use generic.
    assert ao._use_generic_grounding("scroll", "in the grid") is False


def test_generic_and_grid_predicates_are_independent(monkeypatch):
    # With BOTH flags on, a matrix click is generic-eligible; the loop must
    # check generic FIRST (wired in the async branch) so it doesn't also take
    # the grid path. Here we just assert both predicates report as designed.
    monkeypatch.setattr(ao, "GENERIC_GROUNDING_ENABLED", True)
    monkeypatch.setattr(ao, "GRID_GROUNDING_ENABLED", True)
    assert ao._use_generic_grounding("click", "Rarely in the grid") is True
    assert ao._use_grid_grounding("click") is True  # generic must win at the call site
