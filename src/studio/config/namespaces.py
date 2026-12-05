"""Approved output namespaces, PINNED as code constants.

These values are deliberately not configuration: a settings file, an environment variable or an overlay
must not be able to broaden what an engine may write or move the studio's output area. Changing one is a
code change that needs an approved decision (see docs/adr/0008 and 0009).

They restate ADR-0003 (LTX) and ADR-0002 (ComfyUI). They have NOT been checked against what
``render.py`` or ComfyUI really write (open item U-4).
"""

from __future__ import annotations

from typing import Final

# Studio-owned: the only part of outputs_root the studio may write.
STUDIO_OUTPUTS_SUBDIR: Final = "studio"

# ComfyUI writes below <comfyui_output_dir>/studio/ (per-attempt layout studio/<project>/<job>/<attempt>).
COMFYUI_OUTPUT_SUBDIR: Final = "studio"

# LTX writes <ltx_repo>/videos/studio/** and <ltx_repo>/{latents,logs,previews}/studio-* only.
LTX_VIDEOS_FOLDER: Final = "videos"
LTX_STUDIO_CATEGORY: Final = "studio"
LTX_PREFIXED_FOLDERS: Final = ("latents", "logs", "previews")
LTX_NAME_PREFIX: Final = "studio-"

# Protected LTX folders: no actor may read, write, delete or move from them (ADR-0003; import of the
# protected perfume files is the undecided D11).
LTX_PROTECTED_FOLDERS: Final = ("episodes", "prompts")

# --- M0.4 I-7 (ADR-0012 a): engine input and scratch locations below cache_root -------------------------
# Handoff (studio-owned, the engine may READ): <cache_root>\handoff\<engine>\<job_id>\a<n>\ (prompt.txt).
HANDOFF_SUBDIR: Final = "handoff"

# Engine scratch (engine-owned): <cache_root>\engine-scratch\<engine>\ with
#   runs\<job_id>\a<n>\temp\                    per attempt (TEMP, TMP); a calibration run uses <run_id>\c1\
#   persistent\{hf,torch,xdg,cuda,triton}\      per engine, kept between runs
ENGINE_SCRATCH_SUBDIR: Final = "engine-scratch"
ENGINE_SCRATCH_RUNS: Final = "runs"
ENGINE_SCRATCH_TEMP: Final = "temp"
ENGINE_SCRATCH_PERSISTENT: Final = "persistent"
ENGINE_SCRATCH_CACHES: Final = ("hf", "torch", "xdg", "cuda", "triton")

# The operator inbox folder name below workspace_root (the root itself is PathsConfig.inbox_root).
INBOX_SUBDIR: Final = "inbox"

# LTX version read scopes (ADR-0012 e): the only LTX repository paths the studio may READ. No git process
# ever runs there. Listing the ``stream`` folder itself is a directory read outside every scope.
LTX_GIT_FOLDER: Final = ".git"
LTX_GIT_HEAD: Final = "HEAD"
LTX_GIT_PACKED_REFS: Final = "packed-refs"
LTX_GIT_BRANCH_REFS: Final = ("refs", "heads")
LTX_RENDER_SCRIPT: Final = "render.py"
LTX_STREAM_FOLDER: Final = "stream"
LTX_SOURCE_SUFFIX: Final = ".py"
