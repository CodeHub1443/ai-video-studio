"""Slots and slot bindings (UD-1, design section A): production positions and what fills them. Pure data.

A ``Slot`` is a position owned by a project, scene or shot: a role, a direction, a media type and constraints.
A ``SlotBinding`` is append-only history saying which AssetVersion (generated, derived or imported) occupies
it, pinned to content. A binding is never edited: rebinding supersedes, unbinding withdraws. Whether a version
*may* occupy a slot is a SELECTION approval on the binding, never a binding state.

Two separate checks: ``check_slot_structure`` is integrity (part of ``validate_snapshot``);
``check_slot_readiness`` asks whether an owner's slots can be used now (before task resolution or a gate).

The DELIVERABLE owner and a frame-extraction operation come with the timeline milestone (I-11). In slot ids and
fields the full name ``slot_binding`` is always used: "binding" alone means a registry capability binding.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from studio.domain.assets import NO_AUDIO_MEDIA, Asset, AssetVersion, ProvenanceOrigin
from studio.domain.errors import ValidationIssue, fail
from studio.domain.graph import topological_order
from studio.domain.ids import (
    ROLE_RE,
    ProjectId,
    SlotBindingId,
    SlotId,
    TakeId,
    VersionId,
    check_enum,
    check_id,
    check_optional_id,
    check_sha256,
    check_text,
)
from studio.domain.production import Rational
from studio.domain.states import (
    ApprovalState,
    AssetState,
    ShotState,
    SlotBindingState,
    TakeState,
)
from studio.domain.vocab import MediaType
from studio.domain.workflow import ApprovalPurpose, ApprovalSubjectKind

if TYPE_CHECKING:
    from studio.domain.validation import DomainSnapshot

FPS_MATCH_TOLERANCE = Fraction(1, 1000)
"""How far a probed frame rate (a float such as 23.976) may be from a slot's rational rate (24000/1001) and
still be the same rate. A representation tolerance, not a resource threshold."""


def _set(obj: object, name: str, value: Any) -> None:
    object.__setattr__(obj, name, value)


def _is_positive(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


class SlotOwnerKind(StrEnum):
    PROJECT = "project"
    SCENE = "scene"
    SHOT = "shot"


class SlotDirection(StrEnum):
    INPUT = "input"  # consumed when the owner is generated (a shot's start frame)
    OUTPUT = "output"  # the owner's result (a shot's main clip)
    MEMBER = "member"  # an element of a project or scene collection


class Cardinality(StrEnum):
    ONE = "one"
    ORDERED_MANY = "ordered_many"


class SlotState(StrEnum):
    ACTIVE = "active"
    RETIRED = "retired"  # plan apply retires, never deletes (ADR-0004)


class SlotBinder(StrEnum):
    HUMAN = "human"
    WORKFLOW = "workflow"  # continuity bindings only (I-5)


class SlotLinkRelation(StrEnum):
    LAST_FRAME_OF = "last_frame_of"
    FIRST_FRAME_OF = "first_frame_of"
    SAME_CONTENT = "same_content"


@dataclass(frozen=True, kw_only=True)
class SlotConstraints:
    """What a bound version must satisfy. Every constraint is optional; a constraint whose probe metadata is
    unknown is never assumed to pass.

    ``needs_audio`` (R-15): ``None`` is no constraint; ``True`` requires audio and fits only a slot whose media
    type can carry it (``slot.audio_media``); ``False`` says audio is not required and is always satisfied, with
    or without audio."""

    min_width: int | None = None
    max_width: int | None = None
    min_height: int | None = None
    max_height: int | None = None
    aspect: Rational | None = None  # width / height, exact
    min_duration_ms: int | None = None
    max_duration_ms: int | None = None
    fps: Rational | None = None
    needs_audio: bool | None = None

    def __post_init__(self) -> None:
        for low, high in (
            ("min_width", "max_width"),
            ("min_height", "max_height"),
            ("min_duration_ms", "max_duration_ms"),
        ):
            for name in (low, high):
                value = getattr(self, name)
                if value is not None and not _is_positive(value):
                    fail("slot.constraints", f"slot.constraints.{name}", "must be an integer >= 1")
            lowest, highest = getattr(self, low), getattr(self, high)
            if lowest is not None and highest is not None and lowest > highest:
                fail("slot.constraints", f"slot.constraints.{low}", f"exceeds {high}")
        for name in ("aspect", "fps"):
            value = getattr(self, name)
            if value is not None:
                _set(self, name, Rational.parse(value, f"slot.constraints.{name}"))
        if self.needs_audio is not None and not isinstance(self.needs_audio, bool):
            fail("slot.constraints", "slot.constraints.needs_audio", "true, false or None")


@dataclass(frozen=True, kw_only=True)
class Slot:
    """A production position. ``(owner_kind, owner_id, direction, role)`` is unique among active slots."""

    slot_id: SlotId
    project_id: ProjectId
    owner_kind: SlotOwnerKind
    owner_id: str
    role: str
    direction: SlotDirection
    media_type: MediaType
    required: bool
    cardinality: Cardinality = Cardinality.ONE
    max_items: int | None = None  # ORDERED_MANY only; None = no limit
    constraints: SlotConstraints = field(default_factory=SlotConstraints)
    requires_selection_approval: bool = True
    state: SlotState = SlotState.ACTIVE

    def __post_init__(self) -> None:
        check_id(self.slot_id, "slot.slot_id")
        check_id(self.project_id, "slot.project_id")
        check_id(self.owner_id, "slot.owner_id")
        check_id(self.role, "slot.role", ROLE_RE)
        check_enum(self.owner_kind, SlotOwnerKind, "slot.owner_kind")
        check_enum(self.direction, SlotDirection, "slot.direction")
        check_enum(self.media_type, MediaType, "slot.media_type")
        check_enum(self.cardinality, Cardinality, "slot.cardinality")
        check_enum(self.state, SlotState, "slot.state")
        if self.max_items is not None and (
            self.cardinality is not Cardinality.ORDERED_MANY or not _is_positive(self.max_items)
        ):
            fail("slot.max_items", "slot.max_items", "an integer >= 1, for ordered_many only")
        if self.constraints.needs_audio and self.media_type in NO_AUDIO_MEDIA:
            fail(
                "slot.audio_media",
                "slot.constraints.needs_audio",
                f"a {self.media_type} slot cannot require audio",
            )

    @property
    def definition(self) -> tuple[MediaType, SlotConstraints]:
        """What a bound version is judged against (invalidation row 19)."""
        return (self.media_type, self.constraints)


@dataclass(frozen=True, kw_only=True)
class SlotBinding:
    """One entry of a slot's history: this version, pinned by hash, occupies the slot.

    ``sequence`` numbers the entries of a slot 1..n. ``position`` is the item position of an ORDERED_MANY slot.
    ``take_id`` is the provenance of a take output. ``upstream_slot_binding_id`` records continuity: this
    version was derived from that binding's version."""

    slot_binding_id: SlotBindingId
    slot_id: SlotId
    sequence: int
    position: int | None = None
    version_id: VersionId
    sha256: str
    take_id: TakeId | None = None
    upstream_slot_binding_id: SlotBindingId | None = None
    supersedes_slot_binding_id: SlotBindingId | None = None
    state: SlotBindingState = SlotBindingState.ACTIVE
    bound_by: SlotBinder
    bound_by_name: str
    bound_at: datetime
    reason: str = ""

    def __post_init__(self) -> None:
        check_id(self.slot_binding_id, "slot_binding.slot_binding_id")
        check_id(self.slot_id, "slot_binding.slot_id")
        check_id(self.version_id, "slot_binding.version_id")
        check_sha256(self.sha256, "slot_binding.sha256")
        check_optional_id(self.take_id, "slot_binding.take_id")
        check_enum(self.state, SlotBindingState, "slot_binding.state")
        check_enum(self.bound_by, SlotBinder, "slot_binding.bound_by")
        for name in ("upstream_slot_binding_id", "supersedes_slot_binding_id"):
            value = getattr(self, name)
            check_optional_id(value, f"slot_binding.{name}")
            if value == self.slot_binding_id:
                fail("slot_binding.self", f"slot_binding.{name}", "points at itself")
        if not _is_positive(self.sequence):
            fail("slot_binding.sequence", "slot_binding.sequence", "must be an integer >= 1")
        if self.position is not None and not _is_positive(self.position):
            fail("slot_binding.position", "slot_binding.position", "must be an integer >= 1")
        if self.bound_by is SlotBinder.WORKFLOW and self.upstream_slot_binding_id is None:
            fail(
                "slot_binding.binder",
                "slot_binding.bound_by",
                "a workflow creates only continuity bindings (with an upstream binding)",
            )
        check_text(self.bound_by_name, "slot_binding.bound_by_name")
        check_text(self.reason, "slot_binding.reason", allow_empty=True)
        if self.bound_at.tzinfo is None or self.bound_at.utcoffset() is None:
            fail("time.naive", "slot_binding.bound_at", "timestamps must be timezone-aware")


