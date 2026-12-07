"""Handing the GPU from the resident ComfyUI to an LTX run (design section 6 steps 1-4).

ComfyUI is externally managed (ADR-0002): the studio asks it to unload and verifies by measurement. It is never
stopped, and ``ComfyGpuService`` offers no way to stop it. S6 implements the protocol.
"""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

from studio.config.hardware import AdmissionThresholds
from studio.engines.base import ResidentService
from studio.persistence.clock import Clock
from studio.resources.gpu import GpuState, GpuStateMachine, IllegalGpuTransition
from studio.resources.probe import Sleeper, mb_to_bytes


@dataclass(frozen=True, kw_only=True)
class QueueSnapshot:
    """Prompt ids of ``GET /queue``."""

    running: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()

    def contains(self, prompt_id: str) -> bool:
        return prompt_id in self.running or prompt_id in self.pending

    def foreign(self, own_prompt_ids: Set[str]) -> tuple[str, ...]:
        return tuple(p for p in (*self.running, *self.pending) if p not in own_prompt_ids)


@runtime_checkable
class ComfyGpuService(ResidentService, Protocol):
    """What resources need from ComfyUI. No method raises for an unreachable or unreadable service.

    * ``reachable()`` (from ``ResidentService``).
    * ``request_release()`` (from ``ResidentService``): ``POST /free {unload_models, free_memory}``; True when
      the request was accepted.
    """

    def queue_snapshot(self) -> QueueSnapshot | None:
        """``GET /queue``; ``None`` when it could not be read."""
        ...

    def torch_vram_total_bytes(self) -> int | None:
        """S2: ``torch_vram_total`` of ``GET /system_stats`` for the studio's GPU; ``None`` when unknown."""
        ...


class HandOffOutcome(StrEnum):
    RELEASED = "released"
    NOT_REACHABLE = "not_reachable"  # nothing to release
    BLOCKED_EXTERNAL = "blocked_external"  # wait and tell the operator
    QUEUE_UNKNOWN = "queue_unknown"  # wait
    RELEASE_REFUSED = "release_refused"  # wait
    RELEASE_TIMEOUT = "release_timeout"  # wait and tell the operator


@dataclass(frozen=True, kw_only=True)
class HandOffResult:
    outcome: HandOffOutcome
    foreign_ids: tuple[str, ...] = ()
    s2_bytes: int | None = None
    released_at: datetime | None = None
    valid_until: datetime | None = None
    polls: int = 0


def check_foreign_queue(
    service: ComfyGpuService,
    gpu: GpuStateMachine,
    clock: Clock,
    *,
    own_prompt_ids: Set[str] = frozenset(),
) -> tuple[str, ...] | None:
    """Step 1, also needed before a ComfyUI job: the foreign prompt ids, or ``None`` when ``/queue`` could not
    be read. A foreign item blocks a GPU that is not in use; a clear queue unblocks it. While a studio lease is
    held the items are only reported."""
    snapshot = service.queue_snapshot()
    if snapshot is None:
        return None
    foreign = snapshot.foreign(own_prompt_ids)
    if foreign and gpu.can_transition(GpuState.GPU_BLOCKED_EXTERNAL):
        gpu.transition(GpuState.GPU_BLOCKED_EXTERNAL, reason="foreign_queue", at=clock.now())
    elif not foreign and gpu.state is GpuState.GPU_BLOCKED_EXTERNAL:
        gpu.transition(GpuState.GPU_IDLE, reason="queue_clear", at=clock.now())
    return foreign


_HANDOFF_FROM = frozenset(
    {
        GpuState.GPU_UNKNOWN,
        GpuState.GPU_IDLE,
        GpuState.GPU_RELEASED,
        GpuState.GPU_BLOCKED_EXTERNAL,
    }
)


def release_comfyui(
    service: ComfyGpuService,
    gpu: GpuStateMachine,
    thresholds: AdmissionThresholds,
    clock: Clock,
    sleeper: Sleeper,
    *,
    own_prompt_ids: Set[str] = frozenset(),
) -> HandOffResult:
    """Ask ComfyUI to yield the GPU and verify it. On RELEASED the state is GPU_RELEASED until ``valid_until``;
    the S1 window, the admission and the lease must happen inside that time."""
    if gpu.state not in _HANDOFF_FROM:
        raise IllegalGpuTransition(f"no hand-off from {gpu.state.value}")
    if not service.reachable():
        if gpu.state is GpuState.GPU_BLOCKED_EXTERNAL:
            gpu.transition(GpuState.GPU_UNKNOWN, reason="service_gone", at=clock.now())
        return HandOffResult(outcome=HandOffOutcome.NOT_REACHABLE)

    foreign = check_foreign_queue(service, gpu, clock, own_prompt_ids=own_prompt_ids)
    if foreign is None:
        return HandOffResult(outcome=HandOffOutcome.QUEUE_UNKNOWN)
    if foreign:
        return HandOffResult(outcome=HandOffOutcome.BLOCKED_EXTERNAL, foreign_ids=foreign)

    if not service.request_release():
        return HandOffResult(outcome=HandOffOutcome.RELEASE_REFUSED)
    if gpu.state is GpuState.GPU_RELEASED:
        gpu.transition(GpuState.GPU_IDLE, reason="release_again", at=clock.now())
    gpu.transition(GpuState.GPU_RELEASING, reason="free_requested", at=clock.now())

    limit = mb_to_bytes(thresholds.comfy_reserved_max_mb)
    deadline = clock.now() + timedelta(seconds=thresholds.release_timeout_s)
    polls = 0
    try:
        while True:
            reserved = service.torch_vram_total_bytes()
            now = clock.now()
            polls += 1
            if reserved is not None and reserved <= limit and now <= deadline:
                until = now + timedelta(seconds=thresholds.released_validity_s)
                gpu.transition(
                    GpuState.GPU_RELEASED, reason="s2_released", at=now, released_until=until
                )
                return HandOffResult(
                    outcome=HandOffOutcome.RELEASED,
                    s2_bytes=reserved,
                    released_at=now,
                    valid_until=until,
                    polls=polls,
                )
            if now >= deadline:
                gpu.transition(GpuState.GPU_UNKNOWN, reason="release_timeout", at=now)
                return HandOffResult(
                    outcome=HandOffOutcome.RELEASE_TIMEOUT, s2_bytes=reserved, polls=polls
                )
            sleeper.sleep(thresholds.queue_poll_interval_s)
    except BaseException:
        if gpu.state is GpuState.GPU_RELEASING:
            gpu.transition(GpuState.GPU_UNKNOWN, reason="release_error", at=clock.now())
        raise
