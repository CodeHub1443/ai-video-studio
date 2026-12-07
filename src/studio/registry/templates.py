"""Check resolved workflow templates against their files in the repository.

Read-only: reads only the declared files under the given repository root and calls no service. Whether the
node classes exist in ComfyUI is a live probe and not done here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from studio.config.checks import is_reparse_point
from studio.registry.loader import Registry, RegistryIssue
from studio.registry.schema import ResolvedTemplateRef

MAX_TEMPLATE_FILE_BYTES = 1_000_000


class _Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _read(ref: ResolvedTemplateRef, repo_root: Path) -> bytes:
    target = repo_root
    for segment in ref.path.split("/"):
        target = target / segment
        if is_reparse_point(target):
            raise _Refused("template_link", f"{ref.path}: symlinks/junctions are not accepted")
    if not target.is_file():
        raise _Refused("template_missing", f"{ref.path}: no such file in the repository")
    with target.open("rb") as handle:
        data = handle.read(MAX_TEMPLATE_FILE_BYTES + 1)
    if len(data) > MAX_TEMPLATE_FILE_BYTES:
        raise _Refused("template_too_large", f"{ref.path}: exceeds the template file limit")
    return data


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate object key")
    return out


def _parse_api_graph(data: bytes, path: str) -> dict[str, dict[str, Any]]:
    """ComfyUI API format: a non-empty object of node id -> {class_type, inputs}."""
    try:
        graph = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise _Refused("template_json", f"{path}: {exc}") from None
    if not isinstance(graph, dict) or not graph:
        raise _Refused("template_format", f"{path}: top level must be a non-empty object")
    for node_id, node in graph.items():
        if not (
            isinstance(node, dict)
            and isinstance(node.get("class_type"), str)
            and isinstance(node.get("inputs"), dict)
        ):
            raise _Refused(
                "template_format",
                f"{path}: entry {node_id!r} is not an API-format node (class_type, inputs)",
            )
    return graph


def load_template(ref: ResolvedTemplateRef, repo_root: Path) -> dict[str, dict[str, Any]]:
    """The verified graph of one template. The bytes that are hashed are the bytes that are parsed.

    Raises ``ValueError`` if the file is missing, differs from its digest, is not API format or lacks a
    patch target.
    """
    try:
        data = _read(ref, repo_root)
        digest = hashlib.sha256(data).hexdigest()
        if digest != ref.sha256:
            raise _Refused(
                "template_digest", f"{ref.path}: expected sha256 {ref.sha256}, found {digest}"
            )
        graph = _parse_api_graph(data, ref.path)
        for role, target in ref.patch.targets():
            node = graph.get(target.node)
            if node is None:
                raise _Refused("template_node", f"{role}: node {target.node!r} does not exist")
            if target.input not in node["inputs"]:
                raise _Refused(
                    "template_input",
                    f"{role}: node {target.node!r} has no input {target.input!r}",
                )
    except _Refused as exc:
        raise ValueError(f"{exc.code}: {exc}") from exc
    return graph


def check_templates(registry: Registry, repo_root: Path) -> list[RegistryIssue]:
    """One error per binding whose resolved template does not check out. Unresolved ones are skipped."""
    issues: list[RegistryIssue] = []
    for binding in registry.bindings.values():
        if not isinstance(binding.template, ResolvedTemplateRef):
            continue
        try:
            load_template(binding.template, repo_root)
        except ValueError as exc:
            cause = exc.__cause__
            code = cause.code if isinstance(cause, _Refused) else "template_error"
            issues.append(RegistryIssue("error", code, binding.id, str(exc)))
        except OSError as exc:
            issues.append(RegistryIssue("error", "template_unreadable", binding.id, str(exc)))
    return issues
