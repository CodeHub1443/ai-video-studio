"""Dynamic admission (ADR-0007, design section 6): may this job start now?

``decide`` is pure. It admits iff, over a window of ``window_samples`` samples ``window_interval_s`` apart
(timestamps strictly increasing, every gap at least ``MIN_GAP_FRACTION`` of the interval):

    S1.free_min >= need_vram + new_context_term + vram_margin   and   S1.max - S1.min <= vram_jitter_mb
    RAM.min     >= ram_gb    + ram_reserve_gb
    commit.min  >= commit_gb + commit_reserve_gb

An unknown measurement means WAIT. An unknown requirement means REFUSE (ADR-0009, "To ADR-0007" item 1).
Contexts of processes already running are never added: NVML free memory already reflects them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from itertools import pairwise

from studio.config.hardware import AdmissionThresholds
from studio.domain.canonical import ParamMap, freeze_params
from studio.domain.recovery import AdmissionRefusal
from studio.registry.schema import BindingSpec, EngineKind, EngineSpec, GpuClass
from studio.resources.probe import (
    ResourceProbe,
    ResourceSample,
    Sleeper,
    gb_to_bytes,
    mb_to_bytes,
)

# Both are provisional (ruling R-71), like every admission threshold.
MIN_GAP_FRACTION = 0.9  # of window_interval_s: the smallest gap between two samples of a window
MAX_WINDOW_AGE_INTERVALS = 2.0  # of window_interval_s: the oldest last sample a lease accepts


class Verdict(StrEnum):
    ADMIT = "admit"
    WAIT = "wait"
    REFUSE = "refuse"


@dataclass(frozen=True, kw_only=True)
class AdmissionNeed:
    """What a binding declares. ``None`` means unknown."""

    engine_kind: EngineKind
    gpu: GpuClass
    vram_gb: float | None
    ram_gb: float | None
    commit_gb: float | None
    estimate_includes_context: bool | None = None

    @classmethod
    def from_registry(cls, binding: BindingSpec, engine: EngineSpec) -> AdmissionNeed:
        """The engine kind is the registry's ``EngineSpec.kind``, never the adapter's word."""
        if binding.engine != engine.id:
            raise ValueError(f"binding {binding.id!r} does not belong to engine {engine.id!r}")
        resources = binding.resources
        return cls(
            engine_kind=engine.kind,
            gpu=resources.gpu,
            vram_gb=resources.vram_gb.value,
            ram_gb=resources.ram_gb.value,
            commit_gb=resources.commit_gb.value,
            estimate_includes_context=resources.estimate_includes_context,
        )

    @property
    def uses_gpu(self) -> bool:
        return self.gpu is not GpuClass.NONE

    @property
    def lease_required(self) -> bool:
        """A TOOL never holds a lease."""
        return self.uses_gpu and self.engine_kind is not EngineKind.TOOL


def context_term_bytes(need: AdmissionNeed, thresholds: AdmissionThresholds) -> int:
    """``new_context_term``: the same rule as ``studio.registry.compat._evaluate``."""
    resident = need.engine_kind is EngineKind.SERVICE
    if resident or need.estimate_includes_context is True:
        return 0
    return mb_to_bytes(thresholds.default_cuda_context_mb)


@dataclass(frozen=True, kw_only=True)
class WindowSummary:
    """A sample window for one GPU. A minimum or maximum is ``None`` when ANY sample lacked the value."""

    gpu_index: int
    samples: int
    first_at: datetime | None
    last_at: datetime | None
    vram_free_min: int | None
    vram_free_max: int | None
    vram_total: int | None
    ram_min: int | None
    commit_min: int | None
    min_gap_s: float | None  # smallest step between consecutive samples; None below two samples

    def spaced(self, interval_s: float) -> bool:
        return self.min_gap_s is not None and self.min_gap_s >= MIN_GAP_FRACTION * interval_s

    def vram_complete(self, thresholds: AdmissionThresholds) -> bool:
        return self.samples >= thresholds.window_samples and self.vram_free_min is not None

    def complete(self, thresholds: AdmissionThresholds) -> bool:
        return (
            self.vram_complete(thresholds)
            and self.ram_min is not None
            and self.commit_min is not None
        )

    @property
    def jitter(self) -> int | None:
        if self.vram_free_min is None or self.vram_free_max is None:
            return None
        return self.vram_free_max - self.vram_free_min

    def stable(self, thresholds: AdmissionThresholds) -> bool:
        jitter = self.jitter
        return jitter is not None and jitter <= mb_to_bytes(thresholds.vram_jitter_mb)

    def to_snapshot(self) -> ParamMap:
        """The form stored in ``gpu_leases`` snapshots."""
        return freeze_params(
            {
                "gpu_index": self.gpu_index,
                "samples": self.samples,
                "first_at": None if self.first_at is None else self.first_at.isoformat(),
                "last_at": None if self.last_at is None else self.last_at.isoformat(),
                "vram_free_min_bytes": self.vram_free_min,
                "vram_free_max_bytes": self.vram_free_max,
                "vram_total_bytes": self.vram_total,
                "ram_available_min_bytes": self.ram_min,
                "commit_available_min_bytes": self.commit_min,
            },
            "window",
        )


def collect_window(
    probe: ResourceProbe, sleeper: Sleeper, thresholds: AdmissionThresholds
) -> tuple[ResourceSample, ...]:
    samples: list[ResourceSample] = []
    for number in range(thresholds.window_samples):
        if number:
            sleeper.sleep(thresholds.window_interval_s)
        samples.append(probe.sample())
    return tuple(samples)


def _all_known(values: Sequence[int | None]) -> list[int]:
    """The values when every one is known, otherwise nothing."""
    known = [v for v in values if v is not None]
    return known if len(known) == len(values) else []


def summarize(samples: Sequence[ResourceSample], gpu_index: int = 0) -> WindowSummary:
    free = _all_known([s.free_vram(gpu_index) for s in samples])
    ram = _all_known([s.ram_available_bytes for s in samples])
    commit = _all_known([s.commit_available_bytes for s in samples])
    last_gpu = samples[-1].gpu(gpu_index) if samples else None
    return WindowSummary(
        gpu_index=gpu_index,
        samples=len(samples),
        first_at=samples[0].at if samples else None,
        last_at=samples[-1].at if samples else None,
        vram_free_min=min(free, default=None),
        vram_free_max=max(free, default=None),
        vram_total=None if last_gpu is None else last_gpu.total_bytes,
        ram_min=min(ram, default=None),
        commit_min=min(commit, default=None),
        min_gap_s=min(((b.at - a.at).total_seconds() for a, b in pairwise(samples)), default=None),
    )


@dataclass(frozen=True, kw_only=True)
class AdmissionNumbers:
    """The numbers a decision used, in bytes. ``None``: unknown, or not applicable."""

    vram_need: int | None
    context_term: int | None
    vram_margin: int | None
    vram_required: int | None
    vram_free_min: int | None
    vram_jitter: int | None
    vram_jitter_limit: int
    ram_required: int | None
    ram_available: int | None
    commit_required: int | None
    commit_available: int | None
    window_samples: int
    window_interval_s: float


@dataclass(frozen=True, kw_only=True)
class AdmissionDecision:
    verdict: Verdict
    reasons: tuple[str, ...]
    need: AdmissionNeed
    window: WindowSummary | None
    numbers: AdmissionNumbers
    refusal: AdmissionRefusal | None = None


def _numbers(
    need: AdmissionNeed, window: WindowSummary | None, thresholds: AdmissionThresholds
) -> AdmissionNumbers:
    vram_need = context = margin = required = None
    if need.uses_gpu:
        context = context_term_bytes(need, thresholds)
        margin = gb_to_bytes(thresholds.vram_margin_gb)
        if need.vram_gb is not None:
            vram_need = gb_to_bytes(need.vram_gb)
            required = vram_need + context + margin
    ram = commit = None
    if need.ram_gb is not None:
        ram = gb_to_bytes(need.ram_gb) + gb_to_bytes(thresholds.ram_reserve_gb)
    if need.commit_gb is not None:
        commit = gb_to_bytes(need.commit_gb) + gb_to_bytes(thresholds.commit_reserve_gb)
    return AdmissionNumbers(
        vram_need=vram_need,
        context_term=context,
        vram_margin=margin,
        vram_required=required,
        vram_free_min=None if window is None else window.vram_free_min,
        vram_jitter=None if window is None else window.jitter,
        vram_jitter_limit=mb_to_bytes(thresholds.vram_jitter_mb),
        ram_required=ram,
        ram_available=None if window is None else window.ram_min,
        commit_required=commit,
        commit_available=None if window is None else window.commit_min,
        window_samples=thresholds.window_samples,
        window_interval_s=thresholds.window_interval_s,
    )


def _wait_reasons(
    need: AdmissionNeed,
    window: WindowSummary,
    thresholds: AdmissionThresholds,
    numbers: AdmissionNumbers,
) -> list[str]:
    reasons: list[str] = []
    if window.samples < thresholds.window_samples:
        reasons.append("window_incomplete")
    if window.samples >= 2 and not window.spaced(thresholds.window_interval_s):
        reasons.append("window_spacing")
    if need.uses_gpu:
        if window.vram_free_min is None:
            reasons.append("vram_unmeasured")
        else:
            if not window.stable(thresholds):
                reasons.append("vram_jitter")
            assert numbers.vram_required is not None
            if window.vram_free_min < numbers.vram_required:
                reasons.append("vram_insufficient")
    for label, available, required in (
        ("ram", window.ram_min, numbers.ram_required),
        ("commit", window.commit_min, numbers.commit_required),
    ):
        assert required is not None
        if available is None:
            reasons.append(f"{label}_unmeasured")
        elif available < required:
            reasons.append(f"{label}_insufficient")
    return reasons


def decide(
    need: AdmissionNeed, window: WindowSummary | None, thresholds: AdmissionThresholds
) -> AdmissionDecision:
    numbers = _numbers(need, window, thresholds)

    def result(
        verdict: Verdict, reasons: Sequence[str], refusal: AdmissionRefusal | None = None
    ) -> AdmissionDecision:
        return AdmissionDecision(
            verdict=verdict,
            reasons=tuple(reasons),
            need=need,
            window=window,
            numbers=numbers,
            refusal=refusal,
        )

    unknown = [
        f"{label}_unknown"
        for label, value, relevant in (
            ("vram", need.vram_gb, need.uses_gpu),
            ("ram", need.ram_gb, True),
            ("commit", need.commit_gb, True),
        )
        if relevant and value is None
    ]
    if unknown:
        return result(Verdict.REFUSE, unknown, AdmissionRefusal.UNKNOWN_REQUIREMENT)
    if need.uses_gpu and need.engine_kind is EngineKind.TOOL:
        # A TOOL never holds a lease, so GPU work declared for one cannot be admitted (fail closed).
        return result(Verdict.REFUSE, ["tool_gpu"])
    if window is None:
        return result(Verdict.WAIT, ["window_incomplete"])
    reasons = _wait_reasons(need, window, thresholds, numbers)
    return result(Verdict.WAIT if reasons else Verdict.ADMIT, reasons)
