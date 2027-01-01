"""ArtPipeline layer: ArtCore."""
from __future__ import annotations

from .art_base import (
    AntiBanSender,
    Any,
    ArtJob,
    Database,
    Iterable,
    LLMClient,
    Optional,
    OrderedDict,
    Path,
    Settings,
    _sniff_image_mime,
    asyncio,
    json,
    log,
    time,
)


class ArtCore:
    def __init__(self, settings: Settings, db: Database, llm: LLMClient, sender: AntiBanSender, media_gate: Any = None, sticker_pack: Any = None, vec_mem: Any = None, quotas: Any = None, memory_engine: Any = None, ops: Any = None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.sender = sender
        self.media_gate = media_gate
        self.sticker_pack = sticker_pack
        self.vec_mem = vec_mem
        self.quotas = quotas
        self.memory_engine = memory_engine or getattr(db, "memory_engine", None)
        self.ops = ops
        self.jobs: list[ArtJob] = []
        self._tasks: set[asyncio.Task] = set()
        self._task_specs: dict[asyncio.Task, tuple[ArtJob, dict[str, Any]]] = {}
        self._persist_lock = asyncio.Lock()
        self._draining = False
        self._art_orig_cache_max_files = 250
        self._art_orig_cache_max_bytes = 500 * 1024 * 1024
        self._ref_bytes_cache: OrderedDict[tuple[int, int], tuple[float, bytes, str]] = OrderedDict()
        self._ref_bytes_cache_max = 48
        self._ref_bytes_cache_ttl = 180.0
        self._ref_fetch_inflight: dict[tuple[int, int], asyncio.Future] = {}
        if getattr(settings, "db_path", None) is not None:
            self.fandom_dir = settings.db_path.parent / "fandom"
            self.fandom_dir.mkdir(parents=True, exist_ok=True)
            self.vault_dir = settings.db_path.parent / "media_vault"
            self.vault_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.fandom_dir = Path("data/fandom")
            self.vault_dir = Path("data/media_vault")

    def _get_cached_ref_bytes(self, chat_id: int, msg_id: int) -> Optional[tuple[bytes, str]]:
        key = (int(chat_id), int(msg_id))
        entry = self._ref_bytes_cache.get(key)
        if not entry:
            return None
        ts_c, raw_b, mime_b = entry
        if (time.monotonic() - ts_c) > self._ref_bytes_cache_ttl:
            self._ref_bytes_cache.pop(key, None)
            return None
        self._ref_bytes_cache.move_to_end(key)
        return raw_b, mime_b

    def _put_cached_ref_bytes(self, chat_id: int, msg_id: int, raw_b: bytes, mime_b: str) -> None:
        if not raw_b or len(raw_b) >= 16_000_000:
            return
        key = (int(chat_id), int(msg_id))
        self._ref_bytes_cache[key] = (time.monotonic(), raw_b, mime_b or "image/jpeg")
        self._ref_bytes_cache.move_to_end(key)
        while len(self._ref_bytes_cache) > self._ref_bytes_cache_max:
            self._ref_bytes_cache.popitem(last=False)

    async def _fetch_ref_bytes_dedup(
        self,
        client: Any,
        chat_id: int,
        msg_id: int,
        *,
        tg_msg: Any = None,
    ) -> tuple[bytes, str]:
        """Download visual ref bytes once per (chat_id, msg_id) with in-flight deduplication and short-TTL reuse for art_bg."""
        from . import art_pipeline as _facade
        from .media_cache import get_cached_media, put_cached_media

        cid, mid = int(chat_id), int(msg_id)
        if not mid:
            return b"", "image/jpeg"
        cached = self._get_cached_ref_bytes(cid, mid)
        if cached:
            return cached
        key = (cid, mid)
        inflight = self._ref_fetch_inflight.get(key)
        if inflight is not None:
            try:
                return await asyncio.shield(inflight)
            except Exception:
                return b"", "image/jpeg"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[bytes, str]] = loop.create_future()
        self._ref_fetch_inflight[key] = fut
        try:
            # The reference search checks a picture and its contact sheet shows it a second later: one cache for both, not two downloads.
            raw_b = get_cached_media(cid, mid) or b""
            mime_b = _sniff_image_mime(raw_b) or ""
            if not mime_b:
                raw_b, mime_b = b"", "image/jpeg"
                m_obj = tg_msg
                if m_obj is None and client is not None:
                    m_obj = await client.get_messages(cid, ids=mid)
                if m_obj and getattr(m_obj, "media", None):
                    raw_b, mime_b = await _facade.download_best_visual(client, m_obj, max_bytes=16_000_000)
                    mime_b = _sniff_image_mime(raw_b) or mime_b or "image/jpeg"
                    if getattr(m_obj, "photo", None):  # for a video or a live sticker this is only its preview, never the file itself
                        put_cached_media(cid, mid, raw_b)
            if raw_b and _sniff_image_mime(raw_b):
                self._put_cached_ref_bytes(cid, mid, raw_b, mime_b)
            res = (raw_b, mime_b)
            if not fut.done():
                fut.set_result(res)
            return res
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            return b"", "image/jpeg"
        finally:
            self._ref_fetch_inflight.pop(key, None)

    def list_jobs(self, limit: int = 25) -> list[dict[str, Any]]:
        return [j.to_dict() for j in reversed(self.jobs[-limit:])]

    async def _art_defaults(self, chat_id, uid, master, *, topic_id=None):
        from .memory_engine.operational_skills import render
        engine = getattr(self, "memory_engine", None) or getattr(self.db, "memory_engine", None)
        if not engine or not hasattr(engine, "skill_resolver"):
            return ""
        return render(await engine.skill_resolver.resolve(
            chat_id, uid, "art_prompt_master" if master else "caller_llm",
            use_prompt_master=master, topic_id=topic_id, capability="generate_art"))

    async def _image_model_for(self, job: Any, chat: dict[str, Any]) -> str:
        """The chat's own image model, otherwise the global one. A spent limit is a refusal, never another model."""
        mdl = chat.get("image_model_override") or await self.db.get_setting("image_model", self.settings.default_image_model)
        if bool(chat.get("allow_nsfw", 0)):
            from .llm import is_ihkdev_strict_model
            if is_ihkdev_strict_model(mdl):
                options = self.llm._ihkdev_safe_substitutes(mdl, allow_nsfw=True, is_image_gen=True)
                return next((m for m in options if not m.startswith("muse/") and "gemini" not in m.lower()), "")
        return mdl

    async def _repair_model_for(self, *, use_in_place: bool, as_sticker: bool, fallback_model: str, allow_nsfw: bool = False) -> str:
        """Resolve which image model performs post-QA surgical in-place repair.
        v37.18 (art_1): Defaults to `fallback_model` (e.g. gpt-image-2.6, proven surgical 9.45% pixel edit)
        instead of fragile muse/image; uses an explicit `art_repair_model` override only when configured & healthy."""
        from .llm import current_ihkdev_safety_scope, is_ihkdev_strict_model
        adult = allow_nsfw or current_ihkdev_safety_scope()["allow_nsfw"]
        if adult and is_ihkdev_strict_model(fallback_model):
            options = self.llm._ihkdev_safe_substitutes(fallback_model, allow_nsfw=True, is_image_gen=True)
            fallback_model = next((m for m in options if not m.startswith("muse/") and "gemini" not in m.lower()), "")
        if as_sticker or not use_in_place:
            return fallback_model
        cfg = str(await self.db.get_setting("art_repair_model", "") or "").strip()
        if adult and is_ihkdev_strict_model(cfg):
            return fallback_model
        low = cfg.lower()
        if not cfg or low in ("same", "default", "off", "none", "auto_same"):
            return fallback_model
        if low.startswith("muse/"):
            has_muse_key = bool(str(getattr(self.settings, "muse_image_api_key", "") or "").strip())
            if not has_muse_key:
                return fallback_model
            if self.llm is not None:
                h = getattr(self.llm, "health", None)
                if h is not None and h.remaining(cfg) > 0:
                    return fallback_model
        if self.llm is not None and hasattr(self.llm, "_cooldown_remaining") and self.llm._cooldown_remaining(cfg) > 0:
            return fallback_model
        return cfg

    async def _effective_allow_nsfw(self, chat, ref_msg_chat_map, ref_media_ids, *, ref_msg_pairs=None):
        from .llm import current_ihkdev_safety_scope
        if chat.get("allow_nsfw") or current_ihkdev_safety_scope()["allow_nsfw"]:
            return True
        cids = {int(c) for c in (ref_msg_chat_map or {}).values() if int(c or 0) < 0}
        cids.update(int(c) for c, _ in ref_msg_pairs or () if int(c) < 0)
        try:
            for media_id in ref_media_ids or ():
                item = await self.db.get_media_item(int(media_id))
                if item and int(item.get("chat_id") or 0) < 0:
                    cids.add(int(item["chat_id"]))
            for cid in cids:
                source = await self.db.get_chat(cid)
                if not source or source.get("allow_nsfw"):
                    return True
        except Exception:
            log.warning("Cannot verify art reference provenance", exc_info=True)
            return True
        return False

    def _collect_resumable_specs(
        self,
        tasks_subset: Optional[Iterable[asyncio.Task]] = None,
    ) -> list[dict[str, Any]]:
        """Collect specs of active undelivered jobs safe to auto-resume after a restart or crash."""
        specs: list[dict[str, Any]] = []
        items = (
            [(t, self._task_specs[t]) for t in tasks_subset if t in self._task_specs]
            if tasks_subset is not None
            else list(self._task_specs.items())
        )
        for t, (job, spec) in items:
            if t.done():
                continue
            if job.project_id or job.delivered or job.status in ("delivering", "done", "failed", "cancelled"):
                continue
            specs.append(dict(spec))
        return specs[:20]

    async def _sync_pending_art_jobs(self, *, timeout: float = 4.0) -> int:
        """Write-ahead persist currently active undelivered art specs to SQLite so even SIGKILL/crash preserves them."""
        if self.db is None or not hasattr(self.db, "set_setting"):
            return 0
        async with self._persist_lock:
            specs = self._collect_resumable_specs()
            payload = json.dumps(specs, ensure_ascii=False) if specs else ""
            try:
                await asyncio.wait_for(self.db.set_setting("pending_art_jobs", payload), timeout=timeout)
                return len(specs)
            except Exception as e:
                log.debug("Write-ahead pending_art_jobs sync skipped: %s", e)
                return 0

    def _schedule_pending_sync(self) -> None:
        if self.db is None or not hasattr(self.db, "set_setting"):
            return
        try:
            loop = asyncio.get_running_loop()
            if loop.is_closed():
                return
            loop.create_task(self._sync_pending_art_jobs())
        except RuntimeError:
            pass
