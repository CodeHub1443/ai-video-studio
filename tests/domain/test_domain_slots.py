"""Slots and slot bindings (UD-1, design section A): structure, readiness, continuity and the shot rule."""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import UTC, datetime
from typing import Any

import pytest

from studio.domain.assets import (
    Asset,
    AssetRef,
    AssetVersion,
    LineageEdge,
    LineageRelation,
    MediaMetadata,
    ObjectRef,
    Provenance,
    ProvenanceOrigin,
)
from studio.domain.errors import DomainValidationError, InvalidTransition
from studio.domain.fingerprint import Fingerprint, FingerprintKind
from studio.domain.ids import ApprovalId, AttemptId, JobId
from studio.domain.production import CreativeSpec, Project, Rational, Scene, Shot, Take
from studio.domain.recovery import AttemptInitiator, RecoveryPolicySnapshot
from studio.domain.slots import (
    FPS_MATCH_TOLERANCE,
    Cardinality,
    Slot,
    SlotBinder,
    SlotBinding,
    SlotConstraints,
    SlotDirection,
    SlotLink,
    SlotLinkRelation,
    SlotOwnerKind,
    SlotState,
    check_slot_readiness,
    slot_compatibility,
    stale_continuity_bindings,
)
from studio.domain.states import (
    SLOT_BINDING_TRANSITIONS,
    ApprovalState,
    AssetState,
    AttemptState,
    JobState,
    ShotState,
    SlotBindingState,
    TakeState,
)
from studio.domain.validation import DomainSnapshot, validate_snapshot
from studio.domain.vocab import MediaType, Operation
from studio.domain.workflow import (
    Approval,
    ApprovalPurpose,
    ApprovalSubject,
    ApprovalSubjectKind,
    Attempt,
    Job,
    TaskSpec,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
IDENT = Fingerprint(kind=FingerprintKind.CREATIVE_IDENTITY, digest="aa" * 32)
TASKFP = Fingerprint(kind=FingerprintKind.TASK_FINGERPRINT, digest="bb" * 32)
OUTPUT, INPUT, MEMBER = SlotDirection.OUTPUT, SlotDirection.INPUT, SlotDirection.MEMBER
MANY = Cardinality.ORDERED_MANY
ACTIVE, SUPERSEDED, WITHDRAWN = (
    SlotBindingState.ACTIVE,
    SlotBindingState.SUPERSEDED,
    SlotBindingState.WITHDRAWN,
)


def sha(name: str) -> str:
    return f"{sum(name.encode()):064x}"


def _code(excinfo: pytest.ExceptionInfo[DomainValidationError]) -> str:
    return excinfo.value.issues[0].code


# ---------------------------------------------------------------- builders


def shot(shot_id: str = "shot_1", ordinal: int = 1, **kw: Any) -> Shot:
    base: dict[str, Any] = {
        "shot_id": shot_id,
        "scene_id": "scene_1",
        "ordinal": ordinal,
        "title": "Shot",
        "creative": CreativeSpec(operation=Operation.I2V),
    }
    base.update(kw)
    return Shot(**base)


def slot(slot_id: str = "slot_out", **kw: Any) -> Slot:
    base: dict[str, Any] = {
        "slot_id": slot_id,
        "project_id": "proj_1",
        "owner_kind": SlotOwnerKind.SHOT,
        "owner_id": "shot_1",
        "role": "main",
        "direction": OUTPUT,
        "media_type": MediaType.VIDEO,
        "required": True,
    }
    base.update(kw)
    return Slot(**base)


def start_frame(slot_id: str = "slot_in", owner_id: str = "shot_1", **kw: Any) -> Slot:
    base: dict[str, Any] = {
        "owner_id": owner_id,
        "role": "start_frame",
        "direction": INPUT,
        "media_type": MediaType.IMAGE,
    }
    base.update(kw)
    return slot(slot_id, **base)


def binding(binding_id: str = "sb_1", version: str = "ver_1", **kw: Any) -> SlotBinding:
    base: dict[str, Any] = {
        "slot_binding_id": binding_id,
        "slot_id": "slot_out",
        "sequence": 1,
        "version_id": version,
        "sha256": sha(version),
        "bound_by": SlotBinder.HUMAN,
        "bound_by_name": "ada",
        "bound_at": T0,
    }
    base.update(kw)
    return SlotBinding(**base)


def asset(version: str, media_type: MediaType = MediaType.VIDEO) -> Asset:
    base: dict[str, Any] = {
        "asset_id": f"asset_{version}",
        "project_id": "proj_1",
        "media_type": media_type,
        "name": version,
    }
    return Asset(**base)


def version(name: str = "ver_1", provenance: Provenance | None = None, **kw: Any) -> AssetVersion:
    base: dict[str, Any] = {
        "version_id": name,
        "asset_id": f"asset_{name}",
        "version_number": 1,
        "state": AssetState.AVAILABLE,
        "object_ref": ObjectRef(sha256=sha(name), size_bytes=1),
        "provenance": provenance
        or Provenance(origin=ProvenanceOrigin.IMPORTED, source_description="disk"),
    }
    base.update(kw)
    return AssetVersion(**base)


def media(*names: str, media_type: MediaType = MediaType.VIDEO) -> dict[str, tuple[Any, ...]]:
    """Imported versions, each with its own asset."""
    return {
        "assets": tuple(asset(n, media_type) for n in names),
        "asset_versions": tuple(version(n) for n in names),
    }


def selection(
    binding_id: str = "sb_1",
    approval_id: str = "apv_sel",
    state: ApprovalState = ApprovalState.APPROVED,
) -> Approval:
    base: dict[str, Any] = {
        "approval_id": approval_id,
        "subject": ApprovalSubject(kind=ApprovalSubjectKind.SLOT_BINDING, subject_id=binding_id),
        "purpose": ApprovalPurpose.SELECTION,
        "state": state,
    }
    if state is not ApprovalState.PENDING:
        base.update(decided_by="ada", decided_at=T0)
    if state is ApprovalState.STALE:
        base.update(stale_at=T0, stale_reason="changed")
    return Approval(**base)


def review(take_id: str = "take_1") -> Approval:
    base: dict[str, Any] = {
        "approval_id": "apv_review",
        "subject": ApprovalSubject(kind=ApprovalSubjectKind.TAKE, subject_id=take_id),
        "purpose": ApprovalPurpose.CONTENT_REVIEW,
        "state": ApprovalState.APPROVED,
        "decided_by": "ada",
        "decided_at": T0,
    }
    return Approval(**base)


def produced(
    state: TakeState = TakeState.PRODUCED, shot_id: str = "shot_1", name: str = "ver_1"
) -> dict[str, tuple[Any, ...]]:
    """A take of ``shot_id`` whose succeeded job produced the video version ``name``."""
    take: dict[str, Any] = {
        "take_id": "take_1",
        "shot_id": shot_id,
        "number": 1,
        "identity_hash": IDENT,
        "task_fingerprint": TASKFP,
        "seed": 1,
        "state": state,
        "output_version_ids": (name,),
    }
    job: dict[str, Any] = {
        "job_id": "job_1",
        "project_id": "proj_1",
        "take_id": "take_1",
        "task": TaskSpec(creative=CreativeSpec(operation=Operation.I2V, binding_id="c.v", seed=1)),
        "state": JobState.SUCCEEDED,
        "identity_hash": IDENT,
        "task_fingerprint": TASKFP,
        "recovery_policy": RecoveryPolicySnapshot.no_automatic_recovery(),
    }
    provenance = Provenance(
        origin=ProvenanceOrigin.GENERATED,
        binding_id="c.v",
        job_id=JobId("job_1"),
        attempt_id=AttemptId("att_1"),
    )
    return {
        "takes": (Take(**take),),
        "jobs": (Job(**job),),
        "attempts": (succeeded("att_1", "job_1", name),),
        "assets": (asset(name),),
        "asset_versions": (version(name, provenance),),
    }


def succeeded(attempt_id: str, job_id: str, *outputs: str) -> Attempt:
    base: dict[str, Any] = {
        "attempt_id": attempt_id,
        "job_id": job_id,
        "number": 1,
        "initiated_by": AttemptInitiator.AUTOMATIC,
        "state": AttemptState.SUCCEEDED,
        "output_version_ids": outputs,
        "started_at": T0,
        "finished_at": T0,
    }
    return Attempt(**base)


def snap(**parts: Any) -> DomainSnapshot:
    project: dict[str, Any] = {"project_id": "proj_1", "slug": "p", "title": "T"}
    scene: dict[str, Any] = {
        "scene_id": "scene_1",
        "project_id": "proj_1",
        "ordinal": 1,
        "title": "S",
    }
    base: dict[str, Any] = {
        "project": Project(**project),
        "scenes": (Scene(**scene),),
        "shots": (shot(),),
        "slots": (slot(),),
    }
    base.update(parts)
    return DomainSnapshot(**base)


def codes(**parts: Any) -> list[str]:
    return [i.code for i in validate_snapshot(snap(**parts))]


# ---------------------------------------------------------------- constructors and the table


@pytest.mark.parametrize(
    "kw",
    [
        {"min_width": 0},
        {"max_height": True},
        {"min_width": 10, "max_width": 9},
        {"min_duration_ms": 10, "max_duration_ms": 9},
        {"needs_audio": 1},
    ],
)
def test_constraint_values_are_checked(kw: dict[str, Any]) -> None:
    with pytest.raises(DomainValidationError) as err:
        SlotConstraints(**kw)
    assert _code(err) == "slot.constraints"


def test_constraint_ratios_are_reduced_rationals() -> None:
    constraints = SlotConstraints(aspect="32/18", fps="24000/1001")  # type: ignore[arg-type]
    assert constraints.aspect == Rational(16, 9)
    assert constraints.fps == Rational(24000, 1001)


def test_max_items_is_only_for_ordered_many() -> None:
    assert slot(cardinality=MANY, max_items=3).max_items == 3
    rejected: tuple[dict[str, Any], ...] = ({"max_items": 3}, {"cardinality": MANY, "max_items": 0})
    for kw in rejected:
        with pytest.raises(DomainValidationError) as err:
            slot(**kw)
        assert _code(err) == "slot.max_items"


def test_slot_owner_kinds_and_cardinalities_are_the_agreed_ones() -> None:
    assert {k.value for k in SlotOwnerKind} == {"project", "scene", "shot"}  # no deliverable yet
    assert {c.value for c in Cardinality} == {"one", "ordered_many"}
    assert {f.name for f in fields(Slot)} >= {"requires_selection_approval", "constraints", "state"}


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"sequence": 0}, "slot_binding.sequence"),
        ({"position": 0}, "slot_binding.position"),
        ({"bound_by": SlotBinder.WORKFLOW}, "slot_binding.binder"),
        ({"bound_at": datetime(2026, 1, 1)}, "time.naive"),
        ({"bound_by_name": " "}, "text.empty"),
        ({"supersedes_slot_binding_id": "sb_1"}, "slot_binding.self"),
        ({"upstream_slot_binding_id": "sb_1"}, "slot_binding.self"),
        ({"sha256": "x"}, "sha256.invalid"),
    ],
)
def test_binding_constructor_rules(kw: dict[str, Any], code: str) -> None:
    with pytest.raises(DomainValidationError) as err:
        binding(**kw)
    assert _code(err) == code


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("owner_kind", "shot"),
        ("direction", "output"),
        ("media_type", "video"),
        ("cardinality", "ordered_many"),
        ("state", "active"),
    ],
)
def test_slot_enum_fields_are_enum_members(name: str, raw: str) -> None:
    kw: dict[str, Any] = {name: raw}
    with pytest.raises(DomainValidationError) as err:
        slot(**kw)
    assert _code(err) == f"slot.{name}"


