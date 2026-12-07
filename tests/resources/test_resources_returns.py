"""Return conditions by engine kind (design section 6, Q-26, rulings R-58 and R-59)."""

from __future__ import annotations

import pytest
from tests.fakes.clock import FakeClock, FakeIds
from tests.resources.fakes import (
    FakeComfy,
    FakeSetter,
    FakeSleeper,
    FakeTree,
    Reading,
    ScriptedProbe,
    TimedProbe,
    engine_spec,
    unreachable,
    window,
)

from studio.config.hardware import AdmissionThresholds
from studio.persistence import repos
from studio.persistence.db import Database
from studio.persistence.vocab import ReleaseReason
from studio.registry.schema import EngineKind, GpuClass
from studio.resources.admission import AdmissionNeed, decide
from studio.resources.gpu import GpuState, GpuStateMachine
from studio.resources.handoff import QueueSnapshot
from studio.resources.lease import LeaseManager, LeaseNotAllowed
from studio.resources.probe import GIB, MIB
from studio.resources.returns import (
    ProcessTree,
    await_process_return,
    await_return,
    await_service_return,
    begin_return,
    finish_return,
)
from studio.resources.sleep import SleepGuard

T = AdmissionThresholds()
BASELINE = window()  # 5 GiB free VRAM, 20 GiB RAM
VRAM_FLOOR = 5 * GIB - 128 * MIB
RAM_FLOOR = 20 * GIB - 4 * GIB  # R-58: baseline minus ram_reserve_gb
BUSY = Reading(free=GIB, ram=2 * GIB)
QUEUED = QueueSnapshot(running=("p1",))


def process(tree: FakeTree, probe, clock: FakeClock, sleeper: FakeSleeper):
    return await_process_return(
        tree=tree,
        probe=probe,
        sleeper=sleeper,
        clock=clock,
        thresholds=T,
        baseline=BASELINE,
        ended_at=clock.peek(),
    )


def service(comfy: FakeComfy, probe, clock: FakeClock, sleeper: FakeSleeper):
    return await_service_return(
        service=comfy,
        probe=probe,
        sleeper=sleeper,
        clock=clock,
        thresholds=T,
        prompt_id="p1",
        ended_at=clock.peek(),
    )


def elapsed(outcome) -> float:
    return (outcome.finished_at - outcome.ended_at).total_seconds()


# ---------------------------------------------------------------- PROCESS


def test_process_returned(clock: FakeClock, sleeper: FakeSleeper) -> None:
    tree = FakeTree()
    assert isinstance(tree, ProcessTree)
    probe = ScriptedProbe(clock, Reading(free=VRAM_FLOOR, ram=RAM_FLOOR))
    outcome = process(tree, probe, clock, sleeper)
    assert (outcome.status, outcome.reasons) == (ReleaseReason.RETURNED, ())
    assert outcome.return_snapshot is not None
    assert outcome.return_snapshot["vram_free_bytes"] == VRAM_FLOOR
    assert tree.closed == 0 and not sleeper.sleeps


def test_process_waits_for_the_process_and_the_memory(
    clock: FakeClock, sleeper: FakeSleeper
) -> None:
    tree = FakeTree(True, True, False)
    probe = ScriptedProbe(clock, Reading(), Reading(), BUSY, Reading())
    outcome = process(tree, probe, clock, sleeper)
    assert outcome.status is ReleaseReason.RETURNED
    # Readings taken while the process was alive (t=0, t=1) did not count.
    assert elapsed(outcome) == 3 and tree.closed == 0


