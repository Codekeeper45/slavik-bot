from __future__ import annotations

import ipaddress
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import Settings
from .db import Database
from .llm import LLMClient
from .netguard import SSRFError, safe_get
from .panel import slava_state
from .quotas import DEFAULT_TIER_SPECS, TIER_SPECS, today_str
from .style_coach import (
    DEFAULT_CONTEXT_AI_CONDITION,
    DEFAULT_STYLE_COACH_INTENSITY,
    DEFAULT_STYLE_COACH_MODE,
    DEFAULT_STYLE_COACH_MODEL,
    DEFAULT_STYLE_COACH_PROMPT,
    DEFAULT_CREATIVE_ADVISOR_MODEL,
    DEFAULT_STYLE_CONSULT_MODEL,
    VALID_STYLE_COACH_INTENSITIES,
    VALID_STYLE_COACH_MODES,
)
from .tool_domains import browser as browser_mod
from .tool_domains.browser_agent import DEFAULT_BROWSER_AGENT_MODEL
from .video_director import DEFAULT_VIDEO_DIRECTOR_EFFORT
from .telemetry import get_telemetry
from .tg_client import SlavikUserbot

# Settings the panel stores but never sends back.
SECRET_SETTINGS = frozenset({"cliproxy_management_password", "custom_llm_api_key"})

UI_PATH = Path(__file__).resolve().parent / "web_ui.html"


class LoginReq(BaseModel):
    token: str


class ChatUpdateReq(BaseModel):
    enabled: Optional[int] = None
    daily_msg_limit: Optional[int] = None
    daily_art_limit: Optional[int] = None
    user_daily_msg_limit: Optional[int] = None
    user_daily_art_limit: Optional[int] = None
    art_cooldown_sec: Optional[int] = None
    limit_stub_text: Optional[str] = None
    dynamic_limits_enabled: Optional[int] = None
    dynamic_active_users_threshold: Optional[int] = None
    dynamic_chat_budget_pct: Optional[int] = None
    model_override: Optional[str] = None
    aux_model_override: Optional[str] = None
    vision_model_override: Optional[str] = None
    audio_model_override: Optional[str] = None
    supervisor_model_override: Optional[str] = None
    image_model_override: Optional[str] = None
    style_coach_model_override: Optional[str] = None
    style_coach_intensity_override: Optional[str] = None
    voice_override: Optional[str] = None
    persona_id: Optional[str] = None
    persona_facets: Optional[str] = None
    allow_art: Optional[int] = None
    allow_voice: Optional[int] = None
    allow_music: Optional[int] = None
    daily_music_limit: Optional[int] = None
    user_daily_music_limit: Optional[int] = None
    music_model_override: Optional[str] = None
    allow_stickers: Optional[int] = None
    allow_user_save_stickers: Optional[int] = None
    allow_reactions: Optional[int] = None
    allow_spontaneous: Optional[int] = None
    allow_nsfw: Optional[Literal[0, 1]] = None
    native_vision: Optional[int] = None
    dm_opt_out: Optional[int] = None
    allow_tg_links: Optional[int] = None
    allow_sandbox: Optional[int] = None
    sandbox_owner_only: Optional[int] = None
    human_typos: Optional[int] = None
    allow_deletion_react: Optional[int] = None
    allow_proactive: Optional[int] = None
    dream_enabled: Optional[int] = None
    afterthought_enabled: Optional[int] = None
    spontaneous_chance: Optional[float] = None
    cross_chat_visible: Optional[int] = None
    active_hours: Optional[str] = None
    custom_note: Optional[str] = None
    max_burst_override: Optional[int] = None
    allow_progress_updates: Optional[int] = None
    silent_on_limit: Optional[int] = None
    strict_hard_limits: Optional[int] = None
    limit_owner: Optional[int] = None
    reply_mode: Optional[str] = None
    allow_mentions: Optional[int] = None
    allow_context_ai: Optional[int] = None
    context_reply_threshold: Optional[float] = None
    context_reply_cooldown_sec: Optional[int] = None
    context_ai_condition: Optional[str] = None


class TierSpecsReq(BaseModel):
    tiers: dict[str, dict[str, Any]]


class ActivityActionReq(BaseModel):
    user_id: int
    action: str  # add | set | reset
    value: int = 0


class PersonaUpsertReq(BaseModel):
    id: str
    name: str
    description: str = ""
    system_prompt: str
    burst_enabled: int = 1
    max_burst: int = 3
    temperature: float = 0.85
    is_default: int = 0
    voice_id: str = ""
    tts_provider: str = ""


class SkillApproveReq(BaseModel):
    markdown: Optional[str] = None


class SettingsUpdateReq(BaseModel):
    values: dict[str, str]


class SubUpdateReq(BaseModel):
    chat_id: int
    user_id: int
    tier: str = "free"
    days: int = 0
    bonus_msg: int = 0
    bonus_art: int = 0
    bonus_music: int = 0


class IgnoreAddReq(BaseModel):
    user_id: int = 0
    username: str = ""
    reason: str = ""


class LoreUpsertReq(BaseModel):
    slug: str
    title: str
    aliases: str = ""
    content: str
    image_url: str = ""
    scope: Optional[str] = None


class ArcPatchReq(BaseModel):
    level: Literal["day", "week"]
    key: str
    summary: Optional[str] = None
    key_details: Optional[list[str]] = None


class ProposalPatchReq(BaseModel):
    title: Optional[str] = None
    aliases: Optional[str] = None
    content: Optional[str] = None


class MediaVaultUpdateReq(BaseModel):
    title: str = ""
    tags: str = ""
    note: str = ""


class StickerUpdateReq(BaseModel):
    description: str
    mood_tags: str
    approved: int


class SandboxReq(BaseModel):
    message: str
    as_owner: bool = True
    persona_id: str = "slavik"
    model: str = ""
    history: list[dict[str, str]] = []


class AuthPhoneReq(BaseModel):
    phone: str = ""


class AuthCodeReq(BaseModel):
    code: str
    password: str = ""


class AuthPassReq(BaseModel):
    password: str


