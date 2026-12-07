"""Resource sampling: per-GPU VRAM (S1), available RAM and available commit (S4).

Every value is ``None`` when it could not be measured; nothing is guessed (ADR-0007 item 4). All sizes are
integer bytes. A threshold given in GB means GiB and MB means MiB, as ``studio.registry.compat`` does.

The real readers (NVML through nvidia-ml-py, RAM through psutil, commit through Win32 ``GetPerformanceInfo``)
touch nothing until ``read`` is called. Reading them is an engine-adjacent query that needs authorization A5.
**UNVERIFIED** here: NVML device enumeration and the ``GetPerformanceInfo`` commit semantics on this machine.
"""

from __future__ import annotations

import ctypes
import importlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from studio.persistence.clock import Clock

MIB = 1024**2
GIB = 1024**3


def gb_to_bytes(gb: float) -> int:
    """Rounded up: a requirement or reserve is never understated."""
    return math.ceil(gb * GIB)


def mb_to_bytes(mb: int) -> int:
    return mb * MIB


@dataclass(frozen=True, kw_only=True)
class GpuMemory:
    index: int
    free_bytes: int | None
    total_bytes: int | None


@dataclass(frozen=True, kw_only=True)
class ResourceSample:
    at: datetime
    gpus: tuple[GpuMemory, ...]
    ram_available_bytes: int | None
    commit_available_bytes: int | None

    def gpu(self, index: int) -> GpuMemory | None:
        return next((g for g in self.gpus if g.index == index), None)

    def free_vram(self, index: int) -> int | None:
        gpu = self.gpu(index)
        return None if gpu is None else gpu.free_bytes


@runtime_checkable
class ResourceProbe(Protocol):
    def sample(self) -> ResourceSample: ...


class Sleeper(Protocol):
    def sleep(self, seconds: float) -> None: ...


class SystemSleeper:
    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class VramReader(Protocol):
    def read(self) -> tuple[GpuMemory, ...]: ...


class MemoryReader(Protocol):
    def read(self) -> int | None: ...


class NvmlVramReader:
    """NVML device-level memory. ``pynvml`` is imported and initialised on the first ``read``."""

    def __init__(self, load: Callable[[], Any] | None = None) -> None:
        self._load = load or (lambda: importlib.import_module("pynvml"))
        self._nvml: Any = None

    def _library(self) -> Any:
        if self._nvml is None:
            library = self._load()
            library.nvmlInit()
            self._nvml = library
        return self._nvml

    def read(self) -> tuple[GpuMemory, ...]:
        """Empty when NVML does not answer; a device that fails alone reports unknown values."""
        try:
            nvml = self._library()
            count = int(nvml.nvmlDeviceGetCount())
        except Exception:  # noqa: BLE001 - any NVML or import failure means "unknown"
            return ()
        gpus: list[GpuMemory] = []
        for index in range(count):
            try:
                info = nvml.nvmlDeviceGetMemoryInfo(nvml.nvmlDeviceGetHandleByIndex(index))
                gpus.append(
                    GpuMemory(index=index, free_bytes=int(info.free), total_bytes=int(info.total))
                )
            except Exception:  # noqa: BLE001
                gpus.append(GpuMemory(index=index, free_bytes=None, total_bytes=None))
        return tuple(gpus)

    def close(self) -> None:
        if self._nvml is not None:
            library, self._nvml = self._nvml, None
            library.nvmlShutdown()


class PsutilRamReader:
    def __init__(self, virtual_memory: Callable[[], Any] | None = None) -> None:
        self._virtual_memory = virtual_memory

    def read(self) -> int | None:
        try:
            read = self._virtual_memory or importlib.import_module("psutil").virtual_memory
            return int(read().available)
        except Exception:  # noqa: BLE001
            return None


class PerformanceInformation(ctypes.Structure):
    """Win32 ``PERFORMANCE_INFORMATION``; the commit fields are counted in pages."""

    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", ctypes.c_uint32),
        ("ProcessCount", ctypes.c_uint32),
        ("ThreadCount", ctypes.c_uint32),
    ]


def _get_performance_info(info: PerformanceInformation) -> bool:
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    function = psapi.GetPerformanceInfo
    function.argtypes = [ctypes.POINTER(PerformanceInformation), ctypes.c_uint32]
    function.restype = ctypes.c_int
    return bool(function(ctypes.byref(info), info.cb))


class Win32CommitReader:
    """Available commit: ``(CommitLimit - CommitTotal) * PageSize``."""

    def __init__(self, call: Callable[[PerformanceInformation], bool] | None = None) -> None:
        self._call = call or _get_performance_info

    def read(self) -> int | None:
        try:
            info = PerformanceInformation()
            info.cb = ctypes.sizeof(PerformanceInformation)
            if not self._call(info) or info.PageSize == 0 or info.CommitLimit == 0:
                return None
            return max(int(info.CommitLimit) - int(info.CommitTotal), 0) * int(info.PageSize)
        except Exception:  # noqa: BLE001
            return None


class SystemProbe:
    """One sample from the three readers. Readers report their own failures as unknown."""

    def __init__(
        self,
        clock: Clock,
        vram: VramReader | None = None,
        ram: MemoryReader | None = None,
        commit: MemoryReader | None = None,
    ) -> None:
        self._clock = clock
        self._vram = vram or NvmlVramReader()
        self._ram = ram or PsutilRamReader()
        self._commit = commit or Win32CommitReader()

    def sample(self) -> ResourceSample:
        gpus = self._vram.read()
        ram = self._ram.read()
        commit = self._commit.read()
        return ResourceSample(
            at=self._clock.now(),
            gpus=gpus,
            ram_available_bytes=ram,
            commit_available_bytes=commit,
        )
