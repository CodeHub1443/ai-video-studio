"""Scripted fakes of the resource boundaries (design section 10): a time series per case, a sleeper that only
moves the fake clock, a ComfyUI service and a process tree. Nothing here touches NVML, ComfyUI or a process.

Each series returns its entries in order and then repeats the last one.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from tests.fakes.clock import DEFAULT_START, FakeClock

from studio.registry.loader import load_registry
from studio.registry.schema import EngineSpec
from studio.resources.admission import WindowSummary, summarize
from studio.resources.handoff import HandOffOutcome, HandOffResult, QueueSnapshot
from studio.resources.probe import GIB, GpuMemory, ResourceSample

SHIPPED = Path(__file__).resolve().parents[2] / "config" / "registry"


def engine_spec(engine_id: str) -> EngineSpec:
    """The shipped registry entry: ``comfyui`` (service), ``ltx_streaming`` (process), ``ffmpeg`` (tool)."""
    return load_registry(SHIPPED).engines[engine_id]


class _Series[T]:
    def __init__(self, values: Sequence[T]) -> None:
        self._values = list(values)

    def next(self) -> T:
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]


@dataclass(frozen=True)
class Reading:
    free: int | None = 5 * GIB
    ram: int | None = 20 * GIB
    commit: int | None = 30 * GIB


def sample(reading: Reading, at: datetime = DEFAULT_START) -> ResourceSample:
    return ResourceSample(
        at=at,
        gpus=(GpuMemory(index=0, free_bytes=reading.free, total_bytes=6 * GIB),),
        ram_available_bytes=reading.ram,
        commit_available_bytes=reading.commit,
    )


def window(*readings: Reading, at: datetime = DEFAULT_START, gap_s: float = 1.0) -> WindowSummary:
    """Five equal default readings unless readings are given, ``gap_s`` apart, the last one at ``at``."""
    values = readings or (Reading(),) * 5
    last = len(values) - 1
    return summarize(
        [sample(r, at - timedelta(seconds=gap_s * (last - i))) for i, r in enumerate(values)]
    )


def unreachable(now: datetime) -> HandOffResult:
    """A NOT_REACHABLE hand-off made just before a default window that ends at ``now``."""
    return HandOffResult(
        outcome=HandOffOutcome.NOT_REACHABLE,
        at=now - timedelta(seconds=4),
        valid_until=now + timedelta(seconds=6),
    )


class FakeSleeper:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance(seconds)


class ScriptedProbe:
    def __init__(self, clock: FakeClock, *readings: Reading) -> None:
        self.clock = clock
        self._series = _Series(readings or (Reading(),))
        self.count = 0

    def sample(self) -> ResourceSample:
        self.count += 1
        return sample(self._series.next(), self.clock.peek())


class TimedProbe:
    """A reading that depends on the seconds elapsed since the probe was made."""

    def __init__(self, clock: FakeClock, reading: Callable[[float], Reading]) -> None:
        self.clock = clock
        self._start = clock.peek()
        self._reading = reading

    def sample(self) -> ResourceSample:
        elapsed = (self.clock.peek() - self._start).total_seconds()
        return sample(self._reading(elapsed), self.clock.peek())


EMPTY_QUEUE = QueueSnapshot()


@dataclass
class FakeComfy:
    is_reachable: bool = True
    queues: Sequence[QueueSnapshot | None] = (EMPTY_QUEUE,)
    reserved: Sequence[int | None] = (0,)
    accepts_release: bool = True
    calls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._queues = _Series(self.queues)
        self._reserved = _Series(self.reserved)

    def reachable(self) -> bool:
        self.calls.append("reachable")
        return self.is_reachable

    def request_release(self) -> bool:
        self.calls.append("request_release")
        return self.accepts_release

    def queue_snapshot(self) -> QueueSnapshot | None:
        self.calls.append("queue_snapshot")
        return self._queues.next()

    def torch_vram_total_bytes(self) -> int | None:
        self.calls.append("torch_vram_total_bytes")
        return self._reserved.next()


class FakeTree:
    def __init__(self, *live: bool | None, close_error: bool = False) -> None:
        self._series = _Series(live or (False,))
        self._close_error = close_error
        self.closed = 0

    def has_live_process(self) -> bool | None:
        return self._series.next()

    def close_job_object(self) -> bool:
        self.closed += 1
        if self._close_error:
            raise OSError("close failed")
        return True


class FakeSetter:
    """Stands in for ``SetThreadExecutionState``: records the flags, returns 0 for failure."""

    def __init__(self, result: int = 1) -> None:
        self.result = result
        self.flags: list[int] = []

    def __call__(self, flags: int) -> int:
        self.flags.append(flags)
        return self.result
