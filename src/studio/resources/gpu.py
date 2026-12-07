"""The GPU state machine (design section 6, architecture.md section 4).

The state lives in memory only: after a restart the GPU is ``GPU_UNKNOWN`` and admission measures again
(ruling R-59). ``GPU_FAULT`` is left only through ``clear_fault``; the caller records who cleared it
(``repos.append_gpu_fault_cleared``).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from studio.config.hardware import AdmissionThresholds
from studio.resources.admission import WindowSummary


class GpuState(StrEnum):
    GPU_UNKNOWN = "GPU_UNKNOWN"
    GPU_IDLE = "GPU_IDLE"
    GPU_RELEASING = "GPU_RELEASING"
    GPU_RELEASED = "GPU_RELEASED"
    GPU_LEASED = "GPU_LEASED"
    GPU_RETURNING = "GPU_RETURNING"
    GPU_BLOCKED_EXTERNAL = "GPU_BLOCKED_EXTERNAL"
    GPU_FAULT = "GPU_FAULT"


_U = GpuState.GPU_UNKNOWN
_I = GpuState.GPU_IDLE
_RG = GpuState.GPU_RELEASING
_RD = GpuState.GPU_RELEASED
_L = GpuState.GPU_LEASED
_RT = GpuState.GPU_RETURNING
_B = GpuState.GPU_BLOCKED_EXTERNAL
_F = GpuState.GPU_FAULT

GPU_TRANSITIONS: Mapping[GpuState, frozenset[GpuState]] = MappingProxyType(
    {
        _U: frozenset({_I, _RG, _B}),
        _I: frozenset({_RG, _L, _B, _U}),
        _RG: frozenset({_RD, _U}),
        _RD: frozenset({_L, _I, _B, _U}),
        # LEASED -> IDLE: a launch failure releases without a return check (design section 7.5).
        _L: frozenset({_RT, _I}),
        _RT: frozenset({_I, _U, _F}),
        _B: frozenset({_I, _U}),
        _F: frozenset({_U}),
    }
)

# The states from which a lease may be taken.
ADMISSIBLE: frozenset[GpuState] = frozenset({_I, _RD})


class IllegalGpuTransition(RuntimeError):
    pass


class GpuStateMachine:
    def __init__(self) -> None:
        self.state = GpuState.GPU_UNKNOWN
        # Set only while the state is GPU_RELEASED.
        self.released_since: datetime | None = None
        self.released_until: datetime | None = None
        self.history: deque[tuple[GpuState, GpuState, str, datetime]] = deque(maxlen=100)

    def can_transition(self, target: GpuState) -> bool:
        return target in GPU_TRANSITIONS[self.state]

    def require(self, target: GpuState) -> None:
        if not self.can_transition(target):
            raise IllegalGpuTransition(f"{self.state.value} -> {target.value} is not allowed")

    def _enter(
        self,
        target: GpuState,
        reason: str,
        at: datetime,
        released_since: datetime | None,
        released_until: datetime | None,
    ) -> None:
        self.history.append((self.state, target, reason, at))
        self.state = target
        self.released_since = released_since
        self.released_until = released_until

    def transition(
        self,
        target: GpuState,
        *,
        reason: str,
        at: datetime,
        released_until: datetime | None = None,
    ) -> None:
        self.require(target)
        if (target is GpuState.GPU_RELEASED) != (released_until is not None):
            raise ValueError("released_until is given exactly when the target is GPU_RELEASED")
        released_since = at if target is GpuState.GPU_RELEASED else None
        self._enter(target, reason, at, released_since, released_until)

    def note_measurement(
        self, window: WindowSummary, thresholds: AdmissionThresholds, at: datetime
    ) -> None:
        """UNKNOWN -> IDLE once a complete, stable VRAM window has been measured."""
        if (
            self.state is GpuState.GPU_UNKNOWN
            and window.vram_complete(thresholds)
            and window.stable(thresholds)
        ):
            self.transition(GpuState.GPU_IDLE, reason="measured", at=at)

    def expire_released(self, at: datetime) -> bool:
        """RELEASED -> IDLE once the release verdict is older than ``released_validity_s``."""
        if self.state is not GpuState.GPU_RELEASED:
            return False
        if self.released_until is not None and at <= self.released_until:
            return False
        self.transition(GpuState.GPU_IDLE, reason="released_expired", at=at)
        return True

    def clear_fault(self, at: datetime) -> None:
        """The explicit operator clear: GPU_FAULT -> GPU_UNKNOWN."""
        if self.state is not GpuState.GPU_FAULT:
            raise IllegalGpuTransition(f"no fault to clear in {self.state.value}")
        self.transition(GpuState.GPU_UNKNOWN, reason="fault_cleared", at=at)

    def revert_lease(
        self,
        previous: GpuState,
        *,
        released_since: datetime | None,
        released_until: datetime | None,
        at: datetime,
    ) -> None:
        """Undo LEASED after the acquiring transaction rolled back. Not a transition of the table: the
        lease never existed (see ``LeaseManager.abort_acquire``)."""
        if self.state is not GpuState.GPU_LEASED or previous not in ADMISSIBLE:
            raise IllegalGpuTransition(
                f"cannot revert {self.state.value} to {previous.value} as an aborted lease"
            )
        self._enter(previous, "acquire_aborted", at, released_since, released_until)
