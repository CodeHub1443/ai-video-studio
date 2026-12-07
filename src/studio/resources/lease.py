"""The GPU lease (design section 6): one holder at a time, enforced by the database.

**Two-phase contract (ruling R-70).** ``acquire_for_attempt``, ``acquire_for_calibration`` and ``release`` only
write inside the caller's transaction and return a pending token. The in-memory GPU state and the sleep guard change
only in ``confirm_acquire(token)`` and ``confirm_release(token)``, which the caller runs after that transaction has
committed, and only then. So:

* a transaction that rolls back leaves memory untouched; drop the token. A failed release is retried with the same
  lease.
* an acquire is confirmed before any engine contact. Until then memory does not show the lease, but the database
  does and refuses a second one.
* only the latest token can be confirmed, and only once.

The order of the writes inside the transaction is free. The repositories append the ``gpu_lease.*`` events
themselves; nothing is appended here.

A PROCESS lease also needs the ``HandOffResult`` of the same admission round: ``released`` or ``not_reachable``,
obtained before the window was measured and not yet expired.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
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
from studio.resources.admission import (
    MAX_WINDOW_AGE_INTERVALS,
    AdmissionDecision,
    Verdict,
    WindowSummary,
)
from studio.resources.gpu import ADMISSIBLE, GpuState, GpuStateMachine
from studio.resources.handoff import HandOffOutcome, HandOffResult
from studio.resources.sleep import SleepGuard


class LeaseNotAllowed(RuntimeError):
    """The request breaks a lease rule; nothing was written."""


class ReleasedExpired(LeaseNotAllowed):
    """No hand-off covers this window and this moment: hand off and measure again."""


class StaleWindow(LeaseNotAllowed):
    """The window is too old to take a lease on: measure again."""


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
    sleep_guard_ok: bool | None = None  # known only once confirmed


@dataclass(frozen=True, kw_only=True, eq=False)
class PendingAcquire:
    """A lease written but not yet confirmed. ``facts.gpu_after`` is the state ``confirm_acquire`` will set."""

    facts: LeaseFacts
    gpu: GpuStateMachine
    engine_kind: EngineKind

    @property
    def lease_id(self) -> str:
        return self.facts.lease_id


@dataclass(frozen=True, kw_only=True, eq=False)
class PendingRelease:
    """A release written but not yet confirmed. ``facts.gpu_after`` is the state ``confirm_release`` will set."""

    facts: LeaseFacts
    gpu: GpuStateMachine

    @property
    def lease_id(self) -> str:
        return self.facts.lease_id


# The GPU state each release reason needs and leads to. ``stale_boot`` is not here: see ``close_stale_leases``.
_STATE_AFTER: Mapping[ReleaseReason, tuple[GpuState, GpuState]] = {
    ReleaseReason.RETURNED: (GpuState.GPU_RETURNING, GpuState.GPU_IDLE),
    ReleaseReason.RETURN_UNVERIFIED: (GpuState.GPU_RETURNING, GpuState.GPU_UNKNOWN),
    ReleaseReason.RETURN_FAULT: (GpuState.GPU_RETURNING, GpuState.GPU_FAULT),
    ReleaseReason.LAUNCH_FAILED: (GpuState.GPU_LEASED, GpuState.GPU_IDLE),
}

# A resident service is never faulted (R-59), and a prompt it may have accepted is released only after its return
# condition (design section 7.5).
_NOT_FOR_SERVICE = frozenset({ReleaseReason.RETURN_FAULT, ReleaseReason.LAUNCH_FAILED})


def _require_hand_off(
    gpu: GpuStateMachine, hand_off: HandOffResult | None, window: WindowSummary, now: datetime
) -> None:
    if hand_off is None or hand_off.outcome not in (
        HandOffOutcome.RELEASED,
        HandOffOutcome.NOT_REACHABLE,
    ):
        raise ReleasedExpired("a process lease needs a released or not_reachable hand-off")
    if hand_off.at is None or hand_off.valid_until is None or now >= hand_off.valid_until:
        raise ReleasedExpired("the hand-off has expired")
    if window.first_at is None or window.first_at < hand_off.at:
        raise ReleasedExpired("the window was not measured after the hand-off")
    if hand_off.outcome is HandOffOutcome.RELEASED and (
        gpu.state is not GpuState.GPU_RELEASED or gpu.released_since != hand_off.at
    ):
        raise ReleasedExpired("the release of this hand-off no longer stands")


class LeaseManager:
    def __init__(self, guard: SleepGuard, gpu_index: int = 0) -> None:
        self._guard = guard
        self.gpu_index = gpu_index
        self._pending: PendingAcquire | PendingRelease | None = None
        self._held: tuple[str, EngineKind] | None = None  # the confirmed lease and its engine kind

    # ---- acquire --------------------------------------------------------------------------------

    def acquire_for_attempt(
        self,
        tx: Tx,
        *,
        gpu: GpuStateMachine,
        decision: AdmissionDecision,
        attempt_id: str,
        hand_off: HandOffResult | None = None,
    ) -> PendingAcquire:
        if decision.verdict is not Verdict.ADMIT:
            raise LeaseNotAllowed(f"admission said {decision.verdict.value}: {decision.reasons}")
        if not decision.need.lease_required:
            raise LeaseNotAllowed("this job holds no GPU lease")
        assert decision.window is not None
        return self._acquire(
            tx,
            gpu,
            HolderKind.ATTEMPT,
            attempt_id,
            decision.window,
            engine_kind=decision.need.engine_kind,
            interval_s=decision.numbers.window_interval_s,
            hand_off=hand_off,
        )

    def acquire_for_calibration(
        self,
        tx: Tx,
        *,
        gpu: GpuStateMachine,
        engine_kind: EngineKind,
        run_id: str,
        baseline: WindowSummary,
        thresholds: AdmissionThresholds,
        hand_off: HandOffResult | None = None,
    ) -> PendingAcquire:
        """A calibration run has unknown requirements by definition (ADR-0009), so it needs no ADMIT, only a
        complete, spaced and stable baseline. The calibration class adds its own conditions."""
        if engine_kind is EngineKind.TOOL:
            raise LeaseNotAllowed("a tool never holds a GPU lease")
        if not (
            baseline.complete(thresholds)
            and baseline.spaced(thresholds.window_interval_s)
            and baseline.stable(thresholds)
        ):
            raise LeaseNotAllowed("calibration needs a complete, spaced, stable baseline window")
        return self._acquire(
            tx,
            gpu,
            HolderKind.CALIBRATION,
            run_id,
            baseline,
            engine_kind=engine_kind,
            interval_s=thresholds.window_interval_s,
            hand_off=hand_off,
        )

    def _acquire(
        self,
        tx: Tx,
        gpu: GpuStateMachine,
        holder_kind: HolderKind,
        holder_id: str,
        window: WindowSummary,
        *,
        engine_kind: EngineKind,
        interval_s: float,
        hand_off: HandOffResult | None,
    ) -> PendingAcquire:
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
        if engine_kind is EngineKind.PROCESS:
            _require_hand_off(gpu, hand_off, window, tx.now)
        max_age = timedelta(seconds=MAX_WINDOW_AGE_INTERVALS * interval_s)
        if window.last_at is None or tx.now - window.last_at > max_age:
            raise StaleWindow("the window is too old for a lease")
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
        token = PendingAcquire(
            facts=LeaseFacts(
                action=LeaseAction.ACQUIRED,
                lease_id=lease.lease_id,
                gpu_index=lease.gpu_index,
                holder_kind=holder_kind,
                holder_id=holder_id,
                at=tx.now,
                pre_snapshot=lease.pre_snapshot,
                gpu_before=gpu.state,
                gpu_after=GpuState.GPU_LEASED,
            ),
            gpu=gpu,
            engine_kind=engine_kind,
        )
        self._pending = token
        return token

    def confirm_acquire(self, token: PendingAcquire) -> LeaseFacts:
        """Only after the acquiring transaction committed: GPU_LEASED and the sleep guard on."""
        self._require_pending(token)
        token.gpu.transition(
            GpuState.GPU_LEASED, reason=f"lease:{token.lease_id}", at=token.facts.at
        )
        self._pending = None
        self._held = (token.lease_id, token.engine_kind)
        return replace(token.facts, sleep_guard_ok=self._guard.engage())

    # ---- release --------------------------------------------------------------------------------

    def release(
        self,
        tx: Tx,
        *,
        gpu: GpuStateMachine,
        lease_id: str,
        reason: ReleaseReason,
        return_snapshot: Mapping[str, Any] | None = None,
    ) -> PendingRelease:
        """``launch_failed`` is only for a process that never ran (design section 7.5). A service lease is always
        released through the SERVICE return condition."""
        if reason not in _STATE_AFTER:
            raise LeaseNotAllowed(f"{reason.value} is only used by close_stale_leases")
        source, target = _STATE_AFTER[reason]
        if gpu.state is not source:
            raise LeaseNotAllowed(f"{reason.value} needs {source.value}, not {gpu.state.value}")
        if self._held is None or self._held[0] != lease_id:
            raise LeaseNotAllowed(f"lease {lease_id!r} is not held by this manager")
        if self._held[1] is EngineKind.SERVICE and reason in _NOT_FOR_SERVICE:
            raise LeaseNotAllowed(f"a service lease is never released as {reason.value}")
        lease = repos.get_lease(tx, lease_id)
        if lease is None or lease.gpu_index != self.gpu_index:
            raise LeaseNotAllowed(f"no lease {lease_id!r} on GPU {self.gpu_index}")
        repos.release_lease(tx, lease_id, reason.value, return_snapshot)
        token = PendingRelease(
            facts=LeaseFacts(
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
            ),
            gpu=gpu,
        )
        self._pending = token
        return token

    def confirm_release(self, token: PendingRelease) -> LeaseFacts:
        """Only after the releasing transaction committed: the GPU moves on and the sleep guard goes off."""
        self._require_pending(token)
        facts = token.facts
        assert facts.gpu_after is not None and facts.reason is not None
        token.gpu.transition(facts.gpu_after, reason=facts.reason.value, at=facts.at)
        self._pending = None
        self._held = None
        return replace(facts, sleep_guard_ok=self._guard.disengage())

    def _require_pending(self, token: PendingAcquire | PendingRelease) -> None:
        if token is not self._pending:
            raise LeaseNotAllowed("this token is not pending: already confirmed or superseded")


def close_stale_leases(tx: Tx, *, gpu: GpuStateMachine) -> tuple[LeaseFacts, ...]:
    """Startup only: for the single-instance lock holder, after orphan reconciliation and before this boot takes
    any lease. A lease carries no boot id, so every active lease is one of an earlier boot. Refused unless the GPU
    is still ``GPU_UNKNOWN``, as it is at startup."""
    if gpu.state is not GpuState.GPU_UNKNOWN:
        raise LeaseNotAllowed(f"stale leases are closed only at startup, not in {gpu.state.value}")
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
