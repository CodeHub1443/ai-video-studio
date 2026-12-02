"""Approval invalidation (UD-3, design D.2 and D.4): which changes make which recorded approvals stale.

``classify_changes`` compares two ``IdentityView`` values (the structured, pre-hash identity, execution and
environment components of a subject, plus slot and version facts) and names the matrix rows that apply.
``INVALIDATION_MATRIX`` says what each row does to each kind of approval; ``stale_reasons`` and
``advisory_reasons`` read it. Plan apply and asset-state changes call them and append the STALE transitions:
this module only computes.

Rows 1-10 are exactly the creative identity payload, so an equal ``identity_hash`` means none of them changed.
Rows 11-15 never make a take, version or selection approval stale: UD-3 holds by construction.

A cell says what happens to an approval of that kind *when the row concerns it*. Which approvals a change
concerns is the caller's selection: a retired version concerns take reviews only if it is a take output, and
gates only if gated on it; a creative change concerns the selections of the owner's OUTPUT slots; an upstream
change concerns the downstream binding.
"""

from __future__ import annotations

from collections.abc import Collection, Hashable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from studio.domain.canonical import canonical_json
from studio.domain.errors import fail
from studio.domain.fingerprint import EngineComponent, ModelComponent
from studio.domain.ids import check_optional_enum
from studio.domain.production import CreativeSpec, ExecutionSpec, reserved_execution_only_keys
from studio.domain.recovery import RecoveryPolicySnapshot
from studio.domain.states import AssetState, ShotState


class ChangeKind(StrEnum):
    """One row of the invalidation matrix, in the order of the design's table (D.2)."""

    # rows 1-10: creative identity
    OPERATION = "operation"
    CAPABILITY = "capability"
    PROMPT = "prompt"
    NEGATIVE_PROMPT = "negative_prompt"
    SEED = "seed"
    RESOLUTION = "resolution"  # width/height not declared adaptable
    FPS = "fps"
    DURATION = "duration"  # not declared adaptable
    CREATIVE_PARAMETERS = "creative_parameters"
    INPUT_CONTENT = "input_content"
    # row 11: execution, including declared-adaptable width, height and duration
    EXECUTION_PARAMETERS = "execution_parameters"
    # rows 12-14: environment
    MODEL_DIGEST = "model_digest"
    TEMPLATE_DIGEST = "template_digest"
    ENGINE_VERSION = "engine_version"
    # row 15: infrastructure
    RECOVERY_POLICY = "recovery_policy"
    # rows 16-20: continuity, assets and slots
    UPSTREAM_BINDING = "upstream_binding_changed"
    VERSION_RETIRED = "version_retired"
    VERSION_CORRUPT = "version_corrupt"
    SLOT_DEFINITION = "slot_definition"
    SLOT_RETIRED = "slot_retired"


class ApprovalTarget(StrEnum):
    TAKE_REVIEW = "take_review"
    VERSION_REVIEW = "version_review"
    SLOT_SELECTION = "slot_selection"
    ADAPTATION = "adaptation"
    GATE = "gate"  # downstream gates


class Effect(StrEnum):
    NONE = "none"
    STALE = "stale"
    STALE_IF_UNUSED = (
        "stale_if_unused"  # a used adaptation approval is judged as of its use instead
    )
    STALE_IF_INCOMPATIBLE = "stale_if_incompatible"  # only if the version no longer fits the slot
    ADVISORY = "advisory"  # flag (execution drift, not reproducible); nothing goes stale


def _row(
    take_review: Effect,
    version_review: Effect,
    slot_selection: Effect,
    adaptation: Effect,
    gate: Effect,
) -> Mapping[ApprovalTarget, Effect]:
    return MappingProxyType(
        {
            ApprovalTarget.TAKE_REVIEW: take_review,
            ApprovalTarget.VERSION_REVIEW: version_review,
            ApprovalTarget.SLOT_SELECTION: slot_selection,
            ApprovalTarget.ADAPTATION: adaptation,
            ApprovalTarget.GATE: gate,
        }
    )


_S, _N, _A = Effect.STALE, Effect.NONE, Effect.ADVISORY
_U, _I = Effect.STALE_IF_UNUSED, Effect.STALE_IF_INCOMPATIBLE

_CREATIVE_ROW = _row(_S, _N, _S, _U, _S)
_EXECUTION_ROW = _row(_A, _N, _N, _U, _N)
_ENVIRONMENT_ROW = _row(_A, _N, _N, _U, _A)  # I-1(a): advisory for take reviews, not stale

