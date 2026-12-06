"""Deterministic clock and id factory for tests (design section 10, "Clock, ids").

``FakeClock`` returns the time it was given; it moves only when a test moves it (``advance``, ``set``) or, with a
``step``, by that step after every reading. ``FakeIds`` mints 26-character ids that match ``ID_RE`` in a fixed
order, so event ids and ordering are reproducible.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

DEFAULT_START = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


class FakeClock:
    """An injected clock (``studio.persistence.clock.Clock``). Always timezone-aware UTC."""

    def __init__(self, start: datetime = DEFAULT_START, *, step: timedelta = timedelta(0)) -> None:
        if start.tzinfo is None or start.utcoffset() is None:
            raise ValueError("FakeClock needs an aware datetime")
        self._now = start.astimezone(UTC)
        self._step = step
        self.readings = 0

    def now(self) -> datetime:
        current = self._now
        self._now = self._now + self._step
        self.readings += 1
        return current

    def peek(self) -> datetime:
        return self._now

    def advance(self, seconds: float = 0.0, **delta: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds, **delta)
        return self._now

    def back(self, seconds: float) -> datetime:
        """Step the wall clock backwards (a clock step, design section 2.4)."""
        self._now = self._now - timedelta(seconds=seconds)
        return self._now

    def set(self, value: datetime) -> None:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("FakeClock needs an aware datetime")
        self._now = value.astimezone(UTC)


class FakeIds:
    """A deterministic id factory (``studio.persistence.ids.IdFactory``): ``<prefix><zero-padded counter>``,
    26 characters, upper-case alphanumerics only."""

    LENGTH = 26

    def __init__(self, prefix: str = "T") -> None:
        if not prefix.isalnum() or not prefix[:1].isalpha() or len(prefix) >= self.LENGTH:
            raise ValueError("prefix must be alphanumeric, start with a letter and be short")
        self._prefix = prefix.upper()
        self.count = 0

    def new_id(self) -> str:
        self.count += 1
        return f"{self._prefix}{self.count:0{self.LENGTH - len(self._prefix)}d}"

    def __call__(self) -> str:
        return self.new_id()
