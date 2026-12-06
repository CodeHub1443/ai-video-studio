"""Access policy: which ACTOR may perform which OPERATION where. Pure and LEXICAL (no stat, no resolve).

Ownership rules (approved decision 3):

* The studio writes, deletes and moves-from only inside studio-owned scopes.
* ComfyUI and LTX own writes to their own pinned output namespaces. The studio may READ (import) from
  them but must never write, delete or move-source-delete there.
* ``assets`` (originals), the shared models folder and the LTX weights are read-only to the studio.
* Protected LTX folders are closed to every actor for every operation.
* Everything not listed is denied (default deny).

``AccessPolicy.check`` is only a lexical PRE-CHECK. It cannot see symlinks, junctions or races, so it never
grants permission to touch the filesystem. The only grant is ``studio.config.guard.authorize``, which runs
this check and then real-path / reparse-point validation. See docs/security-model.md.

No file operation is implemented anywhere in this milestone.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from studio.config.namespaces import (
    COMFYUI_OUTPUT_SUBDIR,
    ENGINE_SCRATCH_SUBDIR,
    HANDOFF_SUBDIR,
    LTX_GIT_BRANCH_REFS,
    LTX_GIT_FOLDER,
    LTX_GIT_HEAD,
    LTX_GIT_PACKED_REFS,
    LTX_NAME_PREFIX,
    LTX_PREFIXED_FOLDERS,
    LTX_PROTECTED_FOLDERS,
    LTX_RENDER_SCRIPT,
    LTX_SOURCE_SUFFIX,
    LTX_STREAM_FOLDER,
    LTX_STUDIO_CATEGORY,
    LTX_VIDEOS_FOLDER,
)
from studio.config.paths import (
    PathValidationError,
    is_within,
    overlaps,
    parts_below,
    same_path,
    validate_absolute_windows_path,
)

if TYPE_CHECKING:
    from studio.config.settings import PathsConfig


class Actor(StrEnum):
    STUDIO = "studio"
    COMFYUI = "comfyui"
    LTX = "ltx"


class FsOp(StrEnum):
    READ = "read"
    WRITE = "write"  # create or modify (including creating directories inside a scope)
    DELETE = "delete"
    MOVE_SOURCE = "move_source"  # a move removes the source, so it is a delete there


_MUTATING = frozenset({FsOp.WRITE, FsOp.DELETE, FsOp.MOVE_SOURCE})
_ALL_OPS = frozenset(FsOp)


class AccessDenied(Exception):
    """An operation is not permitted by the access policy or failed real-path validation."""


class MatchMode(StrEnum):
    SUBTREE = "subtree"  # the base folder and everything below it
    NAME_PREFIX = (
        "name_prefix"  # only entries directly below base whose name starts with ``prefix``
    )
    EXACT = "exact"  # the base path itself only
    NAME_SUFFIX = "name_suffix"  # only entries directly below base whose name ends with ``suffix``


@dataclass(frozen=True)
class Scope:
    """A location and its owner. ``owner`` may mutate it; ``None`` means nobody (read-only).

    * ``engine_reads``: engines (never the studio) that may READ here without owning it (ltx_handoff).
    * ``studio_ops``: operations the studio may perform in a scope it does NOT own, besides READ
      (ltx_scratch lifecycle). The check is lexical, so it cannot tell a folder from a file.
    * ``refuse_multilink_read``: ``authorize`` refuses a multi-link file even for a READ in a scope that
      nobody owns (operator_inbox, LTX version scopes; ADR-0012 d). Existing scopes keep False.
    """

    name: str
    base: Path
    mode: MatchMode
    owner: Actor | None
    prefix: str = ""
    description: str = ""
    suffix: str = ""
    engine_reads: frozenset[Actor] = frozenset()
    studio_ops: frozenset[FsOp] = frozenset()
    refuse_multilink_read: bool = False

    def __post_init__(self) -> None:
        if (self.mode is MatchMode.NAME_PREFIX) != bool(self.prefix):
            raise ValueError(
                f"scope {self.name!r}: prefix is required for, and only for, NAME_PREFIX"
            )
        if (self.mode is MatchMode.NAME_SUFFIX) != bool(self.suffix):
            raise ValueError(
                f"scope {self.name!r}: suffix is required for, and only for, NAME_SUFFIX"
            )
        if Actor.STUDIO in self.engine_reads:
            raise ValueError(f"scope {self.name!r}: engine_reads may name engines only")
        if self.studio_ops and self.owner is Actor.STUDIO:
            raise ValueError(
                f"scope {self.name!r}: studio_ops is for scopes the studio does not own"
            )
        if FsOp.READ in self.studio_ops:
            raise ValueError(f"scope {self.name!r}: READ is implicit in studio_ops")

    def contains(self, path: Path | str) -> bool:
        if self.mode is MatchMode.SUBTREE:
            return same_path(path, self.base) or is_within(path, self.base)
        if self.mode is MatchMode.EXACT:
            return same_path(path, self.base)
        if not is_within(path, self.base):
            return False
        below = parts_below(path, self.base)
        if self.mode is MatchMode.NAME_SUFFIX:
            suffix = self.suffix.casefold()
            return len(below) == 1 and len(below[0]) > len(suffix) and below[0].endswith(suffix)
        return below[0].startswith(self.prefix.casefold())

    def permits(self, actor: Actor, op: FsOp) -> bool:
        if actor is Actor.STUDIO:
            if self.owner is Actor.STUDIO:
                return True  # read, write, delete, move-source
            # external, or read-only: the studio may read/import, plus any declared lifecycle ops
            return op is FsOp.READ or op in self.studio_ops
        # An engine process may only write inside the namespace it owns, and read where it is granted.
        if self.owner is actor and op in (FsOp.WRITE, FsOp.READ):
            return True
        return op is FsOp.READ and actor in self.engine_reads

    def union_ops(self) -> frozenset[FsOp]:
        """Every operation some actor may perform here (used to detect overlap with deny rules)."""
        return frozenset(op for a in Actor for op in FsOp if self.permits(a, op))


@dataclass(frozen=True)
class DenyRule:
    name: str
    base: Path
    reason: str
    ops: frozenset[FsOp] = _ALL_OPS  # operations this rule forbids, for every actor

    def applies(self, path: Path | str, op: FsOp) -> bool:
        return op in self.ops and (same_path(path, self.base) or is_within(path, self.base))


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    scope: Scope | None
    reason: str


@dataclass(frozen=True)
class AccessPolicy:
    scopes: tuple[Scope, ...]
    deny: tuple[DenyRule, ...]

    def check(self, path: Path | str, actor: Actor, op: FsOp) -> AccessDecision:
        """LEXICAL pre-check. A positive result is necessary, never sufficient (see ``guard.authorize``)."""
        try:
            validate_absolute_windows_path(path)
        except PathValidationError as exc:
            return AccessDecision(False, None, f"invalid path: {exc}")
        for rule in self.deny:
            if rule.applies(path, op):
                return AccessDecision(False, None, f"denied ({rule.name}): {rule.reason}")
        containing = [s for s in self.scopes if s.contains(path)]
        if containing:
            # Most specific scope wins (ADR-0012 c): the deepest base decides, never the list order.
            # Equal depth (impossible for a built policy) falls back to the first declared.
            s = max(containing, key=_depth)
            if s.permits(actor, op):
                return AccessDecision(True, s, s.description or "declared scope")
            owner = s.owner.value if s.owner else "nobody (read-only)"
            return AccessDecision(
                False,
                None,
                f"{actor.value} may not {op.value} in scope {s.name!r} (owner: {owner})",
            )
        return AccessDecision(False, None, "outside every declared scope (default deny)")


def _depth(scope: Scope) -> int:
    return len(PureWindowsPath(str(scope.base)).parts)


def build_access_policy(paths: PathsConfig) -> AccessPolicy:
    """Derive the policy from configuration plus the pinned namespaces. Raises ``ValueError`` if a scope
    could be used for an operation that a deny rule forbids, an engine scope is misplaced, or two scopes
    share a base (see ``validate_policy``)."""
    S, C, L = Actor.STUDIO, Actor.COMFYUI, Actor.LTX
    sub, pre = MatchMode.SUBTREE, MatchMode.NAME_PREFIX
    ltx = paths.ltx_repo
    git = ltx / LTX_GIT_FOLDER
    scopes: list[Scope] = [
        # studio-owned
        Scope("projects", paths.projects_root, sub, S),
        Scope(
            "studio_outputs",
            paths.studio_outputs_dir,
            sub,
            S,
            description="the only writable part of outputs_root",
        ),
        Scope("cache", paths.cache_root, sub, S),
        Scope("logs", paths.logs_root, sub, S),
        Scope("data", paths.data_root, sub, S),
        # read-only to the studio, owned by nobody
        Scope("assets", paths.assets_root, sub, None, description="read-only originals"),
        Scope("models", paths.models_root, sub, None, description="shared models, read-only"),
        Scope("ltx_models", paths.ltx_models, sub, None, description="LTX weights, read-only"),
        # engine-owned namespaces: the engine writes, the studio only reads/imports
        Scope(
            "comfyui_studio_output",
            paths.comfyui_output_dir / COMFYUI_OUTPUT_SUBDIR,
            sub,
            C,
            description="ComfyUI output namespace (ADR-0002)",
        ),
        Scope(
            "ltx_videos",
            ltx / LTX_VIDEOS_FOLDER / LTX_STUDIO_CATEGORY,
            sub,
            L,
            description="LTX videos/studio (ADR-0003)",
        ),
        *(
            Scope(
                f"ltx_{folder}",
                ltx / folder,
                pre,
                L,
                prefix=LTX_NAME_PREFIX,
                description=f"LTX {folder}/{LTX_NAME_PREFIX}* (ADR-0003)",
            )
            for folder in LTX_PREFIXED_FOLDERS
        ),
        # I-7 (ADR-0012 a): the studio hands LTX its inputs and LTX scribbles in its own scratch
        Scope(
            "ltx_handoff",
            paths.cache_root / HANDOFF_SUBDIR / L.value,
            sub,
            S,
            engine_reads=frozenset({L}),
            description="studio-owned handoff, LTX may READ (ADR-0012 a)",
        ),
        Scope(
            "ltx_scratch",
            paths.cache_root / ENGINE_SCRATCH_SUBDIR / L.value,
            sub,
            L,
            studio_ops=frozenset({FsOp.WRITE, FsOp.DELETE}),
            description="LTX scratch; the studio READs and runs the lifecycle (ADR-0012 a)",
        ),
        # operator inbox and LTX version reads: owned by nobody, multi-link files refused (ADR-0012 b, d, e)
        Scope(
            "operator_inbox",
            paths.inbox_root,
            sub,
            None,
            refuse_multilink_read=True,
            description="operator inputs, read-only (ADR-0012 b)",
        ),
        *(
            Scope(
                name,
                base,
                mode,
                None,
                suffix=suffix,
                refuse_multilink_read=True,
                description="LTX version read (ADR-0012 e)",
            )
            for name, base, mode, suffix in (
                ("ltx_git_head", git / LTX_GIT_HEAD, MatchMode.EXACT, ""),
                ("ltx_git_packed_refs", git / LTX_GIT_PACKED_REFS, MatchMode.EXACT, ""),
                ("ltx_git_branch_refs", git.joinpath(*LTX_GIT_BRANCH_REFS), sub, ""),
                ("ltx_render_script", ltx / LTX_RENDER_SCRIPT, MatchMode.EXACT, ""),
                (
                    "ltx_stream_sources",
                    ltx / LTX_STREAM_FOLDER,
                    MatchMode.NAME_SUFFIX,
                    LTX_SOURCE_SUFFIX,
                ),
            )
        ),
    ]
    deny = [
        DenyRule("assets", paths.assets_root, "assets are read-only originals", _MUTATING),
        DenyRule("software", paths.software_root, "the source tree is never mutated", _MUTATING),
        DenyRule("models", paths.models_root, "shared models are read-only", _MUTATING),
        DenyRule("ltx_models", paths.ltx_models, "LTX weights are read-only", _MUTATING),
        DenyRule("inbox", paths.inbox_root, "the operator inbox is read-only", _MUTATING),
        *(
            DenyRule(
                f"ltx_{name}",
                ltx / name,
                "protected LTX files (ADR-0003; import is undecided, D11)",
            )
            for name in LTX_PROTECTED_FOLDERS
        ),
    ]
    validate_policy(paths, tuple(scopes), tuple(deny))
    return AccessPolicy(scopes=tuple(scopes), deny=tuple(deny))


def validate_policy(
    paths: PathsConfig, scopes: tuple[Scope, ...], deny: tuple[DenyRule, ...]
) -> None:
    """Build-time consistency checks. Raises ``ValueError``. Public so that tests can feed a bad scope."""
    C, L = Actor.COMFYUI, Actor.LTX
    for scope in scopes:
        for rule in deny:
            if overlaps(scope.base, rule.base) and scope.union_ops() & rule.ops:
                raise ValueError(
                    f"scope {scope.name!r} could perform operations denied by {rule.name!r}"
                )
        if scope.refuse_multilink_read and scope.owner is not None:
            raise ValueError(f"scope {scope.name!r}: refuse_multilink_read is for unowned scopes")
        for engine in scope.engine_reads:
            want = paths.cache_root / HANDOFF_SUBDIR / engine.value
            if scope.owner is not Actor.STUDIO or not same_path(scope.base, want):
                raise ValueError(
                    f"scope {scope.name!r}: an engine read grant must be a studio-owned scope "
                    f"exactly {want}"
                )
        owner = scope.owner
        if scope.studio_ops:
            scratch = paths.cache_root / ENGINE_SCRATCH_SUBDIR / owner.value if owner else None
            if (
                (owner is not C and owner is not L)
                or scratch is None
                or not same_path(scope.base, scratch)
            ):
                raise ValueError(
                    f"scope {scope.name!r}: studio_ops is only for an engine scratch scope "
                    f"(exactly the cache root, then {ENGINE_SCRATCH_SUBDIR}, then the engine name)"
                )
        if owner is C or owner is L:
            if overlaps(scope.base, paths.cache_root):
                want = paths.cache_root / ENGINE_SCRATCH_SUBDIR / owner.value
                if not same_path(scope.base, want):
                    raise ValueError(f"engine scratch scope {scope.name!r} must be exactly {want}")
            else:
                engine_root = paths.comfyui_root if owner is C else paths.ltx_repo
                if not is_within(scope.base, engine_root):
                    raise ValueError(f"scope {scope.name!r} must be inside {engine_root}")
    for i, a in enumerate(scopes):
        for b in scopes[i + 1 :]:
            if same_path(a.base, b.base):
                raise ValueError(f"scopes {a.name!r} and {b.name!r} share the base {a.base}")
