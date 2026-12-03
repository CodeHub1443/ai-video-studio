# ADR-0011: Slots, fingerprints, approval invalidation and recovery policy

**Status: Accepted (2026-12-02, UD-20), including the planner rulings R-1..R-6 and R-8..R-21 (confirmed by the
user, UD-16).** It records the M0.3a domain design
(docs/design/m0.3a-domain-amendments.md, sections A-D, the frozen design record), amended by user decisions
UD-7 (amended) and UD-12 (I-1..I-8, I-10..I-13; I-9 superseded by UD-7 amended). Implemented by the M0.3a domain and config/registry changes (branches feat/b08-domain-m03a-p1, feat/b09-config-registry-m03a and feat/b15-domain-m03a-p2, all merged into main; R-18 and R-19 by fix/b30-domain-hardening, merged; R-21 by fix/b31-m03a-closeout). This ADR records no test results. It cites symbols and design sections, not code lines. It amends no accepted ADR by itself; the amendments to accepted ADRs are in
[ADR-0009](0009-proposed-amendments-to-accepted-adrs.md) (accepted, UD-18). Labels: UD-n are user decisions, I-n are the
user's resolutions of the design's open questions (UD-12), R-n are planner rulings confirmed by the user (UD-16) (R-1..R-6 and R-8..R-21; R-7 is a tooling rule in CLAUDE.md, not a domain ruling). ADR-0008 (D-n, P-n, U-n)
and ADR-0010 (P-n, U-n) are separate series and are always named.

## Context
User decisions that this ADR gives a form:
- UD-1 Slot and SlotBinding exist in the domain; imported assets fill slots.
- UD-2 SHA-256 for objects and task fingerprints.
- UD-3 Approvals go stale only when the creative identity changes.
- UD-4 The shared retry+resume budget of 2 is rejected; nothing may assume 2.
- UD-5 Resource adaptation always creates a new Take that requires approval.
- UD-6 Pre-run adaptation approval by policy only for declared execution-only changes; an adapted result is
  always human-reviewed.
- UD-7 (amended) Separate retry and resume limits per binding or engine policy with no domain default; crash-loop
  breaker; persisted counters; policy snapshot; idempotent startup marking. Amendment: USER_STOP consumes no
  budget and does NOT count toward the breaker; STUDIO_PROCESS and HOST_RESTART interruptions count toward the
  breaker without consuming budget; engine-side failures consume budget. The design's recommendation to keep
  USER_STOP in the breaker count (design I-9) is superseded.

The M0.3 domain had one mutable `Shot.selected_take_id`, no fingerprint function, one shared budget of 2, no
route from an admission refusal to adaptation, and approvals that went stale on any change.

## Decision

### 1. Slots and slot bindings (UD-1; design section A, alternative A-2)
- A `Slot` is an owner-scoped production position: owner kind (PROJECT, SCENE, SHOT), role, direction
  (INPUT, OUTPUT, MEMBER), media type, required or optional, cardinality, constraints, and whether a selection
  approval is required. The DELIVERABLE owner kind comes with the timeline milestone (I-11).
- Cardinality is ONE or ORDERED_MANY (I-5). Unordered collections are not introduced.
- A `SlotBinding` is append-only history. It binds one AssetVersion (generated, derived or imported) pinned by
  SHA-256 to a slot, with take provenance, optional upstream binding (continuity) and supersession.
  A binding is never edited: rebinding supersedes, unbinding withdraws. The take is optional in general. A binding
  that names a take names one that lists the version among its outputs, and while the binding is ACTIVE that take is
  PRODUCED or APPROVED. In an OUTPUT slot (R-18, R-21; all `slot.take_provenance`):
  - the *producing takes* of a version are the take of its provenance job and every take whose job has an attempt
    listing the version (as an output or a stage artifact);
  - the provenance take obliges every binding, active or closed, because provenance never changes; a listing take
    obliges ACTIVE bindings only, because a listing can appear later and history is not re-judged. An obliged binding
    names a producing take;
  - any producing take is an accepted name, for active and closed bindings. A REJECTED provenance take therefore does
    not block another, APPROVED take that lists the version as its own output: naming that take is valid;
  - fallback (R-21): an unnamed ACTIVE binding of a version that some take lists among its outputs, although no job of
    a take produced or listed it, is reported too; closed bindings are not;
  - a shot's output take belongs to that shot. An IMPORTED version is listed by no attempt (`provenance.imported_listed`).
