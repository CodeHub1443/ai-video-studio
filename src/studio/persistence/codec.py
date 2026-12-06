"""Row <-> domain conversion (design sections 2.2 and 2.3, T-19).

Every row becomes a domain object only through the domain constructors, and every enum column is converted
explicitly. An unknown value, a malformed encoding or a constructor refusal raises ``PersistenceCorruption``
naming the table, the key and the column; nothing is coerced. Stored digests are re-checked against their
inputs (``recovery_policy_digest``, and the job fingerprints when ``fingerprint_inputs_json`` is stored).
The SQL CHECK constraints are a second net, not the primary rule.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, NoReturn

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
    RightsInfo,
)
from studio.domain.canonical import canonical_json
from studio.domain.errors import DomainError
from studio.domain.fingerprint import (
    EngineComponent,
    Fingerprint,
    FingerprintKind,
    ModelComponent,
)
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
from studio.domain.invalidation import ChangeKind
from studio.domain.production import (
    SEED_MAX,
    CreativeSpec,
    ExecutionSpec,
    Project,
    Rational,
    Scene,
    Shot,
    Take,
)
from studio.domain.recovery import (
    AdmissionRefusal,
    AttemptEndCause,
    AttemptInitiator,
    AttemptOrigin,
    ErrorClass,
    JobFailure,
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
    SlotState,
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
from studio.domain.vocab import CommercialUse, MediaType, Operation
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
from studio.persistence.records import (
    Boot,
    CalibrationRun,
    CalibrationSample,
    EngineRun,
    EngineVersionObservation,
    Event,
    GpuLease,
    ModelDigest,
    StopRequest,
)
from studio.persistence.vocab import (
    CalibrationState,
    EnginePhase,
    EventKind,
    EventSubject,
    HolderKind,
    SamplePhase,
    StopKind,
    StopTargetKind,
    VersionSource,
)


class PersistenceCorruption(Exception):
    """A stored row cannot be turned into a valid domain object. Fail closed: nothing is repaired."""

    def __init__(self, table: str, key: str, column: str, detail: str) -> None:
        self.table = table
        self.key = key
        self.column = column
        self.detail = detail
        super().__init__(f"{table}[{key}].{column}: {detail}")


# ---------------------------------------------------------------- scalar encodings


def encode_dt(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def encode_opt_dt(value: datetime | None) -> str | None:
    return None if value is None else encode_dt(value)


def decode_dt(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    if encode_dt(parsed) != text:
        raise ValueError(f"{text!r} is not a canonical UTC timestamp")
    return parsed


_FP_RE = re.compile(r"^([a-z_]+)/v([0-9]{1,6})/sha256:([0-9a-f]{64})$")


def encode_fp(fp: Fingerprint) -> tuple[str, int]:
    return fp.key, 1 if fp.complete else 0


def decode_fp(key: str, complete: object, expected: FingerprintKind) -> Fingerprint:
    match = _FP_RE.fullmatch(key)
    if match is None:
        raise ValueError(f"{key!r} is not a fingerprint key")
    if isinstance(complete, bool) or complete not in (0, 1):
        raise ValueError("the complete flag is 0 or 1")
    fp = Fingerprint(
        kind=FingerprintKind(match.group(1)),
        digest=match.group(3),
        complete=bool(complete),
        canonical_version=int(match.group(2)),
    )
    if fp.kind is not expected:
        raise ValueError(f"expected a {expected.value} fingerprint, found {fp.kind.value}")
    return fp


def encode_seed(seed: int) -> str:
    return str(seed)


def decode_seed(text: str) -> int:
    if not text.isascii() or not text.isdigit() or (len(text) > 1 and text[0] == "0"):
        raise ValueError(f"{text!r} is not a decimal seed")
    seed = int(text)
    if not 0 <= seed <= SEED_MAX:
        raise ValueError("seed outside 0 .. 2**64-1")
    return seed


def dump_json(value: Any) -> str:
    return canonical_json(value)


def expect_list(value: Any, item: type, what: str) -> list[Any]:
    """A decoded JSON array whose every element is exactly ``item``; anything else is refused, never coerced
    (a string or an object would otherwise become a valid-looking tuple)."""
    if not isinstance(value, list):
        raise ValueError(f"{what}: expected a JSON array, found {type(value).__name__}")
    for element in value:
        if type(element) is not item:
            raise ValueError(
                f"{what}: expected {item.__name__} elements, found {type(element).__name__}"
            )
    return value


def expect_object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{what}: expected a JSON object, found {type(value).__name__}")
    return value


# ---------------------------------------------------------------- reading a row


class RowReader:
    """Typed access to one row; every failure names table, key and column."""

    def __init__(self, table: str, key_column: str, row: Any) -> None:
        self.table = table
        self.row: Mapping[str, Any] = row._mapping
        self.key = "/".join(str(self.row.get(c)) for c in key_column.split("/"))

    def fail(self, column: str, detail: str) -> NoReturn:
        raise PersistenceCorruption(self.table, self.key, column, detail)

    @contextmanager
    def guard(self, column: str = "*") -> Iterator[None]:
        """Turn any constructor refusal or malformed value into a ``PersistenceCorruption``."""
        try:
            yield
        except PersistenceCorruption:
            raise
        except (DomainError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.fail(column, f"{type(exc).__name__}: {exc}")

    def raw(self, column: str) -> Any:
        if column not in self.row:
            self.fail(column, "column missing")
        return self.row[column]

    def text(self, column: str) -> str:
        value = self.raw(column)
        if not isinstance(value, str):
            self.fail(column, f"expected TEXT, found {type(value).__name__}")
        return value

    def opt_text(self, column: str) -> str | None:
        return None if self.raw(column) is None else self.text(column)

    def ident[T: str](self, column: str, kind: Callable[[str], T]) -> T:
        """A TEXT column read as one of the domain id types (``NewType`` of ``str``)."""
        return kind(self.text(column))

    def opt_ident[T: str](self, column: str, kind: Callable[[str], T]) -> T | None:
        return None if self.raw(column) is None else self.ident(column, kind)

    def integer(self, column: str) -> int:
        value = self.raw(column)
        if isinstance(value, bool) or not isinstance(value, int):
            self.fail(column, f"expected INTEGER, found {type(value).__name__}")
        return value

    def opt_integer(self, column: str) -> int | None:
        return None if self.raw(column) is None else self.integer(column)

    def flag(self, column: str) -> bool:
        value = self.integer(column)
        if value not in (0, 1):
            self.fail(column, f"expected 0 or 1, found {value}")
        return bool(value)

    def opt_flag(self, column: str) -> bool | None:
        return None if self.raw(column) is None else self.flag(column)

    def enum[E: StrEnum](self, column: str, kind: type[E]) -> E:
        value = self.text(column)
        try:
            return kind(value)
        except ValueError:
            self.fail(column, f"unknown {kind.__name__} value {value!r}")

    def opt_enum[E: StrEnum](self, column: str, kind: type[E]) -> E | None:
        return None if self.raw(column) is None else self.enum(column, kind)

    def dt(self, column: str) -> datetime:
        try:
            return decode_dt(self.text(column))
        except ValueError as exc:
            self.fail(column, str(exc))

    def opt_dt(self, column: str) -> datetime | None:
        return None if self.raw(column) is None else self.dt(column)

    def fp(self, column: str, kind: FingerprintKind) -> Fingerprint:
        try:
            return decode_fp(self.text(column), self.raw(f"{column}_complete"), kind)
        except (ValueError, DomainError) as exc:
            self.fail(column, str(exc))

    def opt_fp(self, column: str, kind: FingerprintKind) -> Fingerprint | None:
        return None if self.raw(column) is None else self.fp(column, kind)

    def json(self, column: str) -> Any:
        text = self.text(column)
        try:
            loaded = json.loads(text)
            if canonical_json(loaded) != text:
                raise ValueError("not canonical JSON v2")
        except (ValueError, DomainError) as exc:
            self.fail(column, f"invalid JSON: {exc}")
        return loaded

    def opt_json(self, column: str) -> Any:
        return None if self.raw(column) is None else self.json(column)

    def json_list(self, column: str, item: type = str) -> list[Any]:
        """A JSON array column whose elements are all ``item``; any other shape is corruption."""
        value = self.json(column)
        try:
            return expect_list(value, item, column)
        except ValueError as exc:
            self.fail(column, str(exc))

    def json_object(self, column: str) -> dict[str, Any]:
        value = self.json(column)
        try:
            return expect_object(value, column)
        except ValueError as exc:
            self.fail(column, str(exc))

    def opt_json_object(self, column: str) -> dict[str, Any] | None:
        return None if self.raw(column) is None else self.json_object(column)

    def same(self, column: str, rebuilt: Any) -> None:
        """T-19: the stored text must equal the re-encoding of what was decoded from it. Content the decoder
        does not understand (an unknown key) was dropped, so it shows up here as a difference."""
        try:
            text = dump_json(rebuilt)
        except (ValueError, DomainError) as exc:
            self.fail(column, f"cannot re-encode the decoded value: {exc}")
        if text != self.text(column):
            self.fail(
                column, "the stored JSON differs from its re-encoding (unknown or altered content)"
            )

    def seed(self, column: str) -> int:
        try:
            return decode_seed(self.text(column))
        except ValueError as exc:
            self.fail(column, str(exc))


# ---------------------------------------------------------------- spec <-> JSON objects


def _ref_obj(ref: AssetRef) -> dict[str, Any]:
    return {
        "role": ref.role,
        "index": ref.index,
        "asset_id": ref.asset_id,
        "version_id": ref.version_id,
        "sha256": ref.sha256,
    }


def creative_to_obj(c: CreativeSpec) -> dict[str, Any]:
    return {
        "operation": c.operation.value,
        "binding_id": c.binding_id,
        "prompt": c.prompt,
        "negative_prompt": c.negative_prompt,
        "width": c.width,
        "height": c.height,
        "fps": None if c.fps is None else str(c.fps),
        "duration_ms": c.duration_ms,
        "seed": None if c.seed is None else encode_seed(c.seed),
        "references": [_ref_obj(r) for r in c.references],
        "parameters": c.parameters,
    }


def creative_from_obj(obj: Mapping[str, Any]) -> CreativeSpec:
    return CreativeSpec(
        operation=Operation(obj["operation"]),
        binding_id=obj["binding_id"],
        prompt=obj["prompt"],
        negative_prompt=obj["negative_prompt"],
        width=obj["width"],
        height=obj["height"],
        fps=None if obj["fps"] is None else Rational.parse(obj["fps"], "fps"),
        duration_ms=obj["duration_ms"],
        seed=None if obj["seed"] is None else decode_seed(obj["seed"]),
        references=tuple(
            AssetRef(
                role=r["role"],
                asset_id=r["asset_id"],
                version_id=r["version_id"],
                sha256=r["sha256"],
                index=r["index"],
            )
            for r in expect_list(obj["references"], dict, "references")
        ),
        parameters=obj["parameters"],
    )


def _task_obj(task: TaskSpec) -> dict[str, Any]:
    return {"creative": creative_to_obj(task.creative), "execution": task.execution.parameters}


def _task_from_obj(obj: Mapping[str, Any]) -> TaskSpec:
    return TaskSpec(
        creative=creative_from_obj(obj["creative"]),
        execution=ExecutionSpec(parameters=obj["execution"]),
    )


def _constraints_obj(c: SlotConstraints) -> dict[str, Any]:
    return {
        "min_width": c.min_width,
        "max_width": c.max_width,
        "min_height": c.min_height,
        "max_height": c.max_height,
        "aspect": None if c.aspect is None else str(c.aspect),
        "min_duration_ms": c.min_duration_ms,
        "max_duration_ms": c.max_duration_ms,
        "fps": None if c.fps is None else str(c.fps),
        "needs_audio": c.needs_audio,
    }


def _constraints_from_obj(obj: Mapping[str, Any]) -> SlotConstraints:
    values = dict(obj)
    for name in ("aspect", "fps"):
        values[name] = None if values[name] is None else Rational.parse(values[name], name)
    return SlotConstraints(**values)


def _fp_obj(fp: Fingerprint | None) -> dict[str, Any] | None:
    if fp is None:
        return None
    key, complete = encode_fp(fp)
    return {"key": key, "complete": complete}


def _fp_from_obj(obj: Mapping[str, Any] | None, kind: FingerprintKind) -> Fingerprint | None:
    return None if obj is None else decode_fp(obj["key"], obj["complete"], kind)


def _provenance_obj(p: Provenance) -> dict[str, Any]:
    return {
        "origin": p.origin.value,
        "binding_id": p.binding_id,
        "job_id": p.job_id,
        "attempt_id": p.attempt_id,
        "identity_hash": _fp_obj(p.identity_hash),
        "task_fingerprint": _fp_obj(p.task_fingerprint),
        "stage": p.stage,
        "stage_key": _fp_obj(p.stage_key),
        "source_description": p.source_description,
        "original_name": p.original_name,
    }


def _provenance_from_obj(o: Mapping[str, Any]) -> Provenance:
    return Provenance(
        origin=ProvenanceOrigin(o["origin"]),
        binding_id=o["binding_id"],
        job_id=o["job_id"],
        attempt_id=o["attempt_id"],
        identity_hash=_fp_from_obj(o["identity_hash"], FingerprintKind.CREATIVE_IDENTITY),
        task_fingerprint=_fp_from_obj(o["task_fingerprint"], FingerprintKind.TASK_FINGERPRINT),
        stage=o["stage"],
        stage_key=_fp_from_obj(o["stage_key"], FingerprintKind.STAGE_KEY),
        source_description=o["source_description"],
        original_name=o["original_name"],
    )


def _metadata_obj(m: MediaMetadata) -> dict[str, Any]:
    return {
        "container": m.container,
        "codec": m.codec,
        "mime_type": m.mime_type,
        "width": m.width,
        "height": m.height,
        "duration_s": m.duration_s,
        "fps": m.fps,
        "frame_count": m.frame_count,
        "audio_channels": m.audio_channels,
        "sample_rate_hz": m.sample_rate_hz,
        "extra": m.extra,
    }


def _rights_obj(r: RightsInfo) -> dict[str, Any]:
    return {
        "license_id": r.license_id,
        "rights_holder": r.rights_holder,
        "commercial_use": r.commercial_use.value,
        "attribution_required": r.attribution_required,
        "terms_url": r.terms_url,
        "restrictions": list(r.restrictions),
        "notes": r.notes,
    }


def _rights_from_obj(o: Mapping[str, Any]) -> RightsInfo:
    values = dict(o)
    values["commercial_use"] = CommercialUse(values["commercial_use"])
    values["restrictions"] = tuple(expect_list(values["restrictions"], str, "restrictions"))
    return RightsInfo(**values)


# ---------------------------------------------------------------- production


def encode_project(p: Project) -> dict[str, Any]:
    return {
        "project_id": p.project_id,
        "slug": p.slug,
        "title": p.title,
        "description": p.description,
        "state": p.state.value,
    }


def decode_project(row: Any) -> Project:
    r = RowReader("projects", "project_id", row)
    state = r.enum("state", ProjectState)
    with r.guard():
        return Project(
            project_id=r.ident("project_id", ProjectId),
            slug=r.text("slug"),
            title=r.text("title"),
            description=r.text("description"),
            state=state,
        )


def encode_scene(s: Scene) -> dict[str, Any]:
    return {
        "scene_id": s.scene_id,
        "project_id": s.project_id,
        "ordinal": s.ordinal,
        "title": s.title,
        "summary": s.summary,
    }


def decode_scene(row: Any) -> Scene:
    r = RowReader("scenes", "scene_id", row)
    with r.guard():
        return Scene(
            scene_id=r.ident("scene_id", SceneId),
            project_id=r.ident("project_id", ProjectId),
            ordinal=r.integer("ordinal"),
            title=r.text("title"),
            summary=r.text("summary"),
        )


def encode_shot(s: Shot) -> dict[str, Any]:
    return {
        "shot_id": s.shot_id,
        "scene_id": s.scene_id,
        "ordinal": s.ordinal,
        "title": s.title,
        "notes": s.notes,
        "creative_json": dump_json(creative_to_obj(s.creative)),
        "execution_json": dump_json(s.execution.parameters),
        "state": s.state.value,
    }


def decode_shot(row: Any) -> Shot:
    r = RowReader("shots", "shot_id", row)
    state = r.enum("state", ShotState)
    creative_obj = r.json_object("creative_json")
    execution_obj = r.json_object("execution_json")
    with r.guard("creative_json"):
        creative = creative_from_obj(creative_obj)
    r.same("creative_json", creative_to_obj(creative))
    with r.guard("execution_json"):
        execution = ExecutionSpec(parameters=execution_obj)
    r.same("execution_json", execution.parameters)
    with r.guard():
        return Shot(
            shot_id=r.ident("shot_id", ShotId),
            scene_id=r.ident("scene_id", SceneId),
            ordinal=r.integer("ordinal"),
            title=r.text("title"),
            notes=r.text("notes"),
            creative=creative,
            execution=execution,
            state=state,
        )


def encode_take(t: Take) -> dict[str, Any]:
    identity, identity_complete = encode_fp(t.identity_hash)
    task, task_complete = encode_fp(t.task_fingerprint)
    return {
        "take_id": t.take_id,
        "shot_id": t.shot_id,
        "number": t.number,
        "identity_hash": identity,
        "identity_hash_complete": identity_complete,
        "task_fingerprint": task,
        "task_fingerprint_complete": task_complete,
        "seed": encode_seed(t.seed),
        "state": t.state.value,
        "origin": t.origin.value,
        "source_take_id": t.source_take_id,
        "reason": t.reason,
        "exact": None if t.exact is None else int(t.exact),
        "adaptation_approval_id": t.adaptation_approval_id,
        "adapted_keys_json": dump_json(list(t.adapted_keys)),
        "output_version_ids_json": dump_json(list(t.output_version_ids)),
    }


def decode_take(row: Any) -> Take:
    r = RowReader("takes", "take_id", row)
    state = r.enum("state", TakeState)
    origin = r.enum("origin", TakeOrigin)
    identity = r.fp("identity_hash", FingerprintKind.CREATIVE_IDENTITY)
    task = r.fp("task_fingerprint", FingerprintKind.TASK_FINGERPRINT)
    seed = r.seed("seed")
    adapted = r.json_list("adapted_keys_json", str)
    outputs = r.json_list("output_version_ids_json", str)
    exact = r.opt_flag("exact")
    with r.guard():
        return Take(
            take_id=r.ident("take_id", TakeId),
            shot_id=r.ident("shot_id", ShotId),
            number=r.integer("number"),
            identity_hash=identity,
            task_fingerprint=task,
            seed=seed,
            state=state,
            origin=origin,
            source_take_id=r.opt_ident("source_take_id", TakeId),
            reason=r.text("reason"),
            exact=exact,
            output_version_ids=tuple(VersionId(v) for v in outputs),
            adaptation_approval_id=r.opt_ident("adaptation_approval_id", ApprovalId),
            adapted_keys=tuple(adapted),
        )


# ---------------------------------------------------------------- jobs and attempts


def encode_fingerprint_inputs(
    execution_only_reserved: Sequence[str],
    models: Sequence[ModelComponent],
    template_sha256: str | None,
    engine: EngineComponent,
) -> str:
    """The text of ``jobs.fingerprint_inputs_json`` (OQ-7): what the task fingerprint was computed from."""
    return dump_json(
        {
            "execution_only_reserved": sorted(execution_only_reserved),
            "models": [m.payload() for m in models],
            "template_sha256": template_sha256,
            "engine": engine.payload(),
        }
    )


def _failure_obj(f: JobFailure) -> dict[str, Any]:
    return {
        "error_class": f.error_class.value,
        "detail": f.detail,
        "refusal": None if f.refusal is None else f.refusal.value,
    }


def encode_job(j: Job, fingerprint_inputs_json: str | None = None) -> dict[str, Any]:
    ident = None if j.identity_hash is None else encode_fp(j.identity_hash)
    task = None if j.task_fingerprint is None else encode_fp(j.task_fingerprint)
    failure = None if j.failure is None else dump_json(_failure_obj(j.failure))
    return {
        "job_id": j.job_id,
        "project_id": j.project_id,
        "take_id": j.take_id,
        "state": j.state.value,
        "task_json": dump_json(_task_obj(j.task)),
        "identity_hash": None if ident is None else ident[0],
        "identity_hash_complete": None if ident is None else ident[1],
        "task_fingerprint": None if task is None else task[0],
        "task_fingerprint_complete": None if task is None else task[1],
        "recovery_policy_json": dump_json(j.recovery_policy.payload()),
        "recovery_policy_digest": j.recovery_policy.digest.key,
        "failure_json": failure,
        "fingerprint_inputs_json": fingerprint_inputs_json,
    }


def decode_job(row: Any) -> Job:
    r = RowReader("jobs", "job_id", row)
    state = r.enum("state", JobState)
    identity = r.opt_fp("identity_hash", FingerprintKind.CREATIVE_IDENTITY)
    task_fp = r.opt_fp("task_fingerprint", FingerprintKind.TASK_FINGERPRINT)
    task_obj = r.json_object("task_json")
    policy_obj = r.json_object("recovery_policy_json")
    failure_obj = r.opt_json_object("failure_json")
    with r.guard("task_json"):
        task = _task_from_obj(task_obj)
    r.same("task_json", _task_obj(task))
    with r.guard("recovery_policy_json"):
        policy = RecoveryPolicySnapshot(
            source=policy_obj["source"],
            max_infrastructure_retries=policy_obj["max_infrastructure_retries"],
            max_resumes=policy_obj["max_resumes"],
            max_resume_depth=policy_obj["max_resume_depth"],
        )
    r.same("recovery_policy_json", policy.payload())
    stored_digest = r.text("recovery_policy_digest")
    if policy.digest.key != stored_digest:
        r.fail(
            "recovery_policy_digest",
            f"stored {stored_digest} but the stored policy hashes to {policy.digest.key}",
        )
    failure = None
    if failure_obj is not None:
        with r.guard("failure_json"):
            refusal = failure_obj["refusal"]
            failure = JobFailure(
                error_class=ErrorClass(failure_obj["error_class"]),
                detail=failure_obj["detail"],
                refusal=None if refusal is None else AdmissionRefusal(refusal),
            )
        r.same("failure_json", _failure_obj(failure))
    with r.guard():
        job = Job(
            job_id=r.ident("job_id", JobId),
            project_id=r.ident("project_id", ProjectId),
            task=task,
            state=state,
            take_id=r.opt_ident("take_id", TakeId),
            identity_hash=identity,
            task_fingerprint=task_fp,
            recovery_policy=policy,
            failure=failure,
        )
    inputs = r.opt_json_object("fingerprint_inputs_json")
    if inputs is not None:
        _check_job_fingerprints(r, job, inputs)
    return job


def _check_job_fingerprints(r: RowReader, job: Job, inputs: Mapping[str, Any]) -> None:
    """Design 2.3: stored fingerprints are re-checked wherever their inputs are stored."""
    with r.guard("fingerprint_inputs_json"):
        reserved = tuple(
            expect_list(inputs["execution_only_reserved"], str, "execution_only_reserved")
        )
        models = [ModelComponent(**m) for m in expect_list(inputs["models"], dict, "models")]
        engine = EngineComponent(**expect_object(inputs["engine"], "engine"))
        template_sha256 = inputs["template_sha256"]
    r.same(
        "fingerprint_inputs_json",
        json.loads(encode_fingerprint_inputs(reserved, models, template_sha256, engine)),
    )
    if job.identity_hash is None or job.task_fingerprint is None:
        return
    with r.guard("fingerprint_inputs_json"):
        identity = job.task.identity_fingerprint(execution_only_reserved=reserved)
        task = job.task.task_fingerprint(
            models=models,
            template_sha256=inputs["template_sha256"],
            engine=engine,
            execution_only_reserved=reserved,
        )
    if identity != job.identity_hash:
        r.fail(
            "identity_hash", f"stored {job.identity_hash.key} but the task hashes to {identity.key}"
        )
    if task != job.task_fingerprint:
        r.fail(
            "task_fingerprint",
            f"stored {job.task_fingerprint.key} but the inputs hash to {task.key}",
        )


def encode_attempt(a: Attempt) -> dict[str, Any]:
    return {
        "attempt_id": a.attempt_id,
        "job_id": a.job_id,
        "number": a.number,
        "initiated_by": a.initiated_by.value,
        "initiated_by_name": a.initiated_by_name,
        "state": a.state.value,
        "origin": a.origin.value,
        "previous_attempt_id": a.previous_attempt_id,
        "resume_artifact_version_id": a.resume_artifact_version_id,
        "resume_artifact_sha256": a.resume_artifact_sha256,
        "error_class": None if a.error_class is None else a.error_class.value,
        "cause": None if a.cause is None else a.cause.value,
        "interrupted_boot_id": a.interrupted_boot_id,
        "started_at": encode_opt_dt(a.started_at),
        "finished_at": encode_opt_dt(a.finished_at),
    }


def decode_attempt(
    row: Any,
    output_version_ids: Sequence[str] = (),
    artifact_version_ids: Sequence[str] = (),
) -> Attempt:
    r = RowReader("attempts", "attempt_id", row)
    state = r.enum("state", AttemptState)
    origin = r.enum("origin", AttemptOrigin)
    initiator = r.enum("initiated_by", AttemptInitiator)
    error_class = r.opt_enum("error_class", ErrorClass)
    cause = r.opt_enum("cause", AttemptEndCause)
    with r.guard():
        return Attempt(
            attempt_id=r.ident("attempt_id", AttemptId),
            job_id=r.ident("job_id", JobId),
            number=r.integer("number"),
            initiated_by=initiator,
            state=state,
            origin=origin,
            initiated_by_name=r.opt_text("initiated_by_name"),
            previous_attempt_id=r.opt_ident("previous_attempt_id", AttemptId),
            resume_artifact_version_id=r.opt_ident("resume_artifact_version_id", VersionId),
            resume_artifact_sha256=r.opt_text("resume_artifact_sha256"),
            error_class=error_class,
            cause=cause,
            output_version_ids=tuple(VersionId(v) for v in output_version_ids),
            artifact_version_ids=tuple(VersionId(v) for v in artifact_version_ids),
            interrupted_boot_id=r.opt_text("interrupted_boot_id"),
            started_at=r.opt_dt("started_at"),
            finished_at=r.opt_dt("finished_at"),
        )


# ---------------------------------------------------------------- assets


def encode_object(project_id: str, o: ObjectRef) -> dict[str, Any]:
    return {"project_id": project_id, "sha256": o.sha256, "size_bytes": o.size_bytes}


def decode_object(row: Any) -> tuple[str, ObjectRef]:
    r = RowReader("objects", "project_id/sha256", row)
    with r.guard():
        return r.text("project_id"), ObjectRef(
            sha256=r.text("sha256"), size_bytes=r.integer("size_bytes")
        )


def encode_asset(a: Asset) -> dict[str, Any]:
    return {
        "asset_id": a.asset_id,
        "project_id": a.project_id,
        "media_type": a.media_type.value,
        "name": a.name,
    }


def decode_asset(row: Any) -> Asset:
    r = RowReader("assets", "asset_id", row)
    media = r.enum("media_type", MediaType)
    with r.guard():
        return Asset(
            asset_id=r.ident("asset_id", AssetId),
            project_id=r.ident("project_id", ProjectId),
            media_type=media,
            name=r.text("name"),
        )


def encode_version(v: AssetVersion, project_id: str) -> dict[str, Any]:
    return {
        "version_id": v.version_id,
        "asset_id": v.asset_id,
        "project_id": project_id,
        "version_number": v.version_number,
        "state": v.state.value,
        "object_sha256": v.object_ref.sha256,
        "metadata_json": dump_json(_metadata_obj(v.metadata)),
        "provenance_json": dump_json(_provenance_obj(v.provenance)),
        "rights_json": dump_json(_rights_obj(v.rights)),
        "created_at": encode_opt_dt(v.created_at),
    }


def decode_version(row: Any, size_bytes: int) -> tuple[str, AssetVersion]:
    """The version and its project id; ``size_bytes`` comes from the ``objects`` row (OQ-8)."""
    r = RowReader("asset_versions", "version_id", row)
    state = r.enum("state", AssetState)
    metadata_obj = r.json_object("metadata_json")
    provenance_obj = r.json_object("provenance_json")
    rights_obj = r.json_object("rights_json")
    with r.guard("metadata_json"):
        metadata = MediaMetadata(**metadata_obj)
    r.same("metadata_json", _metadata_obj(metadata))
    with r.guard("provenance_json"):
        provenance = _provenance_from_obj(provenance_obj)
    r.same("provenance_json", _provenance_obj(provenance))
    with r.guard("rights_json"):
        rights = _rights_from_obj(rights_obj)
    r.same("rights_json", _rights_obj(rights))
    with r.guard():
        version = AssetVersion(
            version_id=r.ident("version_id", VersionId),
            asset_id=r.ident("asset_id", AssetId),
            version_number=r.integer("version_number"),
            state=state,
            object_ref=ObjectRef(sha256=r.text("object_sha256"), size_bytes=size_bytes),
            metadata=metadata,
            provenance=provenance,
            rights=rights,
            created_at=r.opt_dt("created_at"),
        )
    return r.text("project_id"), version


def encode_lineage(e: LineageEdge) -> dict[str, Any]:
    return {
        "parent_version_id": e.parent_version_id,
        "child_version_id": e.child_version_id,
        "relation": e.relation.value,
        "role": e.role,
    }


def decode_lineage(row: Any) -> LineageEdge:
    r = RowReader("lineage_edges", "edge_seq", row)
    relation = r.enum("relation", LineageRelation)
    with r.guard():
        return LineageEdge(
            parent_version_id=r.ident("parent_version_id", VersionId),
            child_version_id=r.ident("child_version_id", VersionId),
            relation=relation,
            role=r.opt_text("role"),
        )


# ---------------------------------------------------------------- approvals and slots


def encode_approval(a: Approval, project_id: str) -> dict[str, Any]:
    return {
        "approval_id": a.approval_id,
        "project_id": project_id,
        "subject_kind": a.subject.kind.value,
        "subject_id": a.subject.subject_id,
        "purpose": a.purpose.value,
        "state": a.state.value,
        "authority": a.authority.value,
        "policy_ref": a.policy_ref,
        "decided_by": a.decided_by,
        "decided_at": encode_opt_dt(a.decided_at),
        "comment": a.comment,
        "stale_reason": a.stale_reason,
        "stale_at": encode_opt_dt(a.stale_at),
        "stale_codes_json": dump_json([c.value for c in a.stale_codes]),
    }


def decode_approval(row: Any) -> tuple[str, Approval]:
    r = RowReader("approvals", "approval_id", row)
    kind = r.enum("subject_kind", ApprovalSubjectKind)
    purpose = r.enum("purpose", ApprovalPurpose)
    state = r.enum("state", ApprovalState)
    authority = r.enum("authority", ApprovalAuthority)
    codes = r.json_list("stale_codes_json", str)
    with r.guard("stale_codes_json"):
        stale_codes = tuple(ChangeKind(c) for c in codes)
    r.same("stale_codes_json", [c.value for c in stale_codes])
    with r.guard():
        approval = Approval(
            approval_id=r.ident("approval_id", ApprovalId),
            subject=ApprovalSubject(kind=kind, subject_id=r.text("subject_id")),
            purpose=purpose,
            state=state,
            authority=authority,
            policy_ref=r.opt_text("policy_ref"),
            decided_by=r.opt_text("decided_by"),
            decided_at=r.opt_dt("decided_at"),
            comment=r.text("comment"),
            stale_reason=r.opt_text("stale_reason"),
            stale_at=r.opt_dt("stale_at"),
            stale_codes=stale_codes,
        )
    return r.text("project_id"), approval


def encode_slot(s: Slot) -> dict[str, Any]:
    return {
        "slot_id": s.slot_id,
        "project_id": s.project_id,
        "owner_kind": s.owner_kind.value,
        "owner_id": s.owner_id,
        "role": s.role,
        "direction": s.direction.value,
        "media_type": s.media_type.value,
        "required": int(s.required),
        "cardinality": s.cardinality.value,
        "max_items": s.max_items,
        "constraints_json": dump_json(_constraints_obj(s.constraints)),
        "requires_selection_approval": int(s.requires_selection_approval),
        "state": s.state.value,
    }


def decode_slot(row: Any) -> Slot:
    r = RowReader("slots", "slot_id", row)
    owner_kind = r.enum("owner_kind", SlotOwnerKind)
    direction = r.enum("direction", SlotDirection)
    media = r.enum("media_type", MediaType)
    cardinality = r.enum("cardinality", Cardinality)
    state = r.enum("state", SlotState)
    constraints_obj = r.json_object("constraints_json")
    with r.guard("constraints_json"):
        constraints = _constraints_from_obj(constraints_obj)
    r.same("constraints_json", _constraints_obj(constraints))
    with r.guard():
        return Slot(
            slot_id=r.ident("slot_id", SlotId),
            project_id=r.ident("project_id", ProjectId),
            owner_kind=owner_kind,
            owner_id=r.text("owner_id"),
            role=r.text("role"),
            direction=direction,
            media_type=media,
            required=r.flag("required"),
            cardinality=cardinality,
            max_items=r.opt_integer("max_items"),
            constraints=constraints,
            requires_selection_approval=r.flag("requires_selection_approval"),
            state=state,
        )


def encode_binding(b: SlotBinding) -> dict[str, Any]:
    return {
        "slot_binding_id": b.slot_binding_id,
        "slot_id": b.slot_id,
        "sequence": b.sequence,
        "position": b.position,
        "version_id": b.version_id,
        "sha256": b.sha256,
        "take_id": b.take_id,
        "upstream_slot_binding_id": b.upstream_slot_binding_id,
        "supersedes_slot_binding_id": b.supersedes_slot_binding_id,
        "state": b.state.value,
        "bound_by": b.bound_by.value,
        "bound_by_name": b.bound_by_name,
        "bound_at": encode_dt(b.bound_at),
        "reason": b.reason,
    }


def decode_binding(row: Any) -> SlotBinding:
    r = RowReader("slot_bindings", "slot_binding_id", row)
    state = r.enum("state", SlotBindingState)
    binder = r.enum("bound_by", SlotBinder)
    with r.guard():
        return SlotBinding(
            slot_binding_id=r.ident("slot_binding_id", SlotBindingId),
            slot_id=r.ident("slot_id", SlotId),
            sequence=r.integer("sequence"),
            position=r.opt_integer("position"),
            version_id=r.ident("version_id", VersionId),
            sha256=r.text("sha256"),
            take_id=r.opt_ident("take_id", TakeId),
            upstream_slot_binding_id=r.opt_ident("upstream_slot_binding_id", SlotBindingId),
            supersedes_slot_binding_id=r.opt_ident("supersedes_slot_binding_id", SlotBindingId),
            state=state,
            bound_by=binder,
            bound_by_name=r.text("bound_by_name"),
            bound_at=r.dt("bound_at"),
            reason=r.text("reason"),
        )


# ---------------------------------------------------------------- boots, events, resources, calibration


def encode_boot(b: Boot) -> dict[str, Any]:
    return {
        "boot_id": b.boot_id,
        "started_at": encode_dt(b.started_at),
        "host_boot_at": encode_dt(b.host_boot_at),
        "marking_done": int(b.marking_done),
    }


def decode_boot(row: Any) -> Boot:
    r = RowReader("boots", "boot_id", row)
    with r.guard():
        return Boot(
            boot_id=r.text("boot_id"),
            started_at=r.dt("started_at"),
            host_boot_at=r.dt("host_boot_at"),
            marking_done=r.flag("marking_done"),
        )


def decode_event(row: Any) -> Event:
    r = RowReader("events", "seq", row)
    kind = r.enum("kind", EventKind)
    subject = r.enum("subject_kind", EventSubject)
    payload = r.json("payload_json")
    with r.guard():
        return Event(
            seq=r.integer("seq"),
            event_id=r.text("event_id"),
            at=r.dt("at"),
            kind=kind,
            subject_kind=subject,
            subject_id=r.text("subject_id"),
            boot_id=r.opt_text("boot_id"),
            actor=r.text("actor"),
            payload=payload,
        )


def encode_lease(lease: GpuLease) -> dict[str, Any]:
    return {
        "lease_id": lease.lease_id,
        "gpu_index": lease.gpu_index,
        "holder_kind": lease.holder_kind.value,
        "holder_id": lease.holder_id,
        "acquired_at": encode_dt(lease.acquired_at),
        "released_at": encode_opt_dt(lease.released_at),
        "release_reason": lease.release_reason,
        "pre_snapshot_json": dump_json(lease.pre_snapshot),
        "return_snapshot_json": None
        if lease.return_snapshot is None
        else dump_json(lease.return_snapshot),
    }


def decode_lease(row: Any) -> GpuLease:
    r = RowReader("gpu_leases", "lease_id", row)
    holder = r.enum("holder_kind", HolderKind)
    pre = r.json("pre_snapshot_json")
    back = r.opt_json("return_snapshot_json")
    with r.guard():
        return GpuLease(
            lease_id=r.text("lease_id"),
            gpu_index=r.integer("gpu_index"),
            holder_kind=holder,
            holder_id=r.text("holder_id"),
            acquired_at=r.dt("acquired_at"),
            released_at=r.opt_dt("released_at"),
            release_reason=r.opt_text("release_reason"),
            pre_snapshot=pre,
            return_snapshot=back,
        )


def encode_engine_run(e: EngineRun) -> dict[str, Any]:
    return {
        "run_id": e.run_id,
        "engine_id": e.engine_id,
        "holder_kind": e.holder_kind.value,
        "holder_id": e.holder_id,
        "run_tag": e.run_tag,
        "phase": e.phase.value,
        "prompt_id": e.prompt_id,
        "pid": e.pid,
        "process_created_100ns": e.process_created_100ns,
        "engine_version": e.engine_version,
        "env_names_json": dump_json(list(e.env_names)),
        "created_at": encode_dt(e.created_at),
        "phase_at": encode_dt(e.phase_at),
    }


def decode_engine_run(row: Any) -> EngineRun:
    r = RowReader("engine_runs", "run_id", row)
    holder = r.enum("holder_kind", HolderKind)
    phase = r.enum("phase", EnginePhase)
    names = r.json_list("env_names_json", str)
    with r.guard():
        return EngineRun(
            run_id=r.text("run_id"),
            engine_id=r.text("engine_id"),
            holder_kind=holder,
            holder_id=r.text("holder_id"),
            run_tag=r.text("run_tag"),
            phase=phase,
            prompt_id=r.opt_text("prompt_id"),
            pid=r.opt_integer("pid"),
            process_created_100ns=r.opt_integer("process_created_100ns"),
            engine_version=r.opt_text("engine_version"),
            env_names=tuple(names),
            created_at=r.dt("created_at"),
            phase_at=r.dt("phase_at"),
        )


def encode_engine_version(o: EngineVersionObservation) -> dict[str, Any]:
    return {
        "engine_id": o.engine_id,
        "version": o.version,
        "observed_at": encode_dt(o.observed_at),
        "boot_id": o.boot_id,
        "source": o.source.value,
    }


def decode_engine_version(row: Any) -> EngineVersionObservation:
    r = RowReader("engine_versions", "observation_seq", row)
    source = r.enum("source", VersionSource)
    with r.guard():
        return EngineVersionObservation(
            observation_seq=r.integer("observation_seq"),
            engine_id=r.text("engine_id"),
            version=r.opt_text("version"),
            observed_at=r.dt("observed_at"),
            boot_id=r.opt_text("boot_id"),
            source=source,
        )


def encode_stop_request(s: StopRequest) -> dict[str, Any]:
    return {
        "request_id": s.request_id,
        "target_kind": s.target_kind.value,
        "target_id": s.target_id,
        "kind": s.kind.value,
        "requested_by": s.requested_by,
        "requested_at": encode_dt(s.requested_at),
        "handled_at": encode_opt_dt(s.handled_at),
        "handled_boot_id": s.handled_boot_id,
    }


def decode_stop_request(row: Any) -> StopRequest:
    r = RowReader("stop_requests", "request_id", row)
    target = r.enum("target_kind", StopTargetKind)
    kind = r.enum("kind", StopKind)
    with r.guard():
        return StopRequest(
            request_id=r.text("request_id"),
            target_kind=target,
            target_id=r.text("target_id"),
            kind=kind,
            requested_by=r.text("requested_by"),
            requested_at=r.dt("requested_at"),
            handled_at=r.opt_dt("handled_at"),
            handled_boot_id=r.opt_text("handled_boot_id"),
        )


def encode_calibration_run(c: CalibrationRun) -> dict[str, Any]:
    return {
        "run_id": c.run_id,
        "binding_id": c.binding_id,
        "engine_id": c.engine_id,
        "state": c.state.value,
        "plan_json": dump_json(c.plan),
        "plan_token": c.plan_token,
        "planned_at": encode_dt(c.planned_at),
        "authorized_by": c.authorized_by,
        "authorized_at": encode_opt_dt(c.authorized_at),
        "max_minutes": c.max_minutes,
        "started_at": encode_opt_dt(c.started_at),
        "ended_at": encode_opt_dt(c.ended_at),
        "reason": c.reason,
        "engine_version": c.engine_version,
        "report_sha256": c.report_sha256,
    }


def decode_calibration_run(row: Any) -> CalibrationRun:
    r = RowReader("calibration_runs", "run_id", row)
    state = r.enum("state", CalibrationState)
    plan = r.json("plan_json")
    with r.guard():
        return CalibrationRun(
            run_id=r.text("run_id"),
            binding_id=r.text("binding_id"),
            engine_id=r.text("engine_id"),
            state=state,
            plan=plan,
            plan_token=r.text("plan_token"),
            planned_at=r.dt("planned_at"),
            authorized_by=r.opt_text("authorized_by"),
            authorized_at=r.opt_dt("authorized_at"),
            max_minutes=r.opt_integer("max_minutes"),
            started_at=r.opt_dt("started_at"),
            ended_at=r.opt_dt("ended_at"),
            reason=r.opt_text("reason"),
            engine_version=r.opt_text("engine_version"),
            report_sha256=r.opt_text("report_sha256"),
        )


def encode_calibration_sample(s: CalibrationSample) -> dict[str, Any]:
    return {
        "run_id": s.run_id,
        "seq": s.seq,
        "at": encode_dt(s.at),
        "phase": s.phase.value,
        "vram_free_bytes": s.vram_free_bytes,
        "ram_available_bytes": s.ram_available_bytes,
        "commit_available_bytes": s.commit_available_bytes,
        "process_tree_rss_bytes": s.process_tree_rss_bytes,
        "extra_json": dump_json(s.extra),
    }


def decode_calibration_sample(row: Any) -> CalibrationSample:
    r = RowReader("calibration_samples", "run_id/seq", row)
    phase = r.enum("phase", SamplePhase)
    extra = r.json("extra_json")
    with r.guard():
        return CalibrationSample(
            run_id=r.text("run_id"),
            seq=r.integer("seq"),
            at=r.dt("at"),
            phase=phase,
            vram_free_bytes=r.opt_integer("vram_free_bytes"),
            ram_available_bytes=r.opt_integer("ram_available_bytes"),
            commit_available_bytes=r.opt_integer("commit_available_bytes"),
            process_tree_rss_bytes=r.opt_integer("process_tree_rss_bytes"),
            extra=extra,
        )


def encode_model_digest(m: ModelDigest) -> dict[str, Any]:
    return {
        "path": m.path,
        "size_bytes": m.size_bytes,
        "mtime_ns": m.mtime_ns,
        "sha256": m.sha256,
        "computed_at": encode_dt(m.computed_at),
    }


def decode_model_digest(row: Any) -> ModelDigest:
    r = RowReader("model_digests", "path", row)
    with r.guard():
        return ModelDigest(
            path=r.text("path"),
            size_bytes=r.integer("size_bytes"),
            mtime_ns=r.integer("mtime_ns"),
            sha256=r.text("sha256"),
            computed_at=r.dt("computed_at"),
        )
