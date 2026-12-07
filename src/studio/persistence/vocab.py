"""Persistence-local vocabulary (design sections 2.2, 2.4, 5.2, 6, 7.4). Standard library only.

These enums are stored as ``.value`` TEXT with a CHECK generated from the enum (design section 2.2). Domain
enums stay in ``studio.domain``; only the values that no domain entity owns are defined here.
"""

from __future__ import annotations

from enum import StrEnum


class HolderKind(StrEnum):
    """Who holds a GPU lease or owns an engine run (``gpu_leases``, ``engine_runs``)."""

    ATTEMPT = "attempt"
    CALIBRATION = "calibration"


class EnginePhase(StrEnum):
    LAUNCHING = "launching"
    SPAWNED = "spawned"
    ENDED = "ended"
    LAUNCH_FAILED = "launch_failed"


# The phase edges of design section 7.5: Tx1 writes ``launching``; Tx2 moves it to ``spawned``; a launch failure
# moves it to ``launch_failed``; an engine that ran ends in ``ended``.
ENGINE_PHASE_EDGES: dict[EnginePhase, frozenset[EnginePhase]] = {
    EnginePhase.LAUNCHING: frozenset({EnginePhase.SPAWNED, EnginePhase.LAUNCH_FAILED}),
    EnginePhase.SPAWNED: frozenset({EnginePhase.ENDED}),
    EnginePhase.ENDED: frozenset(),
    EnginePhase.LAUNCH_FAILED: frozenset(),
}


class VersionSource(StrEnum):
    DOCTOR = "doctor"
    SUPERVISOR = "supervisor"


class CalibrationState(StrEnum):
    """States of a ``CalibrationRun`` (design section 5.2). The edge table is ``CALIBRATION_EDGES``."""

    PLANNED = "planned"
    AUTHORIZED = "authorized"
    RUNNING = "running"
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"
    EXPIRED = "expired"


# Every edge of the calibration state table (design section 5.2). EXPIRED, FAILED, ABORTED and COMPLETED are
# terminal. ``update_calibration_run`` refuses any edge that is not listed here.
CALIBRATION_EDGES: dict[CalibrationState, frozenset[CalibrationState]] = {
    CalibrationState.PLANNED: frozenset({CalibrationState.AUTHORIZED, CalibrationState.EXPIRED}),
    CalibrationState.AUTHORIZED: frozenset(
        {CalibrationState.RUNNING, CalibrationState.EXPIRED, CalibrationState.FAILED}
    ),
    CalibrationState.RUNNING: frozenset(
        {CalibrationState.COMPLETED, CalibrationState.ABORTED, CalibrationState.FAILED}
    ),
    CalibrationState.COMPLETED: frozenset(),
    CalibrationState.ABORTED: frozenset(),
    CalibrationState.FAILED: frozenset(),
    CalibrationState.EXPIRED: frozenset(),
}


class StopTargetKind(StrEnum):
    JOB = "job"
    CALIBRATION = "calibration"


class StopKind(StrEnum):
    STOP = "stop"
    CANCEL = "cancel"


class AttemptOutputKind(StrEnum):
    OUTPUT = "output"
    ARTIFACT = "artifact"


class SamplePhase(StrEnum):
    BASELINE = "baseline"
    RUN = "run"
    RETURN = "return"


class EventSubject(StrEnum):
    PROJECT = "project"
    SHOT = "shot"
    TAKE = "take"
    JOB = "job"
    ATTEMPT = "attempt"
    APPROVAL = "approval"
    SLOT_BINDING = "slot_binding"
    ASSET_VERSION = "asset_version"
    CALIBRATION_RUN = "calibration_run"
    BREAKER = "breaker"
    GPU_LEASE = "gpu_lease"  # design section 6
    GPU = "gpu"  # design section 6; the subject id is the GPU index
    ENGINE_RUN = "engine_run"  # design section 7.5


class EventKind(StrEnum):
    """``<subject>.transition`` for every state move (creation is a move from nothing), the three breaker
    kinds that ``BreakerEventKind`` names (design section 2.4), and the facts below that are not state moves
    of a stored entity.

    * ``gpu_lease.acquired`` / ``gpu_lease.released`` (design section 6): a lease taken, and a lease closed
      with a ``ReleaseReason`` in the payload.
    * ``gpu.fault_cleared`` (design section 6): the operator cleared a GPU fault (FAULT -> UNKNOWN); the
      payload names who.
    * ``engine_run.transition`` (design section 7.5): launching, spawned, ended, launch_failed.
    * ``ingest.quarantined`` (design section 8 step 5): subject ``attempt``.
    """

    PROJECT_TRANSITION = "project.transition"
    SHOT_TRANSITION = "shot.transition"
    TAKE_TRANSITION = "take.transition"
    JOB_TRANSITION = "job.transition"
    ATTEMPT_TRANSITION = "attempt.transition"
    APPROVAL_TRANSITION = "approval.transition"
    SLOT_BINDING_TRANSITION = "slot_binding.transition"
    ASSET_VERSION_TRANSITION = "asset_version.transition"
    CALIBRATION_RUN_TRANSITION = "calibration_run.transition"
    BREAKER_TRIPPED = "breaker.tripped"
    BREAKER_RESET = "breaker.reset"
    BREAKER_QUARANTINE_LIFTED = "breaker.quarantine_lifted"
    GPU_LEASE_ACQUIRED = "gpu_lease.acquired"
    GPU_LEASE_RELEASED = "gpu_lease.released"
    GPU_FAULT_CLEARED = "gpu.fault_cleared"
    ENGINE_RUN_TRANSITION = "engine_run.transition"
    INGEST_QUARANTINED = "ingest.quarantined"


class ReleaseReason(StrEnum):
    """Why a GPU lease was closed (design sections 6 and 7.5). This is the one list (ruling R-64): other
    packages import it and define none of their own.

    * ``returned``: the return conditions of the engine kind held.
    * ``return_unverified``: the SERVICE return condition did not hold.
    * ``return_fault``: the PROCESS return condition did not hold (GPU fault).
    * ``launch_failed``: the engine launch failed.
    * ``stale_boot``: a lease of an earlier boot, closed at supervisor startup.
    """

    RETURNED = "returned"
    RETURN_UNVERIFIED = "return_unverified"
    RETURN_FAULT = "return_fault"
    LAUNCH_FAILED = "launch_failed"
    STALE_BOOT = "stale_boot"


class StartupReason(StrEnum):
    """The reason recorded for calibration runs marked at startup (design sections 2.5 and 5.2)."""

    STUDIO_RESTART = "studio_restart"
