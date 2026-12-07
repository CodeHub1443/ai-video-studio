"""Repository functions for EVERY table of design section 2.2 (later slices add none).

Conventions:
* Every function takes the ``Tx`` of ``studio.persistence.db`` and never opens its own transaction. Writes need a
  ``Database.write()`` transaction (``BEGIN IMMEDIATE``).
* A state move is ``UPDATE ... WHERE id = ? AND state = ?`` and must change exactly one row; otherwise
  ``StaleStateError`` (someone else moved the row first, or the caller worked from a stale object). Each edge of
  the move is checked against the domain transition table, and one event per moved entity is appended in the same
  transaction (design section 2.4). ``via`` lists intermediate states whose edges were checked; they appear only
  in the event payload.
* Rows become domain objects only through ``studio.persistence.codec`` (T-19).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any

from sqlalchemy import Table, insert, select, update

from studio.domain.assets import Asset, AssetVersion, LineageEdge, ObjectRef
from studio.domain.ids import check_id, check_sha256, check_text
from studio.domain.production import Project, Scene, Shot, Take
from studio.domain.slots import Slot, SlotBinding
from studio.domain.states import ALL_TABLES, RESOLVED_REQUIRED_JOB_STATES, AttemptState, JobState
from studio.domain.validation import DomainSnapshot
from studio.domain.workflow import Approval, Attempt, Job, check_job_transition
from studio.persistence import codec, schema
from studio.persistence.codec import PersistenceCorruption
from studio.persistence.db import Tx
from studio.persistence.events import append_event, append_transition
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
    CALIBRATION_EDGES,
    ENGINE_PHASE_EDGES,
    AttemptOutputKind,
    CalibrationState,
    EventKind,
    EventSubject,
    HolderKind,
    ReleaseReason,
)


class StaleStateError(RuntimeError):
    """A guarded UPDATE changed no row: the stored state is not the one the caller expected."""


class DuplicateRowError(RuntimeError):
    """A row that must stay unique already exists with different content."""


# ---------------------------------------------------------------- helpers


def _write(tx: Tx) -> None:
    if not tx.writable:
        raise RuntimeError("a write transaction (Database.write) is required")


def _insert(tx: Tx, table: Table, values: Mapping[str, Any]) -> Any:
    _write(tx)
    return tx.conn.execute(insert(table).values(**values))


def _guarded_update(
    tx: Tx,
    table: Table,
    key_column: str,
    key: str,
    guard_column: str,
    expected: str,
    values: Mapping[str, Any],
) -> None:
    _write(tx)
    result = tx.conn.execute(
        update(table)
        .where(table.c[key_column] == key, table.c[guard_column] == expected)
        .values(**values)
    )
    if result.rowcount != 1:
        raise StaleStateError(
            f"{table.name}[{key}]: expected {guard_column} {expected!r}, but {result.rowcount} rows matched"
        )


def _check_chain(table_key: str, states: Sequence[StrEnum]) -> None:
    table = ALL_TABLES[table_key][0]
    for source, target in zip(states, states[1:], strict=False):
        table.require_transition(source, target)


def _move(
    tx: Tx,
    *,
    table: Table,
    key_column: str,
    key: str,
    table_key: str,
    subject: EventSubject,
    before: StrEnum,
    after: StrEnum,
    via: Sequence[StrEnum],
    values: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> None:
    _check_chain(table_key, [before, *via, after])
    _guarded_update(tx, table, key_column, key, "state", before.value, values)
    append_transition(
        tx, subject, key, before.value, after.value, via=[v.value for v in via], extra=extra
    )


def _without(values: dict[str, Any], *names: str) -> dict[str, Any]:
    return {k: v for k, v in values.items() if k not in names}


FROZEN_COLUMNS: dict[str, tuple[str, ...]] = {
    "projects": ("slug",),
    "shots": ("scene_id",),
    "takes": (
        "shot_id",
        "number",
        "identity_hash",
        "identity_hash_complete",
        "task_fingerprint",
        "task_fingerprint_complete",
        "seed",
        "origin",
        "source_take_id",
    ),
    "jobs": ("project_id", "recovery_policy_json", "recovery_policy_digest"),
    "attempts": (
        "job_id",
        "number",
        "initiated_by",
        "initiated_by_name",
        "origin",
        "previous_attempt_id",
        "resume_artifact_version_id",
        "resume_artifact_sha256",
    ),
    "asset_versions": (
        "asset_id",
        "project_id",
        "version_number",
        "object_sha256",
        "metadata_json",
        "provenance_json",
        "created_at",
    ),
    "approvals": ("project_id", "subject_kind", "subject_id", "purpose", "authority"),
    "slots": ("project_id", "owner_kind", "owner_id", "role", "direction", "media_type"),
    "slot_bindings": (
        "slot_id",
        "sequence",
        "position",
        "version_id",
        "sha256",
        "take_id",
        "upstream_slot_binding_id",
        "supersedes_slot_binding_id",
        "bound_by",
        "bound_by_name",
        "bound_at",
        "reason",
    ),
    "engine_runs": ("engine_id", "holder_kind", "holder_id", "run_tag", "created_at"),
    "calibration_runs": ("binding_id", "engine_id", "plan_json", "plan_token", "planned_at"),
}


"""Contract of ``FROZEN_COLUMNS`` (design 3.6 and 2.2).

