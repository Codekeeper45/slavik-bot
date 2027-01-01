"""ArtPipeline layer: ArtRunner."""
from __future__ import annotations

from .art_base import (
    Any,
    ArtJob,
    ArtRenderService,
    ImageModelSafetyRefusal,
    Optional,
    Path,
    Sequence,
    TelegramClient,
    _refund_job_quota,
    _user_facing_error,
    asyncio,
    emit_event,
    get_bot_version,
    log,
    time,
)
from .art_references import ArtReferences
from .art_director import ArtDirector
from .art_qa import ArtQa
from .art_run_state import ArtRun
from .art_run_stages import (
    stage_references_and_brief,
    stage_generation_prompt,
    stage_render,
    stage_review_and_repair,
    stage_caption_and_send,
    stage_save,
    stage_settle,
)


class ArtRunner(ArtReferences, ArtDirector, ArtQa):
    async def _observed_job(self, run, **params):
        from .flight import bind, record
        from .llm import ihkdev_safety_scope
        from .telemetry import current_turn_id, telemetry_scope, emit_event
        job = params["job"]
        eff_nsfw = await self._effective_allow_nsfw(
            params.get("chat") or {}, params.get("ref_msg_chat_map"), params.get("ref_media_ids"),
            ref_msg_pairs=params.get("ref_msg_pairs"),
        )
        params["effective_allow_nsfw"] = eff_nsfw
        task=current_turn_id()
        with telemetry_scope(turn_id="art-"+job.job_id,chat_id=job.chat_id,user_id=job.user_id,
                             msg_id=job.reply_to_msg_id),ihkdev_safety_scope(
                             allow_nsfw=eff_nsfw, chat_id=int(job.chat_id or 0)
                             ),bind(self.db,params.get("thread_id",0),task):
            emit_event("art_job_started",data=dict(job_id=job.job_id))
            record("art.queued",job=job.job_id)
            try:
                return await run(**params)
            finally:
                if job.delivery_callback is not None:
                    callback, job.delivery_callback = job.delivery_callback, None
                    try:
                        pending = callback(job)
                        if asyncio.iscoroutine(pending):
                            await pending
                    except Exception:
                        log.exception("Art delivery callback failed for %s", job.job_id)
                record("art."+job.status,job=job.job_id,ok=bool(job.artifact or job.delivered))
                emit_event("art_job_finished",data=dict(job_id=job.job_id),ok=bool(job.artifact or job.delivered))

    async def _run_job(
        self,
        *,
        job: ArtJob,
        client: TelegramClient,
        chat: dict[str, Any],
        reply_to_msg_id: int,
        direct_prompt: str,
        participant_names: list[str],
        include_sender_avatar: bool,
        ref_msg_ids: list[int],
        ref_media_ids: list[int],
        ref_urls: Optional[list[str]] = None,
        extra_ref_paths: list[Path],
        use_prompt_master: bool,
        as_sticker: bool = False,
        sticker_emoji: str = "😎",
        thread_id: int = 0,
        ref_notes: str = "",
        edit_mode: bool = False,
        no_refs: bool = False,
        aspect_ratio: str = "",
        inputs: Optional[list[dict]] = None,
        pack: str = "auto",
        size: str = "",
        edit_box: Optional[Sequence[float]] = None,
        mask_path: str = "",
        album: Any = None,
        album_slot: int = -1,
        ref_msg_pairs: Optional[list[tuple[int, int]]] = None,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        participant_chat_id: int = 0,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        effective_allow_nsfw: Optional[bool] = None,
        render_service: Optional[ArtRenderService] = None,
    ) -> None:
        from . import flight
        flight.record("art.started",dict(request=job.raw_request,ask=job.ask,refs=ref_msg_ids),
                      sources=ref_msg_ids or (),job=job.job_id,ms=int((time.time()-job.created_at)*1000))
        job.status = "running"

        if no_refs:
            ref_msg_pairs = []
            ref_msg_ids, ref_media_ids, ref_urls, extra_ref_paths = [], [], [], []
            participant_names, include_sender_avatar = [], False
        t0 = time.monotonic()
        from .llm import current_ihkdev_safety_scope
        if effective_allow_nsfw is None:
            effective_allow_nsfw = await self._effective_allow_nsfw(chat, ref_msg_chat_map, ref_media_ids, ref_msg_pairs=ref_msg_pairs)
        allow_nsfw = bool(effective_allow_nsfw or chat.get("allow_nsfw") or current_ihkdev_safety_scope()["allow_nsfw"])
        chat = {**chat, "allow_nsfw": int(allow_nsfw)}
        run = ArtRun(
            job=job, client=client, chat=chat, reply_to_msg_id=reply_to_msg_id, direct_prompt=direct_prompt,
            participant_names=participant_names, include_sender_avatar=include_sender_avatar,
            ref_msg_ids=ref_msg_ids, ref_media_ids=ref_media_ids, ref_urls=ref_urls,
            extra_ref_paths=extra_ref_paths, use_prompt_master=use_prompt_master, as_sticker=as_sticker,
            sticker_emoji=sticker_emoji, thread_id=thread_id, ref_notes=ref_notes, edit_mode=edit_mode,
            no_refs=no_refs, aspect_ratio=aspect_ratio, inputs=inputs, pack=pack, size=size,
            edit_box=edit_box, mask_path=mask_path, album=album, album_slot=album_slot,
            ref_msg_pairs=ref_msg_pairs, ref_msg_chat_map=ref_msg_chat_map, participant_chat_id=participant_chat_id, allowed_ref_chat_ids=allowed_ref_chat_ids,
            effective_allow_nsfw=effective_allow_nsfw, render_service=render_service,
        )
        run.album_note = ""
        run.t0 = t0
        run.allow_nsfw = allow_nsfw
        run._ref_cmap = {int(k): int(v) for k, v in (ref_msg_chat_map or {}).items()}
        run._allowed_rcids = [int(x) for x in (allowed_ref_chat_ids or ()) if int(x) < 0]
        run.me_uid = getattr(client, "_self_id", None) or 0
        run.concepts_task = None
        run.creative_meta = {}
        try:
            await stage_references_and_brief(self, run)
            await stage_generation_prompt(self, run)
            await stage_render(self, run)
            await stage_review_and_repair(self, run)
            if await stage_caption_and_send(self, run):
                return
            await stage_save(self, run)
            await stage_settle(self, run)
        except asyncio.CancelledError:
            if job.status != "cancelled":
                job.status = "interrupted"
            job.finished_at = time.time()
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, status="cancelled")
            raise  # slot withdrawal happens in _cleanup_art_task, including before first tick
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
            job.finished_at = time.time()
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, status="failed", error=str(e)[:180])
            if album is not None and album_slot >= 0:
                try:
                    await album.withdraw(album_slot)
                except Exception:
                    pass
            await _refund_job_quota(job)
            from .art_journal import save_attempts, sync_job_state
            await sync_job_state(self.db, job, "failed", quota_state="refunded" if job.refunded else "consumed")
            await save_attempts(self.db, run)
            await _report_job_failure(self, run, e)
        finally:
            if run.concepts_task is not None and not run.concepts_task.done():
                run.concepts_task.cancel()