- Who binds (I-5): workflows may create continuity bindings (under R-16); humans make all other bindings. SELECTION approval
  (new `ApprovalPurpose.SELECTION` on the new `ApprovalSubjectKind.SLOT_BINDING`) is always human.
- `Shot.selected_take_id` is removed. What a shot has selected is the set of active bindings of its required OUTPUT
  slots: there may be several, and a binding of an imported version names no take. A shot may be APPROVED only if it
  has a required active OUTPUT slot and every such slot has active bindings, each with an approved SELECTION and, where
  it names a take, an APPROVED take. Nothing is persisted yet, so no migration is needed.
- Frame extraction for cross-shot continuity needs a new `Operation` and comes with the timeline milestone
  (I-11). Until then the version of a continuity binding must be the upstream binding's version or descend from it by
  lineage (`slot.continuity_lineage`). Only a human may assert the relation, and only for an imported version, which
  cannot have lineage parents.
- Slot definitions carry structural checks (always, `check_slot_structure`) and readiness checks (a separate pure
  function, `check_slot_readiness`). Design section A.7 lists the initial check codes; the code has more structural
  codes and is the source of truth.

### 2. Hashing and fingerprints (UD-2, UD-3; design section B, alternative B-3)
- Three digest families: the object digest (SHA-256 of raw bytes, bare 64-hex), the creative identity hash
  `identity_hash`, and the task fingerprint `task_fingerprint`. Further kinds: execution spec, recovery policy
  and stage key.
- Envelope: `{"alg": "sha256", "canonical_version": 2, "kind": <kind>, "payload": <payload>}`. Fingerprints of
  a different kind or canonical version are never equal and never compared by digest.
- Creative identity payload: operation, capability (the registry binding id), prompt, negative prompt, width,
  height, fps (reduced rational), duration in milliseconds, seed (decimal string), references sorted by
  `(role, index)`, and creative free parameters. It excludes database ids, execution parameters, model,
  template and engine identity, and recovery policy.
- Adaptable fields (I-1b): a registry binding may declare `width`, `height` and `duration_s` execution-only
  through a fixed allowlist; those fields then leave the identity payload and move to the execution component
  of the task fingerprint. `fps` is never adaptable.
- Task fingerprint payload: identity digest, execution parameters, models (id, role, SHA-256, size; directory
  models by manifest digest), template digest, engine id and version. Managed environment values are excluded.
  A fingerprint with an unknown component is `complete = false` (a binding that uses a template must always supply its digest; template_sha256 = None means the binding has no template, which counts as known): it is stored but never used for caching,
  deduplication or resume compatibility.
- Canonical form v2 (`CANONICAL_VERSION = 2`): RFC 8785 (JCS) over a restricted value domain. Integers are limited
  to +-(2^53-1); only the seed is encoded as a decimal string, and every other integer stays within
  +-(2^53-1). Floats follow RFC 8785 number formatting; the range applies to integers (R-12, planner ruling,
  confirmed, UD-16). ASCII keys only; `fps`
  is a rational and `duration_s` is normalized to an exact integer millisecond value; first-class collections are
  canonicalized before serialization. References gain an `index` and `(role, index)` is unique.
- The single M0.3 creative hash is replaced by `identity_hash` plus `task_fingerprint`. Reproduction needs the same
  `identity_hash` and seed; a different `task_fingerprint` is an inexact reproduction, recorded, not an error.
- No persisted data exists, so the bump from canonical v1 to v2 needs no migration. Golden vectors exist
  (`tests/domain/golden/fingerprint_v2.json`): hand-written canonical bytes; every non-error case
  records one digest from `hashlib` and one from `sha256sum`.

### 3. Approval invalidation (UD-3, UD-5, UD-6; design section D)
- Pure functions (`classify_changes`, `stale_reasons`, `advisory_reasons`, a read-only invalidation matrix) decide
  which approvals go stale. The domain computes; plan apply and asset-state changes will append the STALE transitions
  (neither exists yet).
