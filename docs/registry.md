# Registry

Code: `src/studio/registry/`. Data: `config/registry/{engines,models,bindings}/*.{yaml,yml}`.

The registry **declares** what exists and what it can do. It does not start, probe or call anything.
Live probes (ComfyUI `/object_info`, ffmpeg encoders, LTX CLI options) belong to the doctor, later: a
capability is the declaration intersected with a live probe (docs/architecture.md section 3 lists the
engine contract; the probe step itself is not designed yet).

## Three kinds of entry (one YAML document per file, `schema_version: 1`)
| Kind | Describes | Key fields |
|---|---|---|
| **Engine** | A backend | `id`, `kind` (service / process / tool), `adapter` (dotted name under `studio.engines.`, never imported), `operations`, `probes`, `recovery` |
| **Model** | Metadata about model files | `id`, `kind`, `family`, `format`, `quantization`, `license`, `files[] {root, path, role, size_bytes?, sha256?}` |
| **Binding** | One capability: engine + models (+ template) for exactly one operation | `id`, `engine`, `operation`, `models`, `inputs`, `outputs`, `constraints`, `features`, `determinism`, `execution_only`, `managed_environment`, `recovery`, `resources`, `template` |

`schema_version` has a single source (`studio.versions`) shared with hardware profiles. File name = id
(`:` written as `_`); a mismatch is a warning. `.yaml` and `.yml` are both read; other files are reported
as ignored. Ids are lowercase, segments joined by `.` or `:`. Loaded specs are immutable (tuples, read-only
mappings).

## Model metadata is separate from model files
A model names files only as `{root, path}`: `root` is a logical key (`models` or `ltx_models`) and `path` is
relative with forward slashes. `.` alone means the whole root and is accepted only for `format: directory`.
Segments are hardened (no `..`, no `:`/drives/NTFS streams, no reserved names, no 8.3 aliases; see
security-model.md section 5).
`resolve_model_file(ref, paths)` is a pure lexical join; `check_model_files(registry, paths)` is an
optional read-only existence/size check that warns about links. Loading a registry never touches model files.

## Recovery limits
An engine may carry a `recovery` block (the default for its bindings) and a binding may carry its own:

| key | value | `null` or absent |
|---|---|---|
| `max_infrastructure_retries` | integer >= 0 | no automatic retry (except the R-3 re-dispatch, see architecture.md 5.1) |
| `max_resumes` | integer >= 0 | no automatic resume |
| `max_resume_depth` | integer >= 1 | no resume-of-resume (depth 1) |

The meaning of the limits (unset, `0`, `n`) is stated in [architecture.md](architecture.md) section 5.1.

- Values are strict integers. There is no default number (UD-4, UD-7).
- A binding block **replaces** the engine block as a whole; fields are never merged. This includes an empty
  `recovery: {}`, which switches off whatever the engine block allowed.
- With neither block there is **no automatic recovery** (except the R-3 re-dispatch, see architecture.md 5.1).
- `Registry.resolve_recovery(binding_id)` returns the limits and their source (`binding:<id>`, `engine:<id>`
  or `none`). Building the domain's policy snapshot from it is left to a later milestone.
- **No shipped engine or binding has a `recovery` block.**

## Execution-only parameters and managed environment
- `execution_only` lists parameter keys that are not part of a task's creative identity.
- `managed_environment` lists environment variables that the executor sets itself: never task parameters,
  never hashed. No executor exists yet, so this is a declaration only. Names must be valid variable names,
  unique, and absent from `execution_only` (both compared case-insensitively). The shipped LTX bindings declare
  `[TEMP, TMP, HF_HOME]`, with `execution_only: [SYNC_S1]`.
- **Reserved creative fields.** `operation`, `binding_id`, `capability`, `prompt`, `negative_prompt`, `width`,
  `height`, `fps`, `duration_s`, `duration_ms`, `seed` and `references` define what is being made. A binding may
  list only `width`, `height` and `duration_s` of these in `execution_only` (I-1(b): resolution and length may
  be adapted to resources). **`fps` is never adaptable.**

## Resource requirements
`resources` carries `gpu` (`none | exclusive | media`) and four `Quantity` values: `vram_gb`, `ram_gb`,
`commit_gb`, `est_minutes`. A quantity is `{value, basis, source}`:

| basis | meaning |
|---|---|
| `unknown` | no value (`value: null`); the default |
| `observed` | one reported observation; needs a `source`; not calibrated |
| `file_size` | derived from model file sizes; needs a `source` |
| `measured` | recorded by an authorized calibration run (M3.x); needs a `source` |

There is no "placeholder" or "guess" basis: a number nobody measured is `null`. **The M0.1 guesses (VRAM
5.0/5.5 GB, RAM 8/16/2 GB, commit 8/24/2 GB, ComfyUI 1 min) were removed**; the only value left is the LTX
`est_minutes` observation (5.8 min, one run, stage 1 only, 256x384; provenance in the file).
`estimate_includes_context` feeds `new_context_term` (ADR-0007) and may be set only once `vram_gb` is
known; unset is treated as "context not included" (conservative).

