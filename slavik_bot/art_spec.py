"""Versioned art facts. A legacy CAST is a plan, never a pixel observation."""
from __future__ import annotations

import ast
import json
from dataclasses import asdict, dataclass, field, fields
from typing import Any
from uuid import uuid4


class JsonRecord:
    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str):
        return cls.from_dict(json.loads(raw))

    @classmethod
    def from_dict(cls, data: dict):
        return cls(**data)


@dataclass
class ArtSource(JsonRecord):
    source_id: str = ""
    kind: str = ""
    chat_id: int | None = None
    msg_id: int | None = None
    media_id: int | None = None
    author_id: int | None = None
    artifact_id: str | None = None
    content_hash: str | None = None
    observed_at: float | None = None
    access_scope: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass
class ArtBrief(JsonRecord):
    original_request: str = ""
    request_source: ArtSource | None = None
    conversation_sources: list[ArtSource] = field(default_factory=list)
    selected_visual_sources: list[ArtSource] = field(default_factory=list)
    participant_sources: list[ArtSource] = field(default_factory=list)
    agent_interpretation: str = ""
    creative_freedoms: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data):
        obj = cls(**data)
        if obj.request_source:
            obj.request_source = ArtSource(**obj.request_source)
        for key in ("conversation_sources", "selected_visual_sources", "participant_sources"):
            setattr(obj, key, [ArtSource(**s) for s in getattr(obj, key)])
        return obj


@dataclass
class CastMember(JsonRecord):
    instance_id: str = ""
    subject_id: str | None = None
    form_id: str | None = None
    display_name: str = ""
    ref_ids: list[str] = field(default_factory=list)
    identity_traits: list[str] = field(default_factory=list)
    appearance: str = ""
    action: str = ""
    position: str = ""
    visible_in: list[str] = field(default_factory=list)


@dataclass
class ArtChange(JsonRecord):
    operation: str = ""
    target_ids: list[str] = field(default_factory=list)
    source_ids: list[str] = field(default_factory=list)
    description: str = ""
    region_ids: list[str] = field(default_factory=list)


@dataclass
class ReferenceBinding(JsonRecord):
    ref_id: str = ""
    source: ArtSource = field(default_factory=ArtSource)
    role: str = ""
    subject_ids: list[str] = field(default_factory=list)
    form_ids: list[str] = field(default_factory=list)
    original_slot: int | None = None
    crop_box: list[float] | None = None
    status: str = ""

    @classmethod
    def from_dict(cls, data):
        return cls(**{**data, "source": ArtSource(**data["source"])})


@dataclass
class ReferencePlacement(JsonRecord):
    ref_id: str = ""
    call_id: str = ""
    physical_slot: int | None = None
    board_id: str | None = None
    tile_id: str | None = None
    transform_id: str | None = None


@dataclass
class RenderReceipt(JsonRecord):
    attempt_id: str = ""
    requested_model: str = ""
    actual_model: str = ""
    requested_size: str | None = None
    actual_size: str | None = None
    reference_map: list[ReferencePlacement] = field(default_factory=list)
    mask_requested: bool = False
    mask_applied: bool = False
    mask_rejected_by_provider: bool = False
    rejected_parameters: list[str] = field(default_factory=list)
    fallback_history: list[dict] = field(default_factory=list)
    artifact_id: str = ""
    digest: str = ""
    elapsed_ms: int | None = None

    @classmethod
    def from_dict(cls, data):
        obj = cls(**data)
        obj.reference_map = [ReferencePlacement(**p) for p in obj.reference_map]
        return obj


@dataclass
class ParentArtState(JsonRecord):
    chat_id: int = 0
    msg_id: int = 0
    spec_id: str | None = None
    lineage_quality: str = "legacy"
    cast: list = field(default_factory=list)
    chain_spec: list[str] = field(default_factory=list)
    changes: list = field(default_factory=list)
    invariants: list = field(default_factory=list)