Per table, the columns fixed when the row is created. An ``update_*`` whose ``before`` and ``after`` differ in
one of them raises ``ValueError`` before any statement runs, so a state move can never rewrite them. They are
unconditional, with one exception: ``JOB_RESOLUTION_COLUMNS`` (the jobs ``task_json``, ``identity_hash``,
``identity_hash_complete``, ``task_fingerprint``, ``task_fingerprint_complete`` and
``fingerprint_inputs_json``) may change in ``update_job`` while the stored job state is NOT in
``RESOLVED_REQUIRED_JOB_STATES`` (resolution of an unresolved job), and are frozen once it is. The jobs
``project_id``, ``recovery_policy_json`` and ``recovery_policy_digest`` stay frozen always, and a take's
fingerprints are fixed at take creation.
"""

# The jobs columns that are fixed by resolution rather than by creation (R-54): a job may exist UNRESOLVED
# (no persisted seed, no fingerprints), and the domain requires the resolved task and both fingerprints only
# in ``RESOLVED_REQUIRED_JOB_STATES``. ``update_job`` therefore lets these change while the STORED (old) job
# state is outside that set, and freezes them once it is inside.
JOB_RESOLUTION_COLUMNS: tuple[str, ...] = (
    "task_json",
    "identity_hash",
    "identity_hash_complete",
    "task_fingerprint",
    "task_fingerprint_complete",
    "fingerprint_inputs_json",
)


def _checked_values(
    table: str, old: Mapping[str, Any], new: Mapping[str, Any], key_column: str
) -> dict[str, Any]:
    """The columns an UPDATE may write: ``new`` without the key, after ``old`` and ``new`` agree on every
    creation-time column of ``table``."""
    changed = [c for c in FROZEN_COLUMNS[table] if old[c] != new[c]]
    if changed:
        raise ValueError(f"{table}: creation-time columns cannot change in an update: {changed}")
    return _without(dict(new), key_column)


def _first(tx: Tx, statement: Any) -> Any:
    return tx.conn.execute(statement).first()


def _scalar(tx: Tx, statement: Any) -> Any:
    return tx.conn.execute(statement).scalar_one_or_none()


# ---------------------------------------------------------------- projects, scenes, shots


def insert_project(tx: Tx, p: Project) -> None:
    _insert(tx, schema.projects, codec.encode_project(p))
    append_transition(tx, EventSubject.PROJECT, p.project_id, None, p.state.value)


def get_project(tx: Tx, project_id: str) -> Project | None:
    row = _first(tx, select(schema.projects).where(schema.projects.c.project_id == project_id))
    return None if row is None else codec.decode_project(row)


def get_project_by_slug(tx: Tx, slug: str) -> Project | None:
    row = _first(tx, select(schema.projects).where(schema.projects.c.slug == slug))
    return None if row is None else codec.decode_project(row)


def list_projects(tx: Tx) -> tuple[Project, ...]:
    rows = tx.conn.execute(select(schema.projects).order_by(schema.projects.c.project_id)).all()
    return tuple(codec.decode_project(r) for r in rows)


def update_project(tx: Tx, before: Project, after: Project, *, via: Sequence[StrEnum] = ()) -> None:
    _same_key(before.project_id, after.project_id)
    _move(
        tx,
        table=schema.projects,
        key_column="project_id",
        key=before.project_id,
        table_key="project",
        subject=EventSubject.PROJECT,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "projects", codec.encode_project(before), codec.encode_project(after), "project_id"
        ),
    )


def _same_key(a: str, b: str) -> None:
    if a != b:
        raise ValueError(f"an update cannot change the key ({a!r} -> {b!r})")


def insert_scene(tx: Tx, s: Scene) -> None:
    _insert(tx, schema.scenes, codec.encode_scene(s))


def get_scene(tx: Tx, scene_id: str) -> Scene | None:
    row = _first(tx, select(schema.scenes).where(schema.scenes.c.scene_id == scene_id))
    return None if row is None else codec.decode_scene(row)


def list_scenes(tx: Tx, project_id: str) -> tuple[Scene, ...]:
    rows = tx.conn.execute(
        select(schema.scenes)
        .where(schema.scenes.c.project_id == project_id)
        .order_by(schema.scenes.c.ordinal)
    ).all()
    return tuple(codec.decode_scene(r) for r in rows)


def insert_shot(tx: Tx, s: Shot) -> None:
    _insert(tx, schema.shots, codec.encode_shot(s))
    append_transition(tx, EventSubject.SHOT, s.shot_id, None, s.state.value)


def get_shot(tx: Tx, shot_id: str) -> Shot | None:
    row = _first(tx, select(schema.shots).where(schema.shots.c.shot_id == shot_id))
    return None if row is None else codec.decode_shot(row)


def list_shots(tx: Tx, project_id: str) -> tuple[Shot, ...]:
    rows = tx.conn.execute(
        select(schema.shots)
        .select_from(schema.shots.join(schema.scenes))
        .where(schema.scenes.c.project_id == project_id)
        .order_by(schema.scenes.c.ordinal, schema.shots.c.ordinal)
    ).all()
    return tuple(codec.decode_shot(r) for r in rows)


def update_shot(tx: Tx, before: Shot, after: Shot, *, via: Sequence[StrEnum] = ()) -> None:
    _same_key(before.shot_id, after.shot_id)
    _move(
        tx,
        table=schema.shots,
        key_column="shot_id",
        key=before.shot_id,
        table_key="shot",
        subject=EventSubject.SHOT,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "shots", codec.encode_shot(before), codec.encode_shot(after), "shot_id"
        ),
    )


# ---------------------------------------------------------------- takes


def _project_of_shot(tx: Tx, shot_id: str) -> str | None:
    return _scalar(
        tx,
        select(schema.scenes.c.project_id)
        .select_from(schema.shots.join(schema.scenes))
        .where(schema.shots.c.shot_id == shot_id),
    )


def _verified_take(tx: Tx, take: Take) -> Take:
    """R-47: every id in ``output_version_ids`` must exist in ``asset_versions`` of the take's project."""
    if take.output_version_ids:
        project_id = _project_of_shot(tx, take.shot_id)
        found = set(
            tx.conn.execute(
                select(schema.asset_versions.c.version_id).where(
                    schema.asset_versions.c.version_id.in_(take.output_version_ids),
                    schema.asset_versions.c.project_id == project_id,
                )
            ).scalars()
        )
        missing = [v for v in take.output_version_ids if v not in found]
        if missing:
            raise PersistenceCorruption(
                "takes",
                take.take_id,
                "output_version_ids_json",
                f"versions {missing} do not exist in the take's project",
            )
    return take