- Creative-identity changes (matrix rows 1-10, exactly the identity payload) make take reviews, slot selections,
  downstream gates and unused adaptation approvals stale. Execution parameters (row 11), including declared-adaptable
  width, height and duration, never make take reviews, version reviews or slot selections stale (UD-3 holds by
  construction); they are advisory for take reviews and make an unused adaptation approval stale.
- Model, template and engine changes (rows 12-14) are advisory for take reviews (I-1a) and gates: a flag (execution
  drift, not reproducible), not a stale approval. They do make an unused adaptation approval stale. A recovery-policy
  change (row 15) affects nothing.
- Lifecycle events (rows 16-20, see R-20): an upstream rebinding (16) makes the downstream selection and gates stale; a
  retired or corrupt version (17, 18) makes take and version reviews, selections and gates stale; a retired slot (20)
  makes selections, gates and unused adaptation approvals stale.
- A slot-definition change (row 19) that leaves the bound version compatible keeps the selection and the gate; an
  incompatible one, or one whose compatibility is unknown, makes them stale (I-1c).
- An adaptation approval already consumed by a started take is judged as of the earliest `started_at` among the job's
  attempts (as-of evaluation; the first attempt may never have started); later staleness never retroactively
  invalidates a legitimately produced take. If nothing has started, a take that is not planned, canceled or failed needs
  an approval that is APPROVED now.
- Approval REJECTED is terminal; at most one current (PENDING, APPROVED or REJECTED) approval exists per
  subject and purpose.
- Authority rules: an adapted take is always a new take with its adapted keys named. The pre-run adaptation
  approval may be `PRE_AUTHORIZED_POLICY` only when `identity_hash` equals the source's (execution-only
  change); otherwise it is human (UD-6, R-14). CONTENT_REVIEW is human-only for all takes and versions for now (I-2,
  minimal policy catalogue: one execution-adaptation policy class per binding, nothing else). SELECTION (I-5) and
  GATE_DECISION (R-17) are human-only too.
- A plan edit moves a shot out of IN_REVIEW or APPROVED only on a creative-identity change or a retired slot
  (`shot_state_after_apply`): to DRAFT if the new spec cannot be resolved, to GENERATING if a take is in flight, otherwise
  to READY (new edge APPROVED to READY). A READY shot whose spec cannot be resolved goes to DRAFT. An execution-only change
  causes an advisory, no transition. Rows 16-19 move nothing there: when one of them stales the selection of an OUTPUT
  slot, the caller moves the shot by the APPROVED to IN_REVIEW edge.

### 4. Recovery (UD-4, UD-5, UD-7 amended; design section C, alternative C-1)
**Policy and snapshot.**
- Limits are registry data, optional on the engine (default) and on the binding (override): maximum
  infrastructure retries, maximum resumes and maximum resume depth. A binding block replaces the engine block
  as a whole; fields are not merged. No domain default exists and no shipped binding gets a block now
  (I-8: per-binding limits unset).
- A Job stores a required `RecoveryPolicySnapshot` (source, the three limits, digest) at creation. A later
  registry change never alters a running job's budget. The domain never contains a literal default such as 2.
- R-9 (planner ruling under UD-7, confirmed, UD-16) `max_resume_depth`, when set, must be >= 1; None means a depth of 1.

**Attempt causes.** An interrupted or failed attempt carries a cause: ENGINE, STUDIO_PROCESS, HOST_RESTART or
USER_STOP (FAILED implies ENGINE). Initiator is AUTOMATIC or HUMAN; a human re-run has origin MANUAL_RESTART
and is never budgeted. Counters are always derived from persisted attempt rows, never held in memory.

**Budget and breaker (UD-7 amended).**
| Cause | Consumes budget | Counts toward the breaker | Automatic follow-up |
|---|---|---|---|
| ENGINE (failed, or interrupted after start) | yes | no | per policy limit |
| STUDIO_PROCESS (interrupted) | no | yes | per policy (non-budget) |
| HOST_RESTART (interrupted) | no | yes | per policy (non-budget) |
| USER_STOP (interrupted) | no | no | never (R-2) |

