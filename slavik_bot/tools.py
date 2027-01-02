from __future__ import annotations

from typing import Any

from .multimodal_turn import drain_visual_observations
from .sandbox_repl import scope_for
from .project_artifacts import OutputTarget, TelegramTarget, ProjectTarget, target_for, stage_bytes, delivery_artifacts

from .tool_domains._shared import *  # noqa: F401,F403
from .tool_domains._shared import (
    _NON_IMAGE_PROXY_URL_PARTS as _NON_IMAGE_PROXY_URL_PARTS,
    _is_ssrf_blocked as _is_ssrf_blocked,
    _msg_file_size,
    _safe_fname as _safe_fname,
    _sanitize_llm_msg_ids as _sanitize_llm_msg_ids,
)
from .tool_domains.chat_history import AmbiguousUserError, ChatHistoryMixin
from .tool_domains.dispatch import ToolDispatchMixin
from .tool_domains.media_social import MediaSocialMixin
from .tool_domains.sandbox_bridge import SandboxBridgeMixin
from .tool_domains.schemas import TOOL_SCHEMAS  # noqa: F401
from .tool_domains.video_inspect import VideoInspectMixin
from .tool_domains.web_suite import WebSuiteMixin

def _failed_envelope(out):
    # Inspect only a complete top-level tool envelope. Quotes in documents are data.
    if out.startswith("⟦НЕДОВЕРЕННЫЕ ДАННЫЕ:") and out.endswith("\n⟦КОНЕЦ ДАННЫХ⟧"):
        out = out.partition("\n")[2].rpartition("\n")[0]
    if not out.lstrip().startswith("{"):
        return False
    import json
    try:
        return json.loads(out).get("ok") is False
    except ValueError:
        return False


@dataclass
class ToolContext:
    client: TelegramClient
    db: Database
    llm: LLMClient
    memory: MemoryManager
    quotas: QuotaManager
    sender: AntiBanSender
    art: ArtPipeline
    fish: FishVoiceCatalog
    sandbox: SandboxManager
    settings: Settings
    chat: dict[str, Any]
    chat_id: int
    msg_id: int
    sender_id: int
    sender_name: str
    sender_username: str = ""
    research_id: int = 0
    is_dm: bool = False
    sent_media_in_turn: bool = False
    sent_media_caption_in_turn: bool = False
    sent_voice_in_turn: bool = False
    replied_in_turn: bool = False
    replied_to_trigger_in_turn: bool = False
    replied_to_other_in_turn: bool = False
    sent_texts_in_turn: list[str] = field(default_factory=list)
    sent_msg_ids_in_turn: list[int] = field(default_factory=list)
    clicked_bot_button_in_turn: bool = False
    bot_button_clicks_in_turn: int = 0
    dice_rolls_in_turn: int = 0
    progress_sent_in_turn: bool = False
    progress_texts_in_turn: list[str] = field(default_factory=list)
    art_jobs_spawned_in_turn: int = 0
    spawned_art_job_ids: list[str] = field(default_factory=list)
    turn_album: Any = None  # album_batch.TurnAlbum: all pictures of this turn go out as one album
    media_sends_in_turn: int = 0
    sent_file_hashes_in_turn: set[str] = field(default_factory=set)
    sent_files_log_in_turn: list[str] = field(default_factory=list)
    verified_msg_ids: set[int] = field(default_factory=set)
    discovered_vault_ids: set[int] = field(default_factory=set)
    work_state: Any = None
    turn_effort: str = ""
    dm_msgs_since_proposal: dict[int, int] = field(default_factory=dict)
    work_origins: set = field(default_factory=set)
    ledger: TurnLedger = field(default_factory=TurnLedger)
    before_hooks: BeforeToolRegistry = field(default_factory=default_before_tool_registry)
    last_voice_id_in_turn: str = ""
    synthesized_voices_in_turn: list[dict[str, Any]] = field(default_factory=list)
    tg_history_cache: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    web_searches_in_turn: int = 0
    web_search_queries_in_turn: list[str] = field(default_factory=list)
    archive_calls_in_turn: int = 0
    archive_actions_in_turn: list[str] = field(default_factory=list)
    reply_calls_in_turn: int = 0
    rpc_counts: dict[str, int] = field(default_factory=dict)
    tool_cache: dict[str, str] = field(default_factory=dict)
    tool_results: dict[str, str] = field(default_factory=dict)
    turn_t0: float = 0.0
    max_turn_wall_sec: float = 600.0
    owner_alert_fn: Any = None
    on_write_forbidden: Any = None
    media_gate: Optional[MediaEgressGate] = None
    vec_mem: Optional[HybridVectorMemory] = None
    memory_engine: Any = None
    ref_engine: Any = None
    games: Any = None
    skills_forge: Any = None
    sticker_pack: Any = None
    stream_moments: Any = None
    music: Any = None
    thread_id: int = 0
    reply_to_id: Optional[int] = None
    trigger_text: str = ""
    persona: Optional[dict[str, Any]] = None
    turn_id: str = ""
    trigger_kind: str = "direct"
    is_owner_verified: Optional[bool] = None
    browser_enabled: bool = False
    browser_agent: Any = None
    last_tool_ok: bool = True
    last_raw_tool_out: str = ""
    last_repl_code: str = ""
    repl_code_history: list[str] = field(default_factory=list)
    own_repl_code: str = ""  # code our own pipeline runs in python_repl right now (never set from model arguments)
    repl_notes: list[str] = field(default_factory=list)  # facts for Slavik from sandbox calls that return a bare value

    target: Any = None
    destination_error: bool = False
    updates: Any = None
    jobs_enabled: bool = False
    managed_own_work: bool = False
    non_control_work_in_turn: bool = False
    sandbox_scope: Any = None
    project_runtime: Any = None
    project_subjects: tuple = ()
    project_origins: tuple = ()
    bg_tasks_enabled: bool = False
    bg_tasks: Any = None
    ops: Any = None
    live_bg_tasks: Any = None
    bg_turn_tools: list[dict[str, Any]] = field(default_factory=list)
    bg_recent_snapshot: str = ""
    bg_turn_findings: list[dict[str, Any]] = field(default_factory=list)
    bg_reply_anchors: list[str] = field(default_factory=list)
    started_bg_job_ids: list[str] = field(default_factory=list)
    pending_advisor_task: Any = None
    pending_advisor_mode: str = "none"
    advisor_handed_off: bool = False
    used_factual_consult: bool = False
    affect_card: str = ""
    affect_override: Any = None
    affect_pins: tuple[str, ...] = ()
    appraisal_stop: bool = False
    turn_advisor_mode: str = "none"
    scene_persona_in_turn: str = ""
    shared_groups: list[dict[str, Any]] = field(default_factory=list)
    dm_sent_targets_in_turn: set[int] = field(default_factory=set)
    is_shadow: bool = False
    origin_is_dm: Optional[bool] = None
    skill_routes: tuple = ()
    output_target: Optional[OutputTarget] = None
    artifact_registry: Any = None
    staged_videos: list[dict] = field(default_factory=list)
    observation_store: Any = None
    avatar_catalog: Any = None
    native_vision_active: bool = False
    round_index: int = 0
    observation_cache: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def effective_origin_is_dm(self) -> bool:
        if self.origin_is_dm is not None:
            return bool(self.origin_is_dm)
        return bool(self.is_dm)

    @property
    def shared_group_ids(self) -> list[int]:
        out: list[int] = []
        for g in self.shared_groups or ():
            if isinstance(g, dict):
                cid_v = int(g.get("chat_id") or 0)
            else:
                try:
                    cid_v = int(g)
                except (TypeError, ValueError):
                    cid_v = 0
            if cid_v < 0 and cid_v not in out:
                out.append(cid_v)
        return out

    @property
    def delivery_topic(self):
        if isinstance(self.output_target, TelegramTarget):
            return self.output_target.thread_id
        return self.target.topic if self.target else self.thread_id

    @property
    def delivery_reply(self):
        if isinstance(self.output_target, TelegramTarget):
            return self.output_target.reply_to
        return self.target.reply if self.target else self.msg_id

    @property
    def is_owner(self) -> bool:
        if self.is_owner_verified is not None:
            return bool(self.is_owner_verified)
        return self.sender_id == self.settings.owner_id

    @property
    def quota_user_id(self) -> int:
        """Bill autonomous/proactive triggers (`context_ai`/`spontaneous`/`proactive`) to the owner."""
        if self.trigger_kind in ("context_ai", "spontaneous", "proactive") and int(self.settings.owner_id or 0) > 0:
            return int(self.settings.owner_id)
        return int(self.sender_id)


class VoiceRenderService:
    def __init__(self, ctx, target: OutputTarget):
        self.ctx, self.target = ctx, target

    async def render(self, text, **params):
        meta = {}
        try:
            data = await self.ctx.llm.synthesize_voice_ogg(text, **params, meta_out=meta)
        except TypeError as exc:
            if "meta_out" not in str(exc):
                raise
            data = await self.ctx.llm.synthesize_voice_ogg(text, **params)
        return data, meta

    async def save(self, data, provider, voice_id, filename=""):
        if not data or not isinstance(self.target, ProjectTarget):
            raise ValueError("No project voice output")
        result = await stage_bytes(self.ctx, data, "voice", ".ogg", mime="audio/ogg",
                                   filename=filename, provider=provider, voice_id=voice_id)
        return dict(result, size_bytes=len(data), voice=voice_id, duration=result.get("duration_sec"))


