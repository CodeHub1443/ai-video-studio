"""Every enum-typed field of every domain dataclass rejects a raw string (B-29 F-3, T-19; R-19).

A ``StrEnum`` member equals its text, so a raw string would pass ``==`` and ``in`` but slip past the ``is``
checks of the rules. The fields are found by introspection, so a new one fails here until it is checked."""

from __future__ import annotations

import dataclasses
import importlib
import pkgutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from enum import Enum, StrEnum
from types import NoneType, UnionType
from typing import (
    Any,
    Literal,
    NewType,
    TypeAliasType,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

import pytest

import studio.domain
from studio.domain.assets import (
    Asset,
    AssetVersion,
    LineageEdge,
    LineageRelation,
    ObjectRef,
    Provenance,
    ProvenanceOrigin,
    RightsInfo,
)
from studio.domain.breaker import AttemptInterruption, BreakerEvent, BreakerEventKind, JobTransition
from studio.domain.canonical import ParamMap
from studio.domain.errors import DomainValidationError
from studio.domain.fingerprint import Fingerprint, FingerprintKind
from studio.domain.ids import JobId
from studio.domain.invalidation import IdentityView
from studio.domain.production import CreativeSpec, Project, Shot, Take
from studio.domain.recovery import (
    RECOVERY_RULES,
    AttemptEndCause,
    AttemptInitiator,
    ErrorClass,
    JobFailure,
    RecoveryKind,
    RecoveryPolicySnapshot,
)
from studio.domain.slots import (
    Slot,
    SlotBinder,
    SlotBinding,
    SlotDirection,
    SlotLink,
    SlotLinkRelation,
    SlotOwnerKind,
)
from studio.domain.states import AssetState, AttemptState, JobState
from studio.domain.vocab import MediaType, Operation
from studio.domain.workflow import (
    Approval,
    ApprovalPurpose,
    ApprovalSubject,
    ApprovalSubjectKind,
    Attempt,
    Dependency,
    Gate,
    Job,
    NodeKind,
    NodeRef,
    TaskSpec,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
SHA = "11" * 32
IDENT = Fingerprint(kind=FingerprintKind.CREATIVE_IDENTITY, digest=SHA)
TASKFP = Fingerprint(kind=FingerprintKind.TASK_FINGERPRINT, digest=SHA)
IMPORTED = Provenance(origin=ProvenanceOrigin.IMPORTED, source_description="disk")
CREATIVE = CreativeSpec(operation=Operation.T2I)
SUBJECT = ApprovalSubject(kind=ApprovalSubjectKind.TAKE, subject_id="take_1")

# "Class.field" -> the issue code that rejects a raw string there. One code per field.
CODES = {
    "Approval.authority": "approval.authority",
    "Approval.purpose": "approval.purpose",
    "Approval.state": "approval.state",
    "ApprovalSubject.kind": "approval.subject.kind",
    "Asset.media_type": "asset.media_type",
    "AssetVersion.state": "version.state",
    "Attempt.cause": "attempt.cause",
    "Attempt.error_class": "attempt.error_class",
    "Attempt.initiated_by": "attempt.initiated_by",
    "Attempt.origin": "attempt.origin",
    "Attempt.state": "attempt.state",
    "AttemptInterruption.cause": "interruption.cause",
    "AttemptInterruption.source": "interruption.source",
    "BreakerEvent.kind": "breaker.kind",
    "CreativeSpec.operation": "creative.operation",
    "Dependency.kind": "dependency.kind",
    "Fingerprint.kind": "fingerprint.kind",
    "Gate.state": "gate.state",
    "IdentityView.version_state": "view.version_state",
    "Job.state": "job.state",
    "JobFailure.error_class": "failure.error_class",
    "JobFailure.refusal": "failure.refusal",
    "JobTransition.source": "job_transition.source",
    "JobTransition.target": "job_transition.target",
    "LineageEdge.relation": "lineage.relation",
    "NodeRef.kind": "node.kind",
    "Project.state": "project.state",
    "Provenance.origin": "provenance.origin",
    "RecoveryRule.budget": "recovery_rule.budget",
    "RecoveryRule.identity": "recovery_rule.identity",
    "RecoveryRule.kind": "recovery_rule.kind",
    "RecoveryRule.seed": "recovery_rule.seed",
    "RightsInfo.commercial_use": "rights.commercial_use",
    "Shot.state": "shot.state",
    "Slot.cardinality": "slot.cardinality",
    "Slot.direction": "slot.direction",
    "Slot.media_type": "slot.media_type",
    "Slot.owner_kind": "slot.owner_kind",
    "Slot.state": "slot.state",
    "SlotBinding.bound_by": "slot_binding.bound_by",
    "SlotBinding.state": "slot_binding.state",
    "SlotLink.relation": "slot_link.relation",
    "Take.origin": "take.origin",
    "Take.state": "take.state",
}

# Fields that hold enums inside a container or a type parameter, so there is no single value to check here.
# ``stale_codes`` is checked element by element (approval.stale_codes); ``TransitionTable`` is generic.
NESTED = {"Approval.stale_codes", "TransitionTable.edges", "TransitionTable.initial"}


def _sample_job() -> Job:
    return Job(
        job_id="job_1",  # type: ignore[arg-type]
        project_id="proj_1",  # type: ignore[arg-type]
        task=TaskSpec(creative=CREATIVE),
        recovery_policy=RecoveryPolicySnapshot.no_automatic_recovery(),
    )


def _build(cls: type, **kw: Any) -> Any:
    return cls(**kw)


# One valid instance per class; every optional enum field of it is None.
SAMPLES: dict[str, Callable[[], Any]] = {
    "Approval": lambda: _build(
        Approval, approval_id="apv_1", subject=SUBJECT, purpose=ApprovalPurpose.CONTENT_REVIEW
    ),
    "ApprovalSubject": lambda: SUBJECT,
    "Asset": lambda: _build(
        Asset, asset_id="asset_1", project_id="proj_1", media_type=MediaType.IMAGE, name="n"
    ),
    "AssetVersion": lambda: _build(
        AssetVersion,
        version_id="ver_1",
        asset_id="asset_1",
        version_number=1,
        state=AssetState.AVAILABLE,
        object_ref=ObjectRef(sha256=SHA, size_bytes=1),
        provenance=IMPORTED,
    ),
    "Attempt": lambda: _build(
        Attempt,
        attempt_id="att_1",
        job_id="job_1",
        number=1,
        initiated_by=AttemptInitiator.AUTOMATIC,
    ),
    "AttemptInterruption": lambda: _build(
        AttemptInterruption,
        attempt_id="att_1",
        source=AttemptState.PENDING,
        cause=AttemptEndCause.STUDIO_PROCESS,
        finished_at=T0,
        interrupted_boot_id="boot_1",
    ),
    "BreakerEvent": lambda: _build(
        BreakerEvent,
        event_id="ev_1",
        kind=BreakerEventKind.RESET,
        sequence=1,
        at=T0,
        by_name="ada",
    ),
    "CreativeSpec": lambda: CREATIVE,
    "Dependency": lambda: Dependency(
        upstream=NodeRef(kind=NodeKind.JOB, node_id="job_1"),
        downstream=NodeRef(kind=NodeKind.JOB, node_id="job_2"),
    ),
    "Fingerprint": lambda: IDENT,
    "Gate": lambda: _build(Gate, gate_id="gate_1", project_id="proj_1", title="t"),
    "IdentityView": IdentityView,
    "Job": _sample_job,
    "JobFailure": lambda: JobFailure(error_class=ErrorClass.RESOURCE, detail="d"),
    "JobTransition": lambda: JobTransition(
        job_id="job_1", source=JobState.RUNNING, target=JobState.INTERRUPTED
    ),
    "LineageEdge": lambda: _build(
        LineageEdge,
        parent_version_id="ver_1",
        child_version_id="ver_2",
        relation=LineageRelation.INPUT,
    ),
    "NodeRef": lambda: NodeRef(kind=NodeKind.JOB, node_id="job_1"),
    "Project": lambda: _build(Project, project_id="proj_1", slug="p", title="t"),
    "Provenance": lambda: IMPORTED,
    "RecoveryRule": lambda: RECOVERY_RULES[RecoveryKind.REPRODUCTION],
    "RightsInfo": RightsInfo,
    "Shot": lambda: _build(
        Shot, shot_id="shot_1", scene_id="scene_1", ordinal=1, title="t", creative=CREATIVE
    ),
    "Slot": lambda: _build(
        Slot,
        slot_id="slot_1",
        project_id="proj_1",
        owner_kind=SlotOwnerKind.SHOT,
        owner_id="shot_1",
        role="main",
        direction=SlotDirection.OUTPUT,
        media_type=MediaType.VIDEO,
        required=True,
    ),
    "SlotBinding": lambda: _build(
        SlotBinding,
        slot_binding_id="sb_1",
        slot_id="slot_1",
        sequence=1,
        version_id="ver_1",
        sha256=SHA,
        bound_by=SlotBinder.HUMAN,
        bound_by_name="ada",
        bound_at=T0,
    ),
    "SlotLink": lambda: _build(
        SlotLink,
        upstream_slot_id="slot_1",
        downstream_slot_id="slot_2",
        relation=SlotLinkRelation.SAME_CONTENT,
    ),
    "Take": lambda: _build(
        Take,
        take_id="take_1",
        shot_id="shot_1",
        number=1,
        identity_hash=IDENT,
        task_fingerprint=TASKFP,
        seed=1,
    ),
}


def _dataclasses() -> Iterator[type]:
    for info in pkgutil.iter_modules(studio.domain.__path__):
        module = importlib.import_module(f"studio.domain.{info.name}")
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and dataclasses.is_dataclass(value)
                and value.__module__ == module.__name__
            ):
                yield value


def _direct_enum(hint: Any) -> tuple[type[Enum], bool] | None:
    """``(enum, optional)`` for an annotation that is an Enum or an Optional Enum."""
    args = get_args(hint) if get_origin(hint) in (Union, UnionType) else (hint,)
    rest = [a for a in args if a is not NoneType]
    if len(rest) == 1 and isinstance(rest[0], type) and issubclass(rest[0], Enum):
        return rest[0], len(rest) != len(args)
    return None


def _mentions_enum(hint: Any) -> bool:
    if isinstance(hint, TypeVar):
        return _mentions_enum(hint.__bound__)
    if isinstance(hint, type) and issubclass(hint, Enum):
        return True
    return any(_mentions_enum(a) for a in get_args(hint))


def _field_hints() -> Iterator[tuple[str, Any]]:
    """``("Class.field", resolved annotation)`` for every field of every domain dataclass."""
    for cls in _dataclasses():
        params = {p.__name__: p for p in getattr(cls, "__type_params__", ())}
        hints = get_type_hints(cls, localns=params)
        for f in dataclasses.fields(cls):
            yield f"{cls.__name__}.{f.name}", hints[f.name]


def _scan() -> tuple[dict[str, tuple[type[Enum], bool]], set[str]]:
    direct: dict[str, tuple[type[Enum], bool]] = {}
    nested: set[str] = set()
    for name, hint in _field_hints():
        found = _direct_enum(hint)
        if found is not None:
            assert name not in direct, f"two domain classes share the name {name.split('.')[0]}"
            direct[name] = found
        elif _mentions_enum(hint):
            nested.add(name)
    return direct, nested


def _hidden(
    hint: Any, behind: str | None = None, seen: frozenset[object] = frozenset()
) -> list[str]:
    """What in ``hint`` the scan above cannot see (B-32 F-3): any ``Literal`` (a closed value set that is no
    enum), and an enum reached through a PEP 695 type alias or a ``NewType``. ``behind`` names the outermost
    such wrapper; a recursive alias is followed once."""
    if get_origin(hint) is Literal:
        return [f"{behind}: Literal" if behind else "Literal"]
    if isinstance(hint, type) and issubclass(hint, Enum):
        return [f"{behind}: {hint.__name__}"] if behind else []
    alias = hint if isinstance(hint, TypeAliasType) else get_origin(hint)
    if isinstance(alias, TypeAliasType):
        if alias in seen:
            return []
        inner = _hidden(alias.__value__, behind or alias.__name__, seen | {alias})
        return inner + [x for a in get_args(hint) for x in _hidden(a, behind, seen)]
    if isinstance(hint, NewType):
        return _hidden(hint.__supertype__, behind or hint.__name__, seen)
    if isinstance(hint, TypeVar):
        return _hidden(hint.__bound__, behind, seen)
    return [x for a in get_args(hint) for x in _hidden(a, behind, seen)]


ENUM_FIELDS, NESTED_FIELDS = _scan()


def test_every_enum_field_of_the_domain_is_listed() -> None:
    assert set(ENUM_FIELDS) == set(CODES)
    assert NESTED_FIELDS == NESTED


def test_no_domain_field_hides_an_enum() -> None:
    """Tripwire (B-32 F-3): a field typed by a ``Literal``, or by an enum behind a type alias or a ``NewType``,
    would escape the enum scan and so the raw-string checks. Use the enum itself (or ``Enum | None``)."""
    hidden = {name: found for name, hint in _field_hints() if (found := _hidden(hint))}
    assert hidden == {}


class _Tone(StrEnum):
    LIGHT = "light"


type _ToneAlias = _Tone
type _MaybeTone = _Tone | None
_ToneId = NewType("_ToneId", _Tone)

HIDDEN_FORMS = {
    "literal": Literal["light"],
    "optional_literal": Literal["light"] | None,
    "alias": _ToneAlias,
    "optional_alias": _MaybeTone,
    "alias_in_tuple": tuple[_ToneAlias, ...],
    "newtype": _ToneId,
    "optional_newtype": _ToneId | None,
}
VISIBLE_FORMS = {
    "enum": _Tone,
    "optional_enum": _Tone | None,
    "enum_tuple": tuple[_Tone, ...],
    "id_newtype": JobId,
    "recursive_alias": ParamMap,
}


@pytest.mark.parametrize("hint", list(HIDDEN_FORMS.values()), ids=list(HIDDEN_FORMS))
def test_the_tripwire_sees_each_hidden_form(hint: Any) -> None:
    assert _hidden(hint)
    assert _direct_enum(hint) is None


@pytest.mark.parametrize("hint", list(VISIBLE_FORMS.values()), ids=list(VISIBLE_FORMS))
def test_the_tripwire_passes_visible_and_enum_free_forms(hint: Any) -> None:
    assert _hidden(hint) == []


def test_each_field_has_its_own_code() -> None:
    assert len(set(CODES.values())) == len(CODES)


@pytest.mark.parametrize("name", sorted(CODES))
def test_a_raw_string_is_not_an_enum_member(name: str) -> None:
    class_name, field = name.split(".")
    kind, optional = ENUM_FIELDS[name]
    sample = SAMPLES[class_name]()
    assert type(sample).__name__ == class_name
    for member in kind:
        with pytest.raises(DomainValidationError) as err:
            dataclasses.replace(sample, **{field: str(member.value)})
        issue = err.value.issues[0]
        assert issue.code == CODES[name], member
        assert kind.__name__ in issue.message, member
    if optional:
        assert getattr(dataclasses.replace(sample, **{field: None}), field) is None


@pytest.mark.parametrize("raw", [k.value for k in BreakerEventKind])
def test_a_breaker_event_of_a_raw_kind_cannot_be_built(raw: str) -> None:
    """R-19: ``breaker_verdict`` would read a raw ``"reset"`` that names a binding as lifting its quarantine."""
    event: dict[str, Any] = {
        "event_id": "ev_1",
        "kind": raw,
        "sequence": 1,
        "at": T0,
        "by_name": "ada",
        "binding_id": "cap.t2i",
    }
    with pytest.raises(DomainValidationError) as err:
        BreakerEvent(**event)
    assert err.value.issues[0].code == "breaker.kind"