@pytest.mark.parametrize(
    ("name", "raw"), [("bound_by", "workflow"), ("bound_by", "human"), ("state", "active")]
)
def test_binding_enum_fields_are_enum_members(name: str, raw: str) -> None:
    """A raw ``"workflow"`` would otherwise escape the workflow binder rules."""
    kw: dict[str, Any] = {name: raw}
    with pytest.raises(DomainValidationError) as err:
        binding(**kw)
    assert _code(err) == f"slot_binding.{name}"


def test_link_relations_are_enum_members() -> None:
    raw: Any = "same_content"
    with pytest.raises(DomainValidationError) as err:
        _link(relation=raw)
    assert _code(err) == "slot_link.relation"


def test_a_workflow_binds_only_continuity() -> None:
    made = binding(bound_by=SlotBinder.WORKFLOW, upstream_slot_binding_id="sb_0")
    assert made.bound_by is SlotBinder.WORKFLOW


def test_binding_states_only_leave_active() -> None:
    assert SLOT_BINDING_TRANSITIONS.successors(ACTIVE) == {SUPERSEDED, WITHDRAWN}
    assert SLOT_BINDING_TRANSITIONS.terminal_states == {SUPERSEDED, WITHDRAWN}
    with pytest.raises(InvalidTransition):
        SLOT_BINDING_TRANSITIONS.require_transition(SUPERSEDED, ACTIVE)


# ---------------------------------------------------------------- imported assets fill slots (UD-1)


def test_an_imported_version_fills_an_input_slot() -> None:
    slots = (slot(), start_frame())
    bound = binding(slot_id="slot_in")
    parts = media("ver_1", media_type=MediaType.IMAGE)
    assert codes(slots=slots, slot_bindings=(bound,), **parts) == []


def test_an_imported_version_can_be_the_approved_result_of_a_shot() -> None:
    assert (
        codes(
            shots=(shot(state=ShotState.APPROVED),),
            slot_bindings=(binding(),),
            approvals=(selection(),),
            **media("ver_1"),
        )
        == []
    )


# ---------------------------------------------------------------- slot structure


@pytest.mark.parametrize(
    ("kind", "owner_id", "found"),
    [
        (SlotOwnerKind.PROJECT, "proj_1", []),
        (SlotOwnerKind.SCENE, "scene_1", []),
        (SlotOwnerKind.PROJECT, "proj_9", ["slot.owner_missing"]),
        (SlotOwnerKind.SCENE, "shot_1", ["slot.owner_missing"]),
        (SlotOwnerKind.SHOT, "scene_1", ["slot.owner_missing"]),
    ],
)
def test_the_owner_must_exist(kind: SlotOwnerKind, owner_id: str, found: list[str]) -> None:
    extra = slot("slot_m", owner_kind=kind, owner_id=owner_id, direction=MEMBER, role="packshot")
    assert codes(slots=(slot(), extra)) == found


def test_slot_ids_projects_and_roles() -> None:
    assert "slot.role_duplicate" in codes(slots=(slot(), slot("slot_b")))
    assert codes(slots=(slot(), slot("slot_b", state=SlotState.RETIRED))) == []
    assert codes(slots=(slot(), slot("slot_b", direction=INPUT))) == []
    assert "ref.duplicate_id" in codes(slots=(slot(), slot(role="other")))
    assert codes(slots=(slot(project_id="proj_2"),)) == ["ref.project"]