async def _report_job_failure(self, run: ArtRun, e: Exception) -> None:
    """Record the failed job and notify the chat only for Telegram targets."""
    from . import flight

    job = run.job
    reply_to_msg_id = run.reply_to_msg_id
    thread_id = run.thread_id
    art_ms = int((time.monotonic() - run.t0) * 1000)
    flight.record("art.failed",dict(error=type(e).__name__),job=job.job_id,ok=False)
    log.warning("Background art job %s failed: %s", job.job_id, e)
    emit_event(
        "art_job_result",
        chat_id=job.chat_id,
        user_id=job.user_id,
        msg_id=int(reply_to_msg_id or 0),
        turn_id=job.origin_turn_id or f"art-{job.job_id}",
        ok=False,
        ms=art_ms,
        echo_info=True,
        error=str(e)[:240],
        data={
            "job_id": job.job_id,
            "origin_turn_id": job.origin_turn_id or "",
            "model": job.model,
            "refs_count": job.refs_count,
            "prompt_preview": job.raw_request[:140],
            "quota_refunded": job.refunded,
        },
    )
    try:
        await self.db.save_turn_trace(
            chat_id=job.chat_id,
            user_id=job.user_id,
            trigger_msg_id=int(reply_to_msg_id or 0),
            model=job.model or "",
            steps=[{
                "step": 1,
                "tool": "art_failed",
                "args": f"job=#{job.job_id} origin={job.origin_turn_id or '-'}",
                "out": str(e)[:400],
                "ms": art_ms,
                "ok": False,
                "out_len": len(str(e)),
            }],
            prompt_tokens=0,
            cached_tokens=0,
            completion_tokens=0,
            total_ms=art_ms,
            error=str(e)[:300],
            turn_id="art-" + job.job_id,
            trigger_kind="art_bg",
            bot_version=get_bot_version(),
        )
    except Exception:
        pass
    await self.db.log_audit(
        "art_job_error", chat_id=job.chat_id, user_id=job.user_id,
        model=job.model, summary=job.raw_request[:120], error=str(e),
    )
    if run.render_service:
        return
    try:
        mod_say = str(getattr(run, "moderation_say", "") or "").strip()
        if mod_say and isinstance(e, ImageModelSafetyRefusal):
            err_txt_u = mod_say + (" (Лимит за арт вернул.)" if job.refunded else "")
        else:
            err_txt_u = f"Картинка не сгенерировалась ({_user_facing_error(e)})." + (" Лимит за неё вернул." if job.refunded else "")
        err_ids = await self.sender.send_burst(
            run.client, job.chat_id, err_txt_u,
            reply_to=reply_to_msg_id, burst_enabled=False, max_burst=1,
            thread_id=int(thread_id or 0), allow_tg_links=bool(run.chat.get("allow_tg_links", 1)),
        )
        if err_ids and self.db is not None:
            await self.db.save_message(
                chat_id=job.chat_id,
                msg_id=int(err_ids[0]),
                sender_id=int(run.me_uid or 0),
                sender_name=str(getattr(self.settings, "bot_name", "Славик") or "Славик"),
                sender_username="",
                reply_to_msg_id=(None if (int(thread_id or 0) > 0 and reply_to_msg_id == int(thread_id)) else reply_to_msg_id),
                text=err_txt_u,
                is_bot=True,
                thread_id=int(thread_id or 0),
            )
    except Exception:
        pass
