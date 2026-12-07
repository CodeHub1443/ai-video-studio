"""When does the GPU count as returned? By the registry's ``EngineSpec.kind`` (design section 6, Q-26).

* PROCESS (LTX): no live process, VRAM back within ``return_vram_tolerance_mb`` of the pre-lease baseline by
  ``return_vram_deadline_s``, and available RAM back by ``return_ram_deadline_s``. Otherwise GPU_FAULT and the
  job object is closed.
* SERVICE (ComfyUI): the studio prompt has left the queue and S1 is stable within ``return_vram_deadline_s``.
  Otherwise ``return_unverified`` and GPU_UNKNOWN, never GPU_FAULT.
* TOOL: never holds a lease.

The RAM rule is provisional (ruling R-58): returned when available RAM is at least the pre-lease minimum minus
``ram_reserve_gb``. RAM is shared with desktop programs, so the small VRAM tolerance would raise false faults.
A dedicated threshold is to be added to the hardware profile later (T-53).

The ``await_*`` functions only measure and wait (and close the job object on a fault); ``finish_return``
records the result.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

from studio.config.hardware import AdmissionThresholds
from studio.domain.canonical import ParamMap, freeze_params
from studio.persistence.clock import Clock
from studio.persistence.db import Tx
from studio.persistence.vocab import ReleaseReason
from studio.registry.schema import EngineKind, EngineSpec
from studio.resources.admission import WindowSummary, summarize
from studio.resources.gpu import GpuState, GpuStateMachine
from studio.resources.handoff import ComfyGpuService
from studio.resources.lease import LeaseFacts, LeaseManager, LeaseNotAllowed
from studio.resources.probe import (
    ResourceProbe,
    ResourceSample,
    Sleeper,
    gb_to_bytes,
    mb_to_bytes,
)


@runtime_checkable
class ProcessTree(Protocol):
    """The studio-owned process tree of one run (the Windows job object). S7 implements it."""

    def has_live_process(self) -> bool | None:
        """``None`` when it cannot be told, which counts as live."""
        ...

    def close_job_object(self) -> bool:
        """Close the job object (kill-on-close). True when the request was made."""
        ...


class ReturnStatus(StrEnum):
    RETURNED = "returned"
    RETURN_UNVERIFIED = "return_unverified"
    RETURN_FAULT = "return_fault"


_REASON_FOR = {
    ReturnStatus.RETURNED: ReleaseReason.RETURNED,
    ReturnStatus.RETURN_UNVERIFIED: ReleaseReason.RETURN_UNVERIFIED,
    ReturnStatus.RETURN_FAULT: ReleaseReason.RETURN_FAULT,
}


@dataclass(frozen=True, kw_only=True)
class ReturnOutcome:
    kind: EngineKind
    status: ReturnStatus
    reasons: tuple[str, ...]  # why it did not return; empty when it did
    ended_at: datetime
    finished_at: datetime
    return_snapshot: ParamMap | None
    last_sample: ResourceSample | None = None
    baseline: WindowSummary | None = None
    job_object_close_requested: bool = False


def _sample_snapshot(sample: ResourceSample, gpu_index: int) -> ParamMap:
    return freeze_params(
        {
            "gpu_index": gpu_index,
            "at": sample.at.isoformat(),
            "vram_free_bytes": sample.free_vram(gpu_index),
            "ram_available_bytes": sample.ram_available_bytes,
            "commit_available_bytes": sample.commit_available_bytes,
        },
        "return_sample",
    )


def await_process_return(
    *,
    tree: ProcessTree,
    probe: ResourceProbe,
    sleeper: Sleeper,
    clock: Clock,
    thresholds: AdmissionThresholds,
    baseline: WindowSummary,
    ended_at: datetime,
) -> ReturnOutcome:
    """A memory reading counts only once no process of the run is alive, and only up to its deadline."""
    if baseline.vram_free_min is None or baseline.ram_min is None:
        raise ValueError("the pre-lease baseline must hold VRAM and RAM")
    gpu_index = baseline.gpu_index
    vram_floor = baseline.vram_free_min - mb_to_bytes(thresholds.return_vram_tolerance_mb)
    ram_floor = baseline.ram_min - gb_to_bytes(thresholds.ram_reserve_gb)  # R-58, provisional
    vram_deadline = ended_at + timedelta(seconds=thresholds.return_vram_deadline_s)
    ram_deadline = ended_at + timedelta(seconds=thresholds.return_ram_deadline_s)
    vram_back = ram_back = False
    while True:
        gone = tree.has_live_process() is False
        sample = probe.sample()
        now = clock.now()
        if not gone:
            vram_back = ram_back = False
        else:
            free = sample.free_vram(gpu_index)
            if free is not None and free >= vram_floor and now <= vram_deadline:
                vram_back = True
            ram = sample.ram_available_bytes
            if ram is not None and ram >= ram_floor and now <= ram_deadline:
                ram_back = True
        returned = gone and vram_back and ram_back
        missed = (not vram_back and now >= vram_deadline) or (not ram_back and now >= ram_deadline)
        if returned or missed:
            break
        sleeper.sleep(thresholds.window_interval_s)

    reasons: list[str] = []
    closed = False
    if not returned:
        if not gone:
            reasons.append("process_alive")
        if not vram_back:
            reasons.append("vram_not_returned")
        if not ram_back:
            reasons.append("ram_not_returned")
        try:
            closed = tree.close_job_object()
        except OSError:
            closed = False  # the fault stands; the outcome says no close was made
    return ReturnOutcome(
        kind=EngineKind.PROCESS,
        status=ReturnStatus.RETURNED if returned else ReturnStatus.RETURN_FAULT,
        reasons=tuple(reasons),
        ended_at=ended_at,
        finished_at=now,
        return_snapshot=_sample_snapshot(sample, gpu_index),
        last_sample=sample,
        baseline=baseline,
        job_object_close_requested=closed,
    )


def await_service_return(
    *,
    service: ComfyGpuService,
    probe: ResourceProbe,
    sleeper: Sleeper,
    clock: Clock,
    thresholds: AdmissionThresholds,
    prompt_id: str,
    ended_at: datetime,
    gpu_index: int = 0,
) -> ReturnOutcome:
    """No "back to the pre-lease value": ComfyUI keeps its models resident. The stable window is the result."""
    deadline = ended_at + timedelta(seconds=thresholds.return_vram_deadline_s)
    window: deque[ResourceSample] = deque(maxlen=thresholds.window_samples)
    last: ResourceSample | None = None
    while True:
        queue = service.queue_snapshot()
        interval = thresholds.queue_poll_interval_s
        if queue is None:
            reason = "queue_unknown"
            window.clear()
        elif queue.contains(prompt_id):
            reason = "prompt_still_queued"
            window.clear()
        else:
            last = probe.sample()
            interval = thresholds.window_interval_s
            if last.free_vram(gpu_index) is None:
                reason = "vram_unmeasured"
                window.clear()
            else:
                reason = "vram_unstable"
                window.append(last)
        now = clock.now()
        summary = summarize(tuple(window), gpu_index)
        returned = (
            summary.vram_complete(thresholds) and summary.stable(thresholds) and now <= deadline
        )
        if returned or now >= deadline:
            return ReturnOutcome(
                kind=EngineKind.SERVICE,
                status=ReturnStatus.RETURNED if returned else ReturnStatus.RETURN_UNVERIFIED,
                reasons=() if returned else (reason,),
                ended_at=ended_at,
                finished_at=now,
                return_snapshot=summary.to_snapshot() if returned else None,
                last_sample=last,
            )
        sleeper.sleep(interval)


def await_return(
    engine: EngineSpec,
    *,
    probe: ResourceProbe,
    sleeper: Sleeper,
    clock: Clock,
    thresholds: AdmissionThresholds,
    ended_at: datetime,
    gpu_index: int = 0,
    tree: ProcessTree | None = None,
    baseline: WindowSummary | None = None,
    service: ComfyGpuService | None = None,
    prompt_id: str | None = None,
) -> ReturnOutcome:
    """Pick the return condition from the registry's engine kind."""
    if engine.kind is EngineKind.PROCESS:
        if tree is None or baseline is None or baseline.gpu_index != gpu_index:
            raise ValueError("a process engine needs its process tree and the baseline of this GPU")
        return await_process_return(
            tree=tree,
            probe=probe,
            sleeper=sleeper,
            clock=clock,
            thresholds=thresholds,
            baseline=baseline,
            ended_at=ended_at,
        )
    if engine.kind is EngineKind.SERVICE:
        if service is None or prompt_id is None:
            raise ValueError("a service engine needs its service and the studio prompt id")
        return await_service_return(
            service=service,
            probe=probe,
            sleeper=sleeper,
            clock=clock,
            thresholds=thresholds,
            prompt_id=prompt_id,
            ended_at=ended_at,
            gpu_index=gpu_index,
        )
    raise LeaseNotAllowed("a tool never holds a GPU lease, so it has nothing to return")


def begin_return(gpu: GpuStateMachine, at: datetime) -> None:
    """The engine finished (or must be treated as having run): LEASED -> RETURNING."""
    gpu.transition(GpuState.GPU_RETURNING, reason="engine_ended", at=at)


def finish_return(
    tx: Tx, manager: LeaseManager, *, gpu: GpuStateMachine, lease_id: str, outcome: ReturnOutcome
) -> LeaseFacts:
    """Release the lease with the reason of the outcome: returned -> IDLE, unverified -> UNKNOWN,
    fault -> FAULT."""
    return manager.release(
        tx,
        gpu=gpu,
        lease_id=lease_id,
        reason=_REASON_FOR[outcome.status],
        return_snapshot=outcome.return_snapshot,
    )
