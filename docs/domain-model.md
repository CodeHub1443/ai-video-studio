# Domain model (M0.3, M0.3a)

Code: `src/studio/domain/`. Standard library only; independent of ComfyUI, LTX, FFmpeg, pydantic, the
configuration and the registry. Data contracts and pure checks only: no persistence, execution, scheduling,
ingestion or file access. Unit tests are in `tests/domain/`; how to run them is in `CLAUDE.md`. No engine, GPU or
inference has been run.

The decisions behind this page are in [ADR-0010](adr/0010-domain-model-and-state-definitions.md) and
[ADR-0011](adr/0011-slots-fingerprints-recovery.md). Both are accepted (2026-12-02, UD-19 and UD-20); R-n are the
planner rulings listed in ADR-0011, confirmed by the user (UD-16). This page describes the code on `main`.

## Modules
| Module | Contents |
|---|---|
| `ids.py` | id aliases (`ProjectId`, `SlotBindingId`, ...), lexical checks |
| `vocab.py` | `Operation`, `MediaType`, `CommercialUse`: the single definition, which the registry imports |
| `canonical.py` | canonical form v2, `freeze_params`, `canonical_bytes` |
| `fingerprint.py` | `Fingerprint`, `FingerprintKind`, envelope, task fingerprint, `stage_key`, `manifest_digest` |
| `states.py` | state enums, `TransitionTable`, all transition tables, `check_all_tables()` |
| `recovery.py` | recovery kinds and rules, attempt and take origins, `ErrorClass`, `RecoveryPolicySnapshot`, `JobFailure` |
| `breaker.py` | crash-loop breaker, startup interruption marking |
| `assets.py` | `ObjectRef`, `Asset`, `AssetVersion`, `MediaMetadata`, `Provenance`, `RightsInfo`, `LineageEdge`, `AssetRef` |
| `production.py` | `Project`, `Scene`, `Shot`, `Take`, `CreativeSpec`, `ExecutionSpec`, partition and adapted-key checks |
| `slots.py` | `Slot`, `SlotConstraints`, `SlotBinding`, `SlotLink`, structure and readiness checks |
| `workflow.py` | `TaskSpec`, `Job`, `Attempt`, `Approval`, `Gate`, `NodeRef`, `Dependency`, `WorkflowGraph` |
| `invalidation.py` | `ChangeKind`, `INVALIDATION_MATRIX`, `classify_changes`, `stale_reasons`, `shot_state_after_apply` |
| `validation.py` | `DomainSnapshot`, `validate_snapshot`, `ensure_valid_snapshot` |
| `graph.py`, `errors.py` | topological order helper; `ValidationIssue` and error types |

All entities are frozen dataclasses with tuples for collections and read-only mappings for parameters.
Entities holding parameters are therefore not hashable; use their ids as keys.

## Entities and ownership
```
Project 1-* Scene 1-* Shot 1-* Take 1-0..1 Job 1-* Attempt
Shot has CreativeSpec (+ ExecutionSpec); Job has TaskSpec = CreativeSpec + ExecutionSpec
Asset 1-* AssetVersion 1-1 ObjectRef(sha256, size)      LineageEdge: version -> version (append-only)
Project | Scene | Shot 1-* Slot 1-* SlotBinding -> AssetVersion (pinned by sha256; optional Take)
SlotLink: upstream Slot -> downstream Slot
Approval -> subject (take | asset version | gate | slot binding)
Gate = DAG node; Dependency = edge between Job/Gate nodes
```
A take is executed by at most one job (`ref.take_jobs`); a job may exist without a take (e.g. a transcode). A shot
holds no pointer to a selected take: what fills a shot is the active bindings of its OUTPUT slots.

## Creative vs execution-only
`CreativeSpec` = operation, requested capability (`binding_id`), prompt, negative prompt, size, fps,
duration, **seed**, references (`AssetRef`) and free parameters. Only it feeds the creative identity.
`ExecutionSpec` = free parameters that change *how* it is computed. `check_parameter_partition(creative,
execution, execution_only_keys)` reports a key on both sides, an execution-only key among the creative
parameters, an execution key the binding does not declare, and a reserved creative field among the execution
parameters. The caller passes the binding's `execution_only` list; the domain does not read the registry.