def create_app(settings: Settings, db: Database, llm: LLMClient, bot: SlavikUserbot) -> FastAPI:
    app = FastAPI(title="Slavik Control Panel", docs_url=None, redoc_url=None)
    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    fandom_dir = settings.db_path.parent / "fandom"
    fandom_dir.mkdir(parents=True, exist_ok=True)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if request.url.path == "/" or request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path.startswith("/static/panel/"):
            resp.headers.setdefault("Cache-Control", "no-cache")
        return resp

    # Revocable server-side sessions (cookie never stores the raw master WEB_PANEL_TOKEN!) + thread-safe login rate limit
    _active_sessions: dict[str, float] = {}
    _login_failures: dict[str, list[float]] = {}
    _tailscale_whois_cache: dict[str, tuple[str, float]] = {}
    _auth_lock = threading.Lock()
    SESSION_TTL_SEC = 86400 * 30
    _TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")

    def _tailscale_login_for_ip(ip: str) -> str:
        """Query local `tailscale whois --json <ip>` (cached 5 min) to verify the peer's Tailnet login."""
        now = time.time()
        with _auth_lock:
            cached = _tailscale_whois_cache.get(ip)
            if cached and cached[1] > now:
                return cached[0]
        ts_bin = shutil.which("tailscale")
        if not ts_bin:
            return ""
        login = ""
        try:
            proc = subprocess.run(
                [ts_bin, "whois", "--json", ip],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                login = str((data.get("UserProfile") or {}).get("LoginName") or "").strip().lower()
        except Exception:
            login = ""
        with _auth_lock:
            _tailscale_whois_cache[ip] = (login, now + (300.0 if login else 15.0))
        return login

    def _is_trusted_tailscale_peer(ip: str) -> bool:
        """True only when `WEB_TRUST_TAILSCALE=1`, direct TCP peer IP is inside Tailscale CGNAT 100.64.0.0/10,
        and (if `WEB_TAILSCALE_ALLOWED_USER` is set) `tailscale whois` confirms the exact Tailnet account."""
        if not getattr(settings, "web_trust_tailscale", False):
            return False
        try:
            addr = ipaddress.ip_address((ip or "").strip())
        except ValueError:
            return False
        if addr.version != 4 or addr not in _TAILSCALE_NET:
            return False
        allowed_user = str(getattr(settings, "web_tailscale_allowed_user", "") or "").strip().lower()
        if not allowed_user:
            return True
        peer_login = _tailscale_login_for_ip(str(addr))
        return bool(peer_login and _const_eq(peer_login, allowed_user))

    def _const_eq(a: str, b: str) -> bool:
        return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))

    def _client_ip(request: Request) -> str:
        return (request.client.host if request.client else "unknown") or "unknown"

    def _check_auth_rate(ip: str) -> None:
        now = time.time()
        with _auth_lock:
            fails = [t for t in _login_failures.get(ip, []) if now - t < 300.0]
            if fails:
                _login_failures[ip] = fails
            else:
                _login_failures.pop(ip, None)
            if len(fails) >= 10:
                raise HTTPException(status_code=429, detail="Слишком много неудачных попыток входа — подожди 5 минут")

    def _record_auth_fail(ip: str) -> None:
        now = time.time()
        with _auth_lock:
            fails = [t for t in _login_failures.get(ip, []) if now - t < 300.0]
            fails.append(now)
            _login_failures[ip] = fails

    def _clear_auth_fail(ip: str) -> None:
        with _auth_lock:
            _login_failures.pop(ip, None)

    def _is_valid_session(tok: str) -> bool:
        if not tok:
            return False
        with _auth_lock:
            exp = _active_sessions.get(tok)
            if not exp:
                return False
            if exp < time.time():
                _active_sessions.pop(tok, None)
                return False
            return True

    from .panel import register_panel_v2
    from .panel.deps import PanelContext, verify_same_origin

    def require_auth(request: Request) -> None:
        expected = settings.web_panel_token
        trust_ts = bool(getattr(settings, "web_trust_tailscale", False))
        if not expected and not trust_ts:
            # Fail closed: an empty WEB_PANEL_TOKEN used to leave the whole admin API open
            raise HTTPException(status_code=401, detail="WEB_PANEL_TOKEN не настроен — панель заблокирована")
        auth_h = request.headers.get("authorization", "")
        bearer = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else ""
        cookie = request.cookies.get("slavik_token", "")
        if bearer:
            if not expected:
                raise HTTPException(status_code=401, detail="Unauthorized")
            ip = _client_ip(request)
            _check_auth_rate(ip)
            if _const_eq(bearer, expected):
                _clear_auth_fail(ip)
                return
            _record_auth_fail(ip)
            raise HTTPException(status_code=401, detail="Unauthorized")
        if cookie and _is_valid_session(cookie):
            verify_same_origin(request)
            return
        if trust_ts and _is_trusted_tailscale_peer(_client_ip(request)):
            verify_same_origin(request)
            return
        raise HTTPException(status_code=401, detail="Unauthorized")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return HTMLResponse(UI_PATH.read_text(encoding="utf-8"))

    @app.get("/panel")
    async def panel_v2():
        # Unified single Admin Panel lives on `/` — redirect old `/panel` bookmarks cleanly!
        return RedirectResponse(url="/#mem_workbench", status_code=302)

    # Mount modular /api/v2 routers (Single Authority via MemoryEngine & PanelContext)
    pctx = PanelContext(
        settings=settings,
        db=db,
        llm=llm,
        bot=bot,
        memory_engine=getattr(bot, "memory_engine", None),
        ref_engine=getattr(bot, "ref_engine", None),
    )
    register_panel_v2(app, pctx, require_auth)

    @app.post("/api/login")
    async def login(req: LoginReq, request: Request, response: Response):
        verify_same_origin(request)
        ip = _client_ip(request)
        now = time.time()
        _check_auth_rate(ip)
        if not settings.web_panel_token or not _const_eq(req.token.strip(), settings.web_panel_token):
            _record_auth_fail(ip)
            raise HTTPException(status_code=401, detail="Неверный токен панели")
        _clear_auth_fail(ip)
        # Prune expired sessions and issue a fresh random revocable session token
        with _auth_lock:
            for k in [sk for sk, exp in _active_sessions.items() if exp < now]:
                _active_sessions.pop(k, None)
            sid = secrets.token_urlsafe(32)
            _active_sessions[sid] = now + SESSION_TTL_SEC
        is_https = (request.url.scheme == "https") or (request.headers.get("x-forwarded-proto", "").lower() == "https")
        response.set_cookie(
            "slavik_token",
            sid,
            httponly=True,
            secure=is_https,
            samesite="strict",
            max_age=SESSION_TTL_SEC,
        )
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        verify_same_origin(request)
        cookie = request.cookies.get("slavik_token", "")
        if cookie:
            with _auth_lock:
                _active_sessions.pop(cookie, None)
        response.delete_cookie("slavik_token")
        return {"ok": True}

    async def public_settings() -> dict[str, str]:
        # Per-chat memory blobs share the table; they are not settings and this answer is polled.
        return {
            k: v for k, v in (await db.get_all_settings()).items()
            if k not in SECRET_SETTINGS and not k.startswith(("chat_day_arcs_", "chat_week_arcs_", "card_evolution_"))
        }

    @app.get("/api/status", dependencies=[Depends(require_auth)])
    async def status():
        from .emotion_engine import active_emotions
        st = await db.get_stats_summary()
        me_info = None
        if bot.me:
            me_info = {
                "id": bot.me.id,
                "first_name": bot.me.first_name,
                "username": bot.me.username,
            }
        return {
            "uptime_sec": int(time.time() - bot.started_at),
            "tg_connected": bot.connected,
            "tg_authorized": bot.authorized,
            "me": me_info,
            "owner_id": settings.owner_id,
            "owner_username": settings.owner_username,
            "stats": st,
            "art_jobs": bot.art.list_jobs(limit=20),
            "browser_agent_jobs": (
                bot.browser_agent.list_all_jobs(limit=15)
                if getattr(bot, "browser_agent", None) is not None and hasattr(bot.browser_agent, "list_all_jobs")
                else []
            ),
            "browser_available": browser_mod.available(),
            "sandbox_sessions": bot.sandbox.list_sessions(),
            "active_emotions": await active_emotions(db),
            "daily_life": (
                bot.living.get_cached_daily_life()
                if hasattr(bot.living, "get_cached_daily_life")
                else (getattr(bot.living, "_cached_daily", None) or {})
            ),
            "agenda": await db.list_agenda(limit=15),
            "settings": await public_settings(),
            "default_chat_model": getattr(settings, "default_chat_model", "gpt-6.1-terra"),
            "default_aux_model": getattr(settings, "default_aux_model", "gpt-6.1-terra"),
            "default_video_model": getattr(settings, "default_video_model", "opencode-go/muse-ember-1.1"),
            "default_music_model": getattr(settings, "default_music_model", "openrouter/google/lyria-4"),
            "default_video_director_effort": DEFAULT_VIDEO_DIRECTOR_EFFORT,
            "default_context_ai_condition": DEFAULT_CONTEXT_AI_CONDITION,
            "default_style_coach_prompt": DEFAULT_STYLE_COACH_PROMPT,
            "default_style_coach_model": DEFAULT_STYLE_COACH_MODEL,
            "default_style_consult_model": DEFAULT_STYLE_CONSULT_MODEL,
            "default_creative_consult_model": DEFAULT_CREATIVE_ADVISOR_MODEL,
            "default_style_coach_intensity": DEFAULT_STYLE_COACH_INTENSITY,
            "default_style_coach_mode": DEFAULT_STYLE_COACH_MODE,
            "default_browser_agent_model": DEFAULT_BROWSER_AGENT_MODEL,
            "default_video_director_model": getattr(settings, "default_video_director_model", "gpt-6.2-sol"),
            "custom_llm": {
                "base_url": getattr(llm, "custom_base_url", ""),
                "key_set": bool(getattr(llm, "custom_api_key", "")),
                "models": ", ".join(getattr(llm, "custom_models", []) or []),
            },
            "health": bot.diag.get_health_snapshot() if getattr(bot, "diag", None) else {"status": "ok"},
            "route_health": llm.get_route_health() if hasattr(llm, "get_route_health") else {},
            "vector_stats": await db.get_vector_stats(),
            "tts_status": {
                "fish_available": bool(getattr(getattr(bot, "fish", None), "available", False)),
                "fish_model": settings.fish_audio_model,
                "gemini_available": bool(llm.gemini_tts.available),
                "gemini_keys": len(llm.gemini_tts.keys),
                "gemini_models": list(llm.gemini_tts.models),
            },
            "solution_cards_count": len(await db.list_solution_cards(include_outdated=True, limit=200)) if hasattr(db, "list_solution_cards") else 0,
        }

    @app.get("/api/health", dependencies=[Depends(require_auth)])
    async def health():
        db_p = Path(settings.db_path)
        wal_p = Path(f"{db_p}-wal")
        ta_path = str(getattr(settings, "toster_archive_db", "") or "").strip()
        ta_avail = bool(ta_path and Path(ta_path).is_file())
        return {
            "health": bot.diag.get_health_snapshot() if getattr(bot, "diag", None) else {"status": "ok"},
            "route_health": llm.get_route_health() if hasattr(llm, "get_route_health") else {},
            "vector_stats": await db.get_vector_stats(),
            "sqlite": {
                "db_mb": round(db_p.stat().st_size / (1024 * 1024), 2) if db_p.is_file() else 0.0,
                "wal_mb": round(wal_p.stat().st_size / (1024 * 1024), 2) if wal_p.is_file() else 0.0,
                "write_lock_locked": bool(getattr(db, "_write_lock", None) and db._write_lock.locked()),
                "ro_conn_active": bool(getattr(db, "_ro_conn", None) is not None),
            },
            "toster_archive": {
                "configured": bool(ta_path),
                "available": ta_avail,
                "allowed_chats": str(getattr(settings, "toster_archive_chats", "") or ""),
                "db_extra_chats": str(await db.get_setting("toster_archive_chats", "") or ""),
            },
            "video_vision": {
                "opencode_go_configured": bool(getattr(settings, "opencode_go_api_key", "")),
                "openrouter_configured": bool(getattr(settings, "openrouter_api_key", "")),
                "video_model": await db.get_setting("video_model", getattr(settings, "default_video_model", "opencode-go/muse-ember-1.1")),
                "video_director_model": await db.get_setting("video_director_model", getattr(settings, "default_video_director_model", "gpt-6.2-sol")),
            },
            "music_studio": {
                "available": bool(getattr(settings, "openrouter_api_key", "")),
                "music_model": await db.get_setting("music_model", getattr(settings, "default_music_model", "openrouter/google/lyria-4")),
            },
            "kimo_mcp": {
                "available": bool(__import__("slavik_bot.kimo_mcp", fromlist=["get_kimo_manager"]).get_kimo_manager().available),
            },
            "browser": {
                "available": browser_mod.available(),
                "agent_model": await db.get_setting("browser_agent_model", DEFAULT_BROWSER_AGENT_MODEL),
                "active_jobs": sum(
                    1
                    for j in (
                        bot.browser_agent.list_all_jobs(limit=20)
                        if getattr(bot, "browser_agent", None) is not None and hasattr(bot.browser_agent, "list_all_jobs")
                        else []
                    )
                    if j.get("status") == "running"
                ),
            },
            "tts_status": {
                "fish_available": bool(getattr(getattr(bot, "fish", None), "available", False)),
                "fish_model": settings.fish_audio_model,
                "gemini_available": bool(llm.gemini_tts.available),
                "gemini_keys": len(llm.gemini_tts.keys),
                "gemini_models": list(llm.gemini_tts.models),
            },
            "solution_cards_count": len(await db.list_solution_cards(include_outdated=True, limit=200)) if hasattr(db, "list_solution_cards") else 0,
        }

    @app.get("/api/v2/solution_cards", dependencies=[Depends(require_auth)])
    async def list_solution_cards_api(chat_id: Optional[int] = None, query: str = "", include_outdated: bool = True, limit: int = 50):
        if query.strip():
            items = await db.search_solution_cards(query.strip(), chat_id=chat_id, limit=min(50, max(1, limit)), include_outdated=include_outdated)
        else:
            items = await db.list_solution_cards(chat_id=chat_id, include_outdated=include_outdated, limit=min(200, max(1, limit)))
        return {"ok": True, "count": len(items), "items": items}

    @app.get("/api/traces", dependencies=[Depends(require_auth)])
    async def list_traces(limit: int = 40, chat_id: Optional[int] = None):
        return {"traces": await db.list_turn_traces(limit=max(1, min(100, int(limit))), chat_id=chat_id)}

    @app.get("/api/events", dependencies=[Depends(require_auth)])
    async def list_events(
        limit: int = 100,
        chat_id: Optional[int] = None,
        event_type: Optional[str] = None,
        turn_id: Optional[str] = None,
    ):
        tel = get_telemetry()
        if not tel:
            return {"events": [], "log_path": ""}
        lim = max(1, min(500, int(limit)))
        return {
            "events": tel.recent(limit=lim, chat_id=chat_id, event_type=event_type, turn_id=turn_id),
            "log_path": str(tel.log_path),
        }

    @app.delete("/api/agenda/{item_id}", dependencies=[Depends(require_auth)])
    async def delete_agenda_item(item_id: int):
        ok = await db.cancel_agenda_item(item_id)
        if ok:
            eng = pctx.memory_engine or getattr(bot, "memory_engine", None)
            if eng is not None:
                try:
                    await eng.archive_slot(0, f"agenda_{item_id}")
                except Exception:
                    pass
        return {"ok": ok}

    @app.get("/api/skills/drafts", dependencies=[Depends(require_auth)])
    async def list_skill_drafts():
        return {
            "drafts": await db.list_skill_drafts(limit=50),
            "published": bot.skills_forge.list_published_skills(),
        }

    @app.post("/api/skills/drafts/{draft_id}/approve", dependencies=[Depends(require_auth)])
    async def approve_skill_draft(draft_id: int, req: Optional[SkillApproveReq] = None):
        try:
            return await bot.skills_forge.approve_draft(draft_id, edited_markdown=(req.markdown if req else None))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/skills/drafts/{draft_id}/reject", dependencies=[Depends(require_auth)])
    async def reject_skill_draft(draft_id: int):
        return await bot.skills_forge.reject_draft(draft_id)

    @app.get("/api/audit", dependencies=[Depends(require_auth)])
    async def audit(limit: int = 60):
        return {"items": await db.get_audit_log(limit=min(limit, 200))}

    @app.get("/api/models", dependencies=[Depends(require_auth)])
    async def models():
        from .gemini_tts import GEMINI_VOICES
        return {
            "models": await llm.list_models(),
            "voices": {
                "gemini": [
                    {
                        "id": v["name"],
                        "label": f"{v['name']} — {v['personality']}",
                        "gender": v.get("gender", "male"),
                        "tone": v.get("tone", ""),
                    }
                    for v in GEMINI_VOICES
                ],
                "edge": [
                    {"id": "kk-KZ-DauletNeural", "label": "Daulet (муж. KZ/RU)"},
                    {"id": "en-US-AvaMultilingualNeural", "label": "Ava (жен. Multilingual)"},
                    {"id": "kk-KZ-AigulNeural", "label": "Aigul (жен. KZ/RU)"},
                    {"id": "ru-RU-DmitryNeural", "label": "Dmitry (муж. RU)"},
                    {"id": "ru-RU-SvetlanaNeural", "label": "Svetlana (жен. RU)"},
                ],
                "grok": [
                    {"id": "leo", "label": "leo (муж. уверенный)"},
                    {"id": "ara", "label": "ara (жен. тёплый)"},
                    {"id": "eve", "label": "eve (жен. энергичный)"},
                    {"id": "rex", "label": "rex (муж. чёткий)"},
                    {"id": "sal", "label": "sal (нейтральный)"},
                ],
            },
        }

    @app.get("/api/fish/search", dependencies=[Depends(require_auth)])
    async def fish_search(q: str = "", lang: str = "ru"):
        fish_cat = getattr(bot, "fish", None)
        avail = bool(fish_cat and getattr(fish_cat, "available", False))
        if not avail:
            return {"items": [], "available": False}
        return {"items": await fish_cat.search(query=(q or "")[:120], language=(lang or "ru")[:16], limit=12), "available": True}

    @app.post("/api/emotions/{chat_id}/{user_id}/reset", dependencies=[Depends(require_auth)])
    async def reset_emotion(chat_id: int, user_id: int):
        await db.reset_emotion(chat_id, user_id)
        return {"ok": True}

    @app.post("/api/settings", dependencies=[Depends(require_auth)])
    async def update_settings(req: SettingsUpdateReq):
        allowed = {
            "chat_model", "aux_model", "scan_fallback_models", "vision_model", "video_model", "video_director_model", "video_director_effort",
            "dream_model", "afterthought_model", "domain_study_model", "image_model", "art_repair_model", "art_director_model", "art_qa_model", "art_concepts_model", "music_model",
            "tts_provider", "tts_voice", "reasoning_effort", "trigger_aliases", "art_style_prefix",
            "visual_qa_enabled", "art_lessons_enabled", "art_concepts_enabled", "self_growth_enabled",
            "bg_learning_enabled", "bg_observer_model", "bg_observer_daily_cap",
            "history_keep_days", "toster_archive_chats",
            # Hidden second-layer LLM style-director (GPT ↔ GLM duet) & autonomous browser subagent settings
            "slavik_v35_mode", "style_coach_enabled", "style_coach_mode", "style_coach_model", "style_consult_model", "creative_consult_model",
            "style_post_tool_enabled", "style_coach_intensity", "style_coach_prompt", "browser_agent_model",
            "style_coach_helium_ratio", "style_coach_helium_model",
            # OpenAI-compatible provider: an empty key keeps the stored one, "-" clears it
            "custom_llm_base_url", "custom_llm_api_key", "custom_llm_models",
        }
        bool_keys = {
            "visual_qa_enabled",
            "art_lessons_enabled",
            "art_concepts_enabled",
            "self_growth_enabled",
            "bg_learning_enabled",
            "style_coach_enabled",
            "style_post_tool_enabled",
        }
        to_save: list[tuple[str, str]] = []
        for k, v in req.values.items():
            if k not in allowed:
                continue
            sv = str(v).strip()
            if k == "slavik_v35_mode" and sv not in ("off", "coach", "hybrid"):
                raise HTTPException(status_code=400, detail=f"Некорректный slavik_v35_mode: {sv}")
            if k == "style_coach_helium_ratio" and sv.lower() != "auto":
                try:
                    ratio_ok = 0.0 <= float(sv or "0") <= 1.0
                except ValueError:
                    ratio_ok = False
                if not ratio_ok:
                    raise HTTPException(status_code=400, detail="Доля Helium: auto или число от 0 до 1")
            if k == "tts_provider" and sv and sv.lower() not in ("fish", "gemini", "edge", "grok"):
                raise HTTPException(status_code=400, detail=f"Некорректный tts_provider: {sv}")
            if k == "reasoning_effort" and sv and sv.lower() not in ("auto", "none", "minimal", "low", "medium", "high"):
                raise HTTPException(status_code=400, detail=f"Некорректный reasoning_effort: {sv}")
            if k == "video_director_effort" and sv and sv.lower() not in ("none", "low", "medium", "high"):
                raise HTTPException(status_code=400, detail=f"Некорректный video_director_effort: {sv}")
            if k == "style_coach_intensity" and sv and sv.lower() not in VALID_STYLE_COACH_INTENSITIES:
                raise HTTPException(status_code=400, detail=f"Некорректный style_coach_intensity: {sv}")
            if k == "style_coach_mode" and sv and sv.lower() not in VALID_STYLE_COACH_MODES:
                raise HTTPException(status_code=400, detail=f"Некорректный style_coach_mode: {sv}")
            if k == "custom_llm_base_url":
                v = sv.rstrip("/")
                if v and not v.lower().startswith(("http://", "https://")):
                    raise HTTPException(status_code=400, detail="URL провайдера должен начинаться с http:// или https://")
            if k == "custom_llm_api_key":
                if not sv:
                    continue
                v = "" if sv == "-" else sv[:1024]
            if k == "custom_llm_models":
                v = ", ".join(dict.fromkeys(m.strip() for m in sv.replace("\n", ",").split(",") if m.strip()))[:2000]
            if k == "bg_observer_daily_cap":
                try:
                    if not sv.isascii() or not sv.isdecimal():
                        raise ValueError
                    v = str(int(sv))
                except ValueError:
                    raise HTTPException(400, "Лимит наблюдений должен быть целым неотрицательным числом")
            if k == "history_keep_days":
                try:
                    v = str(max(1, min(60, int(float(sv or "7")))))
                except ValueError:
                    raise HTTPException(status_code=400, detail=f"Некорректный history_keep_days: {sv}")
            if k in bool_keys:
                v = "1" if sv.lower() in ("1", "true", "yes", "on") else "0"
            elif k == "style_coach_prompt":
                sv_clean = sv.strip()
                v = "" if sv_clean == DEFAULT_STYLE_COACH_PROMPT.strip() else sv_clean[:4000]
            to_save.append((k, str(v)))
        # Apply slavik_v35_mode first so pin validation fails before mutating other settings.
        to_save.sort(key=lambda kv: 0 if kv[0] == "slavik_v35_mode" else 1)
        for k, v in to_save:
            try:
                await db.set_setting(k, v)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        if llm is not None and any(k.startswith("custom_llm_") for k in req.values):
            llm.configure_custom_provider(
                await db.get_setting("custom_llm_base_url", ""),
                await db.get_setting("custom_llm_api_key", ""),
                await db.get_setting("custom_llm_models", ""),
            )
            if bot is not None and hasattr(bot, "_spawn_bg"):
                bot._spawn_bg(llm.refresh_custom_model_status())
        return {"ok": True, "settings": await public_settings()}

    # ---- Chats & Today Activity Table ----
    @app.get("/api/chats", dependencies=[Depends(require_auth)])
    async def list_chats(lite: int = 0):
        """`lite=1` skips summaries and per-person usage: enough for selectors and titles."""
        chats = await db.list_chats()
        if lite:
            return {"chats": chats}
        active_by_cid = {}
        try:
            for ag in await db.list_active_games():
                st_g = ag.get("state") if isinstance(ag.get("state"), dict) else {}
                active_by_cid[int(ag["chat_id"])] = {
                    "id": int(ag["id"]),
                    "game_type": str(ag.get("game_type") or ""),
                    "phase": str(st_g.get("phase") or "playing"),
                    "players_count": len(st_g.get("players") or []) if isinstance(st_g.get("players"), list) else 0,
                    "idle_sec": max(0, int(time.time() - float(ag.get("updated_at") or ag.get("created_at") or time.time()))),
                }
        except Exception:
            pass
        for c in chats:
            c["summary"] = await db.get_summary(c["chat_id"])
            c["activity"] = await bot.quotas.get_chat_activity_rows(c["chat_id"])
            c["active_game"] = active_by_cid.get(int(c["chat_id"]))
        return {"chats": chats}

    @app.post("/api/chats/sync", dependencies=[Depends(require_auth)])
    async def sync_chats():
        chats = await bot.sync_dialogs()
        return {"ok": True, "count": len(chats)}

    @app.patch("/api/chats/{chat_id}", dependencies=[Depends(require_auth)])
    async def patch_chat(chat_id: int, req: ChatUpdateReq):
        prev = await db.get_chat(chat_id)
        fields = {k: v for k, v in req.model_dump().items() if v is not None}
        explicit_flags = any(k in fields for k in ("allow_mentions", "allow_spontaneous", "allow_context_ai"))
        if "reply_mode" in fields:
            rm = str(fields["reply_mode"]).strip().lower()
            if rm not in ("", "mentions", "random", "context_ai", "combo"):
                raise HTTPException(status_code=400, detail=f"Некорректный reply_mode: {rm}")
            fields["reply_mode"] = rm
            # Legacy single-mode API caller compatibility (only when explicit combinable flags weren't sent)
            if not explicit_flags and rm in ("mentions", "random", "context_ai"):
                fields["allow_mentions"] = 1
                fields["allow_spontaneous"] = 1 if rm == "random" else 0
                fields["allow_context_ai"] = 1 if rm == "context_ai" else 0
        elif explicit_flags:
            # Clear legacy single-mode lock so independent flags are the single source of truth
            fields["reply_mode"] = ""
        for fk in ("allow_mentions", "allow_spontaneous", "allow_context_ai"):
            if fk in fields:
                fields[fk] = 1 if int(fields[fk]) else 0
        if "spontaneous_chance" in fields:
            fields["spontaneous_chance"] = max(0.0, min(1.0, float(fields["spontaneous_chance"])))
        if "context_reply_threshold" in fields:
            fields["context_reply_threshold"] = max(0.40, min(0.95, float(fields["context_reply_threshold"])))
        if "context_reply_cooldown_sec" in fields:
            fields["context_reply_cooldown_sec"] = max(5, min(3600, int(fields["context_reply_cooldown_sec"])))
        if "context_ai_condition" in fields:
            cc_s = str(fields["context_ai_condition"] or "").strip()[:1200]
            fields["context_ai_condition"] = "" if cc_s == DEFAULT_CONTEXT_AI_CONDITION.strip() else cc_s
        if "max_burst_override" in fields:
            fields["max_burst_override"] = max(0, min(5, int(fields["max_burst_override"])))
        if "active_hours" in fields:
            ah_s = str(fields["active_hours"] or "").strip()
            if ah_s and not re.fullmatch(r"\d{1,2}(?::\d{2})?-\d{1,2}(?::\d{2})?", ah_s):
                raise HTTPException(status_code=400, detail=f"Некорректный формат active_hours (ожидается HH-HH или HH:MM-HH:MM): {ah_s}")
            fields["active_hours"] = ah_s
        try:
            updated = await db.update_chat(chat_id, **fields)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if fields.get("enabled") == 1 and not (prev and prev.get("enabled")):
            if hasattr(bot, "heal_recent_history"):
                bot._spawn_bg(bot.heal_recent_history(chat_id))
            else:
                bot._spawn_bg(bot.backfill_chat_history(chat_id, limit=150))
        return {"ok": True, "chat": updated}

    @app.post("/api/chats/{chat_id}/backfill", dependencies=[Depends(require_auth)])
    async def backfill_chat(chat_id: int, limit: int = 200):
        saved = await bot.backfill_chat_history(chat_id, limit=max(10, min(500, int(limit))))
        return {"ok": True, "chat_id": chat_id, "saved": saved}

    @app.post("/api/chats/{chat_id}/sync_history", dependencies=[Depends(require_auth)])
    async def sync_chat_history(chat_id: int, days: float = 7.0, background: bool = False):
        """Pull missing real Telegram history (head + tail + interior holes) for the last `days` into the local cache."""
        d_clamped = max(1.0, min(60.0, float(days)))
        if background:
            bot._spawn_bg(bot.heal_recent_history(chat_id, days=d_clamped))
            return {"ok": True, "chat_id": chat_id, "status": "queued", "days": d_clamped}
        return await bot.heal_recent_history(chat_id, days=d_clamped, time_budget_sec=45.0)

    @app.post("/api/chats/{chat_id}/reindex", dependencies=[Depends(require_auth)])
    async def reindex_chat(chat_id: int):
        res = await bot.vec_mem.sync_chat_index(chat_id)
        return {"ok": True, "chat_id": chat_id, "indexed": res}

    @app.get("/api/chats/{chat_id}/activity", dependencies=[Depends(require_auth)])
    async def chat_activity(chat_id: int):
        return await bot.quotas.get_chat_activity_rows(chat_id)

    @app.post("/api/chats/{chat_id}/activity", dependencies=[Depends(require_auth)])
    async def chat_activity_action(chat_id: int, req: ActivityActionReq):
        day = today_str()
        if req.action == "reset":
            await db.reset_user_daily_usage(day, chat_id, req.user_id)
        elif req.action == "add":
            await db.adjust_user_bonus(chat_id, req.user_id, delta_msg=req.value)
        elif req.action == "add_music":
            await db.adjust_user_bonus(chat_id, req.user_id, delta_music=req.value)
        elif req.action == "set":
            chat = await db.get_chat(chat_id) or {}
            tier, _, cur_bonus_art, exp = await bot.quotas.get_effective_tier(chat_id, req.user_id)
            act_info = await bot.quotas.get_chat_activity_rows(chat_id)
            dyn_active = bool(act_info.get("dynamic_active"))
            tier_base_daily, _, _ = bot.quotas.compute_user_caps(chat, tier, 0, 0, dyn_active)
            await db.set_subscription(
                chat_id, req.user_id, tier, exp, bonus_msg=req.value - tier_base_daily, bonus_art=cur_bonus_art
            )
        else:
            raise HTTPException(status_code=400, detail="Unknown action")
        return {"ok": True, "activity": await bot.quotas.get_chat_activity_rows(chat_id)}

    @app.post("/api/chats/{chat_id}/reset_budget", dependencies=[Depends(require_auth)])
    async def reset_chat_budget(chat_id: int):
        await db.reset_all_usage(today_str(), chat_id=chat_id)
        return {"ok": True, "activity": await bot.quotas.get_chat_activity_rows(chat_id)}

    @app.post("/api/chats/{chat_id}/reset", dependencies=[Depends(require_auth)])
    async def reset_chat(chat_id: int):
        backup = await db.export_chat_context(chat_id)
        await db.clear_chat_context(chat_id)
        return {"ok": True, "backup": backup.name if backup else None}

    @app.post("/api/chats/{chat_id}/pulse", dependencies=[Depends(require_auth)])
    async def refresh_pulse(chat_id: int):
        pulse = await bot.memory.build_daily_pulse(chat_id)
        return {"ok": True, "pulse": pulse}

    # ---- Personas ----
    @app.get("/api/personas", dependencies=[Depends(require_auth)])
    async def list_personas():
        from .persona import NSFW_ONLY_PERSONA_IDS
        from .personality_facets import list_facets_meta
        personas = [{**p, "nsfw_only": p["id"] in NSFW_ONLY_PERSONA_IDS} for p in await db.list_personas()]
        return {"personas": personas, "facets": list_facets_meta()}

    @app.post("/api/personas", dependencies=[Depends(require_auth)])
    async def save_persona(req: PersonaUpsertReq):
        pid = req.id.strip()
        pname = req.name.strip()
        if not pid or not pname:
            raise HTTPException(status_code=400, detail="ID и имя персоны не могут быть пустыми")
        p_prov = req.tts_provider.strip().lower()
        if p_prov and p_prov not in ("fish", "gemini", "edge", "grok"):
            raise HTTPException(status_code=400, detail=f"Некорректный tts_provider персоны: {p_prov}")
        await db.upsert_persona(
            pid, pname, req.description.strip(), req.system_prompt,
            req.burst_enabled, req.max_burst, req.temperature, req.is_default,
            voice_id=req.voice_id.strip(), tts_provider=p_prov, overwrite_voice=True,
        )
        return {"ok": True}

    # ---- Subscriptions / Quotas / Editable Tier Specs ----
    @app.get("/api/tiers", dependencies=[Depends(require_auth)])
    async def get_tiers():
        return {"tiers": TIER_SPECS, "defaults": DEFAULT_TIER_SPECS}

    @app.put("/api/tiers", dependencies=[Depends(require_auth)])
    async def save_tiers(req: TierSpecsReq):
        updated = await bot.quotas.save_tier_specs(req.tiers)
        return {"ok": True, "tiers": updated}

    @app.post("/api/tiers/reset", dependencies=[Depends(require_auth)])
    async def reset_tiers():
        updated = await bot.quotas.reset_tier_specs()
        return {"ok": True, "tiers": updated}

    @app.get("/api/subscriptions", dependencies=[Depends(require_auth)])
    async def list_subs(chat_id: Optional[int] = None):
        return {"subscriptions": await db.list_subscriptions(chat_id), "tiers": TIER_SPECS}

    @app.post("/api/subscriptions", dependencies=[Depends(require_auth)])
    async def save_sub(req: SubUpdateReq):
        if req.tier not in TIER_SPECS:
            raise HTTPException(status_code=400, detail="Неизвестный тариф")
        exp = (time.time() + min(req.days, 3650) * 86400) if req.days > 0 else None
        await db.set_subscription(
            req.chat_id, req.user_id, req.tier, exp, req.bonus_msg, req.bonus_art, req.bonus_music
        )
        return {"ok": True}

    # ---- Ignored Users (Blacklist) ----
    @app.get("/api/ignore", dependencies=[Depends(require_auth)])
    async def list_ignore():
        return {"ignored": await db.list_ignored_users()}

    @app.post("/api/ignore", dependencies=[Depends(require_auth)])
    async def add_ignore(req: IgnoreAddReq):
        uid = int(req.user_id or 0)
        un = (req.username or "").strip().lstrip("@")
        if not uid and un and bot.client and bot.authorized:
            try:
                u = await bot.client.get_entity(un)
                uid = int(u.id)
                un = getattr(u, "username", "") or un
            except Exception:
                pass
        if uid <= 0 and not un:
            raise HTTPException(status_code=400, detail="Укажи @username или user_id")
        if uid == settings.owner_id or (bot.me and uid == bot.me.id):
            raise HTTPException(status_code=400, detail="Нельзя добавить владельца или самого бота")
        iid = await db.add_ignored_user(user_id=uid, username=un, reason=req.reason, added_by=settings.owner_id)
        return {"ok": True, "id": iid, "user_id": uid, "username": un}

    @app.delete("/api/ignore/{item_id}", dependencies=[Depends(require_auth)])
    async def del_ignore(item_id: int):
        await db.remove_ignored_user(item_id=item_id)
        return {"ok": True}

    @app.get("/api/bg-learning", dependencies=[Depends(require_auth)])
    async def get_bg_learning():
        enabled = str(await db.get_setting("bg_learning_enabled", "1")).strip() != "0"
        daily_cap = int(await db.get_setting("bg_observer_daily_cap", "24") or 24)
        packs = await db.list_recent_discovered_packs(limit=30) if hasattr(db, "list_recent_discovered_packs") else []
        for p in packs:
            p["set_id"] = str(p.get("set_id") or 0)
            p["set_access_hash"] = str(p.get("set_access_hash") or 0)
        try:
            recent = json.loads(await db.get_setting("bg_learning_recent_json", "[]") or "[]")
            if not isinstance(recent, list):
                recent = []
        except Exception:
            recent = []
        return {
            "ok": True,
            "enabled": enabled,
            "daily_cap": daily_cap,
            "discovered_packs": packs,
            "recent": recent[:30],
        }

    @app.post("/api/bg-learning/run-now", dependencies=[Depends(require_auth)])
    async def run_bg_learning_now(kind: str = "all", chat_id: int = 0):
        out: dict[str, Any] = {"ok": True}
        if kind in ("all", "stickers") and bot.client and bot.authorized:
            from .sticker_gif_engine import harvest_discovered_sticker_packs
            out["stickers"] = await harvest_discovered_sticker_packs(
                bot.client, db, bot.llm, settings, vec_mem=bot.vec_mem,
                max_packs_per_tick=1, max_packs_per_day=10,
            )
        if kind in ("all", "info") and chat_id:
            from .memory_engine.bg_observer import run_passive_chat_observer
            out["observer"] = await run_passive_chat_observer(
                db, bot.memory_engine, bot.llm, int(chat_id), force=True,
            )
        return out

    # ---- Stickers & Saved GIFs ----
    @app.get("/api/stickers", dependencies=[Depends(require_auth)])
    async def list_stickers():
        rows = await db.list_stickers(approved_only=False)
        for r in rows:
            # 64-bit Telegram ids exceed JS Number precision (2^53): ship them as strings
            r["doc_id"] = str(r["doc_id"])
            r["access_hash"] = str(r["access_hash"])
            r.pop("file_reference_b64", None)
        return {"stickers": rows}

    @app.post("/api/stickers/seed", dependencies=[Depends(require_auth)])
    async def seed_stickers():
        res = await bot.seed_slavik_stickers(describe_with_vision=True)
        return {"ok": True, **res}

    @app.post("/api/stickers/sync-vision", dependencies=[Depends(require_auth)])
    async def sync_stickers_vision(sync: int = 0):
        if getattr(bot, "_sticker_vision_sync_running", False):
            return {"ok": True, "already_running": True, "message": "Индексация стикеров и GIF уже выполняется в фоне"}
        if sync:
            bot._sticker_vision_sync_running = True
            try:
                res = await bot.sync_account_stickers(max_per_pack=120, describe_with_vision=True, max_vision_batches=0)
                return {"ok": True, **res}
            finally:
                bot._sticker_vision_sync_running = False

        async def _run_sync_locked() -> None:
            bot._sticker_vision_sync_running = True
            try:
                await bot.sync_account_stickers(max_per_pack=120, describe_with_vision=True, max_vision_batches=0)
            finally:
                bot._sticker_vision_sync_running = False

        bot._spawn_bg(_run_sync_locked(), name="panel_sticker_vision_sync")
        return {"ok": True, "started": True, "message": "Фоновая индексация всех паков и GIF (Vision + OCR + векторы) запущена"}

    @app.patch("/api/stickers/{doc_id}", dependencies=[Depends(require_auth)])
    async def patch_sticker(doc_id: int, req: StickerUpdateReq):
        await db.update_sticker_meta(doc_id, req.description, req.mood_tags, req.approved, vision_done=(1 if req.description.strip() else None))
        if getattr(bot, "vec_mem", None) is not None:
            row = await db.get_sticker(doc_id)
            if row and int(row.get("approved") or 0) == 1:
                from .sticker_gif_engine import index_stickers_and_gifs_in_vec
                await index_stickers_and_gifs_in_vec(db, bot.vec_mem, stickers=[row], gifs=[])
        return {"ok": True}

    @app.get("/api/gifs", dependencies=[Depends(require_auth)])
    async def list_gifs():
        rows = await db.list_saved_gifs(approved_only=False)
        for r in rows:
            r["doc_id"] = str(r["doc_id"])
            r["access_hash"] = str(r["access_hash"])
            r.pop("file_reference_b64", None)
        return {"gifs": rows}

    @app.patch("/api/gifs/{doc_id}", dependencies=[Depends(require_auth)])
    async def patch_gif(doc_id: int, req: StickerUpdateReq):
        await db.update_saved_gif_meta(doc_id, req.description, req.mood_tags, req.approved, vision_done=(1 if req.description.strip() else None))
        if getattr(bot, "vec_mem", None) is not None:
            row = await db.get_saved_gif(doc_id)
            if row and int(row.get("approved") or 0) == 1:
                from .sticker_gif_engine import index_stickers_and_gifs_in_vec
                await index_stickers_and_gifs_in_vec(db, bot.vec_mem, stickers=[], gifs=[row])
        return {"ok": True}

    # ---- Lore / Fandom (with local image download!) ----
    @app.get("/api/lore", dependencies=[Depends(require_auth)])
    async def list_lore():
        return {"lore": await db.list_lore(raw=True)}

    @app.get("/api/lore/{slug}/image", dependencies=[Depends(require_auth)])
    async def lore_image(slug: str):
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", slug)
        if not safe or not await db.get_lore(safe, raw=True):
            raise HTTPException(status_code=404, detail="No image")
        for ext in ("jpg", "png", "webp"):
            fp = fandom_dir / f"{safe}.{ext}"
            if fp.is_file():
                return FileResponse(fp)
        raise HTTPException(status_code=404, detail="No image")

    @app.post("/api/lore", dependencies=[Depends(require_auth)])
    async def save_lore(req: LoreUpsertReq):
        slug = re.sub(r"[^a-zA-Z0-9_-]", "_", req.slug.strip())[:64]
        if not slug or not req.title.strip():
            raise HTTPException(status_code=400, detail="Нужны slug и title")
        if req.scope is None:
            existing = await db.get_lore(slug)
            scope = (existing.get("scope") or "global") if existing else "global"
        else:
            raw_scope = req.scope.strip()
            if not re.fullmatch(r"global|chat_-?\d+", raw_scope):
                raise HTTPException(status_code=400, detail="Некорректный scope (ожидается 'global' или 'chat_<id>')")
            scope = raw_scope
        img_path = ""
        if req.image_url.strip():
            url = req.image_url.strip()
            try:
                # Same SSRF guard as the bot tools: DNS check, IP pinning, per-hop redirect validation, size cap
                ir = await safe_get(url, max_bytes=6_000_000, timeout=15.0)
                ir.raise_for_status()
            except SSRFError as e:
                raise HTTPException(status_code=400, detail=f"URL заблокирован: {e}")
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Не удалось скачать картинку: {type(e).__name__}")
            ext = {"image/png": "png", "image/webp": "webp", "image/jpeg": "jpg"}.get(ir.content_type)
            if not ext or ir.truncated:
                raise HTTPException(status_code=400, detail="По ссылке не картинка jpg/png/webp до 6 МБ")
            for old_ext in ("jpg", "png", "webp"):
                (fandom_dir / f"{slug}.{old_ext}").unlink(missing_ok=True)
            fp = fandom_dir / f"{slug}.{ext}"
            fp.write_bytes(ir.content)
            img_path = str(fp)
        await db.upsert_lore(slug, req.title.strip(), req.aliases.strip(), req.content.strip(), img_path, scope)
        try:
            from .knowledge_base import sync_lore_vector_index
            await sync_lore_vector_index(db, getattr(bot, "vec_mem", None), slugs=[slug], compute_embeddings=True)
        except Exception:
            pass
        return {"ok": True, "image_path": img_path}

    @app.delete("/api/lore/{slug}", dependencies=[Depends(require_auth)])
    async def del_lore(slug: str):
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", slug)
        if not safe or safe != slug:
            raise HTTPException(status_code=400, detail="Некорректный slug")
        existing_del = await db.get_lore(safe, raw=True)
        await db.delete_lore(safe)
        try:
            from .knowledge_base import delete_lore_from_vector_index
            await delete_lore_from_vector_index(db, row_id=(int(existing_del["id"]) if existing_del else None), slug=safe)
        except Exception:
            pass
        for ext in ("jpg", "png", "webp"):
            (fandom_dir / f"{safe}.{ext}").unlink(missing_ok=True)
        return {"ok": True}

    # ---- Marinara v35.4: Card Evolution Auditor (Pending self_lore proposals for Embro's 1-click approval) ----
    @app.get("/api/v2/evolution_proposals", dependencies=[Depends(require_auth)])
    async def api_list_evolution_proposals(status: str = ""):
        from .marinara_craft import list_evolution_proposals
        items = await list_evolution_proposals(db, status=status.strip())
        for it in items:
            # «Было» for the review: the card as it is stored now, or None when the proposal adds a new one.
            row = await db.get_lore(str(it.get("slug") or ""), raw=True) if it.get("status") == "pending" else None
            it["current"] = {k: row.get(k) or "" for k in ("title", "aliases", "content")} if row else None
        return {"items": items}

    @app.post("/api/v2/evolution_proposals/scan", dependencies=[Depends(require_auth)])
    async def api_scan_evolution_proposals(chat_id: int = 0):
        from .marinara_craft import run_card_evolution_auditor
        aux_m = str(await db.get_setting("aux_model", settings.default_aux_model) or settings.default_aux_model)
        return await run_card_evolution_auditor(db, bot.llm, aux_model=aux_m, chat_id=int(chat_id or 0))

    @app.patch("/api/v2/evolution_proposals/{proposal_id}", dependencies=[Depends(require_auth)])
    async def api_edit_evolution_proposal(proposal_id: str, req: ProposalPatchReq):
        from .marinara_craft import edit_evolution_proposal
        res = await edit_evolution_proposal(db, proposal_id, title=req.title, aliases=req.aliases, content=req.content)
        if not res.get("ok"):
            err = str(res.get("error"))
            detail = "Нужен заголовок и текст не короче 16 знаков" if err == "too_short" else err
            raise HTTPException(status_code=404 if err == "not_found" else 400, detail=detail)
        return res

    @app.post("/api/v2/evolution_proposals/{proposal_id}/approve", dependencies=[Depends(require_auth)])
    async def api_approve_evolution_proposal(proposal_id: str):
        from .marinara_craft import resolve_evolution_proposal
        res = await resolve_evolution_proposal(db, proposal_id, approve=True, vec_mem=getattr(bot, "vec_mem", None))
        if not res.get("ok"):
            raise HTTPException(status_code=404 if res.get("error") == "not_found" else 400, detail=str(res.get("error")))
        return res

    @app.post("/api/v2/evolution_proposals/{proposal_id}/reject", dependencies=[Depends(require_auth)])
    async def api_reject_evolution_proposal(proposal_id: str):
        from .marinara_craft import resolve_evolution_proposal
        res = await resolve_evolution_proposal(db, proposal_id, approve=False)
        if not res.get("ok"):
            raise HTTPException(status_code=404 if res.get("error") == "not_found" else 400, detail=str(res.get("error")))
        return res

    # ---- v35.5: attention queue, «Слава сейчас», Day->Week arcs & facet map (read models in panel/slava_state.py) ----
    @app.get("/api/v2/attention", dependencies=[Depends(require_auth)])
    async def api_attention():
        return await slava_state.attention(bot, db)

    @app.get("/api/v2/slavik_now", dependencies=[Depends(require_auth)])
    async def api_slavik_now():
        return await slava_state.slavik_now(bot, db, settings)

    @app.get("/api/v2/self_evolution", dependencies=[Depends(require_auth)])
    async def api_self_evolution(limit: int = 60):
        return {"items": await slava_state.self_evolution(db, max(1, min(200, limit)))}

    @app.get("/api/v2/facets/meta", dependencies=[Depends(require_auth)])
    async def api_facets_meta():
        return slava_state.facets_meta(db.v35_mode)

    @app.post("/api/v2/living/regenerate", dependencies=[Depends(require_auth)])
    async def api_regenerate_day():
        if db.v35_mode == "off":
            raise HTTPException(status_code=409, detail="Пересборка дня работает только в режимах v35")
        if llm is None:
            raise HTTPException(status_code=503, detail="Модель недоступна")
        if not await bot.living.regenerate_today():
            raise HTTPException(status_code=502, detail="Модель не собрала день, прежний план остался")
        return {"ok": True, "day": bot.living.panel_day_plan()}

    async def _arcs_payload(chat_id: int) -> dict[str, Any]:
        from .marinara_craft import format_day_week_memory_block, load_chat_day_week_arcs, logical_week_key
        chat = await db.get_chat(chat_id)
        if not chat:
            raise HTTPException(status_code=404, detail="Такого чата нет")
        days, weeks = await load_chat_day_week_arcs(db, chat_id)

        def rows(store: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"key": k, **store[k]} for k in sorted(store, reverse=True) if not store[k].get("deleted")]

        return {
            "chat_id": chat_id,
            "title": chat.get("title") or "",
            "days": [{**d, "folded": logical_week_key(d["key"]) in weeks} for d in rows(days)],
            "weeks": rows(weeks),
            # Exactly what Slavik reads on his next turn in this chat.
            "in_context": await format_day_week_memory_block(db, chat_id),
        }

    @app.get("/api/v2/chats/{chat_id}/arcs", dependencies=[Depends(require_auth)])
    async def api_get_arcs(chat_id: int):
        return await _arcs_payload(chat_id)

    @app.patch("/api/v2/chats/{chat_id}/arcs", dependencies=[Depends(require_auth)])
    async def api_patch_arc(chat_id: int, req: ArcPatchReq):
        from .marinara_craft import edit_chat_arc
        res = await edit_chat_arc(db, chat_id, req.level, req.key, summary=req.summary, key_details=req.key_details)
        if not res["ok"]:
            if res["error"] == "not_found":
                raise HTTPException(status_code=404, detail="Такой записи нет")
            raise HTTPException(status_code=400, detail="Пустую запись сохранить нельзя, её можно удалить")
        return {"ok": True, **await _arcs_payload(chat_id)}

    @app.delete("/api/v2/chats/{chat_id}/arcs", dependencies=[Depends(require_auth)])
    async def api_delete_arcs(chat_id: int, level: Literal["", "day", "week"] = "", key: str = ""):
        from .marinara_craft import delete_chat_arcs
        if key and not level:
            raise HTTPException(status_code=400, detail="Для одной записи нужен level: day или week")
        await _arcs_payload(chat_id)
        res = await delete_chat_arcs(db, chat_id, level=level, key=key.strip())
        if key and not res["removed"]:
            raise HTTPException(status_code=404, detail="Такой записи нет")
        return {**res, **await _arcs_payload(chat_id)}

    # ---- Universal Per-Chat Visual Gallery (Media Vault) & Sandbox REPL Control ----
    @app.get("/api/media_vault", dependencies=[Depends(require_auth)])
    async def list_media_vault(chat_id: Optional[int] = None, limit: int = 250):
        lim = max(1, min(400, int(limit)))
        if chat_id is not None:
            return {"items": await db.list_chat_media_only(int(chat_id), limit=lim)}
        return {"items": await db.list_media_vault(limit=lim)}

    @app.get("/api/media_vault/{media_id}/file", dependencies=[Depends(require_auth)])
    async def media_vault_file(media_id: int):
        item = await db.get_media_item(media_id)
        if not item or not item.get("file_path"):
            raise HTTPException(status_code=404, detail="Not found")
        vault_root = (settings.db_path.parent / "media_vault").resolve()
        fp = Path(item["file_path"]).resolve()
        if not fp.is_file() or not fp.is_relative_to(vault_root):
            raise HTTPException(status_code=404, detail="Not found")
        mime = (item.get("mime_type") or "").lower()
        if mime in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            resp = FileResponse(fp, media_type=mime)
        else:
            # Vault files come from untrusted chats/sandbox (could be .html/.svg): never render them inline
            resp = FileResponse(fp, media_type="application/octet-stream", filename=fp.name)
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; sandbox"
        return resp

    @app.get("/api/arts/{chat_id}/{msg_id}/refs/{n}", dependencies=[Depends(require_auth)])
    async def art_ref_file(chat_id: int, msg_id: int, n: int):
        """Reference n (from 0) of a past art: scripts/art_replay.py repeats orders with the same pictures. Read-only."""
        gen = await db.get_art_generation(chat_id, msg_id)
        refs = (gen or {}).get("refs") or []
        if not 0 <= n < len(refs) or not bot.client or not bot.authorized:
            raise HTTPException(status_code=404, detail="Not found")
        from .avatar_catalog import AvatarUnavailable
        try:
            got = await bot.art.load_recorded_ref(bot.client, chat_id, refs[n])
        except AvatarUnavailable as exc:
            raise HTTPException(status_code=404, detail=exc.fact) from exc
        if not got or not str(got[1]).startswith("image/") or "svg" in str(got[1]):
            raise HTTPException(status_code=404, detail="Not found")
        return Response(got[0], media_type=got[1], headers={"Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.patch("/api/media_vault/{media_id}", dependencies=[Depends(require_auth)])
    async def patch_media_vault(media_id: int, req: MediaVaultUpdateReq):
        await db.update_media_item(media_id, req.title, req.tags, req.note)
        return {"ok": True}

    @app.delete("/api/media_vault/{media_id}", dependencies=[Depends(require_auth)])
    async def delete_media_vault(media_id: int):
        fp = await db.delete_media_item(media_id)
        if fp:
            vault_root = (settings.db_path.parent / "media_vault").resolve()
            resolved = Path(fp).resolve()
            if resolved.is_file() and resolved.is_relative_to(vault_root):
                try:
                    resolved.unlink()
                except Exception:
                    pass
        return {"ok": True}

    @app.get("/api/sandbox/sessions", dependencies=[Depends(require_auth)])
    async def list_sandbox_sessions():
        return {"sessions": bot.sandbox.list_sessions()}

    @app.post("/api/sandbox/reset/{chat_id}", dependencies=[Depends(require_auth)])
    async def reset_sandbox_session(chat_id: int, wipe: int = 0):
        await bot.sandbox.reset_session(chat_id, wipe_files=bool(wipe))
        return {"ok": True, "sessions": bot.sandbox.list_sessions()}

    # ---- Sandbox Test Chat ----
    @app.post("/api/sandbox", dependencies=[Depends(require_auth)])
    async def sandbox(req: SandboxReq):
        history = [
            {"role": t.get("role"), "content": str(t.get("content") or "")[:4000]}
            for t in (req.history or [])[-12:]
            if t.get("role") in ("user", "assistant")
        ]
        return await bot.simulate_reply(
            req.message[:4000],
            as_owner=req.as_owner,
            persona_id=req.persona_id,
            model_override=req.model,
            history=history,
        )

    # ---- Telegram Auth ----
    @app.post("/api/auth/send_code", dependencies=[Depends(require_auth)])
    async def auth_send_code(req: AuthPhoneReq):
        return await bot.auth_send_code(req.phone)

    @app.post("/api/auth/verify_code", dependencies=[Depends(require_auth)])
    async def auth_verify_code(req: AuthCodeReq):
        return await bot.auth_verify_code(req.code, req.password)

    @app.post("/api/auth/verify_password", dependencies=[Depends(require_auth)])
    async def auth_verify_password(req: AuthPassReq):
        return await bot.auth_verify_password(req.password)

    return app
