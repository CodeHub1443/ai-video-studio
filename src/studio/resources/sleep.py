"""Keep the machine awake while a lease is held (design section 6, Q-19).

``SetThreadExecutionState`` applies to the calling thread, so engage and disengage must run on the same
(supervisor) thread. **UNVERIFIED:** the effect on lid-close policies. A failed call is reported and never
blocks a lease.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_thread_execution_state(flags: int) -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel32.SetThreadExecutionState
    function.argtypes = [ctypes.c_uint32]
    function.restype = ctypes.c_uint32
    return int(function(flags))


class SleepGuard:
    def __init__(self, setter: Callable[[int], int] | None = None) -> None:
        self._setter = setter
        self.engaged = False

    def _call(self, flags: int) -> bool:
        setter = self._setter or _set_thread_execution_state
        try:
            return setter(flags) != 0  # the API returns 0 on failure
        except OSError:
            return False

    def engage(self) -> bool:
        """Idempotent. Returns False when Windows refused the request."""
        if self.engaged:
            return True
        self.engaged = self._call(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        return self.engaged

    def disengage(self) -> bool:
        """Idempotent. After a failed call the guard stays engaged, so a later call tries again."""
        if not self.engaged:
            return True
        cleared = self._call(ES_CONTINUOUS)
        self.engaged = not cleared
        return cleared
