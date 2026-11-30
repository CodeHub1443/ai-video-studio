"""Public surface of ``studio.domain`` and the docstrings that had drifted (DOC-6, T-7)."""

from __future__ import annotations

from pathlib import Path

import studio.domain as domain

DOMAIN_DIR = Path(__file__).resolve().parents[2] / "src" / "studio" / "domain"

PART_TWO_NAMES = {
    # approvals
    "approval_valid_at",
    "check_adapted_keys",
    # slots
    "FPS_MATCH_TOLERANCE",
    "Cardinality",
    "Slot",
    "SlotBinder",
    "SlotBinding",
    "SlotBindingState",
    "SlotConstraints",
    "SlotDirection",
    "SlotLink",
    "SlotLinkRelation",
    "SlotOwnerKind",
    "SlotState",
    "check_slot_readiness",
    "check_slot_structure",
    "slot_compatibility",
    "stale_continuity_bindings",
    # invalidation
    "CREATIVE_CHANGES",
    "INVALIDATION_MATRIX",
    "ApprovalTarget",
    "ChangeKind",
    "Effect",
    "IdentityView",
    "advisory_reasons",
    "classify_changes",
    "shot_state_after_apply",
    "stale_reasons",
}

STALE_PHRASES = (
    "a later milestone), object-store",
    "who may approve what) are intentionally absent",
    "(seeds, sizes)",
    "the approved/rejected subject was superseded",
    "the selected take is approved",
    "first authorized test run",
    "selected_take_id",
    "spec_hash",
)


def test_all_is_unique_and_resolvable() -> None:
    assert len(domain.__all__) == len(set(domain.__all__))
    for name in domain.__all__:
        assert hasattr(domain, name), name


def test_the_new_names_are_exported() -> None:
    assert PART_TWO_NAMES <= set(domain.__all__)


def test_stale_wording_is_gone() -> None:
    found = [
        f"{path.name}: {phrase}"
        for path in sorted(DOMAIN_DIR.glob("*.py"))
        for phrase in STALE_PHRASES
        if phrase in path.read_text(encoding="utf-8")
    ]
    assert found == []
