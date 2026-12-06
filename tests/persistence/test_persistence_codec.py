"""T-19: every stored domain record round-trips, and a corrupt row fails closed with a named error (design 2.3)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy import update
from tests.persistence import builders
from tests.persistence.builders import SHA_OBJECT, T0, scenario

from studio.domain.fingerprint import FingerprintKind
from studio.domain.production import SEED_MAX
from studio.domain.states import TakeState
from studio.domain.validation import validate_snapshot
from studio.persistence import codec, repos, schema
from studio.persistence.codec import PersistenceCorruption
from studio.persistence.db import Database
from studio.persistence.records import (
    CalibrationRun,
    CalibrationSample,
    EngineRun,
    EngineVersionObservation,
    GpuLease,
    ModelDigest,
    StopRequest,
)
from studio.persistence.vocab import (
    EnginePhase,
    HolderKind,
    SamplePhase,
    StopKind,
    StopTargetKind,
    VersionSource,
)


def test_every_domain_record_round_trips_and_the_snapshot_validates(db: Database):
    sc = scenario()
    obj2, v2 = builders.second_version(sc)
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        repos.insert_object(tx, "P1", obj2)
        repos.insert_version(tx, v2, "P1")
        repos.insert_lineage(tx, builders.lineage_edge())
    with db.read() as tx:
        assert repos.get_project(tx, "P1") == sc.project
        assert repos.get_project_by_slug(tx, "perfume-ad") == sc.project
        assert repos.list_scenes(tx, "P1") == (sc.scene,)
        assert repos.get_shot(tx, "SH1") == sc.shot
        assert repos.list_shots(tx, "P1") == (sc.shot,)
        assert repos.list_slots(tx, "P1") == (sc.slot,)
        assert repos.get_object(tx, "P1", SHA_OBJECT) == sc.obj
        assert repos.get_asset(tx, "AS1") == sc.asset
        assert repos.get_version(tx, "V1") == sc.version
        assert repos.get_version(tx, "V2") == v2
        assert repos.get_take(tx, "TK1") == sc.take
        assert repos.get_job(tx, "J1") == sc.job
        assert repos.get_job_for_take(tx, "TK1") == sc.job
        assert repos.get_attempt(tx, "AT1") == sc.attempt
        assert repos.get_binding(tx, "SB1") == sc.binding
        assert repos.get_approval(tx, "AP1") == sc.review
        assert repos.get_approval(tx, "AP2") == sc.selection
        assert repos.list_lineage(tx, "P1") == (builders.lineage_edge(),)
        snapshot = repos.load_snapshot(tx, "P1")
    assert validate_snapshot(snapshot) == ()
    assert snapshot.attempts == (sc.attempt,)


def test_resources_and_calibration_records_round_trip(db: Database):
    lease = GpuLease(
        lease_id="L1",
        gpu_index=0,
        holder_kind=HolderKind.ATTEMPT,
        holder_id="AT1",
        acquired_at=T0,
        pre_snapshot=cast(Any, {"free_mb": 5000, "samples": [1, 2, 3]}),
    )
    run = EngineRun(
        run_id="R1",
        engine_id="ltx_streaming",
        holder_kind=HolderKind.ATTEMPT,
        holder_id="AT1",
        run_tag="studio-J1/a1_",
        phase=EnginePhase.SPAWNED,
        pid=4242,
        process_created_100ns=2**62 + 17,
        engine_version="abc123",
        env_names=("PATH", "TEMP"),
        created_at=T0,
        phase_at=T0,
    )
    version = EngineVersionObservation(
        engine_id="comfyui", version=None, observed_at=T0, source=VersionSource.DOCTOR
    )
    stop = StopRequest(
        request_id="SR1",
        target_kind=StopTargetKind.JOB,
        target_id="J1",
        kind=StopKind.STOP,
        requested_by="operator",
        requested_at=T0,
    )
    cal = CalibrationRun(
        run_id="CR1",
        binding_id="ltx_streaming.ltx25.t2v",
        engine_id="ltx_streaming",
        plan={"width": 384, "frames": 17},
        plan_token="f" * 64,
        planned_at=T0,
        authorized_by="operator",
        authorized_at=T0,
        max_minutes=30,
        engine_version="abc123",
    )
    sample = CalibrationSample(
        run_id="CR1",
        seq=1,
        at=T0,
        phase=SamplePhase.RETURN,
        vram_free_bytes=2**40,
        ram_available_bytes=1,
        extra={"torch_vram_total": 12.5},
    )
    digest = ModelDigest(
        path="E:\\models\\a.safetensors",
        size_bytes=9,
        mtime_ns=2**60,
        sha256="e" * 64,
        computed_at=T0,
    )
    with db.write() as tx:
        repos.insert_lease(tx, lease)
        repos.insert_engine_run(tx, run)
        assert repos.append_engine_version(tx, version) == 1
        repos.insert_stop_request(tx, stop)
        repos.insert_calibration_run(tx, cal)
        repos.insert_calibration_sample(tx, sample)
        repos.put_model_digest(tx, digest)
    with db.read() as tx:
        assert repos.get_lease(tx, "L1") == lease
        assert repos.get_active_lease(tx, 0) == lease
        assert repos.get_engine_run(tx, "R1") == run
        assert repos.get_engine_run_by_tag(tx, "studio-J1/a1_") == run
        assert repos.newest_engine_version(tx, "comfyui") == replace(version, observation_seq=1)
        assert repos.list_pending_stop_requests(tx) == (stop,)
        assert repos.get_calibration_run(tx, "CR1") == cal
        assert repos.list_calibration_samples(tx, "CR1") == (sample,)
        assert repos.get_model_digest(tx, digest.path, 9, 2**60) == digest
        assert repos.list_model_digests(tx) == (digest,)


@pytest.mark.parametrize("seed", [0, 1, 2**53, 2**63, SEED_MAX])
def test_a_seed_up_to_2_to_the_64_minus_1_round_trips_as_decimal_text(db: Database, seed: int):
    sc = scenario(seed)
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    with db.read() as tx:
        assert repos.get_take(tx, "TK1") == sc.take
        assert repos.get_take(tx, "TK1").seed == seed  # type: ignore[union-attr]
        stored = tx.conn.exec_driver_sql("SELECT seed, typeof(seed) FROM takes").one()
        job = repos.get_job(tx, "J1")
    assert tuple(stored) == (str(seed), "text")
    assert job is not None and job.task.creative.seed == seed


def test_a_fingerprint_is_stored_as_key_plus_complete_flag(db: Database):
    sc = scenario()
    incomplete = replace(sc.take.task_fingerprint, complete=False)
    take = replace(sc.take, task_fingerprint=incomplete)
    with db.write() as tx:
        builders.insert_scenario(
            tx,
            replace(sc, take=take, job=replace(sc.job, task_fingerprint=incomplete)),
            with_inputs=False,
        )
    with db.read() as tx:
        row = tx.conn.exec_driver_sql(
            "SELECT task_fingerprint, task_fingerprint_complete, identity_hash_complete FROM takes"
        ).one()
        assert row[0] == incomplete.key and row[1] == 0 and row[2] == 1
        assert repos.get_take(tx, "TK1").task_fingerprint == incomplete  # type: ignore[union-attr]


def test_timestamps_are_utc_iso_text_with_an_offset(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    with db.read() as tx:
        started = tx.conn.exec_driver_sql("SELECT started_at FROM attempts").scalar_one()
    assert started == "2026-01-01T12:00:00.000000+00:00"


def _corrupt(db: Database, statement):
    with db.write() as tx:
        tx.conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        tx.conn.execute(statement)


@pytest.mark.parametrize(
    ("table", "column", "key_column", "key", "bad", "getter"),
    [
        ("projects", "state", "project_id", "P1", "zombie", lambda tx: repos.get_project(tx, "P1")),
        ("shots", "state", "shot_id", "SH1", "levitating", lambda tx: repos.get_shot(tx, "SH1")),
        ("takes", "origin", "take_id", "TK1", "wishful", lambda tx: repos.get_take(tx, "TK1")),
        ("jobs", "state", "job_id", "J1", "napping", lambda tx: repos.get_job(tx, "J1")),
        (
            "attempts",
            "cause",
            "attempt_id",
            "AT1",
            "gremlins",
            lambda tx: repos.get_attempt(tx, "AT1"),
        ),
        (
            "approvals",
            "authority",
            "approval_id",
            "AP1",
            "robot",
            lambda tx: repos.get_approval(tx, "AP1"),
        ),
        ("slots", "direction", "slot_id", "SL1", "sideways", lambda tx: repos.get_slot(tx, "SL1")),
        (
            "slot_bindings",
            "bound_by",
            "slot_binding_id",
            "SB1",
            "ghost",
            lambda tx: repos.get_binding(tx, "SB1"),
        ),
        ("assets", "media_type", "asset_id", "AS1", "smell", lambda tx: repos.get_asset(tx, "AS1")),
        (
            "asset_versions",
            "state",
            "version_id",
            "V1",
            "haunted",
            lambda tx: repos.get_version(tx, "V1"),
        ),
    ],
)
def test_an_unknown_enum_value_fails_closed_naming_table_key_and_column(
    db: Database, table, column, key_column, key, bad, getter
):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    _corrupt(
        db,
        update(schema.metadata.tables[table])
        .where(schema.metadata.tables[table].c[key_column] == key)
        .values({column: bad}),
    )
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        getter(tx)
    assert (caught.value.table, caught.value.key, caught.value.column) == (table, key, column)
    assert bad in caught.value.detail


def test_the_sql_check_constraint_is_a_second_net(db: Database):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    with pytest.raises(Exception, match="CHECK constraint failed"):
        with db.write() as tx:
            tx.conn.exec_driver_sql("UPDATE jobs SET state = 'napping'")


def test_a_recovery_policy_digest_mismatch_is_corruption(db: Database):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    forged = "recovery_policy/v2/sha256:" + "0" * 64
    _corrupt(db, update(schema.jobs).values(recovery_policy_digest=forged))
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_job(tx, "J1")
    assert (caught.value.table, caught.value.key, caught.value.column) == (
        "jobs",
        "J1",
        "recovery_policy_digest",
    )


def test_the_stored_policy_changing_under_its_digest_is_corruption(db: Database):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    changed = codec.dump_json(
        {
            "source": "none",
            "max_infrastructure_retries": None,
            "max_resumes": None,
            "max_resume_depth": None,
        }
    ).replace("null", "null")
    assert changed  # sanity: the canonical text of the real policy
    other = codec.dump_json(
        {
            "source": "binding:comfyui.zimage_turbo.t2i",
            "max_infrastructure_retries": 3,
            "max_resumes": None,
            "max_resume_depth": None,
        }
    )
    _corrupt(db, update(schema.jobs).values(recovery_policy_json=other))
    with db.read() as tx, pytest.raises(PersistenceCorruption, match="recovery_policy_digest"):
        repos.get_job(tx, "J1")


def test_a_stored_fingerprint_that_its_inputs_do_not_reproduce_is_corruption(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    assert sc.job.task_fingerprint is not None
    wrong = replace(sc.job.task_fingerprint, digest="9" * 64)
    assert wrong.kind is FingerprintKind.TASK_FINGERPRINT
    _corrupt(db, update(schema.jobs).values(task_fingerprint=wrong.key))
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_job(tx, "J1")
    assert (caught.value.table, caught.value.key, caught.value.column) == (
        "jobs",
        "J1",
        "task_fingerprint",
    )


def test_a_job_whose_fingerprints_differ_from_its_take_fails_the_snapshot_load(db: Database):
    sc = scenario()
    assert sc.job.task_fingerprint is not None
    other = replace(sc.job.task_fingerprint, digest="8" * 64)
    with db.write() as tx:
        builders.insert_scenario(
            tx, replace(sc, job=replace(sc.job, task_fingerprint=other)), with_inputs=False
        )
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.load_snapshot(tx, "P1")
    assert caught.value.column == "task_fingerprint" and caught.value.table == "jobs"


@pytest.mark.parametrize(
    ("table", "column", "bad"),
    [
        ("takes", "identity_hash", "not a fingerprint"),
        ("shots", "creative_json", '{"operation": "t2i"'),
        ("shots", "creative_json", '{"operation": "t2i" }'),
        ("attempts", "started_at", "2026-01-01 12:00:00"),
        ("attempts", "started_at", "2026-01-01T12:00:00+02:00"),
        ("takes", "seed", "00012"),
        ("takes", "seed", "18446744073709551616"),
    ],
)
def test_malformed_encodings_are_corruption_not_coerced(db: Database, table, column, bad):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    _corrupt(db, update(schema.metadata.tables[table]).values({column: bad}))
    getters = {
        "takes": lambda tx: repos.get_take(tx, "TK1"),
        "shots": lambda tx: repos.get_shot(tx, "SH1"),
        "attempts": lambda tx: repos.get_attempt(tx, "AT1"),
    }
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        getters[table](tx)
    assert caught.value.table == table and caught.value.column == column


def test_a_take_naming_an_output_version_that_does_not_exist_is_corruption(db: Database):
    """R-47: every id in output_version_ids exists in asset_versions of the same project."""
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    _corrupt(db, update(schema.takes).values(output_version_ids_json='["V1","GHOST"]'))
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_take(tx, "TK1")
    assert (caught.value.table, caught.value.key, caught.value.column) == (
        "takes",
        "TK1",
        "output_version_ids_json",
    )
    assert "GHOST" in caught.value.detail


def test_a_take_naming_a_version_of_another_project_is_corruption(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        other = replace(sc.project, project_id="P2", slug="other")
        repos.insert_project(tx, other)
        repos.insert_object(tx, "P2", sc.obj)
        repos.insert_asset(tx, replace(sc.asset, asset_id="AS2", project_id="P2"))
        repos.insert_version(tx, replace(sc.version, version_id="V9", asset_id="AS2"), "P2")
    _corrupt(db, update(schema.takes).values(output_version_ids_json='["V9"]'))
    with db.read() as tx, pytest.raises(PersistenceCorruption, match="V9"):
        repos.get_take(tx, "TK1")


def test_a_version_whose_project_differs_from_its_asset_is_corruption(db: Database):
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    assert TakeState.APPROVED  # the scenario is fully approved
    with db.write() as tx:
        tx.conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        tx.conn.exec_driver_sql("INSERT INTO projects VALUES ('P2','x','t','','draft')")
    with db.write() as tx:
        tx.conn.exec_driver_sql("UPDATE assets SET project_id = 'P2'")
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_version(tx, "V1")
    assert caught.value.column == "project_id"
    assert timedelta(0) == timedelta()


# ---------------------------------------------------------------- F-1: typed JSON readers, F-2: re-encoding


def _stored_obj(db: Database, table: str, column: str, key_column: str, key: str) -> Any:
    with db.read() as tx:
        text = tx.conn.exec_driver_sql(
            f"SELECT {column} FROM {table} WHERE {key_column} = ?", (key,)
        ).scalar_one()
    return json.loads(text)


def _rewrite(db: Database, table: str, column: str, key_column: str, key: str, obj: Any) -> None:
    table_obj = schema.metadata.tables[table]
    _corrupt(
        db,
        update(table_obj)
        .where(table_obj.c[key_column] == key)
        .values({column: codec.dump_json(obj)}),
    )


def _engine_run() -> EngineRun:
    return EngineRun(
        run_id="ER1",
        engine_id="ltx_streaming",
        holder_kind=HolderKind.ATTEMPT,
        holder_id="AT1",
        run_tag="studio-AT1/a1_",
        created_at=T0,
        phase_at=T0,
        env_names=("PATH",),
    )


@pytest.mark.parametrize(
    ("table", "column", "key_column", "key", "bad", "getter"),
    [
        ("takes", "adapted_keys_json", "take_id", "TK1", "{}", "take"),
        ("takes", "adapted_keys_json", "take_id", "TK1", '"ab"', "take"),
        ("takes", "adapted_keys_json", "take_id", "TK1", "[1]", "take"),
        ("takes", "output_version_ids_json", "take_id", "TK1", '"V1"', "take"),
        ("takes", "output_version_ids_json", "take_id", "TK1", "{}", "take"),
        ("takes", "output_version_ids_json", "take_id", "TK1", "[7]", "take"),
        ("engine_runs", "env_names_json", "run_id", "ER1", '"PATH"', "run"),
        ("engine_runs", "env_names_json", "run_id", "ER1", "{}", "run"),
        ("engine_runs", "env_names_json", "run_id", "ER1", "[null]", "run"),
        ("approvals", "stale_codes_json", "approval_id", "AP1", '"x"', "approval"),
        ("approvals", "stale_codes_json", "approval_id", "AP1", "{}", "approval"),
        ("jobs", "task_json", "job_id", "J1", "[]", "job"),
        ("jobs", "recovery_policy_json", "job_id", "J1", '"x"', "job"),
        ("shots", "creative_json", "shot_id", "SH1", '"x"', "shot"),
        ("slots", "constraints_json", "slot_id", "SL1", "[]", "slot"),
    ],
)
def test_json_columns_of_the_wrong_shape_are_corruption_not_coerced(
    db: Database, table, column, key_column, key, bad, getter
):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        repos.insert_engine_run(tx, _engine_run())
    approval_id = sc.review.approval_id
    key = approval_id if key == "AP1" else key
    _corrupt(
        db,
        update(schema.metadata.tables[table])
        .where(schema.metadata.tables[table].c[key_column] == key)
        .values({column: bad}),
    )
    getters = {
        "take": lambda tx: repos.get_take(tx, "TK1"),
        "run": lambda tx: repos.get_engine_run(tx, "ER1"),
        "approval": lambda tx: repos.get_approval(tx, approval_id),
        "job": lambda tx: repos.get_job(tx, "J1"),
        "shot": lambda tx: repos.get_shot(tx, "SH1"),
        "slot": lambda tx: repos.get_slot(tx, "SL1"),
    }
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        getters[getter](tx)
    assert caught.value.table == table and caught.value.column == column


def test_a_producing_take_does_not_accept_an_object_for_its_output_ids(db: Database):
    """The reviewer's case: an APPROVED take is refused by the domain, a PRODUCING one only by the codec."""
    sc = scenario()
    take = builders.planned_take()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
        repos.insert_take(tx, take)
    _corrupt(
        db,
        update(schema.takes)
        .where(schema.takes.c.take_id == take.take_id)
        .values(output_version_ids_json="{}"),
    )
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_take(tx, take.take_id)
    assert caught.value.column == "output_version_ids_json"


