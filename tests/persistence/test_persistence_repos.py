"""Repository rules: guarded state moves, uniqueness nets, append-only history (design 2.2, 2.4, 6, 7.5)."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from tests.persistence import builders
from tests.persistence.builders import T0, scenario

from studio.domain.assets import ObjectRef
from studio.domain.errors import InvalidTransition
from studio.domain.states import ApprovalState, AttemptState, JobState, ShotState, TakeState
from studio.persistence import repos, schema
from studio.persistence.db import Database
from studio.persistence.records import (
    CalibrationRun,
    EngineRun,
    EngineVersionObservation,
    GpuLease,
    ModelDigest,
    StopRequest,
)
from studio.persistence.repos import DuplicateRowError, StaleStateError
from studio.persistence.vocab import (
    CalibrationState,
    EnginePhase,
    HolderKind,
    StopKind,
    StopTargetKind,
    VersionSource,
)


def _lease(lease_id: str, holder_id: str = "AT1", gpu: int = 0) -> GpuLease:
    return GpuLease(
        lease_id=lease_id,
        gpu_index=gpu,
        holder_kind=HolderKind.ATTEMPT,
        holder_id=holder_id,
        acquired_at=T0,
        pre_snapshot={"free_mb": 5000},
    )


def _run(
    run_id: str,
    *,
    kind: HolderKind = HolderKind.ATTEMPT,
    holder: str = "AT1",
    tag: str | None = None,
) -> EngineRun:
    return EngineRun(
        run_id=run_id,
        engine_id="ltx_streaming",
        holder_kind=kind,
        holder_id=holder,
        run_tag=tag or f"studio-{holder}/a1_",
        created_at=T0,
        phase_at=T0,
    )


def test_only_one_lease_can_be_active_per_gpu(db: Database):
    with db.write() as tx:
        repos.insert_lease(tx, _lease("L1"))
        repos.insert_lease(tx, _lease("L9", holder_id="AT9", gpu=1))  # another GPU is independent
    with pytest.raises(IntegrityError, match="UNIQUE"):
        with db.write() as tx:
            repos.insert_lease(tx, _lease("L2", holder_id="AT2"))
    with db.read() as tx:
        assert [lease.lease_id for lease in repos.list_active_leases(tx)] == ["L1", "L9"]


def test_a_released_lease_frees_the_gpu_and_cannot_be_released_twice(db: Database):
    with db.write() as tx:
        repos.insert_lease(tx, _lease("L1"))
    with db.write() as tx:
        repos.release_lease(tx, "L1", "return_unverified", {"stable": False})
    with db.read() as tx:
        released = repos.get_lease(tx, "L1")
        assert repos.get_active_lease(tx, 0) is None
    assert released is not None and not released.active
    assert released.release_reason == "return_unverified" and released.return_snapshot == {
        "stable": False
    }
    with db.write() as tx:
        repos.insert_lease(tx, _lease("L2", holder_id="AT2"))
    with pytest.raises(StaleStateError):
        with db.write() as tx:
            repos.release_lease(tx, "L1", "returned")


def test_engine_runs_are_unique_per_holder_and_per_run_tag(db: Database):
    with db.write() as tx:
        repos.insert_engine_run(tx, _run("R1"))
        repos.insert_engine_run(
            tx, _run("R2", kind=HolderKind.CALIBRATION, tag="studio-cal-AT1/c1_")
        )
    with pytest.raises(IntegrityError, match="UNIQUE"):  # same (holder_kind, holder_id)
        with db.write() as tx:
            repos.insert_engine_run(tx, _run("R3", tag="studio-other/a1_"))
    with pytest.raises(IntegrityError, match="UNIQUE"):  # same run_tag
        with db.write() as tx:
            repos.insert_engine_run(tx, _run("R4", holder="AT4", tag="studio-AT1/a1_"))
    with db.read() as tx:
        assert repos.get_engine_run_for_holder(tx, HolderKind.CALIBRATION, "AT1").run_id == "R2"  # type: ignore[union-attr]


def test_an_engine_run_moves_only_along_the_write_ahead_phases(db: Database):
    launching = _run("R1")
    with db.write() as tx:
        repos.insert_engine_run(tx, launching)
    spawned = replace(
        launching,
        phase=EnginePhase.SPAWNED,
        pid=77,
        process_created_100ns=2**61,
        phase_at=T0 + timedelta(seconds=1),
    )
    with db.write() as tx:
        repos.update_engine_run(tx, launching, spawned)
    with pytest.raises(StaleStateError):  # the stored phase is no longer 'launching'
        with db.write() as tx:
            repos.update_engine_run(
                tx, launching, replace(launching, phase=EnginePhase.LAUNCH_FAILED)
            )
    with pytest.raises(ValueError, match="not allowed"):
        with db.write() as tx:
            repos.update_engine_run(
                tx,
                spawned,
                replace(spawned, phase=EnginePhase.LAUNCHING, pid=None, process_created_100ns=None),
            )
    with db.read() as tx:
        stored = repos.get_engine_run(tx, "R1")
    assert (
        stored == spawned and stored is not None and stored.process_created_100ns == 2**61
    )  # raw FILETIME ticks, never a datetime


def test_the_database_rejects_a_launching_run_with_a_pid(db: Database):
    with pytest.raises(IntegrityError, match="CHECK"):
        with db.write() as tx:
            tx.conn.exec_driver_sql(
                "INSERT INTO engine_runs VALUES ('R1','e','attempt','A','tag','launching',NULL,5,6,NULL,'[]','x','y')"
            )


def test_engine_versions_are_append_only_and_the_newest_wins(db: Database):
    with db.write() as tx:
        for version, source in (
            ("1", VersionSource.DOCTOR),
            (None, VersionSource.SUPERVISOR),
            ("2", VersionSource.DOCTOR),
        ):
            repos.append_engine_version(
                tx,
                EngineVersionObservation(
                    engine_id="comfyui", version=version, observed_at=T0, source=source
                ),
            )
        repos.append_engine_version(
            tx,
            EngineVersionObservation(
                engine_id="ltx_streaming",
                version="abc",
                observed_at=T0,
                source=VersionSource.DOCTOR,
            ),
        )
    with db.read() as tx:
        newest = repos.newest_engine_version(tx, "comfyui")
        assert newest is not None and newest.version == "2" and newest.observation_seq == 3
        assert [o.version for o in repos.list_engine_versions(tx, "comfyui")] == ["1", None, "2"]
    for statement in ("UPDATE engine_versions SET version = 'x'", "DELETE FROM engine_versions"):
        with pytest.raises(Exception, match="append-only"):
            with db.write() as tx:
                tx.conn.exec_driver_sql(statement)


def test_a_state_move_changes_exactly_one_row_or_fails(db: Database):
    sc = scenario()
    take = replace(sc.take, state=TakeState.PLANNED, output_version_ids=())
    with db.write() as tx:
        builders.insert_scenario(
            tx, replace(sc, take=take, attempt=replace(sc.attempt)), with_inputs=False
        )
        # the scenario insert stored the PLANNED take as given
    generating = replace(take, state=TakeState.GENERATING)
    with db.write() as tx:
        repos.update_take(tx, take, generating)
    with pytest.raises(StaleStateError):  # a stale 'before': the row is GENERATING now
        with db.write() as tx:
            repos.update_take(tx, take, replace(take, state=TakeState.CANCELED))
    with db.read() as tx:
        assert repos.get_take(tx, "TK1") == generating


def test_a_move_off_the_domain_table_is_refused(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    canceled = replace(sc.shot, state=ShotState.CANCELED)
    with db.write() as tx:
        repos.update_shot(tx, sc.shot, canceled)
    with pytest.raises(InvalidTransition):  # CANCELED is terminal
        with db.write() as tx:
            repos.update_shot(tx, canceled, replace(canceled, state=ShotState.READY))
    with pytest.raises(ValueError, match="cannot change the key"):
        with db.write() as tx:
            repos.update_shot(tx, canceled, replace(canceled, shot_id="SH2"))


def test_attempt_outputs_are_append_only_and_keep_their_order(db: Database):
    sc = scenario()
    obj2, v2 = builders.second_version(sc)
    take, job, attempt = builders.live_attempt_set()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        repos.insert_object(tx, "P1", obj2)
        repos.insert_version(tx, v2, "P1")
        repos.insert_take(tx, take)
        repos.insert_job(tx, job)
        repos.insert_attempt(tx, attempt)
    ingesting = replace(attempt, state=AttemptState.INGESTING)
    succeeded = replace(
        ingesting,
        state=AttemptState.SUCCEEDED,
        output_version_ids=("V2", "V1"),
        artifact_version_ids=(),
        finished_at=T0 + timedelta(minutes=2),
    )
    with db.write() as tx:
        repos.update_attempt(tx, attempt, ingesting)
        repos.update_attempt(tx, ingesting, succeeded)
    with db.read() as tx:
        assert repos.get_attempt(tx, attempt.attempt_id) == succeeded
    with pytest.raises(ValueError, match="append-only"):
        with db.write() as tx:
            repos.update_attempt(tx, succeeded, replace(succeeded, output_version_ids=("V1",)))


def test_an_object_is_recorded_once_and_a_size_conflict_is_refused(db: Database):
    ref = ObjectRef(sha256="e" * 64, size_bytes=10)
    with db.write() as tx:
        repos.insert_project(tx, scenario().project)
        assert repos.insert_object(tx, "P1", ref) is True
        assert repos.insert_object(tx, "P1", ref) is False
    with pytest.raises(DuplicateRowError):
        with db.write() as tx:
            repos.insert_object(tx, "P1", ObjectRef(sha256="e" * 64, size_bytes=11))


def test_domain_rules_are_mirrored_by_unique_constraints(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    duplicates = [
        lambda tx: repos.insert_slot(
            tx, replace(sc.slot, slot_id="SL2")
        ),  # slot.role_duplicate (active)
        lambda tx: repos.insert_shot(
            tx, replace(sc.shot, shot_id="SH2")
        ),  # shot ordinal within the scene
        lambda tx: repos.insert_scene(
            tx, replace(sc.scene, scene_id="SC2")
        ),  # scene ordinal within the project
        lambda tx: repos.insert_take(
            tx, replace(sc.take, take_id="TK2")
        ),  # take number within the shot
        lambda tx: repos.insert_project(tx, replace(sc.project, project_id="P2")),  # slug
    ]
    for insert in duplicates:
        with pytest.raises(IntegrityError, match="UNIQUE"):
            with db.write() as tx:
                insert(tx)
    with db.write() as tx:  # a RETIRED slot may share the role
        from studio.domain.slots import SlotState

        repos.insert_slot(tx, replace(sc.slot, slot_id="SL2", state=SlotState.RETIRED))


def test_a_lineage_edge_is_unique_even_without_a_role(db: Database):
    sc = scenario()
    obj2, v2 = builders.second_version(sc)
    edge = replace(builders.lineage_edge(), role=None)
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        repos.insert_object(tx, "P1", obj2)
        repos.insert_version(tx, v2, "P1")
        repos.insert_lineage(tx, edge)
    with pytest.raises(IntegrityError, match="UNIQUE"):
        with db.write() as tx:
            repos.insert_lineage(tx, edge)


def test_stop_requests_are_handled_once(db: Database):
    request = StopRequest(
        request_id="SR1",
        target_kind=StopTargetKind.JOB,
        target_id="J1",
        kind=StopKind.CANCEL,
        requested_by="op",
        requested_at=T0,
    )
    with db.write() as tx:
        repos.insert_stop_request(tx, request)
    with db.write() as tx:
        repos.mark_stop_request_handled(tx, "SR1", None)
    with db.read() as tx:
        assert repos.list_pending_stop_requests(tx) == ()
        handled = repos.get_stop_request(tx, "SR1")
    assert handled is not None and handled.handled_at is not None
    with pytest.raises(StaleStateError):
        with db.write() as tx:
            repos.mark_stop_request_handled(tx, "SR1", None)


def test_model_digests_are_keyed_by_path_size_and_mtime(db: Database):
    old = ModelDigest(path="m.bin", size_bytes=1, mtime_ns=5, sha256="1" * 64, computed_at=T0)
    new = replace(old, mtime_ns=6, sha256="2" * 64)
    with db.write() as tx:
        repos.put_model_digest(tx, old)
        repos.put_model_digest(tx, new)
    with db.read() as tx:
        assert repos.get_model_digest(tx, "m.bin", 1, 5) == old
        assert repos.get_model_digest(tx, "m.bin", 1, 6) == new
        assert repos.get_model_digest(tx, "m.bin", 1, 7) is None
    with pytest.raises(IntegrityError):
        with db.write() as tx:
            repos.put_model_digest(tx, old)


def test_a_write_outside_a_write_transaction_is_refused(db: Database):
    with db.read() as tx, pytest.raises(RuntimeError, match="write transaction"):
        repos.insert_project(tx, scenario().project)


def test_busy_timeout_lets_a_second_writer_wait_then_fail(env, db: Database):
    other = env.open(busy_timeout_ms=50)
    with db.write() as tx:
        repos.insert_project(tx, scenario().project)
        with pytest.raises(Exception, match="locked"):
            with other.write():
                pass
    other.close()
    assert sqlite3.sqlite_version


# ---------------------------------------------------------------- F-6: creation-time columns are frozen


def _scenario_in(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    return sc


def test_a_take_move_cannot_rewrite_the_seed_the_fingerprints_or_the_shot(db: Database):
    sc = scenario()
    take = replace(sc.take, state=TakeState.PLANNED, output_version_ids=())
    with db.write() as tx:
        builders.insert_scenario(tx, replace(sc, take=take), with_inputs=False)
    other_fp = replace(take.task_fingerprint, digest="7" * 64)
    other_id = replace(take.identity_hash, digest="6" * 64)
    for changed in (
        replace(take, state=TakeState.GENERATING, seed=take.seed + 1),
        replace(take, state=TakeState.GENERATING, task_fingerprint=other_fp),
        replace(take, state=TakeState.GENERATING, identity_hash=other_id),
        replace(take, state=TakeState.GENERATING, shot_id="SH2"),
    ):
        with pytest.raises(ValueError, match="creation-time columns"):
            with db.write() as tx:
                repos.update_take(tx, take, changed)
    with db.read() as tx:
        assert repos.get_take(tx, "TK1") == take  # nothing was written, no event either
    with db.write() as tx:  # the allowed part of a move still works
        repos.update_take(tx, take, replace(take, state=TakeState.GENERATING))


def test_a_job_move_cannot_rewrite_the_task_or_the_fingerprints(db: Database):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        _, job, _ = builders.insert_live(tx)
    assert job.task_fingerprint is not None
    other_task = builders.task(99)
    other_fp = replace(job.task_fingerprint, digest="5" * 64)
    for changed in (
        replace(job, state=JobState.INGESTING, task=other_task),
        replace(job, state=JobState.INGESTING, task_fingerprint=other_fp),
    ):
        with pytest.raises(ValueError, match="creation-time columns"):
            with db.write() as tx:
                repos.update_job(tx, job, changed)
    with db.read() as tx:
        assert repos.get_job(tx, job.job_id) == job
    with db.write() as tx:
        repos.update_job(tx, job, replace(job, state=JobState.INGESTING))


def _resolution_set(*, resolved: bool):
    """A GENERATING take and its job: UNRESOLVED (READY, no seed, no fingerprints) or RESOLVED (RUNNING),
    plus the resolved form of the job and the text of its fingerprint inputs."""
    from studio.persistence.codec import encode_fingerprint_inputs

    take, resolved_job, _ = builders.live_attempt_set()
    inputs = encode_fingerprint_inputs(*scenario(11).fingerprint_inputs)
    unresolved_task = replace(
        resolved_job.task, creative=replace(resolved_job.task.creative, seed=None)
    )
    unresolved = replace(
        resolved_job,
        state=JobState.READY,
        task=unresolved_task,
        identity_hash=None,
        task_fingerprint=None,
    )
    return take, (resolved_job if resolved else unresolved), resolved_job, inputs


def test_an_unresolved_job_can_be_resolved_by_its_move(db: Database):
    take, unresolved, resolved_job, inputs = _resolution_set(resolved=False)
    assert not unresolved.task.is_resolved
    after = replace(resolved_job, state=JobState.WAITING_RESOURCES)
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        repos.insert_take(tx, take)
        repos.insert_job(tx, unresolved)
    with db.write() as tx:
        repos.update_job(tx, unresolved, after, fingerprint_inputs_json=inputs)
    with db.read() as tx:
        assert (
            repos.get_job(tx, after.job_id) == after
        )  # decode re-checks the fingerprints against the inputs
        stored = tx.conn.execute(
            select(schema.jobs.c.fingerprint_inputs_json).where(
                schema.jobs.c.job_id == after.job_id
            )
        ).scalar_one()
    assert stored == inputs


def test_a_resolved_job_move_cannot_rewrite_its_task_or_fingerprints_or_inputs(db: Database):
    take, job, _, inputs = _resolution_set(resolved=True)
    assert job.task_fingerprint is not None and job.identity_hash is not None
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        repos.insert_take(tx, take)
        repos.insert_job(tx, job, inputs)
    other_inputs = inputs.replace('"template_sha256"', '"template_sha256_x"')
    assert other_inputs != inputs
    attempts = (
        ({"task": builders.task(99)}, None),
        ({"task_fingerprint": replace(job.task_fingerprint, digest="5" * 64)}, None),
        ({"identity_hash": replace(job.identity_hash, digest="6" * 64)}, None),
        ({}, other_inputs),
    )
    for over, new_inputs in attempts:
        with pytest.raises(ValueError, match="creation-time columns"):
            with db.write() as tx:
                repos.update_job(
                    tx,
                    job,
                    replace(job, state=JobState.INGESTING, **over),
                    fingerprint_inputs_json=new_inputs,
                )
    with db.read() as tx:
        assert repos.get_job(tx, job.job_id) == job
    with db.write() as tx:  # the same inputs text is not a change
        repos.update_job(
            tx, job, replace(job, state=JobState.INGESTING), fingerprint_inputs_json=inputs
        )


def test_a_resolved_job_move_cannot_rewrite_its_recovery_policy(db: Database):
    from studio.domain.recovery import RecoveryPolicySnapshot

    take, job, _, inputs = _resolution_set(resolved=True)
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        repos.insert_take(tx, take)
        repos.insert_job(tx, job, inputs)
    other = RecoveryPolicySnapshot(
        source="binding:test", max_infrastructure_retries=9, max_resumes=9, max_resume_depth=9
    )
    assert other != job.recovery_policy
    with pytest.raises(ValueError, match="creation-time columns"):
        with db.write() as tx:
            repos.update_job(tx, job, replace(job, state=JobState.INGESTING, recovery_policy=other))
    with db.read() as tx:
        assert repos.get_job(tx, job.job_id) == job


def test_an_attempt_move_cannot_rewrite_its_number_or_its_initiator(db: Database):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
        _, _, attempt = builders.insert_live(tx)
    running = attempt
    for changed in (replace(running, state=AttemptState.INGESTING, job_id="J9"),):
        with pytest.raises(ValueError, match="creation-time columns"):
            with db.write() as tx:
                repos.update_attempt(tx, running, changed)
    with db.write() as tx:
        repos.update_attempt(tx, running, replace(running, state=AttemptState.INGESTING))


def test_a_shot_move_cannot_move_the_shot_to_another_scene(db: Database):
    sc = _scenario_in(db)
    with pytest.raises(ValueError, match="creation-time columns"):
        with db.write() as tx:
            repos.update_shot(
                tx, sc.shot, replace(sc.shot, state=ShotState.CANCELED, scene_id="SC2")
            )


def test_every_frozen_column_exists_in_its_table():
    from studio.persistence import schema
    from studio.persistence.repos import FROZEN_COLUMNS

    for table, columns in FROZEN_COLUMNS.items():
        assert set(columns) <= set(schema.metadata.tables[table].c.keys()), table


# ---------------------------------------------------------------- F-7: the calibration edge table


def _calibration(state: CalibrationState, **over):
    return CalibrationRun(
        run_id="CR1",
        binding_id="ltx_streaming.ltx25.t2v",
        engine_id="ltx_streaming",
        state=state,
        plan={"frames": 17},
        plan_token="a" * 64,
        planned_at=T0,
        **over,
    )


def test_a_calibration_edge_outside_the_table_of_section_5_2_is_refused(db: Database):
    planned = _calibration(CalibrationState.PLANNED)
    with db.write() as tx:
        repos.insert_calibration_run(tx, planned)
    authorized = _calibration(
        CalibrationState.AUTHORIZED, authorized_by="operator", authorized_at=T0, max_minutes=30
    )
    with pytest.raises(ValueError, match="not an edge"):
        with db.write() as tx:  # PLANNED -> RUNNING skips the authorization
            repos.update_calibration_run(
                tx, planned, replace(authorized, state=CalibrationState.RUNNING)
            )
    with pytest.raises(ValueError, match="not an edge"):
        with db.write() as tx:  # a terminal state has no way out
            repos.update_calibration_run(
                tx, replace(planned, state=CalibrationState.EXPIRED), planned
            )
    with db.write() as tx:  # PLANNED -> AUTHORIZED is an edge
        repos.update_calibration_run(tx, planned, authorized)
    with db.read() as tx:
        assert repos.get_calibration_run(tx, "CR1") == authorized


def test_the_calibration_edge_table_has_no_edge_out_of_a_terminal_state():
    from studio.persistence.vocab import CALIBRATION_EDGES

    terminal = {
        CalibrationState.COMPLETED,
        CalibrationState.ABORTED,
        CalibrationState.FAILED,
        CalibrationState.EXPIRED,
    }
    assert set(CALIBRATION_EDGES) == set(CalibrationState)
    assert all(CALIBRATION_EDGES[s] == frozenset() for s in terminal)
    assert sum(len(v) for v in CALIBRATION_EDGES.values()) == 8


# ---------------------------------------------------------------- F-10: one current approval per subject


def test_the_database_mirrors_approval_multiple_current(db: Database):
    sc = _scenario_in(db)
    with pytest.raises(IntegrityError, match="UNIQUE"):
        with db.write() as tx:
            repos.insert_approval(tx, replace(sc.review, approval_id="AP7"), "P1")
    with (
        db.write() as tx
    ):  # a canceled approval is not current: any number may sit beside the live one
        repos.insert_approval(
            tx, replace(sc.review, approval_id="AP7", state=ApprovalState.CANCELED), "P1"
        )
        repos.insert_approval(
            tx, replace(sc.review, approval_id="AP8", state=ApprovalState.CANCELED), "P1"
        )
    with db.read() as tx:
        sql = tx.conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'uq_approvals_current'"
        ).scalar_one()
    # exactly the domain's "current" states
    assert "'pending', 'approved', 'rejected'" in sql and "stale" not in sql
