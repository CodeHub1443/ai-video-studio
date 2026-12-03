# ADR-0008: Configuration and registry design

**Status: Accepted (2026-11-20: D-1..D-8, A-1..A-6; 2026-12-02: P-1..P-14, UD-17). Open items in section C remain open.**
Group A (D-1..D-8 by UD-9, A-1..A-6 by I-10) and group B (P-1..P-14 with their recommendations, by UD-17) are
accepted; group C (open items) is not decided. Accepted ADRs (0001-0007) are not modified by this ADR; the
changes to them are in [ADR-0009](0009-proposed-amendments-to-accepted-adrs.md), accepted (2026-12-02, UD-18),
which supersedes the parts it lists. Unit tests now run in the
shared development environment; no engine, GPU or inference has been run.

## Context
M0.2 needs typed settings and a model/capability registry consistent with ADR-0001..0007 under A1 (no
execution, no I/O at construction time that touches external systems). Two review rounds of the M0.2 draft
led to the points below. UD-9 accepted decisions D-1..D-8; I-10 (UD-12) confirmed A-1..A-6 as accepted user
directions.

## A. Accepted
Source: the M0.2 revision brief, the six checks of the verification brief, and the eight decisions of the
final-revision brief. The implementer did not receive the original review text; each item is quoted from
those briefs.