`RESERVED_CREATIVE_KEYS` are the first-class creative fields. A binding may declare only `width`, `height` and
`duration_s` (`RESERVED_EXECUTION_ONLY_ALLOWED`) execution-only: they then leave the identity and join the execution
component. `fps` is never adaptable. The registry uses these same objects, not copies (R-6).

## Canonical form and fingerprints
`canonical_bytes` writes canonical form v2 (`CANONICAL_VERSION`): UTF-8 JSON, byte-identical to RFC 8785 for every
value it admits (ASCII keys, finite floats, integers within +-(2^53-1), strings unnormalized; full rules in
`canonical.py`). `fps` is a reduced `Rational`, the duration is integer milliseconds and the seed is a decimal string.
`tests/domain/golden/fingerprint_v2.json` holds hand-written golden vectors.

| Digest | Covers | Used for |
|---|---|---|
| Object digest (`ObjectRef.sha256`) | raw bytes, no envelope | content identity |
| `identity_hash` (`CREATIVE_IDENTITY`) | the resolved creative spec minus moved fields (`identity_payload`) | staleness (UD-3), policy adaptation (R-14) |
| `task_fingerprint` (`TASK_FINGERPRINT`) | identity, execution, models, template, engine | reproduction, caching, resume |

`EXECUTION_SPEC`, `RECOVERY_POLICY` and `STAGE_KEY` are further `FingerprintKind` members. The kind and the canonical
version are part of the hashed envelope, so fingerprints of different kinds or versions are never equal. The identity
needs a resolved spec (seed, capability, content-pinned references) and raises `UnresolvedSpecError` otherwise; it
contains content hashes, never database ids. A task fingerprint with an unknown component is `complete = False`: it is
stored, but `same_for_caching` and the resume check never accept it. `Take` always carries `identity_hash`,
`task_fingerprint` and `seed`; a `Job` must carry both fingerprints in every state of `RESOLVED_REQUIRED_JOB_STATES`.

## State machines
Defined in `states.py`; terminal states have no successors. `JobState` is exactly the architecture's set; the
others are defined by ADR-0010 P-1.

| Entity | States | Terminal |
|---|---|---|
| Project | draft, active, on_hold, completed, archived | archived |
| Shot | draft, ready, generating, in_review, approved, canceled | canceled |
| Take | planned, generating, produced, approved, rejected, failed, canceled | rejected, failed, canceled |
| Job | queued, blocked, ready, waiting_resources, running, ingesting, succeeded, retry_pending, failed, canceled, interrupted | succeeded, failed, canceled |
| Attempt | pending, running, ingesting, succeeded, failed, canceled, interrupted | succeeded, failed, canceled, interrupted |
| Approval | pending, approved, rejected, stale, canceled | rejected, stale, canceled |
| Gate | blocked, awaiting_decision, passed, rejected, stale, canceled | stale, canceled |
| AssetVersion | staged, quarantined, available, corrupt, retired | retired |
| SlotBinding | active, superseded, withdrawn | superseded, withdrawn |

Job path: `queued -> ready -> waiting_resources -> running -> ingesting -> succeeded`; every job, CPU or GPU,
passes `waiting_resources` (admission, ADR-0008 D-1). `running`/`ingesting` may go to `retry_pending`
(then `ready`), `failed`, `interrupted` or `canceled`. A job that fails from `waiting_resources` needs a RESOURCE
`JobFailure` naming the admission refusal (`check_job_transition`). An asset version's bytes never change in any state.
A slot itself is only `active` or `retired` (`SlotState`); it has no transition table.

## Slots
A `Slot` is a production position.

