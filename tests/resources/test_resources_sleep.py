"""The sleep guard. The Win32 call is always replaced."""

from __future__ import annotations

import pytest
from tests.resources.fakes import FakeSetter

from studio.resources import sleep
from studio.resources.sleep import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, SleepGuard


def test_flags_are_the_win32_values() -> None:
    assert (ES_CONTINUOUS, ES_SYSTEM_REQUIRED) == (0x80000000, 0x00000001)


def test_set_and_cleared_exactly_once() -> None:
    setter = FakeSetter()
    guard = SleepGuard(setter)
    assert guard.engage() and guard.engage()
    assert guard.engaged
    assert guard.disengage() and guard.disengage()
    assert not guard.engaged
    assert setter.flags == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]


def test_disengage_without_engage_calls_nothing() -> None:
    setter = FakeSetter()
    assert SleepGuard(setter).disengage()
    assert setter.flags == []


def test_a_refused_call_is_reported() -> None:
    guard = SleepGuard(FakeSetter(result=0))
    assert not guard.engage()
    assert not guard.engaged


def test_a_failed_clear_is_retried() -> None:
    setter = FakeSetter()
    guard = SleepGuard(setter)
    guard.engage()
    setter.result = 0
    assert not guard.disengage()
    assert guard.engaged
    setter.result = 1
    assert guard.disengage()


def test_default_setter_is_the_patched_win32_call(monkeypatch: pytest.MonkeyPatch) -> None:
    setter = FakeSetter()
    monkeypatch.setattr(sleep, "_set_thread_execution_state", setter)
    guard = SleepGuard()
    guard.engage()
    guard.disengage()
    assert setter.flags == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]
