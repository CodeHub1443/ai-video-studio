"""Engine adapter contract (ADR-0001, design m0.4 section 3.1).

Standard library plus ``studio.domain`` only: no pydantic, registry or engine imports.

- Adapters declare **no engine kind**. The kind comes from the registry (``EngineSpec.kind``).
- Adapters **classify** failures (``ErrorClass``). They never decide ``AttemptEndCause`` or recovery; only the
  supervisor knows who asked for a stop.
- ``RunPhase`` is the adapter's view of a run. It is **not** the ``engine_runs`` phase
  (launching / spawned / ended / launch_failed), which is the supervisor's view and is written by it.
- Adapters refuse any engine contact when live engines are not allowed (``require_live_engines``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from studio.domain.assets import MediaMetadata
from studio.domain.canonical import ParamMap, freeze_params
from studio.domain.errors import fail
from studio.domain.ids import check_text
from studio.domain.recovery import ErrorClass
from studio.domain.vocab import MediaType

__all__ = [
    "BindingLike",
    "Capabilities",
    "CancelOutcome",
    "Collected",
    "CollectedOutput",
    "EngineAdapter",
    "EngineRequest",
    "EphemeralProcess",
    "LiveEnginesDisabled",
    "LiveGate",
    "MediaTool",
    "Observation",
    "PrepareContext",
    "Prepared",
    "Requirements",
    "ResidentService",
    "RunHandle",
    "RunPhase",
    "require_live_engines",
]


def _set(obj: object, name: str, value: Any) -> None:
    object.__setattr__(obj, name, value)


def _check_abs(value: object, path: str) -> Path:
    if not isinstance(value, Path):
        fail("path.type", path, "expected a pathlib.Path")
    if not value.is_absolute():
        fail("path.relative", path, "must be an absolute path")
    return value


def _check_positive(value: object, path: str) -> None:
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not (math.isfinite(value) and value > 0)
    ):
        fail("number.range", path, "must be a finite number > 0, or None for unknown")


class RunPhase(StrEnum):
    """Adapter view of one run (not the ``engine_runs`` phase)."""

    LAUNCHING = "launching"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"

    @property
    def is_terminal(self) -> bool:
        return self in (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.INTERRUPTED)


class CancelOutcome(StrEnum):
    REQUESTED = "requested"  # the engine accepted the cancel request
    ALREADY_FINISHED = "already_finished"
    NOT_FOUND = "not_found"
    FAILED = "failed"  # the request could not be delivered


@dataclass(frozen=True, kw_only=True)
class Capabilities:
    """Operations an adapter declares. Later intersected with live probes by the supervisor."""

    engine_id: str
    operations: frozenset[str]

    def __post_init__(self) -> None:
        check_text(self.engine_id, "capabilities.engine_id")
        ops = frozenset(self.operations)
        if not ops:
            fail(
                "capabilities.empty",
                "capabilities.operations",
                "must declare at least one operation",
            )
        for op in ops:
            check_text(op, "capabilities.operations")
        _set(self, "operations", ops)


@dataclass(frozen=True, kw_only=True)
class Requirements:
    """Resource needs for one operation. ``None`` means unknown; an adapter never guesses."""

    gpu_exclusive: bool
    vram_gb: float | None = None
    ram_gb: float | None = None
    commit_gb: float | None = None
    est_minutes: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.gpu_exclusive, bool):
            fail("requirements.type", "requirements.gpu_exclusive", "expected a bool")
        for name in ("vram_gb", "ram_gb", "commit_gb", "est_minutes"):
            _check_positive(getattr(self, name), f"requirements.{name}")


@dataclass(frozen=True, kw_only=True)
class EngineRequest:
    """What the adapter will send to the engine; built by ``prepare`` without engine contact."""

    engine_id: str
    binding_id: str
    operation: str
    run_tag: str
    payload: ParamMap = field(default_factory=dict)
    handoff_paths: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        for name in ("engine_id", "binding_id", "operation", "run_tag"):
            check_text(getattr(self, name), f"request.{name}")
        _set(self, "payload", freeze_params(self.payload, "request.payload"))
        paths = tuple(self.handoff_paths)
        for p in paths:
            _check_abs(p, "request.handoff_paths")
        _set(self, "handoff_paths", paths)


@dataclass(frozen=True, kw_only=True)
class PrepareContext:
    engine_id: str
    binding_id: str
    operation: str
    run_tag: str
    params: ParamMap = field(default_factory=dict)
    handoff_dir: Path

    def __post_init__(self) -> None:
        for name in ("engine_id", "binding_id", "operation", "run_tag"):
            check_text(getattr(self, name), f"prepare.{name}")
        _set(self, "params", freeze_params(self.params, "prepare.params"))
        _check_abs(self.handoff_dir, "prepare.handoff_dir")


@dataclass(frozen=True, kw_only=True)
class Prepared:
    request: EngineRequest

    def __post_init__(self) -> None:
        if not isinstance(self.request, EngineRequest):
            fail("prepared.type", "prepared.request", "expected an EngineRequest")


@dataclass(frozen=True, kw_only=True)
class RunHandle:
    """Identifies a started run. ``process_created_100ns`` is the raw Windows FILETIME tick count, matching the
    persistence column. ``pid`` and the ticks come as a pair."""

    engine_id: str
    run_tag: str
    pid: int | None = None
    process_created_100ns: int | None = None
    prompt_id: str | None = None

    def __post_init__(self) -> None:
        check_text(self.engine_id, "handle.engine_id")
        check_text(self.run_tag, "handle.run_tag")
        if (self.pid is None) != (self.process_created_100ns is None):
            fail(
                "handle.pid_pair", "handle.pid", "pid and process_created_100ns are given together"
            )
        if self.pid is not None:
            if isinstance(self.pid, bool) or not isinstance(self.pid, int) or self.pid < 1:
                fail("handle.pid", "handle.pid", "must be an integer >= 1")
            ticks = self.process_created_100ns
            if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks < 0:
                fail("handle.ticks", "handle.process_created_100ns", "must be an integer >= 0")
        if self.prompt_id is not None:
            check_text(self.prompt_id, "handle.prompt_id")


@dataclass(frozen=True, kw_only=True)
class Observation:
    """Non-blocking snapshot. ``error_class`` is the adapter's classification, never a recovery decision."""

    phase: RunPhase
    progress: float | None = None
    raw_error: str | None = None
    error_class: ErrorClass | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.phase, RunPhase):
            fail("observation.phase", "observation.phase", "expected a RunPhase")
        if self.progress is not None and (
            isinstance(self.progress, bool)
            or not isinstance(self.progress, (int, float))
            or not (math.isfinite(self.progress) and 0.0 <= self.progress <= 1.0)
        ):
            fail("observation.progress", "observation.progress", "must be within 0..1")
        if self.raw_error is not None:
            check_text(self.raw_error, "observation.raw_error")
            if not self.phase.is_terminal:
                fail(
                    "observation.error_phase",
                    "observation.raw_error",
                    "only a terminal phase has an error",
                )
        if self.error_class is not None:
            if not isinstance(self.error_class, ErrorClass):
                fail("observation.error_class", "observation.error_class", "expected an ErrorClass")
            if self.phase not in (RunPhase.FAILED, RunPhase.INTERRUPTED):
                fail(
                    "observation.error_phase",
                    "observation.error_class",
                    "only FAILED or INTERRUPTED carries an error class",
                )


