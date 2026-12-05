"""Injectable command runner for the media tools. Tests substitute a fake; they never start a process."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from studio.media.errors import ProbeError, ProbeErrorKind

CREATE_NO_WINDOW = 0x08000000


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    def __call__(self, argv: Sequence[str], *, timeout_s: float) -> RunResult: ...


def subprocess_runner(argv: Sequence[str], *, timeout_s: float) -> RunResult:
    """Run ``argv`` without a shell, capturing output. Maps launch failure and timeout to ``ProbeError``."""
    flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            shell=False,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(ProbeErrorKind.TIMEOUT, "", f"timed out after {timeout_s} s") from exc
    except OSError as exc:
        raise ProbeError(
            ProbeErrorKind.LAUNCH, "", f"could not start the tool: {exc.__class__.__name__}"
        ) from exc
    return RunResult(done.returncode, done.stdout or "", done.stderr or "")