INVALIDATION_MATRIX: Mapping[ChangeKind, Mapping[ApprovalTarget, Effect]] = MappingProxyType(
    {
        ChangeKind.OPERATION: _CREATIVE_ROW,
        ChangeKind.CAPABILITY: _CREATIVE_ROW,
        ChangeKind.PROMPT: _CREATIVE_ROW,
        ChangeKind.NEGATIVE_PROMPT: _CREATIVE_ROW,
        ChangeKind.SEED: _CREATIVE_ROW,
        ChangeKind.RESOLUTION: _CREATIVE_ROW,
        ChangeKind.FPS: _CREATIVE_ROW,
        ChangeKind.DURATION: _CREATIVE_ROW,
        ChangeKind.CREATIVE_PARAMETERS: _CREATIVE_ROW,
        ChangeKind.INPUT_CONTENT: _CREATIVE_ROW,
        ChangeKind.EXECUTION_PARAMETERS: _EXECUTION_ROW,
        ChangeKind.MODEL_DIGEST: _ENVIRONMENT_ROW,
        ChangeKind.TEMPLATE_DIGEST: _ENVIRONMENT_ROW,
        ChangeKind.ENGINE_VERSION: _ENVIRONMENT_ROW,
        ChangeKind.RECOVERY_POLICY: _row(_N, _N, _N, _N, _N),
        ChangeKind.UPSTREAM_BINDING: _row(_N, _N, _S, _N, _S),
        ChangeKind.VERSION_RETIRED: _row(_S, _S, _S, _N, _S),
        ChangeKind.VERSION_CORRUPT: _row(_S, _S, _S, _N, _S),
        ChangeKind.SLOT_DEFINITION: _row(_N, _N, _I, _N, _I),  # I-1(c)
        ChangeKind.SLOT_RETIRED: _row(_N, _N, _S, _U, _S),
    }
)

# Rows 1-10: exactly the creative identity payload.
CREATIVE_CHANGES: frozenset[ChangeKind] = frozenset(
    kind for kind, row in INVALIDATION_MATRIX.items() if row is _CREATIVE_ROW
)

# The rows that move a shot out of review or approval (D.4).
_SHOT_MOVING = CREATIVE_CHANGES | {ChangeKind.SLOT_RETIRED}


@dataclass(frozen=True, kw_only=True)
class IdentityView:
    """What is known about one subject at one moment. Fill in what applies and leave the rest: two views of the
    same subject are compared field by field.

    ``slot_definition`` is any comparable description of the slot's media type and constraints
    (``Slot.definition``). ``slot_active`` is False once the slot is retired or its owner canceled.
    ``upstream_active`` is False once the upstream slot binding is superseded or withdrawn."""

    creative: CreativeSpec | None = None
    execution: ExecutionSpec = field(default_factory=ExecutionSpec)
    models: tuple[ModelComponent, ...] = ()
    template_sha256: str | None = None
    engine: EngineComponent | None = None
    recovery_policy: RecoveryPolicySnapshot | None = None
    version_state: AssetState | None = None
    slot_definition: Hashable | None = None
    slot_active: bool = True
    upstream_active: bool = True

    def __post_init__(self) -> None:
        check_optional_enum(self.version_state, AssetState, "view.version_state")
        object.__setattr__(self, "models", tuple(self.models))


def _creative_components(spec: CreativeSpec, moved: frozenset[str]) -> dict[ChangeKind, Any]:
    """The identity payload split by matrix row. Unlike the payload, it accepts an unresolved spec (a plan edit
    may leave one): an unpinned reference is then described by what was authored."""
    references = [
        {"role": r.role, "index": r.index, "sha256": r.sha256}
        if r.is_resolved
        else {"role": r.role, "index": r.index, "asset_id": r.asset_id, "version_id": r.version_id}
        for r in sorted(spec.references, key=lambda r: (r.role, r.index))
    ]
    return {
        ChangeKind.OPERATION: spec.operation,
        ChangeKind.CAPABILITY: spec.binding_id,
        ChangeKind.PROMPT: spec.prompt,
        ChangeKind.NEGATIVE_PROMPT: spec.negative_prompt,
        ChangeKind.SEED: None if spec.seed is None else str(spec.seed),
        ChangeKind.RESOLUTION: [
            None if "width" in moved else spec.width,
            None if "height" in moved else spec.height,
        ],
        ChangeKind.FPS: None if spec.fps is None else spec.fps.to_payload(),
        ChangeKind.DURATION: None if "duration_s" in moved else spec.duration_ms,
        ChangeKind.CREATIVE_PARAMETERS: spec.parameters,
        ChangeKind.INPUT_CONTENT: references,
    }


def _differ(old: Any, new: Any) -> bool:
    """Compared as canonical text, the form that is hashed (so 24 equals 24.0 and True differs from 1)."""
    return canonical_json(old) != canonical_json(new)