def test_dangling_binding_references() -> None:
    assert codes(slot_bindings=(binding(slot_id="slot_x"),), **media("ver_1")) == ["ref.missing"]
    assert codes(slot_bindings=(binding(),)) == ["ref.missing"]
    for kw in (
        {"take_id": "take_x"},
        {"upstream_slot_binding_id": "sb_x"},
        {"sequence": 1, "supersedes_slot_binding_id": "sb_x"},
    ):
        assert codes(slot_bindings=(binding(**kw),), **media("ver_1")) == ["ref.missing"], kw
    twice = (binding(), binding(state=WITHDRAWN, sequence=2))
    assert "ref.duplicate_id" in codes(slot_bindings=twice, **media("ver_1"))


def _chain(*rows: SlotBinding, slots: tuple[Slot, ...] | None = None) -> list[str]:
    names = tuple(sorted({r.version_id for r in rows}))
    return codes(slots=slots or (slot(),), slot_bindings=rows, **media(*names))


def test_rebinding_a_single_slot_supersedes_the_previous_binding() -> None:
    first = binding(state=SUPERSEDED)
    second = binding("sb_2", "ver_2", sequence=2, supersedes_slot_binding_id="sb_1")
    assert _chain(first, second) == []


def test_unbinding_withdraws_and_a_later_binding_starts_over() -> None:
    first = binding(state=WITHDRAWN)
    assert _chain(first) == []
    assert _chain(first, binding("sb_2", "ver_2", sequence=2)) == []


def test_two_active_bindings_on_a_single_slot() -> None:
    assert _chain(binding(), binding("sb_2", "ver_2", sequence=2)) == ["slot.duplicate_binding"]


def test_sequences_are_contiguous_history() -> None:
    assert _chain(binding(sequence=2)) == ["slot.sequence_gap"]
    rows = (binding(state=WITHDRAWN), binding("sb_2", "ver_2", sequence=3))
    assert _chain(*rows) == ["slot.sequence_gap"]


def test_supersession_rules() -> None:
    def second(**kw: Any) -> SlotBinding:
        base: dict[str, Any] = {"sequence": 2, "supersedes_slot_binding_id": "sb_1"}
        base.update(kw)
        return binding("sb_2", "ver_2", **base)

    # the superseded binding must be marked so
    assert _chain(binding(state=WITHDRAWN), second()) == ["slot.supersession"]
    # a superseded binding needs a successor
    assert _chain(binding(state=SUPERSEDED)) == ["slot.supersession"]
    # a single slot supersedes exactly the previous sequence
    skip = (
        binding(state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, state=WITHDRAWN),
        binding("sb_3", "ver_3", sequence=3, supersedes_slot_binding_id="sb_1"),
    )
    assert _chain(*skip) == ["slot.supersession"]
    # never another slot's binding
    other = slot("slot_b", role="alt")
    foreign = (binding(state=SUPERSEDED), second(slot_id="slot_b", sequence=1))
    assert "slot.supersession" in _chain(*foreign, slots=(slot(), other))


def test_a_binding_is_superseded_only_once() -> None:
    rows = (
        binding(position=1, state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, position=1, supersedes_slot_binding_id="sb_1"),
        binding("sb_3", "ver_3", sequence=3, position=2, supersedes_slot_binding_id="sb_1"),
    )
    assert _chain(*rows, slots=(slot(cardinality=MANY),)) == ["slot.supersession"]


def test_ordered_many_positions_reorder_and_limit() -> None:
    many = (slot(cardinality=MANY, max_items=2),)
    a = binding(position=1)
    b = binding("sb_2", "ver_2", sequence=2, position=2)
    assert _chain(a, b, slots=many) == []
    # reordering supersedes the affected bindings with new positions (any earlier sequence)
    swapped = (
        binding(position=1, state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, position=2, state=SUPERSEDED),
        binding("sb_3", "ver_2", sequence=3, position=1, supersedes_slot_binding_id="sb_2"),
        binding("sb_4", "ver_1", sequence=4, position=2, supersedes_slot_binding_id="sb_1"),
    )
    assert _chain(*swapped, slots=many) == []
    gap = binding("sb_2", "ver_2", sequence=2, position=3)
    assert _chain(a, gap, slots=many) == ["slot.position_gap"]
    same = binding("sb_2", "ver_2", sequence=2, position=1)
    assert _chain(a, same, slots=many) == ["slot.position_gap"]
    third = binding("sb_3", "ver_3", sequence=3, position=3)
    assert _chain(a, b, third, slots=many) == ["slot.max_items"]


def test_positions_belong_to_ordered_many_only() -> None:
    assert _chain(binding(position=1)) == ["slot.position_gap"]
    assert _chain(binding(), slots=(slot(cardinality=MANY),)) == ["slot.position_gap"]


def test_history_outlives_a_change_of_cardinality() -> None:
    """PD-8: the slot may be redefined later; only its ACTIVE bindings are judged against it."""
    one, many = (slot(),), (slot(cardinality=MANY),)
    single = (
        binding(state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, state=WITHDRAWN, supersedes_slot_binding_id="sb_1"),
    )
    assert _chain(*single, slots=one) == []
    assert _chain(*single, slots=many) == []
    # a live binding is judged as the slot now reads
    live = (*single, binding("sb_3", "ver_3", sequence=3))
    assert _chain(*live, slots=one) == []
    assert _chain(*live, slots=many) == ["slot.position_gap"]

    # the other way round: a reordered collection that was then emptied
    reordered = (
        binding(position=1, state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, position=2, state=WITHDRAWN),
        binding(
            "sb_3",
            "ver_1",
            sequence=3,
            position=1,
            state=WITHDRAWN,
            supersedes_slot_binding_id="sb_1",
        ),
    )
    assert _chain(*reordered, slots=many) == []
    assert _chain(*reordered, slots=one) == []
    # whatever the cardinality, a binding never supersedes a later one
    backwards = (
        binding(state=WITHDRAWN, supersedes_slot_binding_id="sb_2"),
        binding("sb_2", "ver_2", sequence=2, state=SUPERSEDED),
    )
    for slots in (one, many):
        assert _chain(*backwards, slots=slots) == ["slot.supersession"]


def test_a_collection_that_became_single_is_rebound_from_its_previous_sequence() -> None:
    """T-25: what the history rules accept and refuse after ORDERED_MANY -> ONE."""
    third = binding("sb_3", "ver_3", sequence=3)
    # the live item was the last one: it is superseded directly
    last = (
        binding(position=1, state=WITHDRAWN),
        binding("sb_2", "ver_2", sequence=2, position=2, state=SUPERSEDED),
        replace(third, supersedes_slot_binding_id="sb_2"),
    )
    assert _chain(*last) == []
    # the live item was not the last one: it cannot be superseded
    reach = (
        binding(position=1, state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, position=2, state=WITHDRAWN),
        replace(third, supersedes_slot_binding_id="sb_1"),
    )
    assert _chain(*reach) == ["slot.supersession"]
    # withdraw it first, then bind afresh
    fresh = (
        binding(position=1, state=WITHDRAWN),
        binding("sb_2", "ver_2", sequence=2, position=2, state=WITHDRAWN),
        third,
    )
    assert _chain(*fresh) == []


