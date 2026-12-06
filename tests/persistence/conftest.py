"""Fixtures of the persistence tests: an env=test sandbox under ``tmp_path``, the real guard over it, and a
database opened (and upgraded) inside it. Nothing outside ``tmp_path`` is touched."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from tests.fakes.clock import FakeClock, FakeIds

from studio.config.scopes import AccessPolicy, build_access_policy
from studio.config.settings import StudioSettings
from studio.persistence.db import Database, open_database

TOLERANCE_S = 2.0


@pytest.fixture(autouse=True)
def _clean_studio_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("STUDIO_"):
            monkeypatch.delenv(name)


def sandbox_settings(sandbox: Path) -> StudioSettings:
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
    return StudioSettings(**kwargs)


@dataclass
class Env:
    settings: StudioSettings
    policy: AccessPolicy
    data_root: Path
    clock: FakeClock
    ids: FakeIds

    def open(self, **over: Any) -> Database:
        params: dict[str, Any] = {
            "clock": self.clock,
            "ids": self.ids,
            "clock_step_tolerance_s": TOLERANCE_S,
        }
        params.update(over)
        return open_database(self.policy, self.data_root, **params)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("STUDIO_CONFIG_DIR", str(cfg))
    settings = sandbox_settings(tmp_path / "sandbox")
    return Env(
        settings=settings,
        policy=build_access_policy(settings.paths),
        data_root=settings.paths.data_root,
        clock=FakeClock(),
        ids=FakeIds(),
    )


@pytest.fixture
def db(env: Env) -> Iterator[Database]:
    database = env.open()
    database.upgrade()
    yield database
    database.close()