@dataclass
class ArtSpecV2(JsonRecord):
    schema_version: int = 2
    spec_id: str = field(default_factory=lambda: uuid4().hex)
    job_id: str = ""
    revision: int = 1
    parent_spec_id: str | None = None
    brief: ArtBrief = field(default_factory=ArtBrief)
    cast: list[CastMember | str | dict] = field(default_factory=list)
    groups: list = field(default_factory=list, kw_only=True)
    cast_continuity: dict = field(default_factory=dict, kw_only=True)
    objects: list = field(default_factory=list)
    panels: list = field(default_factory=list)
    texts: list = field(default_factory=list)
    changes: list[ArtChange | str | dict] = field(default_factory=list)
    invariants: list = field(default_factory=list)
    references: list[ReferenceBinding] = field(default_factory=list)
    composition: dict = field(default_factory=dict)
    checklist: list = field(default_factory=list)
    uncertainties: list = field(default_factory=list)
    staging: list = field(default_factory=list)
    beat: str = ""
    shot: str = ""
    chain_spec: list[str] = field(default_factory=list)
    scene_prompt: str = ""
    plan: dict = field(default_factory=dict)
    receipt: RenderReceipt | None = None

    @classmethod
    def from_dict(cls, data):
        obj = cls(**data)
        if "brief" in data:
            obj.brief = ArtBrief.from_dict(data["brief"])
        if obj.receipt:
            obj.receipt = RenderReceipt.from_dict(obj.receipt)
        obj.references = [ReferenceBinding.from_dict(r) for r in obj.references]
        # Keep free-form director rows exactly as supplied.
        for key, typ in (("cast", CastMember), ("changes", ArtChange)):
            keys = {f.name for f in fields(typ)}
            setattr(obj, key, [typ(**v) if isinstance(v, dict) and v.keys() == keys else v
                               for v in getattr(obj, key)])
        return obj


def _cast_identity(member) -> tuple[str, str]:
    if isinstance(member, CastMember):
        return member.instance_id, member.display_name
    if isinstance(member, dict):
        return (str(member.get("id") or member.get("instance_id") or "").strip(),
                str(member.get("name") or member.get("display_name") or "").strip())
    return "", str(member or "").partition(":")[0].strip()


def format_cast_line(member) -> str:
    """Render both generations of cast records using logical Image numbers."""
    if isinstance(member, CastMember):
        member = member.to_dict()
    if not isinstance(member, dict):
        return str(member or "").strip()
    ident, name = _cast_identity(member)
    label = " ".join(filter(None, (name, f"[{ident}]" if ident else "")))
    details = []
    for key, value in member.items():
        if key in ("name", "display_name", "id", "instance_id") or value in (None, "", []):
            continue
        values = value if isinstance(value, list) else [value]
        if key in ("refs", "ref_ids"):
            details.extend(f"Image #{v}" if str(v).isdecimal() else str(v) for v in values)
        else:
            details.append(f"{key}: " + ", ".join(map(str, values)))
    return ": ".join(filter(None, (label, "; ".join(details))))


def _is_unstructured_legacy_note(raw_item: Any, ident: str, name: str) -> bool:
    """Detect legacy free-form summary sentences from old CAST blocks (e.g. 'Spherical ornament characters from the references')
    that have no structured id and no 'Name: description' colon prefix."""
    if ident or not isinstance(raw_item, str):
        return False
    s = raw_item.strip()
    return (":" not in s) and len(name.split()) >= 4


def verify_cast_continuity(parent_cast: list, new_cast: list, changes: list) -> dict[str, Any]:
    """Compare declared instances only. Non-cast prop targets and unstructured legacy summary notes never trigger false negatives."""
    raw_before = list(parent_cast or [])
    raw_after = list(new_cast or [])
    after = [_cast_identity(m) for m in raw_after]
    after_tokens = {x for pair in after for x in pair if x}
    change_tokens: set[str] = set()
    for ch in (changes or ()):
        ch_d = ch.to_dict() if isinstance(ch, ArtChange) else ch
        if isinstance(ch_d, dict) and isinstance(ch_d.get("target_ids"), list):
            for t in ch_d["target_ids"]:
                if isinstance(t, (str, int)) and str(t).strip():
                    change_tokens.add(str(t).strip())

    before: list[tuple[str, str]] = []
    unstructured_notes: list[str] = []
    for item in raw_before:
        ident, name = _cast_identity(item)
        if _is_unstructured_legacy_note(item, ident, name) and name not in after_tokens and name not in change_tokens:
            unstructured_notes.append(str(item).strip())
        else:
            before.append((ident, name))

    names = {}
    ids_by_name = {}
    for ident, name in before + after:
        if ident and name:
            names.setdefault(ident, name)
            ids_by_name.setdefault(name, set()).add(ident)
    aliases = {name: next(iter(ids)) for name, ids in ids_by_name.items()
               if len(ids) == 1 and name not in names}

    def roster(rows):
        return dict.fromkeys(ident or aliases.get(name, name) for ident, name in rows if ident or name)

    parent, current = roster(before), roster(after)
    ops = {op: {} for op in ("add", "remove", "preserve", "modify")}
    for change in (changes or ()):
        if isinstance(change, ArtChange):
            change = change.to_dict()
        if not isinstance(change, dict) or not isinstance(change.get("target_ids"), list):
            continue
        op = ops.get(str(change.get("operation")))
        if op is not None:
            for target in change["target_ids"]:
                if isinstance(target, (str, int)) and (key := str(target).strip()):
                    op[aliases.get(key, key)] = None
    added, removed = ops["add"], ops["remove"]
    kept = {k: None for k in parent if k not in removed}
    expected = kept | added
    # Props/regions in modify/preserve (e.g. 'server_emblem') that were never in parent cast are tracked separately, not flagged missing.
    non_cast_targets = [k for k in (ops["preserve"] | ops["modify"]) if k not in parent and k not in current]
    preserved = kept | {k: None for k in (ops["preserve"] | ops["modify"]) if k in parent}
    missing_kept = [names.get(k, k) for k in preserved if k not in current]
    missing_added = [names.get(k, k) for k in added if k not in current]
    still_present = [names.get(k, k) for k in removed if k in current and k not in added]
    comparable = bool(parent) or not unstructured_notes
    consistent = (bool(current) if unstructured_notes and not parent else True) and not (missing_kept or missing_added or still_present)
    return dict(
        parent_count=len(parent),
        new_count=len(current),
        expected_min_count=len(expected),
        comparable=comparable,
        unstructured_parent_notes=unstructured_notes,
        non_cast_targets=non_cast_targets,
        declared_added=list(added),
        declared_removed=list(removed),
        declared_preserved=list(ops["preserve"]),
        missing_preserved_names=missing_kept,
        missing_added_names=missing_added,
        remaining_removed_names=still_present,
        consistent=consistent,
    )


