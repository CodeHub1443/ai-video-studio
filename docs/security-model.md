# Security model (filesystem and configuration)

Scope: what the configuration package (`studio.config`) and the registry loader declare and validate.
**No component writes, moves or deletes files yet**: the guard only inspects, and no file layer consumes it.
Tests for it are in `tests/config/`. Items marked *(approved)* implement decisions the user supplied,
including ADR-0008 group B (UD-17) and ADR-0009 (UD-18); ADR-0008's open items stay open.

## 1. Ownership and actors

Three actors: the **studio**, **ComfyUI** and **LTX**. Four operations: read, write, delete, move-source
(a move deletes its source, so it is judged as a delete there).

| Location | Owner | Studio may | Engine may |
|---|---|---|---|
| `projects`, `cache`, `logs`, `data`, `outputs\studio` | studio | read, write, delete, move-source | nothing |
| `assets\` (read-only originals) | nobody | **read only** | nothing |
| `models`, LTX weights | nobody | **read only** | not modelled by the policy (see below) |
| `<comfyui_output_dir>\studio\**` | ComfyUI | **read/import only** | ComfyUI writes |
| `<ltx>\videos\studio\**`, `<ltx>\{latents,logs,previews}\studio-*` | LTX | **read/import only** | LTX writes |
| `<cache>\handoff\ltx\**` (scope `ltx_handoff`) | studio | read, write, delete, move-source | **LTX reads** (nothing else) |
| `<cache>\engine-scratch\ltx\**` (scope `ltx_scratch`) | LTX | read, write, delete (lifecycle, see section 3); **not** move-source | LTX reads and writes |
| `<inbox_root>` (scope `operator_inbox`, default `E:\AI_VIDEO_STUDIO\inbox`) | nobody | **read only**; the deny rule `inbox` refuses every mutation for every actor | nothing |
| five LTX version paths: `<ltx>\.git\HEAD`, `.git\packed-refs`, `.git\refs\heads` (the folder `.git\refs\heads` and everything below it), `render.py`, `stream\*.py` (direct entries) | nobody | **read only** | nothing |
| `<ltx>\episodes`, `<ltx>\prompts` | nobody | **nothing** (undecided D11) | nothing |
| everything else, including the rest of `outputs\`, `software\` | - | read nothing, write nothing (default deny; `software\` and models explicitly denied for mutation) | - |

*(approved)* The studio never writes, deletes or move-source-deletes in an external engine directory.
The consequences for ADR-0006's "move" and hardlink read-only-attribute steps are in ADR-0009 (accepted, UD-18).

**Engine reads of models are not modelled by the policy.** The engines run out of process and read their model
files directly; `AccessPolicy.check` would deny an engine actor any read outside a scope that engine owns, and
the only engine access meant to be checked against the policy is an output target (section 3). The
amendment in ADR-0009 (user decision I-7; accepted, UD-18) is implemented as the `ltx_handoff` and `ltx_scratch`
scopes of ADR-0012 a (accepted, UD-23). It covers engine reads of studio handoff inputs and engine scratch
reads and writes, not engine reads of models. What the engine will touch is checked lexically before launch:
`check(prompt_file, Actor.LTX, READ)` and `check(scratch\...\temp, Actor.LTX, WRITE)`.

**LTX version scopes (ADR-0012 e).** Five scopes owned by nobody make the plain-file reads that identify the LTX
version pass through `authorize(READ)`. They are an explicit read-only exception to ADR-0003's guard clause, for
these five paths only. No git process ever runs in the LTX repository. `episodes\` and `prompts\` stay closed
to every actor, and the deny rules are evaluated before any scope. **Stated limit:** listing the folder
`<ltx>\stream` itself is a directory read outside every scope (`NAME_SUFFIX` covers only the entries below it);
each listed `*.py` file is then read only through `authorize(READ)`.

**Operator inbox (ADR-0012 b).** `PathsConfig.inbox_root` holds operator inputs only (prompt files, the ComfyUI
template export). The studio reads it through `authorize(READ)`, never writes or deletes there, and no engine has
access. Planner and review reports live outside every studio scope.

## 2. Pinned namespaces *(approved)*

The output namespaces are code constants in `studio.config.namespaces`, not configuration:
ComfyUI `studio`, LTX category `studio` and name prefix `studio-`, studio outputs subfolder `studio`.
Settings keys that could change them (`output_subdir`, `studio_category`, `name_prefix`,
`studio_outputs_subdir`) no longer exist and are rejected. They restate ADR-0002/0003 and have not been
checked against what the engines actually write (U-4).

The I-7 layout is pinned the same way (ADR-0012 a; `studio.config.namespaces`):
`<cache_root>\handoff\<engine>\<job_id>\a<n>\` (`HANDOFF_SUBDIR`) and
`<cache_root>\engine-scratch\<engine>\` (`ENGINE_SCRATCH_SUBDIR`) with `runs\<job_id>\a<n>\temp\` per attempt
and `persistent\{hf,torch,xdg,cuda,triton}\` per engine; a calibration run uses `<run_id>\c1\` instead of
`<job_id>\a<n>\`. In M0.4 `<engine>` is `ltx` only. The LTX version paths (`.git\HEAD`, `.git\packed-refs`,
`.git\refs\heads`, `render.py`, `stream`, suffix `.py`) are pinned too.

## 3. Layers of enforcement

1. **Lexical pre-check** `AccessPolicy.check(path, actor, op)` (`studio.config.scopes`): default deny,
   deny rules first, then scopes; each scope says which actor may perform which operation. It is a
   necessary condition only, because strings cannot reveal links or races.
   - **Most specific scope wins** (ADR-0012 c). Only the deepest scope that contains the path decides, so the
     result never depends on the order of the scope list (tests run every case in both orders). The rule widens
     nothing: deny rules still come first, no pre-existing scope nests inside another, and inside
     `ltx_scratch` it narrows the studio from the enclosing `cache` scope.
   - **Scope fields.** `Scope.engine_reads` names engines that may READ a scope they do not own
     (`ltx_handoff`: LTX). `Scope.studio_ops` lists operations the studio may perform, besides READ, in a scope
     it does not own (`ltx_scratch`: write and delete). `Scope.refuse_multilink_read` is described under
     "Multi-link files". New match modes: `EXACT` (the base path only) and `NAME_SUFFIX` (entries directly
     below the base whose name ends in the suffix).
   - **Stated limit of `studio_ops` (R-44, tracked T-43).** `ltx_scratch` grants the studio write and delete
     over the whole scope. A lexical policy cannot tell creating a folder from writing a file, or `runs\` from
     `persistent\`, so this is a **lexical over-grant**. The intended lifecycle is narrower: create only the
     attempt folder and, once, the `persistent\` folders; delete `runs\<job>\a<n>` only after the attempt is
     terminal; empty `persistent\` only through `studio scratch clear` under the single-instance lock. It is
     enforced later by the handle-based file layer (S2b) and the engine slices (S7, S11), not by this policy.
     Move-source is not granted.
   - **Build checks** (`build_access_policy` / `validate_policy`): a scope may not allow what a deny rule
     forbids; an engine-owned scope below `cache_root` is exactly `<cache_root>\engine-scratch\<engine>`, any
     other engine-owned scope lies inside its engine tree; an engine read grant is a studio-owned scope exactly
     `<cache_root>\handoff\<engine>`; no two scopes share a base; `refuse_multilink_read` is set only on
     scopes nobody owns.
2. **Mandatory real-path validation** `authorize(policy, path, op)` (`studio.config.guard`) *(approved)*:
   the only way to obtain an `Authorization`. It performs no file operation. It requires that
   - the pre-check passes;
   - the deepest existing ancestor-or-self of the target resolves (`realpath`) to itself, so no symlink,
     junction, mapped-drive or 8.3 alias lies above it;
   - no existing component from the scope base down is a reparse point of any kind;
   - an existing target's real path is still inside the same scope;
   - *(approved, ADR-0008 P-2 and U-16, I-13)* the multi-link rule below holds;
   - the tri-state probes (`lexists`, `is_reparse_point`, `identity`, `link_count`) return an answer wherever
     the guard consults them.
   A failed requirement raises `AccessDenied`.
3. **Read-only environment checks** (`check_environment`) report links on configured roots and ancestors.

### Fail-closed probes
The guard reads the filesystem through an `FsProbe` (default `OsProbe`). An unknown answer is a denial, never a
default: unknown **existence**, **reparse state**, **hard-link count** (of an existing target) or **identity**
(of the deepest existing ancestor) raises `AccessDenied`, for every operation.

### Multi-link files
An existing target with more than one hard link has a second name that may lie outside the scope.

| Operation and scope | Result |
|---|---|
| write, delete, move-source (any scope) | refused |
| read in a studio-owned or engine-owned scope | refused |
| read in a read-only scope (`assets`, `models`, LTX weights) | allowed, recorded as `Authorization.multi_link` (ADR-0008 U-16, unchanged) |
| read in a read-only scope with `refuse_multilink_read` (`operator_inbox` and the five LTX version scopes) | **refused** (ADR-0012 d): a hard link from the inbox to a file under LTX's protected `prompts\` must not be read |
| read in `ltx_handoff` or `ltx_scratch` | refused (owned scopes) |

`authorize` allows a flagged multi-link read only when `scope.owner is None` and the scope does not set
`refuse_multilink_read`; this is the only condition ADR-0012 changed in `authorize`.

### What an `Authorization` guarantees
It can be built only with a token private to the guard module; it refuses attribute assignment and deletion,
subclassing, copying and pickling. `is_issued(x)` is true only for an object that `authorize` or
`authorize_child` produced in this process **and whose fields still equal the values recorded at issue**, so a
rewrite through `object.__setattr__` is detected. Every consumer must call `is_issued`; `revalidate` and
`authorize_child` do.

### Children of a directory
`authorize_child(policy, parent, name, op)` authorizes one direct child:
- `parent` must be an issued `Authorization` for write or delete; it is revalidated first;
- `op` must be write, delete or move-source, and `name` a single hardened path segment;
- the child goes through the whole of `authorize`, must be in the parent's scope and may not be multi-link.

It does not itself check that the parent is a directory. There is deliberately **no recursive-delete API**: a
caller walks the tree and authorizes each entry. `authorize_child` and `is_issued` are imported from
`studio.config.guard` (the `studio.config` package does not re-export them).

Engine output targets (a prefix the studio hands to ComfyUI or LTX) are validated lexically with
`policy.check(path, Actor.COMFYUI|Actor.LTX, FsOp.WRITE)` before being sent; `authorize` refuses non-studio actors.

## 4. TOCTOU-safe design (to be implemented with the first file-operation milestone) *(approved: design)*

A check followed by a path-based operation is racy: the path can become a junction in between. `authorize`
narrows the window but cannot close it. The file layer MUST:
1. never use the path string for the operation after authorization;
2. call `revalidate(policy, authorization)` immediately before use. It requires an issued `Authorization` with
   a known anchor identity, runs `authorize` again and refuses a changed scope or newly gained hard links. The
   anchor's identity is compared when the deepest existing path is still the same one;
3. open the parent directory handle **without following reparse points** (Win32 `CreateFile` with
   `FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS`) and create/open the final component relative
   to that handle;
4. after opening, obtain the handle's final path (`GetFinalPathNameByHandle`) and verify it is still inside
   the scope and equals the authorized path; abort and clean up if not;
5. write via a temporary name in the same scope and finish with an atomic replace (ADR-0006), never
   modifying a published file in place;
6. treat any unexpected condition as failure.
**STATUS (B-44, slice S2b):** steps 1 and 3-6 are implemented in `studio.config.handles` (ctypes over `kernel32` and
`ntdll`; no path-based fallback) and pinned by Windows-only tests in `tests/config/test_handles.py`, run on a
`tmp_path` volume and on `E:`. Verified on this machine: no-follow directory open with a final-path check,
`NtCreateFile` relative open and create with `RootDirectory`, `FileIdInfo`, a `FILE_SHARE_READ`-only reopen with a
distinct sharing-violation error, rename with `ReplaceIfExists = FALSE` and `RootDirectory` (a name clash is a
distinct error), `FileDispositionInfo` delete on close, and `FileBasicInfo` read-only. Deviation PD-1: the rename uses
`NtSetInformationFile(FileRenameInformation)` on the same handle, because kernel32 `FileRenameInfo` returns error 87
when `RootDirectory` is set (ruling R-56). Still open: the primitives are not yet used by any caller (S5, S7, S10), and
ADR-0008 U-11 is unchanged.
`os.path.realpath`, `lstat` and `stat` are the only APIs the guard uses, and only for inspection.

## 5. Path-segment hardening (`studio.config.paths`)

Applied to registry model-file paths, hardware-profile names, `render_script`, and every configured
absolute path. A segment is rejected if it:
- is empty, `.` or `..` (`.` alone is accepted only as a model root, and only for `format: directory`);
- contains `: < > " | ? * / \` or a control character. `:` rules out drive components and **NTFS alternate
  data streams** (`file:stream`, `file::$DATA`);