def test_crossed_supersession_in_closed_history_is_not_flagged() -> None:
    """T-25: a known limit, also for a single slot that was never redefined."""
    crossed = (
        binding(state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, state=SUPERSEDED),
        binding("sb_3", "ver_3", sequence=3, state=WITHDRAWN, supersedes_slot_binding_id="sb_1"),
        binding("sb_4", "ver_4", sequence=4, state=WITHDRAWN, supersedes_slot_binding_id="sb_2"),
    )
    assert _chain(*crossed) == []


def test_the_active_binding_of_a_single_slot_is_its_latest() -> None:
    rows = (binding(), binding("sb_2", "ver_2", sequence=2, state=WITHDRAWN))
    assert _chain(*rows) == ["slot.active_not_latest"]
    ordered = (
        binding(position=1),
        binding("sb_2", "ver_2", sequence=2, position=2, state=WITHDRAWN),
    )
    assert _chain(*ordered, slots=(slot(cardinality=MANY),)) == []


def test_a_retired_slot_holds_no_active_binding() -> None:
    slots = (slot(), slot("slot_b", role="alt", state=SlotState.RETIRED))
    active = binding(slot_id="slot_b")
    assert codes(slots=slots, slot_bindings=(active,), **media("ver_1")) == ["slot.retired_binding"]
    withdrawn = binding(slot_id="slot_b", state=WITHDRAWN)
    assert codes(slots=slots, slot_bindings=(withdrawn,), **media("ver_1")) == []


def test_media_type_and_pinned_hash() -> None:
    image = media("ver_1", media_type=MediaType.IMAGE)
    assert codes(slot_bindings=(binding(),), **image) == ["slot.media_mismatch"]
    # history is not re-judged against the slot's current definition
    assert codes(slot_bindings=(binding(state=WITHDRAWN),), **image) == []
    wrong = binding(sha256=sha("other"))
    assert codes(slot_bindings=(wrong,), **media("ver_1")) == ["slot.hash_mismatch"]


def test_take_provenance() -> None:
    parts = produced()
    assert codes(slot_bindings=(binding(take_id="take_1"),), **parts) == []
    # a take output on an output slot must name its take, or the take review could be bypassed
    assert codes(slot_bindings=(binding(),), **parts) == ["slot.take_provenance"]
    stranger = dict(parts)
    stranger["assets"] = parts["assets"] + (asset("ver_2"),)
    stranger["asset_versions"] = parts["asset_versions"] + (version("ver_2"),)
    unlisted = binding(version="ver_2", take_id="take_1")
    assert codes(slot_bindings=(unlisted,), **stranger) == ["slot.take_provenance"]


def test_the_take_must_be_produced_or_approved_while_the_binding_is_live() -> None:
    parts = produced()
    rejected: dict[str, Any] = {f.name: getattr(parts["takes"][0], f.name) for f in fields(Take)}
    rejected["state"] = TakeState.REJECTED
    parts["takes"] = (Take(**rejected),)
    live = codes(slot_bindings=(binding(take_id="take_1"),), **parts)
    assert "slot.take_provenance" in live
    gone = codes(slot_bindings=(binding(take_id="take_1", state=WITHDRAWN),), **parts)
    assert "slot.take_provenance" not in gone


def _unlisted(
    take_state: TakeState, *, artifact: bool, shot_id: str = "shot_1"
) -> dict[str, tuple[Any, ...]]:
    """Version ver_1 comes from the job of take_1, which does not list it: either a job output of a rejected
    take, or a stage artifact next to the listed output ver_out."""
    parts = produced(take_state, shot_id, "ver_out" if artifact else "ver_1")
    old_take: dict[str, Any] = {f.name: getattr(parts["takes"][0], f.name) for f in fields(Take)}
    if artifact:
        made = parts["attempts"][0]
        old: dict[str, Any] = {f.name: getattr(made, f.name) for f in fields(Attempt)}
        old["artifact_version_ids"] = ("ver_1",)
        parts["attempts"] = (Attempt(**old),)
        parts["assets"] += (asset("ver_1"),)
        parts["asset_versions"] += (
            version(
                "ver_1",
                parts["asset_versions"][0].provenance,
                object_ref=ObjectRef(sha256=sha("ver_1"), size_bytes=1),
            ),
        )
    else:
        old_take["output_version_ids"] = ()
        parts["takes"] = (Take(**old_take),)
    return parts


def _rejection() -> Approval:
    base: dict[str, Any] = {
        "approval_id": "apv_review",
        "subject": ApprovalSubject(kind=ApprovalSubjectKind.TAKE, subject_id="take_1"),
        "purpose": ApprovalPurpose.CONTENT_REVIEW,
        "state": ApprovalState.REJECTED,
        "decided_by": "ada",
        "decided_at": T0,
    }
    return Approval(**base)


def test_an_unlisted_output_of_a_rejected_take_cannot_skip_its_review() -> None:
    parts = _unlisted(TakeState.REJECTED, artifact=False)
    approvals = (selection(), _rejection())
    assert codes(approvals=(_rejection(),), **parts) == []
    unnamed = codes(slot_bindings=(binding(),), approvals=approvals, **parts)
    assert unnamed == ["slot.take_provenance"]
    named = codes(slot_bindings=(binding(take_id="take_1"),), approvals=approvals, **parts)
    assert named == ["slot.take_provenance", "approval.selection_review"]
    # provenance never changes, so the rule also holds for history
    history = codes(slot_bindings=(binding(state=WITHDRAWN),), approvals=(_rejection(),), **parts)
    assert history == ["slot.take_provenance"]


def test_a_stage_artifact_cannot_skip_the_take_review() -> None:
    parts = _unlisted(TakeState.PRODUCED, artifact=True)
    assert codes(**parts) == []
    for bound in (binding(), binding(take_id="take_1")):
        assert codes(slot_bindings=(bound,), **parts) == ["slot.take_provenance"]
    # only output slots are reviewed through a take
    member = slot("slot_m", role="plate", direction=MEMBER)
    plate = binding(slot_id="slot_m")
    assert codes(slots=(slot(), member), slot_bindings=(plate,), **parts) == []


def test_an_artifact_of_another_shots_take_is_refused() -> None:
    parts: dict[str, Any] = _unlisted(TakeState.PRODUCED, artifact=True, shot_id="shot_2")
    parts["shots"] = (shot(), shot("shot_2", 2))
    parts["slots"] = (slot(), slot("slot_2", owner_id="shot_2"))
    assert codes(slot_bindings=(binding(),), **parts) == ["slot.take_provenance"]
    named = codes(slot_bindings=(binding(take_id="take_1"),), **parts)
    assert named == ["slot.take_provenance", "ref.mismatch"]


def test_the_output_names_its_own_take_not_another_that_lists_it() -> None:
    parts = produced()
    other: dict[str, Any] = {f.name: getattr(parts["takes"][0], f.name) for f in fields(Take)}
    other.update(take_id="take_2", number=2, state=TakeState.REJECTED)
    parts["takes"] += (Take(**other),)
    history = binding(take_id="take_2", state=WITHDRAWN)
    found = codes(slot_bindings=(history,), **parts)
    assert found.count("slot.take_provenance") == 1


def test_the_output_of_a_job_without_a_take_names_none() -> None:
    parts = produced()
    old: dict[str, Any] = {f.name: getattr(parts["jobs"][0], f.name) for f in fields(Job)}
    old["take_id"] = None
    parts["jobs"] = (Job(**old),)
    parts["takes"] = ()
    assert codes(slot_bindings=(binding(),), **parts) == []


