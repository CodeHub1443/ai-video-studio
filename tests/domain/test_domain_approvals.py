"""Approvals (design D.1, D.3): staleness records, as-of evaluation, one current decision, authority rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from studio.domain.errors import DomainValidationError
from studio.domain.fingerprint import EngineComponent, Fingerprint, FingerprintKind
from studio.domain.invalidation import ChangeKind
from studio.domain.production import (
    CreativeSpec,
    ExecutionSpec,
    Project,
    Scene,
    Shot,
    Take,
    check_adapted_keys,
)
from studio.domain.recovery import (
    AdmissionRefusal,
    AttemptEndCause,
    AttemptInitiator,
    ErrorClass,
    JobFailure,
    RecoveryPolicySnapshot,
    TakeOrigin,
)
from studio.domain.slots import Slot, SlotDirection, SlotOwnerKind
from studio.domain.states import (
    APPROVAL_TRANSITIONS,
    ApprovalState,
    AttemptState,
    JobState,
    TakeState,
)
from studio.domain.validation import DomainSnapshot, validate_snapshot
from studio.domain.vocab import MediaType, Operation
from studio.domain.workflow import (
    _PURPOSE_SUBJECTS,
    Approval,
    ApprovalAuthority,
    ApprovalPurpose,
    ApprovalSubject,
    ApprovalSubjectKind,
    Attempt,
    Job,
    TaskSpec,
    approval_valid_at,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
HUMAN, POLICY = ApprovalAuthority.HUMAN, ApprovalAuthority.PRE_AUTHORIZED_POLICY
ADAPT = ApprovalPurpose.RESOURCE_ADAPTATION
REVIEW = ApprovalPurpose.CONTENT_REVIEW
SUBJECT = ApprovalSubjectKind


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def _code(excinfo: pytest.ExceptionInfo[DomainValidationError]) -> str:
    return excinfo.value.issues[0].code


def approval(
    approval_id: str = "apv_1",
    *,
    subject_id: str = "take_2",
    kind: ApprovalSubjectKind = SUBJECT.TAKE,
    purpose: ApprovalPurpose = ADAPT,
    state: ApprovalState = ApprovalState.APPROVED,
    authority: ApprovalAuthority = HUMAN,
    decided: int | None = 0,
    stale: int = 10,
    **kw: Any,
) -> Approval:
    base: dict[str, Any] = {
        "approval_id": approval_id,
        "subject": ApprovalSubject(kind=kind, subject_id=subject_id),
        "purpose": purpose,
        "state": state,
        "authority": authority,
        "policy_ref": "policy.exec_adaptation" if authority is POLICY else None,
    }
    decided_states = (ApprovalState.APPROVED, ApprovalState.REJECTED, ApprovalState.STALE)
    if state in decided_states and decided is not None:
        base["decided_at"] = at(decided)
        base["decided_by"] = "ada" if authority is HUMAN else None
    if state is ApprovalState.STALE:
        base["stale_at"] = at(stale)
        base["stale_reason"] = "something changed"
    base.update(kw)
    return Approval(**base)


# ---------------------------------------------------------------- the record


def test_stale_records_when_and_why() -> None:
    record = approval(state=ApprovalState.STALE, stale_codes=(ChangeKind.PROMPT, ChangeKind.SEED))
    assert record.stale_at == at(10)
    assert record.stale_codes == (ChangeKind.PROMPT, ChangeKind.SEED)
    # A superseding human decision makes the old record stale without any matrix change.
    assert approval(state=ApprovalState.STALE).stale_codes == ()


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"state": ApprovalState.STALE, "stale_at": None}, "approval.stale_at"),
        ({"state": ApprovalState.APPROVED, "stale_at": at(5)}, "approval.stale_at"),
        ({"state": ApprovalState.STALE, "stale_at": datetime(2026, 1, 2)}, "time.naive"),
        ({"state": ApprovalState.STALE, "decided": 5, "stale": 4}, "approval.stale_at"),
        ({"state": ApprovalState.APPROVED, "stale_codes": (ChangeKind.SEED,)}, "approval.stale"),
        (
            {"state": ApprovalState.STALE, "stale_codes": (ChangeKind.SEED, ChangeKind.SEED)},
            "approval.stale_codes",
        ),
        ({"state": ApprovalState.STALE, "stale_codes": ("seed",)}, "approval.stale_codes"),
        ({"state": ApprovalState.STALE, "decided_by": None}, "approval.decided_by"),
        (
            {"state": ApprovalState.STALE, "decided": None, "decided_by": "ada"},
            "approval.decided_at",
        ),
    ],
)
def test_stale_field_rules(kw: dict[str, Any], code: str) -> None:
    with pytest.raises(DomainValidationError) as err:
        approval(**kw)
    assert _code(err) == code


def test_rejection_is_final() -> None:
    assert APPROVAL_TRANSITIONS.is_terminal(ApprovalState.REJECTED)
    assert APPROVAL_TRANSITIONS.successors(ApprovalState.APPROVED) == {ApprovalState.STALE}


@pytest.mark.parametrize("kind", [SUBJECT.TAKE, SUBJECT.ASSET_VERSION])
def test_content_review_is_human_only(kind: ApprovalSubjectKind) -> None:
    with pytest.raises(DomainValidationError) as err:
        approval(purpose=REVIEW, kind=kind, authority=POLICY)
    assert _code(err) == "approval.content_review_authority"
    assert approval(purpose=REVIEW, kind=kind).authority is HUMAN


def test_selection_is_a_human_decision_on_a_slot_binding() -> None:
    selection = ApprovalPurpose.SELECTION
    assert approval(purpose=selection, kind=SUBJECT.SLOT_BINDING).purpose is selection
    with pytest.raises(DomainValidationError) as err:
        approval(purpose=selection, kind=SUBJECT.SLOT_BINDING, authority=POLICY)
    assert _code(err) == "approval.selection_authority"
    with pytest.raises(DomainValidationError) as err2:
        approval(purpose=selection, kind=SUBJECT.TAKE)
    assert _code(err2) == "approval.subject"
    with pytest.raises(DomainValidationError) as err3:
        approval(purpose=REVIEW, kind=SUBJECT.SLOT_BINDING)
    assert _code(err3) == "approval.subject"


def test_a_gate_decision_is_human_only() -> None:
    """R-17."""
    decision = ApprovalPurpose.GATE_DECISION
    made = approval(purpose=decision, kind=SUBJECT.GATE, authority=HUMAN)
    assert made.authority is HUMAN
    with pytest.raises(DomainValidationError) as err:
        approval(purpose=decision, kind=SUBJECT.GATE, authority=POLICY)
    assert _code(err) == "approval.gate_authority"


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("authority", "human"),
        ("authority", "pre_authorized_policy"),
        ("purpose", "resource_adaptation"),
        ("state", "approved"),
    ],
)
def test_the_fields_that_drive_approval_rules_are_enum_members(name: str, raw: str) -> None:
    """A raw string would slip past the ``is`` checks, e.g. a raw purpose past the R-14 policy rule."""
    values: dict[str, Any] = {
        "approval_id": "apv_1",
        "subject": ApprovalSubject(kind=SUBJECT.TAKE, subject_id="take_2"),
        "purpose": ADAPT,
        "state": ApprovalState.APPROVED,
        "authority": POLICY,
        "policy_ref": None if raw == "human" else "policy.exec_adaptation",
        "decided_by": "ada",
        "decided_at": T0,
    }
    values[name] = raw
    with pytest.raises(DomainValidationError) as err:
        Approval(**values)
    assert _code(err) == f"approval.{name}"


def test_the_approval_subject_kind_is_an_enum_member() -> None:
    raw: Any = "take"
    with pytest.raises(DomainValidationError) as err:
        ApprovalSubject(kind=raw, subject_id="take_2")
    assert _code(err) == "approval.subject.kind"


def test_purpose_subject_table_is_read_only_and_total() -> None:
    assert set(_PURPOSE_SUBJECTS) == set(ApprovalPurpose)
    assert _PURPOSE_SUBJECTS[ApprovalPurpose.SELECTION] == {SUBJECT.SLOT_BINDING}
    mutable: Any = _PURPOSE_SUBJECTS
    with pytest.raises(TypeError):
        mutable[REVIEW] = frozenset()


# ---------------------------------------------------------------- as-of evaluation (DM-2)


@pytest.mark.parametrize(
    ("kw", "when", "valid"),
    [
        ({}, 0, True),  # decided exactly then
        ({}, 5, True),
        ({"decided": 5}, 4, False),  # decided later
        ({"state": ApprovalState.STALE, "stale": 10}, 5, True),  # went stale afterwards
        ({"state": ApprovalState.STALE, "stale": 10}, 10, False),  # already stale then
        ({"state": ApprovalState.STALE, "stale": 10}, 11, False),
        ({"state": ApprovalState.STALE, "decided": None}, 5, False),  # stale while pending
        ({"state": ApprovalState.REJECTED}, 5, False),
        ({"state": ApprovalState.PENDING}, 5, False),
        ({"state": ApprovalState.CANCELED}, 5, False),
    ],
)
def test_approval_valid_at(kw: dict[str, Any], when: int, valid: bool) -> None:
    assert approval_valid_at(approval(**kw), at(when)) is valid


def test_approval_valid_at_needs_an_aware_time() -> None:
    with pytest.raises(DomainValidationError) as err:
        approval_valid_at(approval(), datetime(2026, 1, 1))
    assert _code(err) == "time.naive"


# ---------------------------------------------------------------- snapshot helpers


def creative(**kw: Any) -> CreativeSpec:
    base: dict[str, Any] = {
        "operation": Operation.T2I,
        "binding_id": "cap.t2i",
        "prompt": "a red apple",
        "width": 1024,
        "height": 1024,
        "seed": 42,
    }
    base.update(kw)
    return CreativeSpec(**base)


IDENT = Fingerprint(kind=FingerprintKind.CREATIVE_IDENTITY, digest="aa" * 32)
TASKFP = Fingerprint(kind=FingerprintKind.TASK_FINGERPRINT, digest="cc" * 32)


def take(take_id: str = "take_1", number: int = 1, **kw: Any) -> Take:
    base: dict[str, Any] = {
        "take_id": take_id,
        "shot_id": "shot_1",
        "number": number,
        "identity_hash": IDENT,
        "task_fingerprint": TASKFP,
        "seed": 42,
    }
    base.update(kw)
    return Take(**base)


def adapted(**kw: Any) -> Take:
    base: dict[str, Any] = {
        "origin": TakeOrigin.RESOURCE_ADAPTATION,
        "source_take_id": "take_1",
        "reason": "does not fit",
        "adapted_keys": ("tiling",),
        "adaptation_approval_id": "apv_1",
    }
    base.update(kw)
    return take("take_2", 2, **base)


def output_slot() -> Slot:
    """Every shot needs an output slot (design A.4)."""
    base: dict[str, Any] = {
        "slot_id": "slot_out",
        "project_id": "proj_1",
        "owner_kind": SlotOwnerKind.SHOT,
        "owner_id": "shot_1",
        "role": "main",
        "direction": SlotDirection.OUTPUT,
        "media_type": MediaType.IMAGE,
        "required": True,
    }
    return Slot(**base)


def codes(**parts: Any) -> list[str]:
    project: dict[str, Any] = {"project_id": "proj_1", "slug": "p", "title": "T"}
    scene: dict[str, Any] = {
        "scene_id": "scene_1",
        "project_id": "proj_1",
        "ordinal": 1,
        "title": "S",
    }
    shot: dict[str, Any] = {
        "shot_id": "shot_1",
        "scene_id": "scene_1",
        "ordinal": 1,
        "title": "Shot",
        "creative": creative(),
    }
    snapshot = DomainSnapshot(
        project=Project(**project),
        scenes=(Scene(**scene),),
        shots=(Shot(**shot),),
        slots=(output_slot(),),
        **parts,
    )
    return [i.code for i in validate_snapshot(snapshot)]


def job(state: JobState, **kw: Any) -> Job:
    base: dict[str, Any] = {
        "job_id": "job_1",
        "project_id": "proj_1",
        "take_id": "take_2",
        "task": TaskSpec(creative=creative()),
        "state": state,
        "identity_hash": IDENT,
        "task_fingerprint": TASKFP,
        "recovery_policy": RecoveryPolicySnapshot.no_automatic_recovery(),
    }
    base.update(kw)
    return Job(**base)


def running(started: int) -> dict[str, tuple[Any, ...]]:
    """A job of take_2 with one running attempt that started at ``started``."""
    attempt: dict[str, Any] = {
        "attempt_id": "att_1",
        "job_id": "job_1",
        "number": 1,
        "initiated_by": AttemptInitiator.AUTOMATIC,
        "state": AttemptState.RUNNING,
        "started_at": at(started),
    }
    return {"jobs": (job(JobState.RUNNING),), "attempts": (Attempt(**attempt),)}


# ---------------------------------------------------------------- adapted keys


def test_adapted_takes_name_their_adapted_keys() -> None:
    assert adapted(adapted_keys=("tiling", "width")).adapted_keys == ("tiling", "width")
    for bad in ((), ("tiling", "tiling"), ("not a key",), (1,)):
        with pytest.raises(DomainValidationError) as err:
            adapted(adapted_keys=bad)
        assert _code(err) == "take.adapted_keys"
    with pytest.raises(DomainValidationError) as err2:
        take(adapted_keys=("tiling",))
    assert _code(err2) == "take.adapted_keys"


def test_check_adapted_keys_is_the_callers_policy_check() -> None:
    subject = adapted(adapted_keys=("tiling", "offload"))
    assert check_adapted_keys(subject, {"tiling", "offload", "width"}) == ()
    issues = check_adapted_keys(subject, {"tiling"})
    assert [i.code for i in issues] == ["take.adapted_key_undeclared"]
    assert issues[0].path == "take.adapted_keys.offload"
    # A field that is always part of the identity can never be adapted, whatever the list says.
    creative_key = adapted(adapted_keys=("prompt",))
    assert [i.code for i in check_adapted_keys(creative_key, {"prompt"})] == [
        "take.adapted_key_creative"
    ]
    assert check_adapted_keys(take(), ()) == ()


# ---------------------------------------------------------------- authority (UD-6, R-14)


def _pair(
    new_spec: CreativeSpec,
    execution: dict[str, Any],
    adapted_keys: tuple[str, ...],
    moved: tuple[str, ...] = (),
) -> tuple[Take, Take]:
    """A source take and its adaptation, with real fingerprints."""

    def prints(spec: CreativeSpec, parameters: dict[str, Any]) -> dict[str, Any]:
        task = TaskSpec(creative=spec, execution=ExecutionSpec(parameters=parameters))
        return {
            "identity_hash": task.identity_fingerprint(execution_only_reserved=moved),
            "task_fingerprint": task.task_fingerprint(
                models=(),
                template_sha256=None,
                engine=EngineComponent(engine_id="e.a", version="1"),
                execution_only_reserved=moved,
            ),
        }

    source = take(**prints(creative(), {}))
    return source, adapted(adapted_keys=adapted_keys, **prints(new_spec, execution))


def test_a_tiling_only_adaptation_may_be_authorized_by_policy() -> None:
    source, result = _pair(creative(), {"tiling": True}, ("tiling",))
    assert source.identity_hash == result.identity_hash
    assert source.task_fingerprint != result.task_fingerprint
    assert codes(takes=(source, result), approvals=(approval(authority=POLICY),)) == []


def test_an_undeclared_width_change_alters_identity_and_needs_a_human() -> None:
    source, result = _pair(creative(width=512), {}, ("width",))
    assert source.identity_hash != result.identity_hash
    by_policy = codes(takes=(source, result), approvals=(approval(authority=POLICY),))
    assert by_policy == ["approval.adaptation_authority"]
    assert codes(takes=(source, result), approvals=(approval(),)) == []


def test_a_declared_width_change_keeps_identity_and_may_use_a_policy() -> None:
    source, result = _pair(creative(width=512), {}, ("width",), moved=("width",))
    assert source.identity_hash == result.identity_hash
    assert codes(takes=(source, result), approvals=(approval(authority=POLICY),)) == []


@pytest.mark.parametrize("state", [ApprovalState.PENDING, ApprovalState.APPROVED])
def test_policy_authority_needs_an_adapted_take_with_a_known_source(state: ApprovalState) -> None:
    record = approval(subject_id="take_1", state=state, authority=POLICY)
    assert codes(takes=(take(),), approvals=(record,)) == ["approval.adaptation_authority"]
    orphan = adapted(source_take_id="take_9")
    found = codes(takes=(take(), orphan), approvals=(approval(authority=POLICY),))
    assert sorted(found) == ["approval.adaptation_authority", "ref.missing"]


# ---------------------------------------------------------------- as-of, applied to adapted takes


def _started(record: Approval, started: int = 5) -> list[str]:
    subject = adapted(state=TakeState.GENERATING)
    return codes(takes=(take(), subject), approvals=(record,), **running(started))


def test_later_staleness_never_invalidates_a_started_adapted_take() -> None:
    assert _started(approval()) == []
    assert _started(approval(state=ApprovalState.STALE, stale=10)) == []


@pytest.mark.parametrize(
    "record",
    [
        approval(state=ApprovalState.STALE, stale=3),  # stale before the start
        approval(decided=6),  # decided after the start
        approval(state=ApprovalState.PENDING),
        approval(state=ApprovalState.REJECTED),
    ],
)
def test_an_adapted_take_must_start_under_a_valid_approval(record: Approval) -> None:
    assert _started(record) == ["state.adaptation"]


def test_a_started_job_is_checked_whatever_the_take_state_says() -> None:
    record = approval(state=ApprovalState.PENDING)
    found = codes(takes=(take(), adapted()), approvals=(record,), **running(5))
    assert found == ["state.adaptation"]


def test_before_any_start_the_approval_must_be_approved_now() -> None:
    generating = adapted(state=TakeState.GENERATING)
    queued = (job(JobState.QUEUED),)
    assert codes(takes=(take(), generating), approvals=(approval(),), jobs=queued) == []
    stale = approval(state=ApprovalState.STALE)
    assert codes(takes=(take(), generating), approvals=(stale,), jobs=queued) == [
        "state.adaptation"
    ]
    # A planned take that nothing has started needs no approval yet.
    assert codes(takes=(take(), adapted()), approvals=(stale,)) == []


def test_an_adapted_take_refused_at_admission_outlives_its_approval() -> None:
    """Failed without any attempt: the approval was never used, so its later staleness is irrelevant."""
    refusal = JobFailure(
        error_class=ErrorClass.RESOURCE,
        detail="does not fit",
        refusal=AdmissionRefusal.EXCEEDS_CAPACITY,
    )
    refused: dict[str, Any] = {
        "takes": (take(), adapted(state=TakeState.FAILED)),
        "jobs": (job(JobState.FAILED, failure=refusal),),
    }
    assert codes(approvals=(approval(),), **refused) == []
    assert codes(approvals=(approval(state=ApprovalState.STALE),), **refused) == []


def test_a_failed_adapted_take_that_started_is_judged_at_its_start() -> None:
    failed: dict[str, Any] = {
        "attempt_id": "att_1",
        "job_id": "job_1",
        "number": 1,
        "initiated_by": AttemptInitiator.AUTOMATIC,
        "state": AttemptState.FAILED,
        "error_class": ErrorClass.RESOURCE,
        "cause": AttemptEndCause.ENGINE,
        "started_at": at(5),
        "finished_at": at(6),
    }
    parts: dict[str, Any] = {
        "takes": (take(), adapted(state=TakeState.FAILED)),
        "jobs": (job(JobState.FAILED),),
        "attempts": (Attempt(**failed),),
    }
    assert codes(approvals=(approval(state=ApprovalState.STALE, stale=10),), **parts) == []
    stale_before = approval(state=ApprovalState.STALE, stale=3)
    assert codes(approvals=(stale_before,), **parts) == ["state.adaptation"]


# ---------------------------------------------------------------- one current decision (DM-9)


@pytest.mark.parametrize(
    "state", [ApprovalState.PENDING, ApprovalState.APPROVED, ApprovalState.REJECTED]
)
def test_at_most_one_current_approval_per_subject_and_purpose(state: ApprovalState) -> None:
    first = approval("apv_a", subject_id="take_1", purpose=REVIEW)
    second = approval("apv_b", subject_id="take_1", purpose=REVIEW, state=state)
    assert codes(takes=(take(),), approvals=(first, second)) == ["approval.multiple_current"]


def test_stale_and_canceled_records_are_history() -> None:
    records = (
        approval("apv_a", subject_id="take_1", purpose=REVIEW),
        approval("apv_b", subject_id="take_1", purpose=REVIEW, state=ApprovalState.STALE),
        approval("apv_c", subject_id="take_1", purpose=REVIEW, state=ApprovalState.CANCELED),
    )
    assert codes(takes=(take(),), approvals=records) == []


def test_a_rejected_take_needs_a_current_rejected_review() -> None:
    rejected = take(state=TakeState.REJECTED)
    assert codes(takes=(rejected,)) == ["state.take_rejection"]
    approved = approval(subject_id="take_1", purpose=REVIEW)
    assert codes(takes=(rejected,), approvals=(approved,)) == ["state.take_rejection"]
    record = approval(subject_id="take_1", purpose=REVIEW, state=ApprovalState.REJECTED)
    assert codes(takes=(rejected,), approvals=(record,)) == []