@dataclass(frozen=True, kw_only=True)
class SlotLink:
    """Declarative cross-slot continuity (data only; nothing here derives a frame)."""

    upstream_slot_id: SlotId
    downstream_slot_id: SlotId
    relation: SlotLinkRelation

    def __post_init__(self) -> None:
        check_id(self.upstream_slot_id, "slot_link.upstream_slot_id")
        check_id(self.downstream_slot_id, "slot_link.downstream_slot_id")
        check_enum(self.relation, SlotLinkRelation, "slot_link.relation")


# ---------------------------------------------------------------- compatibility and continuity


def _constraint_findings(slot: Slot, version: AssetVersion) -> tuple[list[str], list[str]]:
    """Names of the violated constraints and of those the probe metadata cannot decide."""
    c, m = slot.constraints, version.metadata
    bad: list[str] = []
    unknown: list[str] = []

    def judge(name: str, known: bool, holds: bool) -> None:
        if not known:
            unknown.append(name)
        elif not holds:
            bad.append(name)

    for name, limit, value, is_min in (
        ("min_width", c.min_width, m.width, True),
        ("max_width", c.max_width, m.width, False),
        ("min_height", c.min_height, m.height, True),
        ("max_height", c.max_height, m.height, False),
    ):
        if limit is not None:
            judge(
                name,
                value is not None,
                value is not None and (value >= limit if is_min else value <= limit),
            )
    if c.aspect is not None:
        width, height = m.width, m.height
        known = width is not None and height is not None
        judge(
            "aspect",
            known,
            width is not None
            and height is not None
            and width * c.aspect.den == height * c.aspect.num,
        )
    millis = None if m.duration_s is None else Fraction(repr(float(m.duration_s))) * 1000
    if c.min_duration_ms is not None:
        judge(
            "min_duration_ms",
            millis is not None,
            millis is not None and millis >= c.min_duration_ms,
        )
    if c.max_duration_ms is not None:
        judge(
            "max_duration_ms",
            millis is not None,
            millis is not None and millis <= c.max_duration_ms,
        )
    if c.fps is not None:
        rate = None if m.fps is None else Fraction(repr(float(m.fps)))
        judge(
            "fps",
            rate is not None,
            rate is not None and abs(rate - Fraction(c.fps.num, c.fps.den)) <= FPS_MATCH_TOLERANCE,
        )
    if c.needs_audio:
        # An absent channel count means "not probed", never "silent"; a known one is at least 1.
        judge("needs_audio", m.audio_channels is not None, True)
    return bad, unknown


