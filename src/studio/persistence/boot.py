"""Startup interruption marking, atomic per boot (design section 2.5, steps 3-6; T-3, R-12).

``mark_startup`` runs in ONE ``BEGIN IMMEDIATE`` transaction: it inserts the boot, applies
``startup_interruptions`` to attempts and jobs, marks calibration runs (RUNNING -> ABORTED and AUTHORIZED ->
EXPIRED, both with reason ``studio_restart``: an authorization never survives a restart), appends one event per
moved entity and sets ``marking_done``. A crash anywhere inside rolls everything back, so the next start marks
the same attempts exactly once. A rerun in the same boot (``remark``) finds nothing, because INTERRUPTED is
terminal. If ``startup_interruptions`` raises ``startup.clock`` (host boot or an attempt start lies after
``now``), the transaction rolls back and nothing is marked; nothing is clamped.

Step 7 (orphans, leases, versions, breaker, fsck) is not here. The caller holds the single-instance lock
(``studio.persistence.lock``); this module does not take it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from studio.domain.breaker import (
    AttemptInterruption,
    JobTransition,
    apply_attempt_interruption,
    apply_job_transition,
    startup_interruptions,
)
from studio.domain.errors import DomainValidationError, ValidationIssue
from studio.domain.ids import JobId
from studio.domain.states import AttemptState, JobState
from studio.persistence import repos
from studio.persistence.codec import encode_dt
from studio.persistence.db import Database, Tx
from studio.persistence.records import Boot
from studio.persistence.vocab import CalibrationState, StartupReason


class StartupClockError(RuntimeError):
    """``startup.clock``: the host boot time or an attempt's ``started_at`` is later than ``now``. Nothing was
    marked. Operator route (design section 2.4): wait until the clock has passed the recorded time."""

    def __init__(self, issues: tuple[ValidationIssue, ...], now: datetime) -> None:
        self.issues = issues
        self.now = now
        super().__init__(
            f"startup stopped with nothing marked (now = {encode_dt(now)}): "
            + "; ".join(str(i) for i in issues)
        )


@dataclass(frozen=True)
class BootResult:
    boot_id: str
    interrupted_attempt_ids: tuple[str, ...]
    job_moves: tuple[tuple[str, str, str], ...]  # (job_id, from, to)
    aborted_calibration_ids: tuple[str, ...]
    expired_calibration_ids: tuple[str, ...]

    @property
    def marked_nothing(self) -> bool:
        return not (
            self.interrupted_attempt_ids
            or self.job_moves
            or self.aborted_calibration_ids
            or self.expired_calibration_ids
        )


_LIVE_ATTEMPTS = (AttemptState.PENDING, AttemptState.RUNNING, AttemptState.INGESTING)
_LIVE_JOBS = (JobState.RUNNING, JobState.INGESTING, JobState.WAITING_RESOURCES)


def _mark(tx: Tx, boot_id: str, host_boot_at: datetime) -> BootResult:
    attempts = {a.attempt_id: a for a in repos.list_attempts(tx, states=_LIVE_ATTEMPTS)}
    jobs = {j.job_id: j for j in repos.list_jobs(tx, states=_LIVE_JOBS)}
    transitions = startup_interruptions(
        jobs.values(), attempts.values(), boot_id=boot_id, host_boot_at=host_boot_at, now=tx.now
    )
    interrupted: list[str] = []
    moves: list[tuple[str, str, str]] = []
    for change in transitions:
        if isinstance(change, AttemptInterruption):
            before = attempts[change.attempt_id]
            after = apply_attempt_interruption(before, change)
            repos.update_attempt(
                tx, before, after, extra={"cause": change.cause.value, "boot_id": boot_id}
            )
            interrupted.append(change.attempt_id)
        elif isinstance(change, JobTransition):
            before_job = jobs[JobId(change.job_id)]
            repos.update_job(tx, before_job, apply_job_transition(before_job, change))
            moves.append((change.job_id, change.source.value, change.target.value))
    aborted: list[str] = []
    expired: list[str] = []
    for run in repos.list_calibration_runs(
        tx, states=(CalibrationState.RUNNING, CalibrationState.AUTHORIZED)
    ):
        target = (
            CalibrationState.ABORTED
            if run.state is CalibrationState.RUNNING
            else CalibrationState.EXPIRED
        )
        repos.update_calibration_run(
            tx,
            run,
            replace(
                run,
                state=target,
                ended_at=tx.now,
                reason=StartupReason.STUDIO_RESTART.value,
            ),
            extra={"reason": StartupReason.STUDIO_RESTART.value, "boot_id": boot_id},
        )
        (aborted if target is CalibrationState.ABORTED else expired).append(run.run_id)
    repos.mark_boot_done(tx, boot_id)
    return BootResult(boot_id, tuple(interrupted), tuple(moves), tuple(aborted), tuple(expired))


def mark_startup(db: Database, *, host_boot_at: datetime) -> BootResult:
    """Steps 3-6 of design section 2.5 in one transaction. Raises ``StartupClockError`` (nothing marked)."""
    boot_id = db.ids.new_id()
    try:
        with db.write(boot_id=boot_id, actor="startup") as tx:
            repos.insert_boot(
                tx, Boot(boot_id=boot_id, started_at=tx.now, host_boot_at=host_boot_at)
            )
            return _mark(tx, boot_id, host_boot_at)
    except DomainValidationError as exc:
        if any(issue.code == "startup.clock" for issue in exc.issues):
            raise StartupClockError(exc.issues, db.clock.now()) from exc
        raise


def remark(db: Database, boot_id: str) -> BootResult:
    """Run the marking again inside an existing boot (R-12: it finds nothing, INTERRUPTED is terminal)."""
    with db.write(boot_id=boot_id, actor="startup") as tx:
        boot = repos.get_boot(tx, boot_id)
        if boot is None:
            raise KeyError(f"boot {boot_id} does not exist")
        return _mark(tx, boot_id, boot.host_boot_at)
