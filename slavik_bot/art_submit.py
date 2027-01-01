"""ArtPipeline layer: ArtSubmit."""
from __future__ import annotations

from .art_base import (
    Any,
    ArtJob,
    ArtRenderService,
    Optional,
    Path,
    Sequence,
    TelegramClient,
    _AMENDABLE_STATUSES,
    _refund_job_quota,
    asyncio,
    json,
    log,
    re,
    time,
    uuid,
)
from .art_runner import ArtRunner
from .art_stickers import ArtStickers


class ArtSubmit(ArtRunner, ArtStickers):
    async def cancel_job(self, chat_id, job_id, *, actor_id, is_owner=False):
        for task, (job, spec) in list(self._task_specs.items()):
            if job.chat_id != chat_id or job.job_id != job_id or spec.get("kind") != "art":
                continue
            if not is_owner and (not actor_id or actor_id != job.user_id):
                return {"ok": False, "error": "Чужой заказ"}
            if job.status not in _AMENDABLE_STATUSES or job.delivered or task.done():
                return {"ok": False, "error": "Отмена недоступна", "status": job.status}
            job.status = "cancelled"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            job.finished_at = time.time()
            if job.delivered:
                return {"ok": False, "status": "sent", "error": "Уже отправлено"}
            job.status = "cancelled"
            await _refund_job_quota(job)
            return {"ok": True, "status": "cancelled", "job_id": job_id, "refunded": job.refunded}
        return {"ok": False, "error": "Активный заказ не найден"}

    def get_active_jobs(self, chat_id: int, max_age_sec: Optional[float] = None) -> list[dict[str, Any]]:
        """Return currently running/queued background art jobs for THIS chat so Slavik never spawns duplicates.

        v38.5: Zero arbitrary 180s cutoff — a live job remains visible as long as its real lifecycle status is active.
        """
        now = time.time()
        out: list[dict[str, Any]] = []
        for j in self.jobs:
            if int(j.chat_id) != int(chat_id):
                continue
            if j.status in (*_AMENDABLE_STATUSES, "delivering"):
                if max_age_sec is not None and (now - float(j.created_at or 0.0)) > float(max_age_sec):
                    continue
                d = j.to_dict()
                d["age_sec"] = max(0, int(now - float(j.created_at or now)))
                d["heartbeat_age_sec"] = max(0, int(now - float(j.last_heartbeat_at or j.created_at or now)))
                out.append(d)
        return out

    def running_twin(self, *, chat_id: int, user_id: int, raw_request: str, project_id="", **refs: Any) -> Optional[ArtJob]:
        """The very same order (text and references) of this person that is still being drawn: a repeated call."""
        def _norm(t: Any) -> str:
            return re.sub(r"\s+", " ", str(t or "")).strip().lower()

        for job, spec in self._task_specs.values():
            if (
                spec.get("kind") == "art" and job.project_id == project_id
                and int(spec.get("chat_id") or 0) == int(chat_id)
                and int(spec.get("user_id") or 0) == int(user_id)
                and _norm(spec.get("raw_request")) == _norm(raw_request)
                and all(spec.get(k) == v for k, v in refs.items())
            ):
                return job
        return None

    def attach_clarification_to_active_job(
        self,
        chat_id: int,
        clarification: str,
        *,
        user_id: int = 0,
        is_owner: bool = False,
        target_job_id: str = "",
        reply_to_msg_id: int = 0,
        exact_caption: Optional[str] = None,
        max_age_sec: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Attach a mid-generation user clarification to a specific active in-flight ArtJob (#2112).

        - Enforces author/owner authorization (same boundary as `cancel_job`): a non-owner cannot
          amend another user's active art order.
        - v38.5: Zero arbitrary 150s cutoff — any live amendable job is reachable by lifecycle status.
        - Pre-render (`stage_generation_started=False`): folds straight into `job.raw_request` (`folded=True`).
        - Post-render-start (`stage_generation_started=True`): queues a real follow-up `clarification_edit`
          pass executed automatically right after the first render finishes (`queued_late_edit=True`), so
          clarifications are NEVER accepted and silently lost!
        """
        clar = re.sub(r"\s+", " ", str(clarification or "")).strip()[:1200]
        if not clar:
            return None
        now = time.time()
        uid_i = int(user_id or 0)
        cands = [
            j for j in self.jobs
            if int(j.chat_id) == int(chat_id)
            and j.status in _AMENDABLE_STATUSES
            and (target_job_id or max_age_sec is None or (now - float(j.created_at or 0.0)) <= float(max_age_sec))
        ]
        if not cands:
            return None
        job = None
        if target_job_id:
            job = next((j for j in reversed(cands) if j.job_id == target_job_id), None)
            if job is None:
                return None  # that very order is finished or unknown: never amend somebody else's instead
            if not is_owner and (not uid_i or int(job.user_id) != uid_i):
                return {"ok": False, "denied": True, "job_id": job.job_id, "error": "Чужой заказ"}
        else:
            if not is_owner:
                if not uid_i:
                    return None
                cands = [j for j in cands if int(j.user_id) == uid_i]
                if not cands:
                    return None
            if reply_to_msg_id:
                job = next((j for j in reversed(cands) if int(j.reply_to_msg_id or 0) == int(reply_to_msg_id)), None)
            if job is None and uid_i:
                job = next((j for j in reversed(cands) if int(j.user_id) == uid_i), None)
            if job is None:
                job = cands[-1]
        if exact_caption is not None:
            job.ask["exact_caption"] = exact_caption
        is_new = clar not in job.pending_clarifications
        if is_new:
            job.pending_clarifications.append(clar)
            job.requested_revision += 1
            job.touch()
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, requested_revision=job.requested_revision, summary=job.raw_request[:160])
        age_sec = max(0, int(now - float(job.created_at or now)))
        if not job.stage_generation_started:
            if is_new:
                job.raw_request = f"{job.raw_request}\nУточнение по ходу: {clar}"
            return {
                "ok": True,
                "job_id": job.job_id,
                "folded": True,
                "queued_late_edit": False,
                "status": job.status,
                "age_sec": age_sec,
                "raw_request": job.raw_request[:140],
            }
        return {
            "ok": True,
            "job_id": job.job_id,
            "folded": False,
            "queued_late_edit": True,
            "status": job.status,
            "age_sec": age_sec,
            "raw_request": job.raw_request[:140],
        }

    def spawn_background_art(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        chat_id: int,
        reply_to_msg_id: int,
        user_id: int,
        user_name: str,
        raw_request: str,
        direct_prompt: str = "",
        participant_names: Optional[list[str]] = None,
        include_sender_avatar: bool = False,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        extra_ref_paths: Optional[list[Path]] = None,
        refs_planned: Optional[list[str]] = None,
        use_prompt_master: bool = True,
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
        ask: Optional[dict[str, Any]] = None,
        ref_msg_pairs: Optional[list[tuple[int, int]]] = None,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        participant_chat_id: int = 0,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        render_service: Optional[ArtRenderService] = None,
        job_id: str = "",
    ) -> ArtJob:
        job = ArtJob(
            project_id=render_service.target.project_id if render_service else "",
            job_id=(str(job_id or "").strip()[:32] or uuid.uuid4().hex[:8]),
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=raw_request,
            refs_planned=list(refs_planned or []),
            reply_to_msg_id=int(reply_to_msg_id or 0),
            ask={k: v for k, v in dict(ask or {}).items() if k in ("msg_id", "author", "text", "reply_to", "exact_caption", "composition")},
        )
        self.jobs.append(job)
        if len(self.jobs) > 60:
            self.jobs = self.jobs[-60:]
        if getattr(self, "ops", None) is not None:
            self.ops.register(
                op_id=job.job_id,
                kind="art",
                chat_id=job.chat_id,
                user_id=job.user_id,
                user_name=job.user_name,
                trigger_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                status=job.status,
                summary=job.raw_request[:160],
                started_at=job.created_at,
            )

        task = asyncio.create_task(
            self._observed_job(self._run_job,
                render_service=render_service,
                job=job,
                client=client,
                chat=chat,
                reply_to_msg_id=reply_to_msg_id,
                direct_prompt=direct_prompt,
                participant_names=participant_names or [],
                include_sender_avatar=include_sender_avatar,
                ref_msg_ids=ref_msg_ids or [],
                ref_media_ids=ref_media_ids or [],
                ref_urls=ref_urls or [],
                extra_ref_paths=extra_ref_paths or [],
                use_prompt_master=use_prompt_master,
                as_sticker=bool(as_sticker),
                sticker_emoji=(sticker_emoji or "😎")[:4],
                thread_id=int(thread_id or 0),
                ref_notes=str(ref_notes or "").strip()[:6000],
                edit_mode=bool(edit_mode),
                no_refs=bool(no_refs),
                aspect_ratio=str(aspect_ratio or "").strip(),
                inputs=inputs, pack=pack, size=size, edit_box=edit_box, mask_path=mask_path,
                album=album if not as_sticker else None,
                album_slot=int(album_slot),
                ref_msg_pairs=list(ref_msg_pairs or []),
                ref_msg_chat_map=dict(ref_msg_chat_map or {}),
                participant_chat_id=participant_chat_id,
                allowed_ref_chat_ids=list(allowed_ref_chat_ids or []),
            )
        )
        if render_service:
            job.render_task = task
        self._tasks.add(task)
        if getattr(self, "ops", None) is not None:
            self.ops.bind_task(job.job_id, task)
        self._task_specs[task] = (
            job,
            {
                "kind": "art",
                "job_id": job.job_id,
                "execution_key": f"{int(chat_id)}:{job.job_id}:art",
                "created_at": job.created_at,
                "chat_id": int(chat_id),
                "reply_to_msg_id": int(reply_to_msg_id or 0),
                "user_id": int(user_id or 0),
                "user_name": str(user_name or ""),
                "raw_request": str(raw_request or ""),
                "direct_prompt": str(direct_prompt or ""),
                "participant_chat_id": participant_chat_id,
                "participant_names": list(participant_names or []),
                "include_sender_avatar": bool(include_sender_avatar),
                "ref_msg_ids": list(ref_msg_ids or []),
                "ref_media_ids": list(ref_media_ids or []),
                "ref_urls": list(ref_urls or []),
                "extra_ref_paths": [str(p) for p in (extra_ref_paths or [])],
                "refs_planned": list(refs_planned or []),
                "use_prompt_master": bool(use_prompt_master),
                "as_sticker": bool(as_sticker),
                "sticker_emoji": (sticker_emoji or "😎")[:4],
                "thread_id": int(thread_id or 0),
                "ref_notes": str(ref_notes or "").strip()[:6000],
                "edit_mode": bool(edit_mode),
                "no_refs": bool(no_refs),
                "aspect_ratio": str(aspect_ratio or "").strip(),
                "inputs": inputs or [], "pack": pack, "size": size, "edit_box": edit_box, "mask_path": mask_path,
                "ask": dict(job.ask),
                "allowed_ref_chat_ids": list(allowed_ref_chat_ids or []),
                "ref_msg_pairs": list(ref_msg_pairs or []),
                "ref_msg_chat_map": {str(k): int(v) for k, v in (ref_msg_chat_map or {}).items()},
            },
        )

        def _cleanup_art_task(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            self._task_specs.pop(t, None)
            # Cancellation before the coroutine's first tick bypasses its exception handler.
            if t.cancelled() and album is not None and album_slot >= 0:
                asyncio.create_task(album.withdraw(album_slot))
            if not self._draining:
                if mask_path and Path(mask_path).parent == self.settings.cache_dir and Path(mask_path).name.startswith("art_mask_"):
                    Path(mask_path).unlink(missing_ok=True)
                self._schedule_pending_sync()

        task.add_done_callback(_cleanup_art_task)
        self._schedule_pending_sync()
        return job

    def spawn_sticker_pack_sheet(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        chat_id: int,
        reply_to_msg_id: int,
        user_id: int,
        user_name: str,
        raw_request: str,
        count: int = 4,
        emotions: Optional[list[str]] = None,
        participant_names: Optional[list[str]] = None,
        include_sender_avatar: bool = False,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        custom_pack_title: str = "",
        thread_id: int = 0,
        ref_msg_pairs: Optional[list[tuple[int, int]]] = None,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        participant_chat_id: int = 0,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        render_service: Optional[ArtRenderService] = None,
        job_id: str = "",
    ) -> ArtJob:
        """Generate a consistent 2x2 (4) or 3x2 (6) sticker sheet in 1 single generation, slice into individual
        512x512 die-cut RGBA WebP stickers, upload ALL to Slavik's pack (or a brand-new themed pack), and post preview + link."""
        n = 6 if int(count or 4) >= 5 else 4
        job = ArtJob(
            project_id=render_service.target.project_id if render_service else "",
            job_id=(str(job_id or "").strip()[:32] or uuid.uuid4().hex[:8]),
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=f"[SET x{n}] {raw_request}"[:140],
        )
        self.jobs.append(job)
        if len(self.jobs) > 60:
            self.jobs = self.jobs[-60:]
        if getattr(self, "ops", None) is not None:
            self.ops.register(
                op_id=job.job_id,
                kind="art",
                chat_id=job.chat_id,
                user_id=job.user_id,
                user_name=job.user_name,
                trigger_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                status=job.status,
                summary=job.raw_request[:160],
                started_at=job.created_at,
            )
        task = asyncio.create_task(
            self._observed_job(self._run_sticker_sheet_job,
                render_service=render_service,
                job=job,
                client=client,
                chat=chat,
                reply_to_msg_id=reply_to_msg_id,
                raw_request=raw_request,
                count=n,
                emotions=list(emotions or []),
                participant_names=list(participant_names or []),
                include_sender_avatar=bool(include_sender_avatar),
                ref_msg_ids=list(ref_msg_ids or []),
                ref_media_ids=list(ref_media_ids or []),
                ref_urls=list(ref_urls or []),
                custom_pack_title=(custom_pack_title or "").strip()[:60],
                thread_id=int(thread_id or 0),
                ref_msg_pairs=list(ref_msg_pairs or []),
                ref_msg_chat_map=dict(ref_msg_chat_map or {}),
                participant_chat_id=participant_chat_id,
                allowed_ref_chat_ids=list(allowed_ref_chat_ids or []),
            )
        )
        if render_service:
            job.render_task = task
        self._tasks.add(task)
        if getattr(self, "ops", None) is not None:
            self.ops.bind_task(job.job_id, task)
        self._task_specs[task] = (
            job,
            {
                "kind": "sticker_sheet",
                "job_id": job.job_id,
                "execution_key": f"{int(chat_id)}:{job.job_id}:sticker_sheet",
                "created_at": job.created_at,
                "chat_id": int(chat_id),
                "reply_to_msg_id": int(reply_to_msg_id or 0),
                "user_id": int(user_id or 0),
                "user_name": str(user_name or ""),
                "raw_request": str(raw_request or ""),
                "count": int(n),
                "emotions": list(emotions or []),
                "participant_chat_id": participant_chat_id,
                "participant_names": list(participant_names or []),
                "include_sender_avatar": bool(include_sender_avatar),
                "ref_msg_ids": list(ref_msg_ids or []),
                "ref_media_ids": list(ref_media_ids or []),
                "ref_urls": list(ref_urls or []),
                "ref_msg_pairs": list(ref_msg_pairs or []),
                "ref_msg_chat_map": {str(k): int(v) for k, v in (ref_msg_chat_map or {}).items()},
                "allowed_ref_chat_ids": list(allowed_ref_chat_ids or []),
                "custom_pack_title": (custom_pack_title or "").strip()[:60],
                "thread_id": int(thread_id or 0),
            },
        )

        def _cleanup_sheet_task(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            self._task_specs.pop(t, None)
            if not self._draining:
                self._schedule_pending_sync()

        task.add_done_callback(_cleanup_sheet_task)
        self._schedule_pending_sync()
        return job

    async def drain_active_jobs(self, timeout: float = 25.0) -> dict[str, int]:
        """Gracefully wait for active art/sticker tasks before shutdown.
        Any undelivered task still running after timeout is persisted to SQLite BEFORE cancellation
        and cancelled with a strictly bounded wait (never blocks shutdown on stuck tasks)."""
        active = [t for t in list(self._tasks) if not t.done()]
        if not active:
            await self._sync_pending_art_jobs(timeout=3.0)
            return {"drained": 0, "persisted": 0}
        log.info("Draining %d active art job(s) before shutdown (timeout=%.0fs)...", len(active), timeout)
        self._draining = True
        try:
            done, pending = await asyncio.wait(active, timeout=max(0.0, float(timeout)))
            pending_entries: list[tuple[ArtJob, dict[str, Any]]] = []
            for t in pending:
                entry = self._task_specs.get(t)
                if entry:
                    pending_entries.append(entry)
            # Write-ahead persist BEFORE cancelling so even a slow/stuck cancellation never loses pending jobs!
            persisted_specs: list[dict[str, Any]] = []
            for job, spec in pending_entries:
                if not job.project_id and not job.delivered and job.status != "delivering":
                    job.status = "interrupted"
                    job.finished_at = time.time()
                    persisted_specs.append(spec)
            persisted_count = 0
            if persisted_specs:
                try:
                    await asyncio.wait_for(
                        self.db.set_setting("pending_art_jobs", json.dumps(persisted_specs, ensure_ascii=False)),
                        timeout=4.0,
                    )
                    persisted_count = len(persisted_specs)
                    log.info("Persisted %d interrupted art job(s) for auto-resume on next start", persisted_count)
                except Exception as e:
                    log.warning("Failed to persist interrupted art jobs: %s", e)
            else:
                try:
                    await asyncio.wait_for(self.db.set_setting("pending_art_jobs", ""), timeout=3.0)
                except Exception:
                    pass
            for t in pending:
                t.cancel()
            if pending:
                # Use asyncio.wait (NOT wait_for(gather)) so shutdown strictly respects the 3s bound!
                await asyncio.wait(pending, timeout=3.0)
            return {"drained": len(done), "persisted": persisted_count}
        finally:
            self._draining = False

    async def resume_interrupted_jobs(self, client: TelegramClient, max_age_sec: float = 600.0) -> int:
        """Resume any art/sticker jobs that were interrupted by a service restart within max_age_sec."""
        raw = ""
        try:
            raw = str(await self.db.get_setting("pending_art_jobs", "") or "").strip()
        except Exception:
            return 0
        if not raw:
            return 0
        # Always clear immediately so a crash/bad payload can NEVER cause an infinite resume loop!
        try:
            await self.db.set_setting("pending_art_jobs", "")
        except Exception:
            pass
        try:
            specs = json.loads(raw)
        except Exception:
            return 0
        if not isinstance(specs, list):
            return 0
        now = time.time()
        resumed = 0
        remaining_specs: list[dict[str, Any]] = []
        seen_resume_keys: set[str] = set()
        for idx_sp, sp in enumerate(specs):
            if not isinstance(sp, dict):
                continue
            created = float(sp.get("created_at") or 0.0)
            if created and (now - created) > max_age_sec:
                continue
            if resumed >= 5:
                remaining_specs.append(sp)
                continue
            cid = int(sp.get("chat_id") or 0)
            if not cid:
                continue
            _rmid = int(sp.get("reply_to_msg_id") or 0)
            _rkind = str(sp.get("kind") or "art")
            _sp_jid = str(sp.get("job_id") or "").strip()
            _ekey = str(sp.get("execution_key") or "").strip()
            # Wave 4: Deduplicate by job_id/execution_key so multi-page series sharing one reply_to_msg_id
            # never collapse into one job; fall back to legacy (cid, reply_to_msg_id, kind) only when job_id is absent.
            if _ekey:
                _rkey = _ekey
            elif _sp_jid:
                _rkey = f"{cid}:{_sp_jid}:{_rkind}"
            elif _rmid > 0:
                _rkey = f"legacy:{cid}:{_rmid}:{_rkind}"
            else:
                _rkey = f"anon:{cid}:{idx_sp}:{_rkind}"
            if _rkey in seen_resume_keys:
                continue
            seen_resume_keys.add(_rkey)
            # Check durable art_job_state so an already-delivered job NEVER double-sends after a crash/restart!
            if _sp_jid and hasattr(self.db, "get_art_job_state"):
                try:
                    prev_state = await self.db.get_art_job_state(cid, _sp_jid)
                    if prev_state and (
                        str(prev_state.get("stage") or "") in ("delivered", "settled", "cancelled")
                        or int(prev_state.get("delivered_msg_id") or 0) > 0
                    ):
                        log.info("Skipping resume for already-delivered job %s (chat=%s)", _sp_jid, cid)
                        continue
                except Exception:
                    pass
            try:
                chat = await self.db.get_chat(cid)
            except Exception as e:
                log.warning("Transient DB error loading chat=%s for art resume: %s", cid, e)
                remaining_specs.append(sp)
                continue
            if not chat or not chat.get("enabled") or not chat.get("allow_art", 1):
                continue
            try:
                if sp.get("kind") == "sticker_sheet":
                    if not chat.get("allow_stickers", 1):
                        continue
                    self.spawn_sticker_pack_sheet(
                        client=client,
                        chat=chat,
                        chat_id=cid,
                        reply_to_msg_id=int(sp.get("reply_to_msg_id") or 0),
                        user_id=int(sp.get("user_id") or 0),
                        user_name=str(sp.get("user_name") or ""),
                        raw_request=str(sp.get("raw_request") or ""),
                        count=int(sp.get("count") or 4),
                        emotions=list(sp.get("emotions") or []),
                        participant_chat_id=int(sp.get("participant_chat_id") or 0),
                        participant_names=list(sp.get("participant_names") or []),
                        include_sender_avatar=bool(sp.get("include_sender_avatar", False)),
                        ref_msg_ids=[int(x) for x in (sp.get("ref_msg_ids") or []) if str(x).isdigit()],
                        ref_media_ids=[int(x) for x in (sp.get("ref_media_ids") or []) if str(x).isdigit()],
                        ref_urls=list(sp.get("ref_urls") or []),
                        ref_msg_pairs=[(int(c), int(m)) for c, m in sp.get("ref_msg_pairs") or []],
                        ref_msg_chat_map={int(k): int(v) for k, v in (sp.get("ref_msg_chat_map") or {}).items()},
                        allowed_ref_chat_ids=list(sp.get("allowed_ref_chat_ids") or []),
                        custom_pack_title=str(sp.get("custom_pack_title") or ""),
                        thread_id=int(sp.get("thread_id") or 0),
                        job_id=_sp_jid,
                    )
                else:
                    extra_paths = [Path(p) for p in (sp.get("extra_ref_paths") or []) if p and Path(p).is_file()]
                    self.spawn_background_art(
                        client=client,
                        chat=chat,
                        chat_id=cid,
                        reply_to_msg_id=int(sp.get("reply_to_msg_id") or 0),
                        user_id=int(sp.get("user_id") or 0),
                        user_name=str(sp.get("user_name") or ""),
                        raw_request=str(sp.get("raw_request") or ""),
                        direct_prompt=str(sp.get("direct_prompt") or ""),
                        participant_chat_id=int(sp.get("participant_chat_id") or 0),
                        participant_names=list(sp.get("participant_names") or []),
                        include_sender_avatar=bool(sp.get("include_sender_avatar", False)),
                        ref_msg_ids=[int(x) for x in (sp.get("ref_msg_ids") or []) if str(x).isdigit()],
                        ref_media_ids=[int(x) for x in (sp.get("ref_media_ids") or []) if str(x).isdigit()],
                        ref_urls=list(sp.get("ref_urls") or []),
                        extra_ref_paths=extra_paths,
                        refs_planned=list(sp.get("refs_planned") or []),
                        inputs=sp.get("inputs"), pack=sp.get("pack", "auto"), size=sp.get("size", ""),
                        edit_box=sp.get("edit_box"), mask_path=sp.get("mask_path", ""),
                        use_prompt_master=bool(sp.get("use_prompt_master", True)),
                        as_sticker=bool(sp.get("as_sticker", False)),
                        sticker_emoji=str(sp.get("sticker_emoji") or "😎"),
                        thread_id=int(sp.get("thread_id") or 0),
                        ref_notes=str(sp.get("ref_notes") or ""),
                        edit_mode=bool(sp.get("edit_mode", False)),
                        no_refs=bool(sp.get("no_refs", False)),
                        aspect_ratio=str(sp.get("aspect_ratio") or ""),
                        ask=sp.get("ask") if isinstance(sp.get("ask"), dict) else None,
                        allowed_ref_chat_ids=[int(x) for x in (sp.get("allowed_ref_chat_ids") or []) if str(x).lstrip("-").isdigit()],
                        ref_msg_pairs=[(int(c), int(m)) for c, m in sp.get("ref_msg_pairs") or []],
                        ref_msg_chat_map={
                            int(k): int(v)
                            for k, v in (sp.get("ref_msg_chat_map") or {}).items()
                            if str(k).isdigit() and str(v).lstrip("-").isdigit()
                        },
                        job_id=_sp_jid,
                    )
                resumed += 1
            except Exception as e:
                log.warning("Failed to resume interrupted art job chat=%s: %s", cid, e)
        if remaining_specs:
            try:
                await self.db.set_setting("pending_art_jobs", json.dumps(remaining_specs[:20], ensure_ascii=False))
            except Exception:
                pass
        if resumed:
            log.info("Resumed %d interrupted art job(s) after restart", resumed)
        return resumed