ENGINE requires a started attempt.

**Planner rulings under UD-7 (R-1 to R-5 and R-8 to R-12; confirmed by the user, UD-16).**
- R-1 The breaker counts an interrupt by its interruption time (`finished_at`, set when the interruption is
  marked), not by `started_at`.
- R-2 After USER_STOP there is never an automatic follow-up; only a human MANUAL_RESTART.
- R-3 An attempt interrupted before it started is not recovery: re-dispatch consumes no budget, needs no policy
  limit and never counts toward the breaker.
- R-11 (planner ruling under UD-7, confirmed, UD-16) R-2 takes precedence over R-3. A re-dispatch after a never-started
  attempt is an AUTOMATIC attempt with origin INFRASTRUCTURE_RETRY. Attempt states that imply the engine ran
  require `started_at`. PENDING forbids started_at; RUNNING, INGESTING, SUCCEEDED and FAILED require it; INTERRUPTED and CANCELED may omit it; a launch failure (PENDING -> FAILED) stamps started_at when it fails.
- R-4 Breaker K and T have no code defaults. Their values live only in `config/studio.toml` (K = 3 interrupts
  within T = 1800 s, provisional: I-8). If the configuration is absent, the breaker fails closed. K and T fail
  closed independently: an absent K is K = 1, and an absent T means an unbounded window (every counted
  interrupt since the last reset). R-8 makes the wording "only in `config/studio.toml`" precise.
- R-8 (planner ruling under UD-7, confirmed, UD-16; supersedes R-4's wording and keeps its substance) K and T may be
  set only in the base `studio.toml` (the file `config_dir()` selects). A value from an environment overlay
  file or a `STUDIO_*` environment variable is a settings error. Constructor keyword arguments remain
  allowed. Values are strict integers. There are no code defaults.
- R-5 A limit of None means that recovery kind is never automatic. A limit of 0 means no budget-consuming
  follow-ups, while non-budget follow-ups (after STUDIO_PROCESS or HOST_RESTART) remain allowed.

**Further planner rulings (R-6 and R-13 to R-21; confirmed by the user, UD-16).** Unlike the list above
they are not limited to UD-7; they are kept here so that every ruling is in one place.
- R-6 The registry's reserved-field set and execution-only allowlist are the domain's objects (imported), not copies.
- R-13 Domain contracts were frozen during M0.3a round 2: `RESERVED_CREATIVE_KEYS`, the execution-only allowlist, the
  recovery-policy field names, the vocab members, canonical v2 and the fingerprint semantics; golden vectors unchanged.
- R-14 A POLICY-authorized RESOURCE_ADAPTATION needs an adapted take, a known source take, an `identity_hash` equal to
  the source's, and non-empty, lexically valid `adapted_keys` (any key outside the creative identity, not only
  width/height/duration_s). Which keys a given policy permits is checked by the caller against the binding's policy
  class (I-2). Otherwise the approval is HUMAN.
- R-15 `needs_audio`: None = no constraint, True = audio required, False = audio not required (always satisfied). True on
  IMAGE, MASK, TEXT or TIMELINE slots is rejected. "Must be silent" is not representable yet.
- R-16 A WORKFLOW binding needs an upstream binding in a different slot and a `SlotLink` from the upstream slot to the
  bound slot. The same-slot rule judges history; the link rule judges only ACTIVE bindings.
- R-17 GATE_DECISION approvals are human-only for now; pre-authorized QC policies are future work.
- R-18 (implemented by B-30, merged) "Produced by a take" means the take of the version's provenance job, or any take
  whose job has an attempt listing the version (as an output or a stage artifact). Obligation in an OUTPUT slot: the
  provenance part applies to all bindings; the listing part applies to ACTIVE bindings only. Any producing take is an
  accepted name for active and closed bindings. When the provenance take is REJECTED and another, APPROVED take lists
  the version as its own output, naming that take is valid. An IMPORTED version must not be listed by any attempt.