- ends with a dot or space; is a reserved device name (`CON`, `NUL.txt`, `COM1`, ...);
- looks like an 8.3 short name (`PROGRA~1`); is longer than 255 characters (relative paths: 240).

Absolute paths must be on a lettered drive; UNC, `\\?\`, `\\.\` and drive-relative paths are rejected.

## 6. Environments *(approved)*

| Env | Behaviour |
|---|---|
| `dev` | Enabled. Real paths and engines allowed. |
| `test` | Isolated. `test_sandbox_root` is required and is the explicit allowlist: `workspace_root`, every studio root, every external root (models, ComfyUI, ComfyUI output, LTX repo, **LTX python**, LTX weights) and the **ffmpeg/ffprobe executables** (absolute paths, no bare names) must all lie strictly inside it. The sandbox must not overlap the built-in real locations, the pinned `E:\AI-Data` or any path of the base configuration files (fail closed if one is unusable; see configuration.md), and must be at least two levels below a drive root. `comfyui.port` must not be 8188; `allow_remote` is false; `allows_live_engines` is false. |
| `prod` | **Disabled** pending a separate approved design. Constructing settings for it raises. |

`STUDIO_ENV` is validated (case-insensitive; empty is an error). The same value selects the overlay and the
`env` field; a TOML file cannot set `env`. Limits: the sandbox is lexical, nothing proves it is a temporary
folder (U-6); `registry_dir` and the config folder are read-only inputs and are not confined (U-5); a link
inside the sandbox is caught by `authorize`/`check_environment`, not at construction.

## 7. Registry as an input

Registry YAML is parsed with the safe loader (no object construction; duplicate keys rejected), file size
is capped, symlinked registry section folders and files are rejected (subject to the first residual risk
below), `adapter` must be under `studio.engines.` and is never imported by the registry, and model metadata
carries no absolute paths.

## 8. Residual risks
- **Fail-open link check outside the guard.** `checks.is_reparse_point` reports "not a link" when `lstat`
  fails for a reason other than absence. The registry loader, `check_model_files` and `check_environment` use
  it, so they can miss a link. Code that must fail closed uses `probe_reparse_point`, as the guard does.
- **Non-strict path resolution.** `OsProbe.realpath` calls `os.path.realpath` in non-strict mode, which on
  errors such as access denied does not raise but keeps the unresolved part of the input value. The guard's
  `realpath` comparisons may therefore miss an alias in that part.
- **Hostile code in the same process** that reaches the guard's private token or registry of issued
  authorizations is outside the threat model.
- **TOCTOU.** An `Authorization` is a pre-condition, not a lock; section 4 is not implemented (U-11).