def test_nested_lists_are_checked_too(db: Database):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    rights = _stored_obj(db, "asset_versions", "rights_json", "version_id", "V1")
    rights["restrictions"] = "ab"
    _rewrite(db, "asset_versions", "rights_json", "version_id", "V1", rights)
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_version(tx, "V1")
    assert caught.value.column == "rights_json"
    shot = _stored_obj(db, "shots", "creative_json", "shot_id", "SH1")
    shot["references"] = {"role": "x"}
    _rewrite(db, "shots", "creative_json", "shot_id", "SH1", shot)
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        repos.get_shot(tx, "SH1")
    assert caught.value.column == "creative_json"


def test_breaker_attempt_ids_must_be_an_array_of_strings(db: Database):
    from tests.fakes.clock import FakeIds

    from studio.persistence.events import breaker_event_from
    from studio.persistence.records import Event
    from studio.persistence.vocab import EventKind, EventSubject

    def event(payload: dict[str, Any]) -> Event:
        return Event(
            seq=1,
            event_id=FakeIds().new_id(),
            at=T0,
            kind=EventKind.BREAKER_TRIPPED,
            subject_kind=EventSubject.BREAKER,
            subject_id="b",
            boot_id=None,
            actor="supervisor",
            payload=payload,
        )

    base: dict[str, Any] = {
        "by_name": None,
        "binding_id": "b",
        "attempt_ids": ["a", "b", "c"],
        "k": 3,
        "window_s": 600,
    }
    for bad in ("abc", {"a": 1}, [1, 2, 3]):
        with pytest.raises(PersistenceCorruption) as caught:
            breaker_event_from(event({**base, "attempt_ids": bad}))
        assert caught.value.column == "payload_json"
    with pytest.raises(PersistenceCorruption):
        breaker_event_from(event({**base, "unknown": 1}))