- R-19 (implemented by B-30, merged) `recovery.py` and `breaker.py` received enum type checks only, in the constructors
  of `RecoveryRule` and `JobFailure` (`recovery.py`) and `BreakerEvent`, `AttemptInterruption` and `JobTransition`
  (`breaker.py`); no other change to frozen contracts.
- R-20 UD-3 ("stale only on creative-identity change") governs parameter changes: execution, model, template, engine and
  recovery changes never stale take, version or selection approvals. Asset and slot lifecycle events (rows 16-20: upstream
  rebinding, version retired or corrupt, incompatible slot definition, slot retired) are not parameter changes and stale
  per the matrix accepted under I-1. A required OUTPUT slot always needs an approved SELECTION for shot approval, even with
  `requires_selection_approval=False`; that flag governs readiness only (design A.5).
- R-21 (implemented by B-31) The fallback take rule (an unnamed binding in an OUTPUT slot of a version that a take lists
  among its outputs is reported, `slot.take_provenance`) is listing-based, so it judges ACTIVE bindings only: a later
  listing never re-judges closed history.

**Resume.** A RESUME attempt is valid only if the artifact was listed by an earlier attempt of the same job,
its SHA-256 matches the pinned hash, its stage key matches the job's task fingerprint and stage (the fingerprint
must be complete), it is available, and the chain of consecutive resumes is within the maximum resume depth.

**Breaker mechanics.** Append-only events (tripped, reset, quarantine lifted) in the global database. The
domain is clock-free (`now` is passed in). On trip the queue is paused and the registry binding of the attempt
that reached K is quarantined. Reset and quarantine lift are human actions; nothing resets automatically. R-10 (planner ruling under UD-7,
confirmed, UD-16): events are ordered by an explicit sequence number (unique and strictly increasing, with `at`
non-decreasing), never by time alone.

**Startup marking.** A pure function selects attempts still in PENDING, RUNNING or INGESTING and marks them
INTERRUPTED with cause HOST_RESTART (started before the host boot) or STUDIO_PROCESS, recording the boot id.
INTERRUPTED is terminal, so a second run in the same boot finds nothing: marking is idempotent and applied in
one transaction. R-12 (planner ruling, confirmed, UD-16): idempotency requires atomic persistence of one boot's
transitions (persistence milestone).

**Admission refusal route.** A job-level failure record (error class, refusal reason, detail) replaces a
synthetic attempt. A permanent refusal fails the job with error class RESOURCE. EXCEEDS_CAPACITY on a job with
a take permits resource adaptation (a new take, UD-5). UNKNOWN_REQUIREMENT and PROFILE_INCOMPLETE permit none;
the route is calibration (the direction chosen in I-6; its amendment of ADR-0008 D-1 in
[ADR-0009](0009-proposed-amendments-to-accepted-adrs.md) is accepted, UD-18, but not yet implemented). A job without a take has no adaptation path (I-12):
a human re-plans it as a new job with `source_job_id`.

**Provisional values.** K, T, every recovery limit and every other threshold in this ADR are provisional until
calibrated. They live in configuration or registry data, never in the domain. The AST tripwire tests (no default budget,
domain imports) are tripwires, not proofs (R-12, planner ruling, confirmed, UD-16).

## Consequences
- The single M0.3 creative hash is replaced and the canonical version becomes 2; no persisted data exists, so no migration.
- Take, version and selection approvals stay valid across execution, model, template, engine and recovery-policy changes;
  the user sees advisories. Only an unused adaptation approval goes stale on execution, model, template or engine changes.
- The domain gains slots, fingerprint, invalidation and breaker modules; `studio.domain` remains standard-library
  only and uses `hashlib` for digests.
- Until limits are set, nothing recovers automatically after an engine failure; a human re-runs.
- Its acceptance (UD-20), with that of ADR-0010 (UD-19), retires the M0.3 text of ADR-0010, including its shared
  budget of 2, which conflicted with UD-4 and UD-7.

## Open items
- The DELIVERABLE slot owner and a frame-extraction operation (I-11, timeline milestone).
- Calibration of K, T and any per-binding limit (I-8).
- The converter from registry policy to the domain snapshot belongs to the scheduler milestone.
