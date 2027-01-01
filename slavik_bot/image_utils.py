"""Pure image, EXIF, alpha-flattening, MIME-sniffing, and aspect-ratio utilities for Vision & Art generation."""
from __future__ import annotations

import io
import logging
import re
from typing import Any, Optional

log = logging.getLogger("slavik.image")

# Image fallback pools (Codex GPT-Image + xAI Grok). Every Gemini on CLIProxy runs on Embro's Antigravity account, and
# he does not use it there because the account can be banned (22.12): no automatic fallback may pick one by itself.
# Embro 01.01: CLIProxy pictures first, IHKDEV only as the spare. `flare` is the small fast model of the family, so it goes last in its group.
FALLBACK_REF_IMAGE_MODELS = (
    "gpt-image-2.6",
    "gpt-image-2.6-sunburst",
    "gpt-image-2.6-flare",
    "gpt-image-2.5",
    "gpt-image-2",
    "custom/gpt-image-2.6-sunburst",
    "custom/gpt-image-2.5-sunburst",
    "custom/gpt-image-2",
    "custom/gpt-image-2.5-flare",
)
FALLBACK_TEXT_IMAGE_MODELS = (
    "gpt-image-2.6",
    "gpt-image-2.6-sunburst",
    "gpt-image-2.6-flare",
    "gpt-image-2.5",
    "custom/gpt-image-2.6-sunburst",
    "grok-imagine-image-2.0",
    "grok-imagine-image-quality",
    "custom/gpt-image-2.5-sunburst",
    "custom/gpt-image-2",
    "custom/gpt-image-2.5-flare",
)


async def resolve_vision_model(
    db: Any,
    chat: Optional[dict[str, Any]],
    settings: Any,
    *,
    fallback: str = "",
) -> str:
    """Resolve the active Vision model honoring per-chat override -> global vision_model -> aux_model -> default."""
    ch = chat if isinstance(chat, dict) else {}
    v_ovr = str(ch.get("vision_model_override") or "").strip()
    if v_ovr:
        return v_ovr
    if db is not None:
        try:
            g_vis = str(await db.get_setting("vision_model", "") or "").strip()
            if g_vis:
                return g_vis
        except Exception:
            pass
    a_ovr = str(ch.get("aux_model_override") or "").strip()
    if a_ovr:
        return a_ovr
    if db is not None:
        try:
            g_aux = str(await db.get_setting("aux_model", "") or "").strip()
            if g_aux:
                return g_aux
        except Exception:
            pass
    return (
        str(fallback or "").strip()
        or str(getattr(settings, "default_aux_model", "") or "").strip()
        or str(getattr(settings, "default_chat_model", "") or "").strip()
    )


def _safe_art_vision_model(cand: str, chat: Optional[dict[str, Any]], settings: Any) -> str:
    """Apply IHKDEV strict-model safety substitution for adult chats consistently across Art Director & Visual QA."""
    ch = chat if isinstance(chat, dict) else {}
    if not bool(ch.get("allow_nsfw", 0)):
        return cand
    from .llm import ihkdev_permissive_substitute, is_ihkdev_strict_model
    if is_ihkdev_strict_model(cand):
        return ihkdev_permissive_substitute(
            cand,
            allow_nsfw=True,
            needs_vision=True,
            has_cliproxy=bool(getattr(settings, "cliproxy_api_key", "")),
            has_openrouter=bool(getattr(settings, "openrouter_api_key", "")),
            has_google=bool(getattr(settings, "google_genai_api_keys", ())),
            custom_models=str(getattr(settings, "custom_llm_models", "") or ""),
        )
    return cand


async def resolve_art_director_model(
    db: Any,
    chat: Optional[dict[str, Any]],
    settings: Any,
    *,
    fallback: str = "",
    include_chat_override: bool = True,
) -> str:
    """Resolve the model for Art Director (`include_chat_override=True`) or default Art QA fallback (`False`):
    - Art Director: per-chat `supervisor_model_override` -> global `art_director_model` -> `resolve_vision_model(...)`.
    - Art QA fallback: global `art_director_model` -> `resolve_vision_model(...)`.

    Keeps fast/cheap incoming media & video parsing (`vision_model`, e.g. `custom/muse-ember-1.1`) decoupled from
    high-precision art staging, reference mapping, spatial logic, and visual QA (e.g. `gpt-6.3-astra` / `gpt-6.1-terra`)."""
    ch = chat if isinstance(chat, dict) else {}
    if include_chat_override:
        s_ovr = str(ch.get("supervisor_model_override") or "").strip()
        if s_ovr:
            return _safe_art_vision_model(s_ovr, ch, settings)
    if db is not None:
        try:
            g_art = str(await db.get_setting("art_director_model", "") or "").strip()
            if g_art:
                return _safe_art_vision_model(g_art, ch, settings)
        except Exception:
            pass
    return _safe_art_vision_model(await resolve_vision_model(db, ch, settings, fallback=fallback), ch, settings)


