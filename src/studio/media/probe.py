"""ffprobe helper: media facts as ``MediaMetadata`` (design m0.4, section 3.4).

Callers probe the staged studio copy, never the engine-side file. The executables come from ``FfmpegConfig``.
"""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from typing import Any

from studio.config.settings import FfmpegConfig
from studio.domain.assets import MediaMetadata, check_metadata_for
from studio.domain.vocab import MediaType
from studio.media.errors import ProbeError, ProbeErrorKind
from studio.media.runner import Runner, subprocess_runner

__all__ = ["ProbeError", "ProbeErrorKind", "deep_check", "probe"]

_STDERR_TAIL = 500


def _abs(path: Path) -> str:
    if not path.is_absolute():
        raise ProbeError(ProbeErrorKind.NOT_ABSOLUTE, str(path), "path must be absolute")
    return str(path)


def _malformed(path: str, detail: str) -> ProbeError:
    return ProbeError(ProbeErrorKind.MALFORMED_OUTPUT, path, detail)


def _num(value: Any, name: str, path: str, *, integer: bool) -> float | int | None:
    """A missing or ``N/A`` value is unknown; a present non-number is malformed output."""
    if value is None or value == "N/A":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise _malformed(path, f"{name} is not a number")
    try:
        number = float(value)
    except ValueError:
        raise _malformed(path, f"{name} is not a number") from None
    if integer:
        if number != int(number):
            raise _malformed(path, f"{name} is not an integer")
        return int(number)
    return number


def _rate(value: Any, name: str, path: str) -> float | None:
    """Parse a rational such as ``24000/1001``. ``0/0`` and a missing value are unknown."""
    if value is None or value == "N/A":
        return None
    if not isinstance(value, str):
        raise _malformed(path, f"{name} is not a rational string")
    try:
        frac = Fraction(value)
    except (ValueError, ZeroDivisionError):
        if value.strip() in ("0/0", "0"):
            return None
        raise _malformed(path, f"{name} is not a rational") from None
    return float(frac) if frac > 0 else None


def _text(value: Any, name: str, path: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _malformed(path, f"{name} is not text")
    return value


def probe(
    path: Path,
    media_type: MediaType,
    *,
    config: FfmpegConfig,
    runner: Runner = subprocess_runner,
    timeout_s: float = 60.0,
) -> MediaMetadata:
    target = _abs(path)
    argv = [
        config.ffprobe,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-count_frames",
        target,
    ]  # fmt: skip
    result = runner(argv, timeout_s=timeout_s)
    if result.returncode != 0:
        raise ProbeError(
            ProbeErrorKind.NONZERO_EXIT,
            target,
            f"ffprobe exited {result.returncode}: {result.stderr.strip()[-_STDERR_TAIL:]}",
        )
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise _malformed(target, "output is not valid JSON") from None
    if not isinstance(data, dict):
        raise _malformed(target, "output is not a JSON object")

    fmt = data.get("format", {})
    streams = data.get("streams", [])
    if not isinstance(fmt, dict) or not isinstance(streams, list):
        raise _malformed(target, "format or streams has the wrong shape")
    streams = [s for s in streams if isinstance(s, dict)]
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    extra: dict[str, Any] = {"stream_count": len(streams)}
    codec = None
    width = height = frame_count = None
    fps = None
    if video is not None:
        codec = _text(video.get("codec_name"), "codec_name", target)
        width = _num(video.get("width"), "width", target, integer=True)
        height = _num(video.get("height"), "height", target, integer=True)
        fps = _rate(video.get("avg_frame_rate"), "avg_frame_rate", target)
        frame_count = _num(video.get("nb_read_frames"), "nb_read_frames", target, integer=True)
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = video.get(key)
            if isinstance(raw, str):
                extra[key] = raw
    elif audio is not None:
        codec = _text(audio.get("codec_name"), "codec_name", target)
    duration = _num(fmt.get("duration"), "duration", target, integer=False)
    channels = rate_hz = None
    if audio is not None:
        channels = _num(audio.get("channels"), "channels", target, integer=True)
        rate_hz = _num(audio.get("sample_rate"), "sample_rate", target, integer=True)

    # Stills carry no timing fields in the metadata (check_metadata_for); keep what ffprobe said in extra.
    if media_type in (MediaType.IMAGE, MediaType.MASK):
        for name, value in (("duration_s", duration), ("fps", fps), ("frame_count", frame_count)):
            if value is not None:
                extra[f"probed_{name}"] = value
        duration = fps = frame_count = None
        channels = rate_hz = None

    try:
        metadata = MediaMetadata(
            container=_text(fmt.get("format_name"), "format_name", target),
            codec=codec,
            width=width,  # type: ignore[arg-type]
            height=height,  # type: ignore[arg-type]
            duration_s=duration,
            fps=fps,
            frame_count=frame_count,  # type: ignore[arg-type]
            audio_channels=channels,  # type: ignore[arg-type]
            sample_rate_hz=rate_hz,  # type: ignore[arg-type]
            extra=extra,
        )
    except ValueError as exc:
        raise ProbeError(ProbeErrorKind.IMPLAUSIBLE, target, str(exc)) from exc
    issues = check_metadata_for(media_type, metadata)
    if issues:
        raise ProbeError(
            ProbeErrorKind.IMPLAUSIBLE, target, "; ".join(str(i) for i in issues), issues
        )
    return metadata


def deep_check(
    path: Path,
    *,
    config: FfmpegConfig,
    runner: Runner = subprocess_runner,
    timeout_s: float = 600.0,
) -> None:
    """Decode everything; any error quarantines. Raises ``ProbeError(DECODE_FAILED)``."""
    target = _abs(path)
    result = runner(
        [config.ffmpeg, "-v", "error", "-xerror", "-i", target, "-f", "null", "-"],
        timeout_s=timeout_s,
    )
    if result.returncode != 0 or result.stderr.strip():
        raise ProbeError(
            ProbeErrorKind.DECODE_FAILED,
            target,
            f"ffmpeg exited {result.returncode}: {result.stderr.strip()[-_STDERR_TAIL:]}",
        )