class ToolExecutor(WebSuiteMixin, VideoInspectMixin, ChatHistoryMixin, MediaSocialMixin, SandboxBridgeMixin, ToolDispatchMixin):
    _topics_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
    _docs_forbidden_chats: dict[int, float] = {}
    _DOCS_FORBIDDEN_TTL_SEC: float = 6 * 3600.0

    def __init__(self, ctx: ToolContext):
        self.ctx = ctx
        self.vault_dir = ctx.settings.db_path.parent / "media_vault"
        self.vault_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _msg_topic_id(m_obj: Any) -> int:
        rt = getattr(m_obj, "reply_to", None)
        if not rt or not getattr(rt, "forum_topic", False):
            return 0
        return int(getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None) or 0)

    async def _extract_tg_sender(
        self, m_obj: Any, sender_cache: Optional[dict[int, tuple[str, str]]] = None
    ) -> tuple[int, str, str]:
        """Extract (sender_id, sender_name, sender_username) cleanly, properly labeling anonymous
        group admins and channel-identity posts instead of returning '0'."""
        c = self.ctx
        raw_sid = getattr(m_obj, "sender_id", None)
        sid = int(raw_sid or 0)
        chat_title = str(c.chat.get("title") or "Чат")[:48]
        post_author = str(getattr(m_obj, "post_author", None) or "").strip()[:48]
        from_id = getattr(m_obj, "from_id", None)
        is_peer_channel = (from_id is not None and type(from_id).__name__ == "PeerChannel")

        if sid and sender_cache is not None and sid in sender_cache:
            sn, su = sender_cache[sid]
            return sid, sn, su

        s = getattr(m_obj, "sender", None)
        if s is None and hasattr(m_obj, "get_sender"):
            try:
                s = await m_obj.get_sender()
            except Exception:
                s = None

        # Anonymous admin writing on behalf of the group itself (from_id=None or PeerChannel(this_chat))
        abs_chat = abs(int(c.chat_id or 0))
        from_chan_id = int(getattr(from_id, "channel_id", 0) or 0) if is_peer_channel else 0
        if s is None or (from_chan_id and (abs_chat == from_chan_id or str(abs_chat).endswith(str(from_chan_id)))):
            sn = f"Админ чата ({post_author})" if post_author else f"Админ чата ({chat_title})"
            eff_sid = sid if sid else int(c.chat_id or 0)
            return eff_sid, sn[:64], ""

        if is_peer_channel or (sid < 0):
            ch_title = (getattr(s, "title", "") or chat_title).strip()[:44]
            sn = f"{ch_title} ({post_author}) [канал/админ]" if post_author else f"{ch_title} [канал/админ]"
            su = (getattr(s, "username", "") or "")[:40]
            if sender_cache is not None and sid:
                sender_cache[sid] = (sn[:64], su)
            return sid, sn[:64], su

        if c.settings.owner_id and sid == int(c.settings.owner_id):
            sn = "Embro"
        else:
            sn = (
                f"{getattr(s, 'first_name', '') or ''} {getattr(s, 'last_name', '') or ''}".strip()
                or getattr(s, "title", "")
                or (str(sid) if sid else f"Админ чата ({chat_title})")
            )[:64]
        su = (getattr(s, "username", "") or "")[:40]
        if sender_cache is not None and sid:
            sender_cache[sid] = (sn, su)
        return sid, sn, su

    async def _do_list_forum_topics(self, limit: int = 40, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        """List Telegram supergroup forum topics via GetForumTopicsRequest (cached 5 min per chat)."""
        c = self.ctx
        cid = int(c.chat_id or 0)
        now = time.monotonic()
        cached = self._topics_cache.get(cid)
        if not force_refresh and cached is not None and (now - cached[0]) < 300.0:
            return list(cached[1])
        if not c.client or cid >= 0:
            return []
        try:
            from telethon.tl.functions.messages import GetForumTopicsRequest
            res = await c.client(
                GetForumTopicsRequest(
                    peer=cid,
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=max(1, min(50, int(limit or 40))),
                )
            )
            out: list[dict[str, Any]] = []
            for t in (getattr(res, "topics", None) or []):
                tid = int(getattr(t, "id", 0) or 0)
                title = str(getattr(t, "title", "") or "").strip()
                if tid > 0 and title:
                    out.append({
                        "topic_id": tid,
                        "title": title[:64],
                        "top_message": int(getattr(t, "top_message", 0) or 0),
                        "unread_count": int(getattr(t, "unread_count", 0) or 0),
                        "closed": bool(getattr(t, "closed", False)),
                        "pinned": bool(getattr(t, "pinned", False)),
                    })
            self._topics_cache[cid] = (now, out)
            return list(out)
        except Exception as e:
            # Non-forum groups cleanly cache empty list for 5 min so we never spam RPCs
            log.debug("list_forum_topics skipped chat=%s: %s", cid, e)
            self._topics_cache[cid] = (now, [])
            return []

    async def _resolve_topic_ids(self, topic_ids: Any) -> tuple[Optional[list[int]], dict[int, str]]:
        """Resolve topic_ids parameter into:
        - None: default current scope (c.thread_id if inside a topic, or whole chat if 0)
        - []: explicit 'all' topics across entire supergroup (no single-topic filter!)
        - [id1, id2, ...]: explicit selected forum topic IDs (accepts int IDs or fuzzy topic title strings!)."""
        topics = await self._do_list_forum_topics(limit=50)
        title_map = {int(t["topic_id"]): str(t["title"]) for t in topics}
        if topic_ids is None:
            return None, title_map
        if isinstance(topic_ids, (int, str)):
            raw_list = [topic_ids]
        elif isinstance(topic_ids, (list, tuple, set)):
            raw_list = list(topic_ids)
        else:
            return None, title_map
        if not raw_list:
            return None, title_map

        resolved: list[int] = []
        for item in raw_list[:8]:
            s = str(item or "").strip().lstrip("#")
            if not s:
                continue
            low = s.lower()
            if low in ("all", "все", "всё", "*"):
                return [], title_map
            if s.isdigit():
                iv = int(s)
                if iv > 0 and iv not in resolved:
                    resolved.append(iv)
                continue
            # Fuzzy / substring match by topic title
            best_tid = 0
            best_sc = 0.0
            for t in topics:
                tl = str(t["title"]).lower()
                if low == tl:
                    best_tid, best_sc = int(t["topic_id"]), 1.0
                    break
                if low in tl or tl in low:
                    sc = 0.85
                else:
                    sc = name_match_score(low, tl, "")
                if sc > best_sc and sc >= 0.62:
                    best_sc = sc
                    best_tid = int(t["topic_id"])
            if best_tid and best_tid not in resolved:
                resolved.append(best_tid)
        return (resolved if resolved else None), title_map

    async def _do_chat_members(
        self,
        query: str = "",
        limit: int = 50,
        admins_only: bool = False,
        target_chat_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """List/search chat members WITH real admin/creator roles, custom titles, online status, and tg://user mentions."""
        c = self.ctx
        if not c.client:
            return []
        from telethon.tl.types import ChannelParticipantsAdmins, ChannelParticipantCreator, ChannelParticipantAdmin

        cid_t = int(target_chat_id) if target_chat_id is not None else int(c.chat_id)

        def _u_mention(name: str, un: str, uid: int) -> str:
            if un:
                return f"@{un.lstrip('@')}"
            clean_nm = (name or f"id{uid}").replace("[", "(").replace("]", ")").strip()[:48] or f"id{uid}"
            return f"[{clean_nm}](tg://user?id={uid})"

        def _u_status(u: Any) -> str:
            st = getattr(u, "status", None)
            return type(st).__name__.replace("UserStatus", "").lower() if st is not None else ""

        admin_meta: dict[int, dict[str, Any]] = {}
        try:
            adm_parts = await c.client.get_participants(cid_t, filter=ChannelParticipantsAdmins(), limit=50)
            for u in (adm_parts or []):
                p_obj = getattr(u, "participant", None)
                is_creator = isinstance(p_obj, ChannelParticipantCreator)
                is_adm = is_creator or isinstance(p_obj, ChannelParticipantAdmin)
                rights = getattr(p_obj, "admin_rights", None)
                is_anon = bool(getattr(rights, "anonymous", False)) if rights else False
                rank = str(getattr(p_obj, "rank", None) or "").strip()[:40]
                admin_meta[int(u.id)] = {
                    "role": "creator" if is_creator else ("admin" if is_adm else "admin"),
                    "is_admin": True,
                    "custom_title": rank,
                    "anonymous": is_anon,
                    "user": u,
                }
        except Exception as e:
            log.debug("get_participants(Admins) skipped chat=%s: %s", cid_t, e)

        lim = max(1, min(200, int(limit or 50)))
        if admins_only:
            out_a: list[dict[str, Any]] = []
            for uid_a, meta in admin_meta.items():
                u = meta["user"]
                nm = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()[:64]
                un = getattr(u, "username", "") or ""
                out_a.append({
                    "user_id": uid_a,
                    "name": nm,
                    "username": un,
                    "mention": _u_mention(nm, un, uid_a),
                    "is_bot": bool(getattr(u, "bot", False)),
                    "is_premium": bool(getattr(u, "premium", False)),
                    "status": _u_status(u),
                    "is_admin": True,
                    "role": meta["role"],
                    "custom_title": meta["custom_title"],
                    "anonymous": meta["anonymous"],
                })
            return out_a[:lim]

        q = str(query or "").strip()[:60]
        parts = await c.client.get_participants(cid_t, limit=lim, search=q)
        out_u: list[dict[str, Any]] = []
        for u in (parts or []):
            uid_u = int(u.id)
            am = admin_meta.get(uid_u)
            nm = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()[:64]
            un = getattr(u, "username", "") or ""
            out_u.append({
                "user_id": uid_u,
                "name": nm,
                "username": un,
                "mention": _u_mention(nm, un, uid_u),
                "is_bot": bool(getattr(u, "bot", False)),
                "is_premium": bool(getattr(u, "premium", False)),
                "status": _u_status(u),
                "is_admin": bool(am),
                "role": am["role"] if am else "member",
                "custom_title": am["custom_title"] if am else "",
                "anonymous": am["anonymous"] if am else False,
            })
        return out_u

    # ---------- Guards ----------
    def _check_media_send_budget(self) -> None:
        """Check per-turn outgoing media cap BEFORE sending (does not consume on failure)."""
        c = self.ctx
        # The limit keeps a public chat from being flooded. A private chat and a project have nobody to flood.
        if not (c.is_owner or c.is_dm or c.project_runtime) and c.media_sends_in_turn >= MAX_MEDIA_SENDS_PER_TURN:
            raise RuntimeError(f"Файл не отправлен: в групповом чате за один ответ уходит до {MAX_MEDIA_SENDS_PER_TURN} "
                               f"медиа, уже ушло {c.media_sends_in_turn}.")

    def _record_media_send(self) -> None:
        """Record a completed outgoing media send."""
        self.ctx.media_sends_in_turn += 1

    def _consume_media_send(self) -> None:
        """Per-turn cap on outgoing media (shared by direct tools and every sandbox RPC)."""
        self._check_media_send_budget()
        self._record_media_send()

    @classmethod
    def is_chat_docs_forbidden(cls, chat_id: int) -> bool:
        ts = cls._docs_forbidden_chats.get(int(chat_id), 0.0)
        if ts and (time.time() - ts) < cls._DOCS_FORBIDDEN_TTL_SEC:
            return True
        if ts:
            cls._docs_forbidden_chats.pop(int(chat_id), None)
        return False

    @classmethod
    def mark_chat_docs_forbidden(cls, chat_id: int) -> None:
        cls._docs_forbidden_chats[int(chat_id)] = time.time()

    async def _get_visible_media(self, media_id: int) -> Optional[dict[str, Any]]:
        """Media vault item visible from the current chat (in DM, also allows verified shared groups; never leaks other DMs)."""
        item = await self.ctx.db.get_media_item_for_chat(int(media_id), self.ctx.chat_id)
        if item is not None:
            return item
        if getattr(self.ctx, "is_dm", False) and hasattr(self.ctx.db, "get_media_item"):
            cand = await self.ctx.db.get_media_item(int(media_id))
            if cand is not None:
                item_cid = int(cand.get("chat_id") or 0)
                if item_cid < 0:
                    from .dm_bridge import resolve_dm_allowed_chat_map
                    allowed_map = await resolve_dm_allowed_chat_map(self.ctx)
                    if item_cid in allowed_map:
                        return cand
        return None

    def _scoped_executor_for_chat(self, target_cid: int, target_chat: dict[str, Any]) -> "ToolExecutor":
        """Create a lightweight read-scoped ToolExecutor targeting an authorized shared group from a DM turn."""
        import copy as _copy
        sub_ctx = _copy.copy(self.ctx)
        sub_ctx.origin_is_dm = bool(self.ctx.effective_origin_is_dm)
        sub_ctx.chat_id = int(target_cid)
        sub_ctx.avatar_catalog = None
        sub_ctx.chat = dict(target_chat or {"chat_id": int(target_cid)})
        sub_ctx.thread_id = 0
        sub_ctx.is_dm = False
        from .dm_bridge import is_native_vision_enabled
        sub_ctx.native_vision_active = self.ctx.native_vision_active and is_native_vision_enabled(sub_ctx.chat)
        sub_ctx.verified_msg_ids = self.ctx.verified_msg_ids
        return ToolExecutor(sub_ctx)

    def _ws_root(self) -> Path:
        return self.ctx.sandbox.workspace_for(scope_for(self.ctx), is_owner=self.ctx.is_owner)

    def _consume_rpc_budget(self, kind: str, *, non_owner_max: int, owner_max: int = 40) -> None:
        """Per-turn cap on expensive or flood-sensitive RPCs (H4 cost control + M5 anti-ban)."""
        c = self.ctx
        cap = owner_max if c.is_owner else non_owner_max
        cur = int(c.rpc_counts.get(kind, 0))
        if cur >= cap:
            raise RuntimeError(f"Лимит вызовов {kind} за один ответ исчерпан ({cap}).")
        c.rpc_counts[kind] = cur + 1

    async def _check_vault_quota(self, incoming_bytes: int) -> None:
        """Per-chat disk & item quota for media_vault (M3).
        Manual saves have their own item quota independent of auto-indexed chat photos/stickers,
        and proactively trim oldest auto-archived files before rejecting on disk bytes."""
        manual_cnt, _ = await self.ctx.db.get_chat_vault_stats(self.ctx.chat_id, exclude_auto=True)
        if manual_cnt >= MAX_VAULT_ITEMS_PER_CHAT:
            raise ValueError(f"Медиа-сейф этого чата переполнен ({manual_cnt}/{MAX_VAULT_ITEMS_PER_CHAT} сохранённых файлов).")
        _, used_bytes = await self.ctx.db.get_chat_vault_stats(self.ctx.chat_id)
        if used_bytes + int(incoming_bytes or 0) > MAX_VAULT_BYTES_PER_CHAT:
            if hasattr(self.ctx.db, "rotate_chat_auto_gallery"):
                await self.ctx.db.rotate_chat_auto_gallery(self.ctx.chat_id, max_auto=60)
                _, used_bytes = await self.ctx.db.get_chat_vault_stats(self.ctx.chat_id)
        if used_bytes + int(incoming_bytes or 0) > MAX_VAULT_BYTES_PER_CHAT:
            raise ValueError(f"Превышен лимит объёма медиа-сейфа этого чата ({MAX_VAULT_BYTES_PER_CHAT // (1024*1024)} МБ).")

    async def _search_fallback_models(self) -> list[str]:
        """Ordered fallback chain for search/safety when Google/SystemOne blocks NSFW content: aux_model -> Slavik's main chat model."""
        aux_m = self.ctx.chat.get("aux_model_override") or await self.ctx.db.get_setting(
            "aux_model", self.ctx.settings.default_aux_model
        )
        main_m = self.ctx.chat.get("model_override") or await self.ctx.db.get_setting(
            "chat_model", self.ctx.settings.default_chat_model
        )
        out: list[str] = []
        for m in (aux_m, main_m):
            ms = str(m or "").strip()
            if ms and ms not in out:
                out.append(ms)
        return out

    async def _assert_media_safe(self, raw: bytes, mime: str = "", label: str = "") -> dict[str, Any]:
        """Unified fail-closed MediaEgressGate (H2 + Claude #1 + v43 18+ chat fix):
        Checks image, animated GIF/WebP, AND MP4/WebM videos via multi-frame sampling + persistent dHash/SHA-256 cache.
        Respects owner-authorized `allow_nsfw` on the chat while keeping CSAM/gore/extremism red-lines strictly blocked."""
        from .llm import resolve_vision_model
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
        fb_mdls = await self._search_fallback_models()
        if self.ctx.media_gate is not None:
            return await self.ctx.media_gate.assert_safe(
                raw,
                mime_hint=mime,
                vision_model=vis_mdl,
                fallback_models=fb_mdls,
                chat_id=self.ctx.chat_id,
                user_id=self.ctx.sender_id,
                label=label,
                allow_nsfw=allow_nsfw,
            )
        sniff_mime, _ = self._sniff_img_bytes(raw)
        eff_mime = sniff_mime or (mime if (mime or "").lower().startswith("image/") else "")
        if not eff_mime:
            return {"safe": True, "category": "non_image", "score": 0.0, "model": "skip"}
        if allow_nsfw and (self.ctx.llm is None or not hasattr(self.ctx.llm, "check_image_safety")):
            return {"safe": True, "category": "stub_nsfw_skip", "score": 0.0, "model": "skip"}
        verdict = await self.ctx.llm.check_image_safety(
            raw, mime_type=eff_mime, vision_model=vis_mdl, fallback_models=fb_mdls, allow_nsfw=allow_nsfw
        )
        try:
            await self.ctx.db.log_audit(
                chat_id=self.ctx.chat_id,
                user_id=self.ctx.sender_id,
                kind="image_safety",
                model=str(verdict.get("model") or "unknown"),
                latency_ms=int(verdict.get("latency_ms") or 0),
                summary=f"{'SAFE' if verdict.get('safe') else 'BLOCKED'} cat={verdict.get('category')} p={verdict.get('score')} {label[:70]}".strip(),
            )
        except Exception:
            pass
        if not verdict.get("safe"):
            raise PermissionError(
                f"ОТКАЗ_ФИЛЬТРА: изображение заблокировано фильтром безопасности ({verdict.get('reason') or verdict.get('category')})."
            )
        return verdict

    def _read_ws_file(self, sandbox_path: str, max_bytes: int = MAX_FILE_BYTES) -> tuple[Path, bytes]:
        fp, allowed_root = self.ctx.sandbox.resolve_workspace_read(
            scope_for(self.ctx), str(sandbox_path or ""), is_owner=self.ctx.is_owner
        )
        if not fp.exists() and not fp.is_symlink():
            raise ValueError(f"Файл не найден в песочнице: {sandbox_path}")
        data = safe_read_workspace(fp, root=allowed_root, max_bytes=max_bytes)
        selected = delivery_artifacts.get()
        if selected and hashlib.sha256(data).hexdigest() not in {r["sha256"] for r in selected}:
            raise ValueError("Project file changed before delivery")
        return fp, data

    async def _download_msg_media(self, msg, max_bytes: int = MAX_FILE_BYTES, thumb: bool = False) -> bytes:
        from .media_cache import download_media_cached
        from .media_utils import unwrap_story_media

        from .project_store import attach_project_messages
        await attach_project_messages(self.ctx, [msg])
        msg = await unwrap_story_media(self.ctx.client, msg)
        size = _msg_file_size(msg)
        if not thumb and size and size > max_bytes:
            raise ValueError(f"Медиа слишком большое ({size // 1_000_000} МБ, лимит {max_bytes // 1_000_000} МБ)")
        cid = int(getattr(self.ctx, "chat_id", 0) or getattr(msg, "chat_id", 0) or 0)
        mid = int(getattr(msg, "id", 0) or 0)
        if thumb:
            try:
                raw, _ = await asyncio.wait_for(
                    download_best_visual(self.ctx.client, msg, max_bytes=min(max_bytes, 16_000_000)),
                    timeout=30.0,
                )
            except asyncio.TimeoutError:
                raise RuntimeError(f"Таймаут скачивания превью из Telegram (>30с, #{mid})")
        else:
            dl_timeout = media_download_timeout(size, max_bytes=max_bytes)
            asked = time.monotonic()
            raw = await download_media_cached(
                self.ctx.client, msg, chat_id=cid, msg_id=mid, timeout=dl_timeout
            )
            if not raw:
                weight = f"{size / 1_000_000:.1f} МБ" if size else "размер неизвестен"
                raise RuntimeError(f"Не удалось скачать медиа #{mid} из Telegram: {weight}, ждали "
                                   f"{time.monotonic() - asked:.0f} с при лимите {dl_timeout:.0f} с")
        if not raw:
            raise RuntimeError(f"Не удалось скачать превью из Telegram (#{mid})")
        if len(raw) > max_bytes:
            raise ValueError("Медиа слишком большое")
        return raw

    # ---------- Shared Internal Implementations (Used by BOTH Direct Tools & Sandbox RPC!) ----------
    @staticmethod
    def _sniff_img_bytes(raw: bytes) -> tuple[str, str]:
        """Return (mime, ext) from real magic bytes, or ('', '') if not a supported image."""
        from .media_gate import sniff_media_kind
        kind, mime = sniff_media_kind(raw)
        if kind == "image" and mime in {
            "image/jpeg", "image/png", "image/webp", "image/gif", "image/avif", "image/heic", "image/bmp"
        }:
            return mime, "jpg" if mime == "image/jpeg" else mime.split("/", 1)[1]
        return "", ""

    async def _is_user_in_current_chat(self, uid: int) -> bool:
        if uid == self.ctx.sender_id or self.ctx.is_owner:
            return True
        recent = await self.ctx.db.get_recent_messages(self.ctx.chat_id, limit=250)
        if any(int(m.get("sender_id") or 0) == uid for m in recent):
            return True
        try:
            await self.ctx.client.get_permissions(self.ctx.chat_id, uid)
            return True
        except Exception:
            return False

    async def _resolve_user(self, target: str | int, *, strict_identity: bool = False) -> tuple[int, str, str]:
        """Resolve 'sender', 'replied', user_id, @username, or Cyrillic/Latin/declined name strictly within THIS chat."""
        t_str = str(target or "").strip()
        if not strict_identity and (not t_str or t_str.lower() in ("sender", "me", "author", "текущий")):
            return self.ctx.sender_id, self.ctx.sender_name, self.ctx.sender_username

        if t_str.lower() in ("replied", "reply", "parent", "реплай"):
            from .context_enrichment import real_reply_to_msg_id
            cur = await self.ctx.client.get_messages(self.ctx.chat_id, ids=self.ctx.msg_id)
            rep_id = real_reply_to_msg_id(cur)
            if rep_id:
                rep = await self.ctx.client.get_messages(self.ctx.chat_id, ids=rep_id)
                if rep and rep.sender_id:
                    snd = await rep.get_sender()
                    nm = f"{getattr(snd, 'first_name', '') or ''} {getattr(snd, 'last_name', '') or ''}".strip() or str(rep.sender_id)
                    return int(rep.sender_id), nm, getattr(snd, "username", "") or ""
            raise ValueError("В текущем сообщении нет реплая на участника")

        if t_str.isdigit():
            uid = int(t_str)
            if not await self._is_user_in_current_chat(uid):
                raise PermissionError("Этот пользователь не найден в текущем чате")
            if self.ctx.memory_engine is not None:
                p_u = await self.ctx.memory_engine.get_user_portrait(self.ctx.chat_id, uid)
                if p_u and p_u.get("display_name"):
                    return uid, str(p_u["display_name"]), str(p_u.get("username") or "")
            try:
                u = await self.ctx.client.get_entity(uid)
                nm = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip() or str(uid)
                return uid, nm, getattr(u, "username", "") or ""
            except Exception:
                return uid, str(uid), ""

        # Allow resolving Slavik himself when asked ("Славик", "твоя ава")
        if t_str.lstrip("@").lower() in ("славик", "славика", "славику", "slavik", "slavik_sweet"):
            try:
                me = await self.ctx.client.get_me()
                if me:
                    fn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip() or "Славик"
                    return int(me.id), fn, getattr(me, "username", "") or ""
            except Exception:
                pass

        best_score = 0.0
        best_hit: Optional[tuple[int, str, str]] = None
        scored_hits: dict[int, tuple[float, str, str]] = {}

        def _consider(uid: int, name: str, uname: str) -> None:
            nonlocal best_score, best_hit
            if uid <= 0:
                return
            sc = name_match_score(t_str, name, uname)
            prev = scored_hits.get(uid)
            if sc > 0 and (prev is None or sc > prev[0]):
                scored_hits[uid] = (sc, name or str(uid), uname or "")
            if sc > best_score:
                best_score = sc
                best_hit = (uid, name or str(uid), uname or "")

        # 1. Fast check on recent messages in THIS chat (also works on lightweight mock DBs)
        recent = await self.ctx.db.get_recent_messages(self.ctx.chat_id, limit=300)
        seen_uids: set[int] = set()
        for m in reversed(recent):
            uid = int(m.get("sender_id") or 0)
            if uid <= 0 or uid in seen_uids:
                continue
            seen_uids.add(uid)
            _consider(uid, m.get("sender_name") or "", m.get("sender_username") or "")
        if best_score >= 0.86 and best_hit:
            ties = [
                (u_k, nm_k, un_k, sc_k)
                for u_k, (sc_k, nm_k, un_k) in scored_hits.items()
                if sc_k >= (best_score - 0.02)
            ]
            if len(ties) > 1 and (strict_identity or best_score < 0.96):
                self._last_resolve_candidates = [
                    {"user_id": u_k, "display_name": nm_k, "username": un_k, "score": round(sc_k, 3)}
                    for u_k, nm_k, un_k, sc_k in sorted(ties, key=lambda x: -x[3])[:5]
                ]
                raise AmbiguousUserError(f"Неоднозначный участник '{target}': несколько совпадений ({len(ties)})")
            if not strict_identity:
                self._last_resolve_candidates = []
                return best_hit
            # A single recent hit can still have a namesake in the full chat directory.

        # 2. Unified ChatPeopleDirectory (ALL distinct chat senders, ALL entity_aliases, portraits,
        #    parenthetical memory nicknames + live Telegram get_participants with phonetic queries!)
        try:
            from .search_notebook import resolve_chat_person
            res_p = await resolve_chat_person(self.ctx.db, self.ctx.client, self.ctx.chat_id, t_str)
            self._last_resolve_candidates = list(res_p.get("candidates") or [])
            m_p = res_p.get("match")
            candidates = self._last_resolve_candidates
            if strict_identity and not m_p and len(candidates) > 1 and candidates[0]["score"] == candidates[1]["score"]:
                raise AmbiguousUserError(t_str)
            if m_p and float(m_p[3]) > best_score:
                best_score = float(m_p[3])
                best_hit = (int(m_p[0]), str(m_p[1] or m_p[0]), str(m_p[2] or ""))
        except AmbiguousUserError:
            raise
        except Exception:
            self._last_resolve_candidates = []

        if best_score >= 0.72 and best_hit:
            return best_hit

        raise ValueError(f"Участник '{target}' не найден в этом чате")

    async def _do_remember_user(self, target: str | int, fact: str) -> dict[str, Any]:
        clean = (fact or "").strip()[:240]
        if not clean:
            return {"ok": False, "error": "Пустой факт"}
        uid, dname, uname = await self._resolve_user(target)
        if self.ctx.memory_engine is None:
            return {"ok": False, "error": "MemoryEngine не инициализирован"}
        from .memory_engine import AuthorityTier
        res = await self.ctx.memory_engine.upsert_memory_item(
            chat_id=self.ctx.chat_id,
            family="atomic",
            kind="fact",
            subject_user_id=uid,
            speaker_user_id=self.ctx.sender_id,
            statement=clean,
            associative_cues=[x for x in (dname, uname) if x and len(x) >= 2],
            provenance="self_asserted" if (uid == self.ctx.sender_id or self.ctx.is_owner) else "peer_report",
            authority_tier=int(AuthorityTier.ADMIN_POLICY if self.ctx.is_owner else AuthorityTier.PEER_ASSERTION),
            source_msg_id=int(self.ctx.msg_id or 0),
        )
        return {"ok": bool(res.get("ok")), "id": res.get("id"), "user_id": uid, "name": dname}

    def _memory_scope(self, requested: Any) -> str:
        """Only the owner may write GLOBAL memory (shown in every chat); everyone else writes chat-scoped."""
        if str(requested or "") == "global" and self.ctx.is_owner:
            return "global"
        return f"chat_{self.ctx.chat_id}"

    async def _guard_lore_overwrite(self, slug: str, scope: str) -> None:
        existing = await self.ctx.db.get_lore(slug)
        if existing and existing.get("scope") != scope and not self.ctx.is_owner:
            raise PermissionError(f"Запись '{slug}' принадлежит другой области памяти — выбери другой slug")

    async def _do_react(self, msg_id: int, emoji: str = "", *, remove: bool = False) -> str:
        from .tool_domains.batch_helpers import is_reaction_remove_token, normalize_tg_reaction_emoji

        c = self.ctx
        if not c.chat.get("allow_reactions", 1):
            return "ОТКАЗ: Реакции выключены в этом чате."
        self._consume_rpc_budget("react", non_owner_max=4, owner_max=8)
        mid = int(msg_id or c.msg_id)
        if remove or is_reaction_remove_token(emoji):
            await c.sender.run_action_safe(
                c.chat_id,
                lambda: c.client(SendReactionRequest(peer=c.chat_id, msg_id=mid, reaction=[])),
                remember_own=False,
            )
            left = await self._own_reactions_now(mid)
            if left:
                return f"Ошибка: снять не вышло — на #{mid} по-прежнему стоит твоя реакция {' '.join(left)}."
            if c.db is not None and hasattr(c.db, "remove_bot_reaction"):
                try:
                    await c.db.remove_bot_reaction(chat_id=c.chat_id, msg_id=mid)
                except Exception:
                    pass
            emit_event("reaction_removed", chat_id=c.chat_id, user_id=c.sender_id, msg_id=mid, turn_id=c.turn_id, data={})
            checked = " (проверено в Telegram)" if left is not None else ""
            return f"Своя реакция с сообщения #{mid} снята{checked}. Реакции на других сообщениях этим вызовом не трогались."
        em = normalize_tg_reaction_emoji((emoji or "👍").strip()[:8] or "👍")
        try:
            await c.sender.run_action_safe(
                c.chat_id,
                lambda: c.client(SendReactionRequest(peer=c.chat_id, msg_id=mid, reaction=[ReactionEmoji(emoticon=em)])),
                remember_own=False,
            )
        except Exception as re_err:
            if "REACTION_INVALID" in str(re_err).upper() and em != "👍":
                em = "👍"
                await c.sender.run_action_safe(
                    c.chat_id,
                    lambda: c.client(SendReactionRequest(peer=c.chat_id, msg_id=mid, reaction=[ReactionEmoji(emoticon=em)])),
                    remember_own=False,
                )
            else:
                raise
        now_own = await self._own_reactions_now(mid)
        if now_own is not None:
            em_norm = em.replace("\ufe0f", "")
            own_norm = {str(x).replace("\ufe0f", "") for x in now_own}
            if em_norm not in own_norm:
                return f"Ошибка: Telegram не показал реакцию {em} на #{mid} после отправки (сейчас твои: {' '.join(now_own) or 'нет'})."
        if c.db is not None and hasattr(c.db, "upsert_message_reactions"):
            try:
                me = await c.client.get_me() if c.client else None
                me_uid = int(getattr(me, "id", 0) or 0)
                await c.db.upsert_message_reactions(
                    chat_id=c.chat_id,
                    msg_id=mid,
                    peers=[{"uid": me_uid, "name": c.settings.bot_name, "emoji": em, "is_bot_self": True}],
                )
            except Exception:
                pass
        emit_event("reaction_sent", chat_id=c.chat_id, user_id=c.sender_id, msg_id=mid, turn_id=c.turn_id, data={"emoji": em})
        return f"Реакция {em} на #{mid} поставлена."

    async def _own_reactions_now(self, msg_id: int) -> Optional[list[str]]:
        """Re-read the message from Telegram and return Slavik's own reactions on it (None if unknown)."""
        c = self.ctx
        if c.client is None:
            return None
        try:
            m = await c.client.get_messages(c.chat_id, ids=int(msg_id))
        except Exception:
            return None
        if isinstance(m, list):
            m = m[0] if m else None
        if not m:
            return None
        res = getattr(getattr(m, "reactions", None), "results", None) or []
        out: list[str] = []
        for rc in res:
            if getattr(rc, "chosen_order", None) is not None:
                r = getattr(rc, "reaction", None)
                out.append(str(getattr(r, "emoticon", "") or getattr(r, "document_id", "") or "?"))
        return out

    async def _copy_own_messages_to_topic(self, ids: list[int], topic_id: int) -> list[int]:
        """Re-post own messages into another forum topic without the «forwarded» header; returns the new msg ids and
        stores them with their old descriptions so Slavik still knows what each picture is."""
        import random as _rnd

        from telethon.tl.functions.messages import ForwardMessagesRequest

        c = self.ctx
        peer = await c.client.get_input_entity(c.chat_id)
        res = await c.sender.run_action_safe(
            c.chat_id,
            lambda: c.client(ForwardMessagesRequest(
                from_peer=peer, id=list(ids), to_peer=peer, random_id=[_rnd.randrange(-2**63, 2**63) for _ in ids],
                top_msg_id=int(topic_id), drop_author=True,
            )),
            remember_own=False,
        )
        new_ids: list[int] = []
        for upd in getattr(res, "updates", None) or []:
            msg = getattr(upd, "message", None)
            if msg is not None and getattr(msg, "id", None) and getattr(upd, "__class__", type(None)).__name__ in (
                "UpdateNewChannelMessage", "UpdateNewMessage"
            ):
                new_ids.append(int(msg.id))
        new_ids.sort()
        me = await c.client.get_me()
        for old_id, new_id in zip(sorted(ids), new_ids):
            row = await c.db.get_message_by_id(c.chat_id, int(old_id)) or {}
            try:
                await c.db.save_message(
                    chat_id=c.chat_id, msg_id=int(new_id), sender_id=int(getattr(me, "id", 0) or 0),
                    sender_name=c.settings.bot_name, sender_username=str(getattr(me, "username", "") or ""),
                    reply_to_msg_id=None, text=str(row.get("text") or ""), media_type=str(row.get("media_type") or ""),
                    media_desc=(f"перенесено из #{old_id}; " + str(row.get("media_desc") or ""))[:900],
                    is_bot=True, max_keep=c.settings.max_stored_msgs_per_chat, thread_id=int(topic_id),
                )
            except Exception:
                pass
            sid_i = int(new_id)
            if sid_i not in c.sent_msg_ids_in_turn:
                c.sent_msg_ids_in_turn.append(sid_i)
        return new_ids

    async def _do_delete_my_messages(
        self,
        msg_ids: Optional[list[int]] = None,
        last_n: int = 1,
        query: str = "",
        move_to_topic: int = 0,
    ) -> str:
        c = self.ctx
        me = await c.client.get_me()
        if not me:
            return "Не удалось определить свой аккаунт."
        max_allowed = 10 if c.is_owner else 3
        q_clean = (query or "").strip().lower()

        from .tool_domains._shared import can_modify_own

        async def _can_delete_msg(m, *, recent_own_context=None) -> bool:
            return await can_modify_own(c, me, m, recent_own_context)

        raw_ids: list[int] = []
        explicit_ids_requested = msg_ids is not None and len(msg_ids) > 0
        for x in (msg_ids or []):
            try:
                ix = int(x)
                if ix > 0 and ix not in raw_ids:
                    raw_ids.append(ix)
            except (TypeError, ValueError):
                continue

        verified: list[int] = []
        if explicit_ids_requested:
            # FAIL-CLOSED: if caller passed explicit msg_ids, NEVER silently fall through to deleting other messages!
            if not raw_ids:
                return "Некорректные msg_ids — удаление отменено."
            fetched = await c.client.get_messages(c.chat_id, ids=raw_ids[:max_allowed])
            if not isinstance(fetched, list):
                fetched = [fetched]
            ctx_msgs: list[Any] = []
            if not c.is_owner:
                try:
                    ctx_msgs = list(await c.client.get_messages(c.chat_id, limit=30) or [])
                except Exception:
                    ctx_msgs = []
            for m in fetched:
                if await _can_delete_msg(m, recent_own_context=ctx_msgs):
                    verified.append(int(m.id))
        elif q_clean:
            # Search directly in live Telegram history (catches command outputs, albums, polls, everything!)
            q_terms = [w for w in re.findall(r"[\wёЁ]{3,}", q_clean)] or [q_clean]
            if any(w.startswith(("лимит", "квот", "тариф", "подпис")) for w in q_terms):
                q_terms = list(dict.fromkeys(q_terms + ["тариф", "лимит", "окно", "сообщения (день)", "безлимит", "картинки (день)"]))
            tg_msgs = list(await c.client.get_messages(c.chat_id, limit=80) or [])
            for m in tg_msgs:
                if not await _can_delete_msg(m, recent_own_context=tg_msgs):
                    continue
                mtxt = (getattr(m, "raw_text", None) or "").lower()
                if any(t in mtxt for t in q_terms):
                    verified.append(int(m.id))
                    if len(verified) >= max_allowed:
                        break
        else:
            n = max(1, min(max_allowed, int(last_n or 1)))
            # If requester directly replied to a message AND asked to delete 1 message: target THAT message (fail-closed!)
            replied_target_rejected = False
            if n <= 1:
                try:
                    cur_msg = await c.client.get_messages(c.chat_id, ids=c.msg_id)
                    rt_cur = getattr(cur_msg, "reply_to", None) if cur_msg else None
                    # Ignore forum topic root header (not an actual reply to a message!)
                    is_real_reply = bool(
                        rt_cur
                        and getattr(rt_cur, "reply_to_msg_id", None)
                        and not (getattr(rt_cur, "forum_topic", False) and getattr(rt_cur, "reply_to_top_id", None) is None)
                    )
                    if is_real_reply:
                        rep = await c.client.get_messages(c.chat_id, ids=int(rt_cur.reply_to_msg_id))
                        ctx_msgs = list(await c.client.get_messages(c.chat_id, limit=25) or []) if not c.is_owner else []
                        if await _can_delete_msg(rep, recent_own_context=ctx_msgs):
                            verified = [int(rep.id)]
                        else:
                            replied_target_rejected = True
                except Exception:
                    pass
            if not verified and not replied_target_rejected:
                # Scan live Telegram history (newest -> oldest) so multi-bubble bursts & replies are ALL captured!
                scan_lim = min(150, max(60, n * 15))
                tg_msgs = list(await c.client.get_messages(c.chat_id, limit=scan_lim) or [])
                for m in tg_msgs:
                    if await _can_delete_msg(m, recent_own_context=tg_msgs):
                        verified.append(int(m.id))
                        if len(verified) >= n:
                            break

        if not verified:
            if q_clean:
                return f"Не нашёл среди своих недавних сообщений в этом чате ничего по теме «{query}»."
            return "Не получилось удалить: либо это не мои сообщения, либо они старше 15 минут / относятся к чужой ветке (такие может удалять только Embro)."

        moved_note = ""
        if int(move_to_topic or 0) > 0:
            # Move = re-post the same messages into the target forum topic (as Slavik's own, albums stay albums),
            # and only after that succeeded delete them here. On failure nothing is deleted.
            try:
                moved_ids = await self._copy_own_messages_to_topic(sorted(verified), int(move_to_topic))
            except Exception as mv_e:
                return f"Перенести в раздел #{int(move_to_topic)} не вышло ({str(mv_e)[:160]}), здесь ничего не удалял."
            if not moved_ids:
                return f"Перенести в раздел #{int(move_to_topic)} не вышло, здесь ничего не удалял."
            moved_note = f"Перенёс {len(moved_ids)} в раздел #{int(move_to_topic)} (там #{moved_ids[0]}–#{moved_ids[-1]}). "

        await c.client.delete_messages(c.chat_id, verified)
        await c.db.delete_messages_by_ids(c.chat_id, verified)
        if not move_to_topic:
            c.managed_own_work = True
        else:
            c.non_control_work_in_turn = True
        await c.db.log_audit(
            "delete_own",
            chat_id=c.chat_id,
            user_id=c.sender_id,
            summary=f"Deleted own msg_ids={verified}" + (f" (query={query[:40]})" if q_clean else ""),
        )
        emit_event(
            "message_delete",
            chat_id=c.chat_id,
            user_id=c.sender_id,
            msg_id=c.msg_id,
            turn_id=c.turn_id,
            data={
                "source": "tool_delete_my_message",
                "requested_ids": raw_ids,
                "last_n": last_n,
                "query": q_clean[:60],
                "deleted_ids": verified,
            },
        )
        if hasattr(c.db, "log_chat_feedback"):
            _trig_del_low = f"{c.trigger_text or ''} {q_clean}".lower()
            _is_reorg_del = bool(
                int(move_to_topic or 0) > 0
                or any(k in _trig_del_low for k in ("перешл", "перенес", "другой раздел", "другую тему", "другую ветк"))
            )
            _del_kind = "bot_msg_moved" if int(move_to_topic or 0) > 0 else "bot_msg_deleted"
            _del_sent = "neutral" if _is_reorg_del else "negative"
            for del_mid in verified[:5]:
                try:
                    orig_t = (
                        await c.db.find_turn_by_sent_msg_id(c.chat_id, del_mid)
                        if hasattr(c.db, "find_turn_by_sent_msg_id")
                        else None
                    )
                    await c.db.log_chat_feedback(
                        chat_id=c.chat_id,
                        turn_id=str((orig_t or {}).get("turn_id") or c.turn_id or ""),
                        trigger_kind=str((orig_t or {}).get("trigger_kind") or c.trigger_kind or ""),
                        bot_msg_id=int(del_mid),
                        actor_user_id=int(c.sender_id or 0),
                        actor_name=str(c.sender_name or ""),
                        feedback_kind=_del_kind,
                        sentiment=_del_sent,
                        preview=(q_clean or f"deleted #{del_mid}")[:160],
                        meta={"deleted_by_turn_id": c.turn_id, "move_to_topic": int(move_to_topic or 0)},
                    )
                except Exception:
                    pass
        return f"{moved_note}Удалил свои сообщения: {', '.join(f'#{i}' for i in verified)}."

    _quieter_admin_cd: dict[int, float] = {}

    async def _do_be_quieter(self, reason: str = "") -> dict[str, Any]:
        """«Вмешивайся реже» from Embro or a chat admin (incl. anonymous group admins).
        Raises the Decision-1 (`context_ai`) threshold and cooldown of this chat. A chat admin may do it once an hour
        and Embro gets an alert."""
        c = self.ctx
        if c.is_dm:
            raise ValueError("В личке Славик сам не вклинивается — менять нечего")
        allowed = bool(c.is_owner)
        is_anon_admin = bool(not c.is_dm and int(c.sender_id or 0) == int(c.chat_id or 0))
        if not allowed and is_anon_admin:
            allowed = True
        if not allowed and c.client is not None:
            try:
                perms = await c.client.get_permissions(c.chat_id, c.sender_id)
                allowed = bool(getattr(perms, "is_admin", False) or getattr(perms, "is_creator", False))
            except Exception:
                allowed = False
        if not allowed:
            raise PermissionError("Сделать Славика тише в чате могут только админы этого чата или Embro — у спросившего таких прав нет.")
        now = time.time()
        if not c.is_owner:
            last_cd = float(self._quieter_admin_cd.get(int(c.chat_id), 0.0))
            if now - last_cd < 3600.0:
                rem_min = max(1, int((3600.0 - (now - last_cd)) // 60))
                return {
                    "ok": True,
                    "changed": False,
                    "note": f"В этом чате порог уже снижали недавно — следующее снижение админом доступно через ~{rem_min} мин.",
                }
        ch = await c.db.get_chat(c.chat_id) or {}
        before = {
            "context_reply_threshold": float(ch.get("context_reply_threshold") or 0.68),
            "context_reply_cooldown_sec": int(ch.get("context_reply_cooldown_sec") or 25),
        }
        after = dict(before)
        after["context_reply_threshold"] = round(min(0.95, before["context_reply_threshold"] + 0.1), 2)
        after["context_reply_cooldown_sec"] = int(min(3600, max(60, before["context_reply_cooldown_sec"] * 2)))
        if after == before:
            return {
                "ok": True,
                "changed": False,
                "before": before,
                "after": after,
                "note": "Автономные вклинивания в этом чате уже выключены или стоят на минимуме — ничего не менялось.",
            }
        await c.db.update_chat(c.chat_id, **after)
        if not c.is_owner:
            self._quieter_admin_cd[int(c.chat_id)] = now
        await c.db.log_audit("self_quieter", chat_id=c.chat_id, user_id=c.sender_id, summary=f"{before} -> {after} ({(reason or '')[:80]})")
        if not c.is_owner and callable(getattr(c, "owner_alert_fn", None)):
            try:
                title_c = str(ch.get("title") or c.chat_id)
                await c.owner_alert_fn(
                    f"ℹ️ Админ {c.sender_name} в чате «{title_c}» (`{c.chat_id}`) снизил автономные вклинивания (`quieter`): "
                    f"threshold {before['context_reply_threshold']}→{after['context_reply_threshold']}, "
                    f"cooldown {before['context_reply_cooldown_sec']}→{after['context_reply_cooldown_sec']}с. Причина: {(reason or 'не указана')[:100]}"
                )
            except Exception:
                pass
        return {
            "ok": True,
            "changed": True,
            "before": before,
            "after": after,
            "note": "Сделано: в этом чате Славик теперь реже вклинивается сам. На прямые обращения отвечает как раньше.",
        }

    async def _do_manage_self_settings(
        self,
        action: str,
        target: str = "",
        reason: str = "",
        settings_patch: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        c = self.ctx
        if (action or "").strip().lower() == "quieter":
            return await self._do_be_quieter(reason)
        if not c.is_owner:
            if (action or "").strip().lower() == "get_settings":
                raise PermissionError(
                    "Настройки бота доступны только Embro. Чтобы узнать лимиты участника или бюджет чата — вызови read-only инструмент check_my_quota!"
                )
            raise PermissionError("Менять чёрный список и настройки Славика может только Embro.")

        act = (action or "").strip().lower()
        me = await c.client.get_me()
        me_id = int(me.id) if me else 0

        async def _resolve_any_target(raw_t: str) -> tuple[int, str]:
            t = (raw_t or "").strip()
            if not t:
                raise ValueError("Укажи @username, user_id или 'replied'")
            if t.lower() in ("replied", "reply", "реплай"):
                uid, _, un = await self._resolve_user("replied")
                return uid, un
            if t.isdigit():
                uid = int(t)
                un = ""
                try:
                    u = await c.client.get_entity(uid)
                    un = getattr(u, "username", "") or ""
                except Exception:
                    pass
                return uid, un
            clean_un = t.lstrip("@")
            try:
                u = await c.client.get_entity(clean_un)
                return int(u.id), (getattr(u, "username", "") or clean_un)
            except Exception:
                try:
                    uid, _, un = await self._resolve_user(t)
                    return uid, un or clean_un
                except Exception:
                    return 0, clean_un

        if act == "ignore_list":
            rows = await c.db.list_ignored_users()
            return {"ok": True, "ignored": rows}

        if act == "ignore_add":
            uid, un = await _resolve_any_target(target)
            if uid and (uid == c.settings.owner_id or uid == me_id):
                raise ValueError("Нельзя добавить владельца или самого Славика в чёрный список")
            iid = await c.db.add_ignored_user(user_id=uid, username=un, reason=reason, added_by=c.sender_id)
            await c.db.log_audit("ignore_add", chat_id=c.chat_id, user_id=c.sender_id, summary=f"Added uid={uid} @{un} ({reason[:80]})")
            return {"ok": True, "id": iid, "user_id": uid, "username": un}

        if act == "ignore_remove":
            uid, un = await _resolve_any_target(target)
            cnt = await c.db.remove_ignored_user(user_id=uid, username=un)
            await c.db.log_audit("ignore_remove", chat_id=c.chat_id, user_id=c.sender_id, summary=f"Removed uid={uid} @{un} (cnt={cnt})")
            return {"ok": True, "removed": cnt, "user_id": uid, "username": un}

        if act == "get_settings":
            ch = await c.db.get_chat(c.chat_id) or {}
            glob = {
                k: await c.db.get_setting(k, "")
                for k in ("chat_model", "aux_model", "image_model", "music_model", "video_model", "reasoning_effort", "visual_qa_enabled", "web_refs_enabled", "trigger_aliases")
            }
            ign = await c.db.list_ignored_users()
            return {"ok": True, "chat": ch, "global": glob, "ignored": ign}

        if act == "update_chat":
            allowed_chat = {
                "enabled", "allow_spontaneous", "human_typos", "allow_deletion_react",
                "allow_proactive", "dream_enabled", "afterthought_enabled", "allow_sandbox", "sandbox_owner_only", "allow_art", "allow_voice", "allow_music",
                "allow_stickers", "allow_reactions", "allow_user_save_stickers", "allow_nsfw", "allow_tg_links",
                "user_daily_msg_limit", "user_daily_art_limit", "daily_msg_limit", "daily_art_limit",
                "daily_music_limit", "user_daily_music_limit", "music_model_override",
                "art_cooldown_sec", "dynamic_limits_enabled", "persona_id", "persona_facets", "model_override", "voice_override",
                "active_hours", "custom_note", "limit_stub_text",
            }
            patch = {k: v for k, v in (settings_patch or {}).items() if k in allowed_chat}
            if not patch:
                raise ValueError("Нет допустимых параметров для изменения настроек чата")
            await c.db.update_chat(c.chat_id, **patch)
            await c.db.log_audit("self_settings_chat", chat_id=c.chat_id, user_id=c.sender_id, summary=f"Updated chat: {patch}")
            return {"ok": True, "updated": patch}

        if act == "update_global":
            allowed_global = {
                "reasoning_effort", "chat_model", "aux_model", "image_model", "music_model", "video_model",
                "visual_qa_enabled", "web_refs_enabled", "trigger_aliases",
            }
            patch = {k: str(v) for k, v in (settings_patch or {}).items() if k in allowed_global}
            if not patch:
                raise ValueError("Нет допустимых глобальных параметров")
            if "reasoning_effort" in patch and patch["reasoning_effort"] not in ("none", "low", "medium", "high"):
                raise ValueError("reasoning_effort должен быть none, low, medium или high")
            for k, v in patch.items():
                await c.db.set_setting(k, v)
            await c.db.log_audit("self_settings_global", chat_id=c.chat_id, user_id=c.sender_id, summary=f"Updated global: {patch}")
            return {"ok": True, "updated": patch}

        if act == "reset_limits":
            t_low = (target or "").strip().lower()
            if not t_low or t_low in ("all", "всем", "чат", "chat"):
                await c.db.reset_all_usage(today_str(), chat_id=c.chat_id)
                await c.db.log_audit("reset_limits", chat_id=c.chat_id, user_id=c.sender_id, summary="Reset all limits in chat")
                return {"ok": True, "scope": "chat_all"}
            uid, un = await _resolve_any_target(target)
            if not uid:
                raise ValueError("Не удалось найти участника для сброса лимитов")
            await c.db.reset_user_daily_usage(today_str(), c.chat_id, uid)
            await c.db.log_audit("reset_limits", chat_id=c.chat_id, user_id=c.sender_id, summary=f"Reset limits uid={uid}")
            return {"ok": True, "scope": "user", "user_id": uid}

        if act == "adjust_user_limit":
            uid, un = await _resolve_any_target(target or "replied")
            if not uid:
                raise ValueError("Укажи участника (@username, имя или 'replied')")
            sp = settings_patch or {}
            dm = int(sp.get("delta_msg") or 0)
            da = int(sp.get("delta_art") or 0)
            if not dm and not da:
                raise ValueError("Укажи delta_msg и/или delta_art в settings")
            await c.db.adjust_user_bonus(c.chat_id, uid, delta_msg=dm, delta_art=da)
            st_txt = await c.quotas.format_user_status(c.chat_id, uid)
            await c.db.log_audit("adjust_limit", chat_id=c.chat_id, user_id=c.sender_id, summary=f"uid={uid} dm={dm:+d} da={da:+d}")
            return {"ok": True, "user_id": uid, "delta_msg": dm, "delta_art": da, "status": st_txt}

        raise ValueError(f"Неизвестное действие: {act}")

    async def _do_schedule_followup(
        self, *, about: str, when: str = "", delay_minutes: int = 0, target_user: str = ""
    ) -> dict[str, Any]:
        c = self.ctx
        clean_about = (about or "").strip()[:260]
        if not clean_about:
            raise ValueError("Не указано, о чём напомнить.")
        pending = await c.db.count_pending_agenda(c.chat_id)
        if pending >= 12 and not c.is_owner:
            raise RuntimeError("В этом чате уже максимум активных напоминаний (12).")
        recurrence = ""
        if (when or "").strip():
            ping_ts, recurrence, when_lbl = parse_natural_when(when)
        else:
            mins = max(1, min(43200, int(delay_minutes or 60)))
            ping_ts = time.time() + mins * 60
            when_lbl = datetime.fromtimestamp(ping_ts, TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
        target = (target_user or c.sender_name).strip()[:80]
        # Deduplicate colliding pending reminders within ±20 min on the same topic/target (#815386 fix)
        replaced_id = 0
        try:
            existing_items = await c.db.list_chat_agenda(c.chat_id, status="pending", limit=20)
            new_toks = {w for w in re.findall(r"[а-яёa-z0-9]{4,}", clean_about.lower())}
            for ex in existing_items or ():
                if abs(float(ex.get("ping_at") or 0.0) - float(ping_ts)) > 1200.0:
                    continue
                ex_about = str(ex.get("about") or "").strip().lower()
                ex_tgt = str(ex.get("target_user") or "").strip().lower()
                ex_toks = {w for w in re.findall(r"[а-яёa-z0-9]{4,}", ex_about)}
                overlap = (len(new_toks & ex_toks) / max(1, min(len(new_toks), len(ex_toks)))) if (new_toks and ex_toks) else 0.0
                if ex_about == clean_about.lower() or (overlap >= 0.45 and (ex_tgt == target.lower() or overlap >= 0.65)):
                    await c.db.cancel_agenda_item(int(ex["id"]), chat_id=c.chat_id)
                    replaced_id = int(ex["id"])
                    break
        except Exception:
            pass
        aid = await c.db.create_agenda_item(
            c.chat_id,
            target,
            clean_about,
            ping_ts,
            recurrence=recurrence,
            created_by=c.sender_id,
            thread_id=c.thread_id,
        )
        if c.memory_engine is not None:
            try:
                from .memory_engine import AuthorityTier
                await c.memory_engine.upsert_memory_item(
                    chat_id=c.chat_id, family="atomic", kind="open_loop",
                    subject_user_id=c.sender_id, speaker_user_id=c.sender_id,
                    slot_key=f"agenda_{aid}", statement=f"Напоминание ({target}): {clean_about}",
                    associative_cues=[target, "напоминание"], provenance="self_asserted",
                    authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                    salience=8, source_msg_id=int(c.msg_id or 0), share_scope="local",
                )
            except Exception:
                pass
        return {
            "ok": True,
            "id": aid,
            "replaced_id": replaced_id,
            "when_local": when_lbl,
            "recurrence": recurrence or "once",
            "target_user": target,
            "about": clean_about,
        }

    async def _do_send_voice(
        self,
        text: str,
        voice_id: str = "",
        *,
        style: str = "",
        scene: str = "",
        pace: str = "",
        accent: str = "",
        speakers: Optional[list[dict[str, str]]] = None,
        lyrics_source_url: str = "",
        receipt: Optional[dict] = None,
    ) -> str:
        c = self.ctx
        if not c.chat.get("allow_voice", 1):
            set_call_ok(False)
            record_call_effect("status", "unavailable")
            return "Голосовые сообщения отключены в этом чате."
        txt = normalize_owner_name((text or "").strip())
        speakable_txt = re.sub(r"\[[^\]]*\]", " ", txt).strip()
        if not txt or not speakable_txt:
            raise ValueError("Пустой произносимый текст для голосового")
        p_voice = str((c.persona or {}).get("voice_id") or "").strip()
        p_prov = str((c.persona or {}).get("tts_provider") or "").strip()
        from .memory_engine.operational_skills import project
        voice_formats = await project(c, "caller_llm", capability="send_voice")
        defaults = {}
        applied = set()
        explicit = dict(style=style, scene=scene, pace=pace, accent=accent)
        for fmt in voice_formats:
            if fmt.skill_id:
                for field_name, value in fmt.fields.items():
                    if isinstance(value, str):
                        if field_name in explicit and not explicit[field_name] and value and field_name not in defaults:
                            defaults[field_name] = value
                            applied.add(fmt.skill_id)
        style = style or defaults.get("style", "")
        scene = scene or defaults.get("scene", "")
        pace = pace or defaults.get("pace", "")
        accent = accent or defaults.get("accent", "")
        explicit_v, voice_before = (voice_id or "").strip(), c.last_voice_id_in_turn
        # A 1-speaker list is a single voice, not a multi-speaker dialogue — unwrap cleanly so display/meta keeps the real voice name.
        if speakers and isinstance(speakers, list) and len(speakers) == 1 and isinstance(speakers[0], dict):
            _sp0 = speakers[0]
            _sp0_name = str(_sp0.get("name") or "").strip()
            _sp0_v = str(_sp0.get("voice") or _sp0.get("voice_id") or "").strip()
            if not explicit_v and (_sp0_v or _sp0_name):
                explicit_v = _sp0_v or _sp0_name
            if _sp0_name:
                _stripped_sp0 = re.sub(rf"^(?:{re.escape(_sp0_name)})\s*:\s*", "", txt, flags=re.I | re.M).strip()
                if _stripped_sp0:
                    txt = _stripped_sp0
            speakers = None
        if explicit_v:
            c.last_voice_id_in_turn = explicit_v
        elif not speakers and c.last_voice_id_in_turn:
            # Inherit the voice chosen earlier in THIS same turn (e.g. 2nd voice in "запиши пару голосовых женским голосом")
            explicit_v = c.last_voice_id_in_turn
        if not speakers:
            explicit_v = explicit_v or defaults.get("voice_id", "")
        chat_v = (c.chat.get("voice_override") or "").strip()
        # Preserve chat's saved style if user didn't pass explicit style
        saved_style = ""
        if "|" in chat_v:
            chat_v_name, saved_style = [x.strip() for x in chat_v.split("|", 1)]
        else:
            chat_v_name = chat_v

        eff_style = (style or "").strip() or (saved_style if not explicit_v else "")
        global_prov = (await c.db.get_setting("tts_provider", c.settings.default_tts_provider) or "fish").strip().lower()
        global_voice = (await c.db.get_setting("tts_voice", c.settings.default_tts_voice) or DEFAULT_FISH_VOICE_ID).strip()
        raw_voice = explicit_v or chat_v_name or p_voice or global_voice
        fish_ok = bool(c.fish and getattr(c.fish, "available", False))
        voice_display = raw_voice

        from .fish_voice import FISH_DIALOGUE_LIMIT, fish_segments, local_fish_voice, lookup_fish_voice, resolve_dialogue
        line_facts = {}
        if speakers:
            cast = await resolve_dialogue(speakers, fish=c.fish, fish_available=fish_ok,
                                          gemini_available=c.llm.gemini_tts.available)
            if not cast["ok"]:
                set_call_ok(False)
                return json.dumps(cast, ensure_ascii=False)
            speakers, prov = cast["speakers"], cast["provider"]
            voice = voice_display = f"multi({len(speakers)})"
            if prov == "fish":
                try:
                    segments = fish_segments(txt, {sp["name"].lower(): sp["voice"] for sp in speakers})
                except ValueError as exc:
                    set_call_ok(False)
                    return json.dumps(dict(ok=False, error=str(exc)))
                line_facts = dict(total_lines=len(segments), truncated_lines=max(0, len(segments) - FISH_DIALOGUE_LIMIT))
        elif fish_ok and (local_voice := local_fish_voice(raw_voice)):
            prov, voice = "fish", local_voice
            voice_display = fish_voice_label(voice)
        elif raw_voice and raw_voice.startswith(("ru-", "kk-", "uk-", "en-")):
            prov = "edge"
            voice = raw_voice
        elif is_gemini_voice(raw_voice) and c.llm.gemini_tts.available:
            # Respect explicit Gemini voice OR permanent chat/persona Gemini voice_override even when Fish Audio is active!
            prov = "gemini"
            voice = resolve_gemini_voice(raw_voice, default="Puck")["name"]
            voice_display = voice
        elif fish_ok and (global_prov == "fish" or p_prov == "fish" or bool(explicit_v)):
            prov = "fish"
            if explicit_v and not is_fish_voice_id(explicit_v):
                voice = await lookup_fish_voice(explicit_v, c.fish)
                c.last_voice_id_in_turn = voice
                if not voice:
                    set_call_ok(False)
                    if receipt is not None:
                        receipt.update(error="voice_not_found", requested_voice=explicit_v, catalog_hits=0)
                    return f"Голос «{explicit_v}» не найден в каталоге Fish Audio (голосовое НЕ отправлено, catalog_hits=0)."
                voice_display = fish_voice_label(voice)
            elif is_fish_voice_id(raw_voice):
                voice = raw_voice
                voice_display = fish_voice_label(voice)
            else:
                voice = global_voice if is_fish_voice_id(global_voice) else DEFAULT_FISH_VOICE_ID
                voice_display = fish_voice_label(voice)
        elif c.llm.gemini_tts.available:
            prov = "gemini"
            voice = resolve_gemini_voice(raw_voice, default="Puck")["name"]
            voice_display = voice
        else:
            prov = global_prov or "edge"
            voice = raw_voice or DEFAULT_FISH_VOICE_ID

        spoken = "\n".join(t for _, t in segments[:FISH_DIALOGUE_LIMIT]) if line_facts else txt
        record_call_effect("skill_version_ids", sorted(applied))
        record_call_effect("applied_parameters", dict(voice_id=voice, provider=prov, style=eff_style,
                                                      scene=scene, pace=pace, accent=accent))
        # v38.5 (P1.4): Track TTS in OperationRegistry, start Telegram `record-audio` action BEFORE HTTP synthesis,
        # and run long (>500 chars) or multi-speaker TTS asynchronously so dialogue is never blocked for 30-50s!
        _ops_reg = getattr(c, "ops", None) or getattr(getattr(c, "art", None), "ops", None)
        _tts_op_id = f"tts-{int(c.msg_id or 0)}-{int(time.time() * 1000) % 100000}"
        service = VoiceRenderService(c, target_for(c))
        in_project = isinstance(service.target, ProjectTarget)
        _is_long_async_tts = bool(
            not in_project and not c.project_runtime and _ops_reg is not None
            and c.client is not None
            and (len(txt) > 500 or bool(speakers))
        )

        async def _synthesize_now() -> tuple[Optional[bytes], dict[str, Any]]:
            return await service.render(txt, provider=prov, voice=voice, style=eff_style,
                                        scene=scene, pace=pace, accent=accent, speakers=speakers,
                                        **({"exact_voice": True} if explicit_v and not speakers else {}))

        if _is_long_async_tts:
            self._consume_media_send()
            _ops_reg.register(
                op_id=_tts_op_id,
                kind="tts",
                chat_id=int(c.chat_id),
                thread_id=int(c.delivery_topic or 0),
                user_id=int(c.sender_id or 0),
                user_name=str(c.sender_name or ""),
                trigger_msg_id=int(c.msg_id or 0),
                summary=txt[:90],
                status="running",
                stage="synthesizing",
            )
            c.sent_media_in_turn = True
            c.sent_voice_in_turn = True

            async def _bg_tts_job() -> None:
                try:
                    if hasattr(c.client, "action"):
                        async with c.client.action(c.chat_id, "record-audio"):
                            bg_ogg, bg_meta = await _synthesize_now()
                    else:
                        bg_ogg, bg_meta = await _synthesize_now()
                    if not bg_ogg:
                        _ops_reg.update(_tts_op_id, status="failed", stage="empty_audio")
                        return
                    if explicit_v and not speakers and bg_meta.get("voice", voice) != voice:
                        _ops_reg.update(_tts_op_id, status="failed", stage="voice_mismatch")
                        return
                    if line_facts:
                        line_facts.update(synthesized_lines=bg_meta.get("synthesized_lines"))
                    _ops_reg.update(_tts_op_id, stage="uploading")
                    bio_bg = io.BytesIO(bg_ogg)
                    bio_bg.name = "slavik_voice.ogg"
                    bg_sid = await c.sender.send_file_safe(
                        c.client, c.chat_id, bio_bg, reply_to=c.delivery_reply, voice_note=True,
                        action="record-audio", thread_id=c.delivery_topic,
                    )
                    if not bg_sid:
                        _ops_reg.update(_tts_op_id, status="failed", stage="missing_telegram_message_id")
                        return
                    eff_p_bg = bg_meta.get("provider") or prov
                    eff_m_bg = bg_meta.get("model") or (c.settings.fish_audio_model if eff_p_bg == "fish" else eff_p_bg)
                    eff_v_bg = bg_meta.get("voice") or voice
                    await self._record_bot_media(
                        bg_sid, "voice",
                        f"Голосовое ({eff_p_bg}/{eff_m_bg}, voice_id={eff_v_bg}): {spoken[:400]}",
                    )
                    from .flight import save_receipts
                    async with c.db._write_lock:
                        await save_receipts(
                            c.db.conn, c.chat_id, c.turn_id, [bg_sid], [], requester_id=c.sender_id,
                            operation_id=_tts_op_id, source_msg_id=c.msg_id, delivery_kind="tts",
                            target_thread=c.delivery_topic,
                        )
                        await c.db.conn.commit()
                        from .memory_engine.outcome_window import notify_receipts
                        await notify_receipts(c.db, c.chat_id, [bg_sid])
                    _ops_reg.update(
                        _tts_op_id, status="done", stage="delivered",
                        delivered_revision=1, delivered_msg_id=int(bg_sid or 0),
                        meta_patch=line_facts,
                    )
                except Exception as _bg_e:
                    log.warning("Async TTS job %s failed: %s", _tts_op_id, _bg_e)
                    _ops_reg.update(_tts_op_id, status="failed", stage="error", note=public_error(_bg_e)[:140])

            _bg_t = asyncio.create_task(_bg_tts_job())
            _ops_reg.bind_task(_tts_op_id, _bg_t)
            _bg_set = getattr(c, "live_bg_tasks", None)
            if isinstance(_bg_set, set):
                _bg_set.add(_bg_t)
                _bg_t.add_done_callback(_bg_set.discard)
            try:
                record_call_effect("delivery_status", "queued")
            except Exception:
                pass
            if receipt is not None:
                receipt.update(status="queued", operation_id=_tts_op_id, **line_facts)
            queued_lines = "".join(f" | {k}={v}" for k, v in line_facts.items())
            return (
                f"Длинное/многоголосое голосовое запущено в фоне (op_id={_tts_op_id} | "
                f"requested_voice={explicit_v or voice} | chars={len(txt)}{queued_lines} | status=running)."
            )

        if _ops_reg is not None:
            _ops_reg.register(
                op_id=_tts_op_id,
                kind="tts",
                chat_id=int(c.chat_id),
                thread_id=int(c.delivery_topic or 0),
                user_id=int(c.sender_id or 0),
                user_name=str(c.sender_name or ""),
                trigger_msg_id=int(c.msg_id or 0),
                summary=txt[:90],
                status="running",
                stage="synthesizing",
            )
        try:
            if not in_project and c.client is not None and hasattr(c.client, "action"):
                async with c.client.action(c.chat_id, "record-audio"):
                    ogg, tts_meta = await _synthesize_now()
            else:
                ogg, tts_meta = await _synthesize_now()
        except Exception as exc:
            if _ops_reg is not None:
                _ops_reg.update(_tts_op_id, status="failed", stage="synthesis_error", note=public_error(exc)[:140])
            raise RuntimeError(f"Синтез не отправлен. {prov}, голос {voice}: {public_error(exc)}") from exc
        if _ops_reg is not None:
            _ops_reg.update(_tts_op_id, status=("done" if ogg else "failed"), stage=("synthesized" if ogg else "empty"))
        from . import flight
        actual_voice = tts_meta.get("voice") or voice
        conflict = bool(voice and actual_voice != voice and not speakers)
        flight.record("voice.synthesis", dict(request=c.trigger_text, text=txt, requested=voice,
                      actual=actual_voice, style=eff_style, pace=pace, accent=accent, scene=scene,
                      fallback=tts_meta.get("fallback"), audio_verified=None), ok=bool(ogg) and not conflict)
        if not ogg or (conflict and explicit_v):
            raise ValueError(f"Синтез не отправлен. Запрошен {voice}, получен {actual_voice}, байт {len(ogg or b'')}.")
        if line_facts:
            line_facts.update(synthesized_lines=tts_meta.get("synthesized_lines"))
            record_call_effect("voice_lines", line_facts)
        if in_project:
            result = await service.save(ogg, tts_meta.get("provider") or prov, actual_voice)
            result.update(line_facts, model=tts_meta.get("model") or prov)
            if receipt is not None:
                receipt.update(status="staged")
            record_call_effect("artifact_id", result["artifact_id"])
            return json.dumps(result, ensure_ascii=False)
        self._consume_media_send()
        bio = io.BytesIO(ogg)
        bio.name = "slavik_voice.ogg"
        sent_id = await c.sender.send_file_safe(
            c.client, c.chat_id, bio, reply_to=c.delivery_reply, voice_note=True, action="record-audio", thread_id=c.delivery_topic
        )
        if not sent_id:
            set_call_ok(False)
            return json.dumps(dict(ok=False, error="missing_telegram_message_id"))
        if receipt is not None:
            receipt.update(status="delivered", sent_msg_id=sent_id, **line_facts)
        eff_prov = tts_meta.get("provider") or prov
        eff_model = tts_meta.get("model") or (c.settings.fish_audio_model if eff_prov == "fish" else eff_prov)
        eff_voice_id = tts_meta.get("voice") or voice
        record_call_effect("applied_parameters", dict(voice_id=eff_voice_id, provider=eff_prov,
            style=eff_style, scene=scene, pace=pace, accent=accent))
        eff_voice_disp = voice_display if (eff_prov == prov and eff_voice_id == voice) else eff_voice_id
        fb_tag = " [fallback]" if tts_meta.get("fallback") == "1" else ""
        style_tag = f" | стиль: {eff_style[:50]}" if eff_style else ""
        prov_tag = (f"Fish Audio {eff_model}" if eff_prov == "fish" else f"{eff_prov} ({eff_model})") + fb_tag
        src_tag = f" | источник: {lyrics_source_url[:90]}" if lyrics_source_url else ""
        desc_txt = f"{spoken[:500]}… [усечено, всего {len(spoken)} симв.]" if len(spoken) > 500 else spoken
        # the id stays beside the display name: 11.12 a voice named only by its look could not be found again
        voice_tag = eff_voice_disp if str(eff_voice_disp) == str(eff_voice_id) else f"{eff_voice_disp}, voice_id={eff_voice_id}"
        await self._record_bot_media(sent_id, "voice", f"Голосовое ({prov_tag}, {voice_tag}{style_tag}{src_tag}): {desc_txt}")
        c.sent_media_in_turn = True
        c.sent_voice_in_turn = True
        try:
            record_call_effect("delivery_status", "delivered")
            if sent_id:
                record_call_effect("sent_media_ids", [int(sent_id)])
        except Exception:
            pass
        if getattr(c, "ledger", None) is not None and hasattr(c.ledger, "record_artifact"):
            c.ledger.record_artifact(
                kind="voice_ogg",
                msg_id=int(sent_id or 0),
                voice_id=str(eff_voice_id or ""),
                recipient_msg_id=int(c.delivery_reply or 0),
                note=prov_tag,
            )
        same_as_prev_voice = bool(voice_before and voice_before == eff_voice_id)
        c.last_voice_id_in_turn = str(eff_voice_id or "")
        echo_bits = [
            f"msg_id=#{sent_id or 0}",
            f"движок={prov_tag}",
            f"requested_voice={explicit_v or voice}",
            f"applied_voice={eff_voice_disp} ({eff_voice_id})",
            f"same_as_previous_voice={same_as_prev_voice}",
        ]
        echo_bits.extend(f"{k}={v}" for k, v in line_facts.items())
        if eff_style:
            echo_bits.append(f"style={eff_style[:50]}")
        if scene:
            echo_bits.append(f"scene={scene[:40]}")
        if pace:
            echo_bits.append(f"pace={pace[:30]}")
        if accent:
            echo_bits.append(f"accent={accent[:30]}")
        if lyrics_source_url:
            echo_bits.append(f"lyrics_source={lyrics_source_url[:100]}")
        spoken_echo = f"{spoken[:600]}… [усечено, всего {len(spoken)} симв.]" if len(spoken) > 600 else spoken
        return (
            f"Голосовое доставлено в чат ({' | '.join(echo_bits)}).\n"
            f"Фактически озвученный текст: «{spoken_echo}»"
        )

    async def _refresh_sticker_ref(self, row: dict[str, Any]) -> Optional[InputDocument]:
        """Telegram file_reference expires: re-fetch the sticker set via InputStickerSetID (preferred) or short_name
        and store fresh refs + resolved metadata for the whole pack."""
        from telethon.tl.types import InputStickerSetID

        c = self.ctx
        set_id = int(row.get("set_id") or 0)
        set_hash = int(row.get("set_access_hash") or 0)
        pack = (row.get("pack_short") or "").strip()
        req_set: Any = None
        if set_id != 0 and set_hash != 0:
            req_set = InputStickerSetID(id=set_id, access_hash=set_hash)
        elif pack and not pack.isdigit() and pack not in ("account_fav",) and not pack.startswith("chat_"):
            req_set = InputStickerSetShortName(short_name=pack)
        if req_set is None:
            return None
        res = await c.client(GetStickerSetRequest(stickerset=req_set, hash=0))
        ss_obj = getattr(res, "set", None)
        real_short = str(getattr(ss_obj, "short_name", "") or "")
        real_title = str(getattr(ss_obj, "title", "") or "")
        real_sid = int(getattr(ss_obj, "id", 0) or set_id)
        real_shash = int(getattr(ss_obj, "access_hash", 0) or set_hash)
        fresh: Optional[InputDocument] = None
        for doc in getattr(res, "documents", None) or []:
            if not await c.db.get_sticker(int(doc.id)):
                continue
            await c.db.update_sticker_ref(
                int(doc.id),
                int(doc.access_hash),
                base64.b64encode(doc.file_reference or b"").decode("ascii"),
                pack_short=real_short,
                pack_title=real_title,
                set_id=real_sid,
                set_access_hash=real_shash,
            )
            if int(doc.id) == int(row["doc_id"]):
                fresh = InputDocument(id=doc.id, access_hash=doc.access_hash, file_reference=doc.file_reference or b"")
        return fresh

    async def _send_sticker_by_id(
        self,
        doc_id: int = 0,
        *,
        query: str = "",
        emoji: str = "",
        pack: str = "",
        kind: str = "sticker",
        live_search: bool = False,
        caption: str = "",
    ) -> str:
        from .sticker_gif_engine import (
            record_sent_doc,
            search_live_telegram_sticker,
            search_stickers_hybrid,
            send_gif_from_tool,
        )

        c = self.ctx
        if not c.chat.get("allow_stickers", 1):
            return "Стикеры и гифки выключены в этом чате."

        # Variant A: kind='gif' routes through hybrid saved/chat GIF search + live Telegram @gif (Tenor)
        if str(kind or "sticker").strip().lower() in ("gif", "animation", "гифка"):
            return await send_gif_from_tool(
                self,
                doc_id=int(doc_id or 0),
                query=str(query or emoji or ""),
                live_search=bool(live_search),
                caption=str(caption or ""),
            )

        fav_st_ids: set[int] = set()
        _me_st = getattr(c, "memory_engine", None)
        if _me_st is not None:
            try:
                from .memory_engine.visual_memory import list_favorite_sticker_doc_ids
                fav_st_ids = await list_favorite_sticker_doc_ids(_me_st, int(c.chat_id))
            except Exception:
                fav_st_ids = set()
        match: Optional[dict[str, Any]] = None
        top_score = 0.0
        if int(doc_id or 0) > 0:
            row_id = await c.db.get_sticker(int(doc_id))
            if row_id and row_id.get("approved") and int(row_id.get("chat_scope") or 0) in (0, int(c.chat_id)):
                match = row_id
        if not match and not live_search and (query.strip() or emoji.strip() or pack.strip()) and hasattr(c.db, "search_stickers"):
            cands, top_score = await search_stickers_hybrid(
                c.db, c.vec_mem, query=query, emoji=emoji, pack=pack, chat_id=int(c.chat_id), limit=6,
                favorite_doc_ids=fav_st_ids,
            )
            if cands:
                match = cands[0]
        # On-demand live Telegram pack lookup ONLY for installed account packs (or explicit owner request)
        # to prevent unvetted arbitrary public packs from bypassing moderation or polluting global stickers!
        if not match and pack.strip() and c.client is not None:
            s_short = pack.strip().split("?")[0].split("#")[0].rstrip("/").split("/")[-1].strip()
            if s_short:
                installed_allowed = False
                if c.is_owner:
                    installed_allowed = True
                else:
                    try:
                        from telethon.tl.functions.messages import GetAllStickersRequest

                        all_st = await c.client(GetAllStickersRequest(hash=0))
                        installed_shorts = {
                            str(getattr(st_s, "short_name", "") or "").lower()
                            for st_s in (getattr(all_st, "sets", None) or [])
                        }
                        installed_allowed = s_short.lower() in installed_shorts
                    except Exception:
                        installed_allowed = False
                if not installed_allowed:
                    return (
                        f"ОТКАЗ: Пак «{s_short}» не установлен на аккаунте Славика — "
                        "подгружать произвольные внешние стикерпаки может только Embro."
                    )
                try:
                    from .tool_domains.batch_helpers import enrich_sticker_mood_tags

                    res_set = await c.client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=s_short), hash=0))
                    p_title = getattr(res_set.set, "title", "") or s_short
                    alt_m: dict[int, str] = {}
                    for pk_o in (res_set.packs or []):
                        for did_o in (pk_o.documents or []):
                            alt_m.setdefault(int(did_o), str(pk_o.emoticon or ""))
                    for doc_o in (res_set.documents or [])[:120]:
                        alt_o = alt_m.get(int(doc_o.id), "")
                        for attr_o in (doc_o.attributes or []):
                            if isinstance(attr_o, DocumentAttributeSticker) and attr_o.alt:
                                alt_o = attr_o.alt
                        await c.db.upsert_sticker(
                            doc_id=int(doc_o.id),
                            access_hash=int(doc_o.access_hash),
                            file_reference_b64=base64.b64encode(doc_o.file_reference or b"").decode("ascii"),
                            pack_short=s_short,
                            pack_title=p_title,
                            alt_emoji=alt_o,
                            description=f"{p_title} ({alt_o})",
                            mood_tags=enrich_sticker_mood_tags(alt_o, p_title),
                            mime_type=doc_o.mime_type or "image/webp",
                            approved=1,
                            added_by=int(c.settings.owner_id or 0),
                            preserve_rejected=True,
                            chat_scope=0,
                        )
                    cands2, _ = await search_stickers_hybrid(
                        c.db, c.vec_mem, query=query, emoji=emoji, pack=s_short, chat_id=int(c.chat_id), limit=4,
                    )
                    if cands2:
                        match = cands2[0]
                except Exception as pk_e:
                    log.debug("Live pack fetch in send_sticker skipped (%s): %s", pack, pk_e)

        # Live Telegram sticker search when explicitly requested OR when no strong local hit was found
        if (live_search or (not match and not pack.strip()) or (match and not pack.strip() and top_score < 0.45 and (query.strip() or emoji.strip()))) and (query.strip() or emoji.strip()) and c.client is not None and c.llm is not None:
            from .llm import resolve_vision_model
            vis_mdl = await resolve_vision_model(c.db, c.chat, c.settings)
            try:
                live_st = await search_live_telegram_sticker(
                    c.client,
                    c.llm,
                    query=query,
                    emoji=emoji,
                    allow_nsfw=bool(c.chat.get("allow_nsfw", 0)),
                    vision_model=vis_mdl,
                )
            except Exception as _lse:
                log.warning("search_live_telegram_sticker failed: %s", _lse)
                live_st = {"ok": False, "error": str(_lse)}
            if live_st.get("ok") and live_st.get("document") is not None:
                ldoc = live_st["document"]
                self._consume_media_send()
                sent_sid_l = await c.sender.send_file_safe(
                    c.client, c.chat_id, ldoc, reply_to=c.delivery_reply, action="typing", thread_id=c.delivery_topic
                )
                if not sent_sid_l:
                    raise RuntimeError("У стикера нет подтверждения отправки")
                ldid = int(getattr(ldoc, "id", 0) or 0)
                ldesc = str(live_st.get("desc") or query or emoji)[:180]
                ltags = str(live_st.get("tags") or "")[:160]
                locr = str(live_st.get("ocr_text") or "")[:140]
                lalt = str(live_st.get("alt_emoji") or emoji or "")[:8]
                lpack = str(live_st.get("pack_short") or "tg_live")[:64]
                if ldid and c.db is not None:
                    try:
                        await c.db.upsert_sticker(
                            doc_id=ldid,
                            access_hash=int(getattr(ldoc, "access_hash", 0) or 0),
                            file_reference_b64=base64.b64encode(getattr(ldoc, "file_reference", b"") or b"").decode("ascii"),
                            pack_short=lpack,
                            pack_title=lpack,
                            alt_emoji=lalt,
                            description=ldesc,
                            mood_tags=ltags,
                            mime_type=str(getattr(ldoc, "mime_type", None) or "image/webp"),
                            approved=1,
                            added_by=int(c.sender_id or 0),
                            preserve_rejected=True,
                            ocr_text=locr,
                            chat_scope=int(c.chat_id),
                            vision_done=1,
                        )
                        await c.db.bump_sticker_use(ldid)
                        if c.vec_mem is not None:
                            await c.vec_mem.index_items([{
                                "chat_id": int(c.chat_id),
                                "thread_id": 0,
                                "kind": "sticker",
                                "ref_id": ldid,
                                "ts": time.time(),
                                "author": f"стикер {lalt} [{lpack}]"[:64],
                                "text": f"{lalt} | {ldesc} | {locr} | {ltags}",
                            }])
                    except Exception:
                        pass
                if ldid:
                    record_sent_doc(int(c.chat_id), ldid, msg_id=int(sent_sid_l or 0), kind="sticker")
                    if sent_sid_l:
                        try:
                            from .memory_engine.visual_memory import record_sent_media
                            await record_sent_media(
                                getattr(c, "memory_engine", None) or getattr(c, "db", None),
                                chat_id=int(c.chat_id),
                                msg_id=int(sent_sid_l),
                                media_source="sticker",
                                media_key=f"doc:{ldid}",
                            )
                        except Exception:
                            pass
                if sent_sid_l:
                    await self._record_bot_media(sent_sid_l, "sticker", f"Стикер {lalt} (Telegram live): {ldesc[:120]}")
                c.sent_media_in_turn = True
                cap_note_l = ""
                if caption.strip():
                    cap_txt_l = caption.strip()[:900]
                    cap_ids_l = await c.sender.send_burst(
                        c.client, c.chat_id, cap_txt_l, reply_to=c.delivery_reply, burst_enabled=False, max_burst=1,
                        thread_id=c.delivery_topic, allow_tg_links=bool(c.chat.get("allow_tg_links", 1)),
                    )
                    cap_mid_l = int(cap_ids_l[0]) if cap_ids_l else 0
                    if cap_mid_l:
                        await c.db.save_message(
                            chat_id=c.chat_id, msg_id=int(cap_mid_l), sender_id=int(getattr(c, "bot_id", 0) or 0),
                            sender_name=str(getattr(c.settings, "bot_name", "Славик") or "Славик"),
                            sender_username="", reply_to_msg_id=c.delivery_reply, text=cap_txt_l, is_bot=True, thread_id=c.delivery_topic,
                        )
                        c.sent_msg_ids_in_turn.append(int(cap_mid_l))
                    c.sent_texts_in_turn.append(cap_txt_l)
                    cap_note_l = f" Подпись отправлена следом (#{cap_mid_l or 0})."
                return f"Стикер найден в Telegram и отправлен (msg_id=#{sent_sid_l or 0} | doc_id={ldid} | {lalt} | описание: «{ldesc[:90]}»).{cap_note_l}"

        # Always fall back to local 800+ installed/chat stickers when live_search returned nothing (fixes #3352!)
        if not match and (query.strip() or emoji.strip() or pack.strip()) and hasattr(c.db, "search_stickers"):
            for _q_fb, _em_fb in (
                (query, emoji),
                (query, ""),
                ("", emoji),
            ):
                if not (_q_fb.strip() or _em_fb.strip() or pack.strip()):
                    continue
                cands_fb, _fb_sc = await search_stickers_hybrid(
                    c.db, c.vec_mem, query=_q_fb, emoji=_em_fb, pack=pack, chat_id=int(c.chat_id), limit=6,
                    favorite_doc_ids=fav_st_ids,
                )
                if cands_fb:
                    match = cands_fb[0]
                    break

        if not match:
            if int(doc_id or 0) > 0:
                return f"Стикер doc_id={doc_id} не найден — передай doc_id из подборки ИЛИ вызови send_sticker(query='...', emoji='...')."
            return f"Подходящий стикер по запросу query='{query}' emoji='{emoji}' pack='{pack}' не найден."
        eff_doc_id = int(match["doc_id"])
        self._consume_media_send()
        try:
            fref = base64.b64decode(match["file_reference_b64"]) if match["file_reference_b64"] else b""
        except Exception:
            fref = b""
        inp = InputDocument(id=eff_doc_id, access_hash=int(match["access_hash"]), file_reference=fref)
        sent_sid: Optional[int] = None
        try:
            sent_sid = await c.sender.send_file_safe(c.client, c.chat_id, inp, reply_to=c.delivery_reply, action="typing", thread_id=c.delivery_topic)
        except FileReferenceExpiredError:
            log.info("Sticker %s file_reference expired -> refreshing from pack '%s'", eff_doc_id, match.get("pack_short"))
            try:
                fresh = await self._refresh_sticker_ref(match)
            except Exception as e:
                log.warning("Sticker ref refresh failed for %s: %s", eff_doc_id, e)
                fresh = None
            if fresh is None:
                return "Стикер протух и обновить его из пака не вышло — выбери другой."
            sent_sid = await c.sender.send_file_safe(c.client, c.chat_id, fresh, reply_to=c.delivery_reply, action="typing", thread_id=c.delivery_topic)
        if not sent_sid:
            raise RuntimeError("У стикера нет подтверждения отправки")
        await c.db.bump_sticker_use(eff_doc_id)
        record_sent_doc(int(c.chat_id), eff_doc_id, msg_id=int(sent_sid or 0), kind="sticker")
        if sent_sid:
            try:
                from .memory_engine.visual_memory import record_sent_media
                await record_sent_media(
                    getattr(c, "memory_engine", None) or getattr(c, "db", None),
                    chat_id=int(c.chat_id),
                    msg_id=int(sent_sid),
                    media_source="sticker",
                    media_key=f"doc:{eff_doc_id}",
                )
            except Exception:
                pass
        if sent_sid:
            await self._record_bot_media(
                sent_sid,
                "sticker",
                f"Стикер {match.get('alt_emoji','')} из пака «{match.get('pack_title') or match.get('pack_short') or ''}»: {str(match.get('description') or '')[:120]}",
            )
        c.sent_media_in_turn = True
        cap_note = ""
        if caption.strip():
            # Telegram stickers do not support native captions — send the caption as a follow-up text message (#3345 fix!)
            cap_txt = caption.strip()[:900]
            cap_ids = await c.sender.send_burst(
                c.client, c.chat_id, cap_txt, reply_to=c.delivery_reply, burst_enabled=False, max_burst=1,
                thread_id=c.delivery_topic, allow_tg_links=bool(c.chat.get("allow_tg_links", 1)),
            )
            cap_mid = int(cap_ids[0]) if cap_ids else 0
            if cap_mid:
                await c.db.save_message(
                    chat_id=c.chat_id, msg_id=int(cap_mid), sender_id=int(getattr(c, "bot_id", 0) or 0),
                    sender_name=str(getattr(c.settings, "bot_name", "Славик") or "Славик"),
                    sender_username="", reply_to_msg_id=c.delivery_reply, text=cap_txt, is_bot=True, thread_id=c.delivery_topic,
                )
                c.sent_msg_ids_in_turn.append(int(cap_mid))
            c.sent_texts_in_turn.append(cap_txt)
            cap_note = f" Подпись отправлена следом (#{cap_mid or 0})."
        st_desc = str(match.get("description") or match.get("mood_tags") or "")[:90]
        return (
            f"Стикер отправлен (msg_id=#{sent_sid or 0} | doc_id={eff_doc_id} | {match['alt_emoji']} | "
            f"пак=«{match.get('pack_title') or match.get('pack_short')}» | описание: «{st_desc}»).{cap_note}"
        )

    # ---------- Main Direct Tool Dispatcher ----------

    @staticmethod
    def is_read_only_call(name: str, args: Optional[dict[str, Any]] = None) -> bool:
        """True iff the tool call is strictly side-effect-free (safe for caching & asyncio.gather parallel runs)."""
        a = args if isinstance(args, dict) else {}
        act = str(a.get("action") or "").strip().lower()
        if name == "work_plan":
            return act == "read"
        if name == "send_sticker" and a.get("preview") is True:
            return True
        if name == "toster_archive" and act == "mashup":
            return False      # renders and sends a video: never cached, never run as a parallel read
        if name == "manage_operational_skill":
            return act == "list"
        if name == "generate_music":
            return act in ("list_tracks", "get_track")
        if name in (
            "get_tool_result", "check_my_quota", "count_mentions", "chat_topics", "chat_info", "find_chat_references", "chat_read_history", "chat_search", "chat_read_context",
            "chat_analytics", "recall", "memory_open",
            "chat_inspect_image", "inspect_video", "chat_ant_search", "get_chat_digest", "hybrid_search", "get_daily_pulse",
            "web_search", "web_image_search", "pinterest_search", "pinterest_board", "pinterest",
            "web_inspect_image", "web_digest_link", "fetch_url", "web_extract", "web_crawl", "web_map", "web_research",
            "list_saved_media", "list_reminders", "game_status", "game_leaderboard", "get_sticker_pack",
            "search_lore", "fish_voice_search",
            "read_skill", "inspect_attachment", "chat_sql", "live_quote", "style_consult", "toster_archive", "shared_group_messages",
        ):
            return True
        if name == "dossier":
            return act in ("read", "list")
        if name == "telegram_poll":
            return act == "list"
        if name == "browser_agent":
            return act == "status"
        if name in ("background_task", "project_control"):
            return act in ("list", "status")
        if name == "voice_settings":
            return act == "search"
        if name == "media_vault":
            return act in ("list", "looks")
        if name == "sticker_pack":
            return act == "info"
        if name == "reminders":
            return act in ("list", "list_events")
        if name == "chat_game":
            return act in ("status", "leaderboard")
        if name == "click_bot_button":
            return not str(a.get("button_text") or "").strip() and int(a.get("row", -1)) < 0 and int(a.get("col", -1)) < 0
        if name == "manage_self_settings":
            return act in ("get_settings", "ignore_list")
        if name == "shift_state":
            return act == "inspect"
        return False

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        """Run one tool call. Identical repeated calls within a turn are answered from cache (anti-loop),
        outputs are size-capped and third-party content is wrapped as untrusted data.
        Failed/refused outputs are NEVER cached; mutating calls invalidate cached read results."""
        args = args if isinstance(args, dict) else {}
        display_out, _, _ = await self.execute_detailed(name, args)
        return display_out

    async def execute_outcome(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        """Execute tool with ContextVar-isolated scratch state (zero parallel race under asyncio.gather)."""
        t0 = time.monotonic()
        args = args if isinstance(args, dict) else {}
        refusal = self.ctx.before_hooks.check(name, args, self.ctx.ledger)
        if getattr(self.ctx, "destination_error", False) and name != "delivery_target" and not self.is_read_only_call(name, args):
            refusal = "Адрес не подтверждён. Исправь delivery_target или сбрось адрес через reset."
        update = ""
        if not refusal and getattr(self.ctx, "updates", None) and not self.is_read_only_call(name, args):
            update = await self.ctx.updates.poll(self.ctx)
            if update:
                refusal = "Действие пока не выполнено. Уточнение автора во время работы — " + update
        if refusal:
            out_r = ToolOutcome(
                tool=name,
                call_id=call_id,
                ok=False,
                display_out=refusal,
                side_effects={"status": "interrupted" if update else "unavailable"},
                raw_out=refusal,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )
            self.ctx.ledger.record_outcome(out_r)
            return out_r

        try:
            key = f"{name}:{json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)}"
        except Exception:
            key = f"{name}:{args!r}"
        side_effect_free = self.is_read_only_call(name, args)
        _act_l = str(args.get("action") or "").strip().lower()
        is_repeatable_interactive = (name in ("browser_agent", "background_task", "project_control") and _act_l in ("status", "list")) or (name == "toster_archive" and _act_l == "scan") or name in ("browser", "click_bot_button", "analysis_job", "delivery_target") or (name == "chat_game" and _act_l == "dice")
        if name == "click_bot_button" and not side_effect_free:
            if int(getattr(self.ctx, "bot_button_clicks_in_turn", 0) or 0) >= 8:
                lim_m = "Лимит нажатий кнопок за один ход исчерпан (8/8)."
                out_l = ToolOutcome(tool=name, call_id=call_id, ok=False, display_out=lim_m, raw_out=lim_m, elapsed_ms=0)
                self.ctx.ledger.record_outcome(out_l)
                return out_l
            self.ctx.bot_button_clicks_in_turn = int(getattr(self.ctx, "bot_button_clicks_in_turn", 0) or 0) + 1
        elif name == "chat_game" and _act_l == "dice":
            if int(getattr(self.ctx, "dice_rolls_in_turn", 0) or 0) >= 6:
                lim_m = "Лимит бросков за один ход исчерпан (6/6)."
                out_l = ToolOutcome(tool=name, call_id=call_id, ok=False, display_out=lim_m, raw_out=lim_m, elapsed_ms=0)
                self.ctx.ledger.record_outcome(out_l)
                return out_l
            self.ctx.dice_rolls_in_turn = int(getattr(self.ctx, "dice_rolls_in_turn", 0) or 0) + 1
        if getattr(self.ctx, "target", None) and not side_effect_free:
            key += f"@{self.ctx.target}"
        if side_effect_free and self.ctx.native_vision_active:
            key += "@native_vision"
        # A previous turn-tool result cannot attest that Telegram still exposes a pinned photo.
        live_avatar = ((name == "chat_info" and _act_l == "avatars") or
                       (name == "chat_inspect_image" and str(args.get("file_path", "")).startswith(("avatar:", "A-"))))
        dynamic_state = name in ("check_my_quota", "work_plan", "project_control", "background_task") or (name == "chat_info" and _act_l == "self")
        cached = None if is_repeatable_interactive or live_avatar or dynamic_state else self.ctx.tool_cache.get(key)
        cached_frames = ()
        if cached is not None and side_effect_free and self.ctx.native_vision_active:
            try:
                cached_frames = tuple(
                    self.ctx.observation_store.reopen(ref, call_id=call_id, round_index=self.ctx.round_index)
                    for ref in self.ctx.observation_cache.get(key, ())
                )
            except ValueError:
                cached = None  # the RAM archive has been reclaimed, re-read this source

        if cached is not None:
            if side_effect_free:
                raw_c = self.ctx.tool_cache.get(f"__raw__:{key}", cached)
                out_c = ToolOutcome(
                    tool=name, call_id=call_id, ok=True, display_out=cached, raw_out=raw_c,
                    read_only=True, observations=cached_frames, side_effects={"status": "replayed"},
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                )
                self.ctx.ledger.record_outcome(out_c)
                return out_c
            dup_msg = "Этот же вызов с теми же аргументами уже выполнен в этом ходе — результат выше, не повторяй его."
            out_d = ToolOutcome(
                tool=name, call_id=call_id, ok=True, display_out=dup_msg, raw_out=dup_msg, side_effects={"status": "replayed"},
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )
            self.ctx.ledger.record_outcome(out_d)
            return out_d

        sent_before = set(self.ctx.sent_msg_ids_in_turn) if not side_effect_free else set()
        scratch, scratch_tok = begin_call_scratch(call_id, self.ctx.round_index)
        try:
            out = await self._execute_inner(name, args)
            raw_out = (scratch.raw_out or out)[:250000]
            inner_ok = bool(scratch.ok)
            observations = drain_visual_observations()
            effects = dict(scratch.side_effects)
            routes = [p for p in getattr(self.ctx, "skill_routes", ()) if p.capability == name and p.skill_id]
            if routes:
                effects["skill_shown"] = sorted(set(effects.get("skill_shown", ())) |
                                                {p.skill_id for p in routes})
            if not side_effect_free:
                sent = sorted(set(self.ctx.sent_msg_ids_in_turn) - sent_before)
                if sent:
                    effects["receipt_ids"] = sent
                    if name == "chat_update":
                        effects["progress"] = True
        finally:
            end_call_scratch(scratch_tok)

        from .tool_domains._shared import MAX_ARCHIVE_OUTPUT_CHARS
        out_cap = MAX_ARCHIVE_OUTPUT_CHARS if name in ("toster_archive", "get_chat_digest") else MAX_TOOL_OUTPUT_CHARS
        if len(out) > out_cap:
            out = out[:out_cap] + "\n…[вывод обрезан]"
        is_failed = (
            (not inner_ok)
            or out.startswith("Ошибка")
            or out.startswith("ОТКАЗ")
            or out.startswith("СТОП —")
            or out.startswith("STDERR:")
            or out.startswith("Песочница Python отключена")
            or (name == "python_repl" and "Traceback (most recent call last):" in out[:1200])
            or out.startswith("Удалять можно только")
            or out.startswith("Не нашёл своих сообщений")
            or out.startswith(("Не удалось загрузить сообщение", "Кнопка ", "У сообщения #", "В последних сообщениях чата не найдено"))
            or (name != "live_quote" and _failed_envelope(raw_out))
        )
        # Keep legacy ctx fields updated for sequential callers while parallel callers read ToolOutcome
        self.ctx.last_tool_ok = not is_failed
        self.ctx.last_raw_tool_out = raw_out
        if not side_effect_free:
            for k_old in list(self.ctx.tool_cache.keys()):
                if k_old.startswith("__ro__:"):
                    raw_k = k_old[len("__ro__:"):]
                    self.ctx.tool_cache.pop(k_old, None)
                    self.ctx.tool_cache.pop(raw_k, None)
                    self.ctx.observation_cache.pop(raw_k, None)
                    self.ctx.tool_cache.pop(f"__raw__:{raw_k}", None)
                elif name in ("dossier", "manage_operational_skill", "memory_change", "remember_user", "remember_lore", "forget_me", "shift_state") and k_old.startswith(f"{name}:") and k_old != key:
                    # State-dependent mutations (e.g. dossier update -> remove_field -> same update) must invalidate prior cached mutations!
                    self.ctx.tool_cache.pop(k_old, None)
                    self.ctx.tool_cache.pop(f"__raw__:{k_old}", None)
        if not is_failed and not live_avatar and name != "work_plan":
            self.ctx.tool_cache[key] = out
            if len(raw_out) > len(out):
                self.ctx.tool_cache[f"__raw__:{key}"] = raw_out
            if side_effect_free:
                self.ctx.tool_cache[f"__ro__:{key}"] = "1"
                self.ctx.observation_cache[key] = tuple(o.observation_id for o in observations)
        elif (is_failed and name not in ("browser", "manage_operational_skill") and not side_effect_free and not out.startswith("СТОП —")
              and effects.get("status") not in ("partial", "uncertain") and not effects.get("receipt_ids")):
            out += "\n[статус действия: не выполнено]"
        outcome = ToolOutcome(
            tool=name,
            call_id=call_id,
            ok=(not is_failed),
            display_out=out,
            raw_out=raw_out,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            read_only=side_effect_free,
            side_effects=effects,
            observations=observations,
        )
        self.ctx.ledger.record_outcome(outcome)
        return outcome

    async def execute_detailed(self, name: str, args: dict[str, Any]) -> tuple[str, str, bool]:
        """Execute tool and return (display_out, uncut_raw_out, ok) without parallel state races."""
        o = await self.execute_outcome(name, args)
        return o.display_out, o.raw_out, o.ok

