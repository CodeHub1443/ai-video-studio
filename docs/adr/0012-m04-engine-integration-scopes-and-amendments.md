# ADR-0012: M0.4 engine integration: scopes, guard rules and amendments to ADR-0002, ADR-0003 and ADR-0008

**Status: PROPOSED, awaiting approval.** The accepted ADRs stay unchanged until this ADR is approved. Until then,
the text of ADR-0002, ADR-0003, ADR-0008 and ADR-0009 is the accepted position. If this ADR is approved, it
supersedes only the parts it names below (decision D-8 of
[ADR-0008](0008-configuration-and-registry-design.md)). ADR-0001..0011 are not edited.

The operator chose the directions recorded here as user decisions UD-21 and UD-22
([m0.4-decisions.md](../design/m0.4-decisions.md)). Those decisions accept the design's recommendations. They do
not accept this ADR.

Every section cites the M0.4 design
([m0.4-engine-integration.md](../design/m0.4-engine-integration.md), merged at 64a801f) by section number. Labels:
- UD-n are user decisions;
- Q-n are the design's questions (section 12.2), and R-n its planner rulings;
- I-n are the user's resolutions recorded in ADR-0009 (UD-12);
- ADR-0008 items (A-n, D-n, P-n, U-n) are a separate series and are always named.

| Section | Accepted text it changes or refines | Design sections | Q |
|---|---|---|---|
| a. I-7 scope details | refines ADR-0009 "To ADR-0003" item 4 (I-7), which fixed the direction only | 4; 3.3 | Q-1 |
| b. Operator inbox scope | new read-only scope; no accepted text changed | 4; 3.2.5; 9 | Q-22 |
| c. Most-specific-scope rule | refines how the access policy picks a scope (security-model.md section 3); no ADR text changed | 4 (item 2); 10 | Q-24 |
| d. `refuse_multilink_read` | narrows the READ allowance of ADR-0008 U-16 / P-2 for flagged scopes only | 4 | Q-22 |
| e. LTX version read scopes | read-only exception to ADR-0003's guard clause; narrows the open obligation of ADR-0008 U-12 and ADR-0009 "To ADR-0003" item 3 | 3.3; 4; 3.6; 12.1 | Q-11, Q-28 |
| f. ADR-0002 amendment | adds one ComfyUI endpoint to ADR-0002's list | 3.2; 7.5; 12.1 | Q-2 |
| g. ADR-0008 A-4 change | replaces "template resolution deferred to M2.1" for a minimal resolved template | 3.2.5; 11 | Q-10 |
| h. Reading of ADR-0008 P-11 | states where calibration references live while the profile stays provisional | 5.5; 3.6 | Q-25 (with Q-6) |

## Context

M0.4 runs the first real engine jobs: one ComfyUI text-to-image binding and one LTX text-to-video binding,
calibrated and then used for a human-approved take. To do that:
- LTX must read a studio-written prompt file and write temporary and cache files somewhere other than its own
  repository or the user's folders. ADR-0009 (UD-18) approved the direction (I-7, handoff and scratch scopes) but
  not the layout, ownership or lifecycle.
- The operator needs one place to hand the studio inputs (prompt files, a ComfyUI template export), and that place
  must not open a path to LTX's protected `prompts\` folder.
- ADR-0003 requires "the LTX commit in every run", but its own guard clause keeps the studio away from `.git` and
  from every file Git tracks. A git process is not acceptable, because it can write `.git\index` and run
  configured programs (design 3.3, R-24).
- ADR-0002 lets the studio interrupt only a *running* prompt. `/interrupt` is check-then-act and global (design
  3.2), and a *pending* studio prompt cannot be removed at all.
- ADR-0008 A-4 defers template resolution to M2.1. ADR-0011 requires a template digest for any binding that uses a
  template, so a ComfyUI take without one would claim a complete fingerprint falsely (design 3.2.5).
- ADR-0008 P-11 allows a `calibration_ref` only on a non-provisional hardware profile. ADR-0007 item 6 keeps the
  profile provisional until M3.2, but M0.4 calibrates bindings (design 5.5).

## Decision