| Enum | Members |
|---|---|
| `SlotOwnerKind` | PROJECT, SCENE, SHOT (a deliverable owner comes with the timeline milestone, I-11) |
| `SlotDirection` | INPUT (consumed when the owner is generated), OUTPUT (the owner's result), MEMBER (an element of a collection) |
| `Cardinality` | ONE, ORDERED_MANY (optionally capped by `max_items`) |
| `SlotState` | ACTIVE, RETIRED (retired, never deleted) |
| `SlotBinder` | HUMAN, WORKFLOW |
| `SlotLinkRelation` | LAST_FRAME_OF, FIRST_FRAME_OF (video to image), SAME_CONTENT (same media type) |
| `SlotBindingState` | ACTIVE, SUPERSEDED, WITHDRAWN |

A slot also has a role, a media type, `required`, `requires_selection_approval` and `SlotConstraints`.
`(owner kind, owner, direction, role)` is unique among active slots. Every shot that is not canceled has at least one
active OUTPUT slot, and a creative reference may not reuse the role of one of the shot's INPUT slots.

**Constraints** are all optional: minimum and maximum width, height and duration, exact aspect, `fps` (within
`FPS_MATCH_TOLERANCE`) and `needs_audio`. R-15: `needs_audio` `None` is no constraint, `True` requires audio, `False`
means audio is not required and is always satisfied. `True` on an IMAGE, MASK, TEXT or TIMELINE slot is rejected
(`slot.audio_media`). "Must be silent" is not representable yet.

**A `SlotBinding`** says which `AssetVersion` (generated, derived or imported) occupies a slot, pinned by SHA-256. It is
append-only history: `sequence` is 1..n per slot, rebinding supersedes, unbinding withdraws. A ONE slot has at most one
active binding and it is the latest; the active positions of an ORDERED_MANY slot are exactly 1..n.
- *Take provenance (R-18, R-21).* A binding that names a take names one that lists the version among its outputs, and
  while the binding is ACTIVE that take is PRODUCED or APPROVED. In an OUTPUT slot (all `slot.take_provenance`):
  - the *producing takes* of a version are the take of its provenance job and every take whose job has an attempt
    listing the version (as an output or a stage artifact);
  - the provenance take obliges every binding, active or closed: provenance never changes. A listing take obliges
    ACTIVE bindings only: a listing can appear later, and history is not re-judged. An obliged binding names a
    producing take. A stage artifact is listed by no take, so it cannot fill an OUTPUT slot while it is obliged;
  - any producing take is an accepted name, for active and closed bindings. A REJECTED provenance take does not block
    another, APPROVED take that lists the version as its own output: naming that take is valid, and naming the
    rejected one is reported while the binding is ACTIVE;
  - fallback (R-21): an unnamed ACTIVE binding of a version that some take lists among its outputs, although no job of
    a take produced or listed it, is reported too; closed bindings are not;
  - a shot's output take belongs to that shot. An IMPORTED version is listed by no attempt
    (`provenance.imported_listed`).
- *Continuity.* `upstream_slot_binding_id` records that the version comes from another binding's version. It must be
  that version or descend from it by lineage. A human may assert the relation for an imported version, which has no
  lineage parents; a workflow may not.
- *Who binds.* A human may make any binding. R-16: a WORKFLOW binding needs an upstream binding in a different slot and
  a `SlotLink` from the upstream slot to the bound slot. The same-slot rule judges history; the link rule judges ACTIVE
  bindings only.

`check_slot_structure` (part of `validate_snapshot`) checks integrity. Rules that depend on state that can change later
(slot retirement and media type, take state, take review, cardinality and positions, links) judge ACTIVE bindings only:
history is not re-judged. Whether a version *may* occupy a slot is a SELECTION approval, never a binding state.

### Slot readiness
`check_slot_readiness(snapshot, owner_kind, owner_id, directions=...)` asks whether an owner's active slots can be used
now. It is not an integrity check and `validate_snapshot` does not call it.

| Code | Meaning |
|---|---|
| `slot.missing_required` | a required slot has no active binding |
| `slot.unapproved` | no current SELECTION approval, where `requires_selection_approval` is set |
| `slot.version_unavailable` | the version is missing or not AVAILABLE |
| `slot.constraint_mismatch` | known metadata violates a constraint |
| `slot.constraint_unknown` | metadata cannot decide a constraint; unknown never passes |

## Approvals
| Purpose | Subject | Who decides |
|---|---|---|
| CONTENT_REVIEW | take, asset version | human only (UD-6, I-2) |
| SELECTION | slot binding | human only (I-5) |
| GATE_DECISION | gate | human only for now (R-17); pre-authorized QC policies are future work |
| RESOURCE_ADAPTATION | take | human, or a policy under R-14 |

- A decision is never edited. A different decision is a new record, and a superseded one becomes STALE. REJECTED is
  terminal, so STALE is reached only from PENDING or APPROVED.
- At most one current approval (PENDING, APPROVED or REJECTED) exists per subject and purpose
  (`approval.multiple_current`).
- A STALE record keeps its decision and adds `stale_at`, `stale_reason` and `stale_codes` (the matrix rows that caused
  it; empty when a new decision superseded it). A STALE record with `decided_at` had been approved.
- `approval_valid_at(approval, at)` is as-of evaluation: true for a decision taken by `at` that is still approved, or
  that went stale only after it.
- An approved take needs an approved content review, and a rejected take a rejected one. In an OUTPUT slot, the approved
  selection of an active binding that names a take also needs that take's approved content review
  (`approval.selection_review`).

**Adaptation authority (R-14).** A policy-authorized RESOURCE_ADAPTATION needs an adapted take, a known source take, an
`identity_hash` equal to the source's, and non-empty, lexically valid `adapted_keys` (any key outside the creative
identity, not only width, height or duration). Otherwise it must be HUMAN (`approval.adaptation_authority`). Which keys a
policy permits is the caller's check against the binding's policy class (`check_adapted_keys`, I-2): the domain records
`policy_ref` and defines no policy. A canceled approval is not judged.

