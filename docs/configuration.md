# Configuration

Code: `src/studio/config/`. Data: `config/studio.toml`, `config/studio.<env>.toml`,
`config/hardware/<profile>.toml`. Security rationale: `docs/security-model.md`. Approval status of each
design point: `docs/adr/0008-configuration-and-registry-design.md` (accepted: D-1..D-8 and A-1..A-6 on
2026-11-20, P-1..P-14 on 2026-12-02 (UD-17); the open items stay open).

## Principles
- **Constructing settings does not touch studio data.** It validates values lexically. It never stats a
  studio path, creates a directory, opens a socket or imports an engine. (It does read the small config
  TOML files; for `env=test` that includes the base files used to protect the real roots, below.)
- **Checking the environment is separate** (`check_environment`): read-only stats, returns issues.
- **Three classes of location.** Studio-writable roots; `assets_root` as read-only originals; external
  roots (ComfyUI, LTX, models) that the studio only reads. ComfyUI and LTX write only to namespaces that are
  **pinned in code** (`studio.config.namespaces`), not configurable.

## Where the config folder is found
1. `STUDIO_CONFIG_DIR` (absolute path), else
2. `<software>/config` **only in a source checkout** (next to `pyproject.toml`, containing `studio.toml`), else
3. none: settings use built-in defaults and `config_dir()` raises `ConfigDirNotFound`. An installed package
   must set `STUDIO_CONFIG_DIR` (the wheel does not ship `config/`).

## Environments
Selection: `env=` argument, then `STUDIO_ENV`, then `dev`. Case-insensitive; anything else, including empty,
is an error. The value selects the overlay file **and** the `env` field. `env` cannot be set in a TOML file.

| | dev | test | prod |
|---|---|---|---|
| Status | enabled | isolated | **disabled** (raises; awaits a separate approved design) |
| Real paths/engines | allowed | refused | - |
| Overlay | `studio.dev.toml` if present | `studio.test.toml` (ComfyUI port 18188) | - |
| Rules | none | `test_sandbox_root` required; all paths, LTX python and ffmpeg/ffprobe inside it; port != 8188; no remote; `allows_live_engines` false | - |