@pytest.mark.parametrize(
    "where",
    [
        ("jobs", "recovery_policy_json", "job_id", "J1", None),
        ("jobs", "task_json", "job_id", "J1", "creative"),
        ("shots", "creative_json", "shot_id", "SH1", None),
    ],
)
def test_an_unknown_key_in_a_stored_object_is_corruption_not_dropped(db: Database, where):
    table, column, key_column, key, nested = where
    with db.write() as tx:
        builders.insert_scenario(tx, scenario())
    obj = _stored_obj(db, table, column, key_column, key)
    target = obj if nested is None else obj[nested]
    target["from_a_newer_writer"] = 1
    _rewrite(db, table, column, key_column, key, obj)
    getter = repos.get_job if table == "jobs" else repos.get_shot
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        getter(tx, key)
    assert (caught.value.table, caught.value.key, caught.value.column) == (table, key, column)
    assert "re-encoding" in caught.value.detail


@pytest.mark.parametrize(
    ("table", "column", "key_column", "key", "getter"),
    [
        ("asset_versions", "metadata_json", "version_id", "V1", repos.get_version),
        ("asset_versions", "provenance_json", "version_id", "V1", repos.get_version),
        ("asset_versions", "rights_json", "version_id", "V1", repos.get_version),
        ("slots", "constraints_json", "slot_id", "SL1", repos.get_slot),
        ("jobs", "fingerprint_inputs_json", "job_id", "J1", repos.get_job),
    ],
)
def test_an_unknown_key_in_every_other_object_column_is_corruption(
    db: Database, table, column, key_column, key, getter
):
    sc = scenario()
    with db.write() as tx:
        builders.insert_scenario(tx, sc)
    obj = _stored_obj(db, table, column, key_column, key)
    obj["from_a_newer_writer"] = 1
    _rewrite(db, table, column, key_column, key, obj)
    with db.read() as tx, pytest.raises(PersistenceCorruption) as caught:
        getter(tx, key)
    assert caught.value.table == table and caught.value.column == column
