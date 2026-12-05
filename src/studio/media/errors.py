"""Probe errors. Ingestion (S5) maps every ``ProbeError`` to ``ErrorClass.INTEGRITY``."""

from __future__ import annotations

from enum import StrEnum

from studio.domain.errors import ValidationIssue


class ProbeErrorKind(StrEnum):
    LAUNCH = "launch"
    TIMEOUT = "timeout"
    NONZERO_EXIT = "nonzero_exit"
    MALFORMED_OUTPUT = "malformed_output"
    IMPLAUSIBLE = "implausible"
    DECODE_FAILED = "decode_failed"
    NOT_ABSOLUTE = "not_absolute"


class ProbeError(Exception):
    def __init__(
        self,
        kind: ProbeErrorKind,
        path: str,
        detail: str,
        issues: tuple[ValidationIssue, ...] = (),
    ) -> None:
        super().__init__(f"{kind.value}: {detail}" + (f" ({path})" if path else ""))
        self.kind = kind
        self.path = path
        self.detail = detail
        self.issues = issues
