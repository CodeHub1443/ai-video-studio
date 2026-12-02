"""Shared vocabulary of the domain.

``Operation``, ``MediaType`` and ``CommercialUse`` are defined once, here (ADR-0010 P-6). The registry
(``studio.registry.schema``) imports these enums; it does not mirror them, so there is no second value set
to keep in step. The dependency runs one way only: the domain never imports the registry, which pulls in
the pydantic-based configuration.
"""

from __future__ import annotations

from enum import StrEnum


class Operation(StrEnum):
    T2I = "t2i"
    I2I = "i2i"
    INPAINT = "inpaint"
    T2V = "t2v"
    I2V = "i2v"
    V2V = "v2v"
    UPSCALE = "upscale"
    INTERP = "interp"
    TTS = "tts"
    MUSIC = "music"
    SFX = "sfx"
    ASR = "asr"
    TRANSCODE = "transcode"
    RENDER_TIMELINE = "render_timeline"


class MediaType(StrEnum):
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    TEXT = "text"
    MASK = "mask"
    TIMELINE = "timeline"


class CommercialUse(StrEnum):
    """Recorded rights fact only. What an ``unknown`` or ``no`` value *blocks* is an undecided policy (D7-D9)."""

    YES = "yes"
    CONDITIONAL = "conditional"
    NO = "no"
    UNKNOWN = "unknown"
