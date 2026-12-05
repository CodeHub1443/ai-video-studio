from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from studio.config.settings import FfmpegConfig
from studio.domain.vocab import MediaType
from studio.media import runner as runner_mod
from studio.media.probe import ProbeError, ProbeErrorKind, deep_check, probe
from studio.media.runner import RunResult, subprocess_runner

from .fakes import AUDIO, VIDEO, FakeRunner, ok

CFG = FfmpegConfig(ffmpeg="C:/sandbox/ffmpeg.exe", ffprobe="C:/sandbox/ffprobe.exe")
PATH = Path("C:/sandbox/clip.mp4")


def test_video_with_audio_maps_every_field_and_command() -> None:
    r = ok({"format": {"format_name": "mov,mp4", "duration": "2.0"}, "streams": [VIDEO, AUDIO]})
    md = probe(PATH, MediaType.VIDEO, config=CFG, runner=r, timeout_s=7)
    assert (md.container, md.codec, md.width, md.height) == ("mov,mp4", "h264", 1920, 1080)
    assert (md.duration_s, md.fps, md.frame_count) == (2.0, 24.0, 48)
    assert (md.audio_channels, md.sample_rate_hz) == (2, 48000)
    assert md.extra["avg_frame_rate"] == "24/1" and md.extra["r_frame_rate"] == "24/1"
    argv, timeout = r.calls[0]
    assert timeout == 7
    assert argv == [
        "C:/sandbox/ffprobe.exe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-count_frames", str(PATH),
    ]  # fmt: skip


def test_video_without_audio_has_no_audio_fields() -> None:
    r = ok({"format": {"format_name": "mp4", "duration": "1"}, "streams": [VIDEO]})
    md = probe(PATH, MediaType.VIDEO, config=CFG, runner=r)
    assert md.audio_channels is None and md.sample_rate_hz is None


def test_still_image_moves_timing_to_extra() -> None:
    still = {
        "codec_type": "video", "codec_name": "png", "width": 64, "height": 32,
        "avg_frame_rate": "25/1", "r_frame_rate": "25/1", "nb_read_frames": "1",
    }  # fmt: skip
    r = ok({"format": {"format_name": "png_pipe", "duration": "0.04"}, "streams": [still]})
    md = probe(Path("C:/sandbox/a.png"), MediaType.IMAGE, config=CFG, runner=r)
    assert (md.width, md.height) == (64, 32)
    assert md.fps is None and md.frame_count is None and md.duration_s is None
    assert md.extra["probed_frame_count"] == 1


def test_odd_frame_rate_keeps_exact_rational() -> None:
    v = {**VIDEO, "avg_frame_rate": "24000/1001", "r_frame_rate": "24000/1001"}
    r = ok({"format": {"format_name": "mp4"}, "streams": [v]})
    md = probe(PATH, MediaType.VIDEO, config=CFG, runner=r)
    assert md.fps == pytest.approx(23.976, abs=1e-3)
    assert md.extra["avg_frame_rate"] == "24000/1001"


def test_missing_fields_stay_unknown() -> None:
    r = ok({"format": {}, "streams": [{"codec_type": "video", "avg_frame_rate": "0/0"}]})
    md = probe(PATH, MediaType.VIDEO, config=CFG, runner=r)
    assert md.container is None and md.width is None and md.fps is None
    assert md.frame_count is None and md.duration_s is None


def test_size_pair_violation_is_implausible() -> None:
    v = {"codec_type": "video", "width": 10}
    with pytest.raises(ProbeError) as e:
        probe(PATH, MediaType.VIDEO, config=CFG, runner=ok({"format": {}, "streams": [v]}))
    assert e.value.kind is ProbeErrorKind.IMPLAUSIBLE and e.value.issues


def test_non_numeric_field_is_malformed() -> None:
    v = {**VIDEO, "width": "wide"}
    with pytest.raises(ProbeError) as e:
        probe(PATH, MediaType.VIDEO, config=CFG, runner=ok({"format": {}, "streams": [v]}))
    assert e.value.kind is ProbeErrorKind.MALFORMED_OUTPUT


@pytest.mark.parametrize("stdout", ["{not json", "[]"])
def test_malformed_json(stdout: str) -> None:
    with pytest.raises(ProbeError) as e:
        probe(PATH, MediaType.VIDEO, config=CFG, runner=FakeRunner(RunResult(0, stdout, "")))
    assert e.value.kind is ProbeErrorKind.MALFORMED_OUTPUT


def test_nonzero_exit() -> None:
    r = FakeRunner(RunResult(1, "", "moov atom not found"))
    with pytest.raises(ProbeError) as e:
        probe(PATH, MediaType.VIDEO, config=CFG, runner=r)
    assert e.value.kind is ProbeErrorKind.NONZERO_EXIT and "moov atom" in e.value.detail


def test_timeout_propagates_from_runner() -> None:
    r = FakeRunner(ProbeError(ProbeErrorKind.TIMEOUT, "", "timed out"))
    with pytest.raises(ProbeError) as e:
        probe(PATH, MediaType.VIDEO, config=CFG, runner=r)
    assert e.value.kind is ProbeErrorKind.TIMEOUT


def test_relative_path_refused_without_running() -> None:
    r = ok({})
    with pytest.raises(ProbeError) as e:
        probe(Path("clip.mp4"), MediaType.VIDEO, config=CFG, runner=r)
    assert e.value.kind is ProbeErrorKind.NOT_ABSOLUTE and not r.calls


def test_deep_check_pass_and_fail() -> None:
    r = FakeRunner(RunResult(0, "", ""))
    deep_check(PATH, config=CFG, runner=r)
    assert r.calls[0][0] == [
        "C:/sandbox/ffmpeg.exe", "-v", "error", "-xerror", "-i", str(PATH), "-f", "null", "-"
    ]  # fmt: skip
    for bad in (RunResult(1, "", "decode error"), RunResult(0, "", "warning text")):
        with pytest.raises(ProbeError) as e:
            deep_check(PATH, config=CFG, runner=FakeRunner(bad))
        assert e.value.kind is ProbeErrorKind.DECODE_FAILED


def test_subprocess_runner_flags_and_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "out", "")

    monkeypatch.setattr(runner_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(runner_mod.sys, "platform", "win32")
    assert subprocess_runner(["x"], timeout_s=3).stdout == "out"
    assert seen["creationflags"] == runner_mod.CREATE_NO_WINDOW
    assert seen["shell"] is False and seen["timeout"] == 3

    def boom(argv: list[str], **kw: object) -> None:
        raise subprocess.TimeoutExpired(argv, 3)

    monkeypatch.setattr(runner_mod.subprocess, "run", boom)
    with pytest.raises(ProbeError) as e:
        subprocess_runner(["x"], timeout_s=3)
    assert e.value.kind is ProbeErrorKind.TIMEOUT

    def missing(argv: list[str], **kw: object) -> None:
        raise FileNotFoundError("nope")

    monkeypatch.setattr(runner_mod.subprocess, "run", missing)
    with pytest.raises(ProbeError) as e2:
        subprocess_runner(["x"], timeout_s=3)
    assert e2.value.kind is ProbeErrorKind.LAUNCH