@pytest.mark.parametrize("artifact", [False, True], ids=["output", "artifact"])
def test_a_take_attempt_listing_an_imported_version_is_reported(artifact: bool) -> None:
    """B-29 probes 1 and 2."""
    parts = produced(name="ver_out")
    made = parts["attempts"][0]
    parts["attempts"] = (
        replace(made, artifact_version_ids=("ver_1",))
        if artifact
        else replace(made, output_version_ids=("ver_out", "ver_1")),
    )
    parts["assets"] += (asset("ver_1"),)
    parts["asset_versions"] += (version("ver_1"),)
    assert codes(**parts) == ["provenance.imported_listed"]
    found = codes(slot_bindings=(binding(),), **parts)
    assert found == ["provenance.imported_listed", "slot.take_provenance"]


def _from_a_job_without_a_take(
    *, artifact: bool = False, take_lists: bool = False
) -> dict[str, tuple[Any, ...]]:
    """ver_1 comes from job_2, which has no take (its provenance); the job of take_1 lists it too."""
    parts = produced(name="ver_out")
    made = parts["attempts"][0]
    made = (
        replace(made, artifact_version_ids=("ver_1",))
        if artifact
        else replace(made, output_version_ids=("ver_out", "ver_1"))
    )
    parts["attempts"] = (made, succeeded("att_2", "job_2", "ver_1"))
    parts["jobs"] += (replace(parts["jobs"][0], job_id=JobId("job_2"), take_id=None),)
    if take_lists:
        parts["takes"] = (replace(parts["takes"][0], output_version_ids=("ver_out", "ver_1")),)
    provenance = Provenance(
        origin=ProvenanceOrigin.GENERATED,
        binding_id="c.v",
        job_id=JobId("job_2"),
        attempt_id=AttemptId("att_2"),
    )
    parts["assets"] += (asset("ver_1"),)
    parts["asset_versions"] += (version("ver_1", provenance),)
    return parts


def test_a_take_listing_obliges_even_when_provenance_names_a_job_without_a_take() -> None:
    """B-29 probe 3 (R-18)."""
    parts = _from_a_job_without_a_take()
    assert codes(**parts) == []
    assert codes(slot_bindings=(binding(),), **parts) == ["slot.take_provenance"]
    listed = _from_a_job_without_a_take(take_lists=True)
    named = (binding(take_id="take_1"),)
    assert codes(slot_bindings=named, **listed) == []
    unreviewed = codes(slot_bindings=named, approvals=(selection(),), **listed)
    assert unreviewed == ["approval.selection_review"]
    assert codes(slot_bindings=named, approvals=(selection(), review()), **listed) == []


def test_a_later_listing_does_not_reach_back_into_history() -> None:
    """R-18 with PD-8: the attempt-listing part is asked of ACTIVE bindings only."""
    parts = _from_a_job_without_a_take(artifact=True)
    parts["assets"] += (asset("ver_2"),)
    parts["asset_versions"] += (version("ver_2"),)
    closed = (
        binding(state=SUPERSEDED),
        binding("sb_2", "ver_2", sequence=2, supersedes_slot_binding_id="sb_1"),
    )
    assert codes(slot_bindings=closed, **parts) == []
    assert codes(slot_bindings=(binding(),), **parts) == ["slot.take_provenance"]


def test_any_take_that_produced_a_shared_version_may_be_named() -> None:
    """Provenance names the job of take_1; the job of take_2 lists the version too."""
    parts = produced()
    parts["takes"] += (replace(parts["takes"][0], take_id="take_2", number=2),)
    parts["jobs"] += (replace(parts["jobs"][0], job_id=JobId("job_2"), take_id="take_2"),)
    parts["attempts"] += (succeeded("att_2", "job_2", "ver_1"),)
    for take_id in ("take_1", "take_2"):
        assert codes(slot_bindings=(binding(take_id=take_id),), **parts) == [], take_id
    assert codes(slot_bindings=(binding(),), **parts) == ["slot.take_provenance"]
    # a name that is valid while the binding is live stays valid when it is closed
    closed = binding(take_id="take_2", state=WITHDRAWN)
    assert codes(slot_bindings=(closed,), **parts) == []


def test_a_rejected_provenance_take_does_not_block_another_producing_take() -> None:
    """R-18 (B-32 F-1 a): the job of take_1 made ver_1 and take_1 was rejected; take_2 was approved with ver_1
    as its own output."""
    parts = produced(TakeState.REJECTED)
    parts["takes"] += (
        replace(parts["takes"][0], take_id="take_2", number=2, state=TakeState.APPROVED),
    )
    parts["jobs"] += (replace(parts["jobs"][0], job_id=JobId("job_2"), take_id="take_2"),)
    parts["attempts"] += (succeeded("att_2", "job_2", "ver_1"),)
    reviews = (_rejection(), replace(review("take_2"), approval_id=ApprovalId("apv_review_2")))
    assert codes(approvals=reviews, **parts) == []
    second = (binding(take_id="take_2"),)
    assert codes(slot_bindings=second, approvals=reviews, **parts) == []
    assert codes(slot_bindings=second, approvals=(*reviews, selection()), **parts) == []
    # naming the rejected take is a valid name, but the take-review rules still apply to it
    first = (binding(take_id="take_1"),)
    found = validate_snapshot(snap(slot_bindings=first, approvals=reviews, **parts))
    assert [(i.code, i.message) for i in found] == [
        ("slot.take_provenance", "the take is rejected")
    ]
    selected = codes(slot_bindings=first, approvals=(*reviews, selection()), **parts)
    assert selected == ["slot.take_provenance", "approval.selection_review"]


def test_every_take_listing_a_take_less_version_is_a_producer() -> None:
    """R-18 (B-32 F-1 b): ver_1 comes from job_2, which has no take; the jobs of take_1 and take_2 both list it,
    so neither listing replaces the other."""
    parts = _from_a_job_without_a_take(take_lists=True)
    parts["takes"] += (replace(parts["takes"][0], take_id="take_2", number=2),)
    parts["jobs"] += (replace(parts["jobs"][0], job_id=JobId("job_3"), take_id="take_2"),)
    parts["attempts"] += (succeeded("att_3", "job_3", "ver_out", "ver_1"),)
    assert codes(**parts) == []
    for take_id in ("take_1", "take_2"):
        assert codes(slot_bindings=(binding(take_id=take_id),), **parts) == [], take_id
    found = validate_snapshot(snap(slot_bindings=(binding(),), **parts))
    message = "an output binding of a produced version names a producing take: take_1, take_2"
    assert [(i.code, i.message) for i in found] == [("slot.take_provenance", message)]


def test_a_listed_output_of_a_take_without_a_job_names_its_take() -> None:
    """The fallback (B-29 F-2): nothing but the take itself ties the version to a take."""
    parts = produced(TakeState.REJECTED)
    parts["jobs"] = parts["attempts"] = ()
    parts["asset_versions"] = (version("ver_1"),)
    assert codes(approvals=(_rejection(),), **parts) == []
    found = codes(slot_bindings=(binding(),), approvals=(_rejection(),), **parts)
    assert found == ["slot.take_provenance"]


def _fallback_only(*, listed: bool) -> dict[str, tuple[Any, ...]]:
    """ver_1 comes from job_1, which has no take; the rejected take_1 (no job) lists it only if ``listed``."""
    parts = produced(TakeState.REJECTED)
    parts["jobs"] = (replace(parts["jobs"][0], take_id=None),)
    if not listed:
        parts["takes"] = (replace(parts["takes"][0], output_version_ids=()),)
    return parts