def insert_take(tx: Tx, t: Take) -> None:
    _insert(tx, schema.takes, codec.encode_take(t))
    append_transition(tx, EventSubject.TAKE, t.take_id, None, t.state.value)


def get_take(tx: Tx, take_id: str) -> Take | None:
    row = _first(tx, select(schema.takes).where(schema.takes.c.take_id == take_id))
    return None if row is None else _verified_take(tx, codec.decode_take(row))


def list_takes(tx: Tx, shot_id: str) -> tuple[Take, ...]:
    rows = tx.conn.execute(
        select(schema.takes)
        .where(schema.takes.c.shot_id == shot_id)
        .order_by(schema.takes.c.number)
    ).all()
    return tuple(_verified_take(tx, codec.decode_take(r)) for r in rows)


def list_takes_of_project(tx: Tx, project_id: str) -> tuple[Take, ...]:
    rows = tx.conn.execute(
        select(schema.takes)
        .select_from(schema.takes.join(schema.shots).join(schema.scenes))
        .where(schema.scenes.c.project_id == project_id)
        .order_by(schema.takes.c.shot_id, schema.takes.c.number)
    ).all()
    return tuple(_verified_take(tx, codec.decode_take(r)) for r in rows)


def update_take(tx: Tx, before: Take, after: Take, *, via: Sequence[StrEnum] = ()) -> None:
    _same_key(before.take_id, after.take_id)
    _move(
        tx,
        table=schema.takes,
        key_column="take_id",
        key=before.take_id,
        table_key="take",
        subject=EventSubject.TAKE,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "takes", codec.encode_take(before), codec.encode_take(after), "take_id"
        ),
    )


# ---------------------------------------------------------------- jobs


def insert_job(tx: Tx, job: Job, fingerprint_inputs_json: str | None = None) -> None:
    _insert(tx, schema.jobs, codec.encode_job(job, fingerprint_inputs_json))
    append_transition(tx, EventSubject.JOB, job.job_id, None, job.state.value)


def get_job(tx: Tx, job_id: str) -> Job | None:
    row = _first(tx, select(schema.jobs).where(schema.jobs.c.job_id == job_id))
    return None if row is None else codec.decode_job(row)


def get_job_for_take(tx: Tx, take_id: str) -> Job | None:
    row = _first(tx, select(schema.jobs).where(schema.jobs.c.take_id == take_id))
    return None if row is None else codec.decode_job(row)


def list_jobs(
    tx: Tx, *, project_id: str | None = None, states: Sequence[JobState] | None = None
) -> tuple[Job, ...]:
    statement = select(schema.jobs).order_by(schema.jobs.c.job_id)
    if project_id is not None:
        statement = statement.where(schema.jobs.c.project_id == project_id)
    if states is not None:
        statement = statement.where(schema.jobs.c.state.in_([s.value for s in states]))
    return tuple(codec.decode_job(r) for r in tx.conn.execute(statement).all())


def update_job(
    tx: Tx,
    before: Job,
    after: Job,
    *,
    via: Sequence[JobState] = (),
    fingerprint_inputs_json: str | None = None,
) -> None:
    """Move a job. Every edge of ``before -> via... -> after`` goes through ``check_job_transition``; the
    failure record is required only on the last edge (WAITING_RESOURCES -> FAILED needs a refusal).

    Resolution (R-54): while ``before.state`` is outside ``RESOLVED_REQUIRED_JOB_STATES`` the task, both
    fingerprints and ``fingerprint_inputs_json`` may change (``fingerprint_inputs_json=None`` keeps the stored
    text). Once ``before.state`` is inside that set they are frozen: a different task, fingerprint or inputs
    text raises ``ValueError``."""
    _same_key(before.job_id, after.job_id)
    chain = [before.state, *via, after.state]
    for index, (source, target) in enumerate(zip(chain, chain[1:], strict=False)):
        last = index == len(chain) - 2
        check_job_transition(source, target, failure=after.failure if last else None)
    old_row = codec.encode_job(before)
    new_row = codec.encode_job(after, fingerprint_inputs_json)
    values = _checked_values("jobs", old_row, new_row, "job_id")
    if before.state in RESOLVED_REQUIRED_JOB_STATES:
        stored_inputs = _scalar(
            tx,
            select(schema.jobs.c.fingerprint_inputs_json).where(
                schema.jobs.c.job_id == before.job_id
            ),
        )
        changed = [c for c in JOB_RESOLUTION_COLUMNS[:-1] if old_row[c] != new_row[c]]
        if fingerprint_inputs_json is not None and fingerprint_inputs_json != stored_inputs:
            changed.append("fingerprint_inputs_json")
        if changed:
            raise ValueError(
                f"jobs: creation-time columns cannot change in an update of a resolved "
                f"({before.state}) job: {changed}"
            )
        values = _without(values, *JOB_RESOLUTION_COLUMNS)
    elif fingerprint_inputs_json is None:
        values = _without(values, "fingerprint_inputs_json")
    _guarded_update(tx, schema.jobs, "job_id", before.job_id, "state", before.state.value, values)
    append_transition(
        tx,
        EventSubject.JOB,
        before.job_id,
        before.state.value,
        after.state.value,
        via=[v.value for v in via],
    )


# ---------------------------------------------------------------- attempts


def _attempt_links(tx: Tx, attempt_ids: Sequence[str]) -> dict[str, tuple[list[str], list[str]]]:
    links: dict[str, tuple[list[str], list[str]]] = {a: ([], []) for a in attempt_ids}
    if not attempt_ids:
        return links
    rows = tx.conn.execute(
        select(schema.attempt_outputs)
        .where(schema.attempt_outputs.c.attempt_id.in_(list(attempt_ids)))
        .order_by(
            schema.attempt_outputs.c.attempt_id,
            schema.attempt_outputs.c.kind,
            schema.attempt_outputs.c.position,
        )
    ).all()
    for row in rows:
        outputs, artifacts = links[row.attempt_id]
        if row.kind == AttemptOutputKind.OUTPUT.value:
            outputs.append(row.version_id)
        elif row.kind == AttemptOutputKind.ARTIFACT.value:
            artifacts.append(row.version_id)
        else:
            raise PersistenceCorruption(
                "attempt_outputs", row.attempt_id, "kind", f"unknown kind {row.kind!r}"
            )
    return links


