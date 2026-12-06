"""B-40 / ADR-0012: I-7 scopes, inbox, LTX version scopes, the most-specific rule. Pure and lexical.

Every decision is asserted with the scope list in its declared order AND reversed. Paths are strings that are
never touched on disk.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.config.scopes import (
    AccessPolicy,
    Actor,
    DenyRule,
    FsOp,
    MatchMode,
    Scope,
    build_access_policy,
    validate_policy,
)
from studio.config.settings import PathsConfig

S, C, L = Actor.STUDIO, Actor.COMFYUI, Actor.LTX
R, W, D, M = FsOp.READ, FsOp.WRITE, FsOp.DELETE, FsOp.MOVE_SOURCE

WS = Path(r"E:\AI_VIDEO_STUDIO")
LTX = Path(r"E:\Dev\ltx25-igpu-streaming")
CACHE = WS / "cache"
HANDOFF = CACHE / "handoff" / "ltx"
SCRATCH = CACHE / "engine-scratch" / "ltx"
INBOX = WS / "inbox"
GIT = LTX / ".git"

PATHS = PathsConfig.model_validate({})
POLICY = build_access_policy(PATHS)
REVERSED = AccessPolicy(scopes=tuple(reversed(POLICY.scopes)), deny=POLICY.deny)
BOTH = pytest.mark.parametrize("policy", [POLICY, REVERSED], ids=["declared", "reversed"])


def _decide(policy: AccessPolicy, path: Path, actor: Actor, op: FsOp) -> tuple[bool, str | None]:
    d = policy.check(path, actor, op)
    return d.allowed, (d.scope.name if d.scope else None)


def test_the_reversed_policy_really_is_reversed():
    assert REVERSED.scopes == tuple(reversed(POLICY.scopes))
    assert REVERSED.scopes != POLICY.scopes


# --- operator inbox ------------------------------------------------------------------------------------


@BOTH
def test_inbox_is_readable_by_the_studio_only(policy: AccessPolicy):
    assert _decide(policy, INBOX / "prompt.txt", S, R) == (True, "operator_inbox")
    assert _decide(policy, INBOX, S, R) == (True, "operator_inbox")
    for actor in (C, L):
        assert _decide(policy, INBOX / "prompt.txt", actor, R)[0] is False


@BOTH
@pytest.mark.parametrize("actor", [S, C, L])
@pytest.mark.parametrize("op", [W, D, M])
def test_inbox_writes_deletes_and_moves_are_refused_for_everyone(
    policy: AccessPolicy, actor: Actor, op: FsOp
):
    d = policy.check(INBOX / "prompt.txt", actor, op)
    assert d.allowed is False
    assert "inbox" in d.reason


@BOTH
@pytest.mark.parametrize("name", ["..", "a\\..\\..\\x", "x:y", "a..", "CON"])
def test_inbox_refuses_dotdot_and_invalid_names(policy: AccessPolicy, name: str):
    assert policy.check(str(INBOX) + "\\" + name, S, R).allowed is False


# --- LTX version scopes --------------------------------------------------------------------------------

VERSION_ALLOWED = [
    (GIT / "HEAD", "ltx_git_head"),
    (GIT / "packed-refs", "ltx_git_packed_refs"),
    (GIT / "refs" / "heads", "ltx_git_branch_refs"),
    (GIT / "refs" / "heads" / "main", "ltx_git_branch_refs"),
    (GIT / "refs" / "heads" / "feat" / "x", "ltx_git_branch_refs"),
    (LTX / "render.py", "ltx_render_script"),
    (LTX / "stream" / "a.py", "ltx_stream_sources"),
    (LTX / "stream" / "A.PY", "ltx_stream_sources"),
]
VERSION_DENIED = [
    GIT,
    GIT / "config",
    GIT / "index",
    GIT / "objects" / "ab" / "cd",
    GIT / "refs",
    GIT / "refs" / "tags" / "v1",
    GIT / "refs" / "remotes" / "origin" / "main",
    GIT / "HEAD" / "x",
    GIT / "HEAD.lock",
    GIT / "packed-refs.old",
    LTX / "render.pyc",
    LTX / "render.py" / "x",
    LTX / "stream",
    LTX / "stream" / "x.txt",
    LTX / "stream" / "sub" / "a.py",
    LTX / "stream" / ".py",
    LTX / "stream" / "a.pyc",
    LTX / "episodes" / "e" / "a.py",
    LTX / "episodes" / "x.txt",
    LTX / "prompts" / "x.txt",
    LTX / "prompts" / "render.py",
    LTX / "app.py",
    LTX / ".venv" / "Scripts" / "python.exe",
]


@BOTH
@pytest.mark.parametrize("path, scope", VERSION_ALLOWED, ids=lambda v: str(v))
def test_ltx_version_scopes_admit_exactly_the_five_entries_to_the_studio(
    policy: AccessPolicy, path: Path, scope: str
):
    assert _decide(policy, path, S, R) == (True, scope)


@BOTH
@pytest.mark.parametrize("path", VERSION_DENIED, ids=lambda v: str(v))
def test_ltx_version_scopes_admit_nothing_else(policy: AccessPolicy, path: Path):
    assert policy.check(path, S, R).allowed is False


@BOTH
@pytest.mark.parametrize("actor", [S, C, L])
@pytest.mark.parametrize("op", [W, D, M])
@pytest.mark.parametrize("path, scope", VERSION_ALLOWED, ids=lambda v: str(v))
def test_ltx_version_scopes_are_never_mutable(
    policy: AccessPolicy, path: Path, scope: str, actor: Actor, op: FsOp
):
    assert policy.check(path, actor, op).allowed is False


@BOTH
@pytest.mark.parametrize("actor", [C, L])
@pytest.mark.parametrize("path, scope", VERSION_ALLOWED, ids=lambda v: str(v))
def test_ltx_version_scopes_are_not_readable_by_engines(
    policy: AccessPolicy, path: Path, scope: str, actor: Actor
):
    assert policy.check(path, actor, R).allowed is False


@BOTH
@pytest.mark.parametrize("op", list(FsOp))
@pytest.mark.parametrize("actor", [S, C, L])
@pytest.mark.parametrize("name", ["episodes", "prompts"])
def test_protected_ltx_folders_stay_closed_to_every_actor(
    policy: AccessPolicy, name: str, actor: Actor, op: FsOp
):
    assert policy.check(LTX / name / "x.py", actor, op).allowed is False
    assert policy.check(LTX / name, actor, op).allowed is False


# --- handoff -------------------------------------------------------------------------------------------


@BOTH
def test_handoff_ltx_may_only_read(policy: AccessPolicy):
    p = HANDOFF / "job1" / "a1" / "prompt.txt"
    assert _decide(policy, p, L, R) == (True, "ltx_handoff")
    for op in (W, D, M):
        assert policy.check(p, L, op).allowed is False
    for op in FsOp:
        assert policy.check(p, C, op).allowed is False


@BOTH
@pytest.mark.parametrize("op", list(FsOp))
def test_handoff_studio_has_every_operation(policy: AccessPolicy, op: FsOp):
    assert _decide(policy, HANDOFF / "job1" / "a1" / "prompt.txt", S, op) == (True, "ltx_handoff")


@BOTH
def test_handoff_read_is_ltx_only_not_other_engines_or_other_cache_folders(policy: AccessPolicy):
    other = CACHE / "handoff" / "comfyui" / "j" / "a1" / "x.txt"
    assert _decide(policy, other, S, W) == (True, "cache")
    assert policy.check(other, C, R).allowed is False
    assert policy.check(other, L, R).allowed is False
    assert policy.check(CACHE / "x.txt", L, R).allowed is False


# --- scratch -------------------------------------------------------------------------------------------


@BOTH
def test_scratch_ltx_reads_and_writes_but_does_not_delete(policy: AccessPolicy):
    p = SCRATCH / "runs" / "j" / "a1" / "temp" / "t.bin"
    assert _decide(policy, p, L, R) == (True, "ltx_scratch")
    assert _decide(policy, p, L, W) == (True, "ltx_scratch")
    assert policy.check(p, L, D).allowed is False
    assert policy.check(p, L, M).allowed is False
    for op in FsOp:
        assert policy.check(p, C, op).allowed is False


@BOTH
def test_scratch_studio_reads_and_runs_the_lifecycle_only(policy: AccessPolicy):
    p = SCRATCH / "persistent" / "hf" / "x"
    assert _decide(policy, p, S, R) == (True, "ltx_scratch")
    assert _decide(policy, p, S, W) == (True, "ltx_scratch")
    assert _decide(policy, p, S, D) == (True, "ltx_scratch")
    assert policy.check(p, S, M).allowed is False  # narrowed: the enclosing cache scope allowed it


@BOTH
def test_the_scratch_parent_and_siblings_stay_in_the_cache_scope(policy: AccessPolicy):
    assert _decide(policy, CACHE / "engine-scratch", S, M) == (True, "cache")
    assert _decide(policy, CACHE / "engine-scratch" / "other" / "x", S, W) == (True, "cache")
    assert policy.check(CACHE / "engine-scratch" / "other" / "x", L, W).allowed is False


# --- regression: decisions of the pre-existing scopes are unchanged --------------------------------------

REGRESSION = [
    (WS / "projects" / "p" / "a", S, W, True, "projects"),
    (WS / "projects" / "p" / "a", L, W, False, None),
    (WS / "outputs" / "studio" / "a", S, M, True, "studio_outputs"),
    (WS / "outputs" / "other" / "a", S, W, False, None),
    (WS / "cache" / "x", S, M, True, "cache"),
    (WS / "logs" / "x", S, D, True, "logs"),
    (WS / "data" / "studio.db", S, W, True, "data"),
    (WS / "assets" / "o.png", S, R, True, "assets"),
    (WS / "assets" / "o.png", S, W, False, None),
    (WS / "models" / "m.gguf", S, R, True, "models"),
    (WS / "models" / "m.gguf", S, D, False, None),
    (Path(r"E:\AI-Data\LTX25\w.safetensors"), S, R, True, "ltx_models"),
    (Path(r"E:\AI-Data\LTX25\w.safetensors"), L, R, False, None),
    (
        WS / "comfyui" / "ComfyUI" / "output" / "studio" / "i.png",
        C,
        W,
        True,
        "comfyui_studio_output",
    ),
    (
        WS / "comfyui" / "ComfyUI" / "output" / "studio" / "i.png",
        S,
        R,
        True,
        "comfyui_studio_output",
    ),
    (WS / "comfyui" / "ComfyUI" / "output" / "studio" / "i.png", S, D, False, None),
    (LTX / "videos" / "studio" / "v.mp4", L, W, True, "ltx_videos"),
    (LTX / "videos" / "studio" / "v.mp4", S, D, False, None),
    (LTX / "videos" / "other" / "v.mp4", L, W, False, None),
    (LTX / "logs" / "studio-1.log", L, W, True, "ltx_logs"),
    (LTX / "logs" / "other.log", L, W, False, None),
    (LTX / "latents" / "studio-1" / "x", L, W, True, "ltx_latents"),
    (LTX / "latents" / "x" / "studio-1", L, W, False, None),
    (WS / "software" / "x", S, W, False, None),
    (Path(r"E:\elsewhere\x"), S, R, False, None),
]


@BOTH
@pytest.mark.parametrize("path, actor, op, allowed, scope", REGRESSION, ids=lambda v: str(v))
def test_existing_decisions_are_unchanged(
    policy: AccessPolicy, path: Path, actor: Actor, op: FsOp, allowed: bool, scope: str | None
):
    got_allowed, got_scope = _decide(policy, path, actor, op)
    assert got_allowed is allowed
    if allowed:
        assert got_scope == scope


# --- Scope unit tests ----------------------------------------------------------------------------------


def test_exact_matches_only_the_base():
    s = Scope("x", Path(r"E:\a\b.txt"), MatchMode.EXACT, None)
    assert s.contains(r"E:\a\b.txt") and s.contains(r"e:\A\B.TXT")
    assert not s.contains(r"E:\a\b.txt\c") and not s.contains(r"E:\a")


def test_name_suffix_matches_direct_children_with_a_nonempty_stem_only():
    s = Scope("x", Path(r"E:\a"), MatchMode.NAME_SUFFIX, None, suffix=".py")
    assert s.contains(r"E:\a\m.py") and s.contains(r"E:\a\M.PY")
    for no in (r"E:\a", r"E:\a\.py", r"E:\a\m.txt", r"E:\a\d\m.py", r"E:\b\m.py"):
        assert not s.contains(no)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": MatchMode.NAME_PREFIX},
        {"mode": MatchMode.NAME_SUFFIX},
        {"mode": MatchMode.SUBTREE, "suffix": ".py"},
        {"mode": MatchMode.SUBTREE, "prefix": "p"},
        {"mode": MatchMode.SUBTREE, "owner": S, "studio_ops": frozenset({W})},
        {"mode": MatchMode.SUBTREE, "owner": L, "studio_ops": frozenset({R})},
        {"mode": MatchMode.SUBTREE, "engine_reads": frozenset({S})},
    ],
)
def test_scope_construction_rejects_inconsistent_arguments(kwargs: dict[str, object]):
    args: dict[str, object] = {"owner": None, **kwargs}
    with pytest.raises(ValueError):
        Scope("x", Path(r"E:\a"), **args)  # type: ignore[arg-type]


def test_defaults_keep_the_existing_behaviour():
    s = Scope("x", Path(r"E:\a"), MatchMode.SUBTREE, L)
    assert s.engine_reads == frozenset() and s.studio_ops == frozenset()
    assert s.refuse_multilink_read is False
    assert s.permits(S, R) and not s.permits(S, W) and s.permits(L, W) and not s.permits(L, D)


def test_most_specific_scope_wins_in_either_order():
    outer = Scope("outer", Path(r"E:\a"), MatchMode.SUBTREE, S)
    inner = Scope("inner", Path(r"E:\a\b"), MatchMode.SUBTREE, None)
    for scopes in ((outer, inner), (inner, outer)):
        pol = AccessPolicy(scopes=scopes, deny=())
        assert _decide(pol, Path(r"E:\a\b\c"), S, R) == (True, "inner")
        assert pol.check(Path(r"E:\a\b\c"), S, W).allowed is False  # inner narrows
        assert _decide(pol, Path(r"E:\a\c"), S, W) == (True, "outer")


def test_deny_rules_are_still_evaluated_before_the_deepest_scope():
    scope = Scope("deep", Path(r"E:\a\b"), MatchMode.SUBTREE, S)
    pol = AccessPolicy(scopes=(scope,), deny=(DenyRule("d", Path(r"E:\a\b\c"), "no"),))
    assert pol.check(Path(r"E:\a\b\c\x"), S, R).allowed is False
    assert pol.check(Path(r"E:\a\b\x"), S, R).allowed is True


# --- build checks ----------------------------------------------------------------------------------------


def _with(*extra: Scope, drop: str | None = None) -> tuple[Scope, ...]:
    return tuple(s for s in POLICY.scopes if s.name != drop) + extra


@pytest.mark.parametrize(
    "base",
    [
        CACHE / "scratch" / "ltx",
        CACHE / "engine-scratch" / "ltx" / "runs",
        CACHE / "engine-scratch",
        CACHE / "engine-scratch" / "comfyui",
        CACHE,
    ],
)
def test_a_misplaced_scratch_scope_is_rejected(base: Path):
    bad = Scope("ltx_scratch", base, MatchMode.SUBTREE, L)
    with pytest.raises(ValueError, match="engine scratch scope"):
        validate_policy(PATHS, _with(bad, drop="ltx_scratch"), POLICY.deny)


def test_an_engine_scope_outside_its_engine_tree_is_still_rejected():
    bad = Scope("ltx_x", Path(r"E:\elsewhere"), MatchMode.SUBTREE, L)
    with pytest.raises(ValueError, match="must be inside"):
        validate_policy(PATHS, _with(bad), POLICY.deny)


def test_a_misplaced_handoff_grant_is_rejected():
    bad = Scope("h", CACHE / "handoff", MatchMode.SUBTREE, S, engine_reads=frozenset({L}))
    with pytest.raises(ValueError, match="engine read grant"):
        validate_policy(PATHS, _with(bad, drop="ltx_handoff"), POLICY.deny)


def test_duplicate_bases_are_rejected():
    dup = Scope("dup", INBOX, MatchMode.SUBTREE, None)
    with pytest.raises(ValueError, match="share the base"):
        validate_policy(PATHS, _with(dup), POLICY.deny)


@pytest.mark.parametrize(
    "bad",
    [
        Scope("x1", PATHS.ltx_repo / "out", MatchMode.SUBTREE, L, studio_ops=frozenset({W})),
        Scope(
            "x2",
            CACHE / "engine-scratch" / "ltx" / "runs",
            MatchMode.SUBTREE,
            L,
            studio_ops=frozenset({W}),
        ),
        Scope(
            "x3", CACHE / "engine-scratch" / "ltx", MatchMode.SUBTREE, C, studio_ops=frozenset({W})
        ),
        Scope(
            "x4",
            CACHE / "engine-scratch" / "ltx",
            MatchMode.SUBTREE,
            None,
            studio_ops=frozenset({W}),
        ),
    ],
)
def test_studio_ops_is_only_allowed_on_an_engine_scratch_scope(bad: Scope):
    with pytest.raises(ValueError, match="studio_ops is only for an engine scratch scope"):
        validate_policy(PATHS, _with(bad), POLICY.deny)


def test_the_multilink_flag_on_an_owned_scope_is_rejected():
    bad = Scope("p2", WS / "projects", MatchMode.SUBTREE, S, refuse_multilink_read=True)
    with pytest.raises(ValueError, match="refuse_multilink_read"):
        validate_policy(PATHS, _with(bad, drop="projects"), POLICY.deny)


def test_a_scope_that_could_mutate_the_inbox_is_rejected():
    bad = Scope("inbox_w", INBOX / "sub", MatchMode.SUBTREE, S)
    with pytest.raises(ValueError, match="denied by 'inbox'"):
        validate_policy(PATHS, _with(bad), POLICY.deny)


def test_the_shipped_flags_sit_on_exactly_the_inbox_and_the_version_scopes():
    flagged = {s.name for s in POLICY.scopes if s.refuse_multilink_read}
    assert flagged == {
        "operator_inbox",
        "ltx_git_head",
        "ltx_git_packed_refs",
        "ltx_git_branch_refs",
        "ltx_render_script",
        "ltx_stream_sources",
    }
    assert all(s.owner is None for s in POLICY.scopes if s.name in flagged)
    for name in ("assets", "models", "ltx_models"):
        assert next(s for s in POLICY.scopes if s.name == name).refuse_multilink_read is False
