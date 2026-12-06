"""B-40: PathsConfig.inbox_root and the M0.4 settings (persistence, calibration, ingest), rulings R-41, R-47.

Only ``tmp_path`` is written; Windows paths such as ``E:\\x`` are used lexically and never touched.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from studio.config.settings import (
    CalibrationConfig,
    IngestConfig,
    PathsConfig,
    PersistenceConfig,
    StudioSettings,
)

REAL_CONFIG = Path(__file__).resolve().parents[2] / "config"


def make(**kwargs: Any) -> StudioSettings:
    return StudioSettings(**kwargs)


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "cfg"
    d.mkdir()
    monkeypatch.setenv("STUDIO_CONFIG_DIR", str(d))
    return d


# --- defaults and the shipped file -----------------------------------------------------------------------


def test_defaults_are_the_provisional_values():
    assert PersistenceConfig().clock_step_tolerance_s == 2.0
    c = CalibrationConfig()
    assert (c.authorization_ttl_s, c.sample_interval_s) == (900, 0.25)
    i = IngestConfig()
    assert (i.stability_interval_s, i.stability_retry_limit) == (2.0, 5)


def test_the_shipped_studio_toml_loads_the_same_values(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("STUDIO_CONFIG_DIR", str(REAL_CONFIG))
    s = make(env="dev")
    assert s.persistence == PersistenceConfig()
    assert s.calibration == CalibrationConfig()
    assert s.ingest == IngestConfig()


def test_the_shipped_studio_toml_marks_the_new_values_provisional_and_the_r41_keys_base_only():
    text = (REAL_CONFIG / "studio.toml").read_text(encoding="utf-8")
    section = text[text.index("# --- M0.4 settings") :]
    assert "PROVISIONAL" in section and "R-41" in section


def test_the_shipped_test_overlay_sets_no_r41_key():
    text = (REAL_CONFIG / "studio.test.toml").read_text(encoding="utf-8")
    assert "clock_step_tolerance_s =" not in text and "authorization_ttl_s =" not in text


# --- validators --------------------------------------------------------------------------------------------

FLOATS = [
    (PersistenceConfig, "clock_step_tolerance_s", 0.0, 10.0),
    (CalibrationConfig, "sample_interval_s", 0.05, 2.0),
    (IngestConfig, "stability_interval_s", 0.1, 60.0),
]
INTS = [
    (CalibrationConfig, "authorization_ttl_s", 60, 3600),
    (IngestConfig, "stability_retry_limit", 1, 20),
]


@pytest.mark.parametrize("model, field, lo, hi", FLOATS)
def test_float_settings_accept_their_bounds_and_integers(
    model: Any, field: str, lo: float, hi: float
):
    assert getattr(model(**{field: lo}), field) == lo
    assert getattr(model(**{field: hi}), field) == hi
    mid = int(lo + 1) if lo + 1 <= hi else lo
    assert getattr(model(**{field: mid}), field) == float(mid)  # R-47: a TOML integer is a number


@pytest.mark.parametrize("model, field, lo, hi", FLOATS)
@pytest.mark.parametrize(
    "bad_kind", ["below", "above", "bool", "text", "nan", "inf", "-inf", "none", "list"]
)
def test_float_settings_reject_out_of_range_and_non_numbers(
    model: Any, field: str, lo: float, hi: float, bad_kind: str
):
    bad: dict[str, Any] = {
        "below": lo - 0.01,
        "above": hi + 0.01,
        "bool": True,
        "text": "fast",
        "nan": float("nan"),
        "inf": float("inf"),
        "-inf": float("-inf"),
        "none": None,
        "list": [1],
    }
    with pytest.raises(ValidationError):
        model(**{field: bad[bad_kind]})


@pytest.mark.parametrize("model, field, lo, hi", INTS)
def test_int_settings_accept_their_bounds(model: Any, field: str, lo: int, hi: int):
    assert getattr(model(**{field: lo}), field) == lo
    assert getattr(model(**{field: hi}), field) == hi


@pytest.mark.parametrize("model, field, lo, hi", INTS)
@pytest.mark.parametrize("bad_kind", ["below", "above", "bool", "fraction", "none"])
def test_int_settings_reject_out_of_range_booleans_and_fractions(
    model: Any, field: str, lo: int, hi: int, bad_kind: str
):
    bad: dict[str, Any] = {
        "below": lo - 1,
        "above": hi + 1,
        "bool": True,
        "fraction": lo + 0.5,
        "none": None,
    }
    with pytest.raises(ValidationError):
        model(**{field: bad[bad_kind]})


def test_the_ttl_is_a_strict_integer_but_the_retry_limit_may_arrive_as_text():
    with pytest.raises(ValidationError):
        CalibrationConfig(authorization_ttl_s="900")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        CalibrationConfig(authorization_ttl_s=900.0)  # type: ignore[arg-type]
    assert IngestConfig(stability_retry_limit="7").stability_retry_limit == 7  # type: ignore[arg-type]


def test_the_clock_tolerance_cannot_be_text_but_the_other_floats_accept_plain_decimals():
    with pytest.raises(ValidationError):
        PersistenceConfig(clock_step_tolerance_s="2.0")  # type: ignore[arg-type]
    assert CalibrationConfig(sample_interval_s="0.5").sample_interval_s == 0.5  # type: ignore[arg-type]
    for bad in ("-1", "1e3", "0x10", " ", "", "nan", "inf", "1,5"):
        with pytest.raises(ValidationError):
            CalibrationConfig(sample_interval_s=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("model", [PersistenceConfig, CalibrationConfig, IngestConfig])
def test_sections_reject_unknown_keys_and_are_frozen(model: Any):
    with pytest.raises(ValidationError):
        model(surprise=1)
    with pytest.raises(ValidationError):
        model().__setattr__("surprise", 1)


# --- layering and R-41 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "STUDIO_PERSISTENCE__CLOCK_STEP_TOLERANCE_S",
        "STUDIO_PERSISTENCE",
        "STUDIO_CALIBRATION__AUTHORIZATION_TTL_S",
        "STUDIO_CALIBRATION",
        "studio_calibration__authorization_ttl_s",
    ],
)
def test_r41_environment_overrides_of_the_safety_settings_are_refused(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, name: str
):
    monkeypatch.setenv(name, "99917")
    with pytest.raises(ValueError, match="R-41") as info:
        make(env="dev")
    assert name.upper() in str(info.value)  # Windows upper-cases variable names
    assert "99917" not in str(info.value)  # names only


def test_r41_applies_in_env_test_too(cfg: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("STUDIO_PERSISTENCE__CLOCK_STEP_TOLERANCE_S", "5")
    with pytest.raises(ValueError, match="R-41"):
        make(env="test", test_sandbox_root=tmp_path / "sb")


@pytest.mark.parametrize(
    "overlay",
    [
        "[persistence]\nclock_step_tolerance_s = 9\n",
        "[calibration]\nauthorization_ttl_s = 3000\n",
        "[calibration]\nsample_interval_s = 0.5\nauthorization_ttl_s = 3000\n",
    ],
)
def test_r41_the_two_keys_in_the_overlay_file_are_refused(cfg: Path, overlay: str):
    (cfg / "studio.dev.toml").write_text(overlay, encoding="utf-8")
    with pytest.raises(ValueError, match=r"R-41.*overlay file studio\.dev\.toml"):
        make(env="dev")


def test_r41_other_keys_may_be_set_in_the_overlay_and_the_environment(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
):
    (cfg / "studio.toml").write_text("[calibration]\nauthorization_ttl_s = 120\n", encoding="utf-8")
    (cfg / "studio.dev.toml").write_text(
        "[calibration]\nsample_interval_s = 0.5\n[ingest]\nstability_retry_limit = 9\n",
        encoding="utf-8",
    )
    s = make(env="dev")
    assert (s.calibration.sample_interval_s, s.ingest.stability_retry_limit) == (0.5, 9)
    assert s.calibration.authorization_ttl_s == 120
    monkeypatch.setenv("STUDIO_CALIBRATION__SAMPLE_INTERVAL_S", "1.5")
    monkeypatch.setenv("STUDIO_INGEST__STABILITY_INTERVAL_S", "3")
    monkeypatch.setenv("STUDIO_INGEST__STABILITY_RETRY_LIMIT", "11")
    s = make(env="dev")
    assert s.calibration.sample_interval_s == 1.5
    assert (s.ingest.stability_interval_s, s.ingest.stability_retry_limit) == (3.0, 11)
    assert s.calibration.authorization_ttl_s == 120


def test_r41_an_overlay_calibration_table_keeps_the_base_ttl(cfg: Path):
    (cfg / "studio.toml").write_text("[calibration]\nauthorization_ttl_s = 120\n", encoding="utf-8")
    (cfg / "studio.dev.toml").write_text("[calibration]\n", encoding="utf-8")
    assert make(env="dev").calibration.authorization_ttl_s == 120


def test_r41_an_overlay_calibration_table_leaves_the_code_default_when_the_base_sets_no_ttl(
    cfg: Path,
):
    (cfg / "studio.toml").write_text("[calibration]\nsample_interval_s = 0.3\n", encoding="utf-8")
    (cfg / "studio.dev.toml").write_text(
        "[calibration]\nsample_interval_s = 0.5\n", encoding="utf-8"
    )
    s = make(env="dev")
    assert (s.calibration.authorization_ttl_s, s.calibration.sample_interval_s) == (900, 0.5)


@pytest.mark.parametrize("overlay", ["[persistence]\n", "[persistence]\nsurprise = 1\n"])
def test_r41_any_persistence_table_in_the_overlay_is_refused(cfg: Path, overlay: str):
    (cfg / "studio.toml").write_text(
        "[persistence]\nclock_step_tolerance_s = 5\n", encoding="utf-8"
    )
    (cfg / "studio.dev.toml").write_text(overlay, encoding="utf-8")
    with pytest.raises(ValueError, match=r"R-41.*overlay file studio\.dev\.toml"):
        make(env="dev")


@pytest.mark.parametrize("good, expected", [(5, 5), ("7", 7), (" 12 ", 12), ("007", 7)])
def test_the_retry_limit_accepts_an_int_or_digit_text(good: Any, expected: int):
    assert IngestConfig(stability_retry_limit=good).stability_retry_limit == expected


@pytest.mark.parametrize(
    "bad",
    [True, False, 5.0, 5.5, "+5", "-5", "5.0", "5e0", "", " ", "0x5", "５", "five", None],
)
def test_the_retry_limit_refuses_bool_float_signed_and_non_digit_text(bad: Any):
    with pytest.raises(ValidationError):
        IngestConfig(stability_retry_limit=bad)


def test_the_retry_limit_refuses_a_toml_float(cfg: Path):
    (cfg / "studio.toml").write_text("[ingest]\nstability_retry_limit = 5.0\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        make(env="dev")


def test_r41_keys_come_from_the_base_file_or_kwargs(cfg: Path):
    (cfg / "studio.toml").write_text(
        "[persistence]\nclock_step_tolerance_s = 4\n[calibration]\nauthorization_ttl_s = 120\n",
        encoding="utf-8",
    )
    s = make(env="dev")
    assert (s.persistence.clock_step_tolerance_s, s.calibration.authorization_ttl_s) == (4.0, 120)
    s = make(
        env="dev",
        persistence={"clock_step_tolerance_s": 1},
        calibration={"authorization_ttl_s": 300},
    )
    assert (s.persistence.clock_step_tolerance_s, s.calibration.authorization_ttl_s) == (1.0, 300)


def test_out_of_range_values_in_the_base_file_are_refused(cfg: Path):
    (cfg / "studio.toml").write_text("[calibration]\nauthorization_ttl_s = 5\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        make(env="dev")


# --- inbox_root -----------------------------------------------------------------------------------------


def test_inbox_root_defaults_below_the_workspace():
    assert PathsConfig.model_validate({}).inbox_root == Path(r"E:\AI_VIDEO_STUDIO\inbox")
    p = PathsConfig.model_validate({"workspace_root": r"D:\W"})
    assert p.inbox_root == Path(r"D:\W\inbox")
    assert "inbox_root" in p.all_paths
    assert "inbox_root" not in p.studio_roots and "inbox_root" not in p.writable_roots
    assert "inbox_root" not in p.external_roots


def test_inbox_root_may_be_configured_outside_the_workspace():
    p = PathsConfig.model_validate({"inbox_root": r"D:\Hand\in"})
    assert p.inbox_root == Path(r"D:\Hand\in")


@pytest.mark.parametrize(
    "bad",
    [
        r"E:\AI_VIDEO_STUDIO\projects",
        r"E:\AI_VIDEO_STUDIO\projects\sub",
        r"E:\AI_VIDEO_STUDIO\assets\i",
        r"E:\AI_VIDEO_STUDIO\outputs",
        r"E:\AI_VIDEO_STUDIO\outputs\studio\i",
        r"E:\AI_VIDEO_STUDIO\cache\handoff",
        r"E:\AI_VIDEO_STUDIO\logs",
        r"E:\AI_VIDEO_STUDIO\data\i",
        r"E:\AI_VIDEO_STUDIO\models\i",
        r"E:\AI_VIDEO_STUDIO\comfyui",
        r"E:\AI_VIDEO_STUDIO\comfyui\ComfyUI\input",
        r"E:\AI_VIDEO_STUDIO\comfyui\ComfyUI\output\studio",
        r"E:\AI_VIDEO_STUDIO\software",
        r"E:\AI_VIDEO_STUDIO\software\i",
        r"E:\Dev\ltx25-igpu-streaming",
        r"E:\Dev\ltx25-igpu-streaming\prompts",
        r"E:\Dev\ltx25-igpu-streaming\.venv\Scripts",
        r"E:\AI-Data\LTX25",
        r"E:\AI-Data\LTX25\i",
        r"E:\AI_VIDEO_STUDIO",
        r"E:\\",
        r"E:\AI_VIDEO_STUDIO\..\x",
        r"inbox",
    ],
)
def test_an_inbox_root_that_overlaps_something_else_is_rejected(bad: str):
    with pytest.raises(ValueError):
        PathsConfig.model_validate({"inbox_root": bad})


def test_an_inbox_inside_the_pinned_ai_data_root_is_not_a_model_folder_overlap():
    PathsConfig.model_validate(
        {"inbox_root": r"E:\AI-Data\other"}
    )  # not one of the configured roots


def test_env_test_requires_the_inbox_inside_the_sandbox(tmp_path: Path):
    sb = tmp_path / "sandbox"
    base: dict[str, Any] = {
        "env": "test",
        "test_sandbox_root": sb,
        "paths": {
            "workspace_root": sb / "ws",
            "ltx_repo": sb / "ltx",
            "ltx_models": sb / "ltx_models",
        },
        "comfyui": {"port": 18188},
        "ffmpeg": {
            "ffmpeg": str(sb / "bin" / "ffmpeg.exe"),
            "ffprobe": str(sb / "bin" / "ffprobe.exe"),
        },
    }
    ok = make(**base)
    assert ok.paths.inbox_root == sb / "ws" / "inbox"
    base["paths"] = {**base["paths"], "inbox_root": tmp_path / "outside"}
    with pytest.raises(ValueError, match="paths.inbox_root must be inside test_sandbox_root"):
        make(**base)
    base["paths"] = {**base["paths"], "inbox_root": sb / "ltx"}  # overlaps the engine tree
    with pytest.raises(ValueError, match="inbox_root must not overlap"):
        make(**base)
