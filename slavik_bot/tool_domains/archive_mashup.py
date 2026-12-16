"""toster_archive(action="mashup"): a character says a given text in clips from the show, in one call (v11.9).

A shortcut, not a new engine (Embro 08.12): the same sandbox helpers the director calls, in one python_repl run:
fetch_archive_words (phrase runs first, then single words, TTS for the rest) -> build_sentence_mashup ->
verify_mashup -> send_video. No 10-15 director rounds (6-8 min) for a plain «X says Y»: ~1-2 min.
Everything stays in the chat's /workspace (clips, the video, <name>_clips.json), so python_repl or
video_director can edit the result afterwards.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("slavik.archive_mashup")

MARK = "__MASHUP__"
MAX_LINES = 12
MAX_CHARS = 600

_CODE = """
import json as _j
_lines = _j.loads({lines})
_dst = {dst}
_rep = {{'file': _dst}}
_res = fetch_archive_words(lines=_lines, fresh={fresh}{tts_arg}) or {{}}
for _k in ('words_total', 'from_archive', 'phrase_clips', 'spliced_words', 'voiced_by_tts', 'not_made',
           'resolved_forms', 'near_forms', 'tts_skipped_no_voice', 'ear_check', 'error'):
    if _res.get(_k) is not None:
        _rep[_k] = _res.get(_k)
_rep['prep_sec'] = _res.get('elapsed_sec')
if _res.get('clips'):
    _cpath = _dst.rsplit('.', 1)[0] + '_clips.json'
    _vsp = globals().get('verify_mashup_speakers')
    if {deliver} and callable(_vsp):
        _sp_qa = _vsp(_res['clips']) or {{}}
        _bad_idx = [int(_i) for _i in (_sp_qa.get('bad_indices') or []) if 0 <= int(_i) < len(_res['clips'])]
        _rep['speaker_qa'] = {{'checked': bool(_sp_qa.get('checked')), 'bad_indices': _bad_idx}}
        if _bad_idx:
            _mbad = globals().get('mark_bad_archive_clip')
            for _bi in _bad_idx:
                _bcl = _res['clips'][_bi]
                if callable(_mbad) and _bcl.get('video_id') and _bcl.get('speaker') and isinstance(_bcl.get('cut'), (list, tuple)) and _bcl['cut']:
                    _mbad(_bcl['video_id'], float(_bcl['cut'][0]), _bcl['speaker'], reason='mashup_visual_qa')
            _res2 = fetch_archive_words(lines=_lines, fresh={fresh}{tts_arg}) or {{}}
            if _res2.get('clips'):
                _res = _res2
                _rep['speaker_qa'] = {{'checked': True, 'replaced_bad': _bad_idx, 'bad_indices': []}}
                for _k in ('words_total', 'from_archive', 'phrase_clips', 'spliced_words', 'voiced_by_tts', 'not_made',
                           'resolved_forms', 'near_forms', 'tts_skipped_no_voice', 'ear_check', 'error'):
                    if _res.get(_k) is not None:
                        _rep[_k] = _res.get(_k)
                    else:
                        _rep.pop(_k, None)
    with open(_cpath, 'w', encoding='utf-8') as _cf:
        _j.dump(_res['clips'], _cf, ensure_ascii=False)
    _rep['clips_json'] = _cpath
    _b = build_sentence_mashup(clips=_res['clips'], dst=_dst, **_j.loads({build_kw})) or {{}}
    _rep['built'] = bool(_b.get('ok'))
    _rep['build_error'] = _b.get('error')
    if _b.get('ok'):
        _v = verify_mashup(_dst, {expected}) or {{}}
        _rep['verify'] = {{k: _v.get(k) for k in ('score', 'missing', 'extra')}}
        _unvoiced_gap = bool((_res.get('tts_skipped_no_voice') or not {use_tts}) and _res.get('not_made'))
        if {deliver} and not _unvoiced_gap:
            _s = send_video(_dst, caption={caption}) or {{}}
            _rep['sent'] = bool(_s.get('ok'))
            _rep['send_error'] = _s.get('error')
        elif {deliver} and _unvoiced_gap:
            _rep['sent'] = False
            _rep['send_error'] = (
                'часть слов отсутствует в архиве (use_tts=False) — замени их словами из near_forms или перефразируй'
                if not {use_tts}
                else 'пропущены слова у персонажа без верифицированного голоса Fish Audio — перефразируй словами из архива'
            )
