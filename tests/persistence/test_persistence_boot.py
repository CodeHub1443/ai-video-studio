"""Startup interruption marking, atomic per boot (design 2.5 steps 3-6; T-3, R-12, R-10)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.persistence import builders
from tests.persistence.builders import T0, scenario
from tests.persistence.conftest import Env

from studio.domain.breaker import breaker_verdict
from studio.domain.recovery import AttemptEndCause
from studio.domain.states import AttemptState, JobState
from studio.persistence import repos
from studio.persistence.boot import StartupClockError, mark_startup, remark
from studio.persistence.db import Database, InjectedCrash
from studio.persistence.events import load_events
from studio.persistence.records import CalibrationRun
from studio.persistence.vocab import CalibrationState

HOST_BOOT = T0 - timedelta(hours=2)


def _populate(db: Database) -> None:
    """A finished take, a RUNNING attempt of a RUNNING job, and a PENDING attempt of a WAITING_RESOURCES job."""
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        builders.insert_live(tx, job_id="J2", take_id="TK2", number=2, seed=11)
        builders.insert_live(tx, job_id="J3", take_id="TK3", number=3, seed=12, pending=True)


@pytest.fixture
def marked_env(env: Env, db: Database) -> Database:
    _populate(db)
    env.clock.set(T0 + timedelta(hours=1))
    return db


def _attempt_states(db: Database) -> dict[str, tuple[AttemptState, str | None]]:
    with db.read() as tx:
        return {a.attempt_id: (a.state, a.interrupted_boot_id) for a in repos.list_attempts(tx)}


def _snapshot(db: Database):
    with db.read() as tx:
        return (
            _attempt_states(db),
            tuple(sorted((j.job_id, j.state) for j in repos.list_jobs(tx))),
            len(load_events(tx)),
            repos.list_boots(tx),
        )


def test_marking_moves_live_attempts_and_jobs_in_one_boot(marked_env: Database, env: Env):
    db = marked_env
    result = mark_startup(db, host_boot_at=HOST_BOOT)
    assert result.interrupted_attempt_ids == ("J2A1", "J3A1")
    assert sorted(result.job_moves) == [
        ("J2", "running", "interrupted"),
        ("J3", "waiting_resources", "ready"),
    ]
    with db.read() as tx:
        running = repos.get_attempt(tx, "J2A1")
        pending = repos.get_attempt(tx, "J3A1")
        done = repos.get_attempt(tx, "AT1")
        boot = repos.get_boot(tx, result.boot_id)
        jobs = {j.job_id: j.state for j in repos.list_jobs(tx)}
    assert running is not None and pending is not None and done is not None and boot is not None
    assert running.state is AttemptState.INTERRUPTED
    assert running.cause is AttemptEndCause.STUDIO_PROCESS  # started after the host boot
    assert running.interrupted_boot_id == result.boot_id and running.finished_at == env.clock.peek()
    assert pending.state is AttemptState.INTERRUPTED and pending.started_at is None
    assert done.state is AttemptState.SUCCEEDED  # untouched
    assert boot.marking_done and boot.host_boot_at == HOST_BOOT
    assert jobs == {"J1": JobState.SUCCEEDED, "J2": JobState.INTERRUPTED, "J3": JobState.READY}


def test_an_attempt_started_before_the_host_booted_is_a_host_restart(env: Env, db: Database):
    _populate(db)
    env.clock.set(T0 + timedelta(hours=1))
    mark_startup(db, host_boot_at=T0 + timedelta(minutes=30))
    with db.read() as tx:
        assert repos.get_attempt(tx, "J2A1").cause is AttemptEndCause.HOST_RESTART  # type: ignore[union-attr]


def test_one_event_per_moved_entity_and_log_order_holds(marked_env: Database):
    db = marked_env
    with db.read() as tx:
        before = len(load_events(tx))
    result = mark_startup(db, host_boot_at=HOST_BOOT)
    with db.read() as tx:
        events = load_events(tx, after_seq=before)
    moved = sorted((e.subject_kind.value, e.subject_id) for e in events)
    assert moved == [("attempt", "J2A1"), ("attempt", "J3A1"), ("job", "J2"), ("job", "J3")]
    assert all(e.boot_id == result.boot_id and e.actor == "startup" for e in events)
    seqs = [e.seq for e in events]
    assert seqs == sorted(set(seqs))
    attempt_event = next(e for e in events if e.subject_id == "J2A1")
    assert (
        attempt_event.payload["from"] == "running" and attempt_event.payload["to"] == "interrupted"
    )
    assert attempt_event.payload["cause"] == "studio_process"


def test_a_rerun_in_the_same_boot_marks_nothing(marked_env: Database):
    db = marked_env
    first = mark_startup(db, host_boot_at=HOST_BOOT)
    after_first = _snapshot(db)
    again = remark(db, first.boot_id)
    assert again.marked_nothing and again.boot_id == first.boot_id
    assert _snapshot(db) == after_first


def test_a_second_boot_after_a_complete_marking_marks_nothing(marked_env: Database):
    db = marked_env
    mark_startup(db, host_boot_at=HOST_BOOT)
    second = mark_startup(db, host_boot_at=HOST_BOOT)
    assert second.marked_nothing
    with db.read() as tx:
        assert len(repos.list_boots(tx)) == 2
        ids = {a.interrupted_boot_id for a in repos.list_attempts(tx) if a.interrupted_boot_id}
    assert len(ids) == 1  # both attempts belong to the first boot only


def test_startup_clock_marks_nothing_when_the_host_boots_after_now(marked_env: Database):
    db = marked_env
    before = _snapshot(db)
    with pytest.raises(StartupClockError) as caught:
        mark_startup(db, host_boot_at=T0 + timedelta(days=1))
    assert caught.value.issues[0].code == "startup.clock"
    assert _snapshot(db) == before  # no boot row, no attempt, no job, no event


def test_startup_clock_marks_nothing_when_an_attempt_started_after_now(env: Env, db: Database):
    _populate(db)
    env.clock.set(T0 - timedelta(minutes=10))  # earlier than the RUNNING attempt's started_at
    before = _snapshot(db)
    with pytest.raises(StartupClockError, match="started after"):
        mark_startup(db, host_boot_at=T0 - timedelta(hours=5))
    assert _snapshot(db) == before


def test_a_boot_refuses_marking_when_the_event_clock_is_behind_the_log(
    marked_env: Database, env: Env
):
    from studio.persistence.events import ClockStepError

    db = marked_env
    env.clock.set(T0 + timedelta(hours=2))
    with db.write() as tx:  # the log now reaches T0 + 2 h
        from studio.persistence.events import append_event
        from studio.persistence.vocab import EventKind, EventSubject

        append_event(
            tx,
            kind=EventKind.PROJECT_TRANSITION,
            subject_kind=EventSubject.PROJECT,
            subject_id="P1",
            payload={"from": None, "to": "active", "via": []},
        )
    before = _snapshot(db)
    env.clock.set(T0 + timedelta(minutes=30))  # after the attempt start, but behind the last event
    with pytest.raises(ClockStepError):
        mark_startup(db, host_boot_at=HOST_BOOT)
    assert _snapshot(db) == before


def _calibration(run_id: str, state: CalibrationState) -> CalibrationRun:
    return CalibrationRun(
        run_id=run_id,
        binding_id="ltx_streaming.ltx25.t2v",
        engine_id="ltx_streaming",
        state=state,
        plan={"frames": 17},
        plan_token="a" * 64,
        planned_at=T0,
    )


def test_calibration_runs_are_marked_in_the_same_transaction(marked_env: Database, env: Env):
    db = marked_env
    states = {
        "CR1": CalibrationState.RUNNING,
        "CR2": CalibrationState.AUTHORIZED,
        "CR3": CalibrationState.PLANNED,
        "CR4": CalibrationState.COMPLETED,
    }
    with db.write() as tx:
        for run_id, state in states.items():
            repos.insert_calibration_run(tx, _calibration(run_id, state))
    result = mark_startup(db, host_boot_at=HOST_BOOT)
    assert result.aborted_calibration_ids == ("CR1",) and result.expired_calibration_ids == ("CR2",)
    with db.read() as tx:
        runs = {r.run_id: r for r in repos.list_calibration_runs(tx)}
        events = [
            e for e in load_events(tx) if e.subject_kind.value == "calibration_run" and e.boot_id
        ]
    assert runs["CR1"].state is CalibrationState.ABORTED and runs["CR1"].reason == "studio_restart"
    assert runs["CR2"].state is CalibrationState.EXPIRED and runs["CR2"].reason == "studio_restart"
    assert runs["CR1"].ended_at == env.clock.peek()
    assert (
        runs["CR3"].state is CalibrationState.PLANNED
        and runs["CR4"].state is CalibrationState.COMPLETED
    )
    assert sorted((e.subject_id, e.payload["to"]) for e in events) == [
        ("CR1", "aborted"),
        ("CR2", "expired"),
    ]
    assert remark(db, result.boot_id).marked_nothing
    with db.read() as tx:  # after startup no calibration is RUNNING or AUTHORIZED
        assert (
            repos.list_calibration_runs(
                tx, states=(CalibrationState.RUNNING, CalibrationState.AUTHORIZED)
            )
            == ()
        )


def test_crash_injection_after_every_write_marks_exactly_once(marked_env: Database):
    """R-12 and R-10: abort the marking transaction after write k, reopen as a new boot, mark again."""
    db = marked_env
    with db.write() as tx:
        repos.insert_calibration_run(tx, _calibration("CR1", CalibrationState.RUNNING))
        repos.insert_calibration_run(tx, _calibration("CR2", CalibrationState.AUTHORIZED))
    baseline = _snapshot(db)
    crashed: list[int] = []
    for k in range(1, 100):
        db.arm_crash_after(k)
        try:
            result = mark_startup(db, host_boot_at=HOST_BOOT)
        except InjectedCrash:
            assert _snapshot(db) == baseline, f"a crash after write {k} left a partial marking"
            crashed.append(k)
            continue
        writes = db.write_count
        db.disarm_crash()
        break
    else:  # pragma: no cover
        pytest.fail("the marking never completed")
    # every write point 1..N was crashed once, and only then did the marking complete
    assert crashed == list(range(1, writes + 1)) and writes >= 10

    states = _attempt_states(db)
    assert {state for state, _ in states.values() if state is AttemptState.INTERRUPTED} == {
        AttemptState.INTERRUPTED
    }
    assert states["J2A1"] == (AttemptState.INTERRUPTED, result.boot_id)
    assert states["J3A1"] == (AttemptState.INTERRUPTED, result.boot_id)
    assert remark(db, result.boot_id).marked_nothing
    assert mark_startup(db, host_boot_at=HOST_BOOT).marked_nothing

    with db.read() as tx:
        events = load_events(tx)
        attempts = repos.list_attempts(tx)
        marking_events = [e for e in events if e.boot_id == result.boot_id]
    # exactly one marking event per entity (R-12) ...
    assert sorted((e.subject_id, e.payload["to"]) for e in marking_events) == [
        ("CR1", "aborted"),
        ("CR2", "expired"),
        ("J2", "interrupted"),
        ("J2A1", "interrupted"),
        ("J3", "ready"),
        ("J3A1", "interrupted"),
    ]
    # ... and the log order holds (R-10)
    assert [e.seq for e in events] == sorted({e.seq for e in events})
    assert all(a.at <= b.at for a, b in zip(events, events[1:], strict=False))
    verdict = breaker_verdict(attempts, (), k=5, window_s=None, now=T0 + timedelta(hours=2))
    assert verdict.count_in_window == 1  # J2A1 had started and counts; J3A1 never started


def test_a_crash_before_the_first_write_and_after_the_last_both_leave_a_consistent_database(
    marked_env: Database,
):
    db = marked_env
    baseline = _snapshot(db)
    db.arm_crash_after(1)
    with pytest.raises(InjectedCrash):
        mark_startup(db, host_boot_at=HOST_BOOT)
    assert _snapshot(db) == baseline
    db.disarm_crash()
    result = mark_startup(db, host_boot_at=HOST_BOOT)
    assert not result.marked_nothing
