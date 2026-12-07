"""SQLAlchemy Core tables of the M0.4 database (design section 2.2). Every table is declared here, including the
ones that later slices fill (leases, engine runs, versions, stop requests, calibration, model digests).

Encodings (design section 2.2): enums are ``.value`` TEXT with a CHECK generated from the enum; parameter maps
and specs are canonical JSON v2 text; fps is the ``Rational`` text ``num/den``; a seed is a decimal TEXT (up to
2**64-1); a fingerprint is ``Fingerprint.key`` plus a ``<name>_complete`` flag; timestamps are UTC ISO-8601 text
with an offset. The CHECKs are a second net: the codec validates on load (``codec.py``).

The Alembic revision ``m04_0001`` holds this DDL as frozen text. A test compares the migrated database with
``create_all`` of this module, so an edit here without a matching DDL change fails the suite. Until S13 creates
the first database that change is made in ``m04_0001`` itself (ruling R-63); afterwards it is a new revision.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.engine import Connection

from studio.domain.assets import LineageRelation
from studio.domain.recovery import (
    AttemptEndCause,
    AttemptInitiator,
    AttemptOrigin,
    ErrorClass,
    TakeOrigin,
)
from studio.domain.slots import Cardinality, SlotBinder, SlotDirection, SlotOwnerKind, SlotState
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
from studio.domain.validation import _CURRENT_APPROVAL_STATES
from studio.domain.vocab import MediaType
from studio.domain.workflow import ApprovalAuthority, ApprovalPurpose, ApprovalSubjectKind
from studio.persistence.vocab import (
    AttemptOutputKind,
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

SCHEMA_REVISION = "m04_0001"

metadata = MetaData(
    naming_convention={
        "pk": "pk_%(table_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "ix": "ix_%(table_name)s_%(column_0_name)s",
    }
)


def _enum(column: str, enum: type[StrEnum]) -> CheckConstraint:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return CheckConstraint(f"{column} IN ({values})", name=f"{column}_enum")


def _flag(column: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IN (0, 1)", name=f"{column}_flag")


def _fp(name: str, *, nullable: bool = False) -> list[Column]:
    """A fingerprint: ``Fingerprint.key`` plus the ``complete`` flag (the key omits it)."""
    return [
        Column(name, Text, nullable=nullable),
        Column(f"{name}_complete", Integer, nullable=nullable),
    ]


def _fp_checks(name: str, table_kind: str) -> list[CheckConstraint]:
    return [
        _flag(f"{name}_complete"),
        CheckConstraint(
            f"{name} IS NULL OR {name} LIKE '{table_kind}/v%/sha256:%'", name=f"{name}_kind"
        ),
        CheckConstraint(f"({name} IS NULL) = ({name}_complete IS NULL)", name=f"{name}_pair"),
    ]


def _pos(column: str) -> CheckConstraint:
    return CheckConstraint(f"{column} >= 1", name=f"{column}_positive")


def _t(name: str, *items: object, **kw: object) -> Table:
    return Table(name, metadata, *items, **kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------- production

projects = _t(
    "projects",
    Column("project_id", Text, primary_key=True),
    Column("slug", Text, nullable=False, unique=True),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False),
    Column("state", Text, nullable=False),
    _enum("state", ProjectState),
)

scenes = _t(
    "scenes",
    Column("scene_id", Text, primary_key=True),
    Column("project_id", Text, ForeignKey("projects.project_id"), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("summary", Text, nullable=False),
    _pos("ordinal"),
    UniqueConstraint("project_id", "ordinal", name="uq_scenes_project_ordinal"),
)

shots = _t(
    "shots",
    Column("shot_id", Text, primary_key=True),
    Column("scene_id", Text, ForeignKey("scenes.scene_id"), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("notes", Text, nullable=False),
    Column("creative_json", Text, nullable=False),
    Column("execution_json", Text, nullable=False),
    Column("state", Text, nullable=False),
    _pos("ordinal"),
    _enum("state", ShotState),
    # Mirrors the domain rule that shot ordinals of a scene are unique (validation._contiguous, R-47).
    UniqueConstraint("scene_id", "ordinal", name="uq_shots_scene_ordinal"),
)

# ---------------------------------------------------------------- assets

objects = _t(
    "objects",
    Column("project_id", Text, ForeignKey("projects.project_id"), nullable=False),
    Column("sha256", Text, nullable=False),
    Column("size_bytes", Integer, nullable=False),
    CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
    CheckConstraint("length(sha256) = 64", name="sha256_length"),
    PrimaryKeyConstraint("project_id", "sha256", name="pk_objects"),
)

assets = _t(
    "assets",
    Column("asset_id", Text, primary_key=True),
    Column("project_id", Text, ForeignKey("projects.project_id"), nullable=False),
    Column("media_type", Text, nullable=False),
    Column("name", Text, nullable=False),
    _enum("media_type", MediaType),
)

asset_versions = _t(
    "asset_versions",
    Column("version_id", Text, primary_key=True),
    Column("asset_id", Text, ForeignKey("assets.asset_id"), nullable=False),
    Column("project_id", Text, nullable=False),
    Column("version_number", Integer, nullable=False),
    Column("state", Text, nullable=False),
    Column("object_sha256", Text, nullable=False),
    Column("metadata_json", Text, nullable=False),
    Column("provenance_json", Text, nullable=False),
    Column("rights_json", Text, nullable=False),
    Column("created_at", Text),
    _pos("version_number"),
    _enum("state", AssetState),
    ForeignKeyConstraint(
        ["project_id", "object_sha256"],
        ["objects.project_id", "objects.sha256"],
        name="fk_asset_versions_object",
    ),
    UniqueConstraint("asset_id", "version_number", name="uq_asset_versions_asset_number"),
)

lineage_edges = _t(
    "lineage_edges",
    Column("edge_seq", Integer, primary_key=True, autoincrement=True),
    Column("parent_version_id", Text, ForeignKey("asset_versions.version_id"), nullable=False),
    Column("child_version_id", Text, ForeignKey("asset_versions.version_id"), nullable=False),
    Column("relation", Text, nullable=False),
    Column("role", Text),
    _enum("relation", LineageRelation),
    CheckConstraint("parent_version_id <> child_version_id", name="no_self_edge"),
)
# SQLite treats NULLs as distinct in a UNIQUE index, so the optional role is folded in (OQ-9).
Index(
    "uq_lineage_edges_edge",
    lineage_edges.c.parent_version_id,
    lineage_edges.c.child_version_id,
    lineage_edges.c.relation,
    text("COALESCE(role, '')"),
    unique=True,
)

# ---------------------------------------------------------------- approvals, takes

approvals = _t(
    "approvals",
    Column("approval_id", Text, primary_key=True),
    Column("project_id", Text, ForeignKey("projects.project_id"), nullable=False),
    Column("subject_kind", Text, nullable=False),
    Column("subject_id", Text, nullable=False),
    Column("purpose", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("authority", Text, nullable=False),
    Column("policy_ref", Text),
    Column("decided_by", Text),
    Column("decided_at", Text),
    Column("comment", Text, nullable=False),
    Column("stale_reason", Text),
    Column("stale_at", Text),
    Column("stale_codes_json", Text, nullable=False),
    _enum("subject_kind", ApprovalSubjectKind),
    _enum("purpose", ApprovalPurpose),
    _enum("state", ApprovalState),
    _enum("authority", ApprovalAuthority),
)
Index("ix_approvals_subject", approvals.c.subject_kind, approvals.c.subject_id)
# Mirrors the domain rule approval.multiple_current (validation.py): one current approval per subject and purpose.
# "Current" is exactly the domain's set of states, so the two cannot drift apart.
Index(
    "uq_approvals_current",
    approvals.c.subject_kind,
    approvals.c.subject_id,
    approvals.c.purpose,
    unique=True,
    sqlite_where=text(
        "state IN (" + ", ".join(f"'{s.value}'" for s in _CURRENT_APPROVAL_STATES) + ")"
    ),
)

takes = _t(
    "takes",
    Column("take_id", Text, primary_key=True),
    Column("shot_id", Text, ForeignKey("shots.shot_id"), nullable=False),
    Column("number", Integer, nullable=False),
    *_fp("identity_hash"),
    *_fp("task_fingerprint"),
    Column("seed", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("origin", Text, nullable=False),
    Column("source_take_id", Text, ForeignKey("takes.take_id")),
    Column("reason", Text, nullable=False),
    Column("exact", Integer),
    Column("adaptation_approval_id", Text, ForeignKey("approvals.approval_id")),
    Column("adapted_keys_json", Text, nullable=False),
    Column("output_version_ids_json", Text, nullable=False),
    _pos("number"),
    _enum("state", TakeState),
    _enum("origin", TakeOrigin),
    *_fp_checks("identity_hash", "creative_identity"),
    *_fp_checks("task_fingerprint", "task_fingerprint"),
    CheckConstraint(
        "identity_hash IS NOT NULL AND task_fingerprint IS NOT NULL", name="fingerprints_set"
    ),
    CheckConstraint("exact IS NULL OR exact IN (0, 1)", name="exact_flag"),
    # A seed is a decimal string up to 2**64-1 (20 digits); the codec checks the exact range.
    CheckConstraint(
        "length(seed) BETWEEN 1 AND 20 AND seed NOT GLOB '*[^0-9]*'", name="seed_decimal"
    ),
    UniqueConstraint("shot_id", "number", name="uq_takes_shot_number"),
)

# ---------------------------------------------------------------- jobs, attempts

jobs = _t(
    "jobs",
    Column("job_id", Text, primary_key=True),
    Column("project_id", Text, ForeignKey("projects.project_id"), nullable=False),
    Column("take_id", Text, ForeignKey("takes.take_id"), unique=True),
    Column("state", Text, nullable=False),
    Column("task_json", Text, nullable=False),
    *_fp("identity_hash", nullable=True),
    *_fp("task_fingerprint", nullable=True),
    Column("recovery_policy_json", Text, nullable=False),
    Column("recovery_policy_digest", Text, nullable=False),
    Column("failure_json", Text),
    # OQ-7: the inputs of the task fingerprint, so that the stored fingerprints can be re-checked (design 2.3).
    Column("fingerprint_inputs_json", Text),
    _enum("state", JobState),
    *_fp_checks("identity_hash", "creative_identity"),
    *_fp_checks("task_fingerprint", "task_fingerprint"),
    CheckConstraint(
        "recovery_policy_digest LIKE 'recovery_policy/v%/sha256:%'", name="policy_digest_kind"
    ),
)
Index("ix_jobs_state", jobs.c.state)

boots = _t(
    "boots",
    Column("boot_id", Text, primary_key=True),
    Column("started_at", Text, nullable=False),
    Column("host_boot_at", Text, nullable=False),
    Column("marking_done", Integer, nullable=False),
    _flag("marking_done"),
)

attempts = _t(
    "attempts",
    Column("attempt_id", Text, primary_key=True),
    Column("job_id", Text, ForeignKey("jobs.job_id"), nullable=False),
    Column("number", Integer, nullable=False),
    Column("initiated_by", Text, nullable=False),
    Column("initiated_by_name", Text),
    Column("state", Text, nullable=False),
    Column("origin", Text, nullable=False),
    Column("previous_attempt_id", Text, ForeignKey("attempts.attempt_id")),
    Column("resume_artifact_version_id", Text, ForeignKey("asset_versions.version_id")),
    Column("resume_artifact_sha256", Text),
    Column("error_class", Text),
    Column("cause", Text),
    Column("interrupted_boot_id", Text, ForeignKey("boots.boot_id")),
    Column("started_at", Text),
    Column("finished_at", Text),
    _pos("number"),
    _enum("initiated_by", AttemptInitiator),
    _enum("state", AttemptState),
    _enum("origin", AttemptOrigin),
    _enum("error_class", ErrorClass),
    _enum("cause", AttemptEndCause),
    UniqueConstraint("job_id", "number", name="uq_attempts_job_number"),
)
Index("ix_attempts_state", attempts.c.state)

attempt_outputs = _t(
    "attempt_outputs",
    Column("attempt_id", Text, ForeignKey("attempts.attempt_id"), nullable=False),
    Column("kind", Text, nullable=False),
    Column("position", Integer, nullable=False),
    Column("version_id", Text, ForeignKey("asset_versions.version_id"), nullable=False),
    _enum("kind", AttemptOutputKind),
    CheckConstraint("position >= 1", name="position_positive"),
    UniqueConstraint("attempt_id", "kind", "position", name="uq_attempt_outputs_position"),
    UniqueConstraint("attempt_id", "version_id", name="uq_attempt_outputs_version"),
)

# ---------------------------------------------------------------- slots

slots = _t(
    "slots",
    Column("slot_id", Text, primary_key=True),
    Column("project_id", Text, ForeignKey("projects.project_id"), nullable=False),
    Column("owner_kind", Text, nullable=False),
    Column("owner_id", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("direction", Text, nullable=False),
    Column("media_type", Text, nullable=False),
    Column("required", Integer, nullable=False),
    Column("cardinality", Text, nullable=False),
    Column("max_items", Integer),
    Column("constraints_json", Text, nullable=False),
    Column("requires_selection_approval", Integer, nullable=False),
    Column("state", Text, nullable=False),
    _enum("owner_kind", SlotOwnerKind),
    _enum("direction", SlotDirection),
    _enum("media_type", MediaType),
    _enum("cardinality", Cardinality),
    _enum("state", SlotState),
    _flag("required"),
    _flag("requires_selection_approval"),
    CheckConstraint("max_items IS NULL OR max_items >= 1", name="max_items_positive"),
)
# Mirrors the domain rule "slot.role_duplicate": (owner kind, owner, direction, role) is unique among ACTIVE
# slots (validation of slots.py, R-47).
Index(
    "uq_slots_active_role",
    slots.c.owner_kind,
    slots.c.owner_id,
    slots.c.direction,
    slots.c.role,
    unique=True,
    sqlite_where=text("state = 'active'"),
)

slot_bindings = _t(
    "slot_bindings",
    Column("slot_binding_id", Text, primary_key=True),
    Column("slot_id", Text, ForeignKey("slots.slot_id"), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("position", Integer),
    Column("version_id", Text, ForeignKey("asset_versions.version_id"), nullable=False),
    Column("sha256", Text, nullable=False),
    Column("take_id", Text, ForeignKey("takes.take_id")),
    Column("upstream_slot_binding_id", Text, ForeignKey("slot_bindings.slot_binding_id")),
    Column("supersedes_slot_binding_id", Text, ForeignKey("slot_bindings.slot_binding_id")),
    Column("state", Text, nullable=False),
    Column("bound_by", Text, nullable=False),
    Column("bound_by_name", Text, nullable=False),
    Column("bound_at", Text, nullable=False),
    Column("reason", Text, nullable=False),
    _pos("sequence"),
    CheckConstraint("position IS NULL OR position >= 1", name="position_positive"),
    _enum("state", SlotBindingState),
    _enum("bound_by", SlotBinder),
    UniqueConstraint("slot_id", "sequence", name="uq_slot_bindings_slot_sequence"),
)

# ---------------------------------------------------------------- event log

events = _t(
    "events",
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("event_id", Text, nullable=False, unique=True),
    Column("at", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("subject_kind", Text, nullable=False),
    Column("subject_id", Text, nullable=False),
    Column("boot_id", Text, ForeignKey("boots.boot_id")),
    Column("actor", Text, nullable=False),
    Column("payload_json", Text, nullable=False),
    _enum("kind", EventKind),
    _enum("subject_kind", EventSubject),
    sqlite_autoincrement=True,
)
Index("ix_events_subject", events.c.subject_kind, events.c.subject_id)

# ---------------------------------------------------------------- resources and engines

gpu_leases = _t(
    "gpu_leases",
    Column("lease_id", Text, primary_key=True),
    Column("gpu_index", Integer, nullable=False),
    Column("holder_kind", Text, nullable=False),
    Column("holder_id", Text, nullable=False),
    Column("acquired_at", Text, nullable=False),
    Column("released_at", Text),
    Column("release_reason", Text),
    Column("pre_snapshot_json", Text, nullable=False),
    Column("return_snapshot_json", Text),
    _enum("holder_kind", HolderKind),
    CheckConstraint("gpu_index >= 0", name="gpu_index_nonnegative"),
    CheckConstraint("(released_at IS NULL) = (release_reason IS NULL)", name="release_pair"),
)
# One active lease per GPU: the database itself forbids a second one (HardwareProfile.gpu_slots = 1).
Index(
    "uq_gpu_leases_active",
    gpu_leases.c.gpu_index,
    unique=True,
    sqlite_where=text("released_at IS NULL"),
)

engine_runs = _t(
    "engine_runs",
    Column("run_id", Text, primary_key=True),
    Column("engine_id", Text, nullable=False),
    Column("holder_kind", Text, nullable=False),
    Column("holder_id", Text, nullable=False),
    Column("run_tag", Text, nullable=False, unique=True),
    Column("phase", Text, nullable=False),
    Column("prompt_id", Text),
    Column("pid", Integer),
    # Raw Windows FILETIME ticks (ruling R-43); never converted to a datetime.
    Column("process_created_100ns", Integer),
    Column("engine_version", Text),
    Column("env_names_json", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("phase_at", Text, nullable=False),
    _enum("holder_kind", HolderKind),
    _enum("phase", EnginePhase),
    CheckConstraint("(pid IS NULL) = (process_created_100ns IS NULL)", name="process_pair"),
    CheckConstraint("phase <> 'launching' OR pid IS NULL", name="launching_has_no_pid"),
    UniqueConstraint("holder_kind", "holder_id", name="uq_engine_runs_holder"),
)

engine_versions = _t(
    "engine_versions",
    Column("observation_seq", Integer, primary_key=True, autoincrement=True),
    Column("engine_id", Text, nullable=False),
    Column("version", Text),
    Column("observed_at", Text, nullable=False),
    Column("boot_id", Text, ForeignKey("boots.boot_id")),
    Column("source", Text, nullable=False),
    _enum("source", VersionSource),
    sqlite_autoincrement=True,
)
Index("ix_engine_versions_engine", engine_versions.c.engine_id, engine_versions.c.observation_seq)

stop_requests = _t(
    "stop_requests",
    Column("request_id", Text, primary_key=True),
    Column("target_kind", Text, nullable=False),
    Column("target_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("requested_by", Text, nullable=False),
    Column("requested_at", Text, nullable=False),
    Column("handled_at", Text),
    Column("handled_boot_id", Text, ForeignKey("boots.boot_id")),
    _enum("target_kind", StopTargetKind),
    _enum("kind", StopKind),
)

# ---------------------------------------------------------------- calibration, model digests

calibration_runs = _t(
    "calibration_runs",
    Column("run_id", Text, primary_key=True),
    Column("binding_id", Text, nullable=False),
    Column("engine_id", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("plan_json", Text, nullable=False),
    Column("plan_token", Text, nullable=False),
    Column("planned_at", Text, nullable=False),
    Column("authorized_by", Text),
    Column("authorized_at", Text),
    Column("max_minutes", Integer),
    Column("started_at", Text),
    Column("ended_at", Text),
    Column("reason", Text),
    Column("engine_version", Text),
    Column("report_sha256", Text),
    _enum("state", CalibrationState),
    CheckConstraint("max_minutes IS NULL OR max_minutes >= 1", name="max_minutes_positive"),
)
Index("ix_calibration_runs_state", calibration_runs.c.state)

calibration_samples = _t(
    "calibration_samples",
    Column("run_id", Text, ForeignKey("calibration_runs.run_id"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("at", Text, nullable=False),
    Column("phase", Text, nullable=False),
    Column("vram_free_bytes", Integer),
    Column("ram_available_bytes", Integer),
    Column("commit_available_bytes", Integer),
    Column("process_tree_rss_bytes", Integer),
    Column("extra_json", Text, nullable=False),
    _enum("phase", SamplePhase),
    CheckConstraint("seq >= 1", name="seq_positive"),
    PrimaryKeyConstraint("run_id", "seq", name="pk_calibration_samples"),
)

model_digests = _t(
    "model_digests",
    Column("path", Text, nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("mtime_ns", Integer, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("computed_at", Text, nullable=False),
    CheckConstraint("size_bytes >= 0 AND mtime_ns >= 0", name="nonnegative"),
    CheckConstraint("length(sha256) = 64", name="sha256_length"),
    PrimaryKeyConstraint("path", "size_bytes", "mtime_ns", name="pk_model_digests"),
)

# ---------------------------------------------------------------- append-only triggers (OQ-12)

_APPEND_ONLY = ("events", "engine_versions")
TRIGGER_SQL: tuple[str, ...] = tuple(
    f"CREATE TRIGGER {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
    f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
    for table in _APPEND_ONLY
    for verb in ("UPDATE", "DELETE")
)

TABLE_NAMES: tuple[str, ...] = tuple(sorted(metadata.tables))


def create_all(connection: Connection) -> None:
    """Create every table, index and trigger (tests compare this with the migrated database)."""
    metadata.create_all(connection)
    for statement in TRIGGER_SQL:
        connection.exec_driver_sql(statement)