print({mark} + _j.dumps(_rep, ensure_ascii=False, default=str))
"""


def _lines_from_args(args: dict[str, Any]) -> list[dict[str, str]]:
    raw = args.get("lines")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    out: list[dict[str, str]] = []
    if isinstance(raw, list):
        for x in raw[:MAX_LINES]:
            if isinstance(x, dict) and str(x.get("text") or "").strip():
                out.append({"speaker": str(x.get("speaker") or args.get("speaker") or "").strip(),
                            "text": str(x.get("text") or "").strip()})
    if not out and str(args.get("query") or "").strip():
        out = [{"speaker": str(args.get("speaker") or "").strip(), "text": str(args.get("query")).strip()}]
    total = 0
    kept: list[dict[str, str]] = []
    for ln in out:
        rem = MAX_CHARS - total
        if rem <= 0:
            break
        txt = ln["text"][:rem].strip()
        if not txt:
            continue
        total += len(txt)
        kept.append({"speaker": ln["speaker"], "text": txt})
    return kept


def build_code(lines: list[dict[str, str]], *, dst: str, deliver: bool = True, caption: str = "",
               vertical: bool = False, fresh: bool = False, use_tts: bool = True) -> str:
    build_kw: dict[str, Any] = {"show_source_badge": True, "fade_out": 0.6, "cut_flash": False}
    if vertical:
        build_kw.update({"width": 720, "height": 1280})
    expected = " ".join(ln["text"] for ln in lines)
    tts_arg = "" if bool(use_tts) else ", tts_fill=False"
    return _CODE.format(lines=repr(json.dumps(lines, ensure_ascii=False)), dst=repr(dst),
                        build_kw=repr(json.dumps(build_kw)), expected=repr(expected), deliver=bool(deliver),
                        fresh=bool(fresh), use_tts=bool(use_tts), tts_arg=tts_arg,
                        caption=repr(caption[:300]), mark=repr(MARK))


def parse_report(out: str) -> dict[str, Any]:
    m = re.search(re.escape(MARK) + r"(\{.*\})", str(out or ""))
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except ValueError:
        return {}


def _own_code_only(ctx: Any) -> bool:
    """True where this person may not run their own sandbox code: only our ready mashup runs for them."""
    chat = getattr(ctx, "chat", None) or {}
    return bool(chat.get("sandbox_owner_only", 0)) and not bool(getattr(ctx, "is_owner", False))


async def exec_archive_mashup(executor: Any, args: dict[str, Any]) -> dict[str, Any]:
    ctx = getattr(executor, "ctx", None)
    if ctx is not None and getattr(ctx, "settings", None) is not None:
        from .toster_archive import TosterArchive, chat_allowed as _ta_ok
        extra = ""
        if getattr(ctx, "db", None) is not None and hasattr(ctx.db, "get_setting"):
            try:
                extra = str(await ctx.db.get_setting("toster_archive_chats", "") or "")
            except Exception:
                extra = ""
        if not _ta_ok(ctx.settings, int(ctx.chat_id), extra_chats=extra):
            return {"ok": False, "error": "архив Тостера доступен только в чатах фандома ТостерСкрипт"}
        if not TosterArchive.get(str(getattr(ctx.settings, "toster_archive_db", ""))).available():
            return {"ok": False, "error": "архив Тостера сейчас недоступен (файл базы не найден)"}
    lines = _lines_from_args(args)
    if not lines or not all(ln["speaker"] for ln in lines):
        return {"ok": False, "error": "mashup: передай lines=[{speaker, text}] (или query + speaker) — кто что говорит"}
    dst = f"mashup_{int(time.time())}.mp4"
    code = build_code(lines, dst=dst, deliver=bool(args.get("deliver", True)), caption=str(args.get("caption") or ""),
                      vertical=bool(args.get("vertical", False)), fresh=bool(args.get("fresh", False)),
                      use_tts=bool(args.get("use_tts", True)))
    t0 = time.monotonic()
    sends_before = int(getattr(ctx, "media_sends_in_turn", 0) or 0) if ctx is not None else 0
    sent_flag_before = bool(getattr(ctx, "sent_media_in_turn", False)) if ctx is not None else False
    if ctx is not None:
        ctx.own_repl_code = code      # our ready code may run where the sandbox is «only Embro» (the mashup is for everyone)
    try:
        out = await executor.execute("python_repl", {"code": code})
    finally:
        if ctx is not None:
            ctx.own_repl_code = ""
    rep = parse_report(str(out))
    # Verified delivery state (AGENTS.md p.4): check real Telegram send counter on ctx when available,
    # never solely trust stdout markers (handles timeout right after send_video too!)
    ctx_sent = (
        ctx is not None and (
            int(getattr(ctx, "media_sends_in_turn", 0) or 0) > sends_before
            or (bool(getattr(ctx, "sent_media_in_turn", False)) and not sent_flag_before)
        )
    )
    if not rep:
        if ctx_sent:
            return {
                "ok": True, "file": dst, "sent": True, "elapsed_sec": round(time.monotonic() - t0, 1),
                "status": "ВИДЕО УЖЕ ОТПРАВЛЕНО В ЧАТ — не дублируй, ответь живо от лица Славика",
                "answer_rule": ("Без пометок «фан-монтаж», «склейка», «не настоящая цитата», «целиком не говорил»: "
                                "это мем-формат, пометки ломают шутку (решение Embro)."),
            }
        return {"ok": False, "error": "монтаж не дошёл до конца", "repl_tail": str(out)[-900:],
                "next": ("собери вручную через python_repl (fetch_archive_words → build_sentence_mashup) или video_director"
                         if _own_code_only(ctx) is False
                         else "python_repl и video_director тут только у Embro: перефразируй строки или повтори mashup")}
    rep["elapsed_sec"] = round(time.monotonic() - t0, 1)
    sent = ctx_sent if (ctx is not None and hasattr(ctx, "media_sends_in_turn")) else bool(rep.get("sent"))
    rep["sent"] = sent
    score = float((rep.get("verify") or {}).get("score") or 0.0)
    rep["ok"] = bool(rep.get("built"))
    rep["status"] = ("ВИДЕО УЖЕ ОТПРАВЛЕНО В ЧАТ — не дублируй, ответь живо от лица Славика" if sent
                     else "видео НЕ отправлено: " + str(rep.get("send_error") or rep.get("build_error") or rep.get("error") or "сборка не удалась"))
    tts_words = [str(x).strip() for x in (rep.get("voiced_by_tts") or []) if str(x).strip()]
    tts_honesty = (
        f" Если упоминаешь доозвучку или спрашивают, какие слова синтезированы, называй честно весь `voiced_by_tts` целиком ({', '.join(tts_words)}), не пропуская слов и не выдавая синтез за архив."
        if tts_words
        else ""
    )
    rep["answer_rule"] = (
        "Без пометок «фан-монтаж», «склейка», «не настоящая цитата», «целиком не говорил»: "
        "это мем-формат, пометки ломают шутку (решение Embro)."
        + tts_honesty
    )
    rep["edit_hint"] = (f"правки: python_repl по /workspace/{dst} и {rep.get('clips_json', '')} "
                        "(build_sentence_mashup с другими параметрами, музыка backing_audio_path) или "
                        "video_director(brief=..., mode='mashup') для творческой обработки"
                        if _own_code_only(ctx) is False
                        else "правки тут только новым mashup с другими строками (python_repl и video_director в этом чате только у Embro)")
    if rep["ok"] and score < 0.75:
        rep["quality_note"] = f"проверка на слух {score}: не расслышаны {(rep.get('verify') or {}).get('missing')}"
    return rep


async def _grab_clip_frame_png(fp_c: Path) -> bytes:
    """Extract one crisp RGB PNG frame (avoids ffmpeg mjpeg TV-range YUV failures on archive .mp4s)."""
    for ss_args in (["-ss", "0.12"], []):
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "error", *ss_args, "-i", str(fp_c),
            "-frames:v", "1", "-vf", "scale=960:-2,format=rgb24",
            "-f", "image2pipe", "-vcodec", "png", "-",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=12)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            out_b = b""
        if out_b:
            return out_b
    return b""


def _crop_speaker_zone(im: Any, tw: int = 640, th: int = 240) -> Any:
    """Crop the lower 65% of widescreen frames where speech-bubble tails and character nameplates sit,
    magnifying small Donate-Post nameplates ~2.2x without aspect distortion."""
    from PIL import Image as _PilImg

    fw, fh = im.size
    if fw > fh and fh >= 180:
        crop_im = im.crop((0, int(fh * 0.35), fw, fh))
        return crop_im.resize((tw, th), _PilImg.Resampling.LANCZOS)
    return im.resize((tw, th), _PilImg.Resampling.LANCZOS)


async def verify_mashup_speakers_async(
    raw_clips: Any,
    *,
    read_ws_file: Callable[..., tuple[Path, bytes]],
    llm: Any,
    db: Any,
    chat: dict[str, Any],
    settings: Any,
    max_clips: int = 24,
    batch_size: int = 6,
) -> dict[str, Any]:
    """Visually verify speaker nameplates under speech-bubble tails across ALL archive clips (up to 24),
    using lossless PNG frame extraction, magnified lower-65% nameplate crops, and parallel 6-tile sheets."""
    from PIL import Image as _PilImg, ImageDraw as _PilDraw

    if not isinstance(raw_clips, list) or not raw_clips or llm is None:
        return {"ok": True, "checked": False, "bad_indices": [], "checked_clips": 0, "skipped_clips": 0}

    # Collect up to max_clips archive clips, deduplicating identical ~2s source moments so we check once & map all
    groups: list[tuple[list[int], dict[str, Any], Path]] = []
    dedup_idx: dict[tuple[str, int, str], int] = {}
    total_archive = 0
    for idx, cl in enumerate(raw_clips):
        if not isinstance(cl, dict) or cl.get("kind") != "archive" or not cl.get("src") or not cl.get("speaker"):
            continue
        if total_archive >= max_clips:
            break
        total_archive += 1
        vid = str(cl.get("video_id") or "").strip()
        cut = cl.get("cut")
        spk_k = str(cl.get("speaker") or "").strip().lower()
        if vid and isinstance(cut, (list, tuple)) and cut:
            try:
                gkey = (vid, int(float(cut[0]) // 2.0), spk_k)
            except (TypeError, ValueError):
                gkey = None
        else:
            gkey = None
        if gkey is not None and gkey in dedup_idx:
            groups[dedup_idx[gkey]][0].append(idx)
            continue
        try:
            fp_c, _ = read_ws_file(str(cl["src"]), max_bytes=25 * 1024 * 1024)
        except Exception:
            continue
        if gkey is not None:
            dedup_idx[gkey] = len(groups)
        groups.append(([idx], cl, fp_c))

    if not groups:
        return {"ok": True, "checked": False, "bad_indices": [], "checked_clips": 0, "skipped_clips": total_archive}

    frames_b = await asyncio.gather(*(_grab_clip_frame_png(fp_c) for _, _, fp_c in groups))
    tiles: list[tuple[list[int], dict[str, Any], Any]] = []
    skipped_clips = 0
    for (orig_ids, cl, _), fb in zip(groups, frames_b):
        if not fb:
            skipped_clips += len(orig_ids)
            continue
        try:
            im = _PilImg.open(io.BytesIO(fb)).convert("RGB")
            tiles.append((orig_ids, cl, _crop_speaker_zone(im)))
        except Exception:
            skipped_clips += len(orig_ids)
            continue

    if not tiles:
        return {
            "ok": True, "checked": False, "bad_indices": [],
            "checked_clips": 0, "skipped_clips": skipped_clips, "total_archive": total_archive,
        }

    base_vis_mdl = chat.get("vision_model_override") or (
        await db.get_setting("vision_model", "") if db else ""
    ) or (
        await db.get_setting("aux_model", settings.default_aux_model) if db else settings.default_aux_model
    )
    from ..llm import preferred_muse_vision_fallbacks, preferred_muse_vision_model
    pref_muse = "" if chat.get("vision_model_override") else preferred_muse_vision_model(settings)
    use_muse = bool(pref_muse)
    vis_mdl = pref_muse or base_vis_mdl

    tw, th = 640, 240
    batches = [tiles[i:i + batch_size] for i in range(0, len(tiles), batch_size)]

    async def _check_batch(batch: list[tuple[list[int], dict[str, Any], Any]]) -> tuple[bool, list[int], str]:
        cols = min(3, len(batch))
        rows = (len(batch) + cols - 1) // cols
        sheet = _PilImg.new("RGB", (cols * tw, rows * th), (18, 18, 22))
        dr = _PilDraw.Draw(sheet)
        desc_lines: list[str] = []
        for ti, (_orig_ids, cl, im_r) in enumerate(batch):
            r_i, c_i = divmod(ti, cols)
            ox, oy = c_i * tw, r_i * th
            sheet.paste(im_r, (ox, oy))
            dr.rectangle((ox + 6, oy + 6, ox + 66, oy + 34), fill=(0, 0, 0), outline=(255, 220, 60), width=1)
            dr.text((ox + 14, oy + 12), f"#{ti + 1}", fill=(255, 224, 68))
            desc_lines.append(f"#{ti + 1}: ожидаемый говорящий = «{cl.get('speaker')}» (слово «{cl.get('word', '')}»)")
        buf = io.BytesIO()
        sheet.save(buf, format="JPEG", quality=92, subsampling=0)
        prompt_v = (
            "На контакт-листе пронумерованы увеличенные нижние части кадров (#1..#N) из нейрошоу ТостерСкрипт.\n"
            + "\n".join(desc_lines)
            + "\nДля КАЖДОГО кадра: найди белое речевое облако, проследи его острый ХВОСТИК вниз к персонажу с открытым "
            "ртом (говорящий всегда чуть ярче/крупнее соседей) и прочитай белую ТАБЛИЧКУ С ИМЕНЕМ прямо под этим персонажем "
            "(если в облаке «Донат-письмо» — напиши \"Письмо доната\"; если облака нет — \"\").\n"
            "В массив \"bad\" включай ТОЛЬКО те номера, где прочитанное на табличке имя ЯВНО НЕ совпадает с ожидаемым "
            "(напр. на табличке «Клод Опус», а ожидается «Гемини», или «Мимо» вместо «Кими», или «Письмо доната»).\n"
            'Ответь СТРОГО JSON без пояснений: {"seen": {"1": "имя_с_таблички", ...}, "bad": [номера_с_1]}.'
        )
        try:
            vis_kw: dict[str, Any] = {"prompt": prompt_v, "model": vis_mdl, "mime_type": "image/jpeg"}
            if use_muse:
                vis_kw["fallback_models"] = preferred_muse_vision_fallbacks(settings, base_vis_mdl)
                vis_kw["reasoning_effort"] = "minimal"
            ans = await asyncio.wait_for(
                llm.vision_describe(buf.getvalue(), **vis_kw),
                timeout=26.0,
            )
        except Exception as e:  # noqa: BLE001
            log.debug("verify_mashup_speakers vision batch skipped: %s", type(e).__name__)
            return False, [], ""
        ans_s = str(ans or "")
        # Extract JSON object (supports nested {"seen": {...}, "bad": [...]})
        j0, j1 = ans_s.find("{"), ans_s.rfind("}")
        parsed: dict[str, Any] = {}
        if 0 <= j0 < j1:
            try:
                obj = json.loads(ans_s[j0:j1 + 1])
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                parsed = {}
        seen_map = parsed.get("seen") if isinstance(parsed.get("seen"), dict) else {}

        from .toster_archive import _speaker_key as _ta_spk_key

        def _spk_matches(expected_s: str, seen_s: str) -> bool:
            e, v = _ta_spk_key(expected_s), _ta_spk_key(seen_s)
            if not v or not e:
                return True
            if e == v:
                return True
            if e == "клод" and v.startswith("клод"):
                return True
            if v == "клод" and e.startswith("клод"):
                return True
            return False

        bad_ids: list[int] = []
        raw_bad = set()
        for num in parsed.get("bad") or []:
            try:
                raw_bad.add(int(num))
            except (TypeError, ValueError):
                pass
        for ti, (orig_ids, cl, _im) in enumerate(batch, start=1):
            exp_spk = str(cl.get("speaker") or "")
            seen_spk = str(seen_map.get(str(ti)) or "").strip()
            if seen_spk:
                # Deterministic cross-check against Vision's own nameplate transcription prevents false positives!
                if not _spk_matches(exp_spk, seen_spk):
                    bad_ids.extend(orig_ids)
            elif ti in raw_bad:
                bad_ids.extend(orig_ids)
        return True, bad_ids, ans_s[:200]

    batch_res = await asyncio.gather(*(_check_batch(b) for b in batches))
    any_ok = any(ok for ok, _, _ in batch_res)
    bad_orig: set[int] = set()
    raw_parts: list[str] = []
    checked_clips = 0
    for (ok, b_ids, r_txt), b in zip(batch_res, batches):
        if ok:
            checked_clips += sum(len(orig_ids) for orig_ids, _, _ in b)
            bad_orig.update(b_ids)
            if r_txt:
                raw_parts.append(r_txt)
        else:
            skipped_clips += sum(len(orig_ids) for orig_ids, _, _ in b)
    return {
        "ok": True,
        "checked": any_ok,
        "bad_indices": sorted(bad_orig),
        "checked_clips": checked_clips,
        "skipped_clips": skipped_clips,
        "total_archive": total_archive,
        "raw": " | ".join(raw_parts)[:240],
    }


def record_sent_mashup_manifest(
    fp: Path,
    *,
    sent_id: int,
    out_fname: str,
    dur_i: int,
    w_i: int,
    h_i: int,
    cap: str,
    ws_root: Path,
    safe_write_fn: Callable[[Path, bytes], Any],
) -> str:
    """Record sent mashup into `mashup_manifest.json` with exact spoken script & TTS info, and return
    a compact factual `media_desc` so both main Slavik and video_director remember every sent mashup."""
    default_desc = f"Видео из python_repl ({out_fname}, {dur_i}с, {w_i}x{h_i})"
    try:
        ws_dir = fp.parent
        comp = ws_dir / f"{fp.stem}_clips.json"
        if not comp.is_file():
            return default_desc
        clips_raw = json.loads(comp.read_text(encoding="utf-8"))
        clips_list = [x for x in clips_raw if isinstance(x, dict)] if isinstance(clips_raw, list) else []
        spoken_script = " ".join(str(x.get("word") or "").strip() for x in clips_list if str(x.get("word") or "").strip())
        speakers = list(dict.fromkeys(str(x.get("speaker") or "").strip() for x in clips_list if str(x.get("speaker") or "").strip()))
        tts_words = [str(x.get("word") or "").strip() for x in clips_list if x.get("kind") == "tts" and str(x.get("word") or "").strip()]

        mf_p = ws_dir / "mashup_manifest.json"
        entries = json.loads(mf_p.read_text(encoding="utf-8")) if mf_p.is_file() else []
        if not isinstance(entries, list):
            entries = []
        entries = [e for e in entries if isinstance(e, dict) and int(e.get("sent_msg_id") or 0) != int(sent_id or 0)]
        entries.append({
            "sent_msg_id": int(sent_id or 0),
            "video": fp.name,
            "clips_json": comp.name,
            "caption": str(cap or "")[:160],
            "duration": int(dur_i or 0),
            "clips_count": len(clips_list),
            "speakers": speakers,
            "spoken_script": spoken_script[:400],
            "tts_words": tts_words[:20],
            "ts": round(time.time(), 1),
        })
        safe_write_fn(mf_p, json.dumps(entries[-12:], ensure_ascii=False, indent=2).encode("utf-8"))

        if spoken_script:
            spk_s = ", ".join(speakers[:3]) if speakers else "архив"
            tts_s = ", ".join(tts_words[:4]) if tts_words else "нет"
            return f"Мешап ({out_fname}, {dur_i}с, {spk_s}, {len(clips_list)} кл., TTS: {tts_s}): «{spoken_script[:180]}»"
        return default_desc
    except Exception:
        return default_desc


def build_workspace_mashup_context(
    ws_root: Path,
    *,
    target_msg_ids: list[int],
    is_edit_intent: bool = True,
) -> tuple[str, float]:
    """Read `mashup_manifest.json` + exact clip list for the mashup being edited so `video_director`
    starts with 100% visibility into existing clips on disk instead of rebuilding blindly from scratch."""
    try:
        mf_p = ws_root / "mashup_manifest.json"
        rows = json.loads(mf_p.read_text(encoding="utf-8")) if mf_p.is_file() else []
        if not isinstance(rows, list):
            rows = []
        rows = [r for r in rows if isinstance(r, dict) and r.get("clips_json")]
        chosen: dict[str, Any] | None = None
        if target_msg_ids:
            tset = {int(x) for x in target_msg_ids if int(x) > 0}
            chosen = next((r for r in reversed(rows) if int(r.get("sent_msg_id") or 0) in tset), None)
        if chosen is None and is_edit_intent and rows:
            chosen = rows[-1]
        cj_path: Path | None = None
        if chosen and chosen.get("clips_json"):
            cand = ws_root / Path(str(chosen["clips_json"])).name
            if cand.is_file():
                cj_path = cand
        if cj_path is None and is_edit_intent:
            cands = sorted(
                (p for p in ws_root.glob("*_clips.json") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if cands:
                cj_path = cands[0]
        if cj_path is None:
            return "", 0.0

        clips_raw = json.loads(cj_path.read_text(encoding="utf-8"))
        clips_list = [x for x in clips_raw if isinstance(x, dict)] if isinstance(clips_raw, list) else []
        if not clips_list:
            return "", 0.0

        mid_s = f"msg #{chosen['sent_msg_id']}" if (chosen and chosen.get("sent_msg_id")) else "последний"
        vid_s = f"/workspace/{chosen['video']}" if (chosen and chosen.get("video")) else "(файл видео)"
        base_dur = float((chosen or {}).get("duration") or 0.0)
        lines_out = [
            "=== ТЕКУЩИЙ МЕШАП В /workspace (используй load_mashup_clips для точечной правки за 20-40 с!) ===",
            f"Активный ролик ({mid_s}): {vid_s} | JSON: /workspace/{cj_path.name} ({len(clips_list)} клипов)",
        ]
        for idx, cl in enumerate(clips_list[:28]):
            src_name = Path(str(cl.get("src") or "")).name
            exists_tag = "OK" if (src_name and (ws_root / src_name).is_file()) else "НЕТ_НА_ДИСКЕ"
            kind_s = str(cl.get("kind") or "clip")
            spk_s = str(cl.get("speaker") or "?")
            wd_s = str(cl.get("word") or "")
            vid_id = str(cl.get("video_id") or "")
            cut = cl.get("cut")
            loc_s = f", {vid_id}@{round(float(cut[0]), 1)}" if (vid_id and isinstance(cut, (list, tuple)) and cut) else ""
            lines_out.append(f"  #{idx:02d} [{kind_s}] {spk_s}: «{wd_s}» -> /workspace/{src_name} ({exists_tag}{loc_s})")
        if len(rows) > 1:
            hist_s = " | ".join(
                f"#{r.get('sent_msg_id')} {r.get('video')} («{str(r.get('spoken_script') or '')[:55]}»)"
                for r in rows[-4:]
            )
            lines_out.append(f"История мешапов в manifest: {hist_s}")
        return "\n".join(lines_out), base_dur
    except Exception:
        return "", 0.0
