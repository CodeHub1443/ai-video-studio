"""The invalidation matrix (UD-3, design D.2 and D.4, with I-1(a) and I-1(c))."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import product
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from studio.domain.assets import (
    Asset,
    AssetRef,
    AssetVersion,
    MediaMetadata,
    ObjectRef,
    Provenance,
    ProvenanceOrigin,
)
from studio.domain.errors import DomainValidationError
from studio.domain.fingerprint import EngineComponent, ModelComponent
from studio.domain.invalidation import (
    CREATIVE_CHANGES,
    INVALIDATION_MATRIX,
    ApprovalTarget,
    ChangeKind,
    Effect,
    IdentityView,
    advisory_reasons,
    classify_changes,
    shot_state_after_apply,
    stale_reasons,
)
from studio.domain.production import (
    CreativeSpec,
    ExecutionSpec,
    reserved_execution_only_keys,
)
from studio.domain.recovery import RecoveryPolicySnapshot
from studio.domain.slots import (
    Slot,
    SlotBinder,
    SlotBinding,
    SlotConstraints,
    SlotDirection,
    SlotOwnerKind,
    slot_compatibility,
    stale_continuity_bindings,
)
from studio.domain.states import (
    SHOT_TRANSITIONS,
    ApprovalState,
    AssetState,
    ShotState,
    SlotBindingState,
)
from studio.domain.vocab import MediaType, Operation
from studio.domain.workflow import (
    Approval,
    ApprovalPurpose,
    ApprovalSubject,
    ApprovalSubjectKind,
    TaskSpec,
)

K = ChangeKind
T = ApprovalTarget
STL, NON, UNU, INC, ADV = (
    Effect.STALE,
    Effect.NONE,
    Effect.STALE_IF_UNUSED,
    Effect.STALE_IF_INCOMPATIBLE,
    Effect.ADVISORY,
)
SHA_A, SHA_B = "11" * 32, "22" * 32
TARGETS = (T.TAKE_REVIEW, T.VERSION_REVIEW, T.SLOT_SELECTION, T.ADAPTATION, T.GATE)
CREATIVE = (STL, NON, STL, UNU, STL)

# Design D.2, row by row, in the order of TARGETS.
EXPECTED: dict[ChangeKind, tuple[Effect, ...]] = {
    K.OPERATION: CREATIVE,
    K.CAPABILITY: CREATIVE,
    K.PROMPT: CREATIVE,
    K.NEGATIVE_PROMPT: CREATIVE,
    K.SEED: CREATIVE,
    K.RESOLUTION: CREATIVE,
    K.FPS: CREATIVE,
    K.DURATION: CREATIVE,
    K.CREATIVE_PARAMETERS: CREATIVE,
    K.INPUT_CONTENT: CREATIVE,
    K.EXECUTION_PARAMETERS: (ADV, NON, NON, UNU, NON),
    K.MODEL_DIGEST: (ADV, NON, NON, UNU, ADV),
    K.TEMPLATE_DIGEST: (ADV, NON, NON, UNU, ADV),
    K.ENGINE_VERSION: (ADV, NON, NON, UNU, ADV),
    K.RECOVERY_POLICY: (NON, NON, NON, NON, NON),
    K.UPSTREAM_BINDING: (NON, NON, STL, NON, STL),
    K.VERSION_RETIRED: (STL, STL, STL, NON, STL),
    K.VERSION_CORRUPT: (STL, STL, STL, NON, STL),
    K.SLOT_DEFINITION: (NON, NON, INC, NON, INC),
    K.SLOT_RETIRED: (NON, NON, STL, UNU, STL),
}
NOT_CREATIVE_IDENTITY = (
    K.EXECUTION_PARAMETERS,
    K.MODEL_DIGEST,
    K.TEMPLATE_DIGEST,
    K.ENGINE_VERSION,
    K.RECOVERY_POLICY,
)


# ---------------------------------------------------------------- the matrix


def test_rows_are_the_twenty_change_kinds_in_design_order() -> None:
    assert list(EXPECTED) == list(ChangeKind) == list(INVALIDATION_MATRIX)
    assert len(ChangeKind) == 20
    assert CREATIVE_CHANGES == frozenset(list(ChangeKind)[:10])


@pytest.mark.parametrize(("change", "target"), list(product(ChangeKind, TARGETS)))
def test_every_cell(change: ChangeKind, target: ApprovalTarget) -> None:
    assert INVALIDATION_MATRIX[change][target] is EXPECTED[change][TARGETS.index(target)]


def test_the_matrix_is_read_only() -> None:
    matrix: Any = INVALIDATION_MATRIX
    with pytest.raises(TypeError):
        matrix[K.SEED] = {}
    with pytest.raises(TypeError):
        matrix[K.SEED][T.GATE] = NON


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("change", NOT_CREATIVE_IDENTITY)
def test_ud3_holds_by_construction(change: ChangeKind, target: ApprovalTarget) -> None:
    """Rows 11-15 never make a take, version or selection approval stale, used or not."""
    if target in (T.TAKE_REVIEW, T.VERSION_REVIEW, T.SLOT_SELECTION):
        for used, compatible in product((True, False), (True, False, None)):
            assert stale_reasons({change}, target, used=used, compatible=compatible) == ()


changes_sets = st.sets(st.sampled_from(list(ChangeKind)))


@given(changes_sets, changes_sets, st.booleans(), st.sampled_from([True, False, None]))
def test_stale_reasons_are_monotonic_in_the_changes(
    some: set[ChangeKind], more: set[ChangeKind], used: bool, compatible: bool | None
) -> None:
    for target in TARGETS:
        small = stale_reasons(some, target, used=used, compatible=compatible)
        large = stale_reasons(some | more, target, used=used, compatible=compatible)
        assert set(small) <= set(large)
        assert list(small) == [c for c in ChangeKind if c in small]  # row order


@pytest.mark.parametrize("target", TARGETS)
def test_no_change_means_no_reason(target: ApprovalTarget) -> None:
    assert stale_reasons((), target, used=False, compatible=None) == ()
    assert advisory_reasons((), target) == ()


def test_an_adaptation_already_used_is_not_made_stale_by_if_unused_rows() -> None:
    assert stale_reasons({K.PROMPT}, T.ADAPTATION, used=False, compatible=None) == (K.PROMPT,)
    assert stale_reasons({K.PROMPT}, T.ADAPTATION, used=True, compatible=None) == ()


def test_an_unknown_compatibility_counts_as_stale() -> None:
    for compatible, expected in ((True, ()), (False, (K.SLOT_DEFINITION,))):
        found = stale_reasons(
            {K.SLOT_DEFINITION}, T.SLOT_SELECTION, used=False, compatible=compatible
        )
        assert found == expected
    unknown = stale_reasons({K.SLOT_DEFINITION}, T.SLOT_SELECTION, used=False, compatible=None)
    assert unknown == (K.SLOT_DEFINITION,)


def test_environment_changes_are_advisory_for_take_reviews() -> None:
    changes = {K.MODEL_DIGEST, K.TEMPLATE_DIGEST, K.ENGINE_VERSION}
    assert stale_reasons(changes, T.TAKE_REVIEW, used=False, compatible=None) == ()
    assert set(advisory_reasons(changes, T.TAKE_REVIEW)) == changes


# ---------------------------------------------------------------- classification


def creative(**kw: Any) -> CreativeSpec:
    base: dict[str, Any] = {
        "operation": Operation.I2V,
        "binding_id": "cap.i2v",
        "prompt": "a red apple",
        "negative_prompt": "blur",
        "width": 640,
        "height": 480,
        "fps": 24,
        "duration_ms": 2000,
        "seed": 7,
        "parameters": {"steps": 1},
        "references": (_ref(SHA_A),),
    }
    base.update(kw)
    return CreativeSpec(**base)


def _ref(sha: str | None, name: str = "v1") -> AssetRef:
    base: dict[str, Any] = {"role": "start_frame", "asset_id": "asset_1"}
    if sha is not None:
        base.update(version_id=name, sha256=sha)
    return AssetRef(**base)


def _model(sha: str) -> ModelComponent:
    return ModelComponent(model_id="m.a", role="unet", sha256=sha, size_bytes=1)


def _policy(retries: int) -> RecoveryPolicySnapshot:
    return RecoveryPolicySnapshot(
        source="engine:e.a",
        max_infrastructure_retries=retries,
        max_resumes=None,
        max_resume_depth=None,
    )


def view(**kw: Any) -> IdentityView:
    base: dict[str, Any] = {
        "creative": creative(),
        "execution": ExecutionSpec(parameters={"tiling": False}),
        "models": (_model(SHA_A),),
        "template_sha256": SHA_A,
        "engine": EngineComponent(engine_id="e.a", version="1"),
        "recovery_policy": _policy(1),
        "version_state": AssetState.AVAILABLE,
        "slot_definition": (MediaType.VIDEO, SlotConstraints()),
    }
    base.update(kw)
    return IdentityView(**base)


def classify(new: IdentityView, keys: tuple[str, ...] = ()) -> set[ChangeKind]:
    return set(classify_changes(view(), new, execution_only_keys=keys))


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({}, set()),
        ({"creative": creative(operation=Operation.T2V)}, {K.OPERATION}),
        ({"creative": creative(binding_id="cap.other")}, {K.CAPABILITY}),
        ({"creative": creative(prompt="a pear")}, {K.PROMPT}),
        ({"creative": creative(negative_prompt=None)}, {K.NEGATIVE_PROMPT}),
        ({"creative": creative(seed=8)}, {K.SEED}),
        ({"creative": creative(width=320)}, {K.RESOLUTION}),
        ({"creative": creative(height=240)}, {K.RESOLUTION}),
        ({"creative": creative(fps=30)}, {K.FPS}),
        ({"creative": creative(fps=24.0)}, set()),
        ({"creative": creative(duration_ms=1000)}, {K.DURATION}),
        ({"creative": creative(parameters={"steps": 2})}, {K.CREATIVE_PARAMETERS}),
        ({"creative": creative(parameters={"steps": True})}, {K.CREATIVE_PARAMETERS}),
        ({"creative": creative(references=(_ref(SHA_B),))}, {K.INPUT_CONTENT}),
        ({"creative": creative(references=(_ref(SHA_A, "other_id"),))}, set()),
        ({"execution": ExecutionSpec(parameters={"tiling": True})}, {K.EXECUTION_PARAMETERS}),
        ({"models": (_model(SHA_B),)}, {K.MODEL_DIGEST}),
        ({"template_sha256": SHA_B}, {K.TEMPLATE_DIGEST}),
        ({"engine": EngineComponent(engine_id="e.a", version="2")}, {K.ENGINE_VERSION}),
        ({"recovery_policy": _policy(3)}, {K.RECOVERY_POLICY}),
        ({"upstream_active": False}, {K.UPSTREAM_BINDING}),
        ({"version_state": AssetState.RETIRED}, {K.VERSION_RETIRED}),
        ({"version_state": AssetState.CORRUPT}, {K.VERSION_CORRUPT}),
        (
            {"slot_definition": (MediaType.VIDEO, SlotConstraints(min_width=1))},
            {K.SLOT_DEFINITION},
        ),
        ({"slot_active": False}, {K.SLOT_RETIRED}),
    ],
)
def test_each_row_is_classified_on_its_own(kw: dict[str, Any], expected: set[ChangeKind]) -> None:
    assert classify(view(**kw)) == expected


@pytest.mark.parametrize(
    ("kw", "key"),
    [
        ({"width": 320}, "width"),
        ({"height": 240}, "height"),
        ({"duration_ms": 1000}, "duration_s"),
    ],
)
def test_a_declared_adaptable_field_is_an_execution_change(kw: dict[str, Any], key: str) -> None:
    assert classify(view(creative=creative(**kw)), (key, "tiling")) == {K.EXECUTION_PARAMETERS}


def test_fps_can_never_be_declared_adaptable() -> None:
    with pytest.raises(DomainValidationError) as err:
        classify(view(), ("fps",))
    assert err.value.issues[0].code == "spec.execution_only_reserved"


def test_unresolved_specs_can_be_compared() -> None:
    old = view(creative=creative(seed=None, references=(_ref(None),)))
    new = view(creative=creative(seed=None, references=(_ref(None),), prompt="x"))
    assert set(classify_changes(old, new, execution_only_keys=())) == {K.PROMPT}
    resolved = view(creative=creative(seed=None))
    assert set(classify_changes(old, resolved, execution_only_keys=())) == {K.INPUT_CONTENT}


def test_both_views_describe_the_same_kind_of_subject() -> None:
    with pytest.raises(DomainValidationError) as err:
        classify_changes(view(), view(creative=None), execution_only_keys=())
    assert err.value.issues[0].code == "invalidation.view"
    bare = IdentityView(version_state=AssetState.AVAILABLE)
    gone = IdentityView(version_state=AssetState.CORRUPT)
    assert classify_changes(bare, gone, execution_only_keys=()) == {K.VERSION_CORRUPT}


specs = st.builds(
    creative,
    operation=st.sampled_from([Operation.I2V, Operation.T2V]),
    binding_id=st.sampled_from(["cap.a", "cap.b"]),
    prompt=st.sampled_from([None, "", "x"]),
    negative_prompt=st.sampled_from([None, "x"]),
    width=st.sampled_from([None, 320, 640]),
    height=st.sampled_from([240, 480]),
    fps=st.sampled_from([None, 24, 24.0, "48/2", 30]),
    duration_ms=st.sampled_from([None, 1000]),
    seed=st.sampled_from([0, 7]),
    parameters=st.sampled_from([{}, {"k": 1}, {"k": 1.0}, {"k": True}]),
    references=st.sampled_from([(), (_ref(SHA_A),), (_ref(SHA_A, "v9"),), (_ref(SHA_B),)]),
)
adaptable = st.sets(st.sampled_from(["width", "height", "duration_s", "tiling"]))


@given(specs, specs, adaptable)
def test_identity_hash_is_equal_exactly_when_no_creative_row_changed(
    a: CreativeSpec, b: CreativeSpec, keys: set[str]
) -> None:
    _check_identity_invariant(a, b, keys)


@given(specs, adaptable, st.sampled_from(["width", "prompt", "fps", "seed"]), specs)
def test_identity_invariant_for_single_field_edits(
    base: CreativeSpec, keys: set[str], name: str, donor: CreativeSpec
) -> None:
    """Pairs that differ in one field only, so equal identities are exercised often."""
    values: dict[str, Any] = {
        "operation": base.operation,
        "binding_id": base.binding_id,
        "prompt": base.prompt,
        "negative_prompt": base.negative_prompt,
        "width": base.width,
        "height": base.height,
        "fps": base.fps,
        "duration_ms": base.duration_ms,
        "seed": base.seed,
        "parameters": base.parameters,
        "references": base.references,
    }
    values[name] = getattr(donor, name)
    _check_identity_invariant(base, CreativeSpec(**values), keys)


def _check_identity_invariant(a: CreativeSpec, b: CreativeSpec, keys: set[str]) -> None:
    moved = reserved_execution_only_keys(keys)
    same = TaskSpec(creative=a).identity_fingerprint(execution_only_reserved=moved) == TaskSpec(
        creative=b
    ).identity_fingerprint(execution_only_reserved=moved)
    found = classify_changes(
        IdentityView(creative=a), IdentityView(creative=b), execution_only_keys=keys
    )
    assert same == (not (found & CREATIVE_CHANGES))


# ---------------------------------------------------------------- row 19 and the continuity cascade


def _slot(**kw: Any) -> Slot:
    base: dict[str, Any] = {
        "slot_id": "slot_1",
        "project_id": "proj_1",
        "owner_kind": SlotOwnerKind.SHOT,
        "owner_id": "shot_1",
        "role": "main",
        "direction": SlotDirection.OUTPUT,
        "media_type": MediaType.VIDEO,
        "required": True,
    }
    base.update(kw)
    return Slot(**base)


@pytest.mark.parametrize(
    ("minimum", "metadata", "stale"),
    [
        (
            100,
            MediaMetadata(width=200, height=100),
            False,
        ),  # still fits: the selection is kept (I-1c)
        (300, MediaMetadata(width=200, height=100), True),
        (100, MediaMetadata(), True),  # unknown never passes
    ],
)
def test_a_slot_definition_change_stales_only_if_incompatible(
    minimum: int, metadata: MediaMetadata, stale: bool
) -> None:
    before = _slot()
    after = _slot(constraints=SlotConstraints(min_width=minimum))
    changes = classify_changes(
        IdentityView(slot_definition=before.definition),
        IdentityView(slot_definition=after.definition),
        execution_only_keys=(),
    )
    assert changes == {K.SLOT_DEFINITION}
    asset: dict[str, Any] = {
        "asset_id": "asset_1",
        "project_id": "proj_1",
        "media_type": MediaType.VIDEO,
        "name": "clip",
    }
    version: dict[str, Any] = {
        "version_id": "ver_1",
        "asset_id": "asset_1",
        "version_number": 1,
        "state": AssetState.AVAILABLE,
        "object_ref": ObjectRef(sha256=SHA_A, size_bytes=1),
        "metadata": metadata,
        "provenance": Provenance(origin=ProvenanceOrigin.IMPORTED, source_description="disk"),
    }
    compatible = slot_compatibility(after, Asset(**asset), AssetVersion(**version))
    found = stale_reasons(changes, T.SLOT_SELECTION, used=False, compatible=compatible)
    assert bool(found) is stale


def _binding(binding_id: str, slot_id: str, **kw: Any) -> SlotBinding:
    base: dict[str, Any] = {
        "slot_binding_id": binding_id,
        "slot_id": slot_id,
        "sequence": 1,
        "version_id": "ver_1",
        "sha256": SHA_A,
        "bound_by": SlotBinder.HUMAN,
        "bound_by_name": "ada",
        "bound_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    base.update(kw)
    return SlotBinding(**base)


def test_continuity_cascade() -> None:
    """A.6: rebinding S1.main stales S2.start_frame's selection; rebinding that changes S2's identity."""
    rows = (
        _binding("sb_1", "s1_main", state=SlotBindingState.SUPERSEDED),
        _binding("sb_2", "s2_start", upstream_slot_binding_id="sb_1"),
        _binding("sb_3", "s1_main", sequence=2, supersedes_slot_binding_id="sb_1"),
    )
    assert stale_continuity_bindings(rows) == ("sb_2",)
    upstream = classify_changes(
        IdentityView(upstream_active=True),
        IdentityView(upstream_active=False),
        execution_only_keys=(),
    )
    reasons = stale_reasons(upstream, T.SLOT_SELECTION, used=False, compatible=None)
    assert reasons == (K.UPSTREAM_BINDING,)
    assert stale_reasons(upstream, T.TAKE_REVIEW, used=False, compatible=None) == ()
    record = Approval(
        approval_id="apv_1",  # type: ignore[arg-type]
        subject=ApprovalSubject(kind=ApprovalSubjectKind.SLOT_BINDING, subject_id="sb_2"),
        purpose=ApprovalPurpose.SELECTION,
        state=ApprovalState.STALE,
        stale_at=datetime(2026, 1, 2, tzinfo=UTC),
        stale_reason="the upstream binding changed",
        stale_codes=reasons,
    )
    assert record.stale_codes == (K.UPSTREAM_BINDING,)

    # S2.start_frame is then rebound to other content: S2's resolved inputs and identity change.
    rebound = classify(view(creative=creative(references=(_ref(SHA_B, "v2"),))))
    assert rebound == {K.INPUT_CONTENT}
    assert stale_reasons(rebound, T.TAKE_REVIEW, used=False, compatible=None) == (K.INPUT_CONTENT,)


# ---------------------------------------------------------------- shot transitions (D.4)

DRAFT, READY, GENERATING, IN_REVIEW, APPROVED, CANCELED = (
    ShotState.DRAFT,
    ShotState.READY,
    ShotState.GENERATING,
    ShotState.IN_REVIEW,
    ShotState.APPROVED,
    ShotState.CANCELED,
)


def test_an_approved_shot_may_return_to_ready() -> None:
    assert SHOT_TRANSITIONS.can_transition(APPROVED, READY)


@pytest.mark.parametrize(
    ("old", "changes", "resolvable", "in_flight", "expected"),
    [
        (APPROVED, {K.PROMPT}, True, False, READY),
        (APPROVED, {K.PROMPT}, False, False, DRAFT),
        (APPROVED, {K.PROMPT}, True, True, GENERATING),
        (APPROVED, {K.SLOT_RETIRED}, True, False, READY),
        (APPROVED, {K.EXECUTION_PARAMETERS, K.ENGINE_VERSION}, True, False, APPROVED),
        (APPROVED, {K.VERSION_CORRUPT}, True, False, APPROVED),
        (IN_REVIEW, {K.SEED}, True, False, READY),
        (IN_REVIEW, {K.MODEL_DIGEST}, True, False, IN_REVIEW),
        (IN_REVIEW, {K.INPUT_CONTENT}, False, True, DRAFT),
        (READY, {K.PROMPT}, True, False, READY),
        (READY, {K.PROMPT}, False, False, DRAFT),
        (DRAFT, {K.PROMPT}, True, False, DRAFT),
        (GENERATING, {K.PROMPT}, False, True, GENERATING),
        (CANCELED, {K.PROMPT}, False, False, CANCELED),
    ],
)
def test_shot_state_after_apply(
    old: ShotState,
    changes: set[ChangeKind],
    resolvable: bool,
    in_flight: bool,
    expected: ShotState,
) -> None:
    found = shot_state_after_apply(old, changes, resolvable, take_in_flight=in_flight)
    assert found is expected


@given(st.sampled_from(list(ShotState)), changes_sets, st.booleans(), st.booleans())
def test_the_helper_only_proposes_table_edges(
    old: ShotState, changes: set[ChangeKind], resolvable: bool, in_flight: bool
) -> None:
    new = shot_state_after_apply(old, changes, resolvable, take_in_flight=in_flight)
    assert new is old or SHOT_TRANSITIONS.can_transition(old, new)
