"""Validation fixes: DM-1 (blocked jobs), DM-3 (job inputs), DM-11 (provenance), MIN-1 (media metadata)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from studio.domain.assets import (
    Asset,
    AssetRef,
    AssetVersion,
    MediaMetadata,
    ObjectRef,
    Provenance,
    ProvenanceOrigin,
    check_metadata_for,
)
from studio.domain.errors import DomainValidationError
from studio.domain.fingerprint import Fingerprint, FingerprintKind
from studio.domain.production import CreativeSpec, Project
from studio.domain.recovery import (
    AttemptEndCause,
    AttemptInitiator,
    ErrorClass,
    RecoveryPolicySnapshot,
)
from studio.domain.states import AssetState, AttemptState, JobState
from studio.domain.validation import DomainSnapshot, validate_snapshot
from studio.domain.vocab import MediaType, Operation
from studio.domain.workflow import Attempt, Job, TaskSpec

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
SHA_A, SHA_B = "11" * 32, "22" * 32
IDENT = Fingerprint(kind=FingerprintKind.CREATIVE_IDENTITY, digest="aa" * 32)
OTHER_IDENT = Fingerprint(kind=FingerprintKind.CREATIVE_IDENTITY, digest="cc" * 32)
TASKFP = Fingerprint(kind=FingerprintKind.TASK_FINGERPRINT, digest="bb" * 32)


def job(state: JobState = JobState.QUEUED, job_id: str = "job_1", **kw: Any) -> Job:
    base: dict[str, Any] = {
        "job_id": job_id,
        "project_id": "proj_1",
        "task": TaskSpec(creative=CreativeSpec(operation=Operation.I2I, binding_id="c.x", seed=1)),
        "state": state,
        "identity_hash": IDENT,
        "task_fingerprint": TASKFP,
        "recovery_policy": RecoveryPolicySnapshot.no_automatic_recovery(),
    }
    base.update(kw)
    return Job(**base)


def attempt(state: AttemptState, **kw: Any) -> Attempt:
    base: dict[str, Any] = {
        "attempt_id": "att_1",
        "job_id": "job_1",
        "number": 1,
        "initiated_by": AttemptInitiator.AUTOMATIC,
        "state": state,
    }
    if state is not AttemptState.PENDING:
        base["started_at"] = T0
    if state in (AttemptState.INTERRUPTED, AttemptState.SUCCEEDED, AttemptState.CANCELED):
        base["finished_at"] = T0
    if state is AttemptState.INTERRUPTED:
        base["cause"] = AttemptEndCause.STUDIO_PROCESS
    base.update(kw)
    return Attempt(**base)


def asset(asset_id: str = "asset_1") -> Asset:
    base: dict[str, Any] = {
        "asset_id": asset_id,
        "project_id": "proj_1",
        "media_type": MediaType.IMAGE,
        "name": asset_id,
    }
    return Asset(**base)


def version(
    version_id: str = "ver_1", provenance: Provenance | None = None, **kw: Any
) -> AssetVersion:
    base: dict[str, Any] = {
        "version_id": version_id,
        "asset_id": "asset_1",
        "version_number": 1,
        "state": AssetState.AVAILABLE,
        "object_ref": ObjectRef(sha256=SHA_A, size_bytes=1),
        "provenance": provenance
        or Provenance(origin=ProvenanceOrigin.IMPORTED, source_description="disk"),
    }
    base.update(kw)
    return AssetVersion(**base)


def codes(**parts: Any) -> list[str]:
    project: dict[str, Any] = {"project_id": "proj_1", "slug": "p", "title": "T"}
    return [i.code for i in validate_snapshot(DomainSnapshot(project=Project(**project), **parts))]


# ---------------------------------------------------------------- DM-1: queued and blocked jobs


@pytest.mark.parametrize("state", [AttemptState.INTERRUPTED, AttemptState.CANCELED])
def test_a_blocked_job_may_keep_terminal_attempts(state: AttemptState) -> None:
    assert codes(jobs=(job(JobState.BLOCKED),), attempts=(attempt(state),)) == []


def test_a_blocked_job_has_no_live_attempt() -> None:
    found = codes(jobs=(job(JobState.BLOCKED),), attempts=(attempt(AttemptState.PENDING),))
    assert found == ["state.job_attempts"]


def test_a_queued_job_has_no_attempts() -> None:
    found = codes(jobs=(job(JobState.QUEUED),), attempts=(attempt(AttemptState.CANCELED),))
    assert found == ["state.job_attempts"]


# ---------------------------------------------------------------- DM-3: job task references


def _with_ref(state: JobState = JobState.READY, **ref_kw: Any) -> Job:
    base: dict[str, Any] = {
        "role": "source",
        "asset_id": "asset_1",
        "version_id": "ver_1",
        "sha256": SHA_A,
    }
    base.update(ref_kw)
    spec = CreativeSpec(
        operation=Operation.I2I, binding_id="c.x", seed=1, references=(AssetRef(**base),)
    )
    return job(state, task=TaskSpec(creative=spec))


def _inputs(subject: Job, **version_kw: Any) -> list[str]:
    return codes(
        jobs=(subject,),
        assets=(asset(), asset("asset_2")),
        asset_versions=(version(**version_kw),),
    )


def test_job_inputs_are_fully_checked() -> None:
    assert _inputs(_with_ref()) == []
    assert _inputs(_with_ref(asset_id="asset_9")) == ["ref.missing", "ref.mismatch"]
    assert _inputs(_with_ref(asset_id="asset_2")) == ["ref.mismatch"]
    assert _inputs(_with_ref(sha256=SHA_B)) == ["ref.hash_mismatch"]
    assert _inputs(_with_ref(version_id="ver_9")) == ["ref.missing"]


@pytest.mark.parametrize("state", [AssetState.CORRUPT, AssetState.RETIRED, AssetState.QUARANTINED])
@pytest.mark.parametrize("job_state", [JobState.BLOCKED, JobState.READY])
def test_a_job_past_queued_needs_available_inputs(state: AssetState, job_state: JobState) -> None:
    assert _inputs(_with_ref(job_state), state=state) == ["state.job_input"]


@pytest.mark.parametrize("job_state", [JobState.QUEUED, JobState.CANCELED])
def test_queued_and_finished_jobs_do_not_require_availability(job_state: JobState) -> None:
    assert _inputs(_with_ref(job_state), state=AssetState.RETIRED) == []


def _finished(state: JobState) -> list[str]:
    """A finished job with its attempt, whose input version was retired afterwards."""
    old = _with_ref(state)
    versions: tuple[AssetVersion, ...] = (version(state=AssetState.RETIRED),)
    if state is JobState.SUCCEEDED:
        last = attempt(AttemptState.SUCCEEDED, output_version_ids=("ver_out",))
        made: dict[str, Any] = {
            "origin": ProvenanceOrigin.GENERATED,
            "binding_id": "c.x",
            "job_id": "job_1",
            "attempt_id": "att_1",
        }
        versions += (version("ver_out", Provenance(**made), asset_id="asset_2"),)
    else:
        last = attempt(
            AttemptState.FAILED, cause=AttemptEndCause.ENGINE, error_class=ErrorClass.RESOURCE
        )
    return codes(
        jobs=(old,),
        attempts=(last,),
        assets=(asset(), asset("asset_2")),
        asset_versions=versions,
    )


@pytest.mark.parametrize("state", [JobState.SUCCEEDED, JobState.FAILED])
def test_retiring_the_input_of_a_finished_job_keeps_it_valid(state: JobState) -> None:
    """PD-10: a finished job is history."""
    assert _finished(state) == []


# ---------------------------------------------------------------- DM-11: provenance


def _produced(
    producer: Attempt,
    *,
    job_state: JobState = JobState.SUCCEEDED,
    identity: Fingerprint | None = IDENT,
    extra_jobs: tuple[Job, ...] = (),
    job_id: str = "job_1",
) -> list[str]:
    base: dict[str, Any] = {
        "origin": ProvenanceOrigin.GENERATED,
        "binding_id": "c.x",
        "job_id": job_id,
        "attempt_id": "att_1",
        "identity_hash": identity,
    }
    return codes(
        jobs=(job(job_state), *extra_jobs),
        attempts=(producer,),
        assets=(asset(),),
        asset_versions=(version(provenance=Provenance(**base)),),
    )


def test_an_output_is_listed_by_its_attempt() -> None:
    listed = attempt(AttemptState.SUCCEEDED, output_version_ids=("ver_1",))
    assert _produced(listed) == []
    unlisted = attempt(AttemptState.SUCCEEDED, output_version_ids=("ver_9",))
    assert sorted(_produced(unlisted)) == ["provenance.attempt_output", "ref.missing"]


def test_an_intermediate_artifact_is_listed_by_a_terminal_attempt() -> None:
    listed = attempt(AttemptState.INTERRUPTED, artifact_version_ids=("ver_1",))
    assert _produced(listed, job_state=JobState.RETRY_PENDING) == []
    silent = attempt(AttemptState.INTERRUPTED)
    found = _produced(silent, job_state=JobState.RETRY_PENDING)
    assert found == ["provenance.attempt_output"]


def test_the_attempt_belongs_to_the_provenance_job() -> None:
    listed = attempt(AttemptState.SUCCEEDED, output_version_ids=("ver_1",))
    other = job(JobState.QUEUED, job_id="job_2")
    assert _produced(listed, extra_jobs=(other,), job_id="job_2") == ["ref.mismatch"]


def test_provenance_identity_matches_the_job() -> None:
    listed = attempt(AttemptState.SUCCEEDED, output_version_ids=("ver_1",))
    assert _produced(listed, identity=OTHER_IDENT) == ["provenance.identity_hash_mismatch"]
    assert _produced(listed, identity=None) == []  # not recorded


@pytest.mark.parametrize(
    ("state", "listing", "job_state"),
    [
        (AttemptState.SUCCEEDED, "output_version_ids", JobState.SUCCEEDED),
        (AttemptState.INTERRUPTED, "artifact_version_ids", JobState.RETRY_PENDING),
    ],
    ids=["output", "artifact"],
)
def test_no_attempt_lists_an_imported_version(
    state: AttemptState, listing: str, job_state: JobState
) -> None:
    kw: dict[str, Any] = {listing: ("ver_1",)}
    found = codes(
        jobs=(job(job_state),),
        attempts=(attempt(state, **kw),),
        assets=(asset(),),
        asset_versions=(version(),),
    )
    assert found == ["provenance.imported_listed"]


# ---------------------------------------------------------------- MIN-1: media metadata


@pytest.mark.parametrize("kw", [{"fps": 24.0}, {"frame_count": 10}])
def test_text_has_no_frame_rate_or_frames(kw: dict[str, Any]) -> None:
    found = check_metadata_for(MediaType.TEXT, MediaMetadata(**kw))
    assert [i.code for i in found] == ["metadata.irrelevant"]


@pytest.mark.parametrize("name", ["duration_s", "fps"])
@pytest.mark.parametrize(
    "value",
    [float("inf"), float("-inf"), float("nan"), 10**400],
    ids=["inf", "-inf", "nan", "beyond-float"],
)
def test_probed_numbers_are_finite(name: str, value: float) -> None:
    kw: dict[str, Any] = {name: value}
    with pytest.raises(DomainValidationError) as err:
        MediaMetadata(**kw)
    assert err.value.issues[0].code == "metadata.range"


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_extra_probe_numbers_are_finite(value: float) -> None:
    with pytest.raises(DomainValidationError) as err:
        MediaMetadata(extra={"loudness": value})
    assert err.value.issues[0].code == "canonical.non_finite"


def test_timed_text_may_have_a_duration() -> None:
    assert check_metadata_for(MediaType.TEXT, MediaMetadata(duration_s=3.0)) == ()


def test_a_timeline_has_a_rate_and_a_length() -> None:
    metadata = MediaMetadata(fps=24.0, duration_s=2.0, frame_count=48)
    assert check_metadata_for(MediaType.TIMELINE, metadata) == ()
