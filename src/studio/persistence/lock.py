"""The single-instance lock (design section 2.5, step 1): an exclusively locked ``data_root\\studio.lock``.

The lock is a Windows byte-range lock (``msvcrt.locking``) on the first byte of the file. The operating system
releases it when the handle closes, also when the process dies, so a crash never leaves a stale lock. Windows
byte-range locks conflict between two handles of the same process, so a second acquire in one process is
refused as well. The path is authorized for WRITE through the guard.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import TracebackType

from studio.config.guard import FsProbe, authorize
from studio.config.scopes import AccessPolicy, FsOp

LOCK_NAME = "studio.lock"


class LockHeldError(RuntimeError):
    """Another studio process (or handle) holds the lock."""


def _try_lock(fd: int) -> bool:
    if sys.platform != "win32":  # pragma: no cover - the studio is Windows only
        raise RuntimeError("the single-instance lock needs Windows (msvcrt.locking)")
    import msvcrt

    os.lseek(fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform != "win32":  # pragma: no cover
        return
    import msvcrt

    os.lseek(fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


class StudioLock:
    """A held lock. Release with ``release()`` or use it as a context manager."""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        _unlock(fd)
        os.close(fd)

    def __enter__(self) -> StudioLock:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def try_acquire_studio_lock(
    policy: AccessPolicy, data_root: Path, *, probe: FsProbe | None = None
) -> StudioLock | None:
    """The try-acquire form for maintenance commands: the lock, or ``None`` when it is held."""
    data_auth = authorize(policy, data_root, FsOp.WRITE, probe=probe)
    data_auth.path.mkdir(parents=True, exist_ok=True)
    target = authorize(policy, data_root / LOCK_NAME, FsOp.WRITE, probe=probe).path
    fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o600)
    if not _try_lock(fd):
        os.close(fd)
        return None
    return StudioLock(target, fd)


def acquire_studio_lock(
    policy: AccessPolicy, data_root: Path, *, probe: FsProbe | None = None
) -> StudioLock:
    """The supervisor's form: the lock, or ``LockHeldError`` (refuse to start)."""
    lock = try_acquire_studio_lock(policy, data_root, probe=probe)
    if lock is None:
        raise LockHeldError(
            f"{data_root / LOCK_NAME} is held by another studio process; refusing to start"
        )
    return lock
