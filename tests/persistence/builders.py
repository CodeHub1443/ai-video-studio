"""Domain objects for the persistence tests: one coherent, resolved project (a produced, approved take of a
shot) plus helpers to insert it. Every object goes through its domain constructor, so a builder that
drifts from the domain fails loudly here."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from studio.domain.assets import (
    Asset,
    AssetVersion,
    LineageEdge,
    LineageRelation,
    MediaMetadata,
    ObjectRef,
    Provenance,
    ProvenanceOrigin,
    RightsInfo,
)
from studio.domain.fingerprint import EngineComponent, ModelComponent
from studio.domain.ids import (
    ApprovalId,
    AssetId,
    AttemptId,
    JobId,
    ProjectId,
    SceneId,
    ShotId,
    SlotBindingId,
    SlotId,
    TakeId,
    VersionId,
)
from studio.domain.production import (
    CreativeSpec,
    ExecutionSpec,
    Project,
    Rational,
    Scene,
    Shot,
    Take,
)
from studio.domain.recovery import (
    AttemptEndCause,
    AttemptInitiator,
    AttemptOrigin,
    RecoveryPolicySnapshot,
    TakeOrigin,
)
from studio.domain.slots import (
    Cardinality,
    Slot,
    SlotBinder,
    SlotBinding,
    SlotConstraints,
    SlotDirection,
    SlotOwnerKind,
)
from studio.domain.states import (
    ApprovalState,
    AssetState,
    AttemptState,
    JobState,
    ProjectState,
    ShotState,
    SlotBindingState,
    TakeState,
)
from studio.domain.vocab import MediaType, Operation
from studio.domain.workflow import (
    Approval,
    ApprovalAuthority,
    ApprovalPurpose,
    ApprovalSubject,
    ApprovalSubjectKind,
    Attempt,
    Job,
    TaskSpec,
)
from studio.persistence import repos
from studio.persistence.db import Tx

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
SHA_OBJECT = "c" * 64
SHA_OBJECT_2 = "d" * 64
BINDING_ID = "comfyui.zimage_turbo.t2i"
MODELS = (ModelComponent(model_id="zimage_turbo", role="unet", sha256="a" * 64, size_bytes=1234),)
TEMPLATE = "b" * 64
ENGINE = EngineComponent(engine_id="comfyui", version="0.45.0")
SEED_MAX = 2**64 - 1


def creative(seed: int = 7) -> CreativeSpec:
    return CreativeSpec(
        operation=Operation.T2I,
        binding_id=BINDING_ID,
        prompt="a perfume bottle on wet stone",
        negative_prompt="",
        width=512,
        height=512,
        fps=Rational(24000, 1001),
        duration_ms=1417,
        seed=seed,
        parameters=cast(Any, {"steps": 8, "cfg": 1.5, "tags": ["a", "b"], "nested": {"x": 0.1}}),
    )


def task(seed: int = 7) -> TaskSpec:
    return TaskSpec(creative=creative(seed), execution=ExecutionSpec(parameters={"offload": True}))


@dataclass
class Scenario:
    project: Project
    scene: Scene
    shot: Shot
    slot: Slot
    obj: ObjectRef
    asset: Asset
    version: AssetVersion
    take: Take
    job: Job
    attempt: Attempt
    binding: SlotBinding
    review: Approval
    selection: Approval
    fingerprint_inputs: tuple[tuple[str, ...], tuple[ModelComponent, ...], str, EngineComponent]


def scenario(seed: int = 7) -> Scenario:
    """A finished production: the take is APPROVED, selected into the shot's output slot, the shot APPROVED."""
    t = task(seed)
    identity = t.identity_fingerprint()
    fingerprint = t.task_fingerprint(models=MODELS, template_sha256=TEMPLATE, engine=ENGINE)
    project = Project(
        project_id=ProjectId("P1"), slug="perfume-ad", title="Perfume", state=ProjectState.ACTIVE
    )
    scene = Scene(scene_id=SceneId("SC1"), project_id=ProjectId("P1"), ordinal=1, title="Scene one")
    shot = Shot(
        shot_id=ShotId("SH1"),
        scene_id=SceneId("SC1"),
        ordinal=1,
        title="Hero bottle",
        creative=t.creative,
        execution=t.execution,
        state=ShotState.APPROVED,
    )
    slot = Slot(
        slot_id=SlotId("SL1"),
        project_id=ProjectId("P1"),
        owner_kind=SlotOwnerKind.SHOT,
        owner_id="SH1",
        role="main",
        direction=SlotDirection.OUTPUT,
        media_type=MediaType.IMAGE,
        required=True,
        cardinality=Cardinality.ONE,
        constraints=SlotConstraints(min_width=256, aspect=Rational(1, 1), fps=Rational(24, 1)),
    )
    obj = ObjectRef(sha256=SHA_OBJECT, size_bytes=4096)
    asset = Asset(
        asset_id=AssetId("AS1"), project_id=ProjectId("P1"), media_type=MediaType.IMAGE, name="hero"
    )
    provenance = Provenance(
        origin=ProvenanceOrigin.GENERATED,
        binding_id=BINDING_ID,
        job_id=JobId("J1"),
        attempt_id=AttemptId("AT1"),
        identity_hash=identity,
        task_fingerprint=fingerprint,
    )
    version = AssetVersion(
        version_id=VersionId("V1"),
        asset_id=AssetId("AS1"),
        version_number=1,
        state=AssetState.AVAILABLE,
        object_ref=obj,
        metadata=MediaMetadata(
            container="png",
            codec="png",
            mime_type="image/png",
            width=512,
            height=512,
            extra=cast(Any, {"k": [1, 2.5]}),
        ),
        provenance=provenance,
        rights=RightsInfo(license_id="own", attribution_required=False, restrictions=("no-ads",)),
        created_at=T0,
    )
    take = Take(
        take_id=TakeId("TK1"),
        shot_id=ShotId("SH1"),
        number=1,
        identity_hash=identity,
        task_fingerprint=fingerprint,
        seed=seed,
        state=TakeState.APPROVED,
        origin=TakeOrigin.INITIAL,
        output_version_ids=(VersionId("V1"),),
    )
    job = Job(
        job_id=JobId("J1"),
        project_id=ProjectId("P1"),
        task=t,
        state=JobState.SUCCEEDED,
        take_id=TakeId("TK1"),
        identity_hash=identity,
        task_fingerprint=fingerprint,
        recovery_policy=RecoveryPolicySnapshot.no_automatic_recovery(),
    )
    attempt = Attempt(
        attempt_id=AttemptId("AT1"),
        job_id=JobId("J1"),
        number=1,
        initiated_by=AttemptInitiator.AUTOMATIC,
        state=AttemptState.SUCCEEDED,
        origin=AttemptOrigin.INITIAL,
        output_version_ids=(VersionId("V1"),),
        started_at=T0,
        finished_at=T0 + timedelta(minutes=1),
    )
    binding = SlotBinding(
        slot_binding_id=SlotBindingId("SB1"),
        slot_id=SlotId("SL1"),
        sequence=1,
        version_id=VersionId("V1"),
        sha256=SHA_OBJECT,
        take_id=TakeId("TK1"),
        state=SlotBindingState.ACTIVE,
        bound_by=SlotBinder.HUMAN,
        bound_by_name="operator",
        bound_at=T0 + timedelta(minutes=5),
    )
    review = Approval(
        approval_id=ApprovalId("AP1"),
        subject=ApprovalSubject(kind=ApprovalSubjectKind.TAKE, subject_id="TK1"),
        purpose=ApprovalPurpose.CONTENT_REVIEW,
        state=ApprovalState.APPROVED,
        authority=ApprovalAuthority.HUMAN,
        decided_by="operator",
        decided_at=T0 + timedelta(minutes=4),
        comment="looks right",
    )
    selection = Approval(
        approval_id=ApprovalId("AP2"),
        subject=ApprovalSubject(kind=ApprovalSubjectKind.SLOT_BINDING, subject_id="SB1"),
        purpose=ApprovalPurpose.SELECTION,
        state=ApprovalState.APPROVED,
        authority=ApprovalAuthority.HUMAN,
        decided_by="operator",
        decided_at=T0 + timedelta(minutes=5),
    )
    return Scenario(
        project=project,
        scene=scene,
        shot=shot,
        slot=slot,
        obj=obj,
        asset=asset,
        version=version,
        take=take,
        job=job,
        attempt=attempt,
        binding=binding,
        review=review,
        selection=selection,
        fingerprint_inputs=((), MODELS, TEMPLATE, ENGINE),
    )


