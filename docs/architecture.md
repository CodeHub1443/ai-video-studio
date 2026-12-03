# Architecture (condensed, Revision 2)

Status: accepted direction. Thresholds are **provisional** until authorized calibration.

## 1. Shape
A modular monolith (`studio`, torch-free) owns the domain model, plan sync, DAG scheduler, resource
manager, executors, asset store, QC, review and post-production. All GPU work runs out of process:
- **ComfyUI**: persistent HTTP/WebSocket service, externally managed (ADR-0002).
- **LTX-2.5**: ephemeral subprocess tree via its unchanged `render.py` (ADR-0003).
- **Workers** (TTS, ASR, upscaling; later): ephemeral subprocesses in their own venvs.
- **FFmpeg/ffprobe**: media tools.

Interface is CLI-first. A local web UI and an optional LLM assistant come later; the core never imports them.

## 2. Layers and responsibilities
| Layer | Owns | Must not |
|---|---|---|
| Workflow recipes | Plan intent -> job/gate graph, idempotently | Execute, inspect GPU state |
| DAG scheduler | Job/gate states, readiness, priority, affinity, retry decisions | Read telemetry or engine internals |
| Resource manager | GPU state machine, RAM/commit budget, admission, leases | Know about shots or gates |
| Executors | Run one attempt under a lease, events, outputs, `error_class` | Decide retries |
| Asset ingest | Atomic, verified import; DB commit completing an attempt | Run engines |

Human approval gates never hold a lease. Independent branches proceed while gates are open.

## 3. Engine contract
Minimal common surface: `capabilities`, `prepare`, `requirements`, `execute`. Lifecycle is expressed by
optional mixins: `ResidentService` (ComfyUI), `EphemeralProcess` (LTX, workers), `MediaTool` (FFmpeg),
`Resumable`, `Previewable`. Task parameters are split into **creative** (part of the creative identity,
`identity_hash`) and **execution-only** (not part of it; still covered by the `task_fingerprint`).

## 4. GPU lifecycle
States: `GPU_UNKNOWN`, `GPU_IDLE`, `GPU_RELEASING`, `GPU_RELEASED` (10 s verdict), `GPU_LEASED`,
`GPU_RETURNING`, `GPU_BLOCKED_EXTERNAL`, `GPU_FAULT`.

Signals measured separately: S1 device VRAM (NVML), S2 ComfyUI allocator reservation (`/system_stats`
`torch_vram_total`), S3 CUDA-context budget, S4 RAM and commit headroom, S5 GPU utilization (advisory),
S6 external activity. Under WDDM per-process VRAM is not reported, so accounting is device-level.

### 4.1 Admission formula (correction to section 6.3 of the original Revision 2 document)
The original Revision 2 document is not reproduced in this repository; this file is its condensed form.
Revision 2 wrote: `need_vram + sum(cuda_context of other live processes) + margin <= S1.free`.
That double-counts: NVML device free VRAM already excludes memory held by every live process,
including their CUDA contexts. Corrected rule:

```
admit(E, task)  iff  S1.free_min_over_window  >=  need_vram(E, task) + new_context_term + vram_margin
```
- **S1 (NVML device free VRAM) is the primary hard measurement.** It is the only ground truth for the whole device.
- **Other processes' contexts are not added.** They are already reflected in S1.
- **`new_context_term`** covers only the context of the process about to be started, and only if the
  registry's `need_vram` estimate for that engine does not already include it (flag `estimate_includes_context`).
  For the already-resident ComfyUI process the term is 0.
- **Uncertainty is handled conservatively** by `vram_margin` and the jitter check, not by summing guesses. An
  unknown or unmeasurable quantity is rounded against admission (wait or adapt), never toward it.
- **S2/S3 are not summed into the gate.** S2 decides whether ComfyUI has yielded memory (release condition);
  S3 is retained only as a calibration constant for `new_context_term` and for diagnostics.
- **All thresholds are provisional** (margin 0.3 GB, jitter 128 MB, window 5 x 1 s, context default 400 MB,
  etc.) until an explicitly authorized calibration milestone (M3.2) measures them.
- **Unknown requirements are never admissible** (user decision, ADR-0008 D-1; amendment to ADR-0007 in
  ADR-0009, accepted, with a calibration job class (I-6) that is not yet implemented). A binding whose VRAM, RAM or commit need is unknown (`null` in the registry)
  cannot pass static compatibility or admission; it is not assumed to be small.

