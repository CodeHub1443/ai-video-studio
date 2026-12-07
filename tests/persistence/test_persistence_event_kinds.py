"""The events of GPU leases, engine runs and ingest quarantine (design sections 6, 7.5, 8; brief B-47)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from sqlalchemy.exc import IntegrityError
from tests.persistence.builders import T0

from studio.domain.errors import DomainError
from studio.persistence import repos
from studio.persistence.db import Database, Tx
from studio.persistence.events import load_events
from studio.persistence.records import EngineRun, Event, GpuLease
from studio.persistence.vocab import (
    EnginePhase,
    EventKind,
    EventSubject,
    HolderKind,
    ReleaseReason,
)

LEASE = GpuLease(
    lease_id="L1",
    gpu_index=0,
    holder_kind=HolderKind.ATTEMPT,
    holder_id="AT1",
    acquired_at=T0,
    pre_snapshot={"free_mb": 5000},
)
HOLDER = {"gpu_index": 0, "holder_kind": "attempt", "holder_id": "AT1"}
RUN = EngineRun(
    run_id="R1",
    engine_id="ltx_streaming",
    holder_kind=HolderKind.ATTEMPT,
    holder_id="AT1",
    run_tag="studio-AT1/a1_",
    created_at=T0,
    phase_at=T0,
)
SPAWNED = replace(RUN, phase=EnginePhase.SPAWNED, pid=77, process_created_100ns=2**61)


def _events(db: Database) -> tuple[Event, ...]:
    with db.read() as tx:
        return load_events(tx)


def test_the_new_values_are_the_ones_of_the_brief():
    assert {s.value for s in EventSubject} >= {"gpu_lease", "gpu", "engine_run"}
    assert {k.value for k in EventKind} >= {
        "gpu_lease.acquired",
        "gpu_lease.released",
        "gpu.fault_cleared",
        "engine_run.transition",
        "ingest.quarantined",
    }
    assert [r.value for r in ReleaseReason] == [
        "returned",
        "return_unverified",
        "return_fault",
        "launch_failed",
        "stale_boot",
    ]


def test_acquiring_a_lease_appends_one_event(db: Database):
    with db.write() as tx:
        repos.insert_lease(tx, LEASE)
    (event,) = _events(db)
    assert event.kind is EventKind.GPU_LEASE_ACQUIRED
    assert (event.subject_kind, event.subject_id) == (EventSubject.GPU_LEASE, "L1")
    assert event.payload == {**HOLDER, "pre_snapshot": {"free_mb": 5000}}


@pytest.mark.parametrize("reason", list(ReleaseReason))
def test_releasing_a_lease_appends_one_event_with_the_reason(db: Database, reason: ReleaseReason):
    with db.write() as tx:
        repos.insert_lease(tx, LEASE)
    snapshot = None if reason is ReleaseReason.STALE_BOOT else {"free_mb": 4900}
    with db.write() as tx:
        repos.release_lease(tx, "L1", reason, snapshot)
    _, event = _events(db)
    assert event.kind is EventKind.GPU_LEASE_RELEASED
    assert (event.subject_kind, event.subject_id) == (EventSubject.GPU_LEASE, "L1")
    assert event.payload == {**HOLDER, "reason": reason.value, "return_snapshot": snapshot}
    with db.read() as tx:
        stored = repos.get_lease(tx, "L1")
    assert stored is not None and stored.release_reason == reason.value


def test_an_unknown_release_reason_changes_nothing(db: Database):
    with db.write() as tx:
        repos.insert_lease(tx, LEASE)
    with db.write() as tx:
        with pytest.raises(ValueError, match="ReleaseReason"):
            repos.release_lease(tx, "L1", "normal")  # the name before R-64
    assert len(_events(db)) == 1
    with db.read() as tx:
        assert repos.get_active_lease(tx, 0) == LEASE


def test_a_rolled_back_acquire_leaves_neither_lease_nor_event(db: Database):
    with pytest.raises(RuntimeError, match="boom"):
        with db.write() as tx:
            repos.insert_lease(tx, LEASE)
            raise RuntimeError("boom")
    assert _events(db) == ()
    with db.read() as tx:
        assert repos.get_lease(tx, "L1") is None


def test_clearing_a_gpu_fault_records_who(db: Database):
    with db.write() as tx:
        returned = repos.append_gpu_fault_cleared(tx, "operator")
    (event,) = _events(db)
    assert event == returned
    assert event.kind is EventKind.GPU_FAULT_CLEARED
    assert (event.subject_kind, event.subject_id, event.actor) == (
        EventSubject.GPU,
        "0",
        "operator",
    )
    assert event.payload == {"by": "operator", "from": "fault", "to": "unknown"}


@pytest.mark.parametrize(
    ("end", "path"),
    [
        (replace(SPAWNED, phase=EnginePhase.ENDED), (SPAWNED,)),
        (replace(RUN, phase=EnginePhase.LAUNCH_FAILED), ()),
    ],
)
def test_every_engine_run_phase_appends_exactly_one_event(
    db: Database, end: EngineRun, path: tuple[EngineRun, ...]
):
    with db.write() as tx:
        repos.insert_engine_run(tx, RUN)
    expected: list[tuple[str | None, str]] = [(None, "launching")]
    before = RUN
    for after in (*path, end):
        with db.write() as tx:
            repos.update_engine_run(tx, before, after)
        expected.append((before.phase.value, after.phase.value))
        before = after
        assert len(_events(db)) == len(expected)
    events = _events(db)
    assert {(e.kind, e.subject_kind, e.subject_id) for e in events} == {
        (EventKind.ENGINE_RUN_TRANSITION, EventSubject.ENGINE_RUN, "R1")
    }
    assert [e.payload for e in events] == [
        {"from": source, "to": target, "via": []} for source, target in expected
    ]


def test_a_refused_engine_run_move_appends_nothing(db: Database):
    with db.write() as tx:
        repos.insert_engine_run(tx, RUN)
        repos.update_engine_run(tx, RUN, SPAWNED)
    with db.write() as tx:
        with pytest.raises(repos.StaleStateError):
            repos.update_engine_run(tx, RUN, replace(RUN, phase=EnginePhase.LAUNCH_FAILED))
        with pytest.raises(ValueError, match="not allowed"):
            repos.update_engine_run(tx, SPAWNED, replace(RUN, phase=EnginePhase.LAUNCHING))
    assert len(_events(db)) == 2


@pytest.mark.parametrize("sha256", ["a" * 64, None])
def test_an_ingest_quarantine_is_recorded_on_the_attempt(db: Database, sha256: str | None):
    with db.write() as tx:
        repos.append_ingest_quarantined(
            tx, "AT1", quarantine_name="Q1.mp4", reason="frame count", sha256=sha256
        )
    (event,) = _events(db)
    assert event.kind is EventKind.INGEST_QUARANTINED
    assert (event.subject_kind, event.subject_id) == (EventSubject.ATTEMPT, "AT1")
    assert event.payload == {"quarantine_name": "Q1.mp4", "reason": "frame count", "sha256": sha256}


@pytest.mark.parametrize(
    "call",
    [
        lambda tx: repos.append_gpu_fault_cleared(tx, " "),
        lambda tx: repos.append_ingest_quarantined(tx, "AT1", quarantine_name="", reason="r"),
        lambda tx: repos.append_ingest_quarantined(tx, "AT1", quarantine_name="q", reason=""),
        lambda tx: repos.append_ingest_quarantined(
            tx, "AT1", quarantine_name="q", reason="r", sha256="nothex"
        ),
    ],
)
def test_the_helpers_refuse_bad_input(db: Database, call: Callable[[Tx], Event]):
    with db.write() as tx:
        with pytest.raises(DomainError):
            call(tx)
    assert _events(db) == ()


@pytest.mark.parametrize(
    ("kind", "subject"),
    [("gpu_lease.stolen", "gpu_lease"), ("gpu_lease.acquired", "fan")],
)
def test_the_database_refuses_an_unknown_kind_or_subject(db: Database, kind: str, subject: str):
    statement = (
        "INSERT INTO events (event_id, at, kind, subject_kind, subject_id, actor, payload_json) "
        "VALUES (?, '2026-01-01T00:00:00+00:00', ?, ?, 'x', 'test', '{}')"
    )
    with db.write() as tx:  # the same statement with known values is accepted
        tx.conn.exec_driver_sql(statement, ("E1", "gpu_lease.acquired", "gpu_lease"))
    with pytest.raises(IntegrityError, match="CHECK"):
        with db.write() as tx:
            tx.conn.exec_driver_sql(statement, ("E2", kind, subject))