def slot_compatibility(slot: Slot, asset: Asset, version: AssetVersion) -> bool | None:
    """May this version still occupy this slot as the slot is now defined? ``None`` = the metadata cannot say.
    The input of invalidation row 19 (``studio.domain.invalidation``)."""
    if asset.media_type is not slot.media_type:
        return False
    bad, unknown = _constraint_findings(slot, version)
    if bad:
        return False
    return None if unknown else True


def stale_continuity_bindings(bindings: Iterable[SlotBinding]) -> tuple[SlotBindingId, ...]:
    """Active bindings whose upstream binding is no longer active (invalidation row 16). Pass every binding of
    the project. Direct dependants only: the cascade continues when those are rebound."""
    rows = list(bindings)
    live = {b.slot_binding_id for b in rows if b.state is SlotBindingState.ACTIVE}
    return tuple(
        sorted(
            b.slot_binding_id
            for b in rows
            if b.state is SlotBindingState.ACTIVE
            and b.upstream_slot_binding_id is not None
            and b.upstream_slot_binding_id not in live
        )
    )


# ---------------------------------------------------------------- structure (integrity)


def _issue(issues: list[ValidationIssue], code: str, path: str, message: str) -> None:
    issues.append(ValidationIssue(code, path, message))


def _approved(s: DomainSnapshot, kind: ApprovalSubjectKind, purpose: ApprovalPurpose) -> set[str]:
    return {
        a.subject.subject_id
        for a in s.approvals
        if a.subject.kind is kind and a.purpose is purpose and a.state is ApprovalState.APPROVED
    }