async def resolve_art_qa_model(
    db: Any,
    chat: Optional[dict[str, Any]],
    settings: Any,
    *,
    fallback: str = "",
) -> str:
    """Resolve the dedicated Visual QA model:
    - global `art_qa_model` (when set, e.g. fast calibrated `gpt-6.1-terra` while Art Director runs `gpt-6.3-astra`)
    - otherwise falls back cleanly to `resolve_art_director_model(..., include_chat_override=False)`."""
    ch = chat if isinstance(chat, dict) else {}
    if db is not None:
        try:
            g_qa = str(await db.get_setting("art_qa_model", "") or "").strip()
            if g_qa:
                return _safe_art_vision_model(g_qa, ch, settings)
        except Exception:
            pass
    return await resolve_art_director_model(db, ch, settings, fallback=fallback, include_chat_override=False)


def _provider_bucket(model_spec: str) -> str:
    ms = str(model_spec or "").strip().lower()
    if ms.startswith("opencode-go/"):
        return "opencode-go"
    if ms.startswith("openrouter/"):
        return "openrouter"
    if ms.startswith("custom/"):
        return "custom"
    if ms.startswith(("gemini-", "google/")):
        return "google"
    return "cliproxy"


def build_vision_fallback_chain(
    primary: str,
    *,
    aux_model: str = "",
    allow_nsfw: bool = False,
    settings: Any = None,
    llm: Any = None,
) -> list[str]:
    """Build a deduplicated cross-provider vision candidate chain so a single provider 429/502
    NEVER drops Art Director or Visual QA into blind text-only mode.

    Strong eyes first: the chosen model, then the CLIProxy trio, and only then the cheap helpers. On the picture exam of 01.01
    (5 bad renders, 4 good ones) `gemini-3.5-flash-lite` noticed 2 bad ones and `gpt-6.1-terra` all 5, yet the cheap model stood
    second here and directed 17 of 23 live orders. It stays in the chain as the wide safety net it was added for (v37.6.2)."""
    raw: list[str] = []
    seen: set[str] = set()

    def _add(m: str) -> None:
        ms = str(m or "").strip()
        if ms and ms not in seen:
            seen.add(ms)
            raw.append(ms)

    p_clean = str(primary or "").strip()
    a_clean = str(aux_model or "").strip()
    p_bucket = _provider_bucket(p_clean)
    a_same_provider = bool(p_clean and a_clean and _provider_bucket(a_clean) == p_bucket)
    a_is_weak_vlm = "deepseek" in a_clean.lower()

    _add(p_clean)

    has_openrouter = bool(getattr(settings, "openrouter_api_key", "")) if settings is not None else False
    has_opencode = bool(getattr(settings, "opencode_go_api_key", "")) if settings is not None else False
    has_cliproxy = bool(getattr(settings, "cliproxy_api_key", "")) if settings is not None else False
    has_google = bool(getattr(settings, "google_genai_api_keys", ())) if settings is not None else False
    has_custom = bool(
        (getattr(settings, "custom_llm_base_url", "") and getattr(settings, "custom_llm_api_key", ""))
        or (getattr(llm, "custom_base_url", "") and getattr(llm, "custom_api_key", ""))
    )

    # No CLIProxy Gemini here: bare `gemini-*` ONLY enters the chain when `has_google` (official API keys) is True.
    if has_cliproxy:
        for cand in ("gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna"):
            _add(cand)

    if a_clean and not a_same_provider and not a_is_weak_vlm:
        _add(a_clean)

    # Strong OpenCode Go multimodal fallbacks: Qwen3.8-Flash (crisp OCR/details) -> Muse Ember 1.1 (fast, $60/mo pool).
    if has_opencode and not (llm is not None and hasattr(llm, "is_opencode_go_cooled") and llm.is_opencode_go_cooled()):
        _add("opencode-go/qwen3.8-flash")
        _add("opencode-go/muse-ember-1.1")

    # Direct official Google GenAI Free Tier pool (never CLIProxy/Antigravity) when official keys are configured.
    if has_google:
        _add("gemini-3.5-flash-lite")

    if has_openrouter:
        _add("openrouter/meta/muse-ember-1.1")

    if has_custom and not allow_nsfw:
        _add("custom/gpt-6.1-terra")

    if a_clean and (a_same_provider or a_is_weak_vlm):
        _add(a_clean)
    if has_opencode and not (llm is not None and hasattr(llm, "is_opencode_go_cooled") and llm.is_opencode_go_cooled()):
        _add("opencode-go/deepseek-v4.1-flash")

    if allow_nsfw:
        from .llm import is_ihkdev_strict_model
        raw = [m for m in raw if not is_ihkdev_strict_model(m)]

    if llm is not None and hasattr(llm, "_order_candidates_by_cooldown") and len(raw) > 1:
        try:
            return list(llm._order_candidates_by_cooldown(raw))
        except Exception:
            pass
    return raw


