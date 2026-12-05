"""The event log: sequence, time order, the clock rule and the composite-move convention (design 2.4)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import pytest
from tests.persistence import builders
from tests.persistence.builders import T0, scenario
from tests.persistence.conftest import Env

from studio.domain.breaker import BreakerEventKind, breaker_verdict
from studio.domain.errors import InvalidTransition
from studio.domain.recovery import AttemptEndCause
from studio.domain.states import AttemptState, JobState, ProjectState
from studio.persistence import repos
from studio.persistence.db import Database
from studio.persistence.events import (
    ClockStepError,
    append_breaker_event,
    append_event,
    load_breaker_events,
    load_events,
)
from studio.persistence.vocab import EventKind, EventSubject


def _append(tx, n: int = 1):
    for _ in range(n):
        append_event(
            tx,
            kind=EventKind.PROJECT_TRANSITION,
            subject_kind=EventSubject.PROJECT,
            subject_id="P1",
            payload={"from": None, "to": "draft", "via": []},
        )


def test_seq_is_strictly_increasing_at_never_decreases_and_event_ids_are_unique(
    env: Env, db: Database
):
    for _ in range(4):
        with db.write() as tx:
            _append(tx, 3)
        env.clock.advance(0.5)
    with db.read() as tx:
        events = load_events(tx)
    assert [e.seq for e in events] == list(range(1, 13))
    assert all(a.at <= b.at for a, b in zip(events, events[1:], strict=False))
    assert len({e.event_id for e in events}) == 12
    assert all(len(e.event_id) == 26 for e in events)


def test_a_seq_is_never_reused_even_after_a_rolled_back_transaction(db: Database):
    with db.write() as tx:
        _append(tx)
    with pytest.raises(RuntimeError, match="boom"):
        with db.write() as tx:
            _append(tx, 2)
            raise RuntimeError("boom")
    with db.write() as tx:
        _append(tx)
    with db.read() as tx:
        seqs = [e.seq for e in load_events(tx)]
    assert seqs == sorted(set(seqs)) and seqs[0] == 1 and len(seqs) == 2


def test_a_clock_behind_within_the_tolerance_writes_the_last_at(env: Env, db: Database):
    with db.write() as tx:
        _append(tx)
    last = env.clock.peek()
    env.clock.back(1.5)  # tolerance is 2 s
    with db.write() as tx:
        _append(tx)
    with db.read() as tx:
        first, second = load_events(tx)
    assert first.at == last and second.at == last


def test_a_clock_behind_beyond_the_tolerance_refuses_and_rolls_back(env: Env, db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    with db.read() as tx:
        before = load_events(tx)
    env.clock.back(2.5)
    with pytest.raises(ClockStepError) as caught:
        with db.write() as tx:
            repos.update_project(tx, sc.project, replace(sc.project, state=ProjectState.COMPLETED))
    assert caught.value.last_at > caught.value.now
    with db.read() as tx:
        assert load_events(tx) == before
        assert (
            repos.get_project(tx, "P1") == sc.project
        )  # the state move rolled back with the event


def test_a_clock_exactly_at_the_tolerance_is_accepted(env: Env, db: Database):
    with db.write() as tx:
        _append(tx)
    env.clock.back(2.0)
    with db.write() as tx:
        _append(tx)


def test_the_tolerance_is_an_explicit_parameter(env: Env):
    strict = env.open(clock_step_tolerance_s=0.0)
    strict.upgrade()
    with strict.write() as tx:
        _append(tx)
    env.clock.back(0.001)
    with pytest.raises(ClockStepError):
        with strict.write() as tx:
            _append(tx)
    strict.close()


def test_a_composite_move_writes_one_event_with_the_intermediate_state_only_in_via(db: Database):
    sc = scenario()
    take, job, attempt = builders.live_attempt_set(pending=True)
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        repos.insert_take(tx, take)
        repos.insert_job(tx, job)
        repos.insert_attempt(tx, attempt)
    with db.read() as tx:
        n = len(load_events(tx))
    failed = replace(job, state=JobState.FAILED)
    with db.write() as tx:
        repos.update_job(tx, job, failed, via=(JobState.RUNNING,))
    with db.read() as tx:
        new = load_events(tx, after_seq=n)
        assert repos.get_job(tx, job.job_id) == failed
    assert len(new) == 1
    payload = new[0].payload
    assert (payload["from"], payload["to"], list(cast(Any, payload["via"]))) == (
        "waiting_resources",
        "failed",
        ["running"],
    )
    assert new[0].subject_id == job.job_id
    # no event ever names an intermediate state as a committed state
    with db.read() as tx:
        committed = {
            cast(str, e.payload["to"]) for e in load_events(tx) if e.subject_id == job.job_id
        }
    assert "running" not in committed


def test_every_edge_of_a_composite_move_is_checked(db: Database):
    take, job, attempt = builders.live_attempt_set(pending=True)
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        repos.insert_take(tx, take)
        repos.insert_job(tx, job)
        repos.insert_attempt(tx, attempt)
    with pytest.raises(InvalidTransition):
        with db.write() as tx:
            repos.update_job(
                tx, job, replace(job, state=JobState.FAILED), via=(JobState.SUCCEEDED,)
            )
    with db.read() as tx:
        assert repos.get_job(tx, job.job_id) == job


def test_a_breaker_event_is_built_from_the_inserted_row_and_feeds_the_verdict(db: Database):
    take, job, attempt = builders.live_attempt_set()
    interrupted = replace(
        attempt,
        state=AttemptState.INTERRUPTED,
        cause=AttemptEndCause.STUDIO_PROCESS,
        finished_at=T0.replace(hour=13),
    )
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        repos.insert_take(tx, take)
        repos.insert_job(tx, job)
        repos.insert_attempt(tx, attempt)
        repos.update_attempt(tx, attempt, interrupted)
        tripped = append_breaker_event(
            tx,
            BreakerEventKind.TRIPPED,
            binding_id="comfyui.zimage_turbo.t2i",
            attempt_ids=[attempt.attempt_id],
            k=1,
            window_s=3600,
        )
        reset = append_breaker_event(tx, BreakerEventKind.RESET, by_name="operator")
    assert tripped.kind is BreakerEventKind.TRIPPED and reset.sequence == tripped.sequence + 1
    with db.read() as tx:
        stored_events = load_events(tx)
        loaded = load_breaker_events(tx)
    assert loaded == (tripped, reset)
    by_seq = {e.seq: e for e in stored_events}
    assert tripped.event_id == by_seq[tripped.sequence].event_id
    verdict = breaker_verdict([interrupted], loaded, k=1, window_s=3600, now=T0.replace(hour=14))
    assert verdict.tripped is False  # the later RESET wins by sequence
    assert verdict.quarantined == frozenset({"comfyui.zimage_turbo.t2i"})


def test_the_event_log_is_append_only(db: Database):
    with db.write() as tx:
        _append(tx)
    for statement in ("UPDATE events SET actor = 'x'", "DELETE FROM events"):
        with pytest.raises(Exception, match="append-only"):
            with db.write() as tx:
                tx.conn.exec_driver_sql(statement)


def test_a_read_transaction_cannot_append(db: Database):
    with db.read() as tx, pytest.raises(RuntimeError, match="write transaction"):
        _append(tx)