@pytest.mark.parametrize(
    ("reading", "reason", "deadline"),
    [
        (Reading(free=VRAM_FLOOR - 1), "vram_not_returned", T.return_vram_deadline_s),
        (Reading(ram=RAM_FLOOR - 1), "ram_not_returned", T.return_ram_deadline_s),
        (Reading(free=None), "vram_not_returned", T.return_vram_deadline_s),
        (Reading(ram=None), "ram_not_returned", T.return_ram_deadline_s),
    ],
    ids=["vram", "ram", "nvml_silent", "ram_unknown"],
)
def test_process_fault(
    reading: Reading, reason: str, deadline: float, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    tree = FakeTree()
    outcome = process(tree, ScriptedProbe(clock, reading), clock, sleeper)
    assert (outcome.status, outcome.reasons) == (ReleaseReason.RETURN_FAULT, (reason,))
    assert elapsed(outcome) == deadline
    assert tree.closed == 1 and outcome.job_object_close_requested


@pytest.mark.parametrize("live", [True, None], ids=["alive", "cannot_tell"])
def test_process_still_alive_is_a_fault(
    live: bool | None, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    tree = FakeTree(live)
    outcome = process(tree, ScriptedProbe(clock), clock, sleeper)
    assert outcome.status is ReleaseReason.RETURN_FAULT
    assert outcome.reasons == ("process_alive", "vram_not_returned", "ram_not_returned")
    assert tree.closed == 1


@pytest.mark.parametrize(
    ("back_at", "status"),
    [(30, ReleaseReason.RETURNED), (31, ReleaseReason.RETURN_FAULT)],
)
def test_vram_deadline(
    back_at: float, status: ReleaseReason, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    probe = TimedProbe(clock, lambda s: Reading() if s >= back_at else Reading(free=GIB))
    assert process(FakeTree(), probe, clock, sleeper).status is status


@pytest.mark.parametrize(
    ("back_at", "status"),
    [(60, ReleaseReason.RETURNED), (61, ReleaseReason.RETURN_FAULT)],
)
def test_ram_has_its_own_later_deadline(
    back_at: float, status: ReleaseReason, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    probe = TimedProbe(clock, lambda s: Reading() if s >= back_at else Reading(ram=GIB))
    assert process(FakeTree(), probe, clock, sleeper).status is status


def test_a_failed_close_still_faults(clock: FakeClock, sleeper: FakeSleeper) -> None:
    tree = FakeTree(close_error=True)
    outcome = process(tree, ScriptedProbe(clock, BUSY), clock, sleeper)
    assert outcome.status is ReleaseReason.RETURN_FAULT
    assert not outcome.job_object_close_requested


# ---------------------------------------------------------------- SERVICE


def test_service_returned_with_a_stable_window(clock: FakeClock, sleeper: FakeSleeper) -> None:
    # ComfyUI keeps its models: far below the pre-lease value is fine as long as it is stable.
    outcome = service(FakeComfy(), ScriptedProbe(clock, Reading(free=GIB)), clock, sleeper)
    assert (outcome.status, outcome.reasons) == (ReleaseReason.RETURNED, ())
    assert outcome.return_snapshot is not None
    assert outcome.return_snapshot["vram_free_min_bytes"] == GIB
    assert outcome.return_snapshot["samples"] == T.window_samples
    assert elapsed(outcome) == 4


def test_service_waits_for_the_prompt_and_resets(clock: FakeClock, sleeper: FakeSleeper) -> None:
    empty = QueueSnapshot()
    comfy = FakeComfy(queues=(QUEUED, empty, empty, QUEUED, empty))
    outcome = service(comfy, ScriptedProbe(clock), clock, sleeper)
    assert outcome.status is ReleaseReason.RETURNED
    assert elapsed(outcome) == 8  # five fresh samples from t=4


def test_service_settles_after_early_jitter(clock: FakeClock, sleeper: FakeSleeper) -> None:
    probe = ScriptedProbe(clock, Reading(free=GIB), Reading(free=2 * GIB), Reading())
    outcome = service(FakeComfy(), probe, clock, sleeper)
    assert outcome.status is ReleaseReason.RETURNED and elapsed(outcome) == 6


@pytest.mark.parametrize(
    ("comfy", "reading", "reason"),
    [
        (FakeComfy(queues=(QUEUED,)), lambda s: Reading(), "prompt_still_queued"),
        (
            FakeComfy(queues=(QueueSnapshot(pending=("p1",)),)),
            lambda s: Reading(),
            "prompt_still_queued",
        ),
        (FakeComfy(queues=(None,)), lambda s: Reading(), "queue_unknown"),
        (FakeComfy(), lambda s: Reading(free=None), "vram_unmeasured"),
        (FakeComfy(), lambda s: Reading(free=GIB * (1 + int(s) % 2)), "vram_unstable"),
    ],
    ids=["running", "pending", "queue_unreadable", "nvml_silent", "jitter"],
)
def test_service_unverified(
    comfy: FakeComfy, reading, reason: str, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    outcome = service(comfy, TimedProbe(clock, reading), clock, sleeper)
    assert (outcome.status, outcome.reasons) == (ReleaseReason.RETURN_UNVERIFIED, (reason,))
    assert outcome.return_snapshot is None
    assert elapsed(outcome) == T.return_vram_deadline_s


@pytest.mark.parametrize(
    ("queued_polls", "status"),
    [(26, ReleaseReason.RETURNED), (27, ReleaseReason.RETURN_UNVERIFIED)],
)
def test_service_deadline(
    queued_polls: int, status: ReleaseReason, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    comfy = FakeComfy(queues=(QUEUED,) * queued_polls + (QueueSnapshot(),))
    assert service(comfy, ScriptedProbe(clock), clock, sleeper).status is status


# ---------------------------------------------------------------- by engine kind


def dispatch(engine_id: str, clock: FakeClock, sleeper: FakeSleeper, **over):
    return await_return(
        engine_spec(engine_id),
        probe=ScriptedProbe(clock),
        sleeper=sleeper,
        clock=clock,
        thresholds=T,
        ended_at=clock.peek(),
        **over,
    )


def test_the_registry_kind_picks_the_condition(clock: FakeClock, sleeper: FakeSleeper) -> None:
    assert (
        dispatch("ltx_streaming", clock, sleeper, tree=FakeTree(), baseline=BASELINE).kind
        is EngineKind.PROCESS
    )
    assert (
        dispatch("comfyui", clock, sleeper, service=FakeComfy(), prompt_id="p1").kind
        is EngineKind.SERVICE
    )
    with pytest.raises(LeaseNotAllowed):
        dispatch("ffmpeg", clock, sleeper)


@pytest.mark.parametrize("engine_id", ["ltx_streaming", "comfyui"])
def test_missing_inputs_are_an_error(
    engine_id: str, clock: FakeClock, sleeper: FakeSleeper
) -> None:
    with pytest.raises(ValueError):
        dispatch(engine_id, clock, sleeper)


# ---------------------------------------------------------------- recording the result


@pytest.mark.parametrize(
    ("engine_id", "reading", "status", "state"),
    [
        ("ltx_streaming", Reading(), ReleaseReason.RETURNED, GpuState.GPU_IDLE),
        ("ltx_streaming", BUSY, ReleaseReason.RETURN_FAULT, GpuState.GPU_FAULT),
        ("comfyui", Reading(), ReleaseReason.RETURNED, GpuState.GPU_IDLE),
        (
            "comfyui",
            Reading(free=None),
            ReleaseReason.RETURN_UNVERIFIED,
            GpuState.GPU_UNKNOWN,
        ),
    ],
)
def test_finish_return_releases_and_moves_the_gpu(
    engine_id: str,
    reading: Reading,
    status: ReleaseReason,
    state: GpuState,
    db: Database,
    clock: FakeClock,
    sleeper: FakeSleeper,
) -> None:
    ids = FakeIds("H")
    setter = FakeSetter()
    manager = LeaseManager(SleepGuard(setter))
    gpu = GpuStateMachine()
    baseline = window(at=clock.peek())
    gpu.note_measurement(baseline, T, clock.peek())
    need = AdmissionNeed(
        engine_kind=engine_spec(engine_id).kind,
        gpu=GpuClass.EXCLUSIVE,
        vram_gb=3.0,
        ram_gb=8.0,
        commit_gb=10.0,
    )
    with db.write() as tx:
        pending = manager.acquire_for_attempt(
            tx,
            gpu=gpu,
            decision=decide(need, baseline, T),
            attempt_id=ids.new_id(),
            hand_off=unreachable(clock.peek()),
        )
    lease = manager.confirm_acquire(pending)
    begin_return(gpu, clock.peek())
    outcome = await_return(
        engine_spec(engine_id),
        probe=ScriptedProbe(clock, reading),
        sleeper=sleeper,
        clock=clock,
        thresholds=T,
        ended_at=clock.peek(),
        tree=FakeTree(),
        baseline=baseline,
        service=FakeComfy(),
        prompt_id="p1",
    )
    assert outcome.status is status
    with db.write() as tx:
        token = finish_return(tx, manager, gpu=gpu, lease_id=lease.lease_id, outcome=outcome)
    assert gpu.state is GpuState.GPU_RETURNING and len(setter.flags) == 1
    facts = manager.confirm_release(token)
    assert gpu.state is state
    assert facts.reason is not None and facts.reason.value == status.value
    assert len(setter.flags) == 2
    with db.read() as tx:
        row = repos.get_lease(tx, lease.lease_id)
        assert repos.get_active_lease(tx) is None
    assert row is not None and row.release_reason == status.value
    assert row.return_snapshot == outcome.return_snapshot
