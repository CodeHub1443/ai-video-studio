"""The GPU lease (design section 6): one holder at a time, enforced by the database.

Acquire runs inside the caller's write-ahead transaction Tx1, before any engine contact. The repositories append
the ``gpu_lease.*`` events themselves; nothing is appended here. ``acquire_*`` also moves the in-memory GPU state
and engages the sleep guard, so if Tx1 rolls back afterwards the caller must call ``abort_acquire``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.exc import IntegrityError

from studio.config.hardware import AdmissionThresholds
from studio.domain.canonical import ParamMap
from studio.persistence import repos
from studio.persistence.db import Tx
from studio.persistence.records import GpuLease
from studio.persistence.vocab import HolderKind, ReleaseReason
from studio.registry.schema import EngineKind
from studio.resources.admission import AdmissionDecision, Verdict, WindowSummary
from studio.resources.gpu import ADMISSIBLE, GpuState, GpuStateMachine
from studio.resources.sleep import SleepGuard


class LeaseNotAllowed(RuntimeError):
    """The request breaks a lease rule; nothing was written."""


class ReleasedExpired(LeaseNotAllowed):
    """The release verdict does not cover this window and this moment: hand off and measure again."""


class LeaseConflict(RuntimeError):
    """The database refused a second active lease on the GPU."""


class LeaseAction(StrEnum):
    ACQUIRED = "acquired"
    RELEASED = "released"


@dataclass(frozen=True, kw_only=True)
class LeaseFacts:
    action: LeaseAction
    lease_id: str
    gpu_index: int
    holder_kind: HolderKind
    holder_id: str
    at: datetime
    pre_snapshot: ParamMap
    reason: ReleaseReason | None = None
    return_snapshot: ParamMap | None = None
    gpu_before: GpuState | None = None
    gpu_after: GpuState | None = None
    sleep_guard_ok: bool | None = None


@dataclass(frozen=True)
class _Pending:
    previous: GpuState
    released_since: datetime | None
    released_until: datetime | None
    at: datetime


# The GPU state each release reason needs and leads to. ``stale_boot`` is not here: see ``close_stale_leases``.
_STATE_AFTER: Mapping[ReleaseReason, tuple[GpuState, GpuState]] = {
    ReleaseReason.RETURNED: (GpuState.GPU_RETURNING, GpuState.GPU_IDLE),
    ReleaseReason.RETURN_UNVERIFIED: (GpuState.GPU_RETURNING, GpuState.GPU_UNKNOWN),
    ReleaseReason.RETURN_FAULT: (GpuState.GPU_RETURNING, GpuState.GPU_FAULT),
    ReleaseReason.LAUNCH_FAILED: (GpuState.GPU_LEASED, GpuState.GPU_IDLE),
}


class LeaseManager:
    def __init__(self, guard: SleepGuard, gpu_index: int = 0) -> None:
        self._guard = guard
        self.gpu_index = gpu_index
        self._pending: _Pending | None = None

    # ---- acquire --------------------------------------------------------------------------------

    def acquire_for_attempt(
        self, tx: Tx, *, gpu: GpuStateMachine, decision: AdmissionDecision, attempt_id: str
    ) -> LeaseFacts:
        self._pending = None
        if decision.verdict is not Verdict.ADMIT:
            raise LeaseNotAllowed(f"admission said {decision.verdict.value}: {decision.reasons}")
        if not decision.need.lease_required:
            raise LeaseNotAllowed("this job holds no GPU lease")
        assert decision.window is not None
        return self._acquire(tx, gpu, HolderKind.ATTEMPT, attempt_id, decision.window)

    def acquire_for_calibration(
        self,
        tx: Tx,
        *,
        gpu: GpuStateMachine,
        engine_kind: EngineKind,
        run_id: str,
        baseline: WindowSummary,
        thresholds: AdmissionThresholds,
    ) -> LeaseFacts:
        """A calibration run has unknown requirements by definition (ADR-0009), so it needs no ADMIT, only a
        complete and stable baseline. The calibration class adds its own conditions."""
        self._pending = None
        if engine_kind is EngineKind.TOOL:
            raise LeaseNotAllowed("a tool never holds a GPU lease")
        if not baseline.complete(thresholds) or not baseline.stable(thresholds):
            raise LeaseNotAllowed("calibration needs a complete, stable baseline window")
        return self._acquire(tx, gpu, HolderKind.CALIBRATION, run_id, baseline)

    def _acquire(
        self,
        tx: Tx,
        gpu: GpuStateMachine,
        holder_kind: HolderKind,
        holder_id: str,
        window: WindowSummary,
    ) -> LeaseFacts:
        if window.gpu_index != self.gpu_index:
            raise LeaseNotAllowed("the window was measured on another GPU")
        if gpu.state not in ADMISSIBLE:
            raise LeaseNotAllowed(f"no lease from {gpu.state.value}")
        if gpu.state is GpuState.GPU_RELEASED:
            since, until = gpu.released_since, gpu.released_until
            assert since is not None and until is not None
            if window.first_at is None or window.last_at is None or window.first_at < since:
                raise ReleasedExpired("the window was not measured after the release")
            if window.last_at > until or tx.now > until:
                raise ReleasedExpired("the release verdict has expired")
        lease = GpuLease(
            lease_id=tx.ids.new_id(),
            gpu_index=self.gpu_index,
            holder_kind=holder_kind,
            holder_id=holder_id,
            acquired_at=tx.now,
            pre_snapshot=window.to_snapshot(),
        )
        try:
            repos.insert_lease(tx, lease)
        except IntegrityError as error:
            if "gpu_leases.gpu_index" not in str(error.orig):
                raise
            raise LeaseConflict(f"GPU {self.gpu_index} already has an active lease") from error
        pending = _Pending(gpu.state, gpu.released_since, gpu.released_until, tx.now)
        gpu.transition(GpuState.GPU_LEASED, reason=f"lease:{lease.lease_id}", at=tx.now)
        self._pending = pending
        return LeaseFacts(
            action=LeaseAction.ACQUIRED,
            lease_id=lease.lease_id,
            gpu_index=lease.gpu_index,
            holder_kind=holder_kind,
            holder_id=holder_id,
            at=tx.now,
            pre_snapshot=lease.pre_snapshot,
            gpu_before=pending.previous,
            gpu_after=gpu.state,
            sleep_guard_ok=self._guard.engage(),
        )

    def abort_acquire(self, gpu: GpuStateMachine) -> bool:
        """Call when Tx1 rolled back: restores the GPU state from before the acquire and releases the sleep
        guard. Does nothing (False) when the last acquire call did not succeed. Never call it after Tx1
        committed: the lease then exists and must be released."""
        pending, self._pending = self._pending, None
        if pending is None:
            return False
        gpu.revert_lease(
            pending.previous,
            released_since=pending.released_since,
            released_until=pending.released_until,
            at=pending.at,
        )
        self._guard.disengage()
        return True

    # ---- release --------------------------------------------------------------------------------

    def release(
        self,
        tx: Tx,
        *,
        gpu: GpuStateMachine,
        lease_id: str,
        reason: ReleaseReason,
        return_snapshot: Mapping[str, Any] | None = None,
    ) -> LeaseFacts:
        """``launch_failed`` is only for an engine that never ran (design section 7.5). A ComfyUI prompt that was
        accepted is released through the SERVICE return condition instead."""
        if reason not in _STATE_AFTER:
            raise LeaseNotAllowed(f"{reason.value} is only used by close_stale_leases")
        source, target = _STATE_AFTER[reason]
        if gpu.state is not source:
            raise LeaseNotAllowed(f"{reason.value} needs {source.value}, not {gpu.state.value}")
        lease = repos.get_lease(tx, lease_id)
        if lease is None or lease.gpu_index != self.gpu_index:
            raise LeaseNotAllowed(f"no lease {lease_id!r} on GPU {self.gpu_index}")
        repos.release_lease(tx, lease_id, reason.value, return_snapshot)
        self._pending = None
        gpu.transition(target, reason=reason.value, at=tx.now)
        return LeaseFacts(
            action=LeaseAction.RELEASED,
            lease_id=lease_id,
            gpu_index=lease.gpu_index,
            holder_kind=lease.holder_kind,
            holder_id=lease.holder_id,
            at=tx.now,
            pre_snapshot=lease.pre_snapshot,
            reason=reason,
            return_snapshot=return_snapshot,
            gpu_before=source,
            gpu_after=target,
            sleep_guard_ok=self._guard.disengage(),
        )


def close_stale_leases(tx: Tx) -> tuple[LeaseFacts, ...]:
    """Startup only: for the single-instance lock holder, after orphan reconciliation and before this boot takes
    any lease. A lease carries no boot id, so every active lease is one of an earlier boot."""
    closed: list[LeaseFacts] = []
    for lease in repos.list_active_leases(tx):
        repos.release_lease(tx, lease.lease_id, ReleaseReason.STALE_BOOT.value)
        closed.append(
            LeaseFacts(
                action=LeaseAction.RELEASED,
                lease_id=lease.lease_id,
                gpu_index=lease.gpu_index,
                holder_kind=lease.holder_kind,
                holder_id=lease.holder_id,
                at=tx.now,
                pre_snapshot=lease.pre_snapshot,
                reason=ReleaseReason.STALE_BOOT,
            )
        )
    return tuple(closed)
