"""The single-instance lock (design 2.5 step 1, R-29, OQ-21)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.persistence.conftest import Env

from studio.config.scopes import AccessDenied
from studio.persistence.lock import (
    LOCK_NAME,
    LockHeldError,
    acquire_studio_lock,
    try_acquire_studio_lock,
)


def test_a_held_lock_refuses_a_second_start(env: Env):
    with acquire_studio_lock(env.policy, env.data_root) as lock:
        assert lock.held and lock.path == env.data_root / LOCK_NAME
        with pytest.raises(LockHeldError, match="refusing to start"):
            acquire_studio_lock(env.policy, env.data_root)


def test_a_second_acquire_from_a_new_handle_in_the_same_process_is_refused(env: Env):
    first = acquire_studio_lock(env.policy, env.data_root)
    try:
        # a brand-new handle (open + lock) in this very process must not be granted the lock
        assert try_acquire_studio_lock(env.policy, env.data_root) is None
        assert try_acquire_studio_lock(env.policy, env.data_root) is None
    finally:
        first.release()


def test_try_acquire_returns_none_while_held_and_the_lock_after_release(env: Env):
    holder = acquire_studio_lock(env.policy, env.data_root)
    assert try_acquire_studio_lock(env.policy, env.data_root) is None
    holder.release()
    assert not holder.held
    again = try_acquire_studio_lock(env.policy, env.data_root)
    assert again is not None and again.held
    again.release()


def test_release_is_idempotent_and_the_context_manager_releases(env: Env):
    with acquire_studio_lock(env.policy, env.data_root) as lock:
        pass
    assert not lock.held
    lock.release()
    with acquire_studio_lock(env.policy, env.data_root):
        pass


def test_the_lock_file_is_opened_only_inside_an_authorized_scope(env: Env, tmp_path):
    with pytest.raises(AccessDenied):
        acquire_studio_lock(env.policy, tmp_path / "elsewhere")


# ---------------------------------------------------------------- F-3: across processes (T-47)

_ROOT = Path(__file__).resolve().parents[2]


def _child(env: Env, mode: str) -> subprocess.Popen[str]:
    environ = dict(os.environ)  # STUDIO_CONFIG_DIR of the sandbox is set by the ``env`` fixture
    environ["PYTHONPATH"] = os.pathsep.join([str(_ROOT / "src"), str(_ROOT)])
    environ["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.persistence.lock_child",
            str(env.settings.test_sandbox_root),
            mode,
        ],
        cwd=_ROOT,
        env=environ,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _first_line(proc: subprocess.Popen[str]) -> str:
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    assert line, proc.stderr.read() if proc.stderr else "the child printed nothing"
    return line


@pytest.mark.skipif(sys.platform != "win32", reason="the lock is a Windows byte-range lock")
def test_the_lock_holds_across_processes_and_dies_with_its_holder(env: Env):
    # (1) the parent holds the lock: a child is refused, both in try form and in start form
    parent = acquire_studio_lock(env.policy, env.data_root)
    try:
        child = _child(env, "try")
        assert _first_line(child) == "REFUSED" and child.wait(timeout=60) == 0
        start = _child(env, "start")
        assert _first_line(start) == "REFUSED" and start.wait(timeout=60) == 4
    finally:
        parent.release()
    # (3) the parent released it: a child is granted
    child = _child(env, "try")
    assert _first_line(child) == "GRANTED" and child.wait(timeout=60) == 0
    # (5) a child holds it: the parent is refused; after the child is KILLED the parent is granted
    holder = _child(env, "hold")
    try:
        assert _first_line(holder) == "HELD"
        assert try_acquire_studio_lock(env.policy, env.data_root) is None
    finally:
        holder.kill()
        holder.wait(timeout=60)
        for stream in (holder.stdout, holder.stderr):
            if stream is not None:
                stream.close()
    again = try_acquire_studio_lock(env.policy, env.data_root)
    assert again is not None and again.held
    again.release()
