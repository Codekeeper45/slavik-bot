"""toster_archive(action="mashup"): a character says a given text in clips from the show, in one call (v11.9).

A shortcut, not a new engine (Owner 08.12): the same sandbox helpers the director calls, in one python_repl run:
fetch_archive_words (phrase runs first, then single words, TTS for the rest) -> build_sentence_mashup ->
verify_mashup -> send_video. No 10-15 director rounds (6-8 min) for a plain «X says Y»: ~1-2 min.
Everything stays in the chat's /workspace (clips, the video, <name>_clips.json), so python_repl or
video_director can edit the result afterwards.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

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
    out = await executor.execute("python_repl", {"code": code})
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
                                "это мем-формат, пометки ломают шутку (решение Owner)."),
            }
        return {"ok": False, "error": "монтаж не дошёл до конца", "repl_tail": str(out)[-900:],
                "next": "собери вручную через python_repl (fetch_archive_words → build_sentence_mashup) или video_director"}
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
        "это мем-формат, пометки ломают шутку (решение Owner)."
        + tts_honesty
    )
    rep["edit_hint"] = (f"правки: python_repl по /workspace/{dst} и {rep.get('clips_json', '')} "
                        "(build_sentence_mashup с другими параметрами, музыка backing_audio_path) или "
                        "video_director(brief=..., mode='mashup') для творческой обработки")
    if rep["ok"] and score < 0.75:
        rep["quality_note"] = f"проверка на слух {score}: не расслышаны {(rep.get('verify') or {}).get('missing')}"
    return rep
