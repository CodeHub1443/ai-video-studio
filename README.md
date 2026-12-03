# AI Video Studio

Local-first production studio for commercial video, controlled from Python. It coordinates
ComfyUI (images), the independent LTX-2.5 streaming runtime (video + audio), and FFmpeg
(post-production) on a single-user Windows machine with a 6 GB GPU.

## Status
- **M0.3a part 1** (canonical form v2, fingerprints, identity fields, recovery rules, crash-loop breaker) and the
  **configuration and registry work** (guard hardening, test-settings isolation, registry recovery fields,
  breaker configuration) are merged into `main`.
- **M0.3a part 2** (slots, approvals, invalidation) is merged into `main`, and `docs/domain-model.md` is current.
- **M0.3a domain hardening** (R-18 producing takes, R-19, enum type checks on every domain dataclass) is merged into
  `main`. The remaining M0.3a work is the close-out (R-21, pinning tests, documentation).
- Tests are under `tests/` and run in the shared development environment (below).
- The Git baseline exists, with a private remote.
- No engine integration, persistence or scheduler exists yet, and M0.4 has not started. Resource requirements
  are unknown, so no shipped binding is statically compatible. `prod` is disabled.
- ADR-0001..0011 are accepted (ADR-0008..0011 on 2026-12-02, UD-17..UD-20); ADR-0009 supersedes parts of
  ADR-0003, 0004, 0006 and 0007. Open items stay open. See `docs/adr/README.md` and `docs/architecture.md`.

## Layout (current)
```
pyproject.toml          project and dependency declarations (Python 3.12, no torch)
requirements/           dev.lock.txt: exact versions of the shared development environment
src/studio/versions.py  single schema version
src/studio/config/      settings, paths, pinned namespaces, access policy, real-path guard, hardware profile, checks
src/studio/registry/    engine/model/binding schema, loader, static compatibility checks
src/studio/domain/      stdlib-only entities, state tables, recovery rules, breaker, canonical form, fingerprints,
                        slots, approvals, invalidation, validation
config/                 studio.toml, studio.test.toml, hardware/, registry/{engines,models,bindings}/
tests/                  config, registry and domain tests
docs/                   architecture.md, configuration.md, registry.md, security-model.md, domain-model.md, adr/, design/
```
Not yet present (later milestones): `workflows/` and the packages
`src/studio/{core,persistence,engines,resources,scheduler,workflows,assets,qc,audio,post,review,plan,cli}`.
The wheel does not ship `config/`; an installed package must set `STUDIO_CONFIG_DIR`.

## Development environment
One shared, torch-free environment for every worktree: `E:\AI_VIDEO_STUDIO\envs\studio-dev` (Python 3.12). The
project is not installed into it; tools run with `PYTHONPATH=src`. The commands, and when they may be run, are
in `CLAUDE.md`.

## Authorization model
Work follows an operator's brief, one bounded task per session, in a stated work mode (read-only, design-only,
implementation or review). Authorization levels are **not granted by default**; each brief grants them per task:

| Level | Covers |
|---|---|
| A1 | author source and docs |
| A2 | environment: venv creation, package installation, tooling changes |
| A3 | offline checks: lint, type check, tests with fakes, read-only doctor checks |
| A4 | database and data writes |
| A5 | engine control without inference |
| A6 | GPU inference |
| A7 | benchmarking |
| A8 | version control and destructive operations |

`CLAUDE.md` holds the full rules.

## Hard rules
- ComfyUI is externally managed; the studio never starts, stops or reconfigures it.
- The LTX repository (`E:\Dev\ltx25-igpu-streaming`) is used only through its unchanged CLI and is never
  modified by the studio. ComfyUI and LTX write only to their pinned namespaces; the studio only reads them
  and never writes, deletes or moves from external engine directories (`docs/security-model.md`).
- `assets\` holds read-only originals; the studio writes only to its own roots and `outputs\studio`.
- Any future write must pass real-path and reparse-point validation (`studio.config.guard.authorize`).
- Only one heavy GPU workload runs at a time.
