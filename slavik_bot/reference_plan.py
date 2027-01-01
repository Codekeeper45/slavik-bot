"""Route-dependent packing. Logical indices always refer to the original inputs."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from .reference_boards import reference_board


# Only protocol indices: "Image #5", "reference 5", "Images 2, 3 and 5", "Reference images 6 through 25". Never message IDs or 16:9.
_ONE_REF_RE = re.compile(r"(?i)\b((?:image|ref(?:erence)?)(?:\s*#\s*|\s+))(\d+)\b(?!:\d)")
_REF_LIST_RE = re.compile(
    r"(?i)\b(?:reference\s+images|images|references|refs)\s*((?:#|(?<=\s))\s*\d+"
    r"(?:\s*(?:,\s*(?:and\b)?|and\b|&|through\b|to\b|[-–—])\s*#?\d+)*)\b(?!:\d)"
)
_REF_SPAN_RE = re.compile(r"(?i)#?(\d+)(?:\s*(?:through\b|to\b|[-–—])\s*#?(\d+))?")


def remap_ref_numbers(text: str, name: Callable[[list[int]], str], one: Optional[Callable[[re.Match], str]] = None) -> str:
    """Rename reference numbers in a prompt. `name` gets every number of one mention, a range comes expanded.

    Until 01.01 only the singular form was renamed, so "Reference images 6 through 25" kept its old numbers after the pictures were
    packed into boards, and the art sent the model to references that were not there."""
    def _list(match: re.Match) -> str:
        nums: list[int] = []
        for lo, hi in _REF_SPAN_RE.findall(match[1]):
            a, b = int(lo), int(hi or lo)
            nums += range(a, b + 1) if a <= b < a + 100 else [a, b]
        return name(list(dict.fromkeys(nums)))

    parts, pos = [], 0
    single = one or (lambda match: name([int(match[2])]))
    for match in _REF_LIST_RE.finditer(text):
        parts += [_ONE_REF_RE.sub(single, text[pos:match.start()]), _list(match)]
        pos = match.end()
    return "".join(parts) + _ONE_REF_RE.sub(single, text[pos:])


def compile_reference_text(text: str, slot_map: dict[int, str]) -> str:
    """Compile logical protocol mentions once, without renumbering the replacements."""
    def names(numbers):
        return ", ".join(slot_map.get(n, "unavailable reference") for n in numbers)

    return remap_ref_numbers(text, names)


@dataclass(frozen=True)
class ImageCapabilityProfile:
    endpoint: str
    wire_model: str
    max_inputs: int
    max_payload_bytes: int = 24 * 1024 * 1024
    supports_mask: bool = False
    high_res: bool = False


def image_profile(endpoint: str, wire_model: str) -> ImageCapabilityProfile:
    name = wire_model.lower().split("/")[-1]
    if wire_model.lower().startswith("muse/") or endpoint == "muse":
        return ImageCapabilityProfile(endpoint, wire_model, 4)
    if name.startswith("gpt-image-2"):
        return ImageCapabilityProfile(endpoint, wire_model, 16, supports_mask=True, high_res=True)
    return ImageCapabilityProfile(endpoint, wire_model, 14 if name.startswith("gemini") else 6)


class CapacityExceeded(ValueError):
    def __init__(self, profile, required, limit, unit="inputs"):
        self.fact = dict(error="capacity_exceeded", model=profile.wire_model, required=required, limit=limit, unit=unit)
        super().__init__(str(self.fact))


@dataclass(frozen=True)
class LogicalRef:
    kind: str
    data: bytes = field(repr=False)
    mime: str = "image/jpeg"
    label: str = ""
    source: dict = field(default_factory=dict)


@dataclass
class ReferencePlan:
    items: list[LogicalRef]
    edit_mode: bool = False
    pack: str = "auto"

    @classmethod
    def from_images(cls, images, entries=(), *, edit_mode=False, pack="auto"):
        items = []
        for i, (raw, mime) in enumerate(images):
            src = entries[i] if i < len(entries) else {}
            kind = "edit_base" if not i and edit_mode else src.get("kind", "file")
            items.append(LogicalRef(kind, raw, mime, str(src.get("name") or src.get("label") or kind), src))
        return cls(items, edit_mode, pack)

    def layout(self, profile: ImageCapabilityProfile) -> list[tuple[int, ...]]:
        if self.pack not in ("auto", "exact", "pairs", "triples"):
            raise ValueError("invalid pack")
        n = len(self.items)
        first = int(bool(n and (self.edit_mode or self.items[0].kind == "edit_base")))
        slots = [(0,)] if first else []
        singles = [i for i in range(first, n) if self.items[i].kind != "avatar"]
        avatars = [i for i in range(first, n) if self.items[i].kind == "avatar"]
        # Each triple saves two slots. For >48 refs on high-res models (pack="auto"), upgrade packed boards to 2x3 (6 per slot -> up to 96 refs).
        group = {"exact": 1, "pairs": 2}.get(self.pack, 3)
        minimum = first + (n - first + group - 1) // group
        if minimum > profile.max_inputs and self.pack == "auto" and profile.high_res:
            group = 6
            minimum = first + (n - first + group - 1) // group
        if minimum > profile.max_inputs:
            raise CapacityExceeded(profile, minimum, profile.max_inputs)
        if self.pack == "auto":
            if group == 6:
                # Keep as many standalone singles as fit while packing overflow into 6-up boards.
                avail = profile.max_inputs - first
                rem = n - first
                boards_needed = max(1, (rem - avail + 4) // 5)
                packed_count = min(rem, boards_needed * 6)
                # Ensure total slots <= profile.max_inputs
                while (rem - packed_count) + (packed_count + 5) // 6 > avail and packed_count < rem:
                    packed_count = min(rem, packed_count + 1)
            else:
                excess = max(0, n - profile.max_inputs)
                packed_count = excess + (excess + 1) // 2
            pool = (singles + avatars)[n - first - packed_count:]
        elif self.pack == "exact":
            pool = []
        else:
            pool = singles + avatars
        chosen = set(pool)
        slots.extend((i,) for i in range(first, n) if i not in chosen)
        slots.extend(tuple(pool[i:i+group]) for i in range(0, len(pool), group))
        return slots

    def render(self, profile: ImageCapabilityProfile, prompt: str):
        slots = self.layout(profile)
        images, mapping, boards = [], {}, []
        for pos, group in enumerate(slots, 1):
            ids = [f"A{i+1:02d}" for i in group]
            board_id = f"B{pos:02d}" if len(group) > 1 else ""
            if board_id:
                board_layout = "grid2x3" if len(group) > 3 else "row"
                raw, meta = reference_board([self.items[i].data for i in group],
                                            [self.items[i].label for i in group], ids=ids, layout=board_layout)
                if any(t.get("decode_error") for t in meta["tiles"]):
                    raise ValueError(f"unavailable: {board_id} {meta['tiles']}")
                boards.append(dict(board_id=board_id, physical_slot=pos, **meta))
                images.append((raw, meta["mime"]))
            else:
                item = self.items[group[0]]
                images.append((item.data, item.mime))
            for idx, tile_id in zip(group, ids):
                mapping[idx + 1] = dict(physical_slot=pos, board_id=board_id, tile_id=tile_id if board_id else "")
        if boards:
            def one(match):
                slot = mapping.get(int(match[2]))
                if not slot:
                    return match[0]
                tile = " tile " + slot["tile_id"] if slot["tile_id"] else ""
                return f"{match[1]}{slot['physical_slot']}{tile}"

            def name(nums):
                # Pictures on one board are named together: "Image #4 tiles A06, A07, A08, Image #5".
                spots: dict[int, list[str]] = {}
                for n in nums:
                    slot = mapping.get(n)
                    spots.setdefault(slot["physical_slot"] if slot else n, []).extend([slot["tile_id"]] if slot and slot["tile_id"] else [])
                return ", ".join(f"Image #{spot}" + (f" tile{'s' if len(tiles) > 1 else ''} {', '.join(tiles)}" if tiles else "")
                                 for spot, tiles in spots.items())

            prompt = remap_ref_numbers(prompt, name, one)
            prompt += "\n" + "\n".join(
                f"Image #{b['physical_slot']} ({b['board_id']}): " + " | ".join(t["label"] for t in b["tiles"])
                for b in boards
            )
        return images, prompt, dict(logical_refs_submitted=len(self.items), physical_inputs=len(images),
                                    mapping=[mapping[i+1] for i in range(len(self.items))], boards=boards)
