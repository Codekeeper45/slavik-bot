from __future__ import annotations

import asyncio
import copy
import html
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Awaitable, Callable, Optional

from .db import Database

TZ_LOCAL = timezone(timedelta(hours=5))

TIER_ORDER: tuple[str, ...] = ("free", "plus", "pro", "pro10", "max")

# Default multipliers relative to chat's base free limit (or absolute minimums).
# Note: `music_mult` is strictly decoupled from `art_mult` and defaults to 1 across all tiers
# (every participant gets 1 Lyria 4 song/day unless Embro explicitly raises a tier/chat/bonus).
DEFAULT_TIER_SPECS: dict[str, dict[str, Any]] = {
    "free":  {"msg_mult": 1,  "min_5h_msg": 4,  "art_mult": 1,  "music_mult": 1, "window_5h_pct": 60, "label": "FREE"},
    "plus":  {"msg_mult": 3,  "min_5h_msg": 8,  "art_mult": 2,  "music_mult": 1, "window_5h_pct": 60, "label": "PLUS (x3)"},
    "pro":   {"msg_mult": 6,  "min_5h_msg": 16, "art_mult": 4,  "music_mult": 1, "window_5h_pct": 60, "label": "PRO (x6)"},
    "pro10": {"msg_mult": 12, "min_5h_msg": 28, "art_mult": 8,  "music_mult": 1, "window_5h_pct": 60, "label": "PRO10 (x12)"},
    "max":   {"msg_mult": 20, "min_5h_msg": 50, "art_mult": 15, "music_mult": 1, "window_5h_pct": 60, "label": "MAX (x20)"},
}
TIER_SPECS: dict[str, dict[str, Any]] = copy.deepcopy(DEFAULT_TIER_SPECS)
TIER_LIMITS = TIER_SPECS  # backward-compatible alias


