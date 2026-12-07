"""Resolved workflow templates (ADR-0012 g): schema, file check, shipped data and fingerprint."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from studio.domain.fingerprint import (
    EngineComponent,
    Fingerprint,
    FingerprintKind,
    compute_fingerprint,
    compute_task_fingerprint,
)
from studio.registry import BindingSpec, Registry, load_registry
from studio.registry.schema import ResolvedTemplateRef, TemplateRef
from studio.registry.templates import check_templates, load_template

REPO = Path(__file__).resolve().parents[2]
SHIPPED = REPO / "config" / "registry"
T2I = "comfyui.z_image_turbo.t2i"
TEMPLATE_PATH = "workflows/comfyui/z_image_turbo_t2i.api.json"
TEMPLATE_SHA = "a3746d3df5e3c01b692e143aa9623607e207cabc719e13a715f4f49db1c5ce59"
SIZE = {"min_width": 64, "max_width": 64, "min_height": 32, "max_height": 32}

GRAPH: dict[str, Any] = {
    "1": {"class_type": "Encode", "inputs": {"text": "a"}},
    "2": {"class_type": "Sample", "inputs": {"seed": 1}},
    "3": {"class_type": "Save", "inputs": {"filename_prefix": "x"}},
}
PATCH: dict[str, Any] = {
    "prompt": {"node": "1", "input": "text"},
    "seed": {"node": "2", "input": "seed"},
    "save_prefix": {"node": "3", "input": "filename_prefix"},
}


def template(**over: Any) -> dict[str, Any]:
    return {
        "status": "resolved",
        "path": "workflows/t.api.json",
        "sha256": "0" * 64,
        "patch": PATCH,
        "output": {"width": 64, "height": 32},
        **over,
    }


def write_template(root: Path, content: bytes) -> str:
    target = root / "workflows" / "t.api.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def resolved(**over: Any) -> ResolvedTemplateRef:
    return ResolvedTemplateRef.model_validate(template(**over))


@pytest.fixture(scope="module")
def shipped() -> Registry:
    return load_registry(SHIPPED)


def shipped_ref(registry: Registry) -> ResolvedTemplateRef:
    ref = registry.bindings[T2I].template
    assert isinstance(ref, ResolvedTemplateRef)
    return ref


# --- schema -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("data", [{"status": "unresolved"}, {"hint": "later"}, {}])
def test_unresolved_form_still_parses(specs: Any, data: dict[str, Any]):
    b = BindingSpec.model_validate(specs.binding(template=data))
    assert isinstance(b.template, TemplateRef)


def test_resolved_form_parses_and_is_immutable(specs: Any):
    b = BindingSpec.model_validate(specs.binding(template=template(), constraints=SIZE))
    assert isinstance(b.template, ResolvedTemplateRef)
    assert [role for role, _ in b.template.patch.targets()] == ["prompt", "seed", "save_prefix"]
    with pytest.raises(ValidationError):
        b.template.patch.seed.node = "9"


@pytest.mark.parametrize(
    "over",
    [
        {"patch": {**PATCH, "width": {"node": "1", "input": "w"}}},
        {"patch": {}},
        {"patch": {k: v for k, v in PATCH.items() if k != "seed"}},
        {"patch": {**PATCH, "seed": PATCH["prompt"]}},
        {"patch": {**PATCH, "seed": {"node": "", "input": "seed"}}},
        {"patch": {**PATCH, "seed": {"node": "2", "input": ""}}},
        {"sha256": "0" * 63},
        {"sha256": "A" * 64},
        {"sha256": None},
        {"path": "/workflows/t.api.json"},
        {"path": "E:/workflows/t.api.json"},
        {"path": "workflows/../t.api.json"},
        {"path": "workflows\\t.api.json"},
        {"path": "other/t.api.json"},
        {"path": "workflows/t.json"},
        {"output": {"width": 0, "height": 32}},
        {"output": {"width": "64", "height": 32}},
        {"hint": "not part of the resolved form"},
        {"status": "other"},
    ],
)
def test_invalid_resolved_declarations_are_refused(specs: Any, over: dict[str, Any]):
    with pytest.raises(ValidationError):
        BindingSpec.model_validate(specs.binding(template=template(**over), constraints=SIZE))


@pytest.mark.parametrize(
    "constraints",
    [{}, {**SIZE, "max_width": 128}, {**SIZE, "min_height": None}],
)
def test_constraints_must_fix_the_template_size(specs: Any, constraints: dict[str, Any]):
    with pytest.raises(ValidationError, match="fixed size"):
        BindingSpec.model_validate(specs.binding(template=template(), constraints=constraints))


def test_only_an_unresolved_template_warns(specs: Any, reg_root: Path):
    specs.write(
        reg_root,
        bindings=[
            specs.binding(id="eng.open", template={"status": "unresolved"}),
            specs.binding(id="eng.done", template=template(), constraints=SIZE),
        ],
    )
    warned = [
        i.subject for i in load_registry(reg_root).warnings if i.code == "template_unresolved"
    ]
    assert warned == ["eng.open"]


# --- file check -------------------------------------------------------------------------------------


def test_matching_file_loads(tmp_path: Path):
    digest = write_template(tmp_path, json.dumps(GRAPH).encode())
    assert load_template(resolved(sha256=digest), tmp_path) == GRAPH


def test_missing_file_is_refused(tmp_path: Path):
    with pytest.raises(ValueError, match="template_missing"):
        load_template(resolved(), tmp_path)


def test_digest_mismatch_is_refused(tmp_path: Path):
    digest = write_template(tmp_path, json.dumps(GRAPH).encode())
    write_template(tmp_path, json.dumps(GRAPH, indent=1).encode())
    with pytest.raises(ValueError, match="template_digest"):
        load_template(resolved(sha256=digest), tmp_path)


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"{", "template_json"),
        (b'{"1": 1, "1": 2}', "template_json"),
        (b"\xff", "template_json"),
        (b"[]", "template_format"),
        (b"{}", "template_format"),
        (b'{"nodes": [], "links": [], "last_node_id": 3}', "template_format"),
        (b'{"1": {"inputs": {}}}', "template_format"),
        (b'{"1": {"class_type": "A", "inputs": []}}', "template_format"),
    ],
)
def test_non_api_content_is_refused(tmp_path: Path, content: bytes, code: str):
    digest = write_template(tmp_path, content)
    with pytest.raises(ValueError, match=code):
        load_template(resolved(sha256=digest), tmp_path)


@pytest.mark.parametrize(
    ("target", "code"),
    [
        ({"node": "9", "input": "seed"}, "template_node"),
        ({"node": "2", "input": "noise_seed"}, "template_input"),
    ],
)
def test_missing_patch_target_is_refused(
    tmp_path: Path, specs: Any, reg_root: Path, target: dict[str, str], code: str
):
    digest = write_template(tmp_path, json.dumps(GRAPH).encode())
    ref = template(sha256=digest, patch={**PATCH, "seed": target})
    specs.write(reg_root, bindings=[specs.binding(template=ref, constraints=SIZE)])
    issues = check_templates(load_registry(reg_root), tmp_path)
    assert [(i.severity, i.code, i.subject) for i in issues] == [("error", code, "eng.b1")]


# --- shipped data -----------------------------------------------------------------------------------


def test_the_shipped_template_checks_out(shipped: Registry):
    assert check_templates(shipped, REPO) == []
    ref = shipped_ref(shipped)
    assert (ref.path, ref.sha256) == (TEMPLATE_PATH, TEMPLATE_SHA)
    assert {role: (t.node, t.input) for role, t in ref.patch.targets()} == {
        "prompt": ("43", "text"),
        "seed": ("73", "seed"),
        "save_prefix": ("31", "filename_prefix"),
    }
    graph = load_template(ref, REPO)
    assert graph["32"]["inputs"] == {
        "orientation": False,
        "ratio": "3:2  (photo)",
        "size": "small",
        "batch_size": 1,
    }


def test_the_shipped_t2i_size_is_fixed(shipped: Registry):
    constraints = shipped.bindings[T2I].constraints
    assert constraints.size_violations(832, 1248) == ()
    for width, height in [(1248, 832), (816, 1248), (832, 1264), (1024, 1024)]:
        assert constraints.size_violations(width, height), (width, height)


def test_every_shipped_binding_loads_and_ltx_t2v_is_24_fps(shipped: Registry):
    assert len(shipped.bindings) == 4
    assert "template_unresolved" not in [i.code for i in shipped.warnings]
    assert shipped.bindings["ltx_streaming.ltx25.t2v"].constraints.fps == (24.0,)
    assert shipped.bindings["ltx_streaming.ltx25.i2v"].constraints.fps == ()


# --- fingerprint ------------------------------------------------------------------------------------


def test_task_fingerprint_follows_the_template_digest(shipped: Registry):
    identity = compute_fingerprint(FingerprintKind.CREATIVE_IDENTITY, {}, complete=True)

    def task(digest: str) -> Fingerprint:
        return compute_task_fingerprint(
            identity=identity,
            execution={},
            models=[],
            template_sha256=digest,
            engine=EngineComponent(engine_id="comfyui", version="1"),
        )

    digest = shipped_ref(shipped).sha256
    assert task(digest) == task(TEMPLATE_SHA)
    assert task(digest) != task("0" * 64)