### a. I-7 scope details (Q-1; design sections 4 and 3.3)
- **Pinned roots** (constants in `studio.config.namespaces`, not configuration, as ADR-0008 D-2 requires):
  - `HANDOFF_SUBDIR = "handoff"`: `<cache_root>\handoff\<engine>\<job_id>\a<n>\`. It is studio-owned, and the engine
    may READ there. It holds `prompt.txt` (and `start.png` from M0.5).
  - `ENGINE_SCRATCH_SUBDIR = "engine-scratch"`: `<cache_root>\engine-scratch\<engine>\`, with:
    - `runs\<job_id>\a<n>\temp\` per attempt; `TEMP` and `TMP` point here;
    - `persistent\{hf,torch,xdg,cuda,triton}\` per engine, kept between runs. `HF_HOME`, `TORCH_HOME`,
      `XDG_CACHE_HOME`, `CUDA_CACHE_PATH` and `TRITON_CACHE_DIR` point here, so that compiled GPU code and model
      caches are not rebuilt cold on every run.
  - A calibration run uses `<run_id>\c1\` in place of `<job_id>\a<n>\`.
  - In M0.4, `<engine>` is `ltx` only.
- **Scopes.**
  - `ltx_handoff`: owner STUDIO. The studio may read, write and delete; LTX may READ.
  - `ltx_scratch`: owner LTX. LTX may READ and WRITE. The studio may READ, plus only the lifecycle operations
    listed under "Ownership" below (`Scope.studio_ops`).
  - The handoff READ grant is carried by `Scope.engine_reads`. Existing scopes keep empty sets and their current
    behaviour.
- **Build rule.** `build_access_policy` keeps the rule "an engine output scope lies inside its engine tree" and
  adds "an engine scratch scope is exactly `<cache_root>\engine-scratch\<engine>`". This is the change to the
  engine-tree rule that ADR-0009 item 4 foresaw.
- **Ownership (S-1, engine-owned, as ADR-0009 says).** The studio:
  - reads;
  - before launch, creates the per-attempt folder and, once, the `persistent\` folders;
  - deletes an attempt's folder contents per child after the attempt is terminal, unless a debug flag keeps them;
  - empties `persistent\` only when the operator runs `studio scratch clear <engine>`.

  Every deletion goes through `authorize` / `authorize_child` with `revalidate`, and it requires the
  single-instance lock (Q-12), so it never runs during a render. A deletion that the guard refuses is reported,
  never forced. Handoff files are deleted when the attempt is terminal; the prompt is kept in the database.
- **Child environment.** It is built from an allowlist, never from `os.environ`:
  - system variables Windows and Python need (`SystemRoot`, `SystemDrive`, `windir`, `COMSPEC`, `PATHEXT`, `PATH`,
    `USERPROFILE`, `NUMBER_OF_PROCESSORS`, `PROCESSOR_ARCHITECTURE`);
  - **`LOCALAPPDATA` and `APPDATA` passed through unchanged**, because Windows components and the graphics driver
    rely on them;
  - the managed environment above, plus the binding's offline flags (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`,
    `HF_HUB_DISABLE_TELEMETRY=1`) and the other S4 additions of design section 3.3;
  - execution-only task keys (`SYNC_S1`).

  Values are never logged. Managed variables are never task parameters and are never hashed.
- **Stated assumptions (UNVERIFIED, pinned by S17):**
  - the exact minimum of the passed-through environment;
  - that the five cache redirects cover every cache an LTX run writes, and that the persistent caches are reused;
  - that a cache changes how fast a result is computed, not what is computed. A persistent cache is a run input
    that the fingerprint does not record (design 4, "Lifecycle"; 12.1).

### b. Operator inbox scope (Q-22; design sections 4, 3.2.5 and 9)
- A new configured root, `PathsConfig.inbox_root`, with the default `E:\AI_VIDEO_STUDIO\inbox` (configurable so
  that tests can use a sandbox). `_validate_layout` keeps it from overlapping any studio root, the engine trees,
  the model folders and `software_root`.
- Scope `operator_inbox`: base `inbox_root`, mode SUBTREE, **owner none**. The studio may READ only, through
  `authorize(READ)`. No engine has access.
- A new `DenyRule("inbox", ..., _MUTATING)` makes the inbox read-only to every actor. It is never a write target,
  and the studio never deletes anything in it.