An adapted take is judged as of the earliest `started_at` among its job's attempts. If nothing has started, a take that
is not planned, canceled or failed needs an approval that is APPROVED now.

## Invalidation
`classify_changes` compares two `IdentityView` values and names the rows that apply. `stale_reasons` and
`advisory_reasons` read `INVALIDATION_MATRIX`. The module only computes: plan apply and asset-state changes will append
the STALE transitions, and neither exists yet.

S = stale. U = stale if not yet used. I = stale unless known to be compatible. A = advisory only. `-` = unaffected.

| # | Change (`ChangeKind`) | Take review | Version review | Slot selection | Adaptation | Gate |
|---|---|---|---|---|---|---|
| 1 | OPERATION | S | - | S | U | S |
| 2 | CAPABILITY | S | - | S | U | S |
| 3 | PROMPT | S | - | S | U | S |
| 4 | NEGATIVE_PROMPT | S | - | S | U | S |
| 5 | SEED | S | - | S | U | S |
| 6 | RESOLUTION (not declared adaptable) | S | - | S | U | S |
| 7 | FPS | S | - | S | U | S |
| 8 | DURATION (not declared adaptable) | S | - | S | U | S |
| 9 | CREATIVE_PARAMETERS | S | - | S | U | S |
| 10 | INPUT_CONTENT | S | - | S | U | S |
| 11 | EXECUTION_PARAMETERS (incl. declared-adaptable fields) | A | - | - | U | - |
| 12 | MODEL_DIGEST | A | - | - | U | A |
| 13 | TEMPLATE_DIGEST | A | - | - | U | A |
| 14 | ENGINE_VERSION | A | - | - | U | A |
| 15 | RECOVERY_POLICY | - | - | - | - | - |
| 16 | UPSTREAM_BINDING | - | - | S | - | S |
| 17 | VERSION_RETIRED | S | S | S | - | S |
| 18 | VERSION_CORRUPT | S | S | S | - | S |
| 19 | SLOT_DEFINITION | - | - | I | - | I |
| 20 | SLOT_RETIRED | - | - | S | U | S |

- A cell applies to an approval *the row concerns*; which approvals those are is the caller's selection.
- Rows 1-10 (`CREATIVE_CHANGES`) are exactly the identity payload. U: an adaptation approval already consumed by a
  started take is judged as of its use instead. I: `slot_compatibility` unknown (`None`) counts as incompatible.
- **R-20, UD-3 and rows 16-20.** UD-3 ("stale only on creative-identity change") governs *parameter* changes: execution,
  model, template, engine and recovery changes (rows 11-15) never make take, version or selection approvals stale.
  Rows 16-20 are asset and slot *lifecycle events*, not parameter changes, and stale approvals per the matrix
  (accepted under I-1).

### Shot state after a plan edit
`shot_state_after_apply` leaves IN_REVIEW or APPROVED only on rows 1-10 or 20: to DRAFT if the new spec cannot be
resolved, to GENERATING if a take is in flight, otherwise to READY. READY goes to DRAFT when the spec cannot be resolved.
Rows 11-15 move nothing. Rows 16-19 move nothing here either: when one of them stales the selection of an OUTPUT slot,
the caller moves the shot by the APPROVED -> IN_REVIEW edge.

