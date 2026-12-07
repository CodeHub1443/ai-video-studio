"""An env=test sandbox database under ``tmp_path`` (the pattern of tests/persistence) and the fakes."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.fakes.clock import FakeClock, FakeIds
from tests.resources.fakes import FakeSleeper

from studio.config.hardware import AdmissionThresholds
from studio.config.scopes import build_access_policy
from studio.config.settings import StudioSettings
from studio.persistence.db import Database, open_database


@pytest.fixture(autouse=True)
def _clean_studio_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("STUDIO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sleeper(clock: FakeClock) -> FakeSleeper:
    return FakeSleeper(clock)


@pytest.fixture
def thresholds() -> AdmissionThresholds:
    return AdmissionThresholds()


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> Iterator[Database]:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("STUDIO_CONFIG_DIR", str(cfg))
    sandbox = tmp_path / "sandbox"
    kwargs: dict[str, Any] = {
        "env": "test",
        "test_sandbox_root": sandbox,
        "paths": {
            "workspace_root": sandbox / "ws",
            "ltx_repo": sandbox / "ltx",
            "ltx_models": sandbox / "ltx_models",
        },
        "comfyui": {"port": 18188},
        "ffmpeg": {
            "ffmpeg": str(sandbox / "bin" / "ffmpeg.exe"),
            "ffprobe": str(sandbox / "bin" / "ffprobe.exe"),
        },
    }
    settings = StudioSettings(**kwargs)
    database = open_database(
        build_access_policy(settings.paths),
        settings.paths.data_root,
        clock=clock,
        ids=FakeIds(),
        clock_step_tolerance_s=2.0,
    )
    database.upgrade()
    yield database
    database.close()