@dataclass(frozen=True, kw_only=True)
class CollectedOutput:
    """One engine-side output file (absolute path) with sidecar facts."""

    path: Path
    role: str
    facts: ParamMap = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_abs(self.path, "output.path")
        check_text(self.role, "output.role")
        _set(self, "facts", freeze_params(self.facts, "output.facts"))


@dataclass(frozen=True, kw_only=True)
class Collected:
    outputs: tuple[CollectedOutput, ...]
    facts: ParamMap = field(default_factory=dict)

    def __post_init__(self) -> None:
        outs = tuple(self.outputs)
        seen: set[str] = set()
        for o in outs:
            if not isinstance(o, CollectedOutput):
                fail("collected.type", "collected.outputs", "expected CollectedOutput items")
            key = str(o.path).casefold()
            if key in seen:
                fail("collected.duplicate", "collected.outputs", f"duplicate output path {o.path}")
            seen.add(key)
        _set(self, "outputs", outs)
        _set(self, "facts", freeze_params(self.facts, "collected.facts"))


class BindingLike(Protocol):
    """The part of a registry binding an adapter reads; ``base`` does not import the registry."""

    @property
    def id(self) -> str: ...

    @property
    def resources(self) -> Any: ...


@runtime_checkable
class EngineAdapter(Protocol):
    engine_id: str

    def capabilities(self) -> Capabilities: ...

    def requirements(
        self, binding: BindingLike, operation: str, params: ParamMap
    ) -> Requirements: ...

    def prepare(self, ctx: PrepareContext) -> Prepared: ...

    def submit(self, prepared: Prepared) -> RunHandle: ...

    def observe(self, handle: RunHandle) -> Observation: ...

    def cancel(self, handle: RunHandle) -> CancelOutcome: ...

    def collect(self, handle: RunHandle) -> Collected: ...


@runtime_checkable
class ResidentService(Protocol):
    """Externally managed service (ComfyUI)."""

    def reachable(self) -> bool: ...

    def request_release(self) -> bool: ...


@runtime_checkable
class EphemeralProcess(Protocol):
    """Per-run process (LTX)."""

    def kill_tree(self, handle: RunHandle) -> bool: ...


@runtime_checkable
class MediaTool(Protocol):
    """Media tool (ffprobe); no GPU, no lease."""

    def probe(self, path: Path, media_type: MediaType) -> MediaMetadata: ...


class LiveGate(Protocol):
    """Satisfied structurally by ``StudioSettings``."""

    @property
    def allows_live_engines(self) -> bool: ...


class LiveEnginesDisabled(RuntimeError):
    """Raised before any engine contact when live engines are not allowed (``env=test``)."""


def require_live_engines(gate: LiveGate, engine_id: str) -> None:
    if not gate.allows_live_engines:
        raise LiveEnginesDisabled(
            f"engine contact refused for {engine_id!r}: live engines are disabled"
        )
