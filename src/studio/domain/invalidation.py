"""Approval invalidation (UD-3, design D.2): which changes make which recorded approvals stale. Pure."""

from __future__ import annotations

from enum import StrEnum


class ChangeKind(StrEnum):
    """One row of the invalidation matrix, in the order of the design's table (D.2)."""

    # rows 1-10: creative identity
    OPERATION = "operation"
    CAPABILITY = "capability"
    PROMPT = "prompt"
    NEGATIVE_PROMPT = "negative_prompt"
    SEED = "seed"
    RESOLUTION = "resolution"  # width/height not declared adaptable
    FPS = "fps"
    DURATION = "duration"  # not declared adaptable
    CREATIVE_PARAMETERS = "creative_parameters"
    INPUT_CONTENT = "input_content"
    # row 11: execution, including declared-adaptable width, height and duration
    EXECUTION_PARAMETERS = "execution_parameters"
    # rows 12-14: environment
    MODEL_DIGEST = "model_digest"
    TEMPLATE_DIGEST = "template_digest"
    ENGINE_VERSION = "engine_version"
    # row 15: infrastructure
    RECOVERY_POLICY = "recovery_policy"
    # rows 16-20: continuity, assets and slots
    UPSTREAM_BINDING = "upstream_binding_changed"
    VERSION_RETIRED = "version_retired"
    VERSION_CORRUPT = "version_corrupt"
    SLOT_DEFINITION = "slot_definition"
    SLOT_RETIRED = "slot_retired"
