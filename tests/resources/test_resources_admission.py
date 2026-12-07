"""Admission at and around every threshold (design section 6, ADR-0007, ADR-0009)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st
from tests.fakes.clock import FakeClock
from tests.resources.fakes import (
    SHIPPED,
    FakeSleeper,
    Reading,
    ScriptedProbe,
    engine_spec,
    window,
)

from studio.config.hardware import AdmissionThresholds
from studio.domain.recovery import AdmissionRefusal
from studio.registry.loader import load_registry
from studio.registry.schema import EngineKind, GpuClass
from studio.resources.admission import (
    AdmissionNeed,
    Verdict,
    collect_window,
    context_term_bytes,
    decide,
    summarize,
)
from studio.resources.probe import GIB, MIB, gb_to_bytes

T = AdmissionThresholds()
MARGIN = gb_to_bytes(0.3)
CONTEXT = 400 * MIB
JITTER = 128 * MIB


def need(**over: object) -> AdmissionNeed:
    base = AdmissionNeed(
        engine_kind=EngineKind.PROCESS,
        gpu=GpuClass.EXCLUSIVE,
        vram_gb=3.0,
        ram_gb=8.0,
        commit_gb=10.0,
    )
    return replace(base, **over)  # type: ignore[arg-type]


def uniform(**values: int | None):
    return window(*(Reading(**values),) * 5)


@pytest.mark.parametrize(
    ("over", "context"),
    [
        ({}, CONTEXT),
        ({"estimate_includes_context": False}, CONTEXT),
        ({"estimate_includes_context": True}, 0),
        ({"engine_kind": EngineKind.SERVICE}, 0),
    ],
)
def test_vram_threshold_with_each_context_term(over: dict, context: int) -> None:
    n = need(**over)
    required = 3 * GIB + context + MARGIN
    assert context_term_bytes(n, T) == context
    at = decide(n, uniform(free=required), T)
    assert at.verdict is Verdict.ADMIT and at.reasons == ()
    assert at.numbers.vram_required == required
    assert at.numbers.vram_free_min == required
    below = decide(n, uniform(free=required - 1), T)
    assert (below.verdict, below.reasons) == (Verdict.WAIT, ("vram_insufficient",))
    assert decide(n, uniform(free=required + 1), T).verdict is Verdict.ADMIT


def test_the_window_minimum_decides() -> None:
    required = 3 * GIB + CONTEXT + MARGIN
    readings = [Reading(free=required)] * 4 + [Reading(free=required - 1)]
    assert decide(need(), window(*readings), T).reasons == ("vram_insufficient",)


@pytest.mark.parametrize(("jitter", "ok"), [(0, True), (JITTER, True), (JITTER + 1, False)])
def test_jitter_bound(jitter: int, ok: bool) -> None:
    readings = [Reading(free=5 * GIB)] * 4 + [Reading(free=5 * GIB + jitter)]
    decision = decide(need(), window(*readings), T)
    assert decision.verdict is (Verdict.ADMIT if ok else Verdict.WAIT)
    assert decision.reasons == (() if ok else ("vram_jitter",))
    assert decision.numbers.vram_jitter == jitter
    assert decision.numbers.vram_jitter_limit == JITTER


@pytest.mark.parametrize(
    ("field", "required", "code"),
    [("ram", (8 + 4) * GIB, "ram_insufficient"), ("commit", (10 + 2) * GIB, "commit_insufficient")],
)
def test_ram_and_commit_reserves(field: str, required: int, code: str) -> None:
    assert decide(need(), uniform(**{field: required}), T).verdict is Verdict.ADMIT
    below = decide(need(), uniform(**{field: required - 1}), T)
    assert (below.verdict, below.reasons) == (Verdict.WAIT, (code,))


@pytest.mark.parametrize(
    ("field", "code"),
    [("free", "vram_unmeasured"), ("ram", "ram_unmeasured"), ("commit", "commit_unmeasured")],
)
def test_one_unknown_sample_means_wait(field: str, code: str) -> None:
    readings = [Reading()] * 4 + [Reading(**{field: None})]
    decision = decide(need(), window(*readings), T)
    assert (decision.verdict, decision.reasons) == (Verdict.WAIT, (code,))
    assert decision.refusal is None


def test_a_missing_gpu_means_wait() -> None:
    summary = summarize([ScriptedProbe(FakeClock()).sample()] * 5, gpu_index=1)
    assert "vram_unmeasured" in decide(need(), summary, T).reasons


@pytest.mark.parametrize("window_", [None, window(*(Reading(),) * 4)], ids=["none", "short"])
def test_an_incomplete_window_means_wait(window_) -> None:
    decision = decide(need(), window_, T)
    assert (decision.verdict, decision.reasons) == (Verdict.WAIT, ("window_incomplete",))


@pytest.mark.parametrize("field", ["vram_gb", "ram_gb", "commit_gb"])
def test_an_unknown_requirement_is_refused(field: str) -> None:
    plenty = uniform(free=100 * GIB, ram=500 * GIB, commit=500 * GIB)
    decision = decide(need(**{field: None}), plenty, T)
    assert decision.verdict is Verdict.REFUSE
    assert decision.refusal is AdmissionRefusal.UNKNOWN_REQUIREMENT
    assert decision.reasons == (f"{field.removesuffix('_gb')}_unknown",)


optional_gb = st.one_of(st.none(), st.floats(min_value=0, max_value=64))
optional_bytes = st.one_of(st.none(), st.integers(min_value=0, max_value=2**50))


@given(optional_gb, optional_gb, optional_gb, optional_bytes, optional_bytes, optional_bytes)
def test_unknown_never_admits(vram, ram, commit, free, ram_free, commit_free) -> None:
    decision = decide(
        need(vram_gb=vram, ram_gb=ram, commit_gb=commit),
        uniform(free=free, ram=ram_free, commit=commit_free),
        T,
    )
    if None in (vram, ram, commit):
        assert decision.verdict is Verdict.REFUSE
    elif None in (free, ram_free, commit_free):
        assert decision.verdict is Verdict.WAIT


def test_a_job_without_gpu_ignores_vram_but_not_memory() -> None:
    n = need(engine_kind=EngineKind.TOOL, gpu=GpuClass.NONE, vram_gb=None)
    assert not n.lease_required
    assert decide(n, uniform(free=None), T).verdict is Verdict.ADMIT
    assert decide(n, uniform(free=None, ram=0), T).reasons == ("ram_insufficient",)


def test_a_tool_that_asks_for_the_gpu_is_refused() -> None:
    n = need(engine_kind=EngineKind.TOOL, gpu=GpuClass.MEDIA)
    assert not n.lease_required
    decision = decide(n, uniform(), T)
    assert (decision.verdict, decision.reasons) == (Verdict.REFUSE, ("tool_gpu",))


def test_need_comes_from_the_registry() -> None:
    registry = load_registry(SHIPPED)
    binding = registry.bindings["comfyui.z_image_turbo.t2i"]
    n = AdmissionNeed.from_registry(binding, engine_spec("comfyui"))
    assert n.engine_kind is EngineKind.SERVICE
    assert n.vram_gb == binding.resources.vram_gb.value
    assert n.lease_required
    with pytest.raises(ValueError, match="does not belong"):
        AdmissionNeed.from_registry(binding, engine_spec("ltx_streaming"))


def test_collect_window_samples_and_sleeps(clock: FakeClock, sleeper: FakeSleeper) -> None:
    probe = ScriptedProbe(clock)
    samples = collect_window(probe, sleeper, T)
    assert probe.count == 5
    assert sleeper.sleeps == [1.0] * 4
    summary = summarize(samples)
    assert summary.first_at is not None and summary.last_at is not None
    assert (summary.last_at - summary.first_at).total_seconds() == 4


def test_the_snapshot_holds_the_window_numbers() -> None:
    snapshot = uniform(free=GIB, ram=2 * GIB, commit=None).to_snapshot()
    assert snapshot["vram_free_min_bytes"] == GIB
    assert snapshot["ram_available_min_bytes"] == 2 * GIB
    assert snapshot["commit_available_min_bytes"] is None
    assert snapshot["samples"] == 5


def test_an_empty_window_has_no_numbers() -> None:
    summary = summarize([])
    assert summary.samples == 0
    assert summary.vram_free_min is None and summary.first_at is None
    assert summary.to_snapshot()["first_at"] is None