def _sniff_raw_image_mime(raw: bytes) -> Optional[str]:
    if not raw or len(raw) < 12:
        return None
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _flatten_pil_to_rgb(im: Any, bg_rgb: tuple[int, int, int] = (240, 240, 240)) -> Any:
    """Apply EXIF orientation and composite any alpha/palette transparency onto a clean neutral backdrop (never black)."""
    from PIL import Image as _Img, ImageOps as _ImgOps

    try:
        im = _ImgOps.exif_transpose(im)
    except Exception:
        pass
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    if has_alpha:
        rgba = im.convert("RGBA")
        bg = _Img.new("RGB", rgba.size, bg_rgb)
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return im.convert("RGB")


def flatten_image_for_vision(
    raw: bytes,
    mime: str = "image/jpeg",
    *,
    max_side: int = 1280,
    quality: int = 86,
    bg_rgb: tuple[int, int, int] = (240, 240, 240),
) -> tuple[bytes, str]:
    """Prepare any image for a Vision LLM: EXIF-transpose, neutral alpha-composite, LANCZOS downscale, bounded JPEG."""
    out_mime = _sniff_raw_image_mime(raw) or (mime or "image/jpeg")
    try:
        from PIL import Image as _Img

        with _Img.open(io.BytesIO(raw)) as im:
            im.seek(0)
            exif_orient = 1
            try:
                exif_orient = int((im.getexif() or {}).get(274, 1) or 1)
            except Exception:
                exif_orient = 1
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            needs_reencode = (
                max(im.size) > max_side
                or exif_orient != 1
                or has_alpha
                or out_mime not in ("image/jpeg", "image/png")
                or (out_mime == "image/png" and len(raw) > 250_000)
            )
            if needs_reencode:
                rgb = _flatten_pil_to_rgb(im, bg_rgb=bg_rgb)
                if max(rgb.size) > max_side:
                    rgb.thumbnail((max_side, max_side), _Img.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                return buf.getvalue(), "image/jpeg"
    except Exception:
        pass
    return raw, out_mime


def _normalize_ref_image(
    raw: bytes,
    mime: str = "image/jpeg",
    *,
    max_side: int = 2048,
    max_bytes: int = 4_000_000,
) -> tuple[bytes, str, str]:
    """Normalize a reference image before sending to /images/edits or Gemini multimodal image gen:
    EXIF-transpose, eliminate WebP/GIF mislabelling as .jpg, flatten transparent cutouts cleanly onto neutral #F5F5F5
    when converting to JPEG, and cap dimensions/payload cleanly. Never crashes on stub bytes."""
    sniffed = _sniff_raw_image_mime(raw) or (mime or "image/jpeg").split(";")[0].strip().lower()
    if sniffed not in ("image/jpeg", "image/png", "image/webp"):
        sniffed = "image/jpeg"
    ext_map = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
    try:
        from PIL import Image as _Img, ImageOps as _ImgOps

        with _Img.open(io.BytesIO(raw)) as im:
            im.seek(0)
            exif_orient = 1
            try:
                exif_orient = int((im.getexif() or {}).get(274, 1) or 1)
            except Exception:
                exif_orient = 1
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            if (
                sniffed in ("image/jpeg", "image/png")
                and exif_orient == 1
                and max(im.size) <= max_side
                and len(raw) <= max_bytes
            ):
                return raw, sniffed, ext_map[sniffed]
            im_t = _ImgOps.exif_transpose(im)
            if max(im_t.size) > max_side:
                im_t.thumbnail((max_side, max_side), _Img.Resampling.LANCZOS)
            if has_alpha:
                rgba = im_t.convert("RGBA")
                buf_p = io.BytesIO()
                rgba.save(buf_p, format="PNG", optimize=True)
                p_bytes = buf_p.getvalue()
                if len(p_bytes) <= max_bytes:
                    return p_bytes, "image/png", "png"
            rgb = _flatten_pil_to_rgb(im_t, bg_rgb=(245, 245, 245))
            for q in (93, 86, 78):
                buf_j = io.BytesIO()
                rgb.save(buf_j, format="JPEG", quality=q, optimize=True)
                j_bytes = buf_j.getvalue()
                if len(j_bytes) <= max_bytes or q == 78:
                    return j_bytes, "image/jpeg", "jpg"
    except Exception:
        pass
    return raw, sniffed, ext_map.get(sniffed, "jpg")


def _validate_decoded_image(raw: bytes, fallback_mime: str = "image/png") -> Optional[tuple[bytes, str]]:
    """Verify decoded image bytes are non-empty, valid raster image, real MIME, and not a solid blank failure frame."""
    if not raw or len(raw) < 64:
        return None
    sniffed = _sniff_raw_image_mime(raw)
    try:
        from PIL import Image as _Img

        with _Img.open(io.BytesIO(raw)) as im:
            im.load()
            w, h = im.size
            if w < 1 or h < 1:
                return None
            fmt = (im.format or "").upper()
            fmt_mime = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}.get(fmt)
            out_mime = sniffed or fmt_mime or (fallback_mime if fallback_mime.startswith("image/") else "image/png")
            if w >= 256 and h >= 256:
                rgb_s = im.convert("RGB")
                rgb_s.thumbnail((64, 64))
                extrema = rgb_s.getextrema()
                if all(lo == hi for lo, hi in extrema):
                    log.warning("Rejected flat single-color generated image (%dx%d)", w, h)
                    return None
            return raw, out_mime
    except Exception as e:
        log.warning("Rejected corrupt/unreadable generated image (%d bytes): %s", len(raw), e)
        return None