def record_cast_continuity(plan, parent):
    """Expose continuity verification in plan['cast_continuity']; surface in checklist ONLY on genuine continuity mismatch."""
    facts = verify_cast_continuity(parent.cast, plan.get("cast") or [], plan.get("changes") or [])
    plan["cast_continuity"] = facts
    if not facts["consistent"]:
        plan["checklist"] = [*(plan.get("checklist") or []),
                             "Состав по плану правки (до рендера): " + json.dumps(facts, ensure_ascii=False)]


def extract_cast_from_scene_prompt(scene_prompt: str) -> list[str]:
    """Read the historical _scene_with_cast section, wherever it occurs."""
    result = []
    active = False
    for line in (scene_prompt or "").splitlines():
        row = line.strip()
        header = row.strip("#* ").upper()
        if header in ("CAST", "CAST:") or (header.startswith("CAST (") and header.endswith(("):", ")"))):
            active = True
        elif header.startswith("CAST: "):
            active = True
            result.append(row.split(":", 1)[1].strip())
        elif active:
            if not row:
                if result:
                    break
                continue
            if row.startswith("#") or (row.endswith(":") and not row.startswith(("- ", "* "))):
                break
            result.append(row.lstrip("-*• "))
    return result


def generation_cast(plan, scene_prompt):
    cast = plan.get("cast")
    if isinstance(cast, str) and cast.strip().startswith("["):
        # Older plan_json values were Python repr strings, sometimes cut mid-row.
        try:
            cast = ast.literal_eval(cast)
        except (SyntaxError, ValueError, RecursionError):
            cast = None
    if isinstance(cast, list) and cast:
        return cast
    return extract_cast_from_scene_prompt(scene_prompt)


async def resolve_parent_art_state(db, chat_id, entries) -> ParentArtState | None:
    """Only the actual edit base can confer ancestry, never a supporting image."""
    if not entries:
        return None
    entry = entries[0]
    if int(entry.get("slot") or 1) != 1:
        return None
    cid = int(entry.get("chat_id") or chat_id)
    mid = int(entry.get("msg_id") or entry.get("source_msg_id") or 0)
    if not mid or entry.get("kind") not in ("chat_msg", "vault"):
        return None
    native = await db.get_art_spec_by_delivery(cid, mid) if hasattr(db, "get_art_spec_by_delivery") else None
    gen = await db.get_art_generation(cid, mid) if hasattr(db, "get_art_generation") else None
    if not (native or gen):
        return None
    spec = (native or {}).get("spec") or {}
    gen = gen or {}
    plan = spec.get("plan") or gen.get("plan") or {}
    request = (spec.get("brief") or {}).get("original_request") or gen.get("raw_request")
    return ParentArtState(
        chat_id=cid, msg_id=mid, spec_id=(native or {}).get("spec_id"),
        lineage_quality="native" if native else "legacy",
        cast=spec.get("cast") or generation_cast(plan, spec.get("scene_prompt") or gen.get("scene_prompt")),
        chain_spec=spec.get("chain_spec") or gen.get("chain_spec") or ([request] if request else []),
        changes=spec.get("changes") or plan.get("changes") or [],
        invariants=spec.get("invariants") or plan.get("invariants") or [],
    )