def test_the_fallback_judges_active_bindings_only() -> None:
    """R-21 (B-32 F-1 c): the fallback is listing-based, so a later listing never re-judges a closed binding.
    Pinning items (a) and (b) are the rejected-provenance-take and take-less-producer tests."""
    approvals = (_rejection(),)
    live, closed = binding(), binding(state=WITHDRAWN)
    before = _fallback_only(listed=False)
    for bound in (live, closed):
        assert codes(slot_bindings=(bound,), approvals=approvals, **before) == [], bound.state
    after = _fallback_only(listed=True)
    assert codes(slot_bindings=(closed,), approvals=approvals, **after) == []
    found = validate_snapshot(snap(slot_bindings=(live,), approvals=approvals, **after))
    assert [(i.code, i.message) for i in found] == [
        ("slot.take_provenance", "a take output bound to an output slot names its take")
    ]
    # the same when the take's job lists the version too
    shared = _from_a_job_without_a_take(take_lists=True)
    assert codes(slot_bindings=(closed,), **shared) == []
    assert codes(slot_bindings=(live,), **shared) == ["slot.take_provenance"]


def test_a_shot_output_take_belongs_to_that_shot() -> None:
    parts = produced(shot_id="shot_2")
    shots = (shot(), shot("shot_2", 2))
    slots = (slot(), slot("slot_2", owner_id="shot_2"))
    found = codes(shots=shots, slots=slots, slot_bindings=(binding(take_id="take_1"),), **parts)
    assert found == ["ref.mismatch"]


# ---------------------------------------------------------------- links and continuity (A.6)


def _link(
    upstream: str = "slot_out",
    downstream: str = "slot_in",
    relation: SlotLinkRelation = SlotLinkRelation.LAST_FRAME_OF,
) -> SlotLink:
    base: dict[str, Any] = {
        "upstream_slot_id": upstream,
        "downstream_slot_id": downstream,
        "relation": relation,
    }
    return SlotLink(**base)


def test_link_rules() -> None:
    slots = (slot(), start_frame())
    assert codes(slots=slots, slot_links=(_link(),)) == []
    assert codes(slots=slots, slot_links=(_link(), _link())) == ["slot.link_duplicate"]
    assert codes(slots=slots, slot_links=(_link(downstream="slot_x"),)) == ["ref.missing"]
    backwards = _link("slot_in", "slot_out", SlotLinkRelation.FIRST_FRAME_OF)
    assert codes(slots=slots, slot_links=(backwards,)) == ["slot.link_media"]
    mixed = _link(relation=SlotLinkRelation.SAME_CONTENT)
    assert codes(slots=slots, slot_links=(mixed,)) == ["slot.link_media"]
    loop = _link("slot_out", "slot_out", SlotLinkRelation.SAME_CONTENT)
    assert codes(slots=slots, slot_links=(loop,)) == ["slot.link_cycle"]


def continuity(**downstream: Any) -> dict[str, Any]:
    """S1.main holds video V1; a derivation job made image V2 from it; S2.start_frame holds V2."""
    parts = produced()
    derivation: dict[str, Any] = {
        "job_id": "job_2",
        "project_id": "proj_1",
        "task": TaskSpec(creative=CreativeSpec(operation=Operation.I2I, binding_id="c.x", seed=1)),
        "state": JobState.SUCCEEDED,
        "identity_hash": IDENT,
        "task_fingerprint": TASKFP,
        "recovery_policy": RecoveryPolicySnapshot.no_automatic_recovery(),
    }
    provenance = Provenance(
        origin=ProvenanceOrigin.DERIVED,
        binding_id="c.x",
        job_id=JobId("job_2"),
        attempt_id=AttemptId("att_2"),
    )
    edge: dict[str, Any] = {
        "parent_version_id": "ver_1",
        "child_version_id": "ver_2",
        "relation": LineageRelation.TRANSFORM,
    }
    parts["jobs"] += (Job(**derivation),)
    parts["attempts"] += (succeeded("att_2", "job_2", "ver_2"),)
    parts["assets"] += (asset("ver_2", MediaType.IMAGE),)
    parts["asset_versions"] += (version("ver_2", provenance),)
    kw: dict[str, Any] = {
        "slot_id": "slot_2in",
        "bound_by": SlotBinder.WORKFLOW,
        "upstream_slot_binding_id": "sb_1",
    }
    kw.update(downstream)
    return {
        **parts,
        "lineage": (LineageEdge(**edge),),
        "shots": (shot(), shot("shot_2", 2)),
        "slots": (slot(), slot("slot_2out", owner_id="shot_2"), start_frame("slot_2in", "shot_2")),
        "slot_links": (_link(downstream="slot_2in"),),
        "slot_bindings": (binding(take_id="take_1"), binding("sb_2", "ver_2", **kw)),
    }


def test_a_workflow_continuity_binding_follows_the_lineage() -> None:
    assert codes(**continuity()) == []


def test_a_workflow_binding_needs_a_link_from_the_upstream_slot() -> None:
    """R-16: the link is asked of live bindings only, since plan apply may remove it later."""
    parts = continuity()
    parts["slot_links"] = ()
    assert codes(**parts) == ["slot_binding.binder"]
    # a link between other slots does not count
    parts["slots"] += (start_frame("slot_in"),)
    parts["slot_links"] = (_link(downstream="slot_in"),)
    assert codes(**parts) == ["slot_binding.binder"]
    # a human may record continuity without a declared link
    assert codes(**{**continuity(bound_by=SlotBinder.HUMAN), "slot_links": ()}) == []
    assert codes(**{**continuity(state=WITHDRAWN), "slot_links": ()}) == []


def test_a_workflow_binding_needs_the_link_in_the_right_direction() -> None:
    slots = (slot(), slot("slot_b", role="copy", direction=MEMBER))
    rows = (
        binding(),
        binding(
            "sb_2",
            slot_id="slot_b",
            bound_by=SlotBinder.WORKFLOW,
            upstream_slot_binding_id="sb_1",
        ),
    )
    same = SlotLinkRelation.SAME_CONTENT
    parts = media("ver_1")
    forward, backward = _link("slot_out", "slot_b", same), _link("slot_b", "slot_out", same)
    assert codes(slots=slots, slot_bindings=rows, slot_links=(forward,), **parts) == []
    found = codes(slots=slots, slot_bindings=rows, slot_links=(backward,), **parts)
    assert found == ["slot_binding.binder"]


def test_a_workflow_never_follows_a_binding_of_its_own_slot() -> None:
    def rows(**kw: Any) -> tuple[SlotBinding, ...]:
        second: dict[str, Any] = {
            "sequence": 2,
            "supersedes_slot_binding_id": "sb_1",
            "upstream_slot_binding_id": "sb_1",
            "bound_by": SlotBinder.WORKFLOW,
        }
        second.update(kw)
        return (binding(state=SUPERSEDED), binding("sb_2", **second))

    assert _chain(*rows()) == ["slot_binding.binder"]
    assert _chain(*rows(state=WITHDRAWN)) == ["slot_binding.binder"]  # immutable: history too
    assert _chain(*rows(bound_by=SlotBinder.HUMAN)) == []


def test_a_workflow_cannot_rebind_a_human_filled_output_slot() -> None:
    """Neither from the slot's own binding (above) nor from another slot that no link connects to it."""
    parts = media("ver_1")
    slots = (slot(), slot("slot_b", role="plate", direction=MEMBER))
    rows = (
        binding("sb_0", slot_id="slot_b"),
        binding(state=SUPERSEDED),
        binding(
            "sb_2",
            sequence=2,
            supersedes_slot_binding_id="sb_1",
            upstream_slot_binding_id="sb_0",
            bound_by=SlotBinder.WORKFLOW,
        ),
    )
    assert codes(slots=slots, slot_bindings=rows, **parts) == ["slot_binding.binder"]