From the M0.2 revision brief (required changes; accepted user directions, I-10):
- A-1 `assets\` is read-only originals; studio output writes are confined to a dedicated subfolder.
- A-2 Explicit external write-scope declarations and guards; only the ComfyUI output and LTX video namespaces.
- A-3 Resource values may be `null` with explicit provenance; no fabricated estimates; registry-to-hardware
  validation; provisional thresholds kept and not presented as calibrated.
- A-4 Adapter ids restricted to `studio.engines.*`; hardened path segments (drives, NTFS streams); symlink
  and junction risk in the security model; input/output compatibility validation; reject empty registries;
  support `.yml`; template resolution deferred to M2.1 with unresolved references marked.
- A-5 Validated `STUDIO_ENV`; distinct dev/test/prod behaviour; constructor/overlay mismatch fixed.
- A-6 Consistent schema versions; no mutable nested values in frozen models; `log_level` and `ltx_python`
  validation corrected; package-installed config-path assumption fixed; stale references and README fixed.

From the final-revision brief (eight decisions; accepted, UD-9):
- D-1 Admission is blocked whenever any hard-gate requirement is unknown: VRAM, RAM and commit headroom,
  for CPU and GPU workloads according to their declared requirements.
- D-2 All approved output namespaces are pinned; configurable values that could broaden them are removed.
- D-3 Actor/operation separation: ComfyUI and LTX own writes to their namespaces; the studio may read/import
  there but never writes, deletes or move-source-deletes in external engine directories; studio writes stay
  in approved studio roots.
- D-4 Real-path and reparse-point validation is mandatory before any future write; symlink/junction escapes
  are rejected; a TOCTOU-safe design is documented; no file operation is implemented.
- D-5 `dev` enabled; `test` isolated (temporary roots, no live engines, no production data); `prod` disabled
  pending a separate approved design.
- D-6 Test isolation uses explicit allowlisted sandbox paths and rejects real model, ComfyUI, LTX, Python and
  FFmpeg locations.
- D-7 Hardware compatibility is bound to the profile selected through `StudioSettings`; no arbitrary profile
  injection at the admission boundary.
- D-8 Accepted ADRs are immutable; changes go through a superseding ADR or a clearly marked proposed amendment.

## B. Implementer proposals (accepted 2026-12-02 with their recommendations, UD-17)
Each carries the recommendation of the M0.3a design (docs/design/m0.3a-domain-amendments.md, section F.1).
These P-n belong to the ADR-0008 series, not to ADR-0010.
- P-1 Segment hardening details beyond drives/streams: reserved device names, 8.3 short-name rejection,
  trailing dot/space, length limits. Recommendation: accept.
- P-2 `authorize` refuses mutating operations on existing files with more than one hard link.
  Recommendation: accept, with fail-closed link counting (an unknown link count denies) and the READ rule of
  U-16.
- P-3 An empty `STUDIO_ENV` is an error rather than "unset". Recommendation: accept.
- P-4 Config-folder resolution: `STUDIO_CONFIG_DIR`, else a source checkout detected by `pyproject.toml` +
  `studio.toml`, else none. Recommendation: accept.
- P-5 The per-operation allowed input/output media table in `loader.py`. Recommendation: accept as
  provisional (widen only with a reason).
- P-6 `ltx_python` must be named `python.exe` and not lie in a studio root, but may be outside `ltx_repo`.
  Recommendation: accept.
- P-7 Test sandbox must be at least two levels below the drive root; `registry_dir` is not confined by it;
  `test_sandbox_root` is rejected outside test. Recommendation: accept, extended by the protected-real-roots
  rule (U-17).
- P-8 `Quantity` bases (`unknown`, `observed`, `file_size`, `measured`) and the rule that a value needs a
  source. Recommendation: accept.
- P-9 Registry loader: 1 MB file cap, symlinked registry section folders and their YAML files rejected (see
  [registry.md](../registry.md) and [security-model.md](../security-model.md) section 7), other files reported as
  ignored.
  Recommendation: accept, plus reporting ignored directories and YAML-named non-files.
- P-10 Read access to the protected LTX folders is denied for every actor until D11 is decided.
  Recommendation: accept until D11.
- P-11 A hardware profile may be `provisional = false` only with a `calibration_ref`. Recommendation: accept.
- P-12 `log_level` accepts any case, plus `CRITICAL`, `WARN` and `FATAL` aliases. Recommendation: accept.
- P-13 `.` as a model path only for `format: directory`. Recommendation: accept.
- P-14 The `Authorization` object and `revalidate` as the shape of the mandatory gate (D-4 fixes the
  requirement, not this API). Recommendation: accept, with hardening against forged or copied
  authorizations, fail-closed handling of unknown file identity, and per-child authorization instead of
  recursive delete (design E.2, G-5).

## C. Open items (not decided; nothing here is presented as fact)
- U-1 `prod` behaviour: needs its own design and approval (disabled until then).
- U-2 D6 is decided for M0.x by I-4 (copy-always); hardlinks after M0.x remain open. ADR-0006's "move" and
  hardlink read-only-attribute steps conflict with D-3; the ADR-0006 amendment is in
  [ADR-0009](0009-proposed-amendments-to-accepted-adrs.md), accepted (UD-18).
- U-3 Source gap: the original review text and the original "six decisions" list were not available to the
  implementer; group A was reconstructed from the briefs.
- U-4 The pinned ComfyUI/LTX namespaces restate ADR-0002/0003 and are unverified against what the engines
  actually write.
- U-5 `registry_dir` and the config folder are read-only inputs not confined by the test sandbox.
- U-6 Nothing proves `test_sandbox_root` is a temporary directory; 8.3 short names in a temp path would be
  rejected.
- U-7 Static compatibility does not model nominal-vs-usable VRAM, `gpu_slots` or
  `allow_media_during_inference`. `system_ram_gb` and `commit_limit_gb` are unset in the shipped profile, so
  no binding is admissible yet.
- U-8 D11 (import of protected perfume files) and D7-D9 (delivery, audio, licenses; all model licenses are
  `unknown`).
- U-9 The environment-selection code relies on pydantic-settings internals (`init_kwargs`, TOML source
  merge behaviour) that could not be verified without running anything.
- U-10 LTX `est_minutes = 5.8` is an owner-reported observation; engine facts in the YAML marked
  `UNVERIFIED` are assumptions.
- U-11 The TOCTOU protocol (security-model.md section 4) is a design, unimplemented and unverified.
- U-12 ADR-0003's "anything tracked by Git" deny cannot be represented without Git access; directories above
  a scope root (workspace bootstrap) are outside every scope.
- U-13 (updated) Unit tests now run in the shared development environment (`CLAUDE.md`). No engine, GPU or inference has
  been run.
- U-14 (new) Calibration admission: under D-1 (unknown never passes) no binding can ever run to be measured,
  so a calibration path is needed. The user chose the direction of an explicit calibration job class (I-6);
  its amendment of D-1 in [ADR-0009](0009-proposed-amendments-to-accepted-adrs.md) (ADR-0007 item 3) is
  accepted (UD-18) but not yet implemented: no calibration job class exists.
- U-15 (new) Engine read access: LTX must read studio-provided prompt and start-image files (ADR-0003) and
  use TEMP/HF redirect locations, but the policy denies engine reads outside the engine's own namespace. The
  user chose the direction of a handoff READ scope and an engine scratch scope under the studio cache root,
  with HF offline (I-7); its amendment of D-2/D-3 in ADR-0009 (ADR-0003 item 4) is accepted (UD-18) but not
  yet implemented: no handoff or scratch scope exists in `studio.config.scopes`.
- U-16 (new) READ of multi-link files. Direction (I-13): refuse in studio-owned and engine scopes, flag in
  read-only scopes. The direction is part of P-2's accepted recommendation (UD-17).
- U-17 (new) Test isolation must protect the configured real roots, not only the built-in defaults.
  The rule is part of P-7's accepted recommendation (UD-17).

## Consequences
- Settings, access policy and registry are testable without devices once execution is authorized.
- Every shipped binding is currently not admissible, by design, until requirements are measured and the
  profile states RAM and commit limits.
- Test configurations must name a sandbox and place every path and tool inside it.
- Group B binds since its acceptance (UD-17); the open items bind nobody until they are decided.
