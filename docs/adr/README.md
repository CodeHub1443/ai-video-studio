# Architecture Decision Records

| ADR | Title | Status |
|---|---|---|
| [0001](0001-modular-monolith-out-of-process-engines.md) | Modular monolith with out-of-process engines | Accepted |
| [0002](0002-externally-managed-comfyui.md) | Externally managed ComfyUI | Accepted |
| [0003](0003-ltx-via-unchanged-cli.md) | LTX integration through its unchanged CLI | Accepted |
| [0004](0004-global-sqlite-per-project-stores.md) | Global SQLite database and per-project stores | Accepted |
| [0005](0005-separate-torch-free-environment.md) | Separate torch-free Python environment | Accepted |
| [0006](0006-asset-ingestion-conditional-hardlinks.md) | Asset ingestion with conditional hardlinks | Accepted |
| [0007](0007-gpu-admission-device-level.md) | GPU admission measured at device level | Accepted (corrects Rev. 2 s6.3) |
| [0008](0008-configuration-and-registry-design.md) | Configuration and registry design | Accepted (2026-11-20: D-1..D-8, A-1..A-6; 2026-12-02: P-1..P-14, UD-17); open items remain open |
| [0009](0009-proposed-amendments-to-accepted-adrs.md) | Proposed amendments to ADR-0003, 0004, 0006 and 0007 | Accepted (2026-12-02, UD-18); supersedes parts of 0003, 0004, 0006 and 0007 |
| [0010](0010-domain-model-and-state-definitions.md) | Domain model and state definitions | Accepted (2026-12-02, UD-19) |
| [0011](0011-slots-fingerprints-recovery.md) | Slots, fingerprints, approval invalidation and recovery policy | Accepted (2026-12-02, UD-20) |
| [0012](0012-m04-engine-integration-scopes-and-amendments.md) | M0.4 engine integration: scopes, guard rules and amendments to ADR-0002, 0003 and 0008 | Accepted (2026-12-05, UD-23); supersedes parts of ADR-0002, 0003 and 0008 |

Format: Context, Decision, Consequences. Accepted ADRs are immutable: changes to them are made only by a
superseding ADR (such as 0009, which supersedes parts of 0003, 0004, 0006 and 0007) or a proposed amendment
that is explicitly marked as awaiting approval until accepted. Thresholds mentioned anywhere are provisional
until calibrated.