def test_continuity_needs_a_lineage_path() -> None:
    parts = continuity()
    parts["lineage"] = ()
    found = codes(**parts)
    assert "slot.continuity_lineage" in found


def test_only_a_human_may_assert_continuity_for_an_imported_version() -> None:
    def parts(binder: SlotBinder) -> dict[str, Any]:
        return {
            "slots": (slot(), start_frame()),
            "slot_links": (_link(),),
            "slot_bindings": (
                binding(),
                binding(
                    "sb_2",
                    "ver_2",
                    slot_id="slot_in",
                    bound_by=binder,
                    upstream_slot_binding_id="sb_1",
                ),
            ),
            "assets": (asset("ver_1"), asset("ver_2", MediaType.IMAGE)),
            "asset_versions": (version("ver_1"), version("ver_2")),
        }

    assert codes(**parts(SlotBinder.HUMAN)) == []
    assert codes(**parts(SlotBinder.WORKFLOW)) == ["slot.continuity_lineage"]


def test_the_same_version_counts_as_continuity_and_cycles_do_not() -> None:
    slots = (slot(), slot("slot_b", role="copy", direction=MEMBER))
    same = (
        binding(),
        binding("sb_2", slot_id="slot_b", upstream_slot_binding_id="sb_1"),
    )
    assert codes(slots=slots, slot_bindings=same, **media("ver_1")) == []
    loop = (
        binding(upstream_slot_binding_id="sb_2"),
        binding("sb_2", slot_id="slot_b", upstream_slot_binding_id="sb_1"),
    )
    assert codes(slots=slots, slot_bindings=loop, **media("ver_1")) == ["slot.continuity_cycle"]


def test_rebinding_upstream_is_reported_and_rebinding_downstream_changes_identity() -> None:
    first = binding(take_id="take_1")
    frame = binding("sb_2", "ver_2", slot_id="slot_in", upstream_slot_binding_id="sb_1")
    assert stale_continuity_bindings((first, frame)) == ()
    replaced = (
        binding(take_id="take_1", state=SUPERSEDED),
        frame,
        binding("sb_3", "ver_3", sequence=2, supersedes_slot_binding_id="sb_1"),
    )
    assert stale_continuity_bindings(replaced) == ("sb_2",)
    assert stale_continuity_bindings((frame,)) == ("sb_2",)  # an unknown upstream never passes

    # slot_in is then rebound: sb_4 supersedes sb_2 and follows the new upstream binding
    def rebound(content: str) -> tuple[SlotBinding, ...]:
        return (
            binding(state=SUPERSEDED),
            binding("sb_3", "ver_3", sequence=2, supersedes_slot_binding_id="sb_1"),
            binding(
                "sb_2",
                "ver_2",
                slot_id="slot_in",
                upstream_slot_binding_id="sb_1",
                state=SUPERSEDED,
            ),
            binding(
                "sb_4",
                "ver_4",
                slot_id="slot_in",
                sequence=2,
                sha256=sha(content),
                upstream_slot_binding_id="sb_3",
                supersedes_slot_binding_id="sb_2",
            ),
        )

    after = rebound("ver_4")
    frames = media("ver_2", "ver_4", media_type=MediaType.IMAGE)
    parts = {key: rows + frames[key] for key, rows in media("ver_1", "ver_3").items()}
    assert codes(slots=(slot(), start_frame()), slot_bindings=after, **parts) == []
    assert stale_continuity_bindings(after) == ()

    def identity(rows: tuple[SlotBinding, ...]) -> Fingerprint:
        """The identity of the shot whose start frame is the live binding of slot_in."""
        (live,) = (b for b in rows if b.slot_id == "slot_in" and b.state is ACTIVE)
        reference = AssetRef(
            role=start_frame().role,
            asset_id=f"asset_{live.version_id}",  # type: ignore[arg-type]
            version_id=live.version_id,
            sha256=live.sha256,
        )
        spec = CreativeSpec(
            operation=Operation.I2V, binding_id="c.v", seed=1, references=(reference,)
        )
        return TaskSpec(creative=spec).identity_fingerprint()

    assert identity((first, frame)) == identity(replaced)  # the frame itself is not yet rebound
    assert identity(after) != identity(replaced)
    assert identity(rebound("ver_2")) == identity(replaced)  # other version, same content


# ---------------------------------------------------------------- shot-level rules


def test_an_input_slot_role_is_not_authored_as_a_reference_too() -> None:
    reference: dict[str, Any] = {"role": "start_frame", "asset_id": "asset_ver_1"}
    spec = CreativeSpec(operation=Operation.I2V, references=(AssetRef(**reference),))
    found = codes(shots=(shot(creative=spec),), slots=(slot(), start_frame()), **media("ver_1"))
    assert found == ["slot.role_conflict"]


def test_every_live_shot_needs_an_output_slot() -> None:
    assert codes(slots=()) == ["slot.shot_no_output"]
    assert codes(slots=(start_frame(),)) == ["slot.shot_no_output"]
    assert codes(slots=(slot(state=SlotState.RETIRED),)) == ["slot.shot_no_output"]
    assert codes(shots=(shot(state=ShotState.CANCELED),), slots=()) == []


def _approved_shot(**parts: Any) -> list[str]:
    base: dict[str, Any] = {
        "shots": (shot(state=ShotState.APPROVED),),
        "slot_bindings": (binding(take_id="take_1"),),
        "approvals": (selection(), review()),
    }
    base.update(produced(TakeState.APPROVED))
    base.update(parts)
    return codes(**base)


def test_an_approved_shot_needs_approved_selections_of_approved_takes() -> None:
    assert _approved_shot() == []
    assert "state.shot_approved" in _approved_shot(slot_bindings=(), approvals=(review(),))
    assert _approved_shot(approvals=(review(),)) == ["state.shot_approved"]
    pending = selection(state=ApprovalState.PENDING)
    assert _approved_shot(approvals=(pending, review())) == ["state.shot_approved"]
    stale = selection(state=ApprovalState.STALE)
    assert _approved_shot(approvals=(stale, review())) == ["state.shot_approved"]


def test_an_approved_shot_needs_the_selected_take_itself_approved() -> None:
    """The selection and the content review are approved, but the take is still PRODUCED."""
    assert _approved_shot(**produced(TakeState.PRODUCED)) == ["state.shot_approved"]


def test_an_approved_shot_is_never_vacuously_approved() -> None:
    optional = (slot(required=False),)
    assert _approved_shot(slots=optional) == ["state.shot_approved"]


def test_every_required_output_must_be_filled() -> None:
    two = (slot(), slot("slot_b", role="alt"))
    assert _approved_shot(slots=two) == ["state.shot_approved"]
    optional = (slot(), slot("slot_b", role="alt", required=False))
    assert _approved_shot(slots=optional) == []


def test_selecting_a_take_output_needs_the_take_review() -> None:
    parts = produced(TakeState.PRODUCED)
    found = codes(slot_bindings=(binding(take_id="take_1"),), approvals=(selection(),), **parts)
    assert found == ["approval.selection_review"]


def test_in_review_means_a_take_awaits_and_the_selection_is_incomplete() -> None:
    in_review = (shot(state=ShotState.IN_REVIEW),)
    assert codes(shots=in_review, **produced()) == []
    assert codes(shots=in_review) == ["state.shot_review"]
    complete = codes(
        shots=in_review,
        slot_bindings=(binding(take_id="take_1"),),
        approvals=(selection(), review()),
        **produced(TakeState.APPROVED),
    )
    assert complete == ["state.shot_review"]


