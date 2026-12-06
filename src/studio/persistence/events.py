"""The append-only event log (design section 2.4, T-3, R-10).

* ``seq`` is ``INTEGER PRIMARY KEY AUTOINCREMENT``: unique and strictly increasing, never reused. ``event_id`` is
  an id from ``studio.persistence.ids`` and becomes ``BreakerEvent.event_id``.
* ``at`` never decreases along ``seq`` (``breaker_verdict`` rejects the log otherwise). Inside the writing
  transaction the appender compares ``now`` with the ``at`` of the last event: ``now >= last`` writes ``now``;
  ``now`` behind by at most the tolerance writes ``last``; behind by more raises ``ClockStepError`` and the
  caller's transaction rolls back (fail closed, no silent clamping beyond the tolerance).
* Composite moves: one event per entity whose committed state changed (``from`` the state at the last commit,
  ``to`` the state at this commit). Intermediate states whose edges were each checked appear only in the
  payload under ``via``; no event ever names an intermediate state as a committed state.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import insert, select

from studio.domain.breaker import BreakerEvent, BreakerEventKind
from studio.domain.errors import DomainError
from studio.domain.ids import AttemptId, BreakerEventId
from studio.persistence import schema
from studio.persistence.codec import (
    PersistenceCorruption,
    decode_dt,
    decode_event,
    dump_json,
    encode_dt,
    expect_list,
)
from studio.persistence.db import Tx
from studio.persistence.records import Event
from studio.persistence.vocab import EventKind, EventSubject


class ClockStepError(RuntimeError):
    """The wall clock is behind the last recorded event by more than the tolerance: refuse to append."""

    def __init__(self, now: datetime, last_at: datetime, tolerance_s: float) -> None:
        self.now = now
        self.last_at = last_at
        self.tolerance_s = tolerance_s
        super().__init__(
            f"the clock reads {encode_dt(now)}, behind the last event at {encode_dt(last_at)} by more "
            f"than {tolerance_s} s; wait until the clock passes the recorded time"
        )


def last_event_at(tx: Tx) -> datetime | None:
    row = tx.conn.execute(
        select(schema.events.c.seq, schema.events.c.at)
        .order_by(schema.events.c.seq.desc())
        .limit(1)
    ).first()
    if row is None:
        return None
    try:
        return decode_dt(row.at)
    except ValueError as exc:
        raise PersistenceCorruption("events", str(row.seq), "at", str(exc)) from None


def event_time(tx: Tx) -> datetime:
    """The ``at`` the next event gets (the clock rule above)."""
    last = last_event_at(tx)
    if last is None or tx.now >= last:
        return tx.now
    if (last - tx.now).total_seconds() <= tx.clock_step_tolerance_s:
        return last
    raise ClockStepError(tx.now, last, tx.clock_step_tolerance_s)


def append_event(
    tx: Tx,
    *,
    kind: EventKind,
    subject_kind: EventSubject,
    subject_id: str,
    payload: Mapping[str, Any],
    actor: str | None = None,
) -> Event:
    """Append one event in the caller's ``BEGIN IMMEDIATE`` transaction and return it as stored."""
    if not tx.writable:
        raise RuntimeError("events are appended in a write transaction")
    at = event_time(tx)
    event_id = tx.ids.new_id()
    result = tx.conn.execute(
        insert(schema.events).values(
            event_id=event_id,
            at=encode_dt(at),
            kind=kind.value,
            subject_kind=subject_kind.value,
            subject_id=subject_id,
            boot_id=tx.boot_id,
            actor=actor or tx.actor,
            payload_json=dump_json(payload),
        )
    )
    key = result.inserted_primary_key
    assert key is not None
    seq = key[0]
    row = tx.conn.execute(select(schema.events).where(schema.events.c.seq == seq)).one()
    return decode_event(row)


def append_transition(
    tx: Tx,
    subject: EventSubject,
    subject_id: str,
    source: str | None,
    target: str,
    *,
    via: Sequence[str] = (),
    extra: Mapping[str, Any] | None = None,
) -> Event:
    """One event for one entity whose committed state changed (creation is a move from ``None``)."""
    payload: dict[str, Any] = {"from": source, "to": target, "via": list(via)}
    if extra:
        payload.update(extra)
    return append_event(
        tx,
        kind=EventKind(f"{subject.value}.transition"),
        subject_kind=subject,
        subject_id=subject_id,
        payload=payload,
    )


def append_breaker_event(
    tx: Tx,
    kind: BreakerEventKind,
    *,
    by_name: str | None = None,
    binding_id: str | None = None,
    attempt_ids: Sequence[str] = (),
    k: int | None = None,
    window_s: int | None = None,
) -> BreakerEvent:
    """Append ``breaker.tripped|reset|quarantine_lifted`` and build the ``BreakerEvent`` from the inserted row
    (``sequence = seq``, ``event_id = events.event_id``), so the domain constructor validates it."""
    stored = append_event(
        tx,
        kind=EventKind(f"breaker.{kind.value}"),
        subject_kind=EventSubject.BREAKER,
        subject_id=binding_id or "breaker",
        actor=by_name or "supervisor",
        payload={
            "by_name": by_name,
            "binding_id": binding_id,
            "attempt_ids": list(attempt_ids),
            "k": k,
            "window_s": window_s,
        },
    )
    return breaker_event_from(stored)


_BREAKER_PAYLOAD_KEYS = {"by_name", "binding_id", "attempt_ids", "k", "window_s"}


def breaker_event_from(event: Event) -> BreakerEvent:
    """Build the ``BreakerEvent`` from a stored row, so that the domain constructor validates it."""
    kind = BreakerEventKind(event.kind.value.removeprefix("breaker."))
    p: Any = event.payload
    try:
        if not isinstance(p, dict) or set(p) != _BREAKER_PAYLOAD_KEYS:
            raise ValueError("the breaker payload does not have exactly the known keys")
        return BreakerEvent(
            event_id=BreakerEventId(event.event_id),
            kind=kind,
            sequence=event.seq,
            at=event.at,
            by_name=p["by_name"],
            binding_id=p["binding_id"],
            attempt_ids=tuple(
                AttemptId(a) for a in expect_list(p["attempt_ids"], str, "attempt_ids")
            ),
            k=p["k"],
            window_s=p["window_s"],
        )
    except (DomainError, KeyError, TypeError, ValueError) as exc:
        raise PersistenceCorruption(
            "events", str(event.seq), "payload_json", f"{type(exc).__name__}: {exc}"
        ) from None


def load_events(tx: Tx, *, after_seq: int = 0) -> tuple[Event, ...]:
    rows = tx.conn.execute(
        select(schema.events).where(schema.events.c.seq > after_seq).order_by(schema.events.c.seq)
    ).all()
    return tuple(decode_event(r) for r in rows)


def load_breaker_events(tx: Tx) -> tuple[BreakerEvent, ...]:
    return tuple(
        breaker_event_from(e) for e in load_events(tx) if e.kind.value.startswith("breaker.")
    )
