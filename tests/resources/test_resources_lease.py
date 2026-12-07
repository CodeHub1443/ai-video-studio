"""The lease against a real (temporary) database: one active lease, two-phase commit, sleep guard, startup."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from tests.fakes.clock import DEFAULT_START, FakeClock, FakeIds
from tests.resources.fakes import FakeSetter, Reading, unreachable, window

from studio.config.hardware import AdmissionThresholds
from studio.persistence import repos
from studio.persistence.db import Database, InjectedCrash
from studio.persistence.events import load_events
from studio.persistence.records import GpuLease
from studio.persistence.vocab import EventKind, HolderKind, ReleaseReason
from studio.registry.schema import EngineKind, GpuClass
from studio.resources.admission import AdmissionDecision, AdmissionNeed, Verdict, decide
from studio.resources.gpu import GpuState, GpuStateMachine
from studio.resources.handoff import HandOffOutcome, HandOffResult
from studio.resources.lease import (
    LeaseAction,
    LeaseConflict,
    LeaseManager,
    LeaseNotAllowed,
    ReleasedExpired,
    close_stale_leases,
)
from studio.resources.sleep import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, SleepGuard

ON, OFF = ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS
T = AdmissionThresholds()
HOLDERS = FakeIds("H")

NEED = AdmissionNeed(
    engine_kind=EngineKind.PROCESS,
    gpu=GpuClass.EXCLUSIVE,
    vram_gb=3.0,
    ram_gb=8.0,
    commit_gb=10.0,
)


def admitted(clock: FakeClock) -> AdmissionDecision:
    decision = decide(NEED, window(at=clock.peek()), T)
    assert decision.verdict is Verdict.ADMIT
    return decision


def idle() -> GpuStateMachine:
    gpu = GpuStateMachine()
    gpu.state = GpuState.GPU_IDLE
    return gpu


def released(clock: FakeClock) -> GpuStateMachine:
    gpu = GpuStateMachine()
    gpu.state = GpuState.GPU_RELEASING
    gpu.transition(
        GpuState.GPU_RELEASED,
        reason="t",
        at=clock.peek(),
        released_until=clock.peek() + timedelta(seconds=10),
    )
    return gpu


@pytest.fixture
def setter() -> FakeSetter:
    return FakeSetter()


@pytest.fixture
def manager(setter: FakeSetter) -> LeaseManager:
    return LeaseManager(SleepGuard(setter))


def hand_off_for(gpu: GpuStateMachine, clock: FakeClock) -> HandOffResult:
    """The hand-off that matches the machine: its standing release, otherwise an unreachable ComfyUI."""
    if gpu.state is GpuState.GPU_RELEASED:
        return HandOffResult(
            outcome=HandOffOutcome.RELEASED,
            at=gpu.released_since,
            released_at=gpu.released_since,
            valid_until=gpu.released_until,
        )
    return unreachable(clock.peek())


def stage(db: Database, manager: LeaseManager, gpu: GpuStateMachine, clock: FakeClock):
    with db.write() as tx:
        return manager.acquire_for_attempt(
            tx,
            gpu=gpu,
            decision=admitted(clock),
            attempt_id=HOLDERS.new_id(),
            hand_off=hand_off_for(gpu, clock),
        )


def acquire(db: Database, manager: LeaseManager, gpu: GpuStateMachine, clock: FakeClock):
    return manager.confirm_acquire(stage(db, manager, gpu, clock))


def lease_events(db: Database) -> list[EventKind]:
    kinds = (EventKind.GPU_LEASE_ACQUIRED, EventKind.GPU_LEASE_RELEASED)
    with db.read() as tx:
        return [e.kind for e in load_events(tx) if e.kind in kinds]


def active(db: Database) -> tuple[GpuLease, ...]:
    with db.read() as tx:
        return repos.list_active_leases(tx)


def test_acquire_writes_the_row_and_engages_the_guard(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    facts = acquire(db, manager, gpu, clock)
    (row,) = active(db)
    assert facts.action is LeaseAction.ACQUIRED
    assert (row.lease_id, row.holder_kind, row.holder_id) == (
        facts.lease_id,
        HolderKind.ATTEMPT,
        facts.holder_id,
    )
    assert row.pre_snapshot["vram_free_min_bytes"] == admitted(clock).numbers.vram_free_min
    assert (facts.gpu_before, facts.gpu_after) == (GpuState.GPU_IDLE, GpuState.GPU_LEASED)
    assert gpu.state is GpuState.GPU_LEASED
    assert facts.sleep_guard_ok and setter.flags == [ON]
    assert lease_events(db) == [EventKind.GPU_LEASE_ACQUIRED]


def test_the_database_refuses_a_second_active_lease(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    first = acquire(db, manager, idle(), clock)
    with pytest.raises(IntegrityError), db.write() as tx:
        repos.insert_lease(
            tx,
            GpuLease(
                lease_id=HOLDERS.new_id(),
                gpu_index=0,
                holder_kind=HolderKind.ATTEMPT,
                holder_id=HOLDERS.new_id(),
                acquired_at=tx.now,
            ),
        )
    # Even a manager whose in-memory state wrongly says idle is stopped by the database.
    other_setter = FakeSetter()
    other = LeaseManager(SleepGuard(other_setter))
    gpu = idle()
    with pytest.raises(LeaseConflict):
        acquire(db, other, gpu, clock)
    assert gpu.state is GpuState.GPU_IDLE
    assert other_setter.flags == [] and setter.flags == [ON]
    assert [lease.lease_id for lease in active(db)] == [first.lease_id]


def test_the_guard_is_set_and_cleared_once_per_lease(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    for _ in range(2):
        facts = acquire(db, manager, gpu, clock)
        gpu.transition(GpuState.GPU_RETURNING, reason="t", at=clock.peek())
        with db.write() as tx:
            token = manager.release(
                tx,
                gpu=gpu,
                lease_id=facts.lease_id,
                reason=ReleaseReason.RETURNED,
                return_snapshot={"vram_free_bytes": 1},
            )
        done = manager.confirm_release(token)
        assert done.sleep_guard_ok and done.action is LeaseAction.RELEASED
        assert done.holder_id == facts.holder_id
    assert setter.flags == [ON, OFF, ON, OFF]
    assert lease_events(db) == [EventKind.GPU_LEASE_ACQUIRED, EventKind.GPU_LEASE_RELEASED] * 2
    assert active(db) == ()


@pytest.mark.parametrize(
    ("reason", "source", "target"),
    [
        (ReleaseReason.RETURNED, GpuState.GPU_RETURNING, GpuState.GPU_IDLE),
        (ReleaseReason.RETURN_UNVERIFIED, GpuState.GPU_RETURNING, GpuState.GPU_UNKNOWN),
        (ReleaseReason.RETURN_FAULT, GpuState.GPU_RETURNING, GpuState.GPU_FAULT),
        (ReleaseReason.LAUNCH_FAILED, GpuState.GPU_LEASED, GpuState.GPU_IDLE),
    ],
)
def test_release_reasons(
    reason: ReleaseReason,
    source: GpuState,
    target: GpuState,
    db: Database,
    manager: LeaseManager,
    clock: FakeClock,
) -> None:
    gpu = idle()
    facts = acquire(db, manager, gpu, clock)
    gpu.state = source
    with db.write() as tx:
        token = manager.release(tx, gpu=gpu, lease_id=facts.lease_id, reason=reason)
    assert gpu.state is source
    manager.confirm_release(token)
    assert gpu.state is target
    with db.read() as tx:
        row = repos.get_lease(tx, facts.lease_id)
    assert row is not None and row.release_reason == reason.value


def test_a_release_in_the_wrong_state_writes_nothing(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    facts = acquire(db, manager, gpu, clock)
    for reason in (ReleaseReason.RETURNED, ReleaseReason.STALE_BOOT):
        with pytest.raises(LeaseNotAllowed), db.write() as tx:
            manager.release(tx, gpu=gpu, lease_id=facts.lease_id, reason=reason)
    with pytest.raises(LeaseNotAllowed), db.write() as tx:
        manager.release(tx, gpu=gpu, lease_id=HOLDERS.new_id(), reason=ReleaseReason.LAUNCH_FAILED)
    assert len(active(db)) == 1 and setter.flags == [ON]


@pytest.mark.parametrize(
    "state",
    sorted(set(GpuState) - {GpuState.GPU_IDLE, GpuState.GPU_RELEASED}),
)
def test_no_lease_from_a_state_that_is_not_admissible(
    state: GpuState, db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    gpu.state = state
    with pytest.raises(LeaseNotAllowed):
        acquire(db, manager, gpu, clock)
    assert active(db) == () and setter.flags == []


@pytest.mark.parametrize(
    "decision",
    [
        decide(NEED, window(Reading(free=0), Reading(free=0)), T),
        decide(replace(NEED, vram_gb=None), window(), T),
        decide(replace(NEED, gpu=GpuClass.NONE, engine_kind=EngineKind.TOOL), window(), T),
    ],
    ids=["wait", "refuse", "tool"],
)
def test_only_an_admitted_gpu_job_gets_a_lease(
    decision: AdmissionDecision, db: Database, manager: LeaseManager
) -> None:
    with pytest.raises(LeaseNotAllowed), db.write() as tx:
        manager.acquire_for_attempt(tx, gpu=idle(), decision=decision, attempt_id=HOLDERS.new_id())
    assert active(db) == ()


def test_a_lease_within_the_release_validity(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    gpu = released(clock)
    clock.advance(9.999)
    facts = acquire(db, manager, gpu, clock)
    assert facts.gpu_before is GpuState.GPU_RELEASED


def test_an_expired_release_is_refused(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    gpu = released(clock)
    clock.advance(10.001)
    with pytest.raises(ReleasedExpired):
        acquire(db, manager, gpu, clock)
    assert gpu.state is GpuState.GPU_RELEASED and active(db) == ()


def test_a_window_from_before_the_release_is_refused(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    stale = admitted(clock)
    clock.advance(1)
    gpu = released(clock)
    with pytest.raises(ReleasedExpired), db.write() as tx:
        manager.acquire_for_attempt(tx, gpu=gpu, decision=stale, attempt_id=HOLDERS.new_id())


def test_a_rolled_back_acquire_leaves_memory_untouched(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = released(clock)
    clock.advance(4)
    before = (gpu.state, gpu.released_since, gpu.released_until, list(gpu.history))
    with pytest.raises(RuntimeError, match="tx1"), db.write() as tx:
        manager.acquire_for_attempt(
            tx,
            gpu=gpu,
            decision=admitted(clock),
            attempt_id=HOLDERS.new_id(),
            hand_off=hand_off_for(gpu, clock),
        )
        raise RuntimeError("tx1 failed later")
    assert active(db) == () and lease_events(db) == []
    assert (gpu.state, gpu.released_since, gpu.released_until, list(gpu.history)) == before
    assert setter.flags == []
    facts = acquire(db, manager, gpu, clock)  # and the next try works
    assert [lease.lease_id for lease in active(db)] == [facts.lease_id]


def test_memory_and_guard_change_only_at_confirm(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    token = stage(db, manager, gpu, clock)
    assert gpu.state is GpuState.GPU_IDLE and setter.flags == []
    assert token.facts.sleep_guard_ok is None and len(active(db)) == 1
    facts = manager.confirm_acquire(token)
    assert gpu.state is GpuState.GPU_LEASED and setter.flags == [ON]
    assert facts.sleep_guard_ok and facts.lease_id == token.lease_id
    with pytest.raises(LeaseNotAllowed):
        manager.confirm_acquire(token)
    assert setter.flags == [ON]


def test_a_superseded_token_cannot_be_confirmed(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    tokens = []
    with pytest.raises(RuntimeError, match="tx1"), db.write() as tx:
        tokens.append(
            manager.acquire_for_attempt(
                tx,
                gpu=gpu,
                decision=admitted(clock),
                attempt_id=HOLDERS.new_id(),
                hand_off=unreachable(clock.peek()),
            )
        )
        raise RuntimeError("tx1 failed later")
    retry = stage(db, manager, gpu, clock)
    with pytest.raises(LeaseNotAllowed):
        manager.confirm_acquire(tokens[0])
    assert gpu.state is GpuState.GPU_IDLE
    assert manager.confirm_acquire(retry).lease_id == retry.lease_id


def test_a_refused_acquire_keeps_the_committed_token_confirmable(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    gpu = idle()
    token = stage(db, manager, gpu, clock)
    with pytest.raises(LeaseConflict):
        stage(db, manager, gpu, clock)
    manager.confirm_acquire(token)
    assert gpu.state is GpuState.GPU_LEASED


def test_a_crash_inside_acquire_changes_nothing(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle()
    db.arm_crash_after(2)  # after the lease row, at its event
    with pytest.raises(InjectedCrash):
        acquire(db, manager, gpu, clock)
    assert gpu.state is GpuState.GPU_IDLE and setter.flags == []
    assert active(db) == ()


def test_calibration_lease(db: Database, manager: LeaseManager, clock: FakeClock) -> None:
    run_id = HOLDERS.new_id()
    with db.write() as tx:
        token = manager.acquire_for_calibration(
            tx,
            gpu=idle(),
            engine_kind=EngineKind.PROCESS,
            run_id=run_id,
            baseline=window(at=clock.peek()),
            thresholds=T,
            hand_off=unreachable(clock.peek()),
        )
    assert (token.facts.holder_kind, token.facts.holder_id) == (HolderKind.CALIBRATION, run_id)


@pytest.mark.parametrize(
    ("kind", "baseline"),
    [
        (EngineKind.TOOL, window()),
        (EngineKind.PROCESS, window(Reading())),
        (EngineKind.PROCESS, window(*(Reading(),) * 4, Reading(ram=None))),
        (EngineKind.PROCESS, window(*(Reading(),) * 4, Reading(free=0))),
        (EngineKind.PROCESS, window(gap_s=0)),
    ],
    ids=["tool", "short", "unmeasured", "unstable", "burst"],
)
def test_calibration_needs_a_usable_baseline(
    kind: EngineKind, baseline, db: Database, manager: LeaseManager
) -> None:
    with pytest.raises(LeaseNotAllowed), db.write() as tx:
        manager.acquire_for_calibration(
            tx,
            gpu=idle(),
            engine_kind=kind,
            run_id=HOLDERS.new_id(),
            baseline=baseline,
            thresholds=T,
            hand_off=unreachable(DEFAULT_START),
        )


def test_startup_closes_every_active_lease_as_stale(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    first = acquire(db, manager, idle(), clock)
    with db.write() as tx:
        repos.insert_lease(
            tx,
            GpuLease(
                lease_id=HOLDERS.new_id(),
                gpu_index=1,
                holder_kind=HolderKind.CALIBRATION,
                holder_id=HOLDERS.new_id(),
                acquired_at=tx.now,
            ),
        )
    with db.write() as tx:
        closed = close_stale_leases(tx, gpu=GpuStateMachine())
    assert len(closed) == 2 and closed[0].lease_id == first.lease_id
    assert {f.reason for f in closed} == {ReleaseReason.STALE_BOOT}
    assert active(db) == ()
    assert lease_events(db).count(EventKind.GPU_LEASE_RELEASED) == 2
    with db.write() as tx:
        assert close_stale_leases(tx, gpu=GpuStateMachine()) == ()
