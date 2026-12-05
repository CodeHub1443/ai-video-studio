from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from studio.config.settings import StudioSettings
from studio.domain.assets import MediaMetadata
from studio.domain.canonical import ParamMap
from studio.domain.errors import DomainValidationError
from studio.domain.recovery import ErrorClass
from studio.domain.vocab import MediaType
from studio.engines import base
from studio.engines.base import (
    CancelOutcome,
    Capabilities,
    Collected,
    CollectedOutput,
    EngineAdapter,
    EngineRequest,
    EphemeralProcess,
    LiveEnginesDisabled,
    MediaTool,
    Observation,
    PrepareContext,
    Prepared,
    Requirements,
    ResidentService,
    RunHandle,
    RunPhase,
    require_live_engines,
)

ABS = Path("C:/sandbox/x")


class FakeAdapter:
    engine_id = "fake"

    def capabilities(self) -> Capabilities:
        return Capabilities(engine_id="fake", operations=frozenset({"t2i"}))

    def requirements(self, binding: Any, operation: str, params: ParamMap) -> Requirements:
        return Requirements(gpu_exclusive=True, vram_gb=2.0)

    def prepare(self, ctx: PrepareContext) -> Prepared:
        return Prepared(
            request=EngineRequest(
                engine_id=ctx.engine_id,
                binding_id=ctx.binding_id,
                operation=ctx.operation,
                run_tag=ctx.run_tag,
            )  # fmt: skip
        )

    def submit(self, prepared: Prepared) -> RunHandle:
        return RunHandle(engine_id="fake", run_tag=prepared.request.run_tag)

    def observe(self, handle: RunHandle) -> Observation:
        return Observation(phase=RunPhase.SUCCEEDED, progress=1.0)

    def cancel(self, handle: RunHandle) -> CancelOutcome:
        return CancelOutcome.ALREADY_FINISHED

    def collect(self, handle: RunHandle) -> Collected:
        return Collected(outputs=(CollectedOutput(path=ABS / "o.png", role="image"),))


def test_fake_adapter_conforms_and_runs_the_cycle(tmp_path: Path) -> None:
    a = FakeAdapter()
    assert isinstance(a, EngineAdapter)
    assert not hasattr(a, "kind")
    assert a.requirements(object(), "t2i", {"w": 512}).vram_gb == 2.0
    ctx = PrepareContext(
        engine_id="fake", binding_id="b", operation="t2i", run_tag="t1",
        params={"w": 512}, handoff_dir=tmp_path.resolve(),
    )  # fmt: skip
    h = a.submit(a.prepare(ctx))
    assert a.observe(h).phase.is_terminal
    assert len(a.collect(h).outputs) == 1


def test_non_adapter_and_mixins() -> None:
    assert not isinstance(object(), EngineAdapter)

    class R:
        def reachable(self) -> bool:
            return True

        def request_release(self) -> bool:
            return True

    class E:
        def kill_tree(self, handle: RunHandle) -> bool:
            return True

    class M:
        def probe(self, path: Path, media_type: MediaType) -> MediaMetadata:
            return MediaMetadata()

    assert isinstance(R(), ResidentService)
    assert isinstance(E(), EphemeralProcess)
    assert isinstance(M(), MediaTool)
    assert not isinstance(R(), EphemeralProcess)


def test_base_does_not_know_attempt_end_cause() -> None:
    assert not hasattr(base, "AttemptEndCause")


@pytest.mark.parametrize(
    "make",
    [
        lambda: Capabilities(engine_id="e", operations=frozenset()),
        lambda: Capabilities(engine_id="", operations=frozenset({"a"})),
        lambda: Requirements(gpu_exclusive=True, vram_gb=0),
        lambda: Requirements(gpu_exclusive=True, ram_gb=float("nan")),
        lambda: Requirements(gpu_exclusive=1),  # type: ignore[arg-type]
        lambda: EngineRequest(engine_id="e", binding_id="b", operation="o", run_tag=" "),
        lambda: EngineRequest(
            engine_id="e", binding_id="b", operation="o", run_tag="t", handoff_paths=(Path("rel"),)
        ),
        lambda: PrepareContext(
            engine_id="e", binding_id="b", operation="o", run_tag="t", handoff_dir=Path("rel")
        ),
        lambda: RunHandle(engine_id="e", run_tag="t", pid=5),
        lambda: RunHandle(engine_id="e", run_tag="t", process_created_100ns=5),
        lambda: RunHandle(engine_id="e", run_tag="t", pid=0, process_created_100ns=1),
        lambda: RunHandle(engine_id="e", run_tag="t", pid=5, process_created_100ns=-1),
        lambda: RunHandle(engine_id="e", run_tag="t", prompt_id=""),
        lambda: Observation(phase=RunPhase.RUNNING, progress=1.5),
        lambda: Observation(phase=RunPhase.RUNNING, raw_error="boom"),
        lambda: Observation(phase=RunPhase.SUCCEEDED, error_class=ErrorClass.UNKNOWN),
        lambda: CollectedOutput(path=Path("rel"), role="r"),
        lambda: CollectedOutput(path=ABS, role=""),
        lambda: Collected(
            outputs=(CollectedOutput(path=ABS, role="a"), CollectedOutput(path=ABS, role="b"))
        ),
    ],
)
def test_value_types_reject_bad_input(make: Any) -> None:
    with pytest.raises(DomainValidationError):
        make()


def test_value_types_accept_good_input() -> None:
    h = RunHandle(engine_id="e", run_tag="t", pid=4, process_created_100ns=0)
    assert h.pid == 4
    o = Observation(phase=RunPhase.FAILED, raw_error="oom", error_class=ErrorClass.RESOURCE)
    assert o.error_class is ErrorClass.RESOURCE
    assert not RunPhase.RUNNING.is_terminal
    assert Requirements(gpu_exclusive=False).vram_gb is None
    r = EngineRequest(
        engine_id="e", binding_id="b", operation="o", run_tag="t", payload={"a": (1,)}
    )
    assert r.payload["a"] == (1,)
    _ = datetime.now(UTC)


def test_live_engines_refused_in_env_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sb = tmp_path.resolve()
    for name in [n for n in __import__("os").environ if n.startswith("STUDIO_")]:
        monkeypatch.delenv(name)
    cfgdir = sb / "cfg"
    cfgdir.mkdir()
    monkeypatch.setenv("STUDIO_CONFIG_DIR", str(cfgdir))
    s = StudioSettings(
        env="test",  # type: ignore[arg-type]
        test_sandbox_root=sb,
        paths={"workspace_root": sb / "ws", "ltx_repo": sb / "ltx", "ltx_models": sb / "lm"},  # type: ignore[arg-type]
        comfyui={"port": 18188},  # type: ignore[arg-type]
        ffmpeg={
            "ffmpeg": str(sb / "bin" / "ffmpeg.exe"),
            "ffprobe": str(sb / "bin" / "ffprobe.exe"),
        },  # type: ignore[arg-type]
    )
    assert s.allows_live_engines is False
    with pytest.raises(LiveEnginesDisabled):
        require_live_engines(s, "comfyui")


def test_live_gate_open_passes() -> None:
    class Open:
        allows_live_engines = True

    require_live_engines(Open(), "comfyui")
