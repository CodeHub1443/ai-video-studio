"""The shared fakes import as ``tests.fakes`` (ruling R-42) and behave deterministically."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.fakes.clock import FakeClock, FakeIds

from studio.domain.ids import ID_RE


def test_fake_clock_is_deterministic_and_aware():
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC), step=timedelta(seconds=1))
    assert clock.now() == datetime(2026, 1, 1, tzinfo=UTC)
    assert clock.now() == datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC)
    clock.back(5)
    assert clock.now() == datetime(2025, 12, 31, 23, 59, 57, tzinfo=UTC)


def test_fake_ids_match_the_domain_id_rule_and_repeat_in_order():
    first, second = FakeIds(), FakeIds()
    a = [first.new_id() for _ in range(3)]
    assert a == [second() for _ in range(3)]
    assert len(set(a)) == 3
    assert all(len(i) == 26 and ID_RE.fullmatch(i) for i in a)
