"""ULID-style ids (design 2.2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.fakes.clock import FakeClock

from studio.domain.ids import ID_RE
from studio.persistence.clock import SystemClock
from studio.persistence.ids import ID_LENGTH, UlidFactory


def test_ids_are_26_characters_and_match_the_domain_rule():
    factory = UlidFactory(SystemClock())
    ids = [factory.new_id() for _ in range(500)]
    assert all(len(i) == ID_LENGTH == 26 and ID_RE.fullmatch(i) for i in ids)
    assert len(set(ids)) == 500


def test_ids_sort_in_creation_order_even_within_one_millisecond():
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    factory = UlidFactory(clock, random_bytes=lambda n: b"\x00" * n)
    same_ms = [factory.new_id() for _ in range(5)]
    clock.advance(0.002)
    later = factory.new_id()
    assert same_ms == sorted(same_ms) and len(set(same_ms)) == 5
    assert later > same_ms[-1]


def test_the_time_part_encodes_the_clock():
    early = UlidFactory(FakeClock(datetime(2026, 1, 1, tzinfo=UTC))).new_id()
    late = UlidFactory(FakeClock(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=1))).new_id()
    assert early[:10] < late[:10]