def _insert_links(
    tx: Tx, attempt: Attempt, *, skip_outputs: int = 0, skip_artifacts: int = 0
) -> None:
    for kind, ids, skip in (
        (AttemptOutputKind.OUTPUT, attempt.output_version_ids, skip_outputs),
        (AttemptOutputKind.ARTIFACT, attempt.artifact_version_ids, skip_artifacts),
    ):
        for position, version_id in enumerate(ids, start=1):
            if position > skip:
                _insert(
                    tx,
                    schema.attempt_outputs,
                    {
                        "attempt_id": attempt.attempt_id,
                        "kind": kind.value,
                        "position": position,
                        "version_id": version_id,
                    },
                )


def _decode_attempts(tx: Tx, rows: Sequence[Any]) -> tuple[Attempt, ...]:
    links = _attempt_links(tx, [r.attempt_id for r in rows])
    return tuple(codec.decode_attempt(r, *links[r.attempt_id]) for r in rows)


def insert_attempt(tx: Tx, a: Attempt) -> None:
    _insert(tx, schema.attempts, codec.encode_attempt(a))
    _insert_links(tx, a)
    append_transition(tx, EventSubject.ATTEMPT, a.attempt_id, None, a.state.value)


def get_attempt(tx: Tx, attempt_id: str) -> Attempt | None:
    row = _first(tx, select(schema.attempts).where(schema.attempts.c.attempt_id == attempt_id))
    return None if row is None else _decode_attempts(tx, [row])[0]


def list_attempts(
    tx: Tx, *, job_id: str | None = None, states: Sequence[AttemptState] | None = None
) -> tuple[Attempt, ...]:
    statement = select(schema.attempts).order_by(schema.attempts.c.job_id, schema.attempts.c.number)
    if job_id is not None:
        statement = statement.where(schema.attempts.c.job_id == job_id)
    if states is not None:
        statement = statement.where(schema.attempts.c.state.in_([s.value for s in states]))
    return _decode_attempts(tx, tx.conn.execute(statement).all())


def update_attempt(
    tx: Tx,
    before: Attempt,
    after: Attempt,
    *,
    via: Sequence[StrEnum] = (),
    extra: Mapping[str, Any] | None = None,
) -> None:
    _same_key(before.attempt_id, after.attempt_id)
    for name in ("output_version_ids", "artifact_version_ids"):
        old, new = getattr(before, name), getattr(after, name)
        if tuple(new[: len(old)]) != tuple(old):
            raise ValueError(f"attempt {name} are append-only")
    _move(
        tx,
        table=schema.attempts,
        key_column="attempt_id",
        key=before.attempt_id,
        table_key="attempt",
        subject=EventSubject.ATTEMPT,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "attempts", codec.encode_attempt(before), codec.encode_attempt(after), "attempt_id"
        ),
        extra=extra,
    )
    _insert_links(
        tx,
        after,
        skip_outputs=len(before.output_version_ids),
        skip_artifacts=len(before.artifact_version_ids),
    )


# ---------------------------------------------------------------- assets


def insert_object(tx: Tx, project_id: str, ref: ObjectRef) -> bool:
    """Record an object once (content-addressed). Returns False when the same object already exists; a
    different size under the same digest is corruption, never a new object (ObjectRef)."""
    existing = get_object(tx, project_id, ref.sha256)
    if existing is not None:
        if existing != ref:
            raise DuplicateRowError(
                f"object {ref.key} exists with size {existing.size_bytes}, not {ref.size_bytes}"
            )
        return False
    _insert(tx, schema.objects, codec.encode_object(project_id, ref))
    return True


def get_object(tx: Tx, project_id: str, sha256: str) -> ObjectRef | None:
    row = _first(
        tx,
        select(schema.objects).where(
            schema.objects.c.project_id == project_id, schema.objects.c.sha256 == sha256
        ),
    )
    return None if row is None else codec.decode_object(row)[1]


def insert_asset(tx: Tx, a: Asset) -> None:
    _insert(tx, schema.assets, codec.encode_asset(a))


def get_asset(tx: Tx, asset_id: str) -> Asset | None:
    row = _first(tx, select(schema.assets).where(schema.assets.c.asset_id == asset_id))
    return None if row is None else codec.decode_asset(row)


def list_assets(tx: Tx, project_id: str) -> tuple[Asset, ...]:
    rows = tx.conn.execute(
        select(schema.assets)
        .where(schema.assets.c.project_id == project_id)
        .order_by(schema.assets.c.asset_id)
    ).all()
    return tuple(codec.decode_asset(r) for r in rows)


def _decode_version(tx: Tx, row: Any) -> AssetVersion:
    size = _scalar(
        tx,
        select(schema.objects.c.size_bytes).where(
            schema.objects.c.project_id == row.project_id,
            schema.objects.c.sha256 == row.object_sha256,
        ),
    )
    if size is None:
        raise PersistenceCorruption(
            "asset_versions", row.version_id, "object_sha256", "the object row is missing"
        )
    project_id, version = codec.decode_version(row, size)
    asset = get_asset(tx, version.asset_id)
    if asset is None or asset.project_id != project_id:
        raise PersistenceCorruption(
            "asset_versions", row.version_id, "project_id", "differs from the asset's project"
        )
    return version