- `refuse_multilink_read` is set (section d), so a hard link from the inbox to a file under LTX's protected
  `prompts\` is refused.
- The inbox receives only operator inputs: prompt files and the ComfyUI template export. Prompt text reaches the
  studio only as `--prompt` text or as a file in this scope; any other operator path is rejected. Planner and
  review reports go to `E:\AI_VIDEO_STUDIO\planner-handoff\`, which lies outside every studio scope.

### c. Most-specific-scope rule (Q-24; design section 4, code change item 2, and section 10)
`AccessPolicy.check` judges a path by the **deepest** scope that contains it. Without this rule, the general
studio-owned `cache` scope would answer for paths inside `ltx_scratch`, and the result would depend on the order
of the scope list.

**Safety argument: the rule widens nothing.**
- **Deny first.** The deny rules are still evaluated before any scope (the loop over `self.deny` in `scopes.py`),
  so `episodes\`, `prompts\` (P-10), `software\` and the new `inbox` deny stay closed whatever scope matches.
- **No existing scope nests.** `_validate_layout` forbids nested studio roots and overlapping external roots
  (`settings.py`), and the engine output scopes sit under roots that are not scopes themselves. The rule therefore
  changes no existing decision.
- **Inside scratch, the rule narrows.** The studio gets READ plus the lifecycle operations of `studio_ops`, where
  the enclosing `cache` scope would have granted it everything.
- **LTX gains exactly what I-7 grants:** READ in handoff, READ and WRITE in scratch.

The S2 tests run every policy case with the scope list in its declared order **and** reversed, and require
identical decisions.

### d. The `refuse_multilink_read` scope flag (Q-22, R-34; design section 4)
- Today, `authorize` refuses a multi-link file in every scope that has an owner. In a scope owned by nobody it
  allows a READ and flags it (ADR-0008 U-16, I-13; `guard.py`).
- `Scope` gains `refuse_multilink_read: bool = False`. `authorize` then allows a flagged multi-link READ only when
  `scope.owner is None` **and** the flag is not set; otherwise it refuses. This is the only change to `authorize`'s
  conditions, and `authorize` still serves only the studio.
- The flag is set on `operator_inbox` and on every LTX version scope (section e).
- The existing read-only scopes `assets`, `models` and `ltx_models` keep U-16 unchanged: a multi-link READ is
  allowed and flagged (the model-digest pass reports it). Handoff (studio-owned) and scratch (engine-owned) refuse
  multi-link reads, as owned scopes do today.

### e. LTX version read-only scopes (Q-11, Q-28; design sections 3.3 "Version", 4, 3.6 and 12.1)
- **Scopes.** Five new scopes, each **owned by nobody**, READ only, with `refuse_multilink_read` set:

  | Scope | Base | Match mode |
  |---|---|---|
  | `ltx_git_head` | `<ltx>\.git\HEAD` | EXACT |
  | `ltx_git_packed_refs` | `<ltx>\.git\packed-refs` | EXACT |
  | `ltx_git_branch_refs` | `<ltx>\.git\refs\heads` | SUBTREE |
  | `ltx_render_script` | `<ltx>\render.py` | EXACT |
  | `ltx_stream_sources` | `<ltx>\stream` | NAME_SUFFIX `.py` (entries directly below `stream` only) |

- `MatchMode` gains `EXACT` (the base path itself only) and `NAME_SUFFIX` (entries directly below the base whose
  name ends in the suffix).
- Because no actor owns these scopes, no actor may write there (`Scope.permits`). None of them overlaps
  `episodes\` or `prompts\`, and the deny rules stay first. The engine-tree check of `build_access_policy` does
  not apply to scopes without an owner.
- **No git process ever runs in the LTX repository.** The reads and the version format are those of design
  section 3.3:
  - `.git\HEAD`, then the branch ref or `packed-refs`;
  - a SHA-256 manifest digest of `render.py` and every `*.py` file directly in `stream\`;
  - the version string `"<commit>+src:<manifest sha256>"`.

  Any refusal or parse failure gives an unknown version. Under design section 3.6 an unknown version fails closed:
  `take create` refuses, a launch fails with INVALID_SPEC, and a calibration does not start.
- **Exception to accepted ADR-0003.** These reads are an **explicit read-only exception** to ADR-0003's guard
  clause: "A path guard allows only `videos/studio/**`, `latents/studio-*`, `logs/studio-*`, `previews/studio-*`
  and denies `episodes/**`, `prompts/**` and anything tracked by Git". `render.py` and `stream\*.py` are tracked
  by Git, and the `.git` files lie outside the allowed set.
  - The exception also **narrows the open obligation** that ADR-0008 U-12 (an open item, not an accepted
    decision) and ADR-0009 "To ADR-0003" item 3 carry for the "anything tracked by Git" deny: these five paths are
    exempt for READ, and the obligation stands for everything else.
  - Per ADR-0008 D-8, this supersedes only that part of ADR-0003 and only for these paths. The rest of ADR-0003,
    including "never modifies the LTX repository", is unchanged.
- **Stated limit (design 12.1, R17).** Listing the folder `<ltx>\stream` itself is a directory read outside every
  scope, because `NAME_SUFFIX` covers only the entries below its base. Each listed `*.py` file is then read only
  through `authorize(READ)`. Libraries in LTX's `.venv` are not covered by the digest.

### f. Amendment of ADR-0002: cancelling the studio's own ComfyUI prompt (Q-2; design sections 3.2, 7.5 and 12.1)
- ADR-0002's list of permitted calls gains **`POST /api/jobs/{id}/cancel`, only with the `prompt_id` of a prompt the
  studio itself submitted**, recorded in `engine_runs`. It removes a pending studio prompt from ComfyUI's queue or
  interrupts it atomically if it is running (`interrupt_if_running`).
- The studio **never** cancels or interrupts a foreign prompt.
- `POST /interrupt` stays permitted only with the studio's own `prompt_id`, after a `GET /queue` re-check
  immediately before. It is **never** sent without an id, because a body without `prompt_id` is a global
  interrupt.
- `POST /queue {"delete": [...]}` is not adopted.
- **Until this section is accepted,** a stop request on a pending studio prompt waits until the prompt starts and
  then interrupts it by id, under the rules above (design 3.2, 7.5). The millisecond race of the check-then-act
  `/interrupt` remains an accepted risk (design 12.1, R13).
- Everything else in ADR-0002 is unchanged: the studio never starts, stops, restarts or reconfigures ComfyUI.

### g. Change to ADR-0008 A-4: minimal template resolution in M0.4 (Q-10; design sections 3.2.5 and 11)
- In ADR-0008 A-4, the clause "template resolution deferred to M2.1 with unresolved references marked" is replaced
  **for the minimal case only**. `TemplateRef` gains a `resolved` form:
  - a repository-relative path;
  - the template's SHA-256;
  - a patch map from the five roles the studio changes per run (positive prompt text, seed, width, height, save
    prefix) to `(node id, input name)`.
- The operator exports the ComfyUI workflow in API format once, into the operator inbox (section b). Slice S4
  copies it unchanged into `workflows/comfyui/` and records its digest. The adapter loads it, checks the hash and
  patches only those five inputs. The live doctor validates its node classes against `/object_info`.
- The reason is ADR-0011: "a binding that uses a template must always supply its digest". Without a resolved
  template, `template_sha256 = None` would claim "no template".
- The `unresolved` status stays valid for other bindings. The rest of A-4 is unchanged, and so is full template
  handling (parameterised templates, more roles, template management), which stays in M2.1.

### h. Reading of ADR-0008 P-11: per-binding calibration references (Q-25, with Q-6; design sections 5.5 and 3.6)
- ADR-0008 P-11 ("a hardware profile may be `provisional = false` only with a `calibration_ref`") governs the
  **machine profile**. It is read as not applying to binding measurements, which carry their own reference.
- A calibrated binding requirement (`vram_gb`, `ram_gb`, `commit_gb`, `est_minutes`) is recorded as a `Quantity`
  with basis `measured` and a `source` that names:
  - the calibration run id and date;
  - the size and frame count;
  - the engine version it was measured on;
  - the SHA-256 of the calibration report.

  A person applies it through a brief and a reviewed commit (Q-5); the studio never writes the registry.
- **The hardware profile stays `provisional = true`, without `calibration_ref`,** as ADR-0007 item 6 requires
  until M3.2. Slice S13b writes the measured `system_ram_gb` and `commit_limit_gb`, confirmed by the operator
  (Q-6), into the still-provisional profile. That does not make the profile calibrated.

## Consequences
- **Implementing slices** (design section 11):
  - S2 implements sections a-e, with tests in both scope-list orders and multi-link cases for the inbox, the LTX
    version scopes and the unchanged U-16 scopes;
  - S4 implements section g;
  - S6 uses section f only after acceptance;
  - S10, S15 and S19 follow section h.
- **Until this ADR is accepted,** the accepted ADR text governs:
  - no slice relies on the `/api/jobs/{id}/cancel` endpoint, on a resolved template, on the LTX version reads or
    on the new scopes, beyond what the accepted ADRs already allow;
  - an LTX version that cannot be read is unknown, and design section 3.6 then fails closed.
- **If accepted:**
  - ADR-0002's endpoint list gains one endpoint, limited to the studio's own prompt ids;
  - ADR-0003's guard clause gains one read-only exception for five named paths;
  - ADR-0008 A-4 loses its deferral for the minimal template;
  - ADR-0008 P-11 is read as stated in section h.

  ADR-0001..0011 are not edited; this ADR is the superseding record (ADR-0008 D-8). docs/security-model.md and
  docs/configuration.md are updated by S2 when the scopes are implemented.
- **Stated limits carry over:** the unmodelled `stream` listing, the persistent caches outside the fingerprint,
  and the UNVERIFIED items of design section 12.1.
- **Not decided here:** D11 (protected perfume files) stays open, and `episodes\` and `prompts\` stay closed to
  every actor. The rest of the "anything tracked by Git" obligation stays open (ADR-0008 U-12).
