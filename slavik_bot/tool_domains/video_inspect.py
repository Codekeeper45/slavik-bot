"""Native multimodal video inspection mixin (Meta Muse Ember 1.1 fused video+audio + parallel audio STT)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

from ._shared import msg_mime_and_size
from ..harness import record_call_effect, set_call_ok
from ..image_utils import resolve_vision_model


class VideoInspectMixin:
    """Provides `_do_inspect_video` for chat videos, video_notes, GIFs, /workspace files, vault, and URLs."""

    async def _do_inspect_video(
        self,
        *,
        message_id: int = 0,
        url: str = "",
        file_path: str = "",
        media_id: int = 0,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        question: str = "",
    ) -> str:
        """Native multimodal video inspection via stealth/tinsel-alpha + parallel audio STT.
        Supports chat message videos/video_notes/GIFs, /workspace files, media_vault items, and
        public video URLs (YouTube, TikTok, X, Instagram, direct MP4/MKV/WebM)."""
        raw_video: Optional[bytes] = None
        mime = "video/mp4"
        source_label = ""
        mid_inspected = 0
        s0 = max(0.0, float(start_sec or 0.0))
        e0 = max(0.0, float(end_sec or 0.0))

        if int(media_id or 0) > 0 and self.ctx.db is not None:
            item = await self.ctx.db.get_media_item_for_chat(int(media_id), self.ctx.chat_id)
            if not item or not item.get("file_path") or not Path(str(item["file_path"])).is_file():
                set_call_ok(False)
                return f"В медиа-сейфе этого чата не найден видеофайл media_id={int(media_id)}."
            fp = Path(str(item["file_path"]))
            raw_video = await asyncio.to_thread(fp.read_bytes)
            mime = str(item.get("mime_type") or "video/mp4")
            source_label = f"сейф#{int(media_id)} ({fp.name})"
        elif str(file_path or "").strip():
            fp, raw_ws = self._read_ws_file(str(file_path).strip())
            raw_video = raw_ws
            ext = fp.suffix.lower()
            mime_map = {
                ".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
                ".webm": "video/webm", ".avi": "video/x-msvideo", ".gif": "image/gif", ".m4v": "video/mp4",
            }
            mime = mime_map.get(ext, "video/mp4")
            source_label = f"/workspace/{fp.name}"
        elif int(message_id or 0) > 0:
            mid = int(message_id)
            mid_inspected = mid
            msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
            if not msg or not msg.media:
                set_call_ok(False)
                return f"В сообщении #{mid} нет видео/медиа."
            dm, dsize = msg_mime_and_size(msg)
            if dsize and dsize > 55_000_000:
                set_call_ok(False)
                return f"Видео в сообщении #{mid} слишком тяжёлое ({dsize / 1_048_576:.1f} МБ > 55 МБ)."
            raw_video = await self._download_msg_media(msg, max_bytes=55_000_000)
            mime = dm or "video/mp4"
            source_label = f"сообщение #{mid}"
        elif str(url or "").strip().startswith(("http://", "https://")):
            url_s = str(url).strip()
            from ..link_digest import extract_youtube_id
            from ..gemini_web import gemini_watch_youtube, is_available as gemini_yt_available

            if extract_youtube_id(url_s) and gemini_yt_available(getattr(self.ctx, "settings", None)):
                in_director = bool(getattr(self.ctx, "_in_video_director", False))
                gw = await gemini_watch_youtube(
                    url_s,
                    settings=self.ctx.settings,
                    question=question,
                    start_sec=s0,
                    end_sec=e0,
                    timeout=(48.0 if in_director else 65.0),
                )
                if gw.get("ok") and gw.get("text"):
                    win_s = f" | окно={gw['window']}" if gw.get("window") else ""
                    hdr = (
                        f"[ВИДЕО YouTube: «{gw.get('title') or url_s[:60]}» "
                        f"({gw.get('author') or '?'}) | {gw.get('url') or url_s}{win_s} "
                        f"| модель={gw.get('engine')} ({gw.get('latency_sec', '?')}с)]"
                    )
                    out_txt = f"{hdr}\n{gw['text']}".strip()
                    if self.ctx.db is not None:
                        try:
                            from ..search_notebook import record_search_finding
                            await record_search_finding(
                                self.ctx.db,
                                chat_id=self.ctx.chat_id,
                                thread_id=int(self.ctx.thread_id or 0),
                                tool_name="inspect_video",
                                query_summary=f"YouTube {gw.get('title') or gw.get('video_id')}"[:120],
                                compact_digest=f"YouTube {gw.get('title')}: {str(gw['text']).replace(chr(10), ' ').strip()[:240]}"[:360],
                                msg_ids=[],
                                full_payload=out_txt,
                            )
                        except Exception:
                            pass
                    return out_txt

            from ..video_studio import download_external_media
            dl_end = e0 if e0 > s0 + 0.1 else (s0 + 90.0)
            dl = await download_external_media(
                url_s,
                cache_dir=self.ctx.settings.cache_dir,
                start_sec=s0,
                end_sec=dl_end,
                max_height=480,
                audio_only=False,
            )
            if not dl.get("ok") or not dl.get("path"):
                set_call_ok(False)
                return f"Не удалось загрузить видео по ссылке: {dl.get('error') or 'ошибка источника'}."
            fp = Path(dl["path"])
            raw_video = await asyncio.to_thread(fp.read_bytes)
            ext = fp.suffix.lower()
            mime = "video/x-matroska" if ext == ".mkv" else ("video/webm" if ext == ".webm" else "video/mp4")
            source_label = f"{dl.get('platform', 'web')} ({dl.get('title') or url_s[:60]})"
            s0, e0 = 0.0, 0.0
        else:
            set_call_ok(False)
            return "Источник не задан (message_id, url, file_path, media_id)."

        if not raw_video or len(raw_video) < 256:
            set_call_ok(False)
            return f"Не удалось прочитать байты видео ({source_label})."

        vid_mdl = (
            await self.ctx.db.get_setting("video_model", getattr(self.ctx.settings, "default_video_model", "opencode-go/muse-ember-1.1"))
            if self.ctx.db else getattr(self.ctx.settings, "default_video_model", "opencode-go/muse-ember-1.1")
        )
        vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
        aud_mdl = self.ctx.chat.get("audio_model_override") or self.ctx.settings.default_audio_model
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        in_director = bool(getattr(self.ctx, "_in_video_director", False))
        q = (question or "").strip()
        prompt = (
            f"Ответь сжато и точно по фактам на русском по этому видео (таймкоды ключевых моментов, "
            f"видимый текст/таблички, персонажи, действия и качество картинки, без воды): {q}"
            if q else
            "Кратко и точно опиши на русском, что происходит в этом видео по ходу времени (таймкоды сцен, персонажи, "
            "действия, видимый текст/субтитры и главный смысл)."
        )
        if in_director:
            prompt += (" Для проверки монтажа сравни начало, середину и конец с таймкодами. "
                       "Какие движения объектов видны, что меняется только за счёт камеры, где кадр неподвижен?")
        # Run Shazam audio-track identification in parallel for short clips with audio (pure factual metadata!)
        aud_id_task = None
        if raw_video and len(raw_video) <= 20_000_000 and mime != "image/gif":
            from ..media_identify import identify_audio_track
            aud_id_task = asyncio.create_task(
                identify_audio_track(raw_video, start_sec=s0, duration_sec=18.0, timeout=14.0)
            )
        res = await self.ctx.llm.video_describe(
            raw_video,
            mime_type=mime,
            prompt=prompt,
            model=vid_mdl,
            start_sec=s0,
            end_sec=e0,
            include_audio=True,
            audio_model=aud_mdl,
            vision_fallback_model=vis_mdl,
            allow_nsfw=allow_nsfw,
            video_timeout_sec=(42.0 if in_director else 55.0),
        )
        aud_track_note = ""
        if aud_id_task is not None:
            try:
                aud_res = await asyncio.wait_for(aud_id_task, timeout=2.0)
                if isinstance(aud_res, dict) and aud_res.get("ok") and aud_res.get("title"):
                    yr_s = f" ({aud_res['year']})" if aud_res.get("year") else ""
                    url_s = f" | {aud_res['shazam_url']}" if aud_res.get("shazam_url") else ""
                    aud_track_note = f"\n[Распознанный трек (Shazam): {aud_res.get('artist') or '?'} — {aud_res['title']}{yr_s}{url_s}]"
            except Exception:
                aud_id_task.cancel()
        record_call_effect("video", {key: res.get(key) for key in (
            "native_video", "frames_decoded", "visual_status", "audio_status", "model", "error_kind"
        )})
        if not res.get("ok") or not str(res.get("text") or "").strip():
            set_call_ok(False)
            return f"Не удалось проанализировать видео ({source_label}): {res.get('error') or res.get('error_kind') or res.get('fallback_reason') or 'ошибка модели'}." + aud_track_note
        meta = res.get("meta") or {}
        hdr = (
            f"[ВИДЕО: {source_label} | {meta.get('duration', '?')}с, {meta.get('width', '?')}x{meta.get('height', '?')}, "
            f"звук={'да' if meta.get('has_audio') else 'нет'} | модель={res.get('model') or res.get('engine')}, визуал={res.get('visual_status')}, аудио={res.get('audio_status')}]"
        )
        out_txt = f"{hdr}{aud_track_note}\n{res.get('text') or ''}".strip()
        if mid_inspected > 0 and self.ctx.db is not None and res.get("text"):
            try:
                from ..llm import is_usable_vision_desc
                vis_body = str(res.get("visual") or res.get("text") or "").strip()
                existing_row = await self.ctx.db.get_message_by_id(self.ctx.chat_id, mid_inspected) if hasattr(self.ctx.db, "get_message_by_id") else None
                existing_desc = str((existing_row or {}).get("media_desc") or "").strip()
                # Preserve exact factual mashup spoken script header & never overwrite with missing-media stubs
                if not existing_desc.startswith("Мешап (") and (
                    res.get("visual_status") == "observed" or res.get("audio_status") == "transcribed"
                ) and (res.get("visual_status") != "observed" or is_usable_vision_desc(vis_body)):
                    await self.ctx.db.update_message_media_desc(self.ctx.chat_id, mid_inspected, str(res["text"])[:500])
            except Exception:
                pass
        if self.ctx.db is not None and res.get("text"):
            try:
                from ..search_notebook import record_search_finding
                await record_search_finding(
                    self.ctx.db,
                    chat_id=self.ctx.chat_id,
                    thread_id=int(self.ctx.thread_id or 0),
                    tool_name="inspect_video",
                    query_summary=f"видео {source_label}"[:120],
                    compact_digest=f"{source_label}: {str(res['text']).replace(chr(10), ' ').strip()[:260]}"[:360],
                    msg_ids=([mid_inspected] if mid_inspected > 0 else []),
                    full_payload=out_txt,
                )
            except Exception:
                pass
        trig_mid = int(getattr(self.ctx, "msg_id", 0) or 0)
        if mid_inspected > 0 and trig_mid > 0 and mid_inspected != trig_mid:
            out_txt += (
                f"\n[Факт среды: осмотрено видео из сообщения #{mid_inspected}; триггер текущего хода — #{trig_mid}, "
                f"поэтому обычный текстовый ответ уйдёт реплаем на #{trig_mid}.]"
            )
        return out_txt