def _normalize_aspect_ratio(aspect_ratio: str) -> str:
    ar = re.sub(r"\s+", "", str(aspect_ratio or "")).lower()
    aliases = {
        "16:9": "16:9", "landscape": "16:9", "wide": "16:9", "widescreen": "16:9",
        "3:2": "3:2", "4:3": "4:3",
        "9:16": "9:16", "portrait": "9:16", "vertical": "9:16", "tall": "9:16",
        "2:3": "2:3", "3:4": "3:4",
        "1:1": "1:1", "square": "1:1",
        "auto": "auto",
    }
    return aliases.get(ar, "")


# GPT Image 2 and newer take any size with sides in multiples of 16; the older family knows three canvases only.
_REAL_RATIO_SIZES = {"16:9": "1536x864", "9:16": "864x1536", "4:3": "1344x1008", "3:4": "1008x1344"}
_CANVAS_WORDS = {
    "16:9": "wide 16:9 landscape", "3:2": "3:2 landscape", "4:3": "4:3 landscape", "1:1": "1:1 square",
    "3:4": "3:4 portrait", "2:3": "2:3 portrait", "9:16": "tall 9:16 portrait",
}


def _ratio(ar: str) -> float:
    w, h = ar.split(":")
    return int(w) / int(h)


def canvas_words(aspect_ratio: str, size: str = "") -> str:
    """The requested canvas as one line of the prompt, empty when the model is free to choose.

    The gateway behind CLIProxy picks the canvas from the text and ignores the `size` field: on 01.01 wide orders came back square,
    and the same orders with this line came back in the asked ratio 3 times of 3."""
    m = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", str(size or "").strip().lower())
    if m:
        # Proportions only: the exact pixels travel in the `size` field, and a server that refuses them must not read them here.
        shape = int(m[1]) / int(m[2])
        near = min(_CANVAS_WORDS, key=lambda ar: abs(_ratio(ar) / shape - 1))
        if abs(_ratio(near) / shape - 1) > 0.03:
            return f"Canvas: {shape:.2f}:1 {'landscape' if shape > 1 else 'portrait'}."
        aspect_ratio = near
    words = _CANVAS_WORDS.get(_normalize_aspect_ratio(aspect_ratio), "")
    return f"Canvas: {words}." if words else ""


def _aspect_ratio_to_openai_size(aspect_ratio: str, *, edit_mode: bool = False, size: str = "", real_ratio: bool = False) -> str:
    value = (size or "").strip().lower()
    ar = _normalize_aspect_ratio(aspect_ratio)
    if value and value != "auto" and not re.fullmatch(r"[1-9]\d*x[1-9]\d*", value):
        raise ValueError("size: auto or WIDTHxHEIGHT")
    # `auto` means "no exact pixels", it must not cancel a ratio that was asked for (#839680 came out 1312x1199 instead of 2:3).
    if value and not (value == "auto" and ar not in ("", "auto")):
        return value
    if real_ratio and ar in _REAL_RATIO_SIZES:
        return _REAL_RATIO_SIZES[ar]
    if ar in ("16:9", "3:2", "4:3"):
        return "1536x1024"
    if ar in ("9:16", "2:3", "3:4"):
        return "1024x1536"
    if ar == "1:1":
        return "1024x1024"
    if edit_mode or ar == "auto":
        return "auto"
    return "1024x1024"