def approved_selections(s: DomainSnapshot) -> set[str]:
    """Ids of the slot bindings with a current APPROVED selection (always a human decision)."""
    return _approved(s, ApprovalSubjectKind.SLOT_BINDING, ApprovalPurpose.SELECTION)


def check_slot_structure(s: DomainSnapshot) -> tuple[ValidationIssue, ...]:
    issues: list[ValidationIssue] = []
    _check_slots(s, issues)
    _check_links(s, issues)
    _check_bindings(s, issues)
    _check_histories(s, issues)
    _check_continuity(s, issues)
    return tuple(issues)


def _check_slots(s: DomainSnapshot, issues: list[ValidationIssue]) -> None:
    owners: dict[SlotOwnerKind, set[str]] = {
        SlotOwnerKind.PROJECT: {s.project.project_id},
        SlotOwnerKind.SCENE: {x.scene_id for x in s.scenes},
        SlotOwnerKind.SHOT: {x.shot_id for x in s.shots},
    }
    roles: Counter[tuple[str, str, str, str]] = Counter()
    for slot in s.slots:
        where = f"slots[{slot.slot_id}]"
        if slot.project_id != s.project.project_id:
            _issue(issues, "ref.project", where, "belongs to another project")
        if slot.owner_id not in owners[slot.owner_kind]:
            _issue(
                issues,
                "slot.owner_missing",
                where,
                f"unknown {slot.owner_kind} {slot.owner_id}",
            )
        if slot.state is SlotState.ACTIVE:
            roles[(slot.owner_kind.value, slot.owner_id, slot.direction.value, slot.role)] += 1
    for (kind, owner_id, direction, role), count in sorted(roles.items()):
        if count > 1:
            _issue(
                issues,
                "slot.role_duplicate",
                f"{kind}[{owner_id}].{direction}.{role}",
                f"{count} active slots share this role",
            )
    for shot in s.shots:
        where = f"shots[{shot.shot_id}]"
        own = [
            x
            for x in s.slots
            if x.owner_kind is SlotOwnerKind.SHOT
            and x.owner_id == shot.shot_id
            and x.state is SlotState.ACTIVE
        ]
        if shot.state is not ShotState.CANCELED and not any(
            x.direction is SlotDirection.OUTPUT for x in own
        ):
            _issue(issues, "slot.shot_no_output", where, "a shot needs at least one output slot")
        inputs = {x.role for x in own if x.direction is SlotDirection.INPUT}
        for role in sorted(inputs & {r.role for r in shot.creative.references}):
            _issue(
                issues,
                "slot.role_conflict",
                f"{where}.references[{role}]",
                "the role is filled by an input slot of this shot",
            )


def _check_links(s: DomainSnapshot, issues: list[ValidationIssue]) -> None:
    slots = {x.slot_id: x for x in s.slots}
    seen: set[SlotLink] = set()
    edges: list[tuple[str, str]] = []
    for link in s.slot_links:
        where = f"slot_links[{link.upstream_slot_id}->{link.downstream_slot_id}]"
        if link in seen:
            _issue(issues, "slot.link_duplicate", where, "duplicate link")
            continue
        seen.add(link)
        upstream = slots.get(link.upstream_slot_id)
        downstream = slots.get(link.downstream_slot_id)
        if upstream is None or downstream is None:
            _issue(issues, "ref.missing", where, "unknown slot")
            continue
        edges.append((upstream.slot_id, downstream.slot_id))
        if upstream is downstream:
            continue  # reported as a cycle
        if link.relation is SlotLinkRelation.SAME_CONTENT:
            fits = upstream.media_type is downstream.media_type
        else:
            fits = (
                upstream.media_type is MediaType.VIDEO and downstream.media_type is MediaType.IMAGE
            )
        if not fits:
            _issue(
                issues,
                "slot.link_media",
                where,
                f"{link.relation} cannot link {upstream.media_type} to {downstream.media_type}",
            )
    _, remaining = topological_order({n for edge in edges for n in edge}, edges)
    if remaining:
        _issue(issues, "slot.link_cycle", "slot_links", f"cycle among: {', '.join(remaining)}")


