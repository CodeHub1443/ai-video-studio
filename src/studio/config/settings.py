"""Typed application settings.

Construction is PURE with respect to the studio's data: building a settings object validates values
lexically, never creates directories, never touches the network and never imports an engine. (Reading the
small config TOML files is the one filesystem read it performs.) Existence checks live in ``checks.py``.

Source precedence (highest first): init kwargs, ``STUDIO_*`` environment variables (nested delimiter
``__``, e.g. ``STUDIO_PATHS__WORKSPACE_ROOT``), ``studio.<env>.toml``, ``studio.toml``, built-in defaults.

Environments (approved decision 5):
* ``dev``  - enabled.
* ``test`` - isolated: every path must lie inside an explicit ``test_sandbox_root``; no live engines.
* ``prod`` - DISABLED pending a separate approved design; constructing settings for it raises.

The environment comes from the ``env`` init kwarg if given, otherwise ``STUDIO_ENV`` (default ``dev``), is
validated strictly, and the SAME value selects the overlay file and the ``env`` field. A TOML file cannot
set ``env``. Output namespaces are pinned in ``studio.config.namespaces`` and are not configurable.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from enum import StrEnum
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from studio.config.hardware import validate_profile_name
from studio.config.namespaces import INBOX_SUBDIR, STUDIO_OUTPUTS_SUBDIR
from studio.config.paths import (
    PathValidationError,
    is_within,
    overlaps,
    same_path,
    validate_absolute_windows_path,
    validate_segment,
)

DEFAULT_WORKSPACE_ROOT = Path(r"E:\AI_VIDEO_STUDIO")
DEFAULT_LTX_REPO = Path(r"E:\Dev\ltx25-igpu-streaming")
DEFAULT_LTX_MODELS = Path(r"E:\AI-Data\LTX25")
PINNED_AI_DATA_ROOT = Path(
    r"E:\AI-Data"
)  # every model store lives below it; test sandboxes never may
DEFAULT_COMFYUI_PORT = 8188  # the real, user-run ComfyUI; env=test must never be pointed at it

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOG_LEVEL_ALIASES = {"WARN": "WARNING", "FATAL": "CRITICAL"}
PROD_DISABLED_MESSAGE = (
    "env=prod is disabled: production behaviour awaits a separate approved design "
    "(see docs/adr/0008). Use dev or test."
)


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"  # recognised so that it can be refused with a clear message


def parse_environment(raw: object) -> Environment:
    """Strict, case-insensitive parse of an environment name. Raises ``ValueError`` on anything else."""
    if isinstance(raw, Environment):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"environment must be a string, got {type(raw).__name__}")
    try:
        return Environment(raw.strip().lower())
    except ValueError:
        allowed = ", ".join(e.value for e in Environment)
        raise ValueError(f"invalid environment {raw!r}; expected one of: {allowed}") from None


def resolve_environment(init_kwargs: Mapping[str, Any] | None = None) -> Environment:
    """init kwarg ``env`` > ``STUDIO_ENV`` > dev. An empty ``STUDIO_ENV`` is an error, not 'unset'."""
    if init_kwargs and "env" in init_kwargs:
        return parse_environment(init_kwargs["env"])
    raw = os.environ.get("STUDIO_ENV")
    if raw is None:
        return Environment.DEV
    return parse_environment(raw)


class ConfigDirNotFound(FileNotFoundError):
    """No config directory could be located; set STUDIO_CONFIG_DIR."""


def _source_checkout_config_dir() -> Path | None:
    """``<software>/config`` when running from a source checkout; ``None`` when installed as a package.

    A wheel puts this module under site-packages, where ``parents[3]/config`` is meaningless, so the
    location is accepted only if it sits next to ``pyproject.toml`` and contains ``studio.toml``.
    """
    software = Path(__file__).resolve().parents[3]
    candidate = software / "config"
    if (software / "pyproject.toml").is_file() and (candidate / "studio.toml").is_file():
        return candidate
    return None


def config_dir() -> Path:
    """``STUDIO_CONFIG_DIR`` if set (must be absolute), else the source checkout's config folder.

    Raises ``ConfigDirNotFound`` for an installed package with no override.
    """
    override = os.environ.get("STUDIO_CONFIG_DIR")
    if override:
        validate_absolute_windows_path(override)
        return Path(override)
    found = _source_checkout_config_dir()
    if found is None:
        raise ConfigDirNotFound(
            "no config directory: STUDIO_CONFIG_DIR is not set and this is not a source checkout"
        )
    return found


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PathsConfig(_Section):
    """Explicit locations, in three classes (docs/security-model.md):

    * studio-writable roots: projects, cache, logs, data, and the pinned ``outputs\\studio`` subfolder;
    * ``assets_root``: read-only originals. The studio never writes, moves or deletes there;
    * external roots (models, ComfyUI, LTX): read-only to the studio. ComfyUI and LTX themselves write
      only to their pinned namespaces (``studio.config.namespaces``); the studio only reads those.
    """

    workspace_root: Path
    projects_root: Path
    assets_root: Path  # READ-ONLY ORIGINALS
    outputs_root: Path
    cache_root: Path
    logs_root: Path
    data_root: Path  # holds studio.db (ADR-0004)
    inbox_root: (
        Path  # READ-ONLY operator inputs (ADR-0012 b); the studio never writes or deletes there
    )
    models_root: Path  # shared model files (also read by ComfyUI via extra_model_paths.yaml)
    comfyui_root: Path
    comfyui_output_dir: Path
    ltx_repo: Path
    ltx_python: Path
    ltx_models: Path

    @model_validator(mode="before")
    @classmethod
    def _derive_defaults(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        ws = Path(d.setdefault("workspace_root", DEFAULT_WORKSPACE_ROOT))
        for key, rel in (
            ("projects_root", "projects"),
            ("assets_root", "assets"),
            ("outputs_root", "outputs"),
            ("cache_root", "cache"),
            ("logs_root", "logs"),
            ("data_root", "data"),
            ("inbox_root", INBOX_SUBDIR),
            ("models_root", "models"),
            ("comfyui_root", Path("comfyui") / "ComfyUI"),
        ):
            d.setdefault(key, ws / rel)
        d.setdefault("comfyui_output_dir", Path(d["comfyui_root"]) / "output")
        ltx = Path(d.setdefault("ltx_repo", DEFAULT_LTX_REPO))
        d.setdefault("ltx_python", ltx / ".venv" / "Scripts" / "python.exe")
        d.setdefault("ltx_models", DEFAULT_LTX_MODELS)
        return d

    @property
    def database_path(self) -> Path:
        return self.data_root / "studio.db"

    @property
    def software_root(self) -> Path:
        return self.workspace_root / "software"

    @property
    def studio_outputs_dir(self) -> Path:
        """The only location under ``outputs_root`` the studio may write (pinned name)."""
        return self.outputs_root / STUDIO_OUTPUTS_SUBDIR

    @property
    def studio_roots(self) -> dict[str, Path]:
        """Every studio-managed root, for layout validation. Includes read-only ``assets_root``."""
        return {
            "projects_root": self.projects_root,
            "assets_root": self.assets_root,
            "outputs_root": self.outputs_root,
            "cache_root": self.cache_root,
            "logs_root": self.logs_root,
            "data_root": self.data_root,
        }

    @property
    def read_only_originals(self) -> dict[str, Path]:
        return {"assets_root": self.assets_root}

    @property
    def writable_roots(self) -> dict[str, Path]:
        """Where the studio may write (later, under an authorized step). ``outputs_root`` is narrowed."""
        return {
            "projects_root": self.projects_root,
            "studio_outputs_dir": self.studio_outputs_dir,
            "cache_root": self.cache_root,
            "logs_root": self.logs_root,
            "data_root": self.data_root,
        }

    @property
    def external_roots(self) -> dict[str, Path]:
        return {
            "models_root": self.models_root,
            "comfyui_root": self.comfyui_root,
            "ltx_repo": self.ltx_repo,
            "ltx_models": self.ltx_models,
        }

    @property
    def all_paths(self) -> dict[str, Path]:
        return {
            "workspace_root": self.workspace_root,
            **self.studio_roots,
            **self.external_roots,
            "comfyui_output_dir": self.comfyui_output_dir,
            "inbox_root": self.inbox_root,
            "ltx_python": self.ltx_python,
        }

    @model_validator(mode="after")
    def _validate_layout(self) -> Self:
        problems: list[str] = []
        owned, external = self.studio_roots, self.external_roots
        for name, p in self.all_paths.items():
            try:
                validate_absolute_windows_path(p)
            except PathValidationError as exc:
                problems.append(f"{name}: {exc}")
        if problems:  # the structural checks below assume well-formed absolute paths
            raise ValueError("; ".join(problems))
        for name, p in owned.items():
            if not is_within(p, self.workspace_root):
                problems.append(f"{name} must be inside workspace_root: {p}")
            if same_path(p, self.software_root) or is_within(p, self.software_root):
                problems.append(f"{name} must not be inside the software folder: {p}")
        names = list(owned)
        for i, a in enumerate(names):
            for b in names[i + 1 :]:
                if overlaps(owned[a], owned[b]):
                    problems.append(f"studio roots must not nest: {a} vs {b}")
            for ename, ep in external.items():
                if overlaps(owned[a], ep):
                    problems.append(f"{a} must not overlap external root {ename}: {owned[a]}")
        enames = list(external)
        for i, a in enumerate(enames):
            for b in enames[i + 1 :]:
                if overlaps(external[a], external[b]):
                    problems.append(f"external roots must not overlap: {a} vs {b}")
        # The operator inbox is a read-only scope of its own (ADR-0012 b): it may not overlap anything else.
        inbox_others: dict[str, Path] = {
            **owned,
            **external,
            "software_root": self.software_root,
            "ltx_python": self.ltx_python,
            "comfyui_output_dir": self.comfyui_output_dir,
        }
        for oname, other in inbox_others.items():
            if overlaps(self.inbox_root, other):
                problems.append(f"inbox_root must not overlap {oname}: {self.inbox_root}")
        if same_path(self.inbox_root, self.workspace_root) or is_within(
            self.workspace_root, self.inbox_root
        ):
            problems.append(f"inbox_root must not contain workspace_root: {self.inbox_root}")
        if not is_within(self.comfyui_output_dir, self.comfyui_root):
            problems.append("comfyui_output_dir must be inside comfyui_root")
        # ltx_python may live outside ltx_repo (another venv); it may never live in studio-managed
        # roots, and must be python.exe. Being outside ltx_repo is only reported by checks.py.
        if self.ltx_python.name.lower() != "python.exe":
            problems.append(f"ltx_python must point to python.exe: {self.ltx_python}")
        for name, p in owned.items():
            if overlaps(self.ltx_python, p):
                problems.append(
                    f"ltx_python must not be inside studio root {name}: {self.ltx_python}"
                )
        if problems:
            raise ValueError("; ".join(problems))
        return self


class ComfyUIConfig(_Section):
    """Connection details for the externally managed ComfyUI (ADR-0002). The studio never starts it.
    The output namespace is pinned (``studio.config.namespaces``), not configured here."""

    host: str = "127.0.0.1"
    port: int = Field(default=DEFAULT_COMFYUI_PORT, ge=1, le=65535)
    allow_remote: bool = False
    client_id_prefix: str = Field(default="studio", pattern=r"^[a-z0-9_-]+$")
    request_timeout_s: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _loopback_only(self) -> Self:
        if not self.allow_remote and self.host.lower() not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"ComfyUI host {self.host!r} is not loopback; set allow_remote=true to override"
            )
        return self

    @property
    def base_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return "ws://" + self.base_url.removeprefix("http://") + "/ws"


class LtxConfig(_Section):
    """How the unchanged LTX CLI is addressed (ADR-0003). Paths live in PathsConfig; the output
    category and name prefix are pinned (``studio.config.namespaces``), not configured here."""

    render_script: str = "render.py"

    @field_validator("render_script")
    @classmethod
    def _script_segment(cls, v: str) -> str:
        try:
            return validate_segment(v)
        except PathValidationError as exc:
            raise ValueError(f"render_script: {exc}") from None


class FfmpegConfig(_Section):
    """Executable names or absolute paths. Resolved against PATH later by the doctor, not here.
    In env=test they must be absolute paths inside the sandbox (never the real tools)."""

    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"


class BreakerConfig(_Section):
    """Crash-loop breaker thresholds (UD-7): ``k`` counted interrupts within ``window_s`` seconds.

    PROVISIONAL and NOT CALIBRATED (decision I-8). The numbers live ONLY in ``config/studio.toml``
    (``[recovery.breaker]``); there are deliberately no code defaults. While a value is ``None`` the
    consumer must fail closed (treat it as K = 1: any counted interrupt pauses the queue). ``provisional``
    stays true until a calibration run exists.

    Ruling R-8: the values may be set only in the base ``studio.toml`` (or by constructor kwargs).
    A ``STUDIO_RECOVERY*`` environment variable or a ``recovery`` table in an overlay file is a settings
    error (see ``StudioSettings.settings_customise_sources``). Values are strict integers: no float or
    string coercion, and booleans are rejected.
    """

    k: int | None = Field(default=None, strict=True, ge=1)
    window_s: int | None = Field(default=None, strict=True, gt=0)
    provisional: bool = True

    @field_validator("k", "window_s", mode="before")
    @classmethod
    def _not_a_bool(cls, v: object) -> object:
        if isinstance(v, bool):
            raise ValueError("must be an integer, not a boolean")
        return v


class RecoveryConfig(_Section):
    """Recovery settings that belong in configuration, never in the domain (design C.6)."""

    breaker: BreakerConfig = Field(default_factory=BreakerConfig)


_NUMERIC_TEXT = re.compile(r"^\d+(\.\d+)?$")
_INTEGER_TEXT = re.compile(r"[0-9]+")


def _reject_bool_and_text(v: object) -> object:
    """R-47: numbers only. A bool or a non-numeric string is refused. A plain decimal string is accepted
    because an environment variable can only carry text; nan, inf and signs are refused by the field."""
    if isinstance(v, bool):
        raise ValueError("must be a number, not a boolean")
    if isinstance(v, str) and not _NUMERIC_TEXT.match(v.strip()):
        raise ValueError("must be a number")
    return v


class PersistenceConfig(_Section):
    """Persistence settings (design 2.4). PROVISIONAL.

    ``clock_step_tolerance_s``: how far the wall clock may fall behind the last recorded event time before
    the append is refused (fail closed). Ruling R-41: base ``studio.toml`` (or constructor kwargs) only;
    an environment variable or an overlay entry is a settings error.
    """

    clock_step_tolerance_s: float = Field(default=2.0, ge=0.0, le=10.0, allow_inf_nan=False)

    @field_validator("clock_step_tolerance_s", mode="before")
    @classmethod
    def _number(cls, v: object) -> object:
        if isinstance(v, str):
            raise ValueError("must be a number (this setting cannot come from the environment)")
        return _reject_bool_and_text(v)


class CalibrationConfig(_Section):
    """Calibration settings (design 5.3, 5.4). PROVISIONAL.

    ``authorization_ttl_s``: seconds a human authorization stays valid (R-41: base file / kwargs only;
    a strict integer). ``sample_interval_s``: NVML sampling period during a calibration run.
    """

    authorization_ttl_s: int = Field(default=900, strict=True, ge=60, le=3600)
    sample_interval_s: float = Field(default=0.25, ge=0.05, le=2.0, allow_inf_nan=False)

    @field_validator("authorization_ttl_s", mode="before")
    @classmethod
    def _not_a_bool(cls, v: object) -> object:
        if isinstance(v, bool):
            raise ValueError("must be an integer, not a boolean")
        return v

    @field_validator("sample_interval_s", mode="before")
    @classmethod
    def _number(cls, v: object) -> object:
        return _reject_bool_and_text(v)


class IngestConfig(_Section):
    """Ingestion stability check (design 8 step 2). PROVISIONAL."""

    stability_interval_s: float = Field(default=2.0, ge=0.1, le=60.0, allow_inf_nan=False)
    stability_retry_limit: int = Field(default=5, ge=1, le=20)

    @field_validator("stability_interval_s", mode="before")
    @classmethod
    def _number(cls, v: object) -> object:
        return _reject_bool_and_text(v)

    @field_validator("stability_retry_limit", mode="before")
    @classmethod
    def _plain_integer(cls, v: object) -> object:
        """An int, or a string of ASCII digits after strip (an environment variable carries only text).
        Booleans, floats (``5.0`` too), signs and any other text are refused."""
        if isinstance(v, bool):
            raise ValueError("must be an integer, not a boolean")
        if isinstance(v, str):
            text = v.strip()
            if not _INTEGER_TEXT.fullmatch(text):
                raise ValueError("must be a plain integer (digits only)")
            return int(text)
        if isinstance(v, float):
            raise ValueError("must be an integer, not a float")
        return v


_BREAKER_RULE = "recovery.breaker may be set only in the base studio.toml (ruling R-8)"
_BASE_ONLY_RULE = (
    "persistence.clock_step_tolerance_s and calibration.authorization_ttl_s may be set only in the "
    "base studio.toml (ruling R-41)"
)
# R-41: exact upper-case environment names that carry a base-file-only setting (a whole-table JSON form
# included). Other STUDIO_CALIBRATION__* / STUDIO_INGEST__* variables follow normal layering.
_BASE_ONLY_ENV = frozenset(
    {
        "STUDIO_PERSISTENCE",
        "STUDIO_PERSISTENCE__CLOCK_STEP_TOLERANCE_S",
        "STUDIO_CALIBRATION",
        "STUDIO_CALIBRATION__AUTHORIZATION_TTL_S",
    }
)


def _refuse_breaker_in_environment() -> None:
    """R-8: any ``STUDIO_RECOVERY`` / ``STUDIO_RECOVERY__*`` variable is an error. Names only, no values."""
    names = sorted(
        name
        for name in os.environ
        if name.upper() == "STUDIO_RECOVERY" or name.upper().startswith("STUDIO_RECOVERY__")
    )
    if names:
        raise ValueError(
            f"{_BREAKER_RULE}, not by environment variables; remove: {', '.join(names)}"
        )


def _refuse_base_only_in_environment() -> None:
    """R-41: the two base-file-only safety settings cannot come from the environment. Names only."""
    names = sorted(name for name in os.environ if name.upper() in _BASE_ONLY_ENV)
    if names:
        raise ValueError(
            f"{_BASE_ONLY_RULE}, not by environment variables; remove: {', '.join(names)}"
        )


def _refuse_breaker_in_overlay(overlay: Path) -> None:
    """R-8 and R-41: refuse the breaker table, and the two base-file-only keys, in the environment
    overlay file (a missing file is fine)."""
    try:
        text = overlay.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    data = tomllib.loads(text)
    if "recovery" in data:
        raise ValueError(f"{_BREAKER_RULE}, not in the overlay file {overlay.name}")
    if (
        "persistence" in data
    ):  # its only key is base-only; a table would also replace the base table
        raise ValueError(f"{_BASE_ONLY_RULE}, not in the overlay file {overlay.name}")
    section = data.get("calibration")
    if isinstance(section, dict) and "authorization_ttl_s" in section:
        raise ValueError(f"{_BASE_ONLY_RULE}, not in the overlay file {overlay.name}")


class _OverlayToml(TomlConfigSettingsSource):
    """TOML source that refuses ``env`` so a file can never contradict the selected environment, and
    refuses a ``recovery`` table in the overlay (R-8)."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        toml_file: list[Path],
        *,
        overlay: Path | None = None,
    ) -> None:
        self._overlay = overlay
        super().__init__(settings_cls, toml_file=toml_file)

    def __call__(self) -> dict[str, Any]:
        data = super().__call__()
        if "env" in data:
            raise ValueError(
                "'env' cannot be set in a TOML file; use STUDIO_ENV or the env= argument"
            )
        if self._overlay is not None:
            _refuse_breaker_in_overlay(self._overlay)
            self._restore_base_ttl(data)
        return data

    def _restore_base_ttl(self, data: dict[str, Any]) -> None:
        """R-41: the files are merged shallowly, so an overlay ``[calibration]`` table replaces the base
        table and would drop the base ``authorization_ttl_s``. Put the base file's value back (if it sets one).
        No other key is merged."""
        base = self._base_file()
        if base is None:
            return
        try:
            base_data = tomllib.loads(base.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        base_calibration = base_data.get("calibration")
        if isinstance(base_calibration, dict) and "authorization_ttl_s" in base_calibration:
            merged = data.setdefault("calibration", {})
            if isinstance(merged, dict):
                merged["authorization_ttl_s"] = base_calibration["authorization_ttl_s"]

    def _base_file(self) -> Path | None:
        files = self.toml_file_path
        paths = files if isinstance(files, list) else [files]
        for item in paths:
            if isinstance(item, Path) and item != self._overlay:
                return item
        return None


def _init_kwargs(source: PydanticBaseSettingsSource) -> Mapping[str, Any]:
    """The init kwargs of this construction. Relies on pydantic-settings internals (open item U-9)."""
    data = getattr(source, "init_kwargs", None)
    if isinstance(data, Mapping):
        return data
    try:
        data = source()
    except Exception:  # noqa: BLE001 - fall back to STUDIO_ENV
        return {}
    return data if isinstance(data, Mapping) else {}


class StudioSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="STUDIO_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    env: Environment = Environment.DEV
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    hardware_profile: str = "rtx3050-6gb"
    registry_dir: Path | None = None  # default: <config_dir>/registry
    # Required (and only allowed) when env=test: the explicit allowlisted sandbox every path must be in.
    test_sandbox_root: Path | None = None
    paths: PathsConfig = Field(default_factory=lambda: PathsConfig.model_validate({}))
    comfyui: ComfyUIConfig = Field(default_factory=ComfyUIConfig)
    ltx: LtxConfig = Field(default_factory=LtxConfig)
    ffmpeg: FfmpegConfig = Field(default_factory=FfmpegConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    persistence: PersistenceConfig = Field(default_factory=PersistenceConfig)
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    ingest: IngestConfig = Field(default_factory=IngestConfig)

    @field_validator("env", mode="before")
    @classmethod
    def _parse_env(cls, v: object) -> Environment:
        env = parse_environment(v)
        if env is Environment.PROD:
            raise ValueError(PROD_DISABLED_MESSAGE)
        return env

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, v: object) -> object:
        if isinstance(v, str):
            level = v.strip().upper()
            return _LOG_LEVEL_ALIASES.get(level, level)
        return v

    @field_validator("hardware_profile")
    @classmethod
    def _profile_name(cls, v: str) -> str:
        return validate_profile_name(v)

    @field_validator("registry_dir", "test_sandbox_root")
    @classmethod
    def _absolute(cls, v: Path | None) -> Path | None:
        if v is not None:
            try:
                validate_absolute_windows_path(v)
            except PathValidationError as exc:
                raise ValueError(str(exc)) from None
        return v

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Same resolution as the ``env`` field: an ``env=`` kwarg selects the overlay too.
        env_name = resolve_environment(
            _init_kwargs(init_settings)
        ).value  # validated file-name part
        try:
            cfg: Path | None = config_dir()
        except ConfigDirNotFound:
            cfg = None  # installed package without STUDIO_CONFIG_DIR: built-in defaults only
        files = [] if cfg is None else [cfg / "studio.toml", cfg / f"studio.{env_name}.toml"]
        _refuse_breaker_in_environment()
        _refuse_base_only_in_environment()
        toml = _OverlayToml(
            settings_cls, toml_file=files, overlay=files[1] if files else None
        )  # later file wins; missing files are skipped
        return (init_settings, env_settings, toml)

    @model_validator(mode="after")
    def _environment_rules(self) -> Self:
        problems: list[str] = []
        if self.env is Environment.TEST:
            problems = _test_isolation_problems(self)
        elif self.test_sandbox_root is not None:
            problems = ["test_sandbox_root is only valid when env=test"]
        if problems:
            raise ValueError(f"env={self.env.value}: " + "; ".join(problems))
        return self

    @property
    def allows_live_engines(self) -> bool:
        """False in ``test``: adapters (M2+) must refuse to contact ComfyUI/LTX/NVML when this is False."""
        return self.env is not Environment.TEST

    @property
    def config_dir(self) -> Path:
        return config_dir()

    @property
    def effective_registry_dir(self) -> Path:
        return self.registry_dir if self.registry_dir is not None else config_dir() / "registry"

    @property
    def access_policy(self) -> Any:
        """``studio.config.scopes.AccessPolicy`` for these settings (imported lazily: no import cycle)."""
        from studio.config.scopes import build_access_policy

        return build_access_policy(self.paths)


def _checkout_base_file() -> Path | None:
    """``<software>/config/studio.toml`` of the source checkout, located WITHOUT ``STUDIO_CONFIG_DIR``.

    ``None`` for an installed package (no ``pyproject.toml`` next to the source tree). The file itself may
    be missing; the caller decides what that means.
    """
    software = Path(__file__).resolve().parents[3]
    if (software / "pyproject.toml").is_file():
        return software / "config" / "studio.toml"
    return None


def _read_base_roots(base: Path) -> tuple[dict[str, Path], str | None]:
    """The ``[paths]`` locations of one base file, plus a problem text if the file is unusable.

    A file that does not exist contributes nothing (the built-in defaults are protected anyway). A file
    that exists but cannot be read, parsed or validated fails closed.
    """
    try:
        text = base.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return {}, f"cannot read the base configuration {base} to protect its real roots: {exc}"
    try:
        table = tomllib.loads(text).get("paths", {})
        if not isinstance(table, dict):
            raise ValueError("'paths' must be a table")
        paths = PathsConfig.model_validate(table)
    except ValueError as exc:  # TOMLDecodeError and pydantic ValidationError are ValueErrors
        return {}, f"invalid base configuration {base}; cannot protect its real roots: {exc}"
    return dict(paths.all_paths), None


def _base_config_roots() -> tuple[dict[str, Path], str | None]:
    """Every path of the BASE configuration, labelled by origin, plus a problem text if one is unusable.

    Two base files can define real locations, and BOTH are protected: the source checkout's
    ``config/studio.toml`` (found independently of any variable, label ``checkout-configured``) and the
    ``studio.toml`` of the directory ``config_dir()`` selects when ``STUDIO_CONFIG_DIR`` points elsewhere
    (label ``base-configured``). So pointing the variable at another directory can add protection but can
    never remove the checkout's. No overlay, no ``STUDIO_*`` path variable and no init kwarg can influence
    this: a test must not be able to shrink the set of real locations it is protected from. A file that
    exists but cannot be read, parsed or validated fails closed.
    """
    files: list[tuple[str, Path]] = []
    problems: list[str] = []
    checkout = _checkout_base_file()
    if checkout is not None:
        files.append(("checkout-configured", checkout))
    try:
        selected: Path | None = config_dir()
    except ConfigDirNotFound:
        selected = None
    except Exception as exc:  # noqa: BLE001 - fail closed on any configuration-directory problem
        selected = None
        problems.append(f"cannot locate the base configuration to protect its real roots: {exc}")
    if selected is not None:
        base = selected / "studio.toml"
        if checkout is None or not same_path(base, checkout):
            files.append(("base-configured", base))
    roots: dict[str, Path] = {}
    for label, file in files:
        found, problem = _read_base_roots(file)
        if problem is not None:
            problems.append(problem)
        for name, path in found.items():
            roots[f"{label} paths.{name}"] = path
    return roots, ("; ".join(problems) if problems else None)


def _protected_real_roots() -> tuple[dict[str, Path], str | None]:
    """Locations an env=test sandbox may never overlap: the built-in real locations, the pinned
    AI-Data root (drive E) and every path of the base configuration files. The second item is a
    fail-closed problem text."""
    protected: dict[str, Path] = {
        "real workspace": DEFAULT_WORKSPACE_ROOT,
        "protected LTX repository": DEFAULT_LTX_REPO,
        "real LTX weights": DEFAULT_LTX_MODELS,
        "pinned AI-Data root": PINNED_AI_DATA_ROOT,
    }
    base, problem = _base_config_roots()
    protected.update(base)
    return protected, problem


def _test_isolation_problems(s: StudioSettings) -> list[str]:
    """env=test: every location must be inside the explicit sandbox allowlist.

    Lexical, so a link inside the sandbox is not detected here; ``guard.authorize`` and
    ``check_environment`` cover that. Nothing proves the sandbox is a temporary directory (open item U-6).
    """
    sandbox = s.test_sandbox_root
    if sandbox is None:
        return ["test_sandbox_root is required (explicit allowlisted sandbox for all test paths)"]
    problems: list[str] = []
    if len(PureWindowsPath(str(sandbox)).parts) < 3:
        problems.append(
            f"test_sandbox_root must be at least two levels below the drive root: {sandbox}"
        )
    protected, protect_problem = _protected_real_roots()
    if protect_problem is not None:
        problems.append(protect_problem)
    for label, real in protected.items():
        if overlaps(sandbox, real):
            problems.append(f"test_sandbox_root overlaps the {label}")
    for pname, p in s.paths.all_paths.items():
        if not is_within(p, sandbox):
            problems.append(f"paths.{pname} must be inside test_sandbox_root: {p}")
    for tool in ("ffmpeg", "ffprobe"):
        value = getattr(s.ffmpeg, tool)
        if not PureWindowsPath(value).drive:
            problems.append(
                f"ffmpeg.{tool} must be an absolute path inside the sandbox (a bare name resolves "
                "to the real tool via PATH)"
            )
        elif not is_within(value, sandbox):
            problems.append(f"ffmpeg.{tool} must be inside test_sandbox_root: {value}")
    if s.comfyui.port == DEFAULT_COMFYUI_PORT:
        problems.append(f"comfyui.port must not be the real ComfyUI port {DEFAULT_COMFYUI_PORT}")
    if s.comfyui.allow_remote:
        problems.append("comfyui.allow_remote must be false")
    return problems


@lru_cache(maxsize=1)
def get_settings() -> StudioSettings:
    """Cached settings for application code. Tests should construct ``StudioSettings`` directly.

    The cache does not notice later changes to environment variables; call ``get_settings.cache_clear()``.
    """
    return StudioSettings()
