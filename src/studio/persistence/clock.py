"""The injectable clock (design section 10, "Clock, ids"). Standard library plus psutil for the host boot time."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def host_boot_time() -> datetime:
    """The OS boot time (psutil ``boot_time``). **UNVERIFIED** precision on Windows (design section 2.5)."""
    import psutil

    return datetime.fromtimestamp(psutil.boot_time(), UTC)
