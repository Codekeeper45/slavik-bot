"""Versioned art facts. A legacy CAST is a plan, never a pixel observation."""
from __future__ import annotations

import ast
import json
import re
from dataclasses import asdict, dataclass, field, fields
from uuid import uuid4

from .reference_plan import remap_ref_numbers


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
    scene: str = ""
    observed: dict = field(default_factory=dict)  # what the checker saw on the delivered picture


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


def compose_render_prompt(prompt: str, cast: list, *, edit_mode: bool = False) -> str:
    """What the painter reads: the director's prose and, for a new scene, one clean line per hero with appearance said once.
    Never appends internal IDs, GROUPS dumps, or untouched-cast blocks onto edit_mode delta prompts."""
    prose, _ = split_cast_section(str(prompt or ""))
    if edit_mode or not cast:
        return prose or str(prompt or "").strip()
    lines: list[str] = []
    for m in cast:
        if isinstance(m, CastMember):
            m = m.to_dict()
        if not isinstance(m, dict):
            s = str(m or "").strip()
            if s:
                lines.append(f"- {s}")
            continue
        raw_refs = m.get("refs") or m.get("ref_ids") or ()
        if not isinstance(raw_refs, list):
            raw_refs = [raw_refs]
        refs = " and ".join(str(r) for r in raw_refs if str(r).strip())
        look_val = m.get("look") or m.get("appearance") or ""
        doing_val = m.get("doing") or ""
        facts = [" ".join(str(v).split()).rstrip(" .;") for v in (look_val, doing_val) if str(v or "").strip()]
        head = f"{m.get('name') or m.get('display_name') or 'Unnamed'}" + (f" (Image {refs})" if refs else "")
        lines.append(f"- {head}" + (": " + "; ".join(facts) if facts else ""))
    if not lines:
        return prose or str(prompt or "").strip()
    return (prose or str(prompt or "").strip()) + "\n\nCAST (who is who, not text for the picture):\n" + "\n".join(lines)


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


_LOOK = ("look", "appearance", "identity_traits", "form")


def _row(record) -> dict | None:
    """A record with fields. Prose lines of old arts have none and cannot be compared."""
    if isinstance(record, JsonRecord):
        return record.to_dict()
    return dict(record) if isinstance(record, dict) else None


def inherit_cast(parent_cast, new_cast, changes) -> tuple[list, dict]:
    """The whole cast of an edited picture and the facts of where it came from. The director's words win; what it left empty about
    a kept hero comes from the parent's row with the same id AND name. Slot numbers are not inherited: they belong to the previous order."""
    old = {i: r for m in parent_cast or () if (r := _row(m)) and (i := _cast_identity(r)[0])}
    names = [_cast_identity(r)[1] for r in old.values()]
    by_name = {name: ident for name, ident in zip(names, old) if name and names.count(name) == 1}
    removed, edits = set(), {}
    for change in map(_row, changes or ()):
        if not change or not isinstance(change.get("target_ids"), list):
            continue
        for target in map(str, change["target_ids"]):
            target = by_name.get(target.strip(), target.strip())
            if change.get("operation") == "remove":
                removed.add(target)
            elif change.get("operation") == "modify" and change.get("description"):
                edits.setdefault(target, []).append(str(change["description"]))

    def inherit(row, ident):
        """The inherited look is one edit old: say what this edit did to it."""
        return {**row, "changed": [*(row.get("changed") or ()), *edits[ident]]} if ident in edits else row

    kept, added, inherited, renamed = {}, [], [], []
    for member in new_cast or ():
        row = _row(member)
        ident, name = _cast_identity(row if row is not None else member)
        ident = ident or by_name.get(name, "")
        if row is None or ident not in old or ident in kept:
            added.append(member if row is None else row)
            continue
        base = old[ident]
        was = _cast_identity(base)[1]
        row.setdefault("id", ident)
        if was and name and was != name:
            renamed.append(dict(id=ident, was=was, now=name))
            row["former"] = dict(name=was, look=next((base[k] for k in _LOOK if base.get(k)), ""))
        elif look := {k: base[k] for k in _LOOK if base.get(k) and not row.get(k)}:
            inherited.append(ident)
            row = inherit({**row, **look, **{k: base[k] for k in ("changed",) if k in base}}, ident)
        kept[ident] = row
    carried = [i for i in old if i not in kept and i not in removed]
    for ident in carried:
        kept[ident] = inherit({**{k: v for k, v in old[ident].items() if k not in ("refs", "ref_ids")}, "carried": True}, ident)
    return [kept[i] for i in old if i in kept] + added, dict(
        comparable=bool(old), parent_rows=len(parent_cast or ()), parent_rows_with_id=len(old),
        new_rows=len(new_cast or ()), declared_removed=sorted(removed & old.keys()),
        not_mentioned=carried, renamed=renamed, appearance_inherited=inherited)


def record_cast_continuity(plan, parent):
    """Keep the whole cast of an edited picture with the facts about it. No verdict, and nothing added for the checker."""
    plan["cast"], plan["cast_continuity"] = inherit_cast(parent.cast, plan.get("cast"), plan.get("changes"))