def test_selection_approvals_point_at_bindings_and_stay_unique() -> None:
    assert codes(approvals=(selection("sb_9"),)) == ["ref.missing"]
    twice = (selection(approval_id="apv_a"), selection(approval_id="apv_b"))
    found = codes(slot_bindings=(binding(),), approvals=twice, **media("ver_1"))
    assert found == ["approval.multiple_current"]


# ---------------------------------------------------------------- readiness


def ready(
    slots: tuple[Slot, ...],
    *,
    bindings: tuple[SlotBinding, ...] = (),
    approvals: tuple[Approval, ...] = (),
    versions: tuple[AssetVersion, ...] = (),
    assets: tuple[Asset, ...] = (),
    **kw: Any,
) -> list[str]:
    snapshot = snap(
        slots=slots,
        slot_bindings=bindings,
        approvals=approvals,
        asset_versions=versions,
        assets=assets,
    )
    return [i.code for i in check_slot_readiness(snapshot, SlotOwnerKind.SHOT, "shot_1", **kw)]


def test_readiness_of_required_and_retired_slots() -> None:
    assert ready((slot(),)) == ["slot.missing_required"]
    assert ready((slot(required=False),)) == []
    assert ready((slot(state=SlotState.RETIRED),)) == []


def test_readiness_can_be_limited_to_inputs() -> None:
    slots = (slot(), start_frame(required=False))
    assert ready(slots, directions=(INPUT,)) == []
    assert ready(slots) == ["slot.missing_required"]


def test_readiness_needs_a_current_selection() -> None:
    parts: dict[str, Any] = {"bindings": (binding(),), "versions": (version(),)}
    assert ready((slot(),), **parts) == ["slot.unapproved"]
    assert ready((slot(),), approvals=(selection(),), **parts) == []
    assert ready((slot(requires_selection_approval=False),), **parts) == []
    stale = selection(state=ApprovalState.STALE)
    assert ready((slot(),), approvals=(stale,), **parts) == ["slot.unapproved"]


@pytest.mark.parametrize("state", [AssetState.CORRUPT, AssetState.RETIRED, AssetState.QUARANTINED])
def test_readiness_needs_an_available_version(state: AssetState) -> None:
    found = ready(
        (slot(),),
        bindings=(binding(),),
        versions=(version(state=state),),
        approvals=(selection(),),
    )
    assert found == ["slot.version_unavailable"]


def _constrained(constraints: SlotConstraints, metadata: MediaMetadata) -> list[str]:
    return ready(
        (slot(constraints=constraints),),
        bindings=(binding(),),
        approvals=(selection(),),
        versions=(version(metadata=metadata),),
        assets=(asset("ver_1"),),
    )


@pytest.mark.parametrize(
    ("constraints", "metadata", "found"),
    [
        (SlotConstraints(min_width=1280), MediaMetadata(width=1280, height=720), []),
        (
            SlotConstraints(min_width=1281),
            MediaMetadata(width=1280, height=720),
            ["slot.constraint_mismatch"],
        ),
        (
            SlotConstraints(max_height=480),
            MediaMetadata(width=1280, height=720),
            ["slot.constraint_mismatch"],
        ),
        (SlotConstraints(min_width=1), MediaMetadata(), ["slot.constraint_unknown"]),
        (
            SlotConstraints(aspect=Rational(16, 9)),
            MediaMetadata(width=1280, height=720),
            [],
        ),
        (
            SlotConstraints(aspect=Rational(1, 1)),
            MediaMetadata(width=1280, height=720),
            ["slot.constraint_mismatch"],
        ),
        (SlotConstraints(aspect=Rational(1, 1)), MediaMetadata(), ["slot.constraint_unknown"]),
        (SlotConstraints(max_duration_ms=5000), MediaMetadata(duration_s=5.0), []),
        (
            SlotConstraints(max_duration_ms=5000),
            MediaMetadata(duration_s=5.001),
            ["slot.constraint_mismatch"],
        ),
        (SlotConstraints(min_duration_ms=1), MediaMetadata(), ["slot.constraint_unknown"]),
        (SlotConstraints(needs_audio=True), MediaMetadata(audio_channels=2), []),
        (SlotConstraints(needs_audio=True), MediaMetadata(), ["slot.constraint_unknown"]),
        (SlotConstraints(needs_audio=False), MediaMetadata(audio_channels=1), []),  # R-15
        (SlotConstraints(needs_audio=False), MediaMetadata(), []),
        (SlotConstraints(needs_audio=None), MediaMetadata(), []),
        (SlotConstraints(fps=Rational(24)), MediaMetadata(), ["slot.constraint_unknown"]),
    ],
)
def test_constraints_are_checked_against_probe_metadata(
    constraints: SlotConstraints, metadata: MediaMetadata, found: list[str]
) -> None:
    assert _constrained(constraints, metadata) == found


def test_a_probed_rate_matches_within_the_representation_tolerance() -> None:
    probed = MediaMetadata(fps=23.976)
    assert _constrained(SlotConstraints(fps=Rational(24000, 1001)), probed) == []
    assert _constrained(SlotConstraints(fps=Rational(24)), probed) == ["slot.constraint_mismatch"]
    assert 0 < FPS_MATCH_TOLERANCE < 1


def test_slot_compatibility_is_true_false_or_unknown() -> None:
    narrow = slot(constraints=SlotConstraints(min_width=100))
    video = asset("ver_1")
    wide = version(metadata=MediaMetadata(width=200, height=100))
    small = version(metadata=MediaMetadata(width=50, height=50))
    assert slot_compatibility(narrow, video, wide) is True
    assert slot_compatibility(narrow, video, small) is False
    assert slot_compatibility(narrow, video, version()) is None
    assert slot_compatibility(slot(media_type=MediaType.AUDIO), video, wide) is False
    silent_image = start_frame(constraints=SlotConstraints(needs_audio=False))
    assert slot_compatibility(silent_image, asset("ver_1", MediaType.IMAGE), version()) is True


@pytest.mark.parametrize("metadata", [MediaMetadata(), MediaMetadata(audio_channels=2)])
def test_audio_that_is_not_required_is_always_compatible(metadata: MediaMetadata) -> None:
    """R-15: False is "not required", never "must be silent"."""
    clip = version(metadata=metadata)
    optional = slot(constraints=SlotConstraints(needs_audio=False))
    assert slot_compatibility(optional, asset("ver_1"), clip) is True
    required = slot(constraints=SlotConstraints(needs_audio=True))
    expected = None if metadata.audio_channels is None else True
    assert slot_compatibility(required, asset("ver_1"), clip) is expected


@pytest.mark.parametrize(
    "media_type", [MediaType.IMAGE, MediaType.MASK, MediaType.TEXT, MediaType.TIMELINE]
)
def test_a_slot_that_cannot_carry_audio_cannot_require_it(media_type: MediaType) -> None:
    with pytest.raises(DomainValidationError) as err:
        slot(media_type=media_type, constraints=SlotConstraints(needs_audio=True))
    assert _code(err) == "slot.audio_media"
    silent = slot(media_type=media_type, constraints=SlotConstraints(needs_audio=False))
    assert slot_compatibility(silent, asset("ver_1", media_type), version()) is True


@pytest.mark.parametrize("media_type", [MediaType.VIDEO, MediaType.AUDIO])
def test_audio_and_video_slots_may_require_audio(media_type: MediaType) -> None:
    made = slot(media_type=media_type, constraints=SlotConstraints(needs_audio=True))
    assert made.constraints.needs_audio is True
