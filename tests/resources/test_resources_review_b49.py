"""One regression test per confirmed probe P1-P7 of review B-49, and the rulings R-70 and R-71 behind them."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.fakes.clock import FakeClock, FakeIds
from tests.resources.fakes import (
    FakeComfy,
    FakeSetter,
    FakeSleeper,
    unreachable,
    window,
)

from studio.config.hardware import AdmissionThresholds
from studio.persistence import repos
from studio.persistence.db import Database, InjectedCrash
from studio.persistence.records import GpuLease
from studio.persistence.vocab import HolderKind, ReleaseReason
from studio.registry.schema import EngineKind, GpuClass
from studio.resources.admission import AdmissionNeed, Verdict, decide
from studio.resources.gpu import GpuState, GpuStateMachine
from studio.resources.handoff import (
    HandOffOutcome,
    HandOffResult,
    QueueSnapshot,
    release_comfyui,
)
from studio.resources.lease import (
    LeaseManager,
    LeaseNotAllowed,
    ReleasedExpired,
    StaleWindow,
    close_stale_leases,
)
from studio.resources.returns import begin_return
from studio.resources.sleep import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, SleepGuard

ON, OFF = ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS
T = AdmissionThresholds()
HOLDERS = FakeIds("H")


def need(
    kind: EngineKind = EngineKind.PROCESS, gpu: GpuClass = GpuClass.EXCLUSIVE
) -> AdmissionNeed:
    return AdmissionNeed(engine_kind=kind, gpu=gpu, vram_gb=3.0, ram_gb=8.0, commit_gb=10.0)


def idle(clock: FakeClock) -> GpuStateMachine:
    gpu = GpuStateMachine()
    gpu.note_measurement(window(at=clock.peek()), T, clock.peek())
    return gpu


@pytest.fixture
def setter() -> FakeSetter:
    return FakeSetter()


@pytest.fixture
def manager(setter: FakeSetter) -> LeaseManager:
    return LeaseManager(SleepGuard(setter))


def stage(
    db: Database,
    manager: LeaseManager,
    gpu: GpuStateMachine,
    clock: FakeClock,
    *,
    kind: EngineKind = EngineKind.PROCESS,
    measured_at=None,
    hand_off: HandOffResult | None = None,
):
    decision = decide(need(kind), window(at=measured_at or clock.peek()), T)
    with db.write() as tx:
        return manager.acquire_for_attempt(
            tx, gpu=gpu, decision=decision, attempt_id=HOLDERS.new_id(), hand_off=hand_off
        )


def leased(
    db: Database,
    manager: LeaseManager,
    clock: FakeClock,
    kind: EngineKind = EngineKind.PROCESS,
) -> tuple[GpuStateMachine, str]:
    gpu = idle(clock)
    token = stage(db, manager, gpu, clock, kind=kind, hand_off=unreachable(clock.peek()))
    return gpu, manager.confirm_acquire(token).lease_id


def active_ids(db: Database) -> list[str]:
    with db.read() as tx:
        return [lease.lease_id for lease in repos.list_active_leases(tx)]


# ---------------------------------------------------------------- P1 (F-1): failed release transaction


@pytest.mark.parametrize("reason", [ReleaseReason.RETURNED, ReleaseReason.RETURN_FAULT])
def test_p1_a_failed_release_commit_can_be_retried(
    reason: ReleaseReason,
    db: Database,
    manager: LeaseManager,
    setter: FakeSetter,
    clock: FakeClock,
) -> None:
    gpu, lease_id = leased(db, manager, clock)
    begin_return(gpu, clock.peek())
    with pytest.raises(RuntimeError, match="tx2"), db.write() as tx:
        manager.release(tx, gpu=gpu, lease_id=lease_id, reason=reason)
        raise RuntimeError("tx2 failed later")
    assert gpu.state is GpuState.GPU_RETURNING
    assert active_ids(db) == [lease_id] and setter.flags == [ON]

    db.arm_crash_after(1)  # and again, inside the release itself
    with pytest.raises(InjectedCrash), db.write() as tx:
        manager.release(tx, gpu=gpu, lease_id=lease_id, reason=reason)
    assert gpu.state is GpuState.GPU_RETURNING and setter.flags == [ON]

    with db.write() as tx:
        token = manager.release(tx, gpu=gpu, lease_id=lease_id, reason=reason)
    assert gpu.state is GpuState.GPU_RETURNING and setter.flags == [ON]
    facts = manager.confirm_release(token)
    assert gpu.state is facts.gpu_after and facts.sleep_guard_ok
    assert active_ids(db) == [] and setter.flags == [ON, OFF]
    with pytest.raises(LeaseNotAllowed):
        manager.confirm_release(token)
    assert setter.flags == [ON, OFF]


# ---------------------------------------------------------------- P2 (F-5): nothing undoes a committed lease


def test_p2_a_committed_lease_cannot_be_undone_without_a_release(
    db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu, lease_id = leased(db, manager, clock)
    assert not hasattr(manager, "abort_acquire") and not hasattr(gpu, "revert_lease")
    assert gpu.state is GpuState.GPU_LEASED
    assert active_ids(db) == [lease_id] and setter.flags == [ON]


# ---------------------------------------------------------------- P3 (F-3): expiry does not open the way


def test_p3_an_expired_hand_off_gives_no_process_lease_from_idle(
    db: Database,
    manager: LeaseManager,
    setter: FakeSetter,
    clock: FakeClock,
    sleeper: FakeSleeper,
) -> None:
    gpu = idle(clock)
    old = release_comfyui(FakeComfy(), gpu, T, clock, sleeper)
    assert old.outcome is HandOffOutcome.RELEASED
    clock.advance(600)
    assert gpu.expire_released(clock.peek()) and gpu.state is GpuState.GPU_IDLE
    for hand_off in (None, old):
        with pytest.raises(ReleasedExpired):
            stage(db, manager, gpu, clock, hand_off=hand_off)
    assert active_ids(db) == [] and setter.flags == []

    fresh = release_comfyui(FakeComfy(), gpu, T, clock, sleeper)
    clock.advance(4)
    token = stage(db, manager, gpu, clock, hand_off=fresh)
    assert manager.confirm_acquire(token).gpu_before is GpuState.GPU_RELEASED


@pytest.mark.parametrize(("wait", "ok"), [(9.999, True), (10.0, False)])
def test_a_process_lease_needs_now_before_valid_until(
    wait: float,
    ok: bool,
    db: Database,
    manager: LeaseManager,
    clock: FakeClock,
    sleeper: FakeSleeper,
) -> None:
    for service in (FakeComfy(), FakeComfy(is_reachable=False)):
        gpu = idle(clock)
        hand_off = release_comfyui(service, gpu, T, clock, sleeper)
        clock.advance(wait)
        if ok:
            stage(db, manager, gpu, clock, hand_off=hand_off)
            with db.write() as tx:  # free the GPU for the second service
                close_stale_leases(tx, gpu=GpuStateMachine())
        else:
            with pytest.raises(ReleasedExpired):
                stage(db, manager, gpu, clock, hand_off=hand_off)


def test_not_reachable_needs_a_window_of_the_same_round(
    db: Database, manager: LeaseManager, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    gpu = idle(clock)
    hand_off = release_comfyui(FakeComfy(is_reachable=False), gpu, T, clock, sleeper)
    clock.advance(3)  # a default window would start 1 s before the hand-off
    with pytest.raises(ReleasedExpired):
        stage(db, manager, gpu, clock, hand_off=hand_off)
    clock.advance(1)
    stage(db, manager, gpu, clock, hand_off=hand_off)


def test_a_released_result_of_a_voided_release_is_refused(
    db: Database, manager: LeaseManager, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    gpu = idle(clock)
    hand_off = release_comfyui(FakeComfy(), gpu, T, clock, sleeper)
    gpu.transition(GpuState.GPU_BLOCKED_EXTERNAL, reason="foreign_queue", at=clock.peek())
    gpu.transition(GpuState.GPU_IDLE, reason="queue_clear", at=clock.peek())
    clock.advance(4)
    with pytest.raises(ReleasedExpired):
        stage(db, manager, gpu, clock, hand_off=hand_off)


@pytest.mark.parametrize(
    "outcome",
    sorted(set(HandOffOutcome) - {HandOffOutcome.RELEASED, HandOffOutcome.NOT_REACHABLE}),
)
def test_a_waiting_hand_off_gives_no_process_lease(
    outcome: HandOffOutcome, db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    with pytest.raises(ReleasedExpired):
        stage(db, manager, idle(clock), clock, hand_off=HandOffResult(outcome=outcome))


def test_a_process_calibration_needs_a_hand_off_too(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    with pytest.raises(ReleasedExpired), db.write() as tx:
        manager.acquire_for_calibration(
            tx,
            gpu=idle(clock),
            engine_kind=EngineKind.PROCESS,
            run_id=HOLDERS.new_id(),
            baseline=window(at=clock.peek()),
            thresholds=T,
        )


def test_a_service_lease_needs_no_hand_off(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    stage(db, manager, idle(clock), clock, kind=EngineKind.SERVICE)


# ---------------------------------------------------------------- P4 (F-6): own prompt without a lease


def test_p4_a_running_own_prompt_stops_the_hand_off(clock: FakeClock, sleeper: FakeSleeper) -> None:
    gpu = idle(clock)
    service = FakeComfy(queues=(QueueSnapshot(running=("mine",)),))
    result = release_comfyui(service, gpu, T, clock, sleeper, own_prompt_ids={"mine"})
    assert result.outcome is HandOffOutcome.OWN_PROMPT_QUEUED
    assert result.detail == "own prompt queued without a lease"
    assert "request_release" not in service.calls
    assert gpu.state is GpuState.GPU_BLOCKED_EXTERNAL


# ---------------------------------------------------------------- P5 (F-2): spacing and age


def test_p5_a_burst_window_is_not_admitted() -> None:
    burst = window(gap_s=0)
    assert burst.first_at == burst.last_at
    decision = decide(need(), burst, T)
    assert (decision.verdict, decision.reasons) == (Verdict.WAIT, ("window_spacing",))


@pytest.mark.parametrize("kind", [EngineKind.PROCESS, EngineKind.SERVICE])
def test_p5_an_hour_old_window_gives_no_lease_from_idle(
    kind: EngineKind, db: Database, manager: LeaseManager, setter: FakeSetter, clock: FakeClock
) -> None:
    gpu = idle(clock)
    measured_at = clock.peek()
    clock.advance(3600)
    with pytest.raises(StaleWindow):
        stage(
            db,
            manager,
            gpu,
            clock,
            kind=kind,
            measured_at=measured_at,
            hand_off=HandOffResult(
                outcome=HandOffOutcome.NOT_REACHABLE,
                at=measured_at - timedelta(seconds=4),
                valid_until=clock.peek() + timedelta(seconds=1),
            ),
        )
    assert active_ids(db) == [] and setter.flags == []


@pytest.mark.parametrize(("age", "ok"), [(0.0, True), (2.0, True), (2.000001, False)])
def test_the_window_age_limit(
    age: float, ok: bool, db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    gpu = idle(clock)
    measured_at = clock.peek()
    clock.advance(age)
    if ok:
        stage(db, manager, gpu, clock, kind=EngineKind.SERVICE, measured_at=measured_at)
    else:
        with pytest.raises(StaleWindow):
            stage(db, manager, gpu, clock, kind=EngineKind.SERVICE, measured_at=measured_at)


def test_an_old_calibration_baseline_is_refused(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    baseline = window(at=clock.peek())
    clock.advance(2.5)
    with pytest.raises(StaleWindow), db.write() as tx:
        manager.acquire_for_calibration(
            tx,
            gpu=idle(clock),
            engine_kind=EngineKind.SERVICE,
            run_id=HOLDERS.new_id(),
            baseline=baseline,
            thresholds=T,
        )


# ---------------------------------------------------------------- P6 (F-7): a tool never holds a lease


def test_p6_a_tool_asking_for_the_gpu_is_refused_and_gets_no_lease(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    decision = decide(need(EngineKind.TOOL, GpuClass.MEDIA), window(at=clock.peek()), T)
    assert (decision.verdict, decision.reasons) == (Verdict.REFUSE, ("tool_gpu",))
    assert decision.refusal is None  # ruling R-71: no AdmissionRefusal is added
    with pytest.raises(LeaseNotAllowed), db.write() as tx:
        manager.acquire_for_attempt(
            tx, gpu=idle(clock), decision=decision, attempt_id=HOLDERS.new_id()
        )
    assert active_ids(db) == []


# ---------------------------------------------------------------- P7 (F-9): service release reasons


@pytest.mark.parametrize(
    ("reason", "returning"),
    [(ReleaseReason.RETURN_FAULT, True), (ReleaseReason.LAUNCH_FAILED, False)],
)
def test_p7_a_service_lease_refuses_fault_and_launch_failed(
    reason: ReleaseReason,
    returning: bool,
    db: Database,
    manager: LeaseManager,
    setter: FakeSetter,
    clock: FakeClock,
) -> None:
    gpu, lease_id = leased(db, manager, clock, EngineKind.SERVICE)
    if returning:
        begin_return(gpu, clock.peek())
    state = gpu.state
    with pytest.raises(LeaseNotAllowed, match="service"), db.write() as tx:
        manager.release(tx, gpu=gpu, lease_id=lease_id, reason=reason)
    assert gpu.state is state
    assert active_ids(db) == [lease_id] and setter.flags == [ON]


def test_a_lease_this_manager_never_confirmed_is_not_released(
    db: Database, manager: LeaseManager, clock: FakeClock
) -> None:
    gpu = idle(clock)
    token = stage(db, manager, gpu, clock, hand_off=unreachable(clock.peek()))
    gpu.transition(GpuState.GPU_LEASED, reason="t", at=clock.peek())
    with pytest.raises(LeaseNotAllowed, match="not held"), db.write() as tx:
        manager.release(tx, gpu=gpu, lease_id=token.lease_id, reason=ReleaseReason.LAUNCH_FAILED)
    assert active_ids(db) == [token.lease_id]


# ---------------------------------------------------------------- F-15: startup only


@pytest.mark.parametrize("state", sorted(set(GpuState) - {GpuState.GPU_UNKNOWN}))
def test_stale_leases_are_closed_only_while_the_gpu_is_unknown(
    state: GpuState, db: Database
) -> None:
    lease_id = HOLDERS.new_id()
    with db.write() as tx:
        repos.insert_lease(
            tx,
            GpuLease(
                lease_id=lease_id,
                gpu_index=0,
                holder_kind=HolderKind.ATTEMPT,
                holder_id=HOLDERS.new_id(),
                acquired_at=tx.now,
            ),
        )
    gpu = GpuStateMachine()
    gpu.state = state
    with pytest.raises(LeaseNotAllowed), db.write() as tx:
        close_stale_leases(tx, gpu=gpu)
    assert active_ids(db) == [lease_id]