def insert_scenario(tx: Tx, sc: Scenario, *, with_inputs: bool = True) -> None:
    from studio.persistence.codec import encode_fingerprint_inputs

    repos.insert_project(tx, sc.project)
    repos.insert_scene(tx, sc.scene)
    repos.insert_shot(tx, sc.shot)
    repos.insert_slot(tx, sc.slot)
    repos.insert_object(tx, "P1", sc.obj)
    repos.insert_asset(tx, sc.asset)
    repos.insert_version(tx, sc.version, "P1")
    repos.insert_take(tx, sc.take)
    inputs = encode_fingerprint_inputs(*sc.fingerprint_inputs) if with_inputs else None
    repos.insert_job(tx, sc.job, inputs)
    repos.insert_attempt(tx, sc.attempt)
    repos.insert_binding(tx, sc.binding)
    repos.insert_approval(tx, sc.review, "P1")
    repos.insert_approval(tx, sc.selection, "P1")


def second_version(sc: Scenario) -> tuple[ObjectRef, AssetVersion]:
    obj = ObjectRef(sha256=SHA_OBJECT_2, size_bytes=77)
    imported = Provenance(origin=ProvenanceOrigin.IMPORTED, source_description="operator upload")
    return obj, replace(
        sc.version,
        version_id=VersionId("V2"),
        version_number=2,
        object_ref=obj,
        provenance=imported,
    )