def insert_version(tx: Tx, v: AssetVersion, project_id: str) -> None:
    """Insert a version. Its object row must exist (``insert_object``) with the same size (OQ-8)."""
    obj = get_object(tx, project_id, v.object_ref.sha256)
    if obj != v.object_ref:
        raise DuplicateRowError(
            f"object {v.object_ref.key} is not recorded in project {project_id}"
        )
    _insert(tx, schema.asset_versions, codec.encode_version(v, project_id))
    append_transition(tx, EventSubject.ASSET_VERSION, v.version_id, None, v.state.value)


def get_version(tx: Tx, version_id: str) -> AssetVersion | None:
    row = _first(
        tx, select(schema.asset_versions).where(schema.asset_versions.c.version_id == version_id)
    )
    return None if row is None else _decode_version(tx, row)


def list_versions(
    tx: Tx, *, project_id: str | None = None, asset_id: str | None = None
) -> tuple[AssetVersion, ...]:
    statement = select(schema.asset_versions).order_by(
        schema.asset_versions.c.asset_id, schema.asset_versions.c.version_number
    )
    if project_id is not None:
        statement = statement.where(schema.asset_versions.c.project_id == project_id)
    if asset_id is not None:
        statement = statement.where(schema.asset_versions.c.asset_id == asset_id)
    return tuple(_decode_version(tx, r) for r in tx.conn.execute(statement).all())


def update_version(
    tx: Tx, before: AssetVersion, after: AssetVersion, *, via: Sequence[StrEnum] = ()
) -> None:
    _same_key(before.version_id, after.version_id)
    project_id = _scalar(
        tx,
        select(schema.asset_versions.c.project_id).where(
            schema.asset_versions.c.version_id == before.version_id
        ),
    )
    if project_id is None:
        raise StaleStateError(f"asset_versions[{before.version_id}] does not exist")
    _move(
        tx,
        table=schema.asset_versions,
        key_column="version_id",
        key=before.version_id,
        table_key="asset_version",
        subject=EventSubject.ASSET_VERSION,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "asset_versions",
            codec.encode_version(before, project_id),
            codec.encode_version(after, project_id),
            "version_id",
        ),
    )


def insert_lineage(tx: Tx, edge: LineageEdge) -> None:
    _insert(tx, schema.lineage_edges, codec.encode_lineage(edge))


def list_lineage(tx: Tx, project_id: str) -> tuple[LineageEdge, ...]:
    versions = select(schema.asset_versions.c.version_id).where(
        schema.asset_versions.c.project_id == project_id
    )
    rows = tx.conn.execute(
        select(schema.lineage_edges)
        .where(schema.lineage_edges.c.child_version_id.in_(versions))
        .order_by(schema.lineage_edges.c.edge_seq)
    ).all()
    return tuple(codec.decode_lineage(r) for r in rows)


# ---------------------------------------------------------------- approvals


def insert_approval(tx: Tx, a: Approval, project_id: str) -> None:
    _insert(tx, schema.approvals, codec.encode_approval(a, project_id))
    append_transition(tx, EventSubject.APPROVAL, a.approval_id, None, a.state.value)


def get_approval(tx: Tx, approval_id: str) -> Approval | None:
    row = _first(tx, select(schema.approvals).where(schema.approvals.c.approval_id == approval_id))
    return None if row is None else codec.decode_approval(row)[1]


def list_approvals(tx: Tx, project_id: str) -> tuple[Approval, ...]:
    rows = tx.conn.execute(
        select(schema.approvals)
        .where(schema.approvals.c.project_id == project_id)
        .order_by(schema.approvals.c.approval_id)
    ).all()
    return tuple(codec.decode_approval(r)[1] for r in rows)


def update_approval(
    tx: Tx, before: Approval, after: Approval, project_id: str, *, via: Sequence[StrEnum] = ()
) -> None:
    _same_key(before.approval_id, after.approval_id)
    _move(
        tx,
        table=schema.approvals,
        key_column="approval_id",
        key=before.approval_id,
        table_key="approval",
        subject=EventSubject.APPROVAL,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "approvals",
            codec.encode_approval(before, project_id),
            codec.encode_approval(after, project_id),
            "approval_id",
        ),
    )


# ---------------------------------------------------------------- slots and bindings


def insert_slot(tx: Tx, s: Slot) -> None:
    _insert(tx, schema.slots, codec.encode_slot(s))


def get_slot(tx: Tx, slot_id: str) -> Slot | None:
    row = _first(tx, select(schema.slots).where(schema.slots.c.slot_id == slot_id))
    return None if row is None else codec.decode_slot(row)


def list_slots(tx: Tx, project_id: str) -> tuple[Slot, ...]:
    rows = tx.conn.execute(
        select(schema.slots)
        .where(schema.slots.c.project_id == project_id)
        .order_by(schema.slots.c.slot_id)
    ).all()
    return tuple(codec.decode_slot(r) for r in rows)


def update_slot(tx: Tx, before: Slot, after: Slot) -> None:
    """Slots only move between ACTIVE and RETIRED (no transition table, no event); retired is never deleted."""
    _same_key(before.slot_id, after.slot_id)
    _guarded_update(
        tx,
        schema.slots,
        "slot_id",
        before.slot_id,
        "state",
        before.state.value,
        _checked_values("slots", codec.encode_slot(before), codec.encode_slot(after), "slot_id"),
    )


def insert_binding(tx: Tx, b: SlotBinding) -> None:
    _insert(tx, schema.slot_bindings, codec.encode_binding(b))
    append_transition(tx, EventSubject.SLOT_BINDING, b.slot_binding_id, None, b.state.value)


def get_binding(tx: Tx, slot_binding_id: str) -> SlotBinding | None:
    row = _first(
        tx,
        select(schema.slot_bindings).where(
            schema.slot_bindings.c.slot_binding_id == slot_binding_id
        ),
    )
    return None if row is None else codec.decode_binding(row)