def _check_bindings(s: DomainSnapshot, issues: list[ValidationIssue]) -> None:
    """Each binding against what it points at. Checks that depend on state that can change later (slot media
    type, take state, take review) apply to ACTIVE bindings only: history is not re-judged."""
    slots = {x.slot_id: x for x in s.slots}
    versions = {x.version_id: x for x in s.asset_versions}
    assets = {x.asset_id: x for x in s.assets}
    takes = {x.take_id: x for x in s.takes}
    job_takes: dict[str | None, TakeId] = {
        j.job_id: j.take_id for j in s.jobs if j.take_id is not None
    }
    listed_by: dict[str, set[TakeId]] = defaultdict(set)
    for attempt in s.attempts:
        take_id = job_takes.get(attempt.job_id)
        if take_id is not None:
            for listed in (*attempt.output_version_ids, *attempt.artifact_version_ids):
                listed_by[listed].add(take_id)
    take_outputs = {v for t in s.takes for v in t.output_version_ids}
    selected = approved_selections(s)
    reviewed = _approved(s, ApprovalSubjectKind.TAKE, ApprovalPurpose.CONTENT_REVIEW)

    for bound in s.slot_bindings:
        where = f"slot_bindings[{bound.slot_binding_id}]"
        active = bound.state is SlotBindingState.ACTIVE
        slot = slots.get(bound.slot_id)
        if slot is None:
            _issue(issues, "ref.missing", f"{where}.slot_id", f"unknown slot {bound.slot_id}")
        version = versions.get(bound.version_id)
        if version is None:
            _issue(
                issues, "ref.missing", f"{where}.version_id", f"unknown version {bound.version_id}"
            )
        elif bound.sha256 != version.object_ref.sha256:
            _issue(issues, "slot.hash_mismatch", where, "the pinned hash differs from the version")
        take = None
        if bound.take_id is not None:
            take = takes.get(bound.take_id)
            if take is None:
                _issue(issues, "ref.missing", f"{where}.take_id", f"unknown take {bound.take_id}")
            elif bound.version_id not in take.output_version_ids:
                _issue(issues, "slot.take_provenance", where, "the take does not list the version")
            elif active and take.state not in (TakeState.PRODUCED, TakeState.APPROVED):
                _issue(issues, "slot.take_provenance", where, f"the take is {take.state}")
        if slot is None:
            continue
        if active and slot.state is SlotState.RETIRED:
            _issue(issues, "slot.retired_binding", where, "a retired slot has no active binding")
        asset = None if version is None else assets.get(version.asset_id)
        if active and asset is not None and asset.media_type is not slot.media_type:
            _issue(
                issues,
                "slot.media_mismatch",
                where,
                f"the slot takes {slot.media_type}, the asset is {asset.media_type}",
            )
        if slot.direction is not SlotDirection.OUTPUT:
            continue
        # R-18: the producing takes are the take of the version's provenance job and every take whose job has an
        # attempt listing the version, so an output or stage artifact that no take lists cannot skip the take's
        # review. Provenance is immutable, so its take obliges history too; a listing can appear later, so it
        # obliges ACTIVE bindings only (PD-8). Either way, any producing take is a valid name.
        made_by = None if version is None else job_takes.get(version.provenance.job_id)
        listing = listed_by.get(bound.version_id, set())
        producing = listing if made_by is None else listing | {made_by}
        required = made_by is not None or (active and bool(listing))
        if required and bound.take_id not in producing:
            _issue(
                issues,
                "slot.take_provenance",
                where,
                "an output binding of a produced version names a producing take: "
                + ", ".join(sorted(producing)),
            )
        elif active and bound.take_id is None and bound.version_id in take_outputs:
            # A take may list a version that no job of a take produced or listed (a rejected take's outputs
            # are not tied to its job). R-21: this fallback is listing-based and a take may list the version
            # later, so it judges ACTIVE bindings only (PD-8).
            _issue(
                issues,
                "slot.take_provenance",
                where,
                "a take output bound to an output slot names its take",
            )
        if bound.take_id is None:
            continue
        if take is None:
            continue
        if slot.owner_kind is SlotOwnerKind.SHOT and take.shot_id != slot.owner_id:
            _issue(issues, "ref.mismatch", f"{where}.take_id", "take belongs to another shot")
        if active and bound.slot_binding_id in selected and bound.take_id not in reviewed:
            _issue(
                issues,
                "approval.selection_review",
                where,
                "an approved selection of a take output needs the take's approved content review",
            )


