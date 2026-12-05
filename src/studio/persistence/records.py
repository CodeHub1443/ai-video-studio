"""Records of the tables that have no domain entity (design section 2.2). Standard library only.

They mirror the table rows one to one; nothing here reads a clock or an engine. Parameter maps are frozen with
the domain's ``freeze_params`` so a record is immutable like the domain entities.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from studio.domain.canonical import ParamMap, freeze_params
from studio.domain.errors import fail
from studio.domain.ids import check_id, check_optional_id, check_text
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


def _aware(value: datetime | None, path: str) -> None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        fail("time.naive", path, "timestamps must be timezone-aware")


def _set(obj: object, name: str, value: Any) -> None:
    object.__setattr__(obj, name, value)


@dataclass(frozen=True, kw_only=True)
class Boot:
    boot_id: str
    started_at: datetime
    host_boot_at: datetime
    marking_done: bool = False

    def __post_init__(self) -> None:
        check_id(self.boot_id, "boot.boot_id")
        _aware(self.started_at, "boot.started_at")
        _aware(self.host_boot_at, "boot.host_boot_at")


@dataclass(frozen=True, kw_only=True)
class Event:
    """One row of ``events`` (read view)."""

    seq: int
    event_id: str
    at: datetime
    kind: EventKind
    subject_kind: EventSubject
    subject_id: str
    boot_id: str | None
    actor: str
    payload: ParamMap = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class GpuLease:
    lease_id: str
    gpu_index: int
    holder_kind: HolderKind
    holder_id: str
    acquired_at: datetime
    released_at: datetime | None = None
    release_reason: str | None = None
    pre_snapshot: ParamMap = field(default_factory=dict)
    return_snapshot: ParamMap | None = None

    def __post_init__(self) -> None:
        check_id(self.lease_id, "lease.lease_id")
        check_id(self.holder_id, "lease.holder_id")
        if (
            isinstance(self.gpu_index, bool)
            or not isinstance(self.gpu_index, int)
            or self.gpu_index < 0
        ):
            fail("lease.gpu_index", "lease.gpu_index", "must be an integer >= 0")
        _aware(self.acquired_at, "lease.acquired_at")
        _aware(self.released_at, "lease.released_at")
        if (self.released_at is None) != (self.release_reason is None):
            fail("lease.release", "lease", "released_at and release_reason go together")
        if self.release_reason is not None:
            check_text(self.release_reason, "lease.release_reason")
        _set(self, "pre_snapshot", freeze_params(self.pre_snapshot, "lease.pre_snapshot"))
        if self.return_snapshot is not None:
            _set(
                self,
                "return_snapshot",
                freeze_params(self.return_snapshot, "lease.return_snapshot"),
            )

    @property
    def active(self) -> bool:
        return self.released_at is None


@dataclass(frozen=True, kw_only=True)
class EngineRun:
    """Adapter facts of one engine run (design sections 3.1, 3.6, 7.5). ``process_created_100ns`` is the raw
    Windows FILETIME tick count (ruling R-43): it is never converted to a datetime."""

    run_id: str
    engine_id: str
    holder_kind: HolderKind
    holder_id: str
    run_tag: str
    phase: EnginePhase = EnginePhase.LAUNCHING
    prompt_id: str | None = None
    pid: int | None = None
    process_created_100ns: int | None = None
    engine_version: str | None = None
    env_names: tuple[str, ...] = ()
    created_at: datetime
    phase_at: datetime

    def __post_init__(self) -> None:
        check_id(self.run_id, "engine_run.run_id")
        check_text(self.engine_id, "engine_run.engine_id")
        check_id(self.holder_id, "engine_run.holder_id")
        check_text(self.run_tag, "engine_run.run_tag")
        if self.prompt_id is not None:
            check_text(self.prompt_id, "engine_run.prompt_id")
        if self.engine_version is not None:
            check_text(self.engine_version, "engine_run.engine_version")
        for name in ("pid", "process_created_100ns"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                fail("engine_run.int", f"engine_run.{name}", "must be an integer >= 0")
        if (self.pid is None) != (self.process_created_100ns is None):
            fail("engine_run.process", "engine_run", "pid and creation time go together")
        if self.phase is EnginePhase.LAUNCHING and self.pid is not None:
            fail("engine_run.launching", "engine_run.pid", "a launching run has no process yet")
        _set(
            self, "env_names", tuple(check_text(n, "engine_run.env_names") for n in self.env_names)
        )
        _aware(self.created_at, "engine_run.created_at")
        _aware(self.phase_at, "engine_run.phase_at")


@dataclass(frozen=True, kw_only=True)
class EngineVersionObservation:
    """An append-only observation; ``version`` None means the version could not be read (design 3.6)."""

    engine_id: str
    version: str | None
    observed_at: datetime
    source: VersionSource
    boot_id: str | None = None
    observation_seq: int | None = None

    def __post_init__(self) -> None:
        check_text(self.engine_id, "engine_version.engine_id")
        if self.version is not None:
            check_text(self.version, "engine_version.version")
        check_optional_id(self.boot_id, "engine_version.boot_id")
        _aware(self.observed_at, "engine_version.observed_at")


@dataclass(frozen=True, kw_only=True)
class StopRequest:
    request_id: str
    target_kind: StopTargetKind
    target_id: str
    kind: StopKind
    requested_by: str
    requested_at: datetime
    handled_at: datetime | None = None
    handled_boot_id: str | None = None

    def __post_init__(self) -> None:
        check_id(self.request_id, "stop_request.request_id")
        check_id(self.target_id, "stop_request.target_id")
        check_text(self.requested_by, "stop_request.requested_by")
        check_optional_id(self.handled_boot_id, "stop_request.handled_boot_id")
        _aware(self.requested_at, "stop_request.requested_at")
        _aware(self.handled_at, "stop_request.handled_at")


@dataclass(frozen=True, kw_only=True)
class CalibrationRun:
    run_id: str
    binding_id: str
    engine_id: str
    state: CalibrationState = CalibrationState.PLANNED
    plan: ParamMap = field(default_factory=dict)
    plan_token: str
    planned_at: datetime
    authorized_by: str | None = None
    authorized_at: datetime | None = None
    max_minutes: int | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    reason: str | None = None
    engine_version: str | None = None
    report_sha256: str | None = None

    def __post_init__(self) -> None:
        check_id(self.run_id, "calibration.run_id")
        check_text(self.binding_id, "calibration.binding_id")
        check_text(self.engine_id, "calibration.engine_id")
        check_text(self.plan_token, "calibration.plan_token")
        _set(self, "plan", freeze_params(self.plan, "calibration.plan"))
        for name in ("authorized_by", "reason", "engine_version", "report_sha256"):
            value = getattr(self, name)
            if value is not None:
                check_text(value, f"calibration.{name}")
        if self.max_minutes is not None and (
            isinstance(self.max_minutes, bool)
            or not isinstance(self.max_minutes, int)
            or self.max_minutes < 1
        ):
            fail("calibration.max_minutes", "calibration.max_minutes", "must be an integer >= 1")
        for name in ("planned_at", "authorized_at", "started_at", "ended_at"):
            _aware(getattr(self, name), f"calibration.{name}")


@dataclass(frozen=True, kw_only=True)
class CalibrationSample:
    run_id: str
    seq: int
    at: datetime
    phase: SamplePhase
    vram_free_bytes: int | None = None
    ram_available_bytes: int | None = None
    commit_available_bytes: int | None = None
    process_tree_rss_bytes: int | None = None
    extra: ParamMap = field(default_factory=dict)

    def __post_init__(self) -> None:
        check_id(self.run_id, "sample.run_id")
        if isinstance(self.seq, bool) or not isinstance(self.seq, int) or self.seq < 1:
            fail("sample.seq", "sample.seq", "must be an integer >= 1")
        _aware(self.at, "sample.at")
        for name in (
            "vram_free_bytes",
            "ram_available_bytes",
            "commit_available_bytes",
            "process_tree_rss_bytes",
        ):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                fail("sample.int", f"sample.{name}", "must be an integer >= 0")
        _set(self, "extra", freeze_params(self.extra, "sample.extra"))


@dataclass(frozen=True, kw_only=True)
class ModelDigest:
    path: str
    size_bytes: int
    mtime_ns: int
    sha256: str
    computed_at: datetime

    def __post_init__(self) -> None:
        check_text(self.path, "model_digest.path")
        for name in ("size_bytes", "mtime_ns"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                fail("model_digest.int", f"model_digest.{name}", "must be an integer >= 0")
        _aware(self.computed_at, "model_digest.computed_at")