def lineage_edge() -> LineageEdge:
    return LineageEdge(
        parent_version_id=VersionId("V2"),
        child_version_id=VersionId("V1"),
        relation=LineageRelation.INPUT,
        role="source",
    )


def planned_take(
    seed: int = 7, *, take_id: str = "TK9", number: int = 2, shot_id: str = "SH1"
) -> Take:
    sc = scenario(seed)
    return replace(
        sc.take,
        take_id=TakeId(take_id),
        number=number,
        shot_id=shot_id,
        state=TakeState.PLANNED,
        origin=TakeOrigin.CREATIVE_REGENERATION,
        source_take_id="TK1",
        output_version_ids=(),
    )


def live_attempt_set(
    *,
    job_id: str = "J2",
    take_id: str = "TK2",
    number: int = 2,
    seed: int = 11,
    started: datetime = T0,
    pending: bool = False,
) -> tuple[Take, Job, Attempt]:
    """A GENERATING take with a live job. Default: job RUNNING with a RUNNING attempt (live when the process
    dies). ``pending``: job WAITING_RESOURCES with a PENDING attempt that never started."""
    sc = scenario(seed)
    t = task(seed)
    take = replace(
        sc.take,
        take_id=TakeId(take_id),
        number=number,
        seed=seed,
        state=TakeState.GENERATING,
        origin=TakeOrigin.CREATIVE_REGENERATION,
        source_take_id="TK1",
        output_version_ids=(),
    )
    job = replace(
        sc.job,
        job_id=JobId(job_id),
        take_id=TakeId(take_id),
        state=JobState.WAITING_RESOURCES if pending else JobState.RUNNING,
        task=t,
        identity_hash=take.identity_hash,
        task_fingerprint=take.task_fingerprint,
    )
    attempt = Attempt(
        attempt_id=AttemptId(f"{job_id}A1"),
        job_id=JobId(job_id),
        number=1,
        initiated_by=AttemptInitiator.AUTOMATIC,
        state=AttemptState.PENDING if pending else AttemptState.RUNNING,
        started_at=None if pending else started,
    )
    return take, job, attempt


def insert_live(tx: Tx, **kwargs: object) -> tuple[Take, Job, Attempt]:
    take, job, attempt = live_attempt_set(**kwargs)  # type: ignore[arg-type]
    repos.insert_take(tx, take)
    repos.insert_job(tx, job)
    repos.insert_attempt(tx, attempt)
    return take, job, attempt


__all__ = [
    "AttemptEndCause",
    "Scenario",
    "creative",
    "insert_live",
    "insert_scenario",
    "lineage_edge",
    "live_attempt_set",
    "planned_take",
    "scenario",
    "second_version",
    "task",
]