A test must give the sandbox and put everything inside it:
```python
sb = tmp_path  # the explicit sandbox allowlist
StudioSettings(
    env="test",
    test_sandbox_root=sb,
    paths={"workspace_root": sb / "ws", "ltx_repo": sb / "ltx", "ltx_models": sb / "ltx_models",
           "ltx_python": sb / "ltx" / ".venv" / "Scripts" / "python.exe"},
    ffmpeg={"ffmpeg": str(sb / "bin" / "ffmpeg.exe"), "ffprobe": str(sb / "bin" / "ffprobe.exe")},
)
```
`STUDIO_CONFIG_DIR` should name a config folder (the repository's or a temporary copy). `test_sandbox_root`
is rejected outside `env=test`. 8.3 short names in the sandbox path are rejected: use long names.

### What the test sandbox may not overlap
The sandbox must be at least two levels below its drive root and may not overlap any of:
- the built-in real locations (workspace, LTX repository, LTX weights) and the pinned `E:\AI-Data`;
- every `[paths]` location, defaults included, of the **source checkout's** `config/studio.toml`, which is
  found without reading `STUDIO_CONFIG_DIR`;
- the same for the `studio.toml` in `STUDIO_CONFIG_DIR`, when that is a different file.

So pointing `STUDIO_CONFIG_DIR` elsewhere can add protected roots but never removes the checkout's. Overlays,
`STUDIO_*` path variables and constructor arguments cannot shrink the set. A base file that does not exist
adds nothing. A base file that exists but cannot be read, parsed or validated fails closed: test settings are
refused. An installed package has no checkout file.

## Sources and precedence (highest first)
Init kwargs; `STUDIO_*` variables (nested `__`, e.g. `STUDIO_PATHS__WORKSPACE_ROOT`); `studio.<env>.toml`;
`studio.toml`; built-in defaults. Unknown keys are rejected. `get_settings()` caches; call
`get_settings.cache_clear()` after changing the environment. `[recovery.breaker]` is the exception to this
order (see its own section below).

## Structure
| Section | Content |
|---|---|
| top level | `log_level` (`DEBUG INFO WARNING ERROR CRITICAL`, case-insensitive), `hardware_profile` (validated name), `registry_dir` (absolute), `test_sandbox_root` (test only) |
| `[paths]` | `workspace_root`; `projects_root assets_root outputs_root cache_root logs_root data_root inbox_root`; `models_root comfyui_root comfyui_output_dir ltx_repo ltx_python ltx_models` |
| `[comfyui]` | `host` (loopback unless `allow_remote`), `port`, `client_id_prefix`, `request_timeout_s` |
| `[ltx]` | `render_script` (the version read scope is pinned to `render.py`; a different value makes the LTX version read fail closed, see below) |
| `[ffmpeg]` | executable names or absolute paths |
| `[recovery.breaker]` | `k`, `window_s`, `provisional` (next section) |
| `[persistence]`, `[calibration]`, `[ingest]` | M0.4 settings, see "M0.4 settings" below |

Removed (now pinned): `studio_outputs_subdir`, `comfyui.output_subdir`, `ltx.studio_category`, `ltx.name_prefix`.
Defaults: roots derive from `workspace_root` (`E:\AI_VIDEO_STUDIO`); `ltx_repo` `E:\Dev\ltx25-igpu-streaming`
with `.venv\Scripts\python.exe`; `ltx_models` `E:\AI-Data\LTX25`.

## `[recovery.breaker]`: crash-loop breaker thresholds
`k` counted interrupts within `window_s` seconds trip the breaker (UD-7; the rules are summarised in
architecture.md section 5).

| key | type | code default | `config/studio.toml` |
|---|---|---|---|
| `k` | integer >= 1 | none | `3` |
| `window_s` | integer > 0 (seconds) | none | `1800` |
| `provisional` | boolean | `true` | `true` |

- **3 and 1800 are provisional, not calibrated** (I-8).
- **No code defaults for `k` and `window_s`.** An unset value is `None`. The domain's `breaker_verdict` then
  fails closed: an unset `k` behaves as 1, and an unset `window_s` means an unbounded window (every counted
  interrupt since the last reset). Nothing on `main` passes these settings to the breaker yet.
- **Strict integers.** Floats, strings and booleans are rejected for `k` and `window_s`.
- **Settable only in the base `studio.toml`** (R-8), the file in the config folder. Constructor arguments are
  also accepted.
- **Anything else is a settings error**, in every environment; construction raises:
  - an environment variable named `STUDIO_RECOVERY`, or one whose name starts with `STUDIO_RECOVERY__`
    (compared case-insensitively). The error names the variables, never their values;
  - a `recovery` table in the overlay `studio.<env>.toml`.

## `paths.inbox_root`: the operator inbox
Default `<workspace_root>\inbox` (`E:\AI_VIDEO_STUDIO\inbox`). It is a **read-only** location for operator inputs
(prompt files, the ComfyUI template export). The studio reads it through `authorize(READ)`; it never writes,
moves or deletes there (deny rule `inbox`), and a multi-link file in it is refused (ADR-0012 b, d). It must not
overlap a studio root, `software\`, `ltx_python`, ComfyUI, the LTX repository or a model folder, and must not
contain `workspace_root`. It may lie inside `workspace_root` (the default does). In `env=test` it must lie
inside the sandbox like every other path, which the derived default does.

**`ltx.render_script`.** The LTX version read scope for `render.py` is pinned in code, so configuration cannot
widen it. If `ltx.render_script` is set to another name, the version read of that file is outside every scope,
so the LTX version is unknown and the design's fail-closed rule applies (`take create` refuses, a launch fails,
a calibration does not start).

## M0.4 settings
All values are **provisional and not calibrated**. Unknown keys are rejected, every section is frozen.

| key | type | default | bounds | layering |
|---|---|---|---|---|
| `persistence.clock_step_tolerance_s` | number | `2.0` | 0 to 10 | **base `studio.toml` and constructor kwargs only (R-41)** |
| `calibration.authorization_ttl_s` | strict integer (seconds) | `900` | 60 to 3600 | **base `studio.toml` and constructor kwargs only (R-41)** |
| `calibration.sample_interval_s` | number (seconds) | `0.25` | 0.05 to 2.0 | normal |
| `ingest.stability_interval_s` | number (seconds) | `2.0` | 0.1 to 60 | normal |
| `ingest.stability_retry_limit` | integer | `5` | 1 to 20 | normal |

- **Numbers (R-47).** A float setting accepts a TOML integer or float. It rejects a boolean, `nan`, `inf`,
  and any string; the exception is a plain decimal string (`"0.5"`), accepted only because an environment
  variable can carry nothing else, for the settings that follow normal layering. `clock_step_tolerance_s` accepts
  no string at all. The integer settings reject booleans and fractions; `authorization_ttl_s` is strict (no
  strings). `stability_retry_limit` accepts an integer, or a string of digits only (after trimming spaces, so an
  environment variable can carry it); it refuses booleans, any float (a TOML `5.0` too) and strings such as
  `"+5"` or `"5.0"`.
- **R-41, base file only.** Like `[recovery.breaker]` under R-8: `STUDIO_PERSISTENCE`,
  `STUDIO_PERSISTENCE__CLOCK_STEP_TOLERANCE_S`, `STUDIO_CALIBRATION` (its whole-table form could carry the TTL)
  and `STUDIO_CALIBRATION__AUTHORIZATION_TTL_S` are settings errors (names reported, never values), and so is
  either key in an overlay `studio.<env>.toml`. A `[persistence]` table in the overlay is refused outright (its
  only key is base-only). The files are merged shallowly, so an overlay `[calibration]` table (for
  `sample_interval_s`) would replace the base table; the loader therefore puts the base file's
  `authorization_ttl_s` back after the merge (if the base file sets one; otherwise the code default stays).
  No other key is deep-merged. The other keys of `[calibration]`, and every `ingest` key, follow the normal
  precedence below.
- Meaning: the clock tolerance is the backwards wall-clock step the event log absorbs (design 2.4); the TTL is how
  long a human calibration authorization stays valid (5.3); the sample interval is the NVML period during
  calibration (5.4); the stability interval and retry limit drive the ingestion stability check (section 8).

## Validation (construction time)
- every configured path is absolute on a lettered drive and passes segment hardening;
- studio roots are strictly inside `workspace_root`, not in `software\`, not nested in each other, and do not
  overlap external roots; external roots do not overlap each other; `comfyui_output_dir` is inside `comfyui_root`;
- `ltx_python` is `python.exe` and not inside a studio root; outside `ltx_repo` is only a `check_environment` warning;
- ComfyUI host is loopback unless `allow_remote`;
- environment rules (table above).

## Access policy and authorization
`settings.access_policy` is the actor/operation policy; `studio.config.guard.authorize` is the mandatory
real-path gate. See security-model.md sections 1-4. No file operation is implemented. The policy also holds the
I-7 scopes (`ltx_handoff`, `ltx_scratch`), the read-only `operator_inbox`, and five LTX version read scopes
(ADR-0012 a-e); the deepest scope decides.

## Environment checks (read-only)
Missing config folder, external directories/files and hardware profile are errors. Absent studio roots are
`info` ("created later"), except `assets_root`, which is "read-only originals; never created by the studio".
`ltx_python` outside `ltx_repo` and any root on a symlink/junction are warnings.

## Hardware profile
`config/hardware/rtx3050-6gb.toml`: ADR-0007 thresholds, **provisional** (not calibrated); `provisional = false`
needs a `calibration_ref`. `system_ram_gb` and `commit_limit_gb` are unset (unknown), so under the
unknown-never-passes rule no binding is statically compatible with this profile yet. The profile used by the
check is always the one named by `StudioSettings.hardware_profile`.

## Open items
See `docs/adr/0008-configuration-and-registry-design.md` (U-1 ...).
