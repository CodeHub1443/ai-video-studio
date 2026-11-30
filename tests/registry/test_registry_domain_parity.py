"""R-6 / R-9: contracts shared by the registry and the domain have one source, or are locked here."""

from __future__ import annotations

import ast
from dataclasses import fields
from pathlib import Path

import pytest
from pydantic import ValidationError

import studio.registry
from studio.domain import production
from studio.domain.errors import DomainValidationError
from studio.domain.recovery import RecoveryPolicySnapshot
from studio.registry import RecoveryPolicy, ResolvedRecovery, schema

REGISTRY_DIR = Path(__file__).resolve().parents[2] / "src" / "studio" / "registry"
# registry public name -> domain name
SHARED_SETS = {
    "RESERVED_CREATIVE_FIELDS": "RESERVED_CREATIVE_KEYS",
    "EXECUTION_ONLY_CREATIVE_ALLOWLIST": "RESERVED_EXECUTION_ONLY_ALLOWED",
}
LIMIT_FIELDS = ("max_infrastructure_retries", "max_resumes", "max_resume_depth")


# --- the shared creative sets ---------------------------------------------------------------------


@pytest.mark.parametrize(("registry_name", "domain_name"), SHARED_SETS.items())
def test_registry_names_are_the_domain_objects(registry_name: str, domain_name: str):
    domain_object = getattr(production, domain_name)
    assert getattr(schema, registry_name) is domain_object
    assert getattr(studio.registry, registry_name) is domain_object


def _local_copies(source: str) -> list[str]:
    """Places where ``source`` defines a shared set itself instead of importing it from the domain."""
    guarded = set(SHARED_SETS) | set(SHARED_SETS.values())
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not isinstance(node.value, ast.Name):
                offenders += [
                    f"line {node.lineno}: {t.id} is not an alias"
                    for t in targets
                    if isinstance(t, ast.Name) and t.id in guarded
                ]
        elif isinstance(node, ast.Set | ast.List | ast.Tuple):
            # a copy under another name: the whole allowlist, or a large part of the reserved set
            names = {
                e.value
                for e in node.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
            if (
                names == production.RESERVED_EXECUTION_ONLY_ALLOWED
                or len(names & production.RESERVED_CREATIVE_KEYS) >= 4
            ):
                offenders.append(f"line {node.lineno}: literal copy {sorted(names)}")
    return offenders


def test_the_registry_defines_no_local_reserved_set_or_allowlist():
    files = sorted(REGISTRY_DIR.rglob("*.py"))
    assert REGISTRY_DIR / "schema.py" in files
    offenders = [
        f"{file.name} {found}"
        for file in files
        for found in _local_copies(file.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.parametrize(
    "source",
    [
        "RESERVED_CREATIVE_FIELDS = frozenset(('seed',))",
        "EXECUTION_ONLY_CREATIVE_ALLOWLIST: frozenset[str] = frozenset()",
        "OTHER = frozenset({'width', 'height', 'duration_s'})",
        "OTHER = ['prompt', 'seed', 'fps', 'references']",
    ],
)
def test_the_local_copy_detector_flags_a_copy(source: str):
    assert _local_copies(source)


# --- the recovery limit fields --------------------------------------------------------------------


def _snapshot_limit_fields() -> tuple[str, ...]:
    return tuple(f.name for f in fields(RecoveryPolicySnapshot) if f.init and f.name != "source")


def test_policy_field_names_are_the_shared_contract():
    assert _snapshot_limit_fields() == LIMIT_FIELDS
    assert tuple(RecoveryPolicy.model_fields) == _snapshot_limit_fields()


def test_resolved_recovery_carries_the_same_limit_fields():
    names = tuple(f.name for f in fields(ResolvedRecovery) if f.name != "source")
    assert names == _snapshot_limit_fields()


def _snapshot(depth: int) -> RecoveryPolicySnapshot:
    return RecoveryPolicySnapshot(
        source="binding:eng.b1",
        max_infrastructure_retries=None,
        max_resumes=None,
        max_resume_depth=depth,
    )


def test_r9_resume_depth_is_at_least_one_in_both_layers():
    assert RecoveryPolicy(max_resume_depth=1).max_resume_depth == 1
    assert _snapshot(1).max_resume_depth == 1
    with pytest.raises(ValidationError):
        RecoveryPolicy(max_resume_depth=0)
    with pytest.raises(DomainValidationError) as err:
        _snapshot(0)
    assert err.value.issues[0].code == "policy.resume_depth"