def list_bindings(
    tx: Tx, *, slot_id: str | None = None, project_id: str | None = None
) -> tuple[SlotBinding, ...]:
    statement = select(schema.slot_bindings).order_by(
        schema.slot_bindings.c.slot_id, schema.slot_bindings.c.sequence
    )
    if slot_id is not None:
        statement = statement.where(schema.slot_bindings.c.slot_id == slot_id)
    if project_id is not None:
        statement = statement.where(
            schema.slot_bindings.c.slot_id.in_(
                select(schema.slots.c.slot_id).where(schema.slots.c.project_id == project_id)
            )
        )
    return tuple(codec.decode_binding(r) for r in tx.conn.execute(statement).all())


def update_binding(
    tx: Tx, before: SlotBinding, after: SlotBinding, *, via: Sequence[StrEnum] = ()
) -> None:
    _same_key(before.slot_binding_id, after.slot_binding_id)
    _move(
        tx,
        table=schema.slot_bindings,
        key_column="slot_binding_id",
        key=before.slot_binding_id,
        table_key="slot_binding",
        subject=EventSubject.SLOT_BINDING,
        before=before.state,
        after=after.state,
        via=via,
        values=_checked_values(
            "slot_bindings",
            codec.encode_binding(before),
            codec.encode_binding(after),
            "slot_binding_id",
        ),
    )


# ---------------------------------------------------------------- boots


def insert_boot(tx: Tx, boot: Boot) -> None:
    _insert(tx, schema.boots, codec.encode_boot(boot))


def get_boot(tx: Tx, boot_id: str) -> Boot | None:
    row = _first(tx, select(schema.boots).where(schema.boots.c.boot_id == boot_id))
    return None if row is None else codec.decode_boot(row)


def list_boots(tx: Tx) -> tuple[Boot, ...]:
    rows = tx.conn.execute(
        select(schema.boots).order_by(schema.boots.c.started_at, schema.boots.c.boot_id)
    ).all()
    return tuple(codec.decode_boot(r) for r in rows)


def mark_boot_done(tx: Tx, boot_id: str) -> None:
    _write(tx)
    result = tx.conn.execute(
        update(schema.boots).where(schema.boots.c.boot_id == boot_id).values(marking_done=1)
    )
    if result.rowcount != 1:
        raise StaleStateError(f"boots[{boot_id}] does not exist")


# ---------------------------------------------------------------- GPU leases


def insert_lease(tx: Tx, lease: GpuLease) -> None:
    """Acquire: the partial UNIQUE index lets the database itself forbid a second active lease per GPU. Appends
    ``gpu_lease.acquired`` in the same transaction."""
    _insert(tx, schema.gpu_leases, codec.encode_lease(lease))
    append_lease_acquired(tx, lease)


def _append_lease_event(
    tx: Tx, kind: EventKind, lease: GpuLease, details: Mapping[str, Any]
) -> Event:
    return append_event(
        tx,
        kind=kind,
        subject_kind=EventSubject.GPU_LEASE,
        subject_id=lease.lease_id,
        payload={
            "gpu_index": lease.gpu_index,
            "holder_kind": lease.holder_kind.value,
            "holder_id": lease.holder_id,
            **details,
        },
    )


def append_lease_acquired(tx: Tx, lease: GpuLease) -> Event:
    """``gpu_lease.acquired`` (design section 6). ``insert_lease`` already calls this."""
    return _append_lease_event(
        tx, EventKind.GPU_LEASE_ACQUIRED, lease, {"pre_snapshot": lease.pre_snapshot}
    )


def append_lease_released(
    tx: Tx, lease: GpuLease, reason: ReleaseReason, snapshot: Mapping[str, Any] | None = None
) -> Event:
    """``gpu_lease.released`` (design section 6). ``release_lease`` already calls this."""
    return _append_lease_event(
        tx,
        EventKind.GPU_LEASE_RELEASED,
        lease,
        {"reason": ReleaseReason(reason).value, "return_snapshot": snapshot},
    )


def append_gpu_fault_cleared(tx: Tx, by: str, *, gpu_index: int = 0) -> Event:
    """``gpu.fault_cleared``: the operator ``by`` cleared a GPU fault, FAULT -> UNKNOWN (design section 6)."""
    check_text(by, "gpu_fault_cleared.by")
    return append_event(
        tx,
        kind=EventKind.GPU_FAULT_CLEARED,
        subject_kind=EventSubject.GPU,
        subject_id=str(gpu_index),
        actor=by,
        payload={"by": by, "from": "fault", "to": "unknown"},
    )


def get_lease(tx: Tx, lease_id: str) -> GpuLease | None:
    row = _first(tx, select(schema.gpu_leases).where(schema.gpu_leases.c.lease_id == lease_id))
    return None if row is None else codec.decode_lease(row)


def get_active_lease(tx: Tx, gpu_index: int = 0) -> GpuLease | None:
    row = _first(
        tx,
        select(schema.gpu_leases).where(
            schema.gpu_leases.c.gpu_index == gpu_index, schema.gpu_leases.c.released_at.is_(None)
        ),
    )
    return None if row is None else codec.decode_lease(row)


def list_active_leases(tx: Tx) -> tuple[GpuLease, ...]:
    rows = tx.conn.execute(
        select(schema.gpu_leases)
        .where(schema.gpu_leases.c.released_at.is_(None))
        .order_by(schema.gpu_leases.c.acquired_at)
    ).all()
    return tuple(codec.decode_lease(r) for r in rows)


def release_lease(
    tx: Tx, lease_id: str, reason: str, return_snapshot: Mapping[str, Any] | None = None
) -> None:
    """Close an active lease and append ``gpu_lease.released`` in the same transaction. ``reason`` must be a
    ``ReleaseReason`` value; anything else raises ``ValueError`` before any statement runs."""
    _write(tx)
    reason = ReleaseReason(reason).value
    result = tx.conn.execute(
        update(schema.gpu_leases)
        .where(schema.gpu_leases.c.lease_id == lease_id, schema.gpu_leases.c.released_at.is_(None))
        .values(
            released_at=codec.encode_dt(tx.now),
            release_reason=reason,
            return_snapshot_json=None
            if return_snapshot is None
            else codec.dump_json(return_snapshot),
        )
    )
    if result.rowcount != 1:
        raise StaleStateError(f"gpu_leases[{lease_id}] is not an active lease")
    lease = get_lease(tx, lease_id)
    assert lease is not None
    append_lease_released(tx, lease, ReleaseReason(reason), return_snapshot)


