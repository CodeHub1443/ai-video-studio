"""Probes. The real readers are constructed and never allowed to reach NVML or Win32 (A5 is not granted):
every read below goes through an injected fake."""

from __future__ import annotations

import ctypes
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from tests.fakes.clock import FakeClock
from tests.resources.fakes import ScriptedProbe

from studio.resources.probe import (
    GIB,
    MIB,
    GpuMemory,
    NvmlVramReader,
    PerformanceInformation,
    PsutilRamReader,
    ResourceProbe,
    SystemProbe,
    Win32CommitReader,
    gb_to_bytes,
    mb_to_bytes,
)


class _Tripwire:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"NVML was touched: {name}")


def test_units_are_binary_and_round_up() -> None:
    assert gb_to_bytes(1) == GIB
    assert gb_to_bytes(0.3) == 322122548  # 0.3 GiB = 322122547.2 bytes
    assert mb_to_bytes(400) == 400 * MIB


def test_constructing_the_real_probe_touches_nothing(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "pynvml", _Tripwire())
    probe = SystemProbe(clock)
    assert isinstance(probe, ResourceProbe)
    reader = NvmlVramReader()
    reader.close()  # never initialised: nothing to shut down


def test_scripted_probe_satisfies_the_protocol(clock: FakeClock) -> None:
    assert isinstance(ScriptedProbe(clock), ResourceProbe)


class _FakeNvml:
    def __init__(self, *, broken_device: int | None = None, init_error: bool = False) -> None:
        self.broken_device = broken_device
        self.init_error = init_error
        self.inits = 0
        self.shutdowns = 0

    def nvmlInit(self) -> None:
        if self.init_error:
            raise RuntimeError("no driver")
        self.inits += 1

    def nvmlShutdown(self) -> None:
        self.shutdowns += 1

    def nvmlDeviceGetCount(self) -> int:
        return 2

    def nvmlDeviceGetHandleByIndex(self, index: int) -> int:
        return index

    def nvmlDeviceGetMemoryInfo(self, handle: int) -> SimpleNamespace:
        if handle == self.broken_device:
            raise RuntimeError("device lost")
        return SimpleNamespace(free=(handle + 1) * GIB, total=6 * GIB)


def test_nvml_reader_reports_each_gpu_and_initialises_once() -> None:
    library = _FakeNvml()
    reader = NvmlVramReader(lambda: library)
    expected = (
        GpuMemory(index=0, free_bytes=GIB, total_bytes=6 * GIB),
        GpuMemory(index=1, free_bytes=2 * GIB, total_bytes=6 * GIB),
    )
    assert reader.read() == expected
    assert reader.read() == expected
    assert library.inits == 1
    reader.close()
    assert library.shutdowns == 1


def test_a_failing_gpu_is_unknown() -> None:
    reader = NvmlVramReader(lambda: _FakeNvml(broken_device=1))
    assert reader.read()[1] == GpuMemory(index=1, free_bytes=None, total_bytes=None)


def test_nvml_that_does_not_answer_reports_no_gpu() -> None:
    assert NvmlVramReader(lambda: _FakeNvml(init_error=True)).read() == ()


def test_ram_reader() -> None:
    assert PsutilRamReader(lambda: SimpleNamespace(available=123)).read() == 123

    def broken() -> Any:
        raise OSError("no")

    assert PsutilRamReader(broken).read() is None


def _fill(total: int, limit: int, page: int, ok: bool = True) -> Any:
    def call(info: PerformanceInformation) -> bool:
        assert info.cb == ctypes.sizeof(PerformanceInformation)
        info.CommitTotal, info.CommitLimit, info.PageSize = total, limit, page
        return ok

    return call


def test_commit_is_limit_minus_total_in_bytes() -> None:
    assert Win32CommitReader(_fill(total=1000, limit=3000, page=4096)).read() == 2000 * 4096


@pytest.mark.parametrize(
    "call",
    [_fill(1, 2, 4096, ok=False), _fill(1, 2, 0), _fill(0, 0, 4096)],
    ids=["call_failed", "no_page_size", "no_limit"],
)
def test_commit_is_unknown_when_the_call_is_unusable(call: Any) -> None:
    assert Win32CommitReader(call).read() is None


def test_system_probe_combines_the_readers(clock: FakeClock) -> None:
    class Reader:
        def __init__(self, value: Any) -> None:
            self.value = value

        def read(self) -> Any:
            return self.value

    gpu = GpuMemory(index=0, free_bytes=GIB, total_bytes=6 * GIB)
    sample = SystemProbe(clock, Reader((gpu,)), Reader(7), Reader(None)).sample()
    assert sample.at == clock.peek()
    assert sample.gpu(0) == gpu
    assert sample.gpu(1) is None
    assert sample.free_vram(1) is None
    assert (sample.ram_available_bytes, sample.commit_available_bytes) == (7, None)