### Shot approval rule
A shot may be APPROVED only if it has at least one required active OUTPUT slot and every such slot has active bindings,
each with an approved SELECTION and, where it names a take, an APPROVED take (`state.shot_approved`). The rule is never
vacuously true. R-20: a required OUTPUT slot always needs an approved SELECTION, even with
`requires_selection_approval=False`; that flag governs readiness only. IN_REVIEW needs a produced or approved take and an
incomplete selection; GENERATING needs a planned or generating take.

## Recovery: five kinds, kept apart
| Kind | Attempt | Job | Take | `identity_hash` | seed | Approval | Trigger |
|---|---|---|---|---|---|---|---|
| infrastructure retry | new, same job | no | no | same | same | no | `INFRASTRUCTURE` failure |
| resume (reuse stage artifact) | new, same job | no | no | same | same | no | `INFRASTRUCTURE` failure |
| resource adaptation | first of a new job | yes | yes | either | same | **yes** | `RESOURCE` failure |
| creative regeneration | first of a new job | yes | yes | different | either | no | a human, never an error |
| reproduction | first of a new job | yes | yes | same | same | no | a human |

`AttemptOrigin` and `TakeOrigin` are separate enums, so mixing levels is unrepresentable. A bad-looking output
is a *succeeded* attempt and a *rejected* take; no `ErrorClass` leads to creative regeneration. A reproduction is
`exact` only if both task fingerprints are complete and equal. A human re-run of an attempt is `MANUAL_RESTART`: never
budgeted, never automatic.

Retries and resumes have separate limits, copied onto each job as a `RecoveryPolicySnapshot`; there is no default and no
shared budget. An ended attempt carries an `AttemptEndCause`. The limits, causes and the crash-loop breaker are described
in [architecture.md](architecture.md) section 5.1. `permitted_take_recovery` says what a job refused at admission leaves
open: only `EXCEEDS_CAPACITY` on a job with a take permits adaptation.

## Validation
Entity constructors enforce field-level rules and raise `DomainValidationError`. Every enum-typed field of every
domain dataclass is type-checked at construction: a raw string is rejected even when it equals a member's value, so the
rules' identity (`is`) checks hold. A test finds these fields by introspection, and a tripwire fails if a field hides an
enum behind a type alias, a `NewType` or a `Literal`. `validate_snapshot` returns
every cross-entity finding for one project as `ValidationIssue(code, path, message)`:
- unique ids; contiguous numbering (scene and shot ordinals, take, version and attempt numbers);
- references exist; scenes, assets, jobs, gates and slots name this project; shots name an existing scene and takes an
  existing shot;
- shot, take, job and attempt states agree (e.g. the shot rules above; a produced take needs a succeeded job whose
  attempts produced its outputs; at most one live attempt, and it is the latest); job and take agree on `identity_hash`,
  `task_fingerprint` and seed; a job past QUEUED and not finished reads only available pinned inputs;
- recovery rules: what may follow which attempt, policy limits, resume artifacts and depth; reproduction keeps identity
  and seed, regeneration changes the identity, adaptation keeps the seed;
- approvals: existing subjects, one current decision, adaptation authority, as-of adaptation approval;
- asset rules: plausible metadata for the media type; a produced version is listed by its attempt; derived versions have
  lineage parents, imported ones none; lineage has no duplicates or cycles; pinned references match the content hash;
- workflow: DAG nodes unique, dependencies reference existing nodes, no duplicates, acyclic; gates match their decision;
- slot structure (`check_slot_structure`).

## Known gaps
- **Import-only shots** have no table path to APPROVED: the only edge into APPROVED is from IN_REVIEW, which needs a
  produced take. A snapshot with such an approved shot is valid, but no transition reaches it (T-11).
- **A take-less derived job does not inherit its source's review.** A version made from a take's output by a job without
  a take (e.g. a transcode) has no producing take, so binding it to an OUTPUT slot needs a selection but no content
  review.

## Deliberately not here
Id generation, timestamps policy, database models, scheduler readiness, executors, ingestion, resource admission, QC,
resolving INPUT slots into references, any license or policy catalogue. Open items:
[ADR-0010](adr/0010-domain-model-and-state-definitions.md).