def _execution_component(view: IdentityView, moved: frozenset[str]) -> dict[str, Any]:
    reserved = {} if view.creative is None else view.creative.execution_reserved_values(moved)
    return {"parameters": view.execution.parameters, "reserved": reserved}


def _models_component(view: IdentityView) -> list[dict[str, Any]]:
    return [m.payload() for m in sorted(view.models, key=lambda m: (m.model_id, m.role))]


def classify_changes(
    old: IdentityView, new: IdentityView, *, execution_only_keys: Collection[str]
) -> frozenset[ChangeKind]:
    """The matrix rows that apply to the difference between two views. ``execution_only_keys`` is the binding's
    ``execution_only`` list: the allowlisted reserved fields in it are execution, not identity."""
    moved = reserved_execution_only_keys(execution_only_keys)
    changes: set[ChangeKind] = set()
    if (old.creative is None) != (new.creative is None):
        fail("invalidation.view", "view.creative", "only one of the two views has a creative spec")
    if old.creative is not None and new.creative is not None:
        before = _creative_components(old.creative, moved)
        after = _creative_components(new.creative, moved)
        changes.update(kind for kind in before if _differ(before[kind], after[kind]))
    if _differ(_execution_component(old, moved), _execution_component(new, moved)):
        changes.add(ChangeKind.EXECUTION_PARAMETERS)
    if _differ(_models_component(old), _models_component(new)):
        changes.add(ChangeKind.MODEL_DIGEST)
    if old.template_sha256 != new.template_sha256:
        changes.add(ChangeKind.TEMPLATE_DIGEST)
    if old.engine != new.engine:
        changes.add(ChangeKind.ENGINE_VERSION)
    if old.recovery_policy != new.recovery_policy:
        changes.add(ChangeKind.RECOVERY_POLICY)
    if old.upstream_active and not new.upstream_active:
        changes.add(ChangeKind.UPSTREAM_BINDING)
    if old.version_state is not new.version_state:
        if new.version_state is AssetState.RETIRED:
            changes.add(ChangeKind.VERSION_RETIRED)
        elif new.version_state is AssetState.CORRUPT:
            changes.add(ChangeKind.VERSION_CORRUPT)
    if old.slot_definition != new.slot_definition:
        changes.add(ChangeKind.SLOT_DEFINITION)
    if old.slot_active and not new.slot_active:
        changes.add(ChangeKind.SLOT_RETIRED)
    return frozenset(changes)


def stale_reasons(
    changes: Collection[ChangeKind],
    target: ApprovalTarget,
    *,
    used: bool,
    compatible: bool | None,
) -> tuple[ChangeKind, ...]:
    """The changes, in row order, that make an approval of ``target`` stale; empty = it stays.

    ``used``: the approval has already been consumed (an adaptation approval of a started take).
    ``compatible``: ``slot_compatibility`` of the bound version with the slot as now defined; unknown
    (``None``) never passes."""
    present = set(changes)
    reasons: list[ChangeKind] = []
    for kind in ChangeKind:
        if kind not in present:
            continue
        effect = INVALIDATION_MATRIX[kind][target]
        if (
            effect is Effect.STALE
            or (effect is Effect.STALE_IF_UNUSED and not used)
            or (effect is Effect.STALE_IF_INCOMPATIBLE and compatible is not True)
        ):
            reasons.append(kind)
    return tuple(reasons)


def advisory_reasons(
    changes: Collection[ChangeKind], target: ApprovalTarget
) -> tuple[ChangeKind, ...]:
    """The changes, in row order, that only flag an approval of ``target``."""
    present = set(changes)
    return tuple(
        k for k in ChangeKind if k in present and INVALIDATION_MATRIX[k][target] is Effect.ADVISORY
    )


def shot_state_after_apply(
    old_state: ShotState,
    changes: Collection[ChangeKind],
    resolvable: bool,
    *,
    take_in_flight: bool = False,
) -> ShotState:
    """The shot state after a plan edit (D.4). Review and approval are left only on a creative-identity change
    or a retired slot; an execution, environment or policy change moves nothing. ``resolvable``: the new spec
    can be resolved into a task.

    Rows 16-19 move nothing here. When one of them stales the selection of an OUTPUT slot, the caller moves the
    shot out of APPROVED by the existing APPROVED -> IN_REVIEW edge. A shot filled only by imports has no such
    path yet, because IN_REVIEW needs a produced take (known gap T-11)."""
    if old_state in (ShotState.IN_REVIEW, ShotState.APPROVED):
        if not _SHOT_MOVING & set(changes):
            return old_state
        if not resolvable:
            return ShotState.DRAFT
        return ShotState.GENERATING if take_in_flight else ShotState.READY
    if old_state is ShotState.READY and not resolvable:
        return ShotState.DRAFT
    return old_state