def _check_histories(s: DomainSnapshot, issues: list[ValidationIssue]) -> None:
    """Numbering, supersession and positions of each slot's bindings. Cardinality and positions are judged for
    ACTIVE bindings only: a slot may be redefined later, and history is not re-judged (PD-8).

    Two consequences. After ORDERED_MANY -> ONE a live binding must supersede the previous sequence, so a live
    item that is not the last one cannot be superseded: withdraw it first, then bind afresh. And since closed
    bindings may reach further back, crossed supersession in the closed history of a ONE slot that was never
    redefined is not flagged."""
    slots = {x.slot_id: x for x in s.slots}
    by_id = {x.slot_binding_id: x for x in s.slot_bindings}
    histories: dict[str, list[SlotBinding]] = defaultdict(list)
    successors: Counter[str] = Counter()
    for bound in s.slot_bindings:
        histories[bound.slot_id].append(bound)
        if bound.supersedes_slot_binding_id is not None:
            successors[bound.supersedes_slot_binding_id] += 1

    for slot_id, history in sorted(histories.items()):
        where = f"slots[{slot_id}]"
        if sorted(b.sequence for b in history) != list(range(1, len(history) + 1)):
            _issue(issues, "slot.sequence_gap", where, "sequences must be exactly 1..n")
        slot = slots.get(SlotId(slot_id))
        if slot is None:
            continue
        active = [b for b in history if b.state is SlotBindingState.ACTIVE]
        ordered = slot.cardinality is Cardinality.ORDERED_MANY
        for bound in sorted(history, key=lambda b: b.sequence):
            path = f"slot_bindings[{bound.slot_binding_id}]"
            live = bound.state is SlotBindingState.ACTIVE
            if live and (bound.position is not None) != ordered:
                _issue(issues, "slot.position_gap", path, "a position belongs to ordered_many only")
            if bound.state is SlotBindingState.SUPERSEDED and not successors[bound.slot_binding_id]:
                _issue(issues, "slot.supersession", path, "superseded without a successor")
            if successors[bound.slot_binding_id] > 1:
                _issue(issues, "slot.supersession", path, "superseded more than once")
            target_id = bound.supersedes_slot_binding_id
            if target_id is None:
                continue
            target = by_id.get(target_id)
            if target is None:
                _issue(issues, "ref.missing", f"{path}.supersedes", f"unknown binding {target_id}")
                continue
            # A single slot supersedes the previous entry; reordering may reach further back.
            in_order = (
                target.sequence == bound.sequence - 1
                if live and not ordered
                else target.sequence < bound.sequence
            )
            if (
                target.slot_id != slot_id
                or not in_order
                or target.state is not SlotBindingState.SUPERSEDED
            ):
                _issue(
                    issues,
                    "slot.supersession",
                    path,
                    "supersedes must name a superseded earlier binding of the same slot",
                )
        if not ordered:
            if len(active) > 1:
                _issue(issues, "slot.duplicate_binding", where, "more than one active binding")
            elif active and active[0].sequence != max(b.sequence for b in history):
                _issue(
                    issues,
                    "slot.active_not_latest",
                    where,
                    "the active binding of a single slot is its latest one",
                )
            continue
        positions = [b.position for b in active if b.position is not None]
        if len(positions) == len(active) and sorted(positions) != list(range(1, len(active) + 1)):
            _issue(issues, "slot.position_gap", where, "active positions must be exactly 1..n")
        if slot.max_items is not None and len(active) > slot.max_items:
            _issue(issues, "slot.max_items", where, f"more than {slot.max_items} active bindings")