def normalize_tier_specs(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate and merge incoming tier specs with DEFAULT_TIER_SPECS safely."""
    src = raw if isinstance(raw, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for key in TIER_ORDER:
        base = DEFAULT_TIER_SPECS[key]
        item = src.get(key) if isinstance(src.get(key), dict) else {}
        try:
            msg_mult = max(1, min(100, int(item.get("msg_mult", base["msg_mult"]))))
        except (TypeError, ValueError):
            msg_mult = base["msg_mult"]
        try:
            min_5h = max(1, min(500, int(item.get("min_5h_msg", base["min_5h_msg"]))))
        except (TypeError, ValueError):
            min_5h = base["min_5h_msg"]
        try:
            art_mult = max(1, min(100, int(item.get("art_mult", base["art_mult"]))))
        except (TypeError, ValueError):
            art_mult = base["art_mult"]
        try:
            music_mult = max(1, min(100, int(item.get("music_mult", base["music_mult"]))))
        except (TypeError, ValueError):
            music_mult = base["music_mult"]
        try:
            w5h_pct = max(10, min(100, int(item.get("window_5h_pct", base["window_5h_pct"]))))
        except (TypeError, ValueError):
            w5h_pct = base["window_5h_pct"]
        label = str(item.get("label", base["label"]) or "").strip()[:40] or base["label"]
        out[key] = {
            "msg_mult": msg_mult,
            "min_5h_msg": min_5h,
            "art_mult": art_mult,
            "music_mult": music_mult,
            "window_5h_pct": w5h_pct,
            "label": label,
        }
    return out


def today_str() -> str:
    return datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class QuotaSnapshot:
    """Single source of truth for user + chat quota state (read views and enforcement)."""
    day: str
    now: float
    chat_id: int
    user_id: int
    is_dm: bool
    strict_hard: bool
    limit_owner: bool
    is_owner_unlimited: bool
    tier: str
    effective_tier: str
    tier_source: str
    expires_at: Optional[float]
    bonus_msg: int
    bonus_art: int
    bonus_music: int
    dynamic_active: bool
    active_users_5h: int
    chat_budget_pct: int
    allow_music: bool
    silent_on_limit: bool
    custom_stub: str
    art_cooldown_sec: int
    art_cooldown_remaining_sec: int
    msg_used: int
    msg_cap: int
    msg_remaining: int
    w5h_used: int
    w5h_cap: int
    w5h_remaining: int
    art_used: int
    art_cap: int
    art_remaining: int
    music_used: int
    music_cap: int
    music_remaining: int
    chat_msg_used: int
    chat_msg_cap: int
    chat_msg_remaining: int
    chat_art_used: int
    chat_art_cap: int
    chat_art_remaining: int
    chat_music_used: int
    chat_music_cap: int
    chat_music_remaining: int
    warned_chat: bool = False
    warned_msg: bool = False
    warned_art: bool = False
    warned_music: bool = False
    base_msg: int = 10
    base_art: int = 2
    base_music: int = 1

    def blocked_reason(self, kind: str = "msg", *, skip_cooldown: bool = False) -> str:
        if kind == "music" and not self.allow_music:
            return "music_disabled"
        if self.is_owner_unlimited:
            if not self.strict_hard or self.is_dm:
                return ""
            if kind == "msg":
                return "chat_daily_msg_limit" if (self.chat_msg_cap > 0 and self.chat_msg_used >= self.chat_msg_cap) else ""
            if kind == "music":
                return "chat_daily_music_limit" if (self.chat_music_cap > 0 and self.chat_music_used >= self.chat_music_cap) else ""
            return "chat_daily_art_limit" if (self.chat_art_cap > 0 and self.chat_art_used >= self.chat_art_cap) else ""
        if kind == "msg":
            if not self.is_dm and self.chat_msg_cap > 0 and self.chat_msg_used >= self.chat_msg_cap:
                return "chat_daily_msg_limit"
            if self.msg_used >= self.msg_cap:
                return "user_daily_msg_limit"
            if self.w5h_used >= self.w5h_cap:
                return "user_5h_msg_limit"
            return ""
        if kind == "music":
            if not self.is_dm and self.chat_music_cap > 0 and self.chat_music_used >= self.chat_music_cap:
                return "chat_daily_music_limit"
            if self.music_used >= self.music_cap:
                return "user_daily_music_limit"
            return ""
        if not skip_cooldown and not self.is_dm and self.art_cooldown_remaining_sec > 0:
            return "chat_art_cooldown"
        if not self.is_dm and self.chat_art_cap > 0 and self.chat_art_used >= self.chat_art_cap:
            return "chat_daily_art_limit"
        if self.art_used >= self.art_cap:
            return "user_daily_art_limit"
        return ""

    def to_public_dict(self, *, hide_owner: bool = False) -> dict[str, Any]:
        tier_val = "standard" if (hide_owner and self.is_owner_unlimited) else self.tier
        eff_val = "standard" if (hide_owner and self.is_owner_unlimited) else self.effective_tier
        user_d: dict[str, Any] = {
            "tier": tier_val,
            "effective_tier": eff_val,
            "dynamic_active": self.dynamic_active,
        }
        if self.expires_at and not (hide_owner and self.is_owner_unlimited):
            user_d["expires_date"] = datetime.fromtimestamp(self.expires_at, TZ_LOCAL).strftime("%Y-%m-%d")
        if self.is_owner_unlimited and not hide_owner:
            user_d["unlimited"] = True
        else:
            user_d.update({
                "msg": {"used": self.msg_used, "cap": self.msg_cap, "remaining": self.msg_remaining},
                "window_5h": {"used": self.w5h_used, "cap": self.w5h_cap, "remaining": self.w5h_remaining},
                "art": {"used": self.art_used, "cap": self.art_cap, "remaining": self.art_remaining},
                "music": (
                    {"used": self.music_used, "cap": self.music_cap, "remaining": self.music_remaining}
                    if self.allow_music
                    else {"enabled": False}
                ),
            })
        out: dict[str, Any] = {"day": self.day, "is_dm": self.is_dm, "user": user_d}
        if not self.is_dm:
            out["chat"] = {
                "msg": {"used": self.chat_msg_used, "cap": self.chat_msg_cap, "remaining": self.chat_msg_remaining if self.chat_msg_cap > 0 else None},
                "art": {"used": self.chat_art_used, "cap": self.chat_art_cap, "remaining": self.chat_art_remaining if self.chat_art_cap > 0 else None},
                "music": (
                    {"used": self.chat_music_used, "cap": self.chat_music_cap, "remaining": self.chat_music_remaining if self.chat_music_cap > 0 else None}
                    if self.allow_music
                    else {"enabled": False}
                ),
                "dynamic_active": self.dynamic_active,
                "active_users_5h": self.active_users_5h,
                "budget_pct": self.chat_budget_pct,
                "art_cooldown_sec": self.art_cooldown_sec,
                "art_cooldown_remaining_sec": self.art_cooldown_remaining_sec,
                "strict_hard_limits": self.strict_hard,
            }
        return out


@dataclass
class QuotaDecision:
    allowed: bool
    should_warn: bool = False
    warning_text: str = ""
    reason: str = ""
    tier: str = "free"
    dynamic_throttled: bool = False
    remaining_daily: int = 0
    remaining_5h: int = 0
    remaining_art: int = 0
    remaining_music: int = 0
    detail: str = ""
    # What this call actually charged, so a picture/song that never came can be given back: "user" | "chat" | ""
    charged: str = ""
    charged_day: str = ""
    # Seconds until the same request would pass (short per-chat drawing cooldown), 0 when waiting does not help
    retry_after: int = 0
    msg_window_id: int = 0


_REASON_FALLBACK_RU: dict[str, str] = {
    "chat_daily_art_limit": "исчерпан общий дневной лимит картинок по чату на сегодня",
    "user_daily_art_limit": "исчерпан личный дневной лимит картинок участника на сегодня",
    "chat_art_cooldown": "действует кулдаун на рисование в чате — нужно немного подождать",
    "music_disabled": "генерация песен Lyria 4 отключена в настройках этого чата",
    "chat_daily_music_limit": "исчерпан общий дневной лимит песен Lyria 4 по чату на сегодня",
    "user_daily_music_limit": "исчерпан личный дневной лимит песен Lyria 4 на сегодня (каждому доступна 1 песня в день)",
    "chat_daily_msg_limit": "исчерпан общий дневной лимит сообщений по чату на сегодня",
    "user_daily_msg_limit": "исчерпан личный дневной лимит сообщений участника на сегодня",
    "user_5h_msg_limit": "исчерпан 5-часовой лимит сообщений участника",
}


ART_COOLDOWN_WAIT_SEC = 90.0


async def consume_art_when_ready(check: Callable[[], Awaitable[QuotaDecision]]) -> QuotaDecision:
    """Ask for a picture; when only the short drawing cooldown stands in the way, wait it out and ask again.

    On 22.12 an order was refused for 18 seconds of cooldown and nobody came back to it (turn 6575). Limits are
    not touched: any other refusal, or a pause longer than ART_COOLDOWN_WAIT_SEC in total, is returned as is."""
    remaining = ART_COOLDOWN_WAIT_SEC
    while True:
        q = await check()
        wait = float(getattr(q, "retry_after", 0) or 0)
        if q.allowed or wait <= 0 or wait > remaining:
            return q
        remaining -= wait
        await asyncio.sleep(wait)


def format_quota_denial_reason(q: QuotaDecision) -> str:
    """Always return a non-empty human-readable denial reason for tool/LLM feedback, even when silent_on_limit=1."""
    for cand in (q.warning_text, q.detail):
        s = str(cand or "").strip()
        if s:
            return s
    r = str(q.reason or "").strip()
    if r in _REASON_FALLBACK_RU:
        return _REASON_FALLBACK_RU[r]
    return r or "превышен лимит запросов"


class QuotaManager:
    def __init__(self, db: Database, owner_id: int):
        self.db = db
        self.owner_id = owner_id
        # check-then-consume must be atomic: otherwise parallel requests (direct tool + sandbox RPC,
        # or two handlers) both read "1 left" and both pass.
        self._lock = asyncio.Lock()

    async def load_tier_specs(self) -> dict[str, dict[str, Any]]:
        """Load persisted custom tier limits from DB settings into live TIER_SPECS."""
        raw = await self.db.get_setting("tier_specs_json", "")
        parsed: Any = {}
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {}
        norm = normalize_tier_specs(parsed)
        TIER_SPECS.clear()
        TIER_SPECS.update(norm)
        return copy.deepcopy(TIER_SPECS)

    async def save_tier_specs(self, specs: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Validate, persist, and hot-apply custom subscription tier multipliers & 5h caps."""
        norm = normalize_tier_specs(specs)
        await self.db.set_setting("tier_specs_json", json.dumps(norm, ensure_ascii=False))
        TIER_SPECS.clear()
        TIER_SPECS.update(norm)
        return copy.deepcopy(TIER_SPECS)

    async def reset_tier_specs(self) -> dict[str, dict[str, Any]]:
        """Reset all subscription tiers to DEFAULT_TIER_SPECS."""
        norm = copy.deepcopy(DEFAULT_TIER_SPECS)
        await self.db.set_setting("tier_specs_json", "")
        TIER_SPECS.clear()
        TIER_SPECS.update(norm)
        return copy.deepcopy(TIER_SPECS)

    async def get_effective_tier_with_source(
        self, chat_id: int, user_id: int, *, ignore_owner: bool = False
    ) -> tuple[str, int, int, Optional[float], str]:
        """Resolve `(tier, bonus_msg, bonus_art, expires_at, source)` where `source` is
        `'owner' | 'dm' | 'group' | 'default'`.
        In DMs (`chat_id > 0`), bonuses come strictly from the DM subscription row while tier
        inherits the user's highest active group tier unless an explicit non-free DM tier is set."""
        if user_id == self.owner_id and not ignore_owner:
            return "owner", 9999, 9999, None, "owner"
        now = time.time()
        sub = await self.db.get_subscription(chat_id, user_id)
        bm = int(sub["bonus_msg"] or 0) if sub else 0
        ba = int(sub["bonus_art"] or 0) if sub else 0
        tier = "free"
        exp: Optional[float] = None
        source = "default"
        if sub:
            t_cand = sub["tier"] if sub["tier"] in TIER_SPECS else "free"
            e_cand = sub["expires_at"]
            if e_cand and e_cand < now:
                t_cand = "free"
                e_cand = None
            tier, exp = t_cand, e_cand
            if tier != "free":
                source = "dm" if int(chat_id) > 0 else "group"
        # In DMs (`chat_id > 0`), inherit the user's highest active group tier when no explicit DM tier is higher
        if int(chat_id) > 0 and hasattr(self.db, "get_user_subscriptions_all"):
            try:
                all_subs = await self.db.get_user_subscriptions_all(int(user_id))
                best_rank = TIER_ORDER.index(tier) if tier in TIER_ORDER else 0
                for gs in all_subs:
                    if int(gs.get("chat_id") or 0) >= 0:
                        continue
                    gt = str(gs.get("tier") or "free")
                    if gt not in TIER_SPECS:
                        continue
                    ge = gs.get("expires_at")
                    if ge and float(ge) < now:
                        continue
                    rank = TIER_ORDER.index(gt) if gt in TIER_ORDER else 0
                    if rank > best_rank:
                        best_rank = rank
                        tier = gt
                        exp = float(ge) if ge else None
                        source = "group"
            except Exception:
                pass
        return tier, bm, ba, exp, source

    async def get_effective_tier(
        self, chat_id: int, user_id: int, *, ignore_owner: bool = False
    ) -> tuple[str, int, int, Optional[float]]:
        tier, bm, ba, exp, _ = await self.get_effective_tier_with_source(
            chat_id, user_id, ignore_owner=ignore_owner
        )
        return tier, bm, ba, exp

    async def get_user_bonus_music(
        self, chat_id: int, user_id: int, *, ignore_owner: bool = False
    ) -> int:
        """Read dedicated Lyria 4 bonus songs for `(chat_id, user_id)` without altering `get_effective_tier` arity."""
        if user_id == self.owner_id and not ignore_owner:
            return 9999
        sub = await self.db.get_subscription(chat_id, user_id)
        if not sub:
            return 0
        return int(sub.get("bonus_music") or 0)

    async def is_dynamic_throttle_active(self, chat: Optional[dict[str, Any]], day: str, now: float) -> tuple[bool, int, int]:
        """Dynamic limits (Psikom-style): under peak chat activity, VIP tiers compress toward FREE.
        Never applies in private DMs (1-on-1 chats have separate quotas without group crowd pressure)."""
        if not chat or not chat.get("dynamic_limits_enabled", 1):
            return False, 0, 0
        chat_id = int(chat["chat_id"])
        if chat_id > 0 or str(chat.get("chat_type") or "") == "dm":
            return False, 0, 0
        active_users = await self.db.count_active_users_in_window(chat_id, now - 5 * 3600)
        threshold = int(chat.get("dynamic_active_users_threshold") or 4)
        cb = await self.db.get_chat_budget_daily(day, chat_id)
        raw_chat_msg = int(chat.get("daily_msg_limit") or 0)
        chat_cap = (raw_chat_msg + int(cb.get("extra_msg") or 0)) if raw_chat_msg > 0 else 0
        budget_pct = int((cb["msg_used"] / chat_cap) * 100) if chat_cap > 0 else 0
        pct_threshold = int(chat.get("dynamic_chat_budget_pct") or 55)
        active = (active_users >= threshold) or (chat_cap > 0 and budget_pct >= pct_threshold)
        return active, active_users, budget_pct

    def compute_user_caps(
        self,
        chat: Optional[dict[str, Any]],
        tier: str,
        bonus_msg: int,
        bonus_art: int,
        dynamic_active: bool,
        *,
        is_dm: bool = False,
    ) -> tuple[int, int, int]:
        dm_mode = bool(
            is_dm
            or (chat and (int(chat.get("chat_id") or 0) > 0 or str(chat.get("chat_type") or "") == "dm"))
        )
        raw_m = (chat or {}).get("user_daily_msg_limit")
        raw_a = (chat or {}).get("user_daily_art_limit")
        default_m = 24 if dm_mode else 10
        default_a = 6 if dm_mode else 2
        base_msg = default_m if raw_m is None else max(0, int(raw_m))
        base_art = default_a if raw_a is None else max(0, int(raw_a))
        # Strict hard-limit chat mode (e.g. admin-enforced 3/user & 50/chat): groups only, never strips DM tier!
        if not dm_mode and bool((chat or {}).get("strict_hard_limits")):
            return base_msg, base_msg, base_art
        eff_tier = "free" if ((not dm_mode) and dynamic_active and tier != "free") else tier
        spec = TIER_SPECS.get(eff_tier, TIER_SPECS["free"])

        daily_msg_cap = max(0, base_msg * int(spec["msg_mult"]) + bonus_msg)
        w5h_pct = max(10, min(100, int(spec.get("window_5h_pct", 60))))
        raw_5h = max(int(spec["min_5h_msg"]), (daily_msg_cap * w5h_pct) // 100)
        w5h_msg_cap = max(0, min(daily_msg_cap, raw_5h))
        daily_art_cap = max(0, base_art * int(spec["art_mult"]) + bonus_art)
        return daily_msg_cap, w5h_msg_cap, daily_art_cap

    def compute_user_music_cap(
        self,
        chat: Optional[dict[str, Any]],
        tier: str,
        bonus_music: int,
        dynamic_active: bool,
    ) -> int:
        """Dedicated Lyria 4 daily song cap per user — strictly decoupled from msg/art quotas and `art_mult`.
        Default is 1 song/user across all tiers unless Embro changes chat limit, tier `music_mult`, or `bonus_music`."""
        raw_mu = (chat or {}).get("user_daily_music_limit")
        base_mu = 1 if raw_mu is None else max(0, int(raw_mu))
        if bool((chat or {}).get("strict_hard_limits")):
            return base_mu
        eff_tier = "free" if (dynamic_active and tier != "free") else tier
        spec = TIER_SPECS.get(eff_tier, TIER_SPECS["free"])
        music_mult = max(1, int(spec.get("music_mult", 1)))
        return max(0, base_mu * music_mult + int(bonus_music or 0))

    async def record_extra_outgoing(self, chat_id: int, delta_msg: int = 1) -> None:
        """No-op (v36.0): quotas are counted strictly per incoming request/turn everywhere,
        NEVER multiplied by split bubbles (`||`), inline stickers, or background art deliveries."""
        return None

    async def evaluate_quota(
        self,
        chat_id: int,
        user_id: int,
        *,
        is_dm: Optional[bool] = None,
        now: Optional[float] = None,
        day: Optional[str] = None,
        chat: Optional[dict[str, Any]] = None,
        cb: Optional[dict[str, Any]] = None,
        dyn_state: Optional[tuple[bool, int, int]] = None,
    ) -> QuotaSnapshot:
        """Pure read-only single source of truth for user + chat quota state."""
        eff_now = time.time() if now is None else float(now)
        eff_day = today_str() if not day else str(day)
        eff_chat = dict(chat) if chat is not None else (await self.db.get_chat(chat_id) or {})
        eff_is_dm = (
            bool(is_dm)
            if is_dm is not None
            else (int(chat_id) > 0 or str(eff_chat.get("chat_type") or "") == "dm")
        )
        strict_hard = (not eff_is_dm) and bool(eff_chat.get("strict_hard_limits"))
        limit_owner = bool(eff_chat.get("limit_owner"))
        silent = bool(eff_chat.get("silent_on_limit"))
        allow_music = bool(int(eff_chat.get("allow_music", 1)))
        custom_stub = str(eff_chat.get("limit_stub_text") or "").strip()
        is_owner_unlimited = bool(user_id == self.owner_id and not limit_owner)

        eff_cb = dict(cb) if cb is not None else await self.db.get_chat_budget_daily(eff_day, chat_id)
        raw_cm = int(eff_chat.get("daily_msg_limit") or 0)
        raw_ca = int(eff_chat.get("daily_art_limit") or 0)
        raw_cmu = int(eff_chat.get("daily_music_limit") or 0)
        chat_msg_cap = (raw_cm + int(eff_cb.get("extra_msg") or 0)) if raw_cm > 0 else 0
        chat_art_cap = (raw_ca + int(eff_cb.get("extra_art") or 0)) if raw_ca > 0 else 0
        chat_music_cap = (raw_cmu + int(eff_cb.get("extra_music") or 0)) if raw_cmu > 0 else 0
        chat_msg_used = int(eff_cb.get("msg_used") or 0)
        chat_art_used = int(eff_cb.get("art_used") or 0)
        chat_music_used = int(eff_cb.get("music_used") or 0)
        chat_msg_rem = max(0, chat_msg_cap - chat_msg_used) if chat_msg_cap > 0 else 9999
        chat_art_rem = max(0, chat_art_cap - chat_art_used) if chat_art_cap > 0 else 9999
        chat_music_rem = max(0, chat_music_cap - chat_music_used) if chat_music_cap > 0 else 9999

        cd_sec = int(eff_chat.get("art_cooldown_sec") or 0)
        cd_rem = 0
        if not eff_is_dm and cd_sec > 0 and eff_cb.get("last_art_ts"):
            since_art = eff_now - float(eff_cb["last_art_ts"])
            if since_art < cd_sec:
                cd_rem = max(1, math.ceil(cd_sec - since_art))

        raw_m = eff_chat.get("user_daily_msg_limit")
        raw_a = eff_chat.get("user_daily_art_limit")
        raw_mu = eff_chat.get("user_daily_music_limit")
        base_msg = (24 if eff_is_dm else 10) if raw_m is None else max(0, int(raw_m))
        base_art = (6 if eff_is_dm else 2) if raw_a is None else max(0, int(raw_a))
        base_music = 1 if raw_mu is None else max(0, int(raw_mu))

        if dyn_state is not None:
            dyn_active, act_users, pct = dyn_state
        else:
            dyn_active, act_users, pct = await self.is_dynamic_throttle_active(eff_chat, eff_day, eff_now)

        if is_owner_unlimited:
            return QuotaSnapshot(
                day=eff_day, now=eff_now, chat_id=int(chat_id), user_id=int(user_id),
                is_dm=eff_is_dm, strict_hard=strict_hard, limit_owner=limit_owner,
                is_owner_unlimited=True, tier="owner", effective_tier="owner",
                tier_source="owner", expires_at=None, bonus_msg=9999, bonus_art=9999, bonus_music=9999,
                dynamic_active=dyn_active, active_users_5h=act_users, chat_budget_pct=pct,
                allow_music=allow_music, silent_on_limit=silent, custom_stub=custom_stub,
                art_cooldown_sec=cd_sec, art_cooldown_remaining_sec=cd_rem,
                msg_used=0, msg_cap=9999, msg_remaining=9999,
                w5h_used=0, w5h_cap=9999, w5h_remaining=9999,
                art_used=0, art_cap=9999, art_remaining=9999,
                music_used=0, music_cap=9999, music_remaining=9999,
                chat_msg_used=chat_msg_used, chat_msg_cap=chat_msg_cap, chat_msg_remaining=chat_msg_rem,
                chat_art_used=chat_art_used, chat_art_cap=chat_art_cap, chat_art_remaining=chat_art_rem,
                chat_music_used=chat_music_used, chat_music_cap=chat_music_cap, chat_music_remaining=chat_music_rem,
                warned_chat=bool(eff_cb.get("warned_chat", 0)),
                base_msg=base_msg, base_art=base_art, base_music=base_music,
            )

        tier, bonus_msg, bonus_art, exp, tier_src = await self.get_effective_tier_with_source(
            chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
        )
        bonus_music = await self.get_user_bonus_music(
            chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
        )
        eff_tier = "free" if ((not eff_is_dm) and (strict_hard or (dyn_active and tier != "free"))) else tier
        d_cap, w_cap, a_cap = self.compute_user_caps(
            eff_chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=eff_is_dm
        )
        mu_cap = self.compute_user_music_cap(eff_chat, tier, bonus_music, dyn_active)
        usage = await self.db.get_user_daily_usage(eff_day, chat_id, user_id)
        w5h_msg = await self.db.count_window_usage(chat_id, user_id, eff_now - 5 * 3600, "msg")
        msg_used = int(usage.get("msg_used") or 0)
        art_used = int(usage.get("art_used") or 0)
        mu_used = int(usage.get("music_used") or 0)
        return QuotaSnapshot(
            day=eff_day, now=eff_now, chat_id=int(chat_id), user_id=int(user_id),
            is_dm=eff_is_dm, strict_hard=strict_hard, limit_owner=limit_owner,
            is_owner_unlimited=False, tier=tier, effective_tier=eff_tier,
            tier_source=tier_src, expires_at=exp, bonus_msg=bonus_msg, bonus_art=bonus_art, bonus_music=bonus_music,
            dynamic_active=dyn_active, active_users_5h=act_users, chat_budget_pct=pct,
            allow_music=allow_music, silent_on_limit=silent, custom_stub=custom_stub,
            art_cooldown_sec=cd_sec, art_cooldown_remaining_sec=cd_rem,
            msg_used=msg_used, msg_cap=d_cap, msg_remaining=max(0, d_cap - msg_used),
            w5h_used=w5h_msg, w5h_cap=w_cap, w5h_remaining=max(0, w_cap - w5h_msg),
            art_used=art_used, art_cap=a_cap, art_remaining=max(0, a_cap - art_used),
            music_used=mu_used, music_cap=mu_cap, music_remaining=max(0, mu_cap - mu_used),
            chat_msg_used=chat_msg_used, chat_msg_cap=chat_msg_cap, chat_msg_remaining=chat_msg_rem,
            chat_art_used=chat_art_used, chat_art_cap=chat_art_cap, chat_art_remaining=chat_art_rem,
            chat_music_used=chat_music_used, chat_music_cap=chat_music_cap, chat_music_remaining=chat_music_rem,
            warned_chat=bool(eff_cb.get("warned_chat", 0)),
            warned_msg=bool(usage.get("warned_msg", 0)),
            warned_art=bool(usage.get("warned_art", 0)),
            warned_music=bool(usage.get("warned_music", 0)),
            base_msg=base_msg, base_art=base_art, base_music=base_music,
        )

    async def is_user_quota_exhausted(self, chat_id: int, user_id: int, *, is_dm: bool = False) -> tuple[bool, str]:
        """Read-only check whether a user's personal request quota (5h or daily) or chat daily quota is exhausted.
        Used to stop `context_ai` from bypassing a user's active rate limit right after `direct` blocked them."""
        if not user_id:
            return False, ""
        snap = await self.evaluate_quota(chat_id, user_id, is_dm=(is_dm or int(chat_id) > 0))
        reason = snap.blocked_reason("msg")
        return bool(reason), reason

    async def check_and_consume(
        self,
        chat_id: int,
        user_id: int,
        kind: str = "msg",
        is_dm: bool = False,
        *,
        skip_cooldown: bool = False,
        active_game_unlimited: bool = False,
        display_name: str = "",
    ) -> QuotaDecision:
        if active_game_unlimited and kind == "msg":
            # Never bypass `strict_hard_limits` chat daily caps in group chats!
            if not is_dm:
                chat_g = await self.db.get_chat(chat_id)
                if chat_g and bool(chat_g.get("strict_hard_limits")):
                    async with self._lock:
                        return await self._check_and_consume_locked(
                            chat_id, user_id, kind, is_dm, skip_cooldown=skip_cooldown, display_name=display_name
                        )
            return QuotaDecision(
                allowed=True,
                reason="active_game_unlimited",
                tier="game",
                remaining_daily=99999,
                remaining_5h=99999,
                remaining_art=9999,
            )
        if user_id == self.owner_id and is_dm:
            return QuotaDecision(
                allowed=True, tier="owner",
                remaining_daily=9999, remaining_5h=9999, remaining_art=9999, remaining_music=9999,
            )
        async with self._lock:
            return await self._check_and_consume_locked(
                chat_id, user_id, kind, is_dm, skip_cooldown=skip_cooldown, display_name=display_name
            )

    async def refund_art(self, chat_id: int, user_id: int, q: QuotaDecision) -> bool:
        """Give back the one picture `q` charged when that picture never came (11.12: two failed jobs ate a chat's day)."""
        if not q.charged or not q.charged_day or not hasattr(self.db, "refund_art_usage"):
            return False
        async with self._lock:
            return await self.db.refund_art_usage(q.charged_day, int(chat_id), int(user_id), scope=q.charged)

    async def refund_music(self, chat_id: int, user_id: int, q: QuotaDecision) -> bool:
        """Give back the one Lyria 4 song `q` charged when generation/editing failed before completing."""
        if not q.charged or not q.charged_day or not hasattr(self.db, "refund_music_usage"):
            return False
        async with self._lock:
            return await self.db.refund_music_usage(q.charged_day, int(chat_id), int(user_id), scope=q.charged)

    async def _check_and_consume_locked(
        self, chat_id: int, user_id: int, kind: str, is_dm: bool, *, skip_cooldown: bool = False, display_name: str = "",
    ) -> QuotaDecision:
        snap = await self.evaluate_quota(chat_id, user_id, is_dm=is_dm)
        day, now = snap.day, snap.now
        silent, custom_stub = snap.silent_on_limit, snap.custom_stub
        strict_hard, dyn_active, tier = snap.strict_hard, snap.dynamic_active, snap.tier
        reason = snap.blocked_reason(kind, skip_cooldown=skip_cooldown)

        if reason == "music_disabled":
            return QuotaDecision(
                allowed=False,
                should_warn=False,
                warning_text="",
                reason="music_disabled",
                tier="owner" if snap.is_owner_unlimited else tier,
                detail="Генерация музыки Lyria 4 отключена в настройках этого чата.",
            )

        if snap.is_owner_unlimited:
            if not strict_hard or is_dm:
                return QuotaDecision(
                    allowed=True, tier="owner",
                    remaining_daily=9999, remaining_5h=9999, remaining_art=9999, remaining_music=9999,
                )
            if kind == "msg":
                if reason == "chat_daily_msg_limit":
                    warn_o = (not silent) and (not snap.warned_chat)
                    if warn_o:
                        await self.db.mark_chat_budget_warned(day, chat_id)
                    return QuotaDecision(
                        allowed=False,
                        should_warn=warn_o,
                        warning_text="" if silent else (custom_stub or "Всё, общий дневной бюджет чата на сегодня выжгли, отдыхаю до завтра"),
                        reason="chat_daily_msg_limit",
                        tier="owner",
                    )
                await self.db.add_chat_budget_used(day, chat_id, delta_msg=1)
                return QuotaDecision(
                    allowed=True, tier="owner",
                    remaining_daily=max(0, snap.chat_msg_cap - (snap.chat_msg_used + 1)) if snap.chat_msg_cap else 9999,
                    remaining_5h=9999, remaining_art=9999, remaining_music=9999,
                )
            if kind == "music":
                if reason == "chat_daily_music_limit":
                    return QuotaDecision(
                        allowed=False,
                        should_warn=False,
                        warning_text="",
                        reason="chat_daily_music_limit",
                        tier="owner",
                        detail=f"исчерпан общий дневной лимит песен Lyria 4 чата ({snap.chat_music_used}/{snap.chat_music_cap})",
                    )
                await self.db.add_chat_budget_used(day, chat_id, delta_music=1)
                return QuotaDecision(
                    allowed=True, tier="owner", remaining_daily=9999, remaining_5h=9999, remaining_art=9999,
                    remaining_music=max(0, snap.chat_music_cap - (snap.chat_music_used + 1)) if snap.chat_music_cap else 9999,
                    charged="chat", charged_day=day,
                )
            if reason == "chat_daily_art_limit":
                return QuotaDecision(
                    allowed=False,
                    should_warn=False,
                    warning_text="",
                    reason="chat_daily_art_limit",
                    tier="owner",
                    detail=f"исчерпан общий дневной лимит картинок чата ({snap.chat_art_used}/{snap.chat_art_cap})",
                )
            await self.db.add_chat_budget_used(day, chat_id, delta_art=1)
            return QuotaDecision(
                allowed=True, tier="owner", remaining_daily=9999, remaining_5h=9999,
                remaining_art=max(0, snap.chat_art_cap - (snap.chat_art_used + 1)) if snap.chat_art_cap else 9999,
                remaining_music=9999, charged="chat", charged_day=day,
            )

        if kind == "msg":
            if reason == "chat_daily_msg_limit":
                warn = (not silent) and (not snap.warned_chat)
                if warn:
                    await self.db.mark_chat_budget_warned(day, chat_id)
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else (custom_stub or "Всё, общий дневной бюджет чата на сегодня выжгли, отдыхаю до завтра"),
                    reason="chat_daily_msg_limit",
                    tier=tier,
                    dynamic_throttled=dyn_active,
                )
            if reason == "user_daily_msg_limit":
                warn = (not silent) and (not snap.warned_msg)
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "msg")
                who_pref = f"{display_name.strip()[:32]}, у тебя " if display_name and display_name.strip() else "У тебя "
                if is_dm:
                    default_daily = f"{who_pref}кончился дневной лимит запросов в ЛС ({snap.msg_used}/{snap.msg_cap}) до 00:00 UTC+5. Лимит в ЛС отдельный — в группах твои лимиты не затронуты"
                else:
                    default_daily = f"{who_pref}кончился личный дневной лимит запросов ({snap.msg_used}/{snap.msg_cap}) до 00:00 UTC+5. Остальных в чате это не касается"
                stub = "" if silent else (custom_stub or default_daily)
                if stub and dyn_active and tier != "free" and not strict_hard:
                    stub += " (сейчас в чате пик активности, включён динамический лимит)"
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text=stub,
                    reason="user_daily_msg_limit",
                    tier=tier,
                    dynamic_throttled=dyn_active,
                )
            if reason == "user_5h_msg_limit":
                warn = (not silent) and (not snap.warned_msg)
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "msg")
                eta_part = ""
                if hasattr(self.db, "oldest_window_usage_ts"):
                    try:
                        oldest_ts = await self.db.oldest_window_usage_ts(chat_id, user_id, now - 5 * 3600, "msg")
                        if oldest_ts:
                            unlock_ts = oldest_ts + 5 * 3600
                            rem_min = max(1, math.ceil((unlock_ts - now) / 60.0))
                            unlock_str = datetime.fromtimestamp(unlock_ts, TZ_LOCAL).strftime("%H:%M")
                            if rem_min >= 60:
                                hrs, mins = divmod(rem_min, 60)
                                dur = f"{hrs}ч {mins}м" if mins else f"{hrs}ч"
                            else:
                                dur = f"{rem_min} мин"
                            eta_part = f" — обновится примерно через {dur} (около {unlock_str} UTC+5)"
                    except Exception:
                        pass
                who_pref = f"{display_name.strip()[:32]}, притормози немного: у тебя " if display_name and display_name.strip() else "Притормози немного: у тебя "
                if is_dm:
                    default_5h = f"{who_pref}выбит 5-часовой лимит запросов в ЛС ({snap.w5h_used}/{snap.w5h_cap}){eta_part}"
                else:
                    default_5h = f"{who_pref}выбит личный 5-часовой лимит запросов ({snap.w5h_used}/{snap.w5h_cap}){eta_part}"
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else (custom_stub or default_5h),
                    reason="user_5h_msg_limit",
                    tier=tier,
                    dynamic_throttled=dyn_active,
                )

            msg_id = await self.db.increment_usage(day, chat_id, user_id, "msg", now)
            if snap.warned_msg:
                await self.db.clear_user_warned(day, chat_id, user_id, "msg")
            return QuotaDecision(
                allowed=True,
                tier=tier,
                dynamic_throttled=dyn_active,
                msg_window_id=msg_id or 0, charged_day=day,
                remaining_daily=max(0, snap.msg_cap - (snap.msg_used + 1)),
                remaining_5h=max(0, snap.w5h_cap - (snap.w5h_used + 1)),
                remaining_art=snap.art_remaining,
                remaining_music=snap.music_remaining,
            )

        if kind == "music":
            if reason == "chat_daily_music_limit":
                warn = (not silent) and (not snap.warned_music)
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "music")
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else f"Общий дневной лимит песен Lyria 4 по чату исчерпан ({snap.chat_music_used}/{snap.chat_music_cap})",
                    reason="chat_daily_music_limit",
                    tier=tier,
                    detail=f"общий дневной лимит песен Lyria 4 по чату исчерпан ({snap.chat_music_used}/{snap.chat_music_cap})",
                )
            if reason == "user_daily_music_limit":
                warn = (not silent) and (not snap.warned_music)
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "music")
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else f"Личный лимит песен Lyria 4 на сегодня исчерпан ({snap.music_used}/{snap.music_cap} — каждому даётся по {snap.music_cap} в день)",
                    reason="user_daily_music_limit",
                    tier=tier,
                    detail=f"личный дневной лимит песен Lyria 4 исчерпан ({snap.music_used}/{snap.music_cap})",
                )
            await self.db.increment_usage(day, chat_id, user_id, "music", now)
            return QuotaDecision(
                allowed=True,
                tier=tier,
                dynamic_throttled=dyn_active,
                remaining_daily=snap.msg_remaining,
                remaining_5h=snap.w5h_remaining,
                remaining_art=snap.art_remaining,
                remaining_music=max(0, snap.music_cap - (snap.music_used + 1)),
                charged="user",
                charged_day=day,
            )

        # kind == "art"
        if reason == "chat_art_cooldown":
            rem = snap.art_cooldown_remaining_sec
            return QuotaDecision(
                allowed=False,
                should_warn=not silent,
                warning_text="" if silent else f"Подожди {rem} сек, кулдаун на рисование в чате ещё тикает",
                reason="chat_art_cooldown",
                tier=tier,
                detail=f"кулдаун на рисование в чате: осталось {rem} сек",
                retry_after=rem,
            )
        if reason == "chat_daily_art_limit":
            warn = (not silent) and (not snap.warned_art)
            if warn:
                await self.db.mark_user_warned(day, chat_id, user_id, "art")
            return QuotaDecision(
                allowed=False,
                should_warn=warn,
                warning_text="" if silent else "Дневной лимит картинок по чату уже всё на сегодня",
                reason="chat_daily_art_limit",
                tier=tier,
                detail=f"общий дневной лимит картинок по чату исчерпан ({snap.chat_art_used}/{snap.chat_art_cap})",
            )
        if reason == "user_daily_art_limit":
            warn = (not silent) and (not snap.warned_art)
            if warn:
                await self.db.mark_user_warned(day, chat_id, user_id, "art")
            return QuotaDecision(
                allowed=False,
                should_warn=warn,
                warning_text="" if silent else "По картинкам у тебя лимит на сегодня кончился, завтра нарисую",
                reason="user_daily_art_limit",
                tier=tier,
                detail=(f"личный дневной лимит картинок исчерпан у этого человека ({snap.art_used}/{snap.art_cap}); "
                        "у остальных участников свои лимиты, этот на них не распространяется"),
            )

        await self.db.increment_usage(day, chat_id, user_id, "art", now)
        return QuotaDecision(
            allowed=True,
            tier=tier,
            dynamic_throttled=dyn_active,
            remaining_daily=snap.msg_remaining,
            remaining_5h=snap.w5h_remaining,
            remaining_art=max(0, snap.art_cap - (snap.art_used + 1)),
            remaining_music=snap.music_remaining,
            charged="user",
            charged_day=day,
        )

    async def format_user_status(self, chat_id: int, user_id: int, display_name: str = "") -> str:
        snap = await self.evaluate_quota(chat_id, user_id)
        if snap.is_owner_unlimited and not snap.is_dm:
            return "Без личных ограничений по сообщениям, картинкам и песням в этом чате"
        if snap.is_owner_unlimited:
            return "Тариф: <b>OWNER</b> (безлимит по сообщениям, картинкам и песням)"
        exp_txt = f" (до {datetime.fromtimestamp(snap.expires_at, TZ_LOCAL).strftime('%d.%m.%Y')})" if snap.expires_at else ""
        src_txt = ""
        if snap.is_dm and snap.tier != "free":
            src_txt = " <i>(из группы)</i>" if snap.tier_source == "group" else " <i>(личный в ЛС)</i>"
        who = f" ({html.escape(display_name)})" if display_name else ""
        head = "<b>Лимиты в ЛС (отдельно от групп)</b>\n" if snap.is_dm else ""
        music_line = (
            f"\n• Песни Lyria (день): <b>{snap.music_used}/{snap.music_cap}</b> (осталось {snap.music_remaining})"
            if snap.allow_music
            else ""
        )
        dyn_line = (
            f"\n⚠️ <i>Динамический лимит активен ({snap.active_users_5h} чел. за 5ч, бюджет {snap.chat_budget_pct}%) — тариф временно сжат до FREE</i>"
            if (snap.dynamic_active and snap.tier != "free")
            else ""
        )
        return (
            f"{head}"
            f"Тариф{who}: <b>{snap.tier.upper()}</b>{src_txt}{exp_txt}\n"
            f"• Сообщения (день): <b>{snap.msg_used}/{snap.msg_cap}</b> (осталось {snap.msg_remaining})\n"
            f"• Сообщения (5ч окно): <b>{snap.w5h_used}/{snap.w5h_cap}</b>\n"
            f"• Картинки (день): <b>{snap.art_used}/{snap.art_cap}</b> (осталось {snap.art_remaining})"
            f"{music_line}"
            f"{dyn_line}"
        )

    async def format_user_status_plain(
        self,
        chat_id: int,
        user_id: int,
        display_name: str = "",
        *,
        include_chat_budget: bool = True,
        hide_owner_label: bool = False,
    ) -> str:
        """Plain-text read-only quota snapshot for LLM tool check_my_quota (safe for all users)."""
        snap = await self.evaluate_quota(chat_id, user_id)
        lines: list[str] = []
        who = f" ({display_name})" if display_name else ""
        if snap.is_owner_unlimited:
            if hide_owner_label:
                lines.append(f"Тариф{who}: без ограничений по сообщениям, картинкам и песням в этом чате")
            else:
                lines.append(f"Тариф{who}: OWNER (безлимит по сообщениям, картинкам и песням в этом чате)")
        else:
            exp_txt = f" (до {datetime.fromtimestamp(snap.expires_at, TZ_LOCAL).strftime('%d.%m.%Y')})" if snap.expires_at else ""
            src_txt = (
                (" [из группы]" if snap.tier_source == "group" else " [личный в ЛС]")
                if (snap.is_dm and snap.tier != "free")
                else ""
            )
            mode_txt = " [отдельный лимит ЛС]" if snap.is_dm else (" [строгий лимит чата]" if snap.strict_hard else "")
            lines.append(f"Тариф{who}: {snap.tier.upper()}{src_txt}{exp_txt}{mode_txt}")
            lines.append(f"• Сообщения (сутки): {snap.msg_used}/{snap.msg_cap} (осталось {snap.msg_remaining})")
            if not snap.strict_hard or snap.w5h_cap != snap.msg_cap:
                lines.append(f"• Сообщения (5ч окно): {snap.w5h_used}/{snap.w5h_cap} (осталось {snap.w5h_remaining})")
            lines.append(f"• Картинки/арты (сутки): {snap.art_used}/{snap.art_cap} (осталось {snap.art_remaining})")
            if snap.allow_music:
                lines.append(f"• Песни Lyria (сутки, отдельный лимит): {snap.music_used}/{snap.music_cap} (осталось {snap.music_remaining})")
            else:
                lines.append("• Песни Lyria: отключены в этом чате")
            if snap.dynamic_active and snap.tier != "free" and not snap.strict_hard:
                lines.append(f"• Динамическое сжатие активно ({snap.active_users_5h} чел./5ч, бюджет {snap.chat_budget_pct}%)")

        if include_chat_budget and not snap.is_dm:
            m_chat_s = f"{snap.chat_msg_used}/{snap.chat_msg_cap} (осталось {snap.chat_msg_remaining})" if snap.chat_msg_cap > 0 else f"{snap.chat_msg_used} (без общего потолка)"
            a_chat_s = f"{snap.chat_art_used}/{snap.chat_art_cap} (осталось {snap.chat_art_remaining})" if snap.chat_art_cap > 0 else f"{snap.chat_art_used} (без общего потолка)"
            mu_chat_s = f"{snap.chat_music_used}/{snap.chat_music_cap} (осталось {snap.chat_music_remaining})" if snap.chat_music_cap > 0 else f"{snap.chat_music_used} (без общего потолка)"
            music_budget_bit = f"; песни Lyria {mu_chat_s}" if snap.allow_music else ""
            lines.append(f"• Общий бюджет чата на сегодня: сообщения {m_chat_s}; арты {a_chat_s}{music_budget_bit}")
            if snap.art_cooldown_sec > 0:
                cd_live = f" (сейчас осталось {snap.art_cooldown_remaining_sec} сек)" if snap.art_cooldown_remaining_sec > 0 else ""
                lines.append(f"• Кулдаун на генерацию арта в чате: {snap.art_cooldown_sec} сек{cd_live}")
        return "\n".join(lines)

    async def get_chat_quota_summary(self, chat_id: int) -> dict[str, Any]:
        """Structured read-only chat quota summary derived from evaluate_quota() + live TIER_SPECS."""
        snap = await self.evaluate_quota(chat_id, 0)
        tiers_out: dict[str, Any] = {}
        for k in TIER_ORDER:
            sp = TIER_SPECS[k]
            tiers_out[k] = {
                "label": sp["label"],
                "msg_mult": sp["msg_mult"],
                "art_mult": sp["art_mult"],
                "music_mult": sp["music_mult"],
                "daily_msg": snap.base_msg if snap.strict_hard else snap.base_msg * int(sp["msg_mult"]),
                "daily_art": snap.base_art if snap.strict_hard else snap.base_art * int(sp["art_mult"]),
                "daily_music": snap.base_music if snap.strict_hard else snap.base_music * int(sp["music_mult"]),
            }
        return {
            "day": snap.day,
            "chat_id": int(chat_id),
            "is_dm": snap.is_dm,
            "strict_hard_limits": snap.strict_hard,
            "dynamic_active": snap.dynamic_active,
            "active_users_5h": snap.active_users_5h,
            "budget_pct": snap.chat_budget_pct,
            "art_cooldown_sec": snap.art_cooldown_sec,
            "art_cooldown_remaining_sec": snap.art_cooldown_remaining_sec,
            "chat_budget": {
                "msg": {"used": snap.chat_msg_used, "cap": snap.chat_msg_cap, "remaining": snap.chat_msg_remaining if snap.chat_msg_cap > 0 else None},
                "art": {"used": snap.chat_art_used, "cap": snap.chat_art_cap, "remaining": snap.chat_art_remaining if snap.chat_art_cap > 0 else None},
                "music": (
                    {"used": snap.chat_music_used, "cap": snap.chat_music_cap, "remaining": snap.chat_music_remaining if snap.chat_music_cap > 0 else None}
                    if snap.allow_music
                    else {"enabled": False}
                ),
            },
            "base_free": {"msg": snap.base_msg, "art": snap.base_art, "music": snap.base_music},
            "tiers": tiers_out,
        }

    async def get_chat_quota_roster(
        self,
        chat_id: int,
        *,
        cursor: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Paginated public group quota roster (open to all group members; excludes OWNER/payments/other DMs/custom_note)."""
        cid = int(chat_id)
        chat = await self.db.get_chat(cid) or {}
        if cid > 0 or str(chat.get("chat_type") or "") == "dm":
            return {"error": "roster_group_only"}
        day = today_str()
        now = time.time()
        page_size = max(1, min(40, int(limit or 20)))
        offset = 0
        if cursor:
            raw_cur = str(cursor).strip()
            if not raw_cur.startswith("r:") or not raw_cur[2:].isdecimal():
                return {"error": "invalid_cursor"}
            offset = int(raw_cur[2:])

        cb = await self.db.get_chat_budget_daily(day, cid)
        dyn_state = await self.is_dynamic_throttle_active(chat, day, now)
        limit_owner = bool(chat.get("limit_owner"))

        candidates: dict[int, dict[str, str]] = {}
        try:
            for r in await self.db.get_top_daily_users(day, cid, limit=250):
                uid = int(r.get("user_id") or 0)
                if uid > 0:
                    candidates[uid] = {
                        "name": str(r.get("name") or uid),
                        "username": str(r.get("username") or "").lstrip("@"),
                    }
        except Exception:
            pass
        if hasattr(self.db, "list_subscriptions"):
            try:
                for s in await self.db.list_subscriptions(cid):
                    uid = int(s.get("user_id") or 0)
                    if uid <= 0:
                        continue
                    cur_info = candidates.get(uid) or {}
                    nm = cur_info.get("name") or str(s.get("display_name") or "").strip() or (
                        f"@{s['username']}" if s.get("username") else str(uid)
                    )
                    un = cur_info.get("username") or str(s.get("username") or "").lstrip("@")
                    candidates[uid] = {"name": nm, "username": un}
            except Exception:
                pass

        items: list[dict[str, Any]] = []
        for uid, info in candidates.items():
            if uid == self.owner_id and not limit_owner:
                # Never leak OWNER privilege or identity in the public group roster.
                continue
            snap = await self.evaluate_quota(cid, uid, is_dm=False, now=now, day=day, chat=chat, cb=cb, dyn_state=dyn_state)
            entry: dict[str, Any] = {
                "user_id": uid,
                "name": info["name"],
                "username": info["username"],
                "tier": snap.tier,
                "effective_tier": snap.effective_tier,
                "msg": {"used": snap.msg_used, "cap": snap.msg_cap, "remaining": snap.msg_remaining},
                "window_5h": {"used": snap.w5h_used, "cap": snap.w5h_cap, "remaining": snap.w5h_remaining},
                "art": {"used": snap.art_used, "cap": snap.art_cap, "remaining": snap.art_remaining},
                "music": (
                    {"used": snap.music_used, "cap": snap.music_cap, "remaining": snap.music_remaining}
                    if snap.allow_music
                    else {"enabled": False}
                ),
            }
            if snap.expires_at:
                entry["expires_date"] = datetime.fromtimestamp(snap.expires_at, TZ_LOCAL).strftime("%Y-%m-%d")
            items.append(entry)

        items.sort(
            key=lambda it: (
                0 if it["tier"] != "free" else 1,
                -int(it["msg"]["used"]),
                -int(it["art"]["used"]),
                int(it["user_id"]),
            )
        )
        total = len(items)
        page = items[offset : offset + page_size]
        next_cursor = f"r:{offset + page_size}" if (offset + page_size) < total else ""
        summary = await self.get_chat_quota_summary(cid)
        return {
            "day": day,
            "chat_id": cid,
            "total": total,
            "offset": offset,
            "next_cursor": next_cursor,
            "chat_budget": summary["chat_budget"],
            "dynamic_active": summary["dynamic_active"],
            "active_users_5h": summary["active_users_5h"],
            "budget_pct": summary["budget_pct"],
            "strict_hard_limits": summary["strict_hard_limits"],
            "items": page,
        }

    async def peek_music_remaining(self, chat_id: int, user_id: int) -> tuple[int, int, str]:
        """Read-only pre-flight peek of remaining daily Lyria 4 song quota for (chat_id, user_id)."""
        try:
            snap = await self.evaluate_quota(chat_id, user_id)
            if not snap.allow_music:
                return 0, 0, "генерация песен Lyria 4 отключена в этом чате"
            if snap.is_owner_unlimited:
                if snap.strict_hard and snap.chat_music_cap > 0 and snap.chat_music_remaining <= 0:
                    return 0, snap.chat_music_cap, "исчерпан общий дневной лимит песен Lyria 4 чата"
                return snap.chat_music_remaining, snap.chat_music_cap or 9999, ""
            if not snap.is_dm and snap.chat_music_cap > 0 and snap.chat_music_remaining <= 0:
                return 0, snap.chat_music_cap, "исчерпан общий дневной лимит песен Lyria 4 чата"
            if snap.music_remaining <= 0:
                return 0, snap.music_cap, f"исчерпан лимит песен Lyria 4 участника ({snap.music_used}/{snap.music_cap})"
            eff_rem = min(snap.music_remaining, snap.chat_music_remaining) if (not snap.is_dm and snap.chat_music_cap > 0) else snap.music_remaining
            return eff_rem, snap.music_cap, ""
        except Exception:
            return 9999, 9999, ""

    async def peek_art_remaining(self, chat_id: int, user_id: int) -> tuple[int, int, str]:
        """Read-only pre-flight peek of remaining daily art quota for (chat_id, user_id).
        Returns (remaining, effective_cap, reason_if_zero). Never mutates counters."""
        try:
            snap = await self.evaluate_quota(chat_id, user_id)
            if snap.is_owner_unlimited:
                if snap.strict_hard and snap.chat_art_cap > 0 and snap.chat_art_remaining <= 0:
                    return 0, snap.chat_art_cap, "исчерпан общий дневной лимит артов чата"
                return snap.chat_art_remaining, snap.chat_art_cap or 9999, ""
            if not snap.is_dm and snap.chat_art_cap > 0 and snap.chat_art_remaining <= 0:
                return 0, snap.chat_art_cap, "исчерпан общий дневной лимит артов чата"
            if snap.art_remaining <= 0:
                return 0, snap.art_cap, f"исчерпан лимит артов участника ({snap.art_used}/{snap.art_cap})"
            eff_rem = min(snap.art_remaining, snap.chat_art_remaining) if (not snap.is_dm and snap.chat_art_cap > 0) else snap.art_remaining
            return eff_rem, snap.art_cap, ""
        except Exception:
            return 9999, 9999, ""

    async def format_compact_quota_hint(self, chat_id: int, user_id: int) -> str:
        """Ultra-compact 1-line quota hint for volatile dynamic_context (~15 tokens)."""
        try:
            snap = await self.evaluate_quota(chat_id, user_id)
            chat_part = ""
            if not snap.is_dm and snap.chat_msg_cap > 0:
                chat_part = (
                    f", СТРОГИЙ бюджет чата {snap.chat_msg_used}/{snap.chat_msg_cap} (ост {snap.chat_msg_remaining})"
                    if snap.strict_hard
                    else f", бюджет чата {snap.chat_msg_used}/{snap.chat_msg_cap}"
                )
            if not snap.is_dm and snap.chat_art_cap > 0:
                if snap.chat_art_remaining == 0:
                    chat_part += f", GPT Image на чат 0/{snap.chat_art_cap} (общий лимит артов чата исчерпан до 00:00 UTC+5, generate_art вернёт отказ)"
                else:
                    chat_part += f", GPT Image на чат осталось {snap.chat_art_remaining}/{snap.chat_art_cap}"
            if snap.is_owner_unlimited:
                # #10151: "despite your unlimited plan", said to the whole group. There only the chat's own numbers count.
                return "OWNER безлимит" if snap.is_dm else chat_part.removeprefix(", ")
            w_part = f", 5ч {snap.w5h_used}/{snap.w5h_cap}" if snap.w5h_cap != snap.msg_cap else ""
            mu_part = f", песни {snap.music_used}/{snap.music_cap}" if snap.allow_music else ""
            u_art_note = (
                "личный лимит артов исчерпан, generate_art вернёт отказ"
                if snap.art_remaining == 0
                else f"личный остаток GPT Image {snap.art_remaining}"
            )
            dm_lbl = " [ЛС, отдельный лимит от групп]" if snap.is_dm else ""
            return (
                f"тариф {snap.tier.upper()}{dm_lbl}, запросов {snap.msg_used}/{snap.msg_cap} (ост {snap.msg_remaining})"
                f"{w_part}. Отдельно арты {snap.art_used}/{snap.art_cap}"
                f" ({u_art_note}){mu_part}{chat_part}"
            )
        except Exception:
            return ""

    async def format_chat_budget_summary(self, chat_id: int) -> str:
        """Compact daily chat-wide quota block appended below /сллимит in group chats."""
        day = today_str()
        chat = await self.db.get_chat(chat_id) or {}
        cb = await self.db.get_chat_budget_daily(day, chat_id)
        raw_m = int(chat.get("daily_msg_limit") or 0)
        raw_a = int(chat.get("daily_art_limit") or 0)
        raw_mu = int(chat.get("daily_music_limit") or 0)
        m_cap = (raw_m + int(cb.get("extra_msg") or 0)) if raw_m > 0 else 0
        a_cap = (raw_a + int(cb.get("extra_art") or 0)) if raw_a > 0 else 0
        mu_cap = (raw_mu + int(cb.get("extra_music") or 0)) if raw_mu > 0 else 0
        m_used = int(cb.get("msg_used") or 0)
        a_used = int(cb.get("art_used") or 0)
        mu_used = int(cb.get("music_used") or 0)

        if m_cap > 0:
            m_rem = max(0, m_cap - m_used)
            m_tail = f"осталось {m_rem}" if m_rem > 0 else "исчерпан до 00:00 ⚠️"
            m_line = f"• Сообщения: <b>{m_used}/{m_cap}</b> ({m_tail})"
        else:
            m_line = f"• Сообщения: <b>{m_used}</b> (без общего лимита)"

        if a_cap > 0:
            a_rem = max(0, a_cap - a_used)
            a_tail = f"осталось {a_rem}" if a_rem > 0 else "исчерпан до 00:00 ⚠️"
            a_line = f"• Картинки: <b>{a_used}/{a_cap}</b> ({a_tail})"
        else:
            a_line = f"• Картинки: <b>{a_used}</b> (без общего лимита)"

        if int(chat.get("allow_music", 1)):
            if mu_cap > 0:
                mu_rem = max(0, mu_cap - mu_used)
                mu_tail = f"осталось {mu_rem}" if mu_rem > 0 else "исчерпан до 00:00 ⚠️"
                mu_line = f"\n• Песни Lyria: <b>{mu_used}/{mu_cap}</b> ({mu_tail})"
            else:
                mu_line = f"\n• Песни Lyria: <b>{mu_used}</b> (без общего лимита; на юзера: {chat.get('user_daily_music_limit', 1)})"
        else:
            mu_line = ""

        return f"<b>Лимит всего чата (день):</b>\n{m_line}\n{a_line}{mu_line}"

    async def format_chat_limits(self, chat_id: int) -> str:
        day = today_str()
        now = time.time()
        chat = await self.db.get_chat(chat_id) or {}
        cb = await self.db.get_chat_budget_daily(day, chat_id)
        raw_m = int(chat.get("daily_msg_limit") or 0)
        raw_a = int(chat.get("daily_art_limit") or 0)
        raw_mu = int(chat.get("daily_music_limit") or 0)
        m_cap_s = f"{raw_m + cb['extra_msg']}" if raw_m > 0 else "без лимита"
        a_cap_s = f"{raw_a + cb['extra_art']}" if raw_a > 0 else "без лимита"
        mu_cap_s = f"{raw_mu + int(cb.get('extra_music') or 0)}" if raw_mu > 0 else "без лимита"
        dyn_active, act_users, pct = await self.is_dynamic_throttle_active(chat, day, now)
        top_users = await self.db.get_top_daily_users(day, chat_id, limit=10)
        strict_flags = []
        if chat.get("strict_hard_limits"):
            strict_flags.append("жёсткие лимиты")
        if int(chat.get("max_burst_override") or 0) > 0:
            strict_flags.append(f"макс. {int(chat['max_burst_override'])} сообщ./ответ")
        if chat.get("silent_on_limit"):
            strict_flags.append("молча при лимите")
        if not chat.get("allow_progress_updates", 1):
            strict_flags.append("без пром. статусов")
        if not chat.get("allow_spontaneous") and not chat.get("allow_proactive") and not chat.get("allow_deletion_react"):
            strict_flags.append("без инициативы")
        if chat.get("limit_owner"):
            strict_flags.append("лимит и на Embro")
        lines = [
            f"<b>Бюджет чата за {day}:</b>",
            f"• Сообщения: <b>{cb['msg_used']}</b> / {m_cap_s} (на юзера/бота: {chat.get('user_daily_msg_limit', 10)})",
            f"• Картинки: <b>{cb['art_used']}</b> / {a_cap_s} (на юзера: {chat.get('user_daily_art_limit', 2)}, кулдаун: {chat.get('art_cooldown_sec', 30)}с)",
            f"• Песни Lyria: <b>{int(cb.get('music_used') or 0)}</b> / {mu_cap_s} (на юзера: {chat.get('user_daily_music_limit', 1)}{'' if int(chat.get('allow_music', 1)) else ', ВЫКЛ'})",
            f"• Динамический лимит: <b>{'АКТИВЕН ⚠️' if dyn_active else 'спокойно ✅'}</b> ({act_users} чел. за 5ч, бюджет {pct}%)",
        ]
        if strict_flags:
            lines.append(f"• Режим чата: <b>{', '.join(strict_flags)}</b>")
        if top_users:
            lines.append("\n<b>Активность сегодня:</b>")
            for u in top_users:
                mu_u = int(u.get("music_used") or 0)
                mu_bit = f", {mu_u} песн." if mu_u > 0 else ""
                lines.append(
                    f"• {html.escape(str(u['name']))} [{html.escape(str(u['tier']).upper())}]: "
                    f"{u['msg_used']} сообщ., {u['art_used']} арт.{mu_bit}"
                )
        return "\n".join(lines)

    async def get_chat_activity_rows(self, chat_id: int) -> dict[str, Any]:
        day = today_str()
        now = time.time()
        chat = await self.db.get_chat(chat_id)
        cb = await self.db.get_chat_budget_daily(day, chat_id)
        dyn_active, act_users, pct = await self.is_dynamic_throttle_active(chat, day, now)
        rows = await self.db.get_top_daily_users(day, chat_id, limit=50)
        out = []
        limit_owner = bool((chat or {}).get("limit_owner"))
        for r in rows:
            uid_r = int(r["user_id"])
            eff_tier, eff_bm, eff_ba, _ = await self.get_effective_tier(
                chat_id, uid_r, ignore_owner=(uid_r == self.owner_id and limit_owner)
            )
            eff_bmu = await self.get_user_bonus_music(
                chat_id, uid_r, ignore_owner=(uid_r == self.owner_id and limit_owner)
            )
            d_cap, _, a_cap = self.compute_user_caps(
                chat, eff_tier, eff_bm, eff_ba, dyn_active
            )
            mu_cap = self.compute_user_music_cap(chat, eff_tier, eff_bmu, dyn_active)
            mu_used = int(r.get("music_used") or 0)
            rem = max(0, d_cap - int(r["msg_used"]))
            out.append({
                "user_id": r["user_id"],
                "name": r["name"],
                "username": r["username"],
                "tier": eff_tier,
                "msg_used": r["msg_used"],
                "art_used": r["art_used"],
                "music_used": mu_used,
                "bonus_msg": eff_bm,
                "bonus_art": eff_ba,
                "bonus_music": eff_bmu,
                "total_available": d_cap,
                "remaining": rem,
                "art_available": a_cap,
                "music_available": mu_cap,
                "music_remaining": max(0, mu_cap - mu_used),
                "status": "В ЛИМИТЕ" if rem > 0 else "ИСЧЕРПАН",
            })
        return {
            "day": day,
            "chat_budget": cb,
            "dynamic_active": dyn_active,
            "active_users_5h": act_users,
            "budget_pct": pct,
            "users": out,
        }
