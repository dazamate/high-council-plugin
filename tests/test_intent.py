"""Tests for Tier 2 mid-chat design/fix intent classifier (high_council.core.intent)."""
from __future__ import annotations

from high_council.core.intent import classify_turn_intent


def test_intent_classifier_detects_design_and_excludes_trivial_requests() -> None:
    r_spec = classify_turn_intent("Please draft a specification for our new OAuth authentication service.")
    assert r_spec["is_design_intent"] is True
    assert r_spec["kind"] == "spec"

    r_plan = classify_turn_intent("Create a step-by-step migration plan for the database schema change.")
    assert r_plan["is_design_intent"] is True
    assert r_plan["kind"] == "plan"

    r_fix = classify_turn_intent("Let's analyze the root cause of the race condition in our worker pool.")
    assert r_fix["is_design_intent"] is True
    assert r_fix["kind"] == "fix_design"

    # Trivial / excluded prompts do NOT trigger
    assert classify_turn_intent("Fix typos in README.md")["is_design_intent"] is False
    assert classify_turn_intent("What does this function do?")["is_design_intent"] is False
    assert classify_turn_intent("hi")["is_design_intent"] is False
