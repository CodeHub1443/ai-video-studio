"""Child process of the cross-process lock test (``test_persistence_lock.py``). Not a test module.

``python -m tests.persistence.lock_child <sandbox> try|hold``: build the same sandbox policy as the parent
(``STUDIO_CONFIG_DIR`` is inherited), then either try once and print ``GRANTED``/``REFUSED``, or hold the lock,
print ``HELD`` and wait to be killed.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from tests.persistence.conftest import sandbox_settings

from studio.config.scopes import build_access_policy
from studio.persistence.lock import LockHeldError, acquire_studio_lock, try_acquire_studio_lock


def main(sandbox: str, mode: str) -> int:
    settings = sandbox_settings(Path(sandbox))
    policy = build_access_policy(settings.paths)
    root = settings.paths.data_root
    if mode == "try":
        lock = try_acquire_studio_lock(policy, root)
        print("GRANTED" if lock is not None else "REFUSED", flush=True)
        if lock is not None:
            lock.release()
        return 0
    if mode == "start":
        try:
            acquire_studio_lock(policy, root).release()
        except LockHeldError:
            print("REFUSED", flush=True)
            return 4
        print("GRANTED", flush=True)
        return 0
    lock = try_acquire_studio_lock(policy, root)
    if lock is None:
        print("REFUSED", flush=True)
        return 3
    print("HELD", flush=True)
    while True:
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
