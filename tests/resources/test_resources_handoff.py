"""The ComfyUI hand-off before an LTX lease (design section 6 steps 1-4), against the fake service."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.fakes.clock import FakeClock
from tests.resources.fakes import FakeComfy, FakeSleeper

from studio.config.hardware import AdmissionThresholds
from studio.engines.base import ResidentService
from studio.resources.gpu import GpuState, GpuStateMachine, IllegalGpuTransition
from studio.resources.handoff import (
    ComfyGpuService,
    HandOffOutcome,
    QueueSnapshot,
    check_foreign_queue,
    release_comfyui,
)
from studio.resources.probe import GIB, MIB

LIMIT = 256 * MIB


def machine(state: GpuState, clock: FakeClock) -> GpuStateMachine:
    gpu = GpuStateMachine()
    gpu.state = state
    return gpu


def run(
    service: FakeComfy,
    gpu: GpuStateMachine,
    clock: FakeClock,
    thresholds: AdmissionThresholds,
    **over: object,
):
    sleeper = FakeSleeper(clock)
    result = release_comfyui(service, gpu, thresholds, clock, sleeper, **over)  # type: ignore[arg-type]
    return result, sleeper


def test_the_fake_satisfies_the_protocols() -> None:
    assert isinstance(FakeComfy(), ComfyGpuService)
    assert isinstance(FakeComfy(), ResidentService)


@pytest.mark.parametrize("start", [GpuState.GPU_IDLE, GpuState.GPU_UNKNOWN, GpuState.GPU_RELEASED])
def test_happy_path(start, clock: FakeClock, thresholds: AdmissionThresholds) -> None:
    gpu = machine(start, clock)
    service = FakeComfy(reserved=(4 * GIB, LIMIT + 1, LIMIT))
    result, sleeper = run(service, gpu, clock, thresholds)
    assert result.outcome is HandOffOutcome.RELEASED
    assert (result.s2_bytes, result.polls) == (LIMIT, 3)
    assert sleeper.sleeps == [thresholds.queue_poll_interval_s] * 2
    assert gpu.state is GpuState.GPU_RELEASED
    assert result.released_at is not None
    assert result.valid_until == result.released_at + timedelta(seconds=10)
    assert gpu.released_until == result.valid_until
    assert service.calls[:3] == ["reachable", "queue_snapshot", "request_release"]


@pytest.mark.parametrize("queue", [QueueSnapshot(running=("x",)), QueueSnapshot(pending=("x",))])
def test_a_foreign_item_blocks_and_nothing_is_freed(
    queue: QueueSnapshot, clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    service = FakeComfy(queues=(queue,))
    result, sleeper = run(service, gpu, clock, thresholds)
    assert result.outcome is HandOffOutcome.BLOCKED_EXTERNAL
    assert result.foreign_ids == ("x",)
    assert gpu.state is GpuState.GPU_BLOCKED_EXTERNAL
    assert "request_release" not in service.calls and not sleeper.sleeps


def test_a_blocked_gpu_recovers_when_the_queue_clears(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    service = FakeComfy(queues=(QueueSnapshot(running=("x",)), QueueSnapshot()))
    run(service, gpu, clock, thresholds)
    result, _ = run(service, gpu, clock, thresholds)
    assert result.outcome is HandOffOutcome.RELEASED


def test_an_own_prompt_without_a_lease_blocks_and_is_reported(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    service = FakeComfy(queues=(QueueSnapshot(pending=("mine",)),))
    gpu = machine(GpuState.GPU_IDLE, clock)
    result, _ = run(service, gpu, clock, thresholds, own_prompt_ids={"mine"})
    assert result.outcome is HandOffOutcome.OWN_PROMPT_QUEUED
    assert (result.own_ids, result.foreign_ids) == (("mine",), ())
    assert result.detail == "own prompt queued without a lease"
    assert gpu.state is GpuState.GPU_BLOCKED_EXTERNAL
    assert "request_release" not in service.calls


def test_own_and_foreign_prompts_are_both_reported(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    service = FakeComfy(queues=(QueueSnapshot(running=("x",), pending=("mine",)),))
    gpu = machine(GpuState.GPU_IDLE, clock)
    result, _ = run(service, gpu, clock, thresholds, own_prompt_ids={"mine"})
    assert result.outcome is HandOffOutcome.BLOCKED_EXTERNAL
    assert (result.own_ids, result.foreign_ids) == (("mine",), ("x",))
    assert result.detail == "own prompt queued without a lease"


@pytest.mark.parametrize("state", [GpuState.GPU_LEASED, GpuState.GPU_RETURNING])
def test_own_prompts_are_left_out_only_under_a_lease(state: GpuState, clock: FakeClock) -> None:
    service = FakeComfy(queues=(QueueSnapshot(running=("mine", "x")),))
    gpu = machine(state, clock)
    assert check_foreign_queue(service, gpu, clock, own_prompt_ids={"mine"}) == ("x",)
    idle_gpu = machine(GpuState.GPU_IDLE, clock)
    assert check_foreign_queue(service, idle_gpu, clock, own_prompt_ids={"mine"}) == ("mine", "x")
    assert idle_gpu.state is GpuState.GPU_BLOCKED_EXTERNAL


def test_not_reachable_is_stamped_for_the_admission_round(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    now = clock.peek()
    result, _ = run(FakeComfy(is_reachable=False), gpu, clock, thresholds)
    assert (result.at, result.valid_until) == (now, now + timedelta(seconds=10))


def test_an_unreachable_service_expires_an_old_release(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    run(FakeComfy(), gpu, clock, thresholds)
    clock.advance(11)
    run(FakeComfy(is_reachable=False), gpu, clock, thresholds)
    assert gpu.state is GpuState.GPU_IDLE


@pytest.mark.parametrize(
    ("service", "outcome"),
    [
        (FakeComfy(queues=(None,)), HandOffOutcome.QUEUE_UNKNOWN),
        (FakeComfy(accepts_release=False), HandOffOutcome.RELEASE_REFUSED),
        (FakeComfy(is_reachable=False), HandOffOutcome.NOT_REACHABLE),
    ],
)
def test_waiting_outcomes_leave_the_state(
    service: FakeComfy,
    outcome: HandOffOutcome,
    clock: FakeClock,
    thresholds: AdmissionThresholds,
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    result, _ = run(service, gpu, clock, thresholds)
    assert result.outcome is outcome
    assert gpu.state is GpuState.GPU_IDLE


def test_a_vanished_service_unblocks_to_unknown(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_BLOCKED_EXTERNAL, clock)
    run(FakeComfy(is_reachable=False), gpu, clock, thresholds)
    assert gpu.state is GpuState.GPU_UNKNOWN


@pytest.mark.parametrize("reserved", [LIMIT + 1, None], ids=["still_reserved", "unknown"])
def test_release_timeout_means_wait(
    reserved: int | None, clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    start = clock.peek()
    service = FakeComfy(reserved=(reserved,))
    result, _ = run(service, gpu, clock, thresholds)
    assert result.outcome is HandOffOutcome.RELEASE_TIMEOUT
    assert (clock.peek() - start).total_seconds() == thresholds.release_timeout_s
    assert gpu.state is GpuState.GPU_UNKNOWN
    # ComfyUI is only ever asked; the protocol has no way to stop it.
    assert set(service.calls) <= {
        "reachable",
        "queue_snapshot",
        "request_release",
        "torch_vram_total_bytes",
    }


def test_a_release_exactly_at_the_timeout_counts(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    gpu = machine(GpuState.GPU_IDLE, clock)
    service = FakeComfy(reserved=(GIB,) * 90 + (0,))
    result, _ = run(service, gpu, clock, thresholds)
    assert result.outcome is HandOffOutcome.RELEASED


def test_an_error_while_polling_leaves_unknown(
    clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    class Broken(FakeComfy):
        def torch_vram_total_bytes(self) -> int | None:
            raise RuntimeError("bug")

    gpu = machine(GpuState.GPU_IDLE, clock)
    with pytest.raises(RuntimeError, match="bug"):
        run(Broken(), gpu, clock, thresholds)
    assert gpu.state is GpuState.GPU_UNKNOWN


@pytest.mark.parametrize(
    "state",
    [
        GpuState.GPU_LEASED,
        GpuState.GPU_RETURNING,
        GpuState.GPU_RELEASING,
        GpuState.GPU_FAULT,
    ],
)
def test_no_hand_off_while_in_use_or_faulted(
    state: GpuState, clock: FakeClock, thresholds: AdmissionThresholds
) -> None:
    service = FakeComfy()
    with pytest.raises(IllegalGpuTransition):
        run(service, machine(state, clock), clock, thresholds)
    assert service.calls == []


def test_foreign_items_during_a_lease_are_only_reported(clock: FakeClock) -> None:
    gpu = machine(GpuState.GPU_LEASED, clock)
    service = FakeComfy(queues=(QueueSnapshot(running=("x",)),))
    assert check_foreign_queue(service, gpu, clock) == ("x",)
    assert gpu.state is GpuState.GPU_LEASED
