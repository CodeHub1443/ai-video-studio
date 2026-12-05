"""The single-instance lock (design 2.5 step 1, R-29, OQ-21)."""

from __future__ import annotations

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