def _check_continuity(s: DomainSnapshot, issues: list[ValidationIssue]) -> None:
    """A continuity binding's version must descend from the upstream version (or be it). A human may assert the
    relation for an imported version, which cannot have lineage parents; a workflow may not.

    R-16: a workflow binds only along a declared ``SlotLink``, from another slot. The link is plan data that may
    be removed later, so it is asked of ACTIVE bindings only: history is not re-judged."""
    links = {(x.upstream_slot_id, x.downstream_slot_id) for x in s.slot_links}
    by_id = {x.slot_binding_id: x for x in s.slot_bindings}
    versions = {x.version_id: x for x in s.asset_versions}
    children: dict[str, list[str]] = defaultdict(list)
    for edge in s.lineage:
        children[edge.parent_version_id].append(edge.child_version_id)

    def descends(start: str, wanted: str) -> bool:
        seen: set[str] = set()
        frontier = [start]
        while frontier:
            current = frontier.pop()
            if current == wanted:
                return True
            if current not in seen:
                seen.add(current)
                frontier.extend(children.get(current, ()))
        return False

    edges: list[tuple[str, str]] = []
    for bound in s.slot_bindings:
        upstream_id = bound.upstream_slot_binding_id
        if upstream_id is None:
            continue
        where = f"slot_bindings[{bound.slot_binding_id}]"
        upstream = by_id.get(upstream_id)
        if upstream is None:
            _issue(issues, "ref.missing", f"{where}.upstream", f"unknown binding {upstream_id}")
            continue
        edges.append((upstream.slot_binding_id, bound.slot_binding_id))
        if bound.bound_by is SlotBinder.WORKFLOW:
            if upstream.slot_id == bound.slot_id:
                _issue(
                    issues,
                    "slot_binding.binder",
                    where,
                    "a workflow binding follows a binding of another slot",
                )
            elif (
                bound.state is SlotBindingState.ACTIVE
                and (upstream.slot_id, bound.slot_id) not in links
            ):
                _issue(
                    issues,
                    "slot_binding.binder",
                    where,
                    "a workflow binding needs a slot link from the upstream binding's slot",
                )
        version = versions.get(bound.version_id)
        asserted = (
            bound.bound_by is SlotBinder.HUMAN
            and version is not None
            and version.provenance.origin is ProvenanceOrigin.IMPORTED
        )
        if not asserted and not descends(upstream.version_id, bound.version_id):
            _issue(
                issues,
                "slot.continuity_lineage",
                where,
                "no lineage path from the upstream binding's version",
            )
    _, remaining = topological_order({n for edge in edges for n in edge}, edges)
    if remaining:
        _issue(
            issues,
            "slot.continuity_cycle",
            "slot_bindings",
            f"cycle among: {', '.join(remaining)}",
        )


# ---------------------------------------------------------------- readiness


def check_slot_readiness(
    snapshot: DomainSnapshot,
    owner_kind: SlotOwnerKind,
    owner_id: str,
    *,
    directions: Collection[SlotDirection] | None = None,
) -> tuple[ValidationIssue, ...]:
    """Can the owner's active slots be used now? Pass ``directions`` to ask about some only (a shot's inputs
    before it is generated: its output is naturally still empty). Not an integrity check."""
    issues: list[ValidationIssue] = []
    versions = {x.version_id: x for x in snapshot.asset_versions}
    selected = approved_selections(snapshot)
    for slot in snapshot.slots:
        if (
            slot.owner_kind is not owner_kind
            or slot.owner_id != owner_id
            or slot.state is not SlotState.ACTIVE
            or (directions is not None and slot.direction not in directions)
        ):
            continue
        active = [
            b
            for b in snapshot.slot_bindings
            if b.slot_id == slot.slot_id and b.state is SlotBindingState.ACTIVE
        ]
        if slot.required and not active:
            _issue(issues, "slot.missing_required", f"slots[{slot.slot_id}]", "nothing is bound")
        for bound in sorted(active, key=lambda b: b.sequence):
            where = f"slot_bindings[{bound.slot_binding_id}]"
            if slot.requires_selection_approval and bound.slot_binding_id not in selected:
                _issue(issues, "slot.unapproved", where, "no current selection approval")
            version = versions.get(bound.version_id)
            if version is None or version.state is not AssetState.AVAILABLE:
                state = "missing" if version is None else version.state
                _issue(issues, "slot.version_unavailable", where, f"the version is {state}")
            if version is None:
                continue
            bad, unknown = _constraint_findings(slot, version)
            if bad:
                _issue(issues, "slot.constraint_mismatch", where, f"violates {', '.join(bad)}")
            if unknown:
                _issue(
                    issues,
                    "slot.constraint_unknown",
                    where,
                    f"metadata cannot decide {', '.join(unknown)}",
                )
    return tuple(issues)
