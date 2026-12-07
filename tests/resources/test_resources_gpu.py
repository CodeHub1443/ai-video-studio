"""The GPU state machine: exactly the listed edges."""

from __future__ import annotations

from datetime import timedelta
from itertools import product

import pytest
from tests.fakes.clock import DEFAULT_START as NOW
from tests.resources.fakes import Reading, window

from studio.config.hardware import AdmissionThresholds
from studio.resources.gpu import GpuState, GpuStateMachine, IllegalGpuTransition
from studio.resources.probe import GIB

U, ID, RG, RD, L, RT, B, F = (
    GpuState.GPU_UNKNOWN,
    GpuState.GPU_IDLE,
    GpuState.GPU_RELEASING,
    GpuState.GPU_RELEASED,
    GpuState.GPU_LEASED,
    GpuState.GPU_RETURNING,
    GpuState.GPU_BLOCKED_EXTERNAL,
    GpuState.GPU_FAULT,
)

# The approved table, written out independently of the module.
EDGES = {
    (U, ID), (U, RG), (U, B),
    (ID, RG), (ID, L), (ID, B), (ID, U),
    (RG, RD), (RG, U),
    (RD, L), (RD, ID), (RD, B), (RD, U),
    (L, RT), (L, ID),
    (RT, ID), (RT, U), (RT, F),
    (B, ID), (B, U),
    (F, U),
}  # fmt: skip


def machine(state: GpuState) -> GpuStateMachine:
    gpu = GpuStateMachine()
    gpu.state = state
    return gpu


def test_starts_unknown_with_eight_states() -> None:
    assert GpuStateMachine().state is U
    assert len(GpuState) == 8


@pytest.mark.parametrize(("source", "target"), list(product(GpuState, GpuState)))
def test_every_pair(source: GpuState, target: GpuState) -> None:
    gpu = machine(source)
    until = NOW if target is RD else None
    if (source, target) in EDGES:
        gpu.transition(target, reason="t", at=NOW, released_until=until)
        assert gpu.state is target
        assert gpu.history[-1] == (source, target, "t", NOW)
    else:
        with pytest.raises(IllegalGpuTransition):
            gpu.transition(target, reason="t", at=NOW, released_until=until)
        assert gpu.state is source and not gpu.history


def test_released_needs_a_validity_and_nothing_else_takes_one() -> None:
    with pytest.raises(ValueError):
        machine(RG).transition(RD, reason="t", at=NOW)
    with pytest.raises(ValueError):
        machine(ID).transition(L, reason="t", at=NOW, released_until=NOW)


def test_released_expires_only_after_its_validity() -> None:
    gpu = machine(RG)
    until = NOW + timedelta(seconds=10)
    gpu.transition(RD, reason="t", at=NOW, released_until=until)
    assert not gpu.expire_released(until)
    assert gpu.expire_released(until + timedelta(microseconds=1))
    assert gpu.state is ID and gpu.released_until is None
    assert not gpu.expire_released(until)


@pytest.mark.parametrize(
    ("readings", "state"),
    [
        ((Reading(),) * 5, ID),
        ((Reading(),) * 4, U),
        ((Reading(),) * 4 + (Reading(free=None),), U),
        ((Reading(),) * 4 + (Reading(free=GIB),), U),
    ],
    ids=["stable", "short", "unmeasured", "jitter"],
)
def test_unknown_becomes_idle_only_by_measurement(readings, state: GpuState) -> None:
    gpu = GpuStateMachine()
    gpu.note_measurement(window(*readings), AdmissionThresholds(), NOW)
    assert gpu.state is state


def test_a_measurement_never_clears_a_fault() -> None:
    gpu = machine(F)
    gpu.note_measurement(window(), AdmissionThresholds(), NOW)
    assert gpu.state is F


def test_only_an_explicit_clear_leaves_a_fault() -> None:
    gpu = machine(F)
    gpu.clear_fault(NOW)
    assert gpu.state is U
    with pytest.raises(IllegalGpuTransition):
        gpu.clear_fault(NOW)


@pytest.mark.parametrize(("state", "previous"), [(ID, ID), (L, U), (L, F)])
def test_revert_lease_only_from_leased_to_an_admissible_state(
    state: GpuState, previous: GpuState
) -> None:
    gpu = machine(state)
    with pytest.raises(IllegalGpuTransition):
        gpu.revert_lease(previous, released_since=None, released_until=None, at=NOW)
    assert gpu.state is state
