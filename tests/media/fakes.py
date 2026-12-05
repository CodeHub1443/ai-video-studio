"""Fake runner for the media tools. Tests never start ffprobe or ffmpeg (ADR-0008 D-6, R-25)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from studio.media.runner import RunResult


class FakeRunner:
    def __init__(self, result: RunResult | Exception) -> None:
        self.result = result
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Sequence[str], *, timeout_s: float) -> RunResult:
        self.calls.append((list(argv), timeout_s))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def ok(payload: dict[str, Any]) -> FakeRunner:
    return FakeRunner(RunResult(0, json.dumps(payload), ""))


VIDEO = {
    "codec_type": "video",
    "codec_name": "h264",
    "width": 1920,
    "height": 1080,
    "avg_frame_rate": "24/1",
    "r_frame_rate": "24/1",
    "nb_read_frames": "48",
}
AUDIO = {"codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"}
