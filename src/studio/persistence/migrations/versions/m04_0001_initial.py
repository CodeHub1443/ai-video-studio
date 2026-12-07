"""M0.4 persistence core: every table of design section 2.2 (brief B-39, slice S1).
This is the ONLY M0.4 revision (design section 2.1). The DDL below is frozen text, generated once from
``studio.persistence.schema``; a test compares the migrated database with ``create_all`` of that module.
Ruling R-63 (brief B-47): no real studio database existed yet, so the new event kinds and subjects were edited
into this revision in place. From S13 on, which creates the first database, a schema change gets its own
sequential revision and never edits this one.
"""

from __future__ import annotations

from alembic import op

revision = "m04_0001"
down_revision = None
branch_labels = None
depends_on = None

STATEMENTS: tuple[str, ...] = (
    """
CREATE TABLE projects (
	project_id TEXT NOT NULL,
	slug TEXT NOT NULL,
	title TEXT NOT NULL,
	description TEXT NOT NULL,
	state TEXT NOT NULL,
	CONSTRAINT pk_projects PRIMARY KEY (project_id),
	CONSTRAINT ck_projects_state_enum CHECK (state IN ('draft', 'active', 'on_hold', 'completed', 'archived')),
	CONSTRAINT uq_projects_slug UNIQUE (slug)
)
    """,
    """
CREATE TABLE boots (
	boot_id TEXT NOT NULL,
	started_at TEXT NOT NULL,
	host_boot_at TEXT NOT NULL,
	marking_done INTEGER NOT NULL,
	CONSTRAINT pk_boots PRIMARY KEY (boot_id),
	CONSTRAINT ck_boots_marking_done_flag CHECK (marking_done IN (0, 1))
)
    """,
    """
CREATE TABLE gpu_leases (
	lease_id TEXT NOT NULL,
	gpu_index INTEGER NOT NULL,
	holder_kind TEXT NOT NULL,
	holder_id TEXT NOT NULL,
	acquired_at TEXT NOT NULL,
	released_at TEXT,
	release_reason TEXT,
	pre_snapshot_json TEXT NOT NULL,
	return_snapshot_json TEXT,
	CONSTRAINT pk_gpu_leases PRIMARY KEY (lease_id),
	CONSTRAINT ck_gpu_leases_holder_kind_enum CHECK (holder_kind IN ('attempt', 'calibration')),
	CONSTRAINT ck_gpu_leases_gpu_index_nonnegative CHECK (gpu_index >= 0),
	CONSTRAINT ck_gpu_leases_release_pair CHECK ((released_at IS NULL) = (release_reason IS NULL))
)
    """,
    """
CREATE UNIQUE INDEX uq_gpu_leases_active ON gpu_leases (gpu_index) WHERE released_at IS NULL
    """,
    """
CREATE TABLE engine_runs (
	run_id TEXT NOT NULL,
	engine_id TEXT NOT NULL,
	holder_kind TEXT NOT NULL,
	holder_id TEXT NOT NULL,
	run_tag TEXT NOT NULL,
	phase TEXT NOT NULL,
	prompt_id TEXT,
	pid INTEGER,
	process_created_100ns INTEGER,
	engine_version TEXT,
	env_names_json TEXT NOT NULL,
	created_at TEXT NOT NULL,
	phase_at TEXT NOT NULL,
	CONSTRAINT pk_engine_runs PRIMARY KEY (run_id),
	CONSTRAINT ck_engine_runs_holder_kind_enum CHECK (holder_kind IN ('attempt', 'calibration')),
	CONSTRAINT ck_engine_runs_phase_enum CHECK (phase IN ('launching', 'spawned', 'ended', 'launch_failed')),
	CONSTRAINT ck_engine_runs_process_pair CHECK ((pid IS NULL) = (process_created_100ns IS NULL)),
	CONSTRAINT ck_engine_runs_launching_has_no_pid CHECK (phase <> 'launching' OR pid IS NULL),
	CONSTRAINT uq_engine_runs_holder UNIQUE (holder_kind, holder_id),
	CONSTRAINT uq_engine_runs_run_tag UNIQUE (run_tag)
)
    """,
    """
CREATE TABLE calibration_runs (
	run_id TEXT NOT NULL,
	binding_id TEXT NOT NULL,
	engine_id TEXT NOT NULL,
	state TEXT NOT NULL,
	plan_json TEXT NOT NULL,
	plan_token TEXT NOT NULL,
	planned_at TEXT NOT NULL,
	authorized_by TEXT,
	authorized_at TEXT,
	max_minutes INTEGER,
	started_at TEXT,
	ended_at TEXT,
	reason TEXT,
	engine_version TEXT,
	report_sha256 TEXT,
	CONSTRAINT pk_calibration_runs PRIMARY KEY (run_id),
	CONSTRAINT ck_calibration_runs_state_enum CHECK (state IN ('planned', 'authorized', 'running', 'completed', 'aborted', 'failed', 'expired')),
	CONSTRAINT ck_calibration_runs_max_minutes_positive CHECK (max_minutes IS NULL OR max_minutes >= 1)
)
    """,
    """
CREATE INDEX ix_calibration_runs_state ON calibration_runs (state)
    """,
    """
CREATE TABLE model_digests (
	path TEXT NOT NULL,
	size_bytes INTEGER NOT NULL,
	mtime_ns INTEGER NOT NULL,
	sha256 TEXT NOT NULL,
	computed_at TEXT NOT NULL,
	CONSTRAINT pk_model_digests PRIMARY KEY (path, size_bytes, mtime_ns),
	CONSTRAINT ck_model_digests_nonnegative CHECK (size_bytes >= 0 AND mtime_ns >= 0),
	CONSTRAINT ck_model_digests_sha256_length CHECK (length(sha256) = 64)
)
    """,
    """
CREATE TABLE scenes (
	scene_id TEXT NOT NULL,
	project_id TEXT NOT NULL,
	ordinal INTEGER NOT NULL,
	title TEXT NOT NULL,
	summary TEXT NOT NULL,
	CONSTRAINT pk_scenes PRIMARY KEY (scene_id),
	CONSTRAINT ck_scenes_ordinal_positive CHECK (ordinal >= 1),
	CONSTRAINT uq_scenes_project_ordinal UNIQUE (project_id, ordinal),
	CONSTRAINT fk_scenes_project_id FOREIGN KEY(project_id) REFERENCES projects (project_id)
)
    """,
    """
CREATE TABLE objects (
	project_id TEXT NOT NULL,
	sha256 TEXT NOT NULL,
	size_bytes INTEGER NOT NULL,
	CONSTRAINT pk_objects PRIMARY KEY (project_id, sha256),
	CONSTRAINT ck_objects_size_nonnegative CHECK (size_bytes >= 0),
	CONSTRAINT ck_objects_sha256_length CHECK (length(sha256) = 64),
	CONSTRAINT fk_objects_project_id FOREIGN KEY(project_id) REFERENCES projects (project_id)
)
    """,
    """
CREATE TABLE assets (
	asset_id TEXT NOT NULL,
	project_id TEXT NOT NULL,
	media_type TEXT NOT NULL,
	name TEXT NOT NULL,
	CONSTRAINT pk_assets PRIMARY KEY (asset_id),
	CONSTRAINT ck_assets_media_type_enum CHECK (media_type IN ('image', 'video', 'audio', 'text', 'mask', 'timeline')),
	CONSTRAINT fk_assets_project_id FOREIGN KEY(project_id) REFERENCES projects (project_id)
)
    """,
    """
CREATE TABLE approvals (
	approval_id TEXT NOT NULL,
	project_id TEXT NOT NULL,
	subject_kind TEXT NOT NULL,
	subject_id TEXT NOT NULL,
	purpose TEXT NOT NULL,
	state TEXT NOT NULL,
	authority TEXT NOT NULL,
	policy_ref TEXT,
	decided_by TEXT,
	decided_at TEXT,
	comment TEXT NOT NULL,
	stale_reason TEXT,
	stale_at TEXT,
	stale_codes_json TEXT NOT NULL,
	CONSTRAINT pk_approvals PRIMARY KEY (approval_id),
	CONSTRAINT ck_approvals_subject_kind_enum CHECK (subject_kind IN ('take', 'asset_version', 'gate', 'slot_binding')),
	CONSTRAINT ck_approvals_purpose_enum CHECK (purpose IN ('content_review', 'resource_adaptation', 'gate_decision', 'selection')),
	CONSTRAINT ck_approvals_state_enum CHECK (state IN ('pending', 'approved', 'rejected', 'stale', 'canceled')),
	CONSTRAINT ck_approvals_authority_enum CHECK (authority IN ('human', 'pre_authorized_policy')),
	CONSTRAINT fk_approvals_project_id FOREIGN KEY(project_id) REFERENCES projects (project_id)
)
    """,
    """
CREATE INDEX ix_approvals_subject ON approvals (subject_kind, subject_id)
    """,
    """
CREATE UNIQUE INDEX uq_approvals_current ON approvals (subject_kind, subject_id, purpose) WHERE state IN ('pending', 'approved', 'rejected')
    """,
    """
CREATE TABLE slots (
	slot_id TEXT NOT NULL,
	project_id TEXT NOT NULL,
	owner_kind TEXT NOT NULL,
	owner_id TEXT NOT NULL,
	role TEXT NOT NULL,
	direction TEXT NOT NULL,
	media_type TEXT NOT NULL,
	required INTEGER NOT NULL,
	cardinality TEXT NOT NULL,
	max_items INTEGER,
	constraints_json TEXT NOT NULL,
	requires_selection_approval INTEGER NOT NULL,
	state TEXT NOT NULL,
	CONSTRAINT pk_slots PRIMARY KEY (slot_id),
	CONSTRAINT ck_slots_owner_kind_enum CHECK (owner_kind IN ('project', 'scene', 'shot')),
	CONSTRAINT ck_slots_direction_enum CHECK (direction IN ('input', 'output', 'member')),
	CONSTRAINT ck_slots_media_type_enum CHECK (media_type IN ('image', 'video', 'audio', 'text', 'mask', 'timeline')),
	CONSTRAINT ck_slots_cardinality_enum CHECK (cardinality IN ('one', 'ordered_many')),
	CONSTRAINT ck_slots_state_enum CHECK (state IN ('active', 'retired')),
	CONSTRAINT ck_slots_required_flag CHECK (required IN (0, 1)),
	CONSTRAINT ck_slots_requires_selection_approval_flag CHECK (requires_selection_approval IN (0, 1)),
	CONSTRAINT ck_slots_max_items_positive CHECK (max_items IS NULL OR max_items >= 1),
	CONSTRAINT fk_slots_project_id FOREIGN KEY(project_id) REFERENCES projects (project_id)
)
    """,
    """
CREATE UNIQUE INDEX uq_slots_active_role ON slots (owner_kind, owner_id, direction, role) WHERE state = 'active'
    """,
    """
CREATE TABLE events (
	seq INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	event_id TEXT NOT NULL,
	at TEXT NOT NULL,
	kind TEXT NOT NULL,
	subject_kind TEXT NOT NULL,
	subject_id TEXT NOT NULL,
	boot_id TEXT,
	actor TEXT NOT NULL,
	payload_json TEXT NOT NULL,
	CONSTRAINT ck_events_kind_enum CHECK (kind IN ('project.transition', 'shot.transition', 'take.transition', 'job.transition', 'attempt.transition', 'approval.transition', 'slot_binding.transition', 'asset_version.transition', 'calibration_run.transition', 'breaker.tripped', 'breaker.reset', 'breaker.quarantine_lifted', 'gpu_lease.acquired', 'gpu_lease.released', 'gpu.fault_cleared', 'engine_run.transition', 'ingest.quarantined')),
	CONSTRAINT ck_events_subject_kind_enum CHECK (subject_kind IN ('project', 'shot', 'take', 'job', 'attempt', 'approval', 'slot_binding', 'asset_version', 'calibration_run', 'breaker', 'gpu_lease', 'gpu', 'engine_run')),
	CONSTRAINT uq_events_event_id UNIQUE (event_id),
	CONSTRAINT fk_events_boot_id FOREIGN KEY(boot_id) REFERENCES boots (boot_id)
)
    """,
    """
CREATE INDEX ix_events_subject ON events (subject_kind, subject_id)
    """,
    """
CREATE TABLE engine_versions (
	observation_seq INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	engine_id TEXT NOT NULL,
	version TEXT,
	observed_at TEXT NOT NULL,
	boot_id TEXT,
	source TEXT NOT NULL,
	CONSTRAINT ck_engine_versions_source_enum CHECK (source IN ('doctor', 'supervisor')),
	CONSTRAINT fk_engine_versions_boot_id FOREIGN KEY(boot_id) REFERENCES boots (boot_id)
)
    """,
    """
CREATE INDEX ix_engine_versions_engine ON engine_versions (engine_id, observation_seq)
    """,
    """
CREATE TABLE stop_requests (
	request_id TEXT NOT NULL,
	target_kind TEXT NOT NULL,
	target_id TEXT NOT NULL,
	kind TEXT NOT NULL,
	requested_by TEXT NOT NULL,
	requested_at TEXT NOT NULL,
	handled_at TEXT,
	handled_boot_id TEXT,
	CONSTRAINT pk_stop_requests PRIMARY KEY (request_id),
	CONSTRAINT ck_stop_requests_target_kind_enum CHECK (target_kind IN ('job', 'calibration')),
	CONSTRAINT ck_stop_requests_kind_enum CHECK (kind IN ('stop', 'cancel')),
	CONSTRAINT fk_stop_requests_handled_boot_id FOREIGN KEY(handled_boot_id) REFERENCES boots (boot_id)
)
    """,
    """
CREATE TABLE calibration_samples (
	run_id TEXT NOT NULL,
	seq INTEGER NOT NULL,
	at TEXT NOT NULL,
	phase TEXT NOT NULL,
	vram_free_bytes INTEGER,
	ram_available_bytes INTEGER,
	commit_available_bytes INTEGER,
	process_tree_rss_bytes INTEGER,
	extra_json TEXT NOT NULL,
	CONSTRAINT pk_calibration_samples PRIMARY KEY (run_id, seq),
	CONSTRAINT ck_calibration_samples_phase_enum CHECK (phase IN ('baseline', 'run', 'return')),
	CONSTRAINT ck_calibration_samples_seq_positive CHECK (seq >= 1),
	CONSTRAINT fk_calibration_samples_run_id FOREIGN KEY(run_id) REFERENCES calibration_runs (run_id)
)
    """,
    """
CREATE TABLE shots (
	shot_id TEXT NOT NULL,
	scene_id TEXT NOT NULL,
	ordinal INTEGER NOT NULL,
	title TEXT NOT NULL,
	notes TEXT NOT NULL,
	creative_json TEXT NOT NULL,
	execution_json TEXT NOT NULL,
	state TEXT NOT NULL,
	CONSTRAINT pk_shots PRIMARY KEY (shot_id),
	CONSTRAINT ck_shots_ordinal_positive CHECK (ordinal >= 1),
	CONSTRAINT ck_shots_state_enum CHECK (state IN ('draft', 'ready', 'generating', 'in_review', 'approved', 'canceled')),
	CONSTRAINT uq_shots_scene_ordinal UNIQUE (scene_id, ordinal),
	CONSTRAINT fk_shots_scene_id FOREIGN KEY(scene_id) REFERENCES scenes (scene_id)
)
    """,
    """
CREATE TABLE asset_versions (
	version_id TEXT NOT NULL,
	asset_id TEXT NOT NULL,
	project_id TEXT NOT NULL,
	version_number INTEGER NOT NULL,
	state TEXT NOT NULL,
	object_sha256 TEXT NOT NULL,
	metadata_json TEXT NOT NULL,
	provenance_json TEXT NOT NULL,
	rights_json TEXT NOT NULL,
	created_at TEXT,
	CONSTRAINT pk_asset_versions PRIMARY KEY (version_id),
	CONSTRAINT ck_asset_versions_version_number_positive CHECK (version_number >= 1),
	CONSTRAINT ck_asset_versions_state_enum CHECK (state IN ('staged', 'quarantined', 'available', 'corrupt', 'retired')),
	CONSTRAINT fk_asset_versions_object FOREIGN KEY(project_id, object_sha256) REFERENCES objects (project_id, sha256),
	CONSTRAINT uq_asset_versions_asset_number UNIQUE (asset_id, version_number),
	CONSTRAINT fk_asset_versions_asset_id FOREIGN KEY(asset_id) REFERENCES assets (asset_id)
)
    """,
    """
CREATE TABLE lineage_edges (
	edge_seq INTEGER NOT NULL,
	parent_version_id TEXT NOT NULL,
	child_version_id TEXT NOT NULL,
	relation TEXT NOT NULL,
	role TEXT,
	CONSTRAINT pk_lineage_edges PRIMARY KEY (edge_seq),
	CONSTRAINT ck_lineage_edges_relation_enum CHECK (relation IN ('input', 'transform', 'resume_from')),
	CONSTRAINT ck_lineage_edges_no_self_edge CHECK (parent_version_id <> child_version_id),
	CONSTRAINT fk_lineage_edges_parent_version_id FOREIGN KEY(parent_version_id) REFERENCES asset_versions (version_id),
	CONSTRAINT fk_lineage_edges_child_version_id FOREIGN KEY(child_version_id) REFERENCES asset_versions (version_id)
)
    """,
    """
CREATE UNIQUE INDEX uq_lineage_edges_edge ON lineage_edges (parent_version_id, child_version_id, relation, COALESCE(role, ''))
    """,
    """
CREATE TABLE takes (
	take_id TEXT NOT NULL,
	shot_id TEXT NOT NULL,
	number INTEGER NOT NULL,
	identity_hash TEXT NOT NULL,
	identity_hash_complete INTEGER NOT NULL,
	task_fingerprint TEXT NOT NULL,
	task_fingerprint_complete INTEGER NOT NULL,
	seed TEXT NOT NULL,
	state TEXT NOT NULL,
	origin TEXT NOT NULL,
	source_take_id TEXT,
	reason TEXT NOT NULL,
	exact INTEGER,
	adaptation_approval_id TEXT,
	adapted_keys_json TEXT NOT NULL,
	output_version_ids_json TEXT NOT NULL,
	CONSTRAINT pk_takes PRIMARY KEY (take_id),
	CONSTRAINT ck_takes_number_positive CHECK (number >= 1),
	CONSTRAINT ck_takes_state_enum CHECK (state IN ('planned', 'generating', 'produced', 'approved', 'rejected', 'failed', 'canceled')),
	CONSTRAINT ck_takes_origin_enum CHECK (origin IN ('initial', 'creative_regeneration', 'resource_adaptation', 'reproduction')),
	CONSTRAINT ck_takes_identity_hash_complete_flag CHECK (identity_hash_complete IN (0, 1)),
	CONSTRAINT ck_takes_identity_hash_kind CHECK (identity_hash IS NULL OR identity_hash LIKE 'creative_identity/v%/sha256:%'),
	CONSTRAINT ck_takes_identity_hash_pair CHECK ((identity_hash IS NULL) = (identity_hash_complete IS NULL)),
	CONSTRAINT ck_takes_task_fingerprint_complete_flag CHECK (task_fingerprint_complete IN (0, 1)),
	CONSTRAINT ck_takes_task_fingerprint_kind CHECK (task_fingerprint IS NULL OR task_fingerprint LIKE 'task_fingerprint/v%/sha256:%'),
	CONSTRAINT ck_takes_task_fingerprint_pair CHECK ((task_fingerprint IS NULL) = (task_fingerprint_complete IS NULL)),
	CONSTRAINT ck_takes_fingerprints_set CHECK (identity_hash IS NOT NULL AND task_fingerprint IS NOT NULL),
	CONSTRAINT ck_takes_exact_flag CHECK (exact IS NULL OR exact IN (0, 1)),
	CONSTRAINT ck_takes_seed_decimal CHECK (length(seed) BETWEEN 1 AND 20 AND seed NOT GLOB '*[^0-9]*'),
	CONSTRAINT uq_takes_shot_number UNIQUE (shot_id, number),
	CONSTRAINT fk_takes_shot_id FOREIGN KEY(shot_id) REFERENCES shots (shot_id),
	CONSTRAINT fk_takes_source_take_id FOREIGN KEY(source_take_id) REFERENCES takes (take_id),
	CONSTRAINT fk_takes_adaptation_approval_id FOREIGN KEY(adaptation_approval_id) REFERENCES approvals (approval_id)
)
    """,
    """
CREATE TABLE jobs (
	job_id TEXT NOT NULL,
	project_id TEXT NOT NULL,
	take_id TEXT,
	state TEXT NOT NULL,
	task_json TEXT NOT NULL,
	identity_hash TEXT,
	identity_hash_complete INTEGER,
	task_fingerprint TEXT,
	task_fingerprint_complete INTEGER,
	recovery_policy_json TEXT NOT NULL,
	recovery_policy_digest TEXT NOT NULL,
	failure_json TEXT,
	fingerprint_inputs_json TEXT,
	CONSTRAINT pk_jobs PRIMARY KEY (job_id),
	CONSTRAINT ck_jobs_state_enum CHECK (state IN ('queued', 'blocked', 'ready', 'waiting_resources', 'running', 'ingesting', 'succeeded', 'retry_pending', 'failed', 'canceled', 'interrupted')),
	CONSTRAINT ck_jobs_identity_hash_complete_flag CHECK (identity_hash_complete IN (0, 1)),
	CONSTRAINT ck_jobs_identity_hash_kind CHECK (identity_hash IS NULL OR identity_hash LIKE 'creative_identity/v%/sha256:%'),
	CONSTRAINT ck_jobs_identity_hash_pair CHECK ((identity_hash IS NULL) = (identity_hash_complete IS NULL)),
	CONSTRAINT ck_jobs_task_fingerprint_complete_flag CHECK (task_fingerprint_complete IN (0, 1)),
	CONSTRAINT ck_jobs_task_fingerprint_kind CHECK (task_fingerprint IS NULL OR task_fingerprint LIKE 'task_fingerprint/v%/sha256:%'),
	CONSTRAINT ck_jobs_task_fingerprint_pair CHECK ((task_fingerprint IS NULL) = (task_fingerprint_complete IS NULL)),
	CONSTRAINT ck_jobs_policy_digest_kind CHECK (recovery_policy_digest LIKE 'recovery_policy/v%/sha256:%'),
	CONSTRAINT fk_jobs_project_id FOREIGN KEY(project_id) REFERENCES projects (project_id),
	CONSTRAINT uq_jobs_take_id UNIQUE (take_id),
	CONSTRAINT fk_jobs_take_id FOREIGN KEY(take_id) REFERENCES takes (take_id)
)
    """,
    """
CREATE INDEX ix_jobs_state ON jobs (state)
    """,
    """
CREATE TABLE slot_bindings (
	slot_binding_id TEXT NOT NULL,
	slot_id TEXT NOT NULL,
	sequence INTEGER NOT NULL,
	position INTEGER,
	version_id TEXT NOT NULL,
	sha256 TEXT NOT NULL,
	take_id TEXT,
	upstream_slot_binding_id TEXT,
	supersedes_slot_binding_id TEXT,
	state TEXT NOT NULL,
	bound_by TEXT NOT NULL,
	bound_by_name TEXT NOT NULL,
	bound_at TEXT NOT NULL,
	reason TEXT NOT NULL,
	CONSTRAINT pk_slot_bindings PRIMARY KEY (slot_binding_id),
	CONSTRAINT ck_slot_bindings_sequence_positive CHECK (sequence >= 1),
	CONSTRAINT ck_slot_bindings_position_positive CHECK (position IS NULL OR position >= 1),
	CONSTRAINT ck_slot_bindings_state_enum CHECK (state IN ('active', 'superseded', 'withdrawn')),
	CONSTRAINT ck_slot_bindings_bound_by_enum CHECK (bound_by IN ('human', 'workflow')),
	CONSTRAINT uq_slot_bindings_slot_sequence UNIQUE (slot_id, sequence),
	CONSTRAINT fk_slot_bindings_slot_id FOREIGN KEY(slot_id) REFERENCES slots (slot_id),
	CONSTRAINT fk_slot_bindings_version_id FOREIGN KEY(version_id) REFERENCES asset_versions (version_id),
	CONSTRAINT fk_slot_bindings_take_id FOREIGN KEY(take_id) REFERENCES takes (take_id),
	CONSTRAINT fk_slot_bindings_upstream_slot_binding_id FOREIGN KEY(upstream_slot_binding_id) REFERENCES slot_bindings (slot_binding_id),
	CONSTRAINT fk_slot_bindings_supersedes_slot_binding_id FOREIGN KEY(supersedes_slot_binding_id) REFERENCES slot_bindings (slot_binding_id)
)
    """,
    """
CREATE TABLE attempts (
	attempt_id TEXT NOT NULL,
	job_id TEXT NOT NULL,
	number INTEGER NOT NULL,
	initiated_by TEXT NOT NULL,
	initiated_by_name TEXT,
	state TEXT NOT NULL,
	origin TEXT NOT NULL,
	previous_attempt_id TEXT,
	resume_artifact_version_id TEXT,
	resume_artifact_sha256 TEXT,
	error_class TEXT,
	cause TEXT,
	interrupted_boot_id TEXT,
	started_at TEXT,
	finished_at TEXT,
	CONSTRAINT pk_attempts PRIMARY KEY (attempt_id),
	CONSTRAINT ck_attempts_number_positive CHECK (number >= 1),
	CONSTRAINT ck_attempts_initiated_by_enum CHECK (initiated_by IN ('automatic', 'human')),
	CONSTRAINT ck_attempts_state_enum CHECK (state IN ('pending', 'running', 'ingesting', 'succeeded', 'failed', 'canceled', 'interrupted')),
	CONSTRAINT ck_attempts_origin_enum CHECK (origin IN ('initial', 'infrastructure_retry', 'resume', 'manual_restart')),
	CONSTRAINT ck_attempts_error_class_enum CHECK (error_class IN ('infrastructure', 'resource', 'invalid_spec', 'integrity', 'unknown')),
	CONSTRAINT ck_attempts_cause_enum CHECK (cause IN ('engine', 'studio_process', 'host_restart', 'user_stop')),
	CONSTRAINT uq_attempts_job_number UNIQUE (job_id, number),
	CONSTRAINT fk_attempts_job_id FOREIGN KEY(job_id) REFERENCES jobs (job_id),
	CONSTRAINT fk_attempts_previous_attempt_id FOREIGN KEY(previous_attempt_id) REFERENCES attempts (attempt_id),
	CONSTRAINT fk_attempts_resume_artifact_version_id FOREIGN KEY(resume_artifact_version_id) REFERENCES asset_versions (version_id),
	CONSTRAINT fk_attempts_interrupted_boot_id FOREIGN KEY(interrupted_boot_id) REFERENCES boots (boot_id)
)
    """,
    """
CREATE INDEX ix_attempts_state ON attempts (state)
    """,
    """
CREATE TABLE attempt_outputs (
	attempt_id TEXT NOT NULL,
	kind TEXT NOT NULL,
	position INTEGER NOT NULL,
	version_id TEXT NOT NULL,
	CONSTRAINT ck_attempt_outputs_kind_enum CHECK (kind IN ('output', 'artifact')),
	CONSTRAINT ck_attempt_outputs_position_positive CHECK (position >= 1),
	CONSTRAINT uq_attempt_outputs_position UNIQUE (attempt_id, kind, position),
	CONSTRAINT uq_attempt_outputs_version UNIQUE (attempt_id, version_id),
	CONSTRAINT fk_attempt_outputs_attempt_id FOREIGN KEY(attempt_id) REFERENCES attempts (attempt_id),
	CONSTRAINT fk_attempt_outputs_version_id FOREIGN KEY(version_id) REFERENCES asset_versions (version_id)
)
    """,
    """
CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    """
CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    """
CREATE TRIGGER engine_versions_no_update BEFORE UPDATE ON engine_versions BEGIN SELECT RAISE(ABORT, 'engine_versions is append-only'); END
    """,
    """
CREATE TRIGGER engine_versions_no_delete BEFORE DELETE ON engine_versions BEGIN SELECT RAISE(ABORT, 'engine_versions is append-only'); END
    """,
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement.strip())


def downgrade() -> None:
    raise NotImplementedError("the M0.4 baseline revision has no downgrade")
