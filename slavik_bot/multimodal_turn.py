"""Turn-local visual evidence. Only the wire adapters materialize data URLs."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from PIL import Image, ImageOps


@dataclass(frozen=True)
class VisualObservation:
    observation_id: str
    source_ref: str
    source_kind: str
    mime: str
    width: int
    height: int
    byte_size: int
    sha256: str
    call_id: str
    round_index: int
    label: str = ""
    crop: tuple[float, ...] | None = None
    pinned: bool = False
    evicted: bool = False

    def fact(self) -> dict:
        fact = dict(ref=self.observation_id, source=self.source_ref, size=[self.width, self.height])
        if self.evicted:
            return dict(fact, evicted=True)
        if self.label:
            fact["label"] = self.label
        if self.crop:
            fact["crop"] = list(self.crop)
        if self.pinned:
            fact["pinned"] = True
        return fact


@dataclass
class _Capture:
    call_id: str
    round_index: int
    frames: dict[str, VisualObservation] = field(default_factory=dict)


_capture: ContextVar[_Capture | None] = ContextVar("visual_capture", default=None)


def begin_visual_capture(call_id: str, round_index: int):
    return _capture.set(_Capture(call_id, round_index))


def end_visual_capture(token):
    _capture.reset(token)


def record_visual_observation(frame: VisualObservation) -> None:
    capture = _capture.get()
    if capture is not None:
        capture.frames[frame.observation_id] = frame


def drain_visual_observations() -> tuple[VisualObservation, ...]:
    capture = _capture.get()
    if capture is None:
        return ()
    frames = tuple(capture.frames.values())
    capture.frames.clear()
    return frames


def _normalize(raw: bytes, crop, cropped: bool):
    if crop is not None and not cropped:
        from .reverse_image_search import apply_image_crop
        raw, _, _ = apply_image_crop(raw, crop, upscale_small=True)
    edge = 1600 if crop is not None else 1280
    with Image.open(io.BytesIO(raw)) as original:
        original.draft("RGB", (edge, edge))
        image = ImageOps.exif_transpose(original)
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image = image.convert("RGB")
        out = io.BytesIO()
        # Preserve fine text/lines losslessly. Large photographic frames use JPEG.
        image.save(out, "PNG", compress_level=3)
        mime = "image/png"
        if out.tell() > 650_000:
            out = io.BytesIO()
            image.save(out, "JPEG", quality=91, subsampling=0)
            mime = "image/jpeg"
        return out.getvalue(), mime, image.size


class ObservationStore:
    """One turn, one event loop. No files or persistent handles.

    Eviction removes a frame from the prompt. Its compressed bytes remain available
    for exact reopen until space is needed. Never silently replace live/pinned pixels.
    """

    def __init__(self, max_bytes: int = 32 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.byte_size = 0
        self.ref_offset = 0
        self._frames: dict[str, VisualObservation] = {}
        self._keys: dict[tuple, str] = {}
        self._data: dict[str, bytes] = {}
        self._closed = False

    def get(self, ref: str) -> VisualObservation | None:
        return self._frames.get(ref)

    def read(self, ref: str) -> bytes:
        if ref not in self._data:
            raise ValueError(f"{ref}: пиксели недоступны в памяти хода")
        return self._data[ref]

    def register(self, raw: bytes, source_ref: str, *, crop=None, cropped=False, **kwargs) -> VisualObservation:
        return self._register(_normalize(raw, crop, cropped), source_ref, crop=crop, **kwargs)

    def _register(self, normalized, source_ref: str, *, source_kind="", crop=None, label="",
                  pinned=False, call_id=None, round_index=None) -> VisualObservation:
        if self._closed:
            raise ValueError("Ход завершён")
        data, mime, (width, height) = normalized
        digest = hashlib.sha256(data).hexdigest()
        box = tuple(crop) if crop is not None else None
        key = (source_ref, digest, box)
        ref = self._keys.get(key, f"img#{self.ref_offset + len(self._frames) + 1}")
        if ref not in self._data:
            if self.byte_size + len(data) > self.max_bytes:
                for old in list(self._data):
                    if self._frames[old].evicted:
                        self.byte_size -= len(self._data.pop(old))
                        if self.byte_size + len(data) <= self.max_bytes:
                            break
            if self.byte_size + len(data) > self.max_bytes:
                raise ValueError("Недостаточно памяти для нового кадра")
            self._data[ref] = data
            self.byte_size += len(data)
            self._keys[key] = ref
            self._frames[ref] = VisualObservation(
                ref, source_ref, source_kind or source_ref.partition(":")[0], mime, width, height,
                len(data), digest, "", 0, label, box, pinned,
            )
        return self.reopen(ref, call_id=call_id, round_index=round_index, pinned=pinned, label=label)

    def reopen(self, ref: str, *, call_id=None, round_index=None, pinned=False, label="") -> VisualObservation:
        self.read(ref)
        old = self._frames[ref]
        cap = _capture.get()
        frame = replace(old, evicted=False, pinned=pinned or old.pinned, label=label or old.label,
                        call_id=call_id if call_id is not None else (cap.call_id if cap else old.call_id),
                        round_index=round_index if round_index is not None else (cap.round_index if cap else old.round_index))
        self._frames[ref] = frame
        record_visual_observation(frame)
        return frame

    def materialize_data_url(self, ref: str) -> str:
        data = self.read(ref)
        return f"data:{self._frames[ref].mime};base64," + base64.b64encode(data).decode("ascii")

    def evict_old_rounds(self, round_index: int) -> None:
        for ref, frame in self._frames.items():
            if not frame.pinned and frame.round_index < round_index - 1:
                self._frames[ref] = replace(frame, evicted=True)

    def close(self):
        self._closed = True
        self._frames.clear()
        self._data.clear()
        self._keys.clear()
        self.byte_size = 0


def native_for_model(chat, model) -> bool:
    from .dm_bridge import is_native_vision_enabled
    from .llm import _model_supports_inline_images
    return is_native_vision_enabled(chat) and _model_supports_inline_images(model)


def native(ctx) -> bool:
    return bool(getattr(ctx, "native_vision_active", False) and getattr(ctx, "observation_store", None))


def pixel_view(ctx, view: str) -> bool:
    if view not in ("auto", "pixels", "both", "describe"):
        raise ValueError("Неизвестный view")
    return native(ctx) and view != "describe"


async def observe(ctx, raw: bytes, source_ref: str, *, crop=None, cropped=False, label="", pin=False) -> dict:
    if not native(ctx):
        return {"ok": False, "error": "native_vision_inactive"}
    try:
        normalized = await asyncio.to_thread(_normalize, raw, crop, cropped)
        frame = ctx.observation_store._register(normalized, source_ref, label=label, crop=crop, pinned=pin)
        return frame.fact()
    except (ValueError, OSError, Image.DecompressionBombError) as exc:
        return {"ok": False, "error": str(exc)}


async def inspect_pixels(ctx, view, raw, source, **kwargs) -> tuple[str, bool]:
    """Return the actual frame fact and whether a separate description is needed."""
    if not pixel_view(ctx, view):
        return "", True
    fact = await observe(ctx, raw, source, **kwargs)
    return json.dumps(fact, ensure_ascii=False), view == "both" or (view == "auto" and "error" in fact)


def text_chars(messages) -> int:
    total = 0
    for m in messages:
        content = m.get("content") or ""
        total += len(content) if isinstance(content, str) else sum(
            len(p.get("text") or "") for p in content if isinstance(p, dict)
        )
        for call in m.get("tool_calls") or ():
            total += len((call.get("function") or {}).get("arguments") or "")
    return total


VISUAL_MAX_ACTIVE_FRAMES = 16
VISUAL_MAX_ACTIVE_BYTES = 6 * 1024 * 1024


class MultimodalTurn:
    """Sidecar to the append-only chat transcript, keyed by protocol call_id."""

    def __init__(self, store: ObservationStore):
        self.store = store
        self.rounds: dict[str, int] = {}
        self.observations: dict[str, tuple[VisualObservation, ...]] = {}
        self.raw: dict[str, tuple[str, list[dict]]] = {}
        self.rejected: set[str | tuple[str, str]] = set()
        self._responses_disabled_all = False
        self._cache_key_disabled_all = False
        self.responses_disabled_routes: set[tuple[str, str]] = set()
        self.cache_key_disabled_routes: set[tuple[str, str]] = set()
        self._restore = None

    @property
    def responses_disabled(self) -> bool:
        return bool(self._responses_disabled_all or self.responses_disabled_routes)

    @responses_disabled.setter
    def responses_disabled(self, value: bool) -> None:
        self._responses_disabled_all = bool(value)
        if not value:
            self.responses_disabled_routes.clear()

    def is_responses_disabled(self, route_key: tuple[str, str] | None = None) -> bool:
        if self._responses_disabled_all:
            return True
        if route_key is None:
            return bool(self.responses_disabled_routes)
        return route_key in self.responses_disabled_routes

    def disable_responses(self, route_key: tuple[str, str] | None = None) -> None:
        if route_key is None:
            self._responses_disabled_all = True
        else:
            self.responses_disabled_routes.add(route_key)

    @property
    def cache_key_disabled(self) -> bool:
        return bool(self._cache_key_disabled_all or self.cache_key_disabled_routes)

    @cache_key_disabled.setter
    def cache_key_disabled(self, value: bool) -> None:
        self._cache_key_disabled_all = bool(value)
        if not value:
            self.cache_key_disabled_routes.clear()

    def is_cache_key_disabled(self, route_key: tuple[str, str] | None = None) -> bool:
        if self._cache_key_disabled_all:
            return True
        if route_key is None:
            return bool(self.cache_key_disabled_routes)
        return route_key in self.cache_key_disabled_routes

    def disable_cache_key(self, route_key: tuple[str, str] | None = None) -> None:
        if route_key is None:
            self._cache_key_disabled_all = True
        else:
            self.cache_key_disabled_routes.add(route_key)

    def bind_context(self, ctx, chat, model, *, isolate_ledger: bool = False):
        """Isolate a nested turn, including cached img# handles, capture, and optionally ledger."""
        fields = dict(observation_store=self.store, observation_cache={}, round_index=0,
                      native_vision_active=native_for_model(chat, model))
        if hasattr(ctx, "tool_cache"):
            fields["tool_cache"] = {}
        if isolate_ledger and hasattr(ctx, "ledger"):
            from .harness import TurnLedger
            fields["ledger"] = TurnLedger()
        previous = {k: getattr(ctx, k) for k in fields if hasattr(ctx, k)}
        token = _capture.set(None)

        def restore():
            _capture.reset(token)
            for key in fields:
                if key in previous:
                    setattr(ctx, key, previous[key])
                else:
                    delattr(ctx, key)

        self._restore = restore
        for key, value in fields.items():
            setattr(ctx, key, value)

    def add_output(self, result: dict):
        items = result.get("raw_output_items")
        calls = result.get("tool_calls")
        if items and calls:
            self.raw[calls[0]["id"]] = (result["model"], items)

    def _evict_frames_before(self, last: int) -> bool:
        changed = False
        self.store.evict_old_rounds(last)
        for cid, frames in list(self.observations.items()):
            if self.rounds.get(cid, last) < last - 1:
                updated = []
                for f in frames:
                    stored = self.store.get(f.observation_id)
                    if (stored and stored.pinned) or f.pinned:
                        updated.append(f)
                    else:
                        if not f.evicted:
                            changed = True
                        updated.append(replace(f, evicted=True))
                self.observations[cid] = tuple(updated)
        return changed

    def evict_visual_if_needed(self, last_round: int | None = None) -> bool:
        active_ids: dict[str, int] = {}
        for frames in self.observations.values():
            for f in frames:
                if f.evicted:
                    continue
                stored = self.store.get(f.observation_id)
                if stored and not stored.evicted:
                    active_ids[f.observation_id] = stored.byte_size
                else:
                    active_ids[f.observation_id] = f.byte_size
        if len(active_ids) <= VISUAL_MAX_ACTIVE_FRAMES and sum(active_ids.values()) <= VISUAL_MAX_ACTIVE_BYTES:
            return False
        last = last_round if last_round is not None else max(self.rounds.values(), default=0)
        return self._evict_frames_before(last)

    def add_tool(self, call_id: str, round_index: int, observations=()):
        self.rounds[call_id] = round_index
        if observations:
            self.observations[call_id] = tuple(observations)
            self.evict_visual_if_needed(round_index)

    def compact(self, messages, handles, results) -> bool:
        last = max(self.rounds.values(), default=0)
        visual_evicted = self.evict_visual_if_needed(last)
        total = text_chars(messages)
        if total < 260_000:
            return visual_evicted
        for i, m in enumerate(messages):
            if total <= 150_000:
                break
            if m.get("role") != "tool" or self.rounds.get(m["tool_call_id"]) == last:
                continue
            text = m["content"]
            if len(text) < 500:
                continue
            # A get_tool_result slice already names its original, accessible res# handle.
            if text.startswith("[res#"):
                m["content"] = text[:380] + "\n[Ранее прочитанный фрагмент сокращён]"
                total -= len(text) - len(m["content"])
                continue
            handle = handles.get(i)
            if not handle:
                handle = handles[i] = f"res#{len(results) + 1}"
                results[handle] = text
            m["content"] = text[:260] + f"\n[Полный вывод: {handle}, {len(results[handle])} симв.]\n" + text[-120:]
            total -= len(text) - len(m["content"])
        self._evict_frames_before(last)
        return True

    def _parts(self, cid, responses):
        text_type = "input_text" if responses else "text"
        for f in self.observations.get(cid, ()):
            yield {"type": text_type, "text": json.dumps(f.fact(), ensure_ascii=False)}
            if f.evicted:
                continue
            if (cid, f.observation_id) in self.rejected:
                yield {"type": text_type, "text": f"[HTTP 400: кадр {f.observation_id} исключён из запроса]"}
                continue
            url = self.store.materialize_data_url(f.observation_id)
            if responses:
                yield {"type": "input_image", "image_url": url}
            else:
                yield {"type": "image_url", "image_url": {"url": url}}

    def chat_messages(self, messages):
        out, parts = [], []
        for i, m in enumerate(messages):
            out.append(m)
            if m["role"] != "tool":
                continue
            cid = m["tool_call_id"]
            if cid in self.observations:
                parts.append({"type": "text", "text": f"call_id={cid}"})
                parts.extend(self._parts(cid, False))
            if parts and (i + 1 == len(messages) or messages[i + 1]["role"] != "tool"):
                out.append({"role": "user", "content": [{"type": "text", "text": "[Кадры инструментов]"}, *parts]})
                parts = []
        return out

    def responses_input(self, messages, model):
        items = []
        for m in messages:
            role = m["role"]
            content = m.get("content") or ""
            if role == "tool":
                cid = m["tool_call_id"]
                output = content
                if cid in self.observations:
                    frames = self.observations[cid]
                    parts = list(self._parts(cid, True))
                    if len(frames) == 1 and not frames[0].evicted:
                        # A single frame needs only one text block, including its provenance.
                        fact = parts.pop(0)["text"]
                        if fact not in content:
                            content = f"{content}\n{fact}"
                    output = [{"type": "input_text", "text": content}, *parts]
                items.append({"type": "function_call_output", "call_id": cid, "output": output})
                continue
            calls = m.get("tool_calls") or []
            if calls:
                previous = self.raw.get(calls[0]["id"])
                if previous and previous[0] == model:
                    items.extend(previous[1])
                    continue
            if isinstance(content, list):
                text_t = "output_text" if role == "assistant" else "input_text"
                content = [
                    {"type": "input_image", "image_url": p["image_url"]["url"]}
                    if p.get("type") == "image_url" else {"type": text_t, "text": p.get("text", "")}
                    for p in content
                ]
            if content or not calls:
                items.append({"role": role, "content": content})
            for call in calls:
                fn = call["function"]
                items.append(dict(type="function_call", call_id=call["id"], name=fn["name"], arguments=fn["arguments"]))
        return items

    def close(self):
        self.raw.clear()
        self.rounds.clear()
        self.rejected.clear()
        self.observations.clear()
        self.store.close()
        if self._restore:
            self._restore()
            self._restore = None