def past_ref_names(entries) -> dict[int, str]:
    """What the numbered pictures of a finished order were: in the next order `Image 2` is another picture or none at all."""
    names = {}
    for i, entry in enumerate(entries or (), 1):
        if not isinstance(entry, dict):
            continue
        mid = entry.get("msg_id") or entry.get("source_msg_id")
        what = (
            f"аватар {entry.get('name') or ''}" if entry.get("kind") == "avatar"
            else f"сейф #{entry['media_id']} {entry.get('title') or ''}" if entry.get("media_id")
            else f"чат {entry.get('chat_id')} #{mid}" if mid
            else str(entry.get("url") or entry.get("name") or entry.get("label") or entry.get("kind") or "")
        ).strip()
        names[int(entry.get("slot") or i)] = f"прошлый реф: {what}"
    return names


_RU_REF_RE = re.compile(r"(?i)\bреф(?:еренс)?[а-я]*\s*#?\s*(\d+)\b")


def rename_past_refs(value, names: dict[int, str]):
    """The same record with every old picture number said in words."""
    if isinstance(value, str):
        value = _RU_REF_RE.sub(lambda m: f"[{names[int(m[1])]}]" if int(m[1]) in names else m[0], value)
        return remap_ref_numbers(value, lambda nums: ", ".join(f"[{names.get(n, 'прошлый реф')}]" for n in nums))
    if isinstance(value, list):
        return [rename_past_refs(v, names) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: rename_past_refs(v, names) for k, v in value.items() if k not in ("refs", "ref_ids")}
    numbers = value.get("refs") or value.get("ref_ids") or []
    if past := [names.get(int(n), "прошлый реф") if str(n).isdecimal() else str(n)
                for n in (numbers if isinstance(numbers, list) else [numbers])]:
        out["past_refs"] = list(dict.fromkeys([*out.get("past_refs", ()), *past]))
    return out


def _seen_on_delivery(observed) -> dict:
    """The checker's facts about the picture that went to the chat. A glued version has no check of its own: `checked_these_pixels` says so."""
    reports = [r for r in (observed or {}).get("qa_reports") or () if isinstance(r, dict) and isinstance(r.get("report"), dict)]
    if not reports:
        return {}
    digest = observed.get("artifact_id")
    exact = [r for r in reports if digest and r.get("artifact_id") == digest]
    report = (exact or reports)[-1]["report"]
    audit = report.get("cast_audit") if isinstance(report.get("cast_audit"), dict) else {}
    seen = dict(
        delivered=observed.get("delivered") or "", checked_these_pixels=bool(exact), qa_status=observed.get("qa_status") or "",
        order_check=report.get("order_check"), missing=[*(report.get("missing_people") or ()), *(audit.get("missing") or ())],
        duplicates=audit.get("duplicates"), ref_details=report.get("ref_details"), texts=report.get("transcribed_text"),
        defects=report.get("defects"),
    )
    return {k: v for k, v in seen.items() if v not in (None, "", [])}


def split_cast_section(scene_prompt: str) -> tuple[str, list[str]]:
    """The prose of a stored prompt and the rows of its CAST section, wherever the section stands."""
    prose, rows = [], []
    section = ""
    bulleted = False
    for line in (scene_prompt or "").splitlines():
        row = line.strip()
        header = row.strip("#* ").upper()
        if section != "closed" and (header in ("CAST", "CAST:") or header.startswith("CAST: ")
                                    or header.startswith("CAST (") and header.endswith(("):", ")"))):
            section = "open"
            bulleted = False
            if header.startswith("CAST: "):
                rows.append(row.split(":", 1)[1].strip())
            continue
        if section == "open":
            is_bullet = row.startswith(("- ", "* ", "• "))
            if row and not row.startswith("#") and (is_bullet or (not bulleted and not row.endswith(":"))):
                if is_bullet:
                    bulleted = True
                rows.append(row.lstrip("-*• "))
                continue
            if not row and not rows:
                continue
            section = "closed"
        prose.append(line)
    return "\n".join(prose).strip(), rows


def extract_cast_from_scene_prompt(scene_prompt: str) -> list[str]:
    return split_cast_section(scene_prompt)[1]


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
    scene = spec.get("scene_prompt") or gen.get("scene_prompt") or ""
    names = past_ref_names(gen.get("refs") or [r["source"]["metadata"] for r in spec.get("references") or ()])
    cast = spec.get("cast") or generation_cast(plan, scene)
    return ParentArtState(
        chat_id=cid, msg_id=mid, spec_id=(native or {}).get("spec_id"),
        lineage_quality="native" if native else "legacy",
        cast=rename_past_refs(cast, names),
        chain_spec=spec.get("chain_spec") or gen.get("chain_spec") or ([request] if request else []),
        changes=rename_past_refs(spec.get("changes") or plan.get("changes") or [], names),
        invariants=rename_past_refs(spec.get("invariants") or plan.get("invariants") or [], names),
        scene=rename_past_refs(split_cast_section(scene)[0], names),
        observed=rename_past_refs(_seen_on_delivery((native or {}).get("observed")), names),
    )