### Static compatibility with the hardware profile
`studio.registry.compat` checks a registry against the hardware profile named by `StudioSettings`
(*approved*; callers pass settings, never a profile object). `check_static_compatibility(registry, binding_id,
settings)` answers for one binding (an unknown id raises `KeyError`), `evaluate_registry` for all, each as a
`BindingVerdict` with `statically_compatible` and the blocking `codes`. "Statically compatible" means only
"could ever fit, from declared numbers"; it is **not** runtime admission.
- **unknown never passes.** A binding is statically compatible only if every hard-gate requirement it declares is known:
  VRAM (GPU classes), RAM and commit (all bindings, CPU and GPU). Any unknown blocks it
  (`vram_unknown`, `ram_unknown`, `commit_unknown`); every shipped binding is currently blocked;
- a known requirement is compared with the profile: `vram + new_context_term + vram_margin <=
  gpu_vram_total_gb` (term 0 for the resident ComfyUI service or when the estimate includes the context, else
  `default_cuda_context_mb`); `ram + ram_reserve_gb <= system_ram_gb`; `commit + commit_reserve_gb <=
  commit_limit_gb`. If the profile leaves `system_ram_gb`/`commit_limit_gb` unset, the binding is blocked
  (`profile_ram_unknown`, `profile_commit_unknown`);
- `est_minutes` is not a hard gate; thresholds still provisional are reported (`thresholds_provisional`).
This is not the runtime decision, which uses live NVML/RAM readings (ADR-0007). Nominal total VRAM,
`gpu_slots` and `allow_media_during_inference` are not modelled (U-7).

## Validation
On load: YAML parse (safe loader, duplicate keys rejected, size limit, symlinked registry section folders and their
YAML files rejected, see [security-model.md](security-model.md) section 7), schema (unknown fields
rejected), duplicate ids. Then cross-checks:
- an empty registry is an error (no engines, or no bindings);
- binding -> engine exists and declares the operation; binding -> models exist;
- tool engines use gpu `none` or `media`; `media` only for tools; a GPU binding may leave `vram_gb` unknown but never declares 0; gpu `none` declares no non-zero `vram_gb`;
- required inputs per operation (I2I `init_image`, INPAINT `init_image`+`mask`, I2V `start_frame`, V2V/UPSCALE/INTERP/TRANSCODE `clip`, ASR `audio`, RENDER_TIMELINE `timeline`);
- **input/output media compatibility**: each input and output media type must be allowed for the operation
  (for example `t2i` cannot output video, `asr` outputs text, `render_timeline` outputs video); the table is a
  provisional policy in `loader.py` (ADR-0008 P-5, accepted as provisional, UD-17); features must match slots (`mask`, `reference_images`, `native_audio`);
- unique input roles, output roles, `execution_only` keys and `managed_environment` names (`duplicate_key` for
  the last two); constraint ranges;
- a name in both `execution_only` and `managed_environment` is an error (`managed_environment_conflict`);
- a reserved creative field in `execution_only` other than `width`, `height` or `duration_s` is an error
  (`execution_only_reserved`).

Warnings: unknown VRAM/RAM/commit, unresolved templates, models unused by any binding, engines without bindings,
other files (`ignored_file`), directories and YAML-named non-files (`ignored_entry`; folders are not searched
recursively), and `determinism_execution_only`: `determinism: bitwise` together with a non-empty
`execution_only`, because those parameters may change the output bits.

All errors are collected into one `RegistryError`; without errors the warnings are in `Registry.warnings`.

## Templates
A binding's `template` has one of two forms.

- **Unresolved:** `{status: unresolved, hint: ...}`. No path or hash is accepted, so the registry holds no path
  that looks real but points at nothing.
- **Resolved** (minimal form, ADR-0012 g): `path` (repository-relative, under `workflows/`, ending `.api.json`),
  `sha256`, `patch` and `output`. `patch` maps exactly the roles `prompt`, `seed` and `save_prefix` to
  `{node, input}`; these are the only inputs the studio may change. `output` is the template's fixed pixel size,
  and the binding's min/max width and height must equal it (`Constraints.size_violations` checks a task).

`load_registry` checks the declaration only. `studio.registry.templates.check_templates(registry, repo_root)`
reads each resolved template and checks its digest, its API format and every patch target. The digest is the
task fingerprint's `template_sha256`. Parameterised templates and template management stay in M2.1.

## Minimal example (binding)
```yaml
schema_version: 1
id: ltx_streaming.ltx25.i2v
display_name: LTX-2.5 image-to-video with native audio
engine: ltx_streaming
operation: i2v
models: [ltx25_22b]
inputs:  [{role: start_frame, media_type: image, required: true}]
outputs: [{role: video, media_type: video}]
constraints: {dim_multiple: 32, frame_rule: "8k+1"}
execution_only: [SYNC_S1]
managed_environment: [TEMP, TMP, HF_HOME]
resources:
  gpu: exclusive
  vram_gb: {value: null, basis: unknown}   # unknown until measured: not statically compatible
```
Usage: `reg = load_registry(settings.effective_registry_dir)`; `reg.bindings_for(Operation.I2V)`;
`check_hardware_compatibility(reg, settings)`.

## Shipped entries
Engines `comfyui`, `ltx_streaming`, `ffmpeg`; models `z_image_turbo_q5`, `qwen3_4b_q8`, `ae_vae`,
`ltx25_22b`; bindings `comfyui.z_image_turbo.t2i`, `ltx_streaming.ltx25.{t2v,i2v}`, `ffmpeg.cpu.transcode`.
Facts marked `UNVERIFIED` in the YAML comments (ComfyUI `dim_multiple`, whether `SYNC_S1` changes output,
ffmpeg determinism) are assumptions, not findings.
