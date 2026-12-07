"""Handing the GPU from the resident ComfyUI to an LTX run (design section 6 steps 1-4).

ComfyUI is externally managed (ADR-0002): the studio asks it to unload and verifies by measurement. It is never
stopped, and ``ComfyGpuService`` offers no way to stop it. S6 implements the protocol.

An unreachable ComfyUI does not mean wait (ruling R-71): there is nothing to ask, the caller proceeds and the S1
window decides whether the GPU is free.

During a hand-off every queued item blocks, the studio's own included: no lease is held then, so a queued studio
prompt is GPU work without a lease.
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


OWN_PROMPT_WITHOUT_LEASE = "own prompt queued without a lease"


class HandOffOutcome(StrEnum):
    RELEASED = "released"
    NOT_REACHABLE = "not_reachable"  # nothing to release: proceed, the S1 window decides
    OWN_PROMPT_QUEUED = "own_prompt_queued"  # only studio prompts, without a lease: wait and report
    BLOCKED_EXTERNAL = "blocked_external"  # wait and tell the operator
    QUEUE_UNKNOWN = "queue_unknown"  # wait
    RELEASE_REFUSED = "release_refused"  # wait
    RELEASE_TIMEOUT = "release_timeout"  # wait and tell the operator


@dataclass(frozen=True, kw_only=True)
class HandOffResult:
    """``at`` and ``valid_until`` are set for the two outcomes a lease may follow, RELEASED and NOT_REACHABLE:
    the S1 window must start no earlier than ``at`` and the lease be taken before ``valid_until``."""

    outcome: HandOffOutcome
    at: datetime | None = None
    own_ids: tuple[str, ...] = ()  # studio prompts found queued
    detail: str | None = None  # text for the operator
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
    """Step 1, also needed before a ComfyUI job: the blocking prompt ids, or ``None`` when ``/queue`` could not
    be read. While a studio lease is held (LEASED, RETURNING) the studio's own prompts are left out and the rest is
    only reported. Otherwise every item counts, own ones included; it blocks the GPU, and a clear queue unblocks
    it."""
    snapshot = service.queue_snapshot()
    if snapshot is None:
        return None
    leased = gpu.state in (GpuState.GPU_LEASED, GpuState.GPU_RETURNING)
    foreign = snapshot.foreign(own_prompt_ids if leased else frozenset())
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
    the S1 window, the admission and the lease must happen inside that time. The same holds for NOT_REACHABLE.
    ``own_prompt_ids`` only names the studio's prompts in the report; it exempts nothing."""
    if gpu.state not in _HANDOFF_FROM:
        raise IllegalGpuTransition(f"no hand-off from {gpu.state.value}")
    if not service.reachable():
        now = clock.now()
        if gpu.state is GpuState.GPU_BLOCKED_EXTERNAL:
            gpu.transition(GpuState.GPU_UNKNOWN, reason="service_gone", at=now)
        gpu.expire_released(now)
        return HandOffResult(
            outcome=HandOffOutcome.NOT_REACHABLE,
            at=now,
            valid_until=now + timedelta(seconds=thresholds.released_validity_s),
        )

    queued = check_foreign_queue(service, gpu, clock)
    if queued is None:
        return HandOffResult(outcome=HandOffOutcome.QUEUE_UNKNOWN)
    if queued:
        own = tuple(p for p in queued if p in own_prompt_ids)
        foreign = tuple(p for p in queued if p not in own_prompt_ids)
        return HandOffResult(
            outcome=HandOffOutcome.BLOCKED_EXTERNAL
            if foreign
            else HandOffOutcome.OWN_PROMPT_QUEUED,
            foreign_ids=foreign,
            own_ids=own,
            detail=OWN_PROMPT_WITHOUT_LEASE if own else None,
        )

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
                    at=now,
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