# ---------------------------------------------------------------- engine runs and versions


def insert_engine_run(tx: Tx, run: EngineRun) -> None:
    """Appends ``engine_run.transition`` (from nothing) in the same transaction (design section 7.5)."""
    _insert(tx, schema.engine_runs, codec.encode_engine_run(run))
    append_transition(tx, EventSubject.ENGINE_RUN, run.run_id, None, run.phase.value)


def get_engine_run(tx: Tx, run_id: str) -> EngineRun | None:
    row = _first(tx, select(schema.engine_runs).where(schema.engine_runs.c.run_id == run_id))
    return None if row is None else codec.decode_engine_run(row)


def get_engine_run_for_holder(tx: Tx, holder_kind: HolderKind, holder_id: str) -> EngineRun | None:
    row = _first(
        tx,
        select(schema.engine_runs).where(
            schema.engine_runs.c.holder_kind == holder_kind.value,
            schema.engine_runs.c.holder_id == holder_id,
        ),
    )
    return None if row is None else codec.decode_engine_run(row)


def get_engine_run_by_tag(tx: Tx, run_tag: str) -> EngineRun | None:
    row = _first(tx, select(schema.engine_runs).where(schema.engine_runs.c.run_tag == run_tag))
    return None if row is None else codec.decode_engine_run(row)


def list_engine_runs(tx: Tx, *, phases: Sequence[StrEnum] | None = None) -> tuple[EngineRun, ...]:
    statement = select(schema.engine_runs).order_by(
        schema.engine_runs.c.created_at, schema.engine_runs.c.run_id
    )
    if phases is not None:
        statement = statement.where(schema.engine_runs.c.phase.in_([p.value for p in phases]))
    return tuple(codec.decode_engine_run(r) for r in tx.conn.execute(statement).all())


def update_engine_run(tx: Tx, before: EngineRun, after: EngineRun) -> None:
    """Move a run along ``ENGINE_PHASE_EDGES`` (design section 7.5); the UPDATE is guarded by the old phase.
    Appends one ``engine_run.transition`` in the same transaction."""
    _same_key(before.run_id, after.run_id)
    if after.phase not in ENGINE_PHASE_EDGES[before.phase]:
        raise ValueError(
            f"engine run phase {before.phase.value} -> {after.phase.value} is not allowed"
        )
    _guarded_update(
        tx,
        schema.engine_runs,
        "run_id",
        before.run_id,
        "phase",
        before.phase.value,
        _checked_values(
            "engine_runs", codec.encode_engine_run(before), codec.encode_engine_run(after), "run_id"
        ),
    )
    append_transition(
        tx, EventSubject.ENGINE_RUN, before.run_id, before.phase.value, after.phase.value
    )


def append_engine_version(tx: Tx, observation: EngineVersionObservation) -> int:
    """Append-only (a trigger forbids UPDATE and DELETE). Returns the new ``observation_seq``."""
    result = _insert(tx, schema.engine_versions, codec.encode_engine_version(observation))
    return int(result.inserted_primary_key[0])


def newest_engine_version(tx: Tx, engine_id: str) -> EngineVersionObservation | None:
    row = _first(
        tx,
        select(schema.engine_versions)
        .where(schema.engine_versions.c.engine_id == engine_id)
        .order_by(schema.engine_versions.c.observation_seq.desc())
        .limit(1),
    )
    return None if row is None else codec.decode_engine_version(row)


def list_engine_versions(
    tx: Tx, engine_id: str | None = None
) -> tuple[EngineVersionObservation, ...]:
    statement = select(schema.engine_versions).order_by(schema.engine_versions.c.observation_seq)
    if engine_id is not None:
        statement = statement.where(schema.engine_versions.c.engine_id == engine_id)
    return tuple(codec.decode_engine_version(r) for r in tx.conn.execute(statement).all())


# ---------------------------------------------------------------- ingestion


def append_ingest_quarantined(
    tx: Tx, attempt_id: str, *, quarantine_name: str, reason: str, sha256: str | None = None
) -> Event:
    """``ingest.quarantined`` (design section 8 step 5): a staged file of the attempt was moved to
    ``store\\quarantine`` under ``quarantine_name``. No asset-version row is written."""
    check_id(attempt_id, "ingest_quarantined.attempt_id")
    check_text(quarantine_name, "ingest_quarantined.quarantine_name")
    check_text(reason, "ingest_quarantined.reason")
    if sha256 is not None:
        check_sha256(sha256, "ingest_quarantined.sha256")
    return append_event(
        tx,
        kind=EventKind.INGEST_QUARANTINED,
        subject_kind=EventSubject.ATTEMPT,
        subject_id=attempt_id,
        payload={"quarantine_name": quarantine_name, "reason": reason, "sha256": sha256},
    )


# ---------------------------------------------------------------- stop requests


def insert_stop_request(tx: Tx, request: StopRequest) -> None:
    _insert(tx, schema.stop_requests, codec.encode_stop_request(request))


def get_stop_request(tx: Tx, request_id: str) -> StopRequest | None:
    row = _first(
        tx, select(schema.stop_requests).where(schema.stop_requests.c.request_id == request_id)
    )
    return None if row is None else codec.decode_stop_request(row)


def list_pending_stop_requests(tx: Tx) -> tuple[StopRequest, ...]:
    rows = tx.conn.execute(
        select(schema.stop_requests)
        .where(schema.stop_requests.c.handled_at.is_(None))
        .order_by(schema.stop_requests.c.requested_at, schema.stop_requests.c.request_id)
    ).all()
    return tuple(codec.decode_stop_request(r) for r in rows)