## 5. Scheduler and retries
Job states: `QUEUED, BLOCKED, READY, WAITING_RESOURCES, RUNNING, INGESTING, SUCCEEDED, RETRY_PENDING,
FAILED, CANCELED, INTERRUPTED`. Gates are DAG nodes. Gate decisions are made by a person for now;
pre-authorized QC policies are future work (R-17).
Retry taxonomy: infrastructure retry (same seed and creative params, same `identity_hash`), resume
(reuse a matching stage-1 artifact), resource adaptation (new take and job, needs approval), creative
regeneration (new take), reproduction. The resolved task and seed are persisted before the first attempt.

A resource adaptation may be pre-authorized by a policy only when the creative identity is unchanged
(execution-only changes); otherwise a person approves it. The adapted result is always reviewed by a person
(UD-6). The domain enforces these authority rules on recorded approvals (`Approval`, `validate_snapshot`): a
policy-authorized adaptation must meet R-14, and content reviews, slot selections and gate decisions are
human-only. Which keys a policy permits is the caller's check (`check_adapted_keys`). No scheduler or persistence
exists yet. See [domain-model.md](domain-model.md).

### 5.1 Recovery limits and the crash-loop breaker
The M0.3 shared budget for retries and resumes was rejected (UD-4). Its replacement (UD-7, as amended) is
implemented as **pure domain rules only** (`studio.domain.recovery`, `breaker`, `validation`): no scheduler or
persistence exists yet. Details and planner rulings are in
[ADR-0011](adr/0011-slots-fingerprints-recovery.md) (accepted, UD-20).
- Retries and resumes have **separate limits** from a binding or engine policy, copied onto each job as a
  snapshot. There is no default.
- What `max_infrastructure_retries` and `max_resumes` mean (`RecoveryPolicySnapshot`; `permits` is true for any
  limit that is set, including 0):
  - unset (`null`): that kind is never automatic;
  - `0`: no budget-consuming follow-ups, but follow-ups after `STUDIO_PROCESS` or `HOST_RESTART` interruptions
    (which consume no budget) are still allowed;
  - `n`: up to `n` budget-consuming follow-ups.
- Exception (R-3): an attempt interrupted before it started may be re-dispatched (no scheduler exists yet) as
  an `AUTOMATIC` `INFRASTRUCTURE_RETRY`, using no budget and needing no policy limit, unless the user stopped
  it (R-2 outranks R-3, per R-11).
- Engine-side failures consume the budget. `STUDIO_PROCESS` and `HOST_RESTART` interruptions of a started
  attempt consume none but count toward the breaker. `USER_STOP` does neither and is never followed
  automatically: only a human `MANUAL_RESTART`.
- Used counts are derived from attempt rows, not kept in a counter.
- The breaker's `K` and window come from configuration (configuration.md); unset values fail closed. A `RESET`
  event must name a person (`BreakerEvent`), and nothing resets with time.
- Startup marking (`startup_interruptions`) computes which live attempts become `INTERRUPTED`. Running it again
  finds nothing **only if** all of one boot's transitions are persisted atomically (R-12). That persistence does
  not exist yet, so idempotency is a requirement on it, not a guarantee today.

## 6. Assets
Per-project, content-addressed, immutable objects (SHA-256). Atomic staged ingest, then a single DB
transaction. Separate concepts: Object, Asset, AssetVersion, Slot, SlotBinding, LineageEdge, Approval.
See ADR-0006 for move/copy/hardlink rules (designed, not implemented; ADR-0009, accepted, amends them
because the studio may not delete or move-source-delete in engine directories). `assets/` holds read-only
originals: they are only ever copied from. Access is limited by actor and operation
(docs/security-model.md).

## 7. Plan and database
YAML (`projects/<slug>/plan/`) is authored intent; SQLite (`data/studio.db`) is runtime history. Changes
go `plan diff` -> `plan apply --confirm <diffhash>`. Apply is append-only: it archives and marks approvals
stale, never deleting takes, assets, approvals or history.

## 8. Post-production
FFmpeg is the render engine via a timeline -> filtergraph compiler. NVENC/NVDEC/CUDA filters are real GPU
work (VRAM, encoder time, bandwidth) and require the lease; masters default to CPU encoders.

## 9. Not yet decided
Delivery format, audio sources and licenses (D7-D9; every model license is currently `unknown`), the
hardlink-or-copy choice (D6), import of protected perfume files (D11), and all resource requirements and
thresholds (provisional or unknown until M3.x calibration). The open items of M0.2 are listed in
`docs/adr/0008-configuration-and-registry-design.md`.
