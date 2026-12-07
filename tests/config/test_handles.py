"""S2b handle-based file layer (B-44): every primitive on real files, through the real guard.

Windows-only (skipped elsewhere). Everything is created under ``tmp_path``; the policy is built from a
``PathsConfig`` whose every root lies in that sandbox, so nothing outside ``tmp_path`` is read or written.
Junctions are created inside ``tmp_path`` with ``_winapi.CreateJunction``.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from studio.config import handles
from studio.config.guard import authorize
from studio.config.handles import (
    DirEntry,
    DirHandle,
    FileHandle,
    FileId,
    FileIdMismatch,
    HandleError,
    HandleRefused,
    NameClash,
    RenameUnverified,
    SharingViolation,
    create_dir,
    create_temp_file,
    delete_by_handle,
    delete_child,
    delete_tree,
    file_id,
    list_dir,
    open_child_dir,
    open_dir,
    rename_by_handle,
    reopen,
    set_readonly,
    sha256_by_handle,
)
from studio.config.scopes import AccessDenied, AccessPolicy, FsOp, build_access_policy
from studio.config.settings import PathsConfig

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the handle layer is Windows-only")

W, D, R, M = FsOp.WRITE, FsOp.DELETE, FsOp.READ, FsOp.MOVE_SOURCE


@dataclass
class Env:
    policy: AccessPolicy
    store: Path  # a studio-owned folder inside the sandbox ("projects" scope)
    outside: Path  # a sandbox folder in no scope: junction and hard-link targets

    def auth(self, path: Path, op: FsOp = W):
        return authorize(self.policy, path, op)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    sb = tmp_path.resolve() / "sb"
    ws = sb / "ws"
    paths = PathsConfig.model_validate(
        {"workspace_root": ws, "ltx_repo": sb / "ltx", "ltx_models": sb / "ltx_models"}
    )
    store = paths.projects_root / "p1" / "store"
    store.mkdir(parents=True)
    outside = sb / "outside"
    outside.mkdir()
    return Env(build_access_policy(paths), store, outside)


@pytest.fixture
def closer() -> Iterator[ExitStack]:
    """Closes every handle a test registers, so tmp_path can be cleaned even when a test fails."""
    with ExitStack() as stack:
        yield stack


def _junction(target: Path, link: Path) -> None:
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def _open_store(env: Env, closer: ExitStack) -> DirHandle:
    return closer.enter_context(open_dir(env.policy, env.auth(env.store)))


def _bypass_revalidate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handles, "revalidate", lambda policy, a, **kw: a)


def _rename(env: Env, handle: FileHandle, target: Path, target_dir: DirHandle) -> None:
    source = env.auth(handle.path, M)
    rename_by_handle(env.policy, handle, source, env.auth(target), target_dir)


def _make_file(env: Env, closer: ExitStack, parent: DirHandle, name: str, data: bytes):
    tf = create_temp_file(env.policy, env.auth(parent.path / name), parent, [data])
    closer.callback(tf.handle.close)
    return tf


# --- 1. open_dir ---------------------------------------------------------------------------------------


def test_open_dir_happy_path_and_final_path_is_the_authorized_path(env: Env, closer: ExitStack):
    d = _open_store(env, closer)
    assert isinstance(d, DirHandle) and not d.closed
    assert d.path == env.store
    d.close()
    d.close()  # closing twice is a no-op
    assert d.closed
    with pytest.raises(ValueError, match="closed"):
        file_id(d)


def test_open_dir_compares_the_final_path_case_insensitively(env: Env, closer: ExitStack):
    shouted = Path(str(env.store).upper())
    d = closer.enter_context(open_dir(env.policy, env.auth(shouted)))
    assert str(d.path).upper() == str(env.store).upper()


def test_open_dir_for_read_may_list_but_not_create(env: Env, closer: ExitStack):
    d = closer.enter_context(open_dir(env.policy, env.auth(env.store, R)))
    with pytest.raises(HandleRefused, match="not for this operation"):
        create_dir(env.policy, env.auth(env.store / "x", R), d)
    with pytest.raises(HandleRefused, match="not opened for mutation"):
        create_dir(env.policy, env.auth(env.store / "x", W), d)


def test_open_dir_refuses_a_file(env: Env):
    f = env.store / "f.bin"
    f.write_bytes(b"x")
    with pytest.raises(HandleRefused, match="expected a directory"):
        open_dir(env.policy, env.auth(f))


# --- 2. create_dir -------------------------------------------------------------------------------------


def test_create_dir_creates_relative_to_the_parent_handle(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    child = closer.enter_context(create_dir(env.policy, env.auth(env.store / "staging"), parent))
    assert (env.store / "staging").is_dir()
    assert child.path == env.store / "staging"
    grand = closer.enter_context(create_dir(env.policy, env.auth(child.path / "ab"), child))
    assert grand.path == env.store / "staging" / "ab"


def test_create_dir_on_an_existing_folder_is_a_name_clash_unless_exist_ok(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    first = closer.enter_context(create_dir(env.policy, env.auth(env.store / "s"), parent))
    first.close()
    with pytest.raises(NameClash):
        create_dir(env.policy, env.auth(env.store / "s"), parent)
    again = closer.enter_context(
        create_dir(env.policy, env.auth(env.store / "s"), parent, exist_ok=True)
    )
    assert again.path == env.store / "s"


def test_create_dir_refuses_a_parent_that_is_not_the_direct_parent(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    with pytest.raises(HandleRefused, match="direct child"):
        create_dir(env.policy, env.auth(env.store / "a" / "b"), parent)


# --- 3. create_temp_file -------------------------------------------------------------------------------


def test_create_temp_file_writes_hashes_flushes_and_returns_the_id(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    blob = os.urandom(2 * 1024 * 1024 + 123)  # crosses the 1 MiB write slice twice
    chunks = [b"", blob[:700_000], bytearray(blob[700_000:])]
    tf = create_temp_file(env.policy, env.auth(env.store / "a.part"), parent, chunks)
    closer.callback(tf.handle.close)
    assert tf.sha256 == hashlib.sha256(blob).hexdigest()
    assert tf.size == len(blob)
    assert os.stat(env.store / "a.part").st_size == len(
        blob
    )  # attributes only: no sharing conflict
    assert tf.file_id == file_id(tf.handle)
    assert sha256_by_handle(tf.handle) == tf.sha256  # re-read through the same handle
    tf.handle.close()
    assert (env.store / "a.part").read_bytes() == blob


def test_create_temp_file_accepts_a_generator_and_empty_input(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = create_temp_file(env.policy, env.auth(env.store / "e.part"), parent, iter(()))
    closer.callback(tf.handle.close)
    assert tf.size == 0 and tf.sha256 == hashlib.sha256(b"").hexdigest()


def test_create_temp_file_fails_when_the_name_exists_and_leaves_it_alone(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    (env.store / "x.part").write_bytes(b"original")
    with pytest.raises(NameClash):
        create_temp_file(env.policy, env.auth(env.store / "x.part"), parent, [b"new"])
    assert (env.store / "x.part").read_bytes() == b"original"


def test_create_temp_file_deletes_the_new_file_when_writing_fails(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)

    def boom() -> Iterator[bytes]:
        yield b"partial"
        raise RuntimeError("source failed")

    with pytest.raises(RuntimeError, match="source failed"):
        create_temp_file(env.policy, env.auth(env.store / "f.part"), parent, boom())
    assert not (env.store / "f.part").exists()


# --- 4. file_id ----------------------------------------------------------------------------------------


def test_file_id_is_stable_distinct_and_matches_the_reopened_file(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    a = _make_file(env, closer, parent, "a.part", b"a")
    b = _make_file(env, closer, parent, "b.part", b"b")
    assert isinstance(a.file_id, FileId) and a.file_id.volume_serial != 0
    assert a.file_id != b.file_id and a.file_id.volume_serial == b.file_id.volume_serial
    assert file_id(a.handle) == a.file_id
    assert file_id(parent) != a.file_id  # directories have IDs too


def test_file_id_agrees_with_os_stat_on_this_machine(env: Env, closer: ExitStack):
    """Records whether Python's (st_dev, st_ino) equals FileIdInfo here (the plan's open_dir cross-check)."""
    parent = _open_store(env, closer)
    a = _make_file(env, closer, parent, "a.part", b"a")
    st = os.stat(env.store / "a.part")
    assert a.file_id.file_id == st.st_ino
    assert a.file_id.volume_serial == st.st_dev


# --- 5. reopen -----------------------------------------------------------------------------------------


def test_reopen_returns_a_handle_with_delete_access_and_the_same_content(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"payload")
    tf.handle.close()
    h = closer.enter_context(
        reopen(env.policy, env.auth(env.store / "a.part", D), parent, tf.file_id)
    )
    assert isinstance(h, FileHandle) and h.path == env.store / "a.part"
    assert sha256_by_handle(h) == tf.sha256


def test_reopen_refuses_a_file_whose_id_changed(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"original")
    tf.handle.close()
    os.remove(env.store / "a.part")  # replaced after the ID was recorded
    (env.store / "a.part").write_bytes(b"original")  # same name, same bytes, another file
    with pytest.raises(FileIdMismatch):
        reopen(env.policy, env.auth(env.store / "a.part", D), parent, tf.file_id)
    assert (env.store / "a.part").read_bytes() == b"original"  # nothing was deleted


def test_reopen_reports_a_sharing_violation_while_another_handle_holds_write_access(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"data")
    tf.handle.close()
    writer = open(env.store / "a.part", "ab")  # noqa: SIM115 - held on purpose
    try:
        with pytest.raises(SharingViolation) as info:
            reopen(env.policy, env.auth(env.store / "a.part", D), parent, tf.file_id)
        assert not isinstance(info.value, NameClash)
    finally:
        writer.close()
    h = closer.enter_context(
        reopen(env.policy, env.auth(env.store / "a.part", D), parent, tf.file_id)
    )
    assert not h.closed  # after the writer closed, the same call works


def test_reopen_refuses_a_missing_file_with_an_ordinary_error(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    with pytest.raises(HandleError) as info:
        reopen(env.policy, env.auth(env.store / "nope.part", D), parent, FileId(1, 1))
    assert not isinstance(info.value, SharingViolation | NameClash | HandleRefused)


# --- 6. rename_by_handle -------------------------------------------------------------------------------


def test_rename_by_handle_moves_into_the_target_folder_relative_to_its_handle(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    target_dir = closer.enter_context(create_dir(env.policy, env.auth(env.store / "obj"), parent))
    tf = _make_file(env, closer, parent, "a.part", b"move me")
    target = env.store / "obj" / "final.bin"
    _rename(env, tf.handle, target, target_dir)
    assert tf.handle.path == target
    assert not (env.store / "a.part").exists() and target.exists()
    assert file_id(tf.handle) == tf.file_id  # same file, new name
    tf.handle.close()
    assert target.read_bytes() == b"move me"


def test_rename_with_replace_if_exists_false_reports_a_clash_and_keeps_both_files(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    target_dir = closer.enter_context(create_dir(env.policy, env.auth(env.store / "obj"), parent))
    (env.store / "obj" / "final.bin").write_bytes(b"winner")
    tf = _make_file(env, closer, parent, "a.part", b"loser")
    with pytest.raises(NameClash):
        _rename(env, tf.handle, env.store / "obj" / "final.bin", target_dir)
    assert tf.handle.path == env.store / "a.part"  # unchanged bookkeeping
    tf.handle.close()
    assert (env.store / "a.part").read_bytes() == b"loser"
    assert (env.store / "obj" / "final.bin").read_bytes() == b"winner"


def test_rename_refuses_a_target_that_is_not_a_child_of_the_target_handle(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    with pytest.raises(HandleRefused, match="direct child"):
        _rename(env, tf.handle, env.store / "zz" / "y.bin", parent)
    assert (env.store / "a.part").exists()


# --- 7. delete_by_handle -------------------------------------------------------------------------------


def test_delete_by_handle_removes_the_file_once_the_handle_closes(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"gone")
    delete_by_handle(env.policy, tf.handle, env.auth(env.store / "a.part", D))
    tf.handle.close()
    assert not (env.store / "a.part").exists()


def test_delete_by_handle_removes_an_empty_folder_opened_with_delete_access(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    child = create_dir(env.policy, env.auth(env.store / "tmpdir"), parent)
    child.close()
    d = open_dir(env.policy, env.auth(env.store / "tmpdir", D), delete=True)
    delete_by_handle(env.policy, d, env.auth(env.store / "tmpdir", D))
    d.close()
    assert not (env.store / "tmpdir").exists()


def test_delete_by_handle_needs_a_delete_authorization_for_that_object(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"keep")
    other = _make_file(env, closer, parent, "b.part", b"keep")
    with pytest.raises(HandleRefused, match="not for this operation"):
        delete_by_handle(env.policy, tf.handle, env.auth(env.store / "a.part", W))
    with pytest.raises(HandleRefused, match="not the object behind the handle"):
        delete_by_handle(env.policy, tf.handle, env.auth(env.store / "b.part", D))
    tf.handle.close()
    other.handle.close()
    assert (env.store / "a.part").exists() and (env.store / "b.part").exists()


# --- 8. set_readonly -----------------------------------------------------------------------------------


def test_set_readonly_sets_the_attribute_on_the_same_handle_and_keeps_the_rest(
    env: Env, closer: ExitStack
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"ro")
    before = os.stat(env.store / "a.part").st_file_attributes
    assert not before & stat.FILE_ATTRIBUTE_READONLY
    set_readonly(env.policy, tf.handle)
    after = os.stat(env.store / "a.part").st_file_attributes
    assert after & stat.FILE_ATTRIBUTE_READONLY
    assert after & ~stat.FILE_ATTRIBUTE_READONLY == before & ~stat.FILE_ATTRIBUTE_NORMAL
    tf.handle.close()
    os.chmod(env.store / "a.part", stat.S_IWRITE)  # let tmp_path be cleaned


# --- the whole ingest chain (design section 8, steps 4-7) -----------------------------------------------


def test_stage_reopen_publish_chain(env: Env, closer: ExitStack):
    store = _open_store(env, closer)
    staging = closer.enter_context(create_dir(env.policy, env.auth(env.store / "staging"), store))
    tf = create_temp_file(
        env.policy, env.auth(staging.path / "x.part"), staging, [b"hello ", b"world"]
    )
    tf.handle.close()
    h = closer.enter_context(
        reopen(env.policy, env.auth(staging.path / "x.part", D), staging, tf.file_id)
    )
    assert sha256_by_handle(h) == tf.sha256
    chain = store
    for part in ("objects", "sha256", "ab", "cd"):
        chain = closer.enter_context(
            create_dir(env.policy, env.auth(chain.path / part), chain, exist_ok=True)
        )
    final = chain.path / f"{tf.sha256}.mp4"
    _rename(env, h, final, chain)
    set_readonly(env.policy, h)
    h.close()
    assert final.read_bytes() == b"hello world"
    assert os.stat(final).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    assert not (staging.path / "x.part").exists()
    os.chmod(final, stat.S_IWRITE)


# --- junctions: a folder swapped after authorization ---------------------------------------------------


def test_a_folder_replaced_by_a_junction_after_authorization_is_refused_by_revalidate(env: Env):
    auth = env.auth(env.store)
    env.store.rename(env.store.with_name("store-moved"))
    _junction(env.outside, env.store)
    with pytest.raises(AccessDenied):
        open_dir(env.policy, auth)


def test_a_junction_at_the_folder_itself_is_refused_by_the_handle_when_revalidate_is_bypassed(
    env: Env, monkeypatch: pytest.MonkeyPatch
):
    """Simulates the race: the swap happens after revalidate passed."""
    auth = env.auth(env.store)
    env.store.rename(env.store.with_name("store-moved"))
    _junction(env.outside, env.store)
    monkeypatch.setattr(handles, "revalidate", lambda policy, a, **kw: a)
    with pytest.raises(HandleRefused, match="reparse point"):
        open_dir(env.policy, auth)


def test_a_junction_replacing_an_ancestor_is_refused_by_the_final_path_check(
    env: Env, monkeypatch: pytest.MonkeyPatch
):
    auth = env.auth(env.store)
    (env.outside / "store").mkdir()
    p1 = env.store.parent
    p1.rename(p1.with_name("p1-moved"))
    _junction(env.outside, p1)  # <p1> -> outside, so <p1>\store is outside\store
    monkeypatch.setattr(handles, "revalidate", lambda policy, a, **kw: a)
    with pytest.raises(HandleRefused, match="resolves to"):
        open_dir(env.policy, auth)


def test_a_child_name_that_became_a_junction_is_refused_relative_to_the_parent_handle(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    auth = env.auth(env.store / "staging")  # authorized while the name is free
    _junction(env.outside, env.store / "staging")
    monkeypatch.setattr(handles, "revalidate", lambda policy, a, **kw: a)
    with pytest.raises(AccessDenied):
        create_dir(env.policy, auth, parent, exist_ok=True)
    assert list(env.outside.iterdir()) == []  # nothing was created through the junction


def test_a_held_directory_handle_cannot_be_renamed_or_replaced(env: Env, closer: ExitStack):
    d = _open_store(env, closer)
    with pytest.raises(OSError):
        env.store.rename(env.store.with_name("elsewhere"))
    assert not d.closed and env.store.is_dir()


# --- hard links ----------------------------------------------------------------------------------------


def test_a_multi_link_file_is_refused_where_the_guard_refuses_it(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"linked")
    tf.handle.close()
    auths = [env.auth(env.store / "a.part", op) for op in (W, D, M)]  # issued before the link
    os.link(env.store / "a.part", env.outside / "alias.bin")
    for auth in auths:
        with pytest.raises(AccessDenied, match="multiple hard links"):
            reopen(env.policy, auth, parent, tf.file_id)  # reopen itself refuses
    with pytest.raises(AccessDenied, match="multiple hard links"):
        env.auth(env.store / "a.part", D)  # and the guard issues nothing new


def test_a_link_added_after_authorization_is_refused_by_revalidate_and_by_the_handle(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"linked")
    tf.handle.close()
    auth = env.auth(env.store / "a.part", D)  # single link at this point
    os.link(env.store / "a.part", env.outside / "alias.bin")
    with pytest.raises(AccessDenied):
        reopen(env.policy, auth, parent, tf.file_id)
    monkeypatch.setattr(handles, "revalidate", lambda policy, a, **kw: a)
    with pytest.raises(HandleRefused, match="hard links"):
        reopen(env.policy, auth, parent, tf.file_id)


# --- authorization hygiene -----------------------------------------------------------------------------


def test_a_forged_authorization_is_refused(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    with pytest.raises(HandleRefused, match="not an Authorization"):
        open_dir(env.policy, object())  # type: ignore[arg-type]
    with pytest.raises(HandleRefused, match="not an Authorization"):
        create_dir(env.policy, object(), parent)  # type: ignore[arg-type]


def test_handles_cannot_be_constructed_directly(env: Env):
    with pytest.raises(TypeError, match="created only by"):
        DirHandle(object(), 1, env.store, env.auth(env.store))


def test_a_closed_handle_cannot_be_used(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    tf.handle.close()
    with pytest.raises(ValueError, match="closed"):
        sha256_by_handle(tf.handle)
    with pytest.raises(ValueError, match="closed"):
        set_readonly(env.policy, tf.handle)
    parent.close()
    with pytest.raises(ValueError, match="closed"):
        create_dir(env.policy, env.auth(env.store / "q"), parent)


# --- B-44a: names outside the BMP (F-1) ----------------------------------------------------------------


def test_a_name_outside_the_bmp_can_be_created_reopened_and_renamed(env: Env, closer: ExitStack):
    store = _open_store(env, closer)
    sub = closer.enter_context(create_dir(env.policy, env.auth(env.store / "d\U0001f600x"), store))
    tf = _make_file(env, closer, sub, "a\U0001f600b.part", b"smile")
    tf.handle.close()
    h = closer.enter_context(
        reopen(env.policy, env.auth(sub.path / "a\U0001f600b.part", D), sub, tf.file_id)
    )
    _rename(env, h, sub.path / "f\U0001f600.bin", sub)
    h.close()
    assert os.listdir(env.store) == ["d\U0001f600x"]
    assert os.listdir(sub.path) == ["f\U0001f600.bin"]


# --- B-44a: link count re-read through the handle (F-2) ------------------------------------------------


def test_a_link_added_while_the_handle_is_open_is_refused_by_rename_set_readonly_and_delete(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"linked")
    path = env.store / "a.part"
    source, delete = env.auth(path, M), env.auth(path, D)
    target = env.auth(env.store / "b.bin")
    os.link(path, env.outside / "alias.bin")
    _bypass_revalidate(monkeypatch)  # the link appeared after the path-based check
    with pytest.raises(HandleRefused, match="hard links"):
        rename_by_handle(env.policy, tf.handle, source, target, parent)
    with pytest.raises(HandleRefused, match="hard links"):
        set_readonly(env.policy, tf.handle)
    with pytest.raises(HandleRefused, match="hard links"):
        delete_by_handle(env.policy, tf.handle, delete)
    tf.handle.close()
    assert path.exists() and not (env.store / "b.bin").exists()
    assert not os.stat(path).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY


# --- B-44a: which authorization a move takes (F-3, R-67) -----------------------------------------------


@pytest.mark.parametrize("op", [W, D])
def test_rename_refuses_a_write_or_delete_source_authorization(
    env: Env, closer: ExitStack, op: FsOp
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    with pytest.raises(HandleRefused, match="not for this operation"):
        rename_by_handle(
            env.policy,
            tf.handle,
            env.auth(env.store / "a.part", op),
            env.auth(env.store / "b.bin"),
            parent,
        )
    assert (env.store / "a.part").exists() and not (env.store / "b.bin").exists()


def test_rename_refuses_a_move_source_for_another_path(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    _make_file(env, closer, parent, "other.part", b"y")
    with pytest.raises(HandleRefused, match="not the object behind the handle"):
        rename_by_handle(
            env.policy,
            tf.handle,
            env.auth(env.store / "other.part", M),
            env.auth(env.store / "b.bin"),
            parent,
        )
    assert (env.store / "a.part").exists()


@pytest.mark.parametrize("op", [D, M, R])
def test_rename_refuses_a_target_authorization_that_is_not_write(
    env: Env, closer: ExitStack, op: FsOp
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    with pytest.raises(HandleRefused, match="not for this operation"):
        rename_by_handle(
            env.policy,
            tf.handle,
            env.auth(env.store / "a.part", M),
            env.auth(env.store / "b.bin", op),
            parent,
        )
    assert (env.store / "a.part").exists()


def test_reopen_accepts_a_move_source_authorization(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    tf.handle.close()
    h = closer.enter_context(
        reopen(env.policy, env.auth(env.store / "a.part", M), parent, tf.file_id)
    )
    assert not h.closed


# --- B-44a: a non-success NTSTATUS with a handle (F-4) -------------------------------------------------


def _warn_after_create(monkeypatch: pytest.MonkeyPatch) -> None:
    """NtCreateFile does its real work, then answers a warning status (0x80000005)."""
    real = handles._api()

    def nt_create_file(*args: object) -> int:
        assert real.n.NtCreateFile(*args) == 0
        return -0x7FFFFFFB

    shim = SimpleNamespace(
        k=real.k,
        n=SimpleNamespace(
            NtCreateFile=nt_create_file, RtlNtStatusToDosError=real.n.RtlNtStatusToDosError
        ),
    )
    monkeypatch.setattr(handles, "_api", lambda: shim)


def test_a_warning_ntstatus_from_a_create_closes_and_removes_the_new_object(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    auth = env.auth(env.store / "w.part")
    _warn_after_create(monkeypatch)
    with pytest.raises(HandleError) as info:
        create_temp_file(env.policy, auth, parent, [b"x"])
    assert info.value.ntstatus == 0x80000005
    assert not (env.store / "w.part").exists()


def test_a_warning_ntstatus_on_an_open_closes_the_handle_and_keeps_the_file(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"keep")
    tf.handle.close()
    auth = env.auth(env.store / "a.part", D)
    _warn_after_create(monkeypatch)
    with pytest.raises(HandleError):
        reopen(env.policy, auth, parent, tf.file_id)
    with open(env.store / "a.part", "ab"):  # a leaked share-read handle would block this
        pass
    assert (env.store / "a.part").read_bytes() == b"keep"


# --- B-44a: a rename that cannot be verified (F-5) -----------------------------------------------------


def test_a_rename_that_lands_elsewhere_closes_without_deleting_and_tracks_the_location(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"evidence")
    elsewhere = str(env.store / "elsewhere.bin")
    monkeypatch.setattr(handles, "_landed", lambda h: elsewhere)
    with pytest.raises(RenameUnverified) as info:
        _rename(env, tf.handle, env.store / "b.bin", parent)
    assert info.value.landed == elsewhere
    assert info.value.source == env.store / "a.part" and info.value.target == env.store / "b.bin"
    assert tf.handle.closed and tf.handle.path == Path(elsewhere)
    assert (env.store / "b.bin").read_bytes() == b"evidence"  # where the kernel really put it
    assert not (env.store / "a.part").exists()


def test_a_rename_whose_landing_cannot_be_read_closes_without_deleting(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"evidence")

    def unreadable(h: int) -> str:
        raise HandleError("GetFinalPathNameByHandle: forced")

    monkeypatch.setattr(handles, "_landed", unreadable)
    with pytest.raises(RenameUnverified) as info:
        _rename(env, tf.handle, env.store / "b.bin", parent)
    assert info.value.landed is None
    assert tf.handle.closed and tf.handle.path == env.store / "b.bin"
    assert tf.handle.auth.path == env.store / "b.bin"
    assert (env.store / "b.bin").read_bytes() == b"evidence"


def test_a_link_appearing_during_the_rename_closes_without_deleting(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"evidence")
    target = env.store / "b.bin"
    real = handles._landed

    def link_then_read(h: int) -> str:
        os.link(target, env.outside / "alias.bin")
        return real(h)

    monkeypatch.setattr(handles, "_landed", link_then_read)
    with pytest.raises(RenameUnverified, match="hard links"):
        _rename(env, tf.handle, target, parent)
    assert tf.handle.closed and tf.handle.path == target
    assert target.read_bytes() == b"evidence"


# --- B-44a: branches the review found untested (F-6) ---------------------------------------------------


def _fail_the_object_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(h: int, path: Path, *, directory: bool) -> None:
        raise HandleRefused(f"{path}: forced")

    monkeypatch.setattr(handles, "_check_object", refuse)


def test_a_failed_check_on_a_created_object_deletes_it(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    _fail_the_object_check(monkeypatch)
    with pytest.raises(HandleRefused, match="forced"):
        create_temp_file(env.policy, env.auth(env.store / "n.part"), parent, [b"x"])
    with pytest.raises(HandleRefused, match="forced"):
        create_dir(env.policy, env.auth(env.store / "ndir"), parent)
    assert os.listdir(env.store) == []


def test_a_failed_check_on_an_existing_directory_only_closes_it(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    (env.store / "kept").mkdir()
    _fail_the_object_check(monkeypatch)
    with pytest.raises(HandleRefused, match="forced"):
        create_dir(env.policy, env.auth(env.store / "kept"), parent, exist_ok=True)
    assert (env.store / "kept").is_dir()


def test_reopen_refuses_a_junction_at_the_child_name(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    auth = env.auth(env.store / "a.part", D)
    _junction(env.outside, env.store / "a.part")
    _bypass_revalidate(monkeypatch)
    with pytest.raises(HandleRefused):
        reopen(env.policy, auth, parent, FileId(1, 1))


def test_delete_by_handle_and_set_readonly_refuse_when_the_final_path_moved(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    tf = _make_file(env, closer, parent, "a.part", b"x")
    delete = env.auth(env.store / "a.part", D)
    moved = str(env.store / "moved.part")
    monkeypatch.setattr(handles, "_normalised_final_path", lambda h: moved)
    with pytest.raises(HandleRefused, match="now resolves to"):
        delete_by_handle(env.policy, tf.handle, delete)
    with pytest.raises(HandleRefused, match="now resolves to"):
        set_readonly(env.policy, tf.handle)
    tf.handle.close()
    assert (env.store / "a.part").exists()
    assert not os.stat(env.store / "a.part").st_file_attributes & stat.FILE_ATTRIBUTE_READONLY


# --- B-44a: scratch cleanup (R-68) ---------------------------------------------------------------------


def _open_for_delete(env: Env, closer: ExitStack, path: Path) -> DirHandle:
    return closer.enter_context(open_dir(env.policy, env.auth(path, D)))


def _target_folder(env: Env) -> Path:
    """A folder outside every scope with one file: what a junction in a tree points at."""
    (env.outside / "precious.bin").write_bytes(b"precious")
    return env.outside


def test_open_child_dir_opens_an_existing_child_relative_to_the_parent_handle(
    env: Env, closer: ExitStack
):
    (env.store / "sub").mkdir()
    parent = _open_store(env, closer)
    child = closer.enter_context(open_child_dir(env.policy, env.auth(env.store / "sub", D), parent))
    assert child.path == env.store / "sub" and child.auth.op is D
    reader = closer.enter_context(open_dir(env.policy, env.auth(env.store, R)))
    assert not closer.enter_context(
        open_child_dir(env.policy, env.auth(env.store / "sub", R), reader)
    ).closed
    with pytest.raises(HandleRefused, match="not opened for mutation"):
        open_child_dir(env.policy, env.auth(env.store / "sub", D), reader)


def test_open_child_dir_refuses_a_junction_a_file_and_a_non_direct_child(
    env: Env, closer: ExitStack, monkeypatch: pytest.MonkeyPatch
):
    parent = _open_store(env, closer)
    (env.store / "f.bin").write_bytes(b"x")
    (env.store / "a" / "b").mkdir(parents=True)
    with pytest.raises(HandleRefused, match="wrong kind of object"):
        open_child_dir(env.policy, env.auth(env.store / "f.bin", D), parent)
    with pytest.raises(HandleRefused, match="direct child"):
        open_child_dir(env.policy, env.auth(env.store / "a" / "b", D), parent)
    auth = env.auth(env.store / "j", D)
    _junction(env.outside, env.store / "j")
    _bypass_revalidate(monkeypatch)
    with pytest.raises(HandleRefused, match="reparse point"):
        open_child_dir(env.policy, auth, parent)


def test_list_dir_reports_names_kinds_links_and_ids_without_following(env: Env, closer: ExitStack):
    parent = _open_store(env, closer)
    assert list_dir(parent) == ()
    tf = _make_file(env, closer, parent, "f.bin", b"x")
    sub = closer.enter_context(create_dir(env.policy, env.auth(env.store / "d"), parent))
    _junction(_target_folder(env), env.store / "j")
    entries = {e.name: e for e in list_dir(parent)}
    assert sorted(entries) == ["d", "f.bin", "j"]
    assert all(isinstance(e, DirEntry) for e in entries.values())
    f, d, j = entries["f.bin"], entries["d"], entries["j"]
    assert (f.is_dir, f.is_reparse_point, f.file_id) == (False, False, tf.file_id)
    assert (d.is_dir, d.is_reparse_point, d.file_id) == (True, False, file_id(sub))
    assert j.is_reparse_point and j.reparse_tag == 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
    assert list_dir(parent) == tuple(list_dir(parent))  # the scan restarts every time
    parent.close()
    with pytest.raises(ValueError, match="closed"):
        list_dir(parent)


def test_list_dir_reads_every_buffer_of_a_large_folder(env: Env, closer: ExitStack):
    names = {f"{i:04d}-{'n' * 80}.bin" for i in range(700)}  # more than one 64 KiB buffer
    for name in names:
        (env.store / name).touch()
    listed = list_dir(_open_store(env, closer))
    assert {e.name for e in listed} == names and len(listed) == len(names)


def test_delete_child_deletes_a_file_and_an_empty_folder(env: Env, closer: ExitStack):
    (env.store / "f.bin").write_bytes(b"x")
    (env.store / "empty").mkdir()
    (env.store / "d\U0001f600").mkdir()
    parent = _open_for_delete(env, closer, env.store)
    auth = env.auth(env.store, D)
    for name in ("f.bin", "empty", "d\U0001f600"):
        delete_child(env.policy, auth, parent, name)
    assert os.listdir(env.store) == []


def test_delete_child_removes_a_junction_as_a_name_and_leaves_its_target(
    env: Env, closer: ExitStack
):
    _junction(_target_folder(env), env.store / "j")
    parent = _open_for_delete(env, closer, env.store)
    delete_child(env.policy, env.auth(env.store, D), parent, "j")
    assert os.listdir(env.store) == []
    assert (env.outside / "precious.bin").read_bytes() == b"precious"


def test_delete_child_refuses_a_multi_link_file_and_keeps_both_names(env: Env, closer: ExitStack):
    (env.store / "f.bin").write_bytes(b"x")
    os.link(env.store / "f.bin", env.outside / "alias.bin")
    parent = _open_for_delete(env, closer, env.store)
    with pytest.raises(HandleRefused, match="hard links"):
        delete_child(env.policy, env.auth(env.store, D), parent, "f.bin")
    assert (env.store / "f.bin").exists() and (env.outside / "alias.bin").exists()


def test_delete_child_reports_what_it_cannot_delete_and_never_forces(env: Env, closer: ExitStack):
    (env.store / "full").mkdir()
    (env.store / "full" / "x").write_bytes(b"x")
    ro = env.store / "ro.bin"
    ro.write_bytes(b"ro")
    os.chmod(ro, stat.S_IREAD)
    parent = _open_for_delete(env, closer, env.store)
    auth = env.auth(env.store, D)
    for name in ("full", "ro.bin", "missing"):
        with pytest.raises(HandleError):
            delete_child(env.policy, auth, parent, name)
    assert (env.store / "full" / "x").exists() and ro.exists()
    assert os.stat(ro).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    os.chmod(ro, stat.S_IWRITE)


@pytest.mark.parametrize("name", ["..", ".", "a\\b", "x:stream", "trailing.", ""])
def test_delete_child_refuses_a_name_that_is_not_one_plain_segment(
    env: Env, closer: ExitStack, name: str
):
    parent = _open_for_delete(env, closer, env.store)
    with pytest.raises(HandleRefused, match="invalid name"):
        delete_child(env.policy, env.auth(env.store, D), parent, name)


def test_delete_child_needs_the_delete_authorization_of_that_parent(env: Env, closer: ExitStack):
    (env.store / "sub").mkdir()
    (env.store / "f.bin").write_bytes(b"x")
    parent = _open_for_delete(env, closer, env.store)
    with pytest.raises(HandleRefused, match="not for this operation"):
        delete_child(env.policy, env.auth(env.store, W), parent, "f.bin")
    with pytest.raises(HandleRefused, match="not the folder behind the handle"):
        delete_child(env.policy, env.auth(env.store / "sub", D), parent, "f.bin")
    reader = closer.enter_context(open_dir(env.policy, env.auth(env.store, R)))
    with pytest.raises(HandleRefused, match="not opened for mutation"):
        delete_child(env.policy, env.auth(env.store, D), reader, "f.bin")
    assert (env.store / "f.bin").exists()


def test_delete_tree_empties_an_ltx_scratch_folder_and_never_crosses_a_junction(
    env: Env, closer: ExitStack
):
    ltx = next(s for s in env.policy.scopes if s.name == "ltx_scratch")
    attempt = ltx.base / "attempt-1"
    (attempt / "tmp" / "deep").mkdir(parents=True)
    (attempt / "tmp" / "deep" / "a.bin").write_bytes(b"a")
    (attempt / "tmp" / "b.bin").write_bytes(b"b")
    (attempt / "empty").mkdir()
    _junction(_target_folder(env), attempt / "tmp" / "j")
    root = _open_for_delete(env, closer, attempt)
    assert delete_tree(env.policy, env.auth(attempt, D), root) == 6
    assert attempt.is_dir() and os.listdir(attempt) == []
    assert (env.outside / "precious.bin").read_bytes() == b"precious"


def test_delete_tree_stops_at_the_first_refusal(env: Env, closer: ExitStack):
    tree = env.store / "tree"
    (tree / "b").mkdir(parents=True)
    (tree / "a.bin").write_bytes(b"a")
    (tree / "b" / "linked.bin").write_bytes(b"linked")
    (tree / "c.bin").write_bytes(b"c")
    os.link(tree / "b" / "linked.bin", env.outside / "alias.bin")
    root = _open_for_delete(env, closer, tree)
    with pytest.raises(HandleRefused, match="hard links"):
        delete_tree(env.policy, env.auth(tree, D), root)
    assert sorted(os.listdir(tree)) == ["b", "c.bin"]  # a.bin went first; nothing after the refusal
    assert (tree / "b" / "linked.bin").exists() and (env.outside / "alias.bin").exists()


def test_delete_tree_of_an_empty_folder_deletes_nothing_and_checks_its_authorization(
    env: Env, closer: ExitStack
):
    (env.store / "t").mkdir()
    root = _open_for_delete(env, closer, env.store / "t")
    assert delete_tree(env.policy, env.auth(env.store / "t", D), root) == 0
    with pytest.raises(HandleRefused, match="not the folder behind the handle"):
        delete_tree(env.policy, env.auth(env.store, D), root)
    with pytest.raises(HandleRefused, match="not for this operation"):
        delete_tree(env.policy, env.auth(env.store / "t", W), root)
    assert (env.store / "t").is_dir()