def mark_stop_request_handled(tx: Tx, request_id: str, boot_id: str | None) -> None:
    _write(tx)
    result = tx.conn.execute(
        update(schema.stop_requests)
        .where(
            schema.stop_requests.c.request_id == request_id,
            schema.stop_requests.c.handled_at.is_(None),
        )
        .values(handled_at=codec.encode_dt(tx.now), handled_boot_id=boot_id)
    )
    if result.rowcount != 1:
        raise StaleStateError(f"stop_requests[{request_id}] is not pending")


# ---------------------------------------------------------------- calibration


def insert_calibration_run(tx: Tx, run: CalibrationRun) -> None:
    _insert(tx, schema.calibration_runs, codec.encode_calibration_run(run))
    append_transition(tx, EventSubject.CALIBRATION_RUN, run.run_id, None, run.state.value)


def get_calibration_run(tx: Tx, run_id: str) -> CalibrationRun | None:
    row = _first(
        tx, select(schema.calibration_runs).where(schema.calibration_runs.c.run_id == run_id)
    )
    return None if row is None else codec.decode_calibration_run(row)


def list_calibration_runs(
    tx: Tx, *, states: Sequence[StrEnum] | None = None
) -> tuple[CalibrationRun, ...]:
    statement = select(schema.calibration_runs).order_by(
        schema.calibration_runs.c.planned_at, schema.calibration_runs.c.run_id
    )
    if states is not None:
        statement = statement.where(schema.calibration_runs.c.state.in_([s.value for s in states]))
    return tuple(codec.decode_calibration_run(r) for r in tx.conn.execute(statement).all())


def update_calibration_run(
    tx: Tx,
    before: CalibrationRun,
    after: CalibrationRun,
    *,
    via: Sequence[CalibrationState] = (),
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Move a calibration run (guarded by the old state, one event). Every edge of ``before -> via... -> after``
    must be in ``CALIBRATION_EDGES`` (design section 5.2); otherwise ``ValueError``."""
    _same_key(before.run_id, after.run_id)
    chain = [before.state, *via, after.state]
    for source, target in zip(chain, chain[1:], strict=False):
        if target not in CALIBRATION_EDGES[source]:
            raise ValueError(f"calibration run {source.value} -> {target.value} is not an edge")
    values = _checked_values(
        "calibration_runs",
        codec.encode_calibration_run(before),
        codec.encode_calibration_run(after),
        "run_id",
    )
    _guarded_update(
        tx, schema.calibration_runs, "run_id", before.run_id, "state", before.state.value, values
    )
    append_transition(
        tx,
        EventSubject.CALIBRATION_RUN,
        before.run_id,
        before.state.value,
        after.state.value,
        via=[v.value for v in via],
        extra=extra,
    )


def insert_calibration_sample(tx: Tx, sample: CalibrationSample) -> None:
    _insert(tx, schema.calibration_samples, codec.encode_calibration_sample(sample))


def list_calibration_samples(tx: Tx, run_id: str) -> tuple[CalibrationSample, ...]:
    rows = tx.conn.execute(
        select(schema.calibration_samples)
        .where(schema.calibration_samples.c.run_id == run_id)
        .order_by(schema.calibration_samples.c.seq)
    ).all()
    return tuple(codec.decode_calibration_sample(r) for r in rows)


# ---------------------------------------------------------------- model digests


def put_model_digest(tx: Tx, digest: ModelDigest) -> None:
    """A new ``(path, size, mtime_ns)`` key is a new row; old rows are kept (OQ-20)."""
    _insert(tx, schema.model_digests, codec.encode_model_digest(digest))


def get_model_digest(tx: Tx, path: str, size_bytes: int, mtime_ns: int) -> ModelDigest | None:
    row = _first(
        tx,
        select(schema.model_digests).where(
            schema.model_digests.c.path == path,
            schema.model_digests.c.size_bytes == size_bytes,
            schema.model_digests.c.mtime_ns == mtime_ns,
        ),
    )
    return None if row is None else codec.decode_model_digest(row)


def list_model_digests(tx: Tx) -> tuple[ModelDigest, ...]:
    rows = tx.conn.execute(
        select(schema.model_digests).order_by(
            schema.model_digests.c.path, schema.model_digests.c.mtime_ns
        )
    ).all()
    return tuple(codec.decode_model_digest(r) for r in rows)


# ---------------------------------------------------------------- snapshot


def load_snapshot(tx: Tx, project_id: str) -> DomainSnapshot:
    """Everything stored about one project as a ``DomainSnapshot`` (gates, dependencies and slot links are not
    stored in M0.4). The caller runs ``validate_snapshot``; any issue stops the supervisor (design 2.3).
    A take's fingerprints must equal those of its job."""
    project = get_project(tx, project_id)
    if project is None:
        raise KeyError(f"project {project_id} does not exist")
    takes = list_takes_of_project(tx, project_id)
    jobs = list_jobs(tx, project_id=project_id)
    by_take = {t.take_id: t for t in takes}
    for job in jobs:
        take = by_take.get(job.take_id) if job.take_id else None
        if take is None:
            continue
        for column, stored, expected in (
            ("identity_hash", job.identity_hash, take.identity_hash),
            ("task_fingerprint", job.task_fingerprint, take.task_fingerprint),
        ):
            if stored is not None and stored != expected:
                raise PersistenceCorruption(
                    "jobs",
                    job.job_id,
                    column,
                    f"differs from the fingerprint of take {take.take_id}",
                )
    attempts = tuple(a for job in jobs for a in list_attempts(tx, job_id=job.job_id))
    return DomainSnapshot(
        project=project,
        scenes=list_scenes(tx, project_id),
        shots=list_shots(tx, project_id),
        takes=takes,
        assets=list_assets(tx, project_id),
        asset_versions=list_versions(tx, project_id=project_id),
        lineage=list_lineage(tx, project_id),
        jobs=jobs,
        attempts=attempts,
        approvals=list_approvals(tx, project_id),
        slots=list_slots(tx, project_id),
        slot_bindings=list_bindings(tx, project_id=project_id),
    )
