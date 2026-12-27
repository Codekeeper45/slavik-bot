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

    async def is_user_quota_exhausted(self, chat_id: int, user_id: int, *, is_dm: bool = False) -> tuple[bool, str]:
        """Read-only check whether a user's personal request quota (5h or daily) or chat daily quota is exhausted.
        Used to stop `context_ai` from bypassing a user's active rate limit right after `direct` blocked them."""
        if not user_id:
            return False, ""
        chat = await self.db.get_chat(chat_id)
        limit_owner = bool((chat or {}).get("limit_owner"))
        if user_id == self.owner_id and not limit_owner:
            if bool((chat or {}).get("strict_hard_limits")) and not is_dm:
                day = today_str()
                cb = await self.db.get_chat_budget_daily(day, chat_id)
                raw_cm = int((chat or {}).get("daily_msg_limit") or 0)
                cap_cm = (raw_cm + int(cb.get("extra_msg") or 0)) if raw_cm > 0 else 0
                if cap_cm > 0 and int(cb.get("msg_used") or 0) >= cap_cm:
                    return True, "chat_daily_msg_limit"
            return False, ""
        day = today_str()
        now = time.time()
        tier, bonus_msg, bonus_art, _ = await self.get_effective_tier(
            chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
        )
        dyn_active, _, _ = await self.is_dynamic_throttle_active(chat, day, now)
        user_daily_cap, user_5h_cap, _ = self.compute_user_caps(
            chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=(is_dm or int(chat_id) > 0)
        )
        usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
        w5h_msg = await self.db.count_window_usage(chat_id, user_id, now - 5 * 3600, "msg")
        cb = await self.db.get_chat_budget_daily(day, chat_id)
        raw_chat_msg = int((chat or {}).get("daily_msg_limit") or 0)
        chat_msg_cap = (raw_chat_msg + int(cb.get("extra_msg") or 0)) if raw_chat_msg > 0 else 0
        if not is_dm and chat_msg_cap > 0 and int(cb.get("msg_used") or 0) >= chat_msg_cap:
            return True, "chat_daily_msg_limit"
        if int(usage.get("msg_used") or 0) >= user_daily_cap:
            return True, "user_daily_msg_limit"
        if w5h_msg >= user_5h_cap:
            return True, "user_5h_msg_limit"
        return False, ""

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
        day = today_str()
        now = time.time()
        chat = await self.db.get_chat(chat_id)
        strict_hard = bool((chat or {}).get("strict_hard_limits"))
        limit_owner = bool((chat or {}).get("limit_owner"))
        silent = bool((chat or {}).get("silent_on_limit"))

        if kind == "music" and not int((chat or {}).get("allow_music", 1)):
            return QuotaDecision(
                allowed=False,
                should_warn=False,
                warning_text="",
                reason="music_disabled",
                tier="owner" if (user_id == self.owner_id and not limit_owner) else "free",
                detail="Генерация музыки Lyria 4 отключена в настройках этого чата.",
            )

        if user_id == self.owner_id and not limit_owner:
            if not strict_hard or is_dm:
                return QuotaDecision(
                    allowed=True, tier="owner",
                    remaining_daily=9999, remaining_5h=9999, remaining_art=9999, remaining_music=9999,
                )
            # Strict-chat budget accounting even for owner: never exceed chat's hard daily cap!
            cb_o = await self.db.get_chat_budget_daily(day, chat_id)
            if kind == "msg":
                raw_cm = int((chat or {}).get("daily_msg_limit") or 0)
                cap_cm = (raw_cm + int(cb_o["extra_msg"])) if raw_cm > 0 else 0
                if cap_cm > 0 and cb_o["msg_used"] >= cap_cm:
                    warn_o = (not silent) and (not bool(cb_o.get("warned_chat", 0)))
                    if warn_o:
                        await self.db.mark_chat_budget_warned(day, chat_id)
                    custom_stub_o = ((chat or {}).get("limit_stub_text") or "").strip()
                    return QuotaDecision(
                        allowed=False,
                        should_warn=warn_o,
                        warning_text="" if silent else (custom_stub_o or "Всё, общий дневной бюджет чата на сегодня выжгли, отдыхаю до завтра"),
                        reason="chat_daily_msg_limit",
                        tier="owner",
                    )
                await self.db.add_chat_budget_used(day, chat_id, delta_msg=1)
                return QuotaDecision(allowed=True, tier="owner", remaining_daily=max(0, cap_cm - (cb_o["msg_used"] + 1)) if cap_cm else 9999, remaining_5h=9999, remaining_art=9999, remaining_music=9999)
            if kind == "music":
                raw_cmu = int((chat or {}).get("daily_music_limit") or 0)
                cap_cmu = (raw_cmu + int(cb_o.get("extra_music") or 0)) if raw_cmu > 0 else 0
                mu_used_o = int(cb_o.get("music_used") or 0)
                if cap_cmu > 0 and mu_used_o >= cap_cmu:
                    return QuotaDecision(
                        allowed=False,
                        should_warn=False,
                        warning_text="",
                        reason="chat_daily_music_limit",
                        tier="owner",
                        detail=f"исчерпан общий дневной лимит песен Lyria 4 чата ({mu_used_o}/{cap_cmu})",
                    )
                await self.db.add_chat_budget_used(day, chat_id, delta_music=1)
                return QuotaDecision(
                    allowed=True, tier="owner", remaining_daily=9999, remaining_5h=9999, remaining_art=9999,
                    remaining_music=max(0, cap_cmu - (mu_used_o + 1)) if cap_cmu else 9999,
                    charged="chat", charged_day=day,
                )
            raw_ca = int((chat or {}).get("daily_art_limit") or 0)
            cap_ca = (raw_ca + int(cb_o["extra_art"])) if raw_ca > 0 else 0
            if cap_ca > 0 and cb_o["art_used"] >= cap_ca:
                return QuotaDecision(
                    allowed=False,
                    should_warn=False,
                    warning_text="",
                    reason="chat_daily_art_limit",
                    tier="owner",
                    detail=f"исчерпан общий дневной лимит картинок чата ({cb_o['art_used']}/{cap_ca})",
                )
            await self.db.add_chat_budget_used(day, chat_id, delta_art=1)
            return QuotaDecision(allowed=True, tier="owner", remaining_daily=9999, remaining_5h=9999, remaining_art=max(0, cap_ca - (cb_o["art_used"] + 1)) if cap_ca else 9999,
                                 remaining_music=9999, charged="chat", charged_day=day)

        tier, bonus_msg, bonus_art, _ = await self.get_effective_tier(
            chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
        )
        bonus_music = await self.get_user_bonus_music(
            chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
        )
        dyn_active, _, _ = await self.is_dynamic_throttle_active(chat, day, now)
        user_daily_cap, user_5h_cap, user_art_cap = self.compute_user_caps(
            chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=is_dm
        )
        user_music_cap = self.compute_user_music_cap(chat, tier, bonus_music, dyn_active)

        usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
        w5h_msg = await self.db.count_window_usage(chat_id, user_id, now - 5 * 3600, "msg")
        cb = await self.db.get_chat_budget_daily(day, chat_id)

        raw_chat_msg = int((chat or {}).get("daily_msg_limit") or 0)
        raw_chat_art = int((chat or {}).get("daily_art_limit") or 0)
        raw_chat_music = int((chat or {}).get("daily_music_limit") or 0)
        chat_msg_cap = (raw_chat_msg + int(cb["extra_msg"])) if raw_chat_msg > 0 else 0
        chat_art_cap = (raw_chat_art + int(cb["extra_art"])) if raw_chat_art > 0 else 0
        chat_music_cap = (raw_chat_music + int(cb.get("extra_music") or 0)) if raw_chat_music > 0 else 0
        custom_stub = ((chat or {}).get("limit_stub_text") or "").strip()

        if kind == "msg":
            if not is_dm and chat_msg_cap > 0 and cb["msg_used"] >= chat_msg_cap:
                # Announce chat-wide exhaustion at most ONCE per chat per day (never when silent_on_limit=1)
                warn = (not silent) and (not bool(cb.get("warned_chat", 0)))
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
            if usage["msg_used"] >= user_daily_cap:
                warn = (not silent) and (not bool(usage["warned_msg"]))
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "msg")
                who_pref = f"{display_name.strip()[:32]}, у тебя " if display_name and display_name.strip() else "У тебя "
                if is_dm:
                    default_daily = f"{who_pref}кончился дневной лимит запросов в ЛС ({usage['msg_used']}/{user_daily_cap}) до 00:00 UTC+5. Лимит в ЛС отдельный — в группах твои лимиты не затронуты"
                else:
                    default_daily = f"{who_pref}кончился личный дневной лимит запросов ({usage['msg_used']}/{user_daily_cap}) до 00:00 UTC+5. Остальных в чате это не касается"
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
            if w5h_msg >= user_5h_cap:
                warn = (not silent) and (not bool(usage["warned_msg"]))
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
                    default_5h = f"{who_pref}выбит 5-часовой лимит запросов в ЛС ({w5h_msg}/{user_5h_cap}){eta_part}"
                else:
                    default_5h = f"{who_pref}выбит личный 5-часовой лимит запросов ({w5h_msg}/{user_5h_cap}){eta_part}"
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else (custom_stub or default_5h),
                    reason="user_5h_msg_limit",
                    tier=tier,
                    dynamic_throttled=dyn_active,
                )

            msg_id = await self.db.increment_usage(day, chat_id, user_id, "msg", now)
            if usage.get("warned_msg"):
                # The 5h window freed up again: re-arm the one-time warning for the next exhaustion
                await self.db.clear_user_warned(day, chat_id, user_id, "msg")
            return QuotaDecision(
                allowed=True,
                tier=tier,
                dynamic_throttled=dyn_active,
                msg_window_id=msg_id or 0, charged_day=day,
                remaining_daily=max(0, user_daily_cap - (usage["msg_used"] + 1)),
                remaining_5h=max(0, user_5h_cap - (w5h_msg + 1)),
                remaining_art=max(0, user_art_cap - usage["art_used"]),
                remaining_music=max(0, user_music_cap - int(usage.get("music_used") or 0)),
            )

        if kind == "music":
            mu_chat_used = int(cb.get("music_used") or 0)
            mu_user_used = int(usage.get("music_used") or 0)
            if not is_dm and chat_music_cap > 0 and mu_chat_used >= chat_music_cap:
                warn = (not silent) and (not bool(usage.get("warned_music")))
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "music")
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else f"Общий дневной лимит песен Lyria 4 по чату исчерпан ({mu_chat_used}/{chat_music_cap})",
                    reason="chat_daily_music_limit",
                    tier=tier,
                    detail=f"общий дневной лимит песен Lyria 4 по чату исчерпан ({mu_chat_used}/{chat_music_cap})",
                )
            if mu_user_used >= user_music_cap:
                warn = (not silent) and (not bool(usage.get("warned_music")))
                if warn:
                    await self.db.mark_user_warned(day, chat_id, user_id, "music")
                return QuotaDecision(
                    allowed=False,
                    should_warn=warn,
                    warning_text="" if silent else f"Личный лимит песен Lyria 4 на сегодня исчерпан ({mu_user_used}/{user_music_cap} — каждому даётся по {user_music_cap} в день)",
                    reason="user_daily_music_limit",
                    tier=tier,
                    detail=f"личный дневной лимит песен Lyria 4 исчерпан ({mu_user_used}/{user_music_cap})",
                )
            await self.db.increment_usage(day, chat_id, user_id, "music", now)
            return QuotaDecision(
                allowed=True,
                tier=tier,
                dynamic_throttled=dyn_active,
                remaining_daily=max(0, user_daily_cap - usage["msg_used"]),
                remaining_5h=max(0, user_5h_cap - w5h_msg),
                remaining_art=max(0, user_art_cap - usage["art_used"]),
                remaining_music=max(0, user_music_cap - (mu_user_used + 1)),
                charged="user",
                charged_day=day,
            )

        # kind == "art"
        # 1. Per-chat art cooldown check (bypassed for follow-up items inside the SAME turn's multi-art album batch)
        cd_sec = int((chat or {}).get("art_cooldown_sec") or 0)
        if not skip_cooldown and not is_dm and cd_sec > 0 and cb.get("last_art_ts"):
            since_art = now - float(cb["last_art_ts"])
            if since_art < cd_sec:
                rem = max(1, math.ceil(cd_sec - since_art))
                return QuotaDecision(
                    allowed=False,
                    should_warn=not silent,
                    warning_text="" if silent else f"Подожди {rem} сек, кулдаун на рисование в чате ещё тикает",
                    reason="chat_art_cooldown",
                    tier=tier,
                    detail=f"кулдаун на рисование в чате: осталось {rem} сек",
                    retry_after=rem,
                )
        if not is_dm and chat_art_cap > 0 and cb["art_used"] >= chat_art_cap:
            warn = (not silent) and (not bool(usage["warned_art"]))
            if warn:
                await self.db.mark_user_warned(day, chat_id, user_id, "art")
            return QuotaDecision(
                allowed=False,
                should_warn=warn,
                warning_text="" if silent else "Дневной лимит картинок по чату уже всё на сегодня",
                reason="chat_daily_art_limit",
                tier=tier,
                detail=f"общий дневной лимит картинок по чату исчерпан ({cb['art_used']}/{chat_art_cap})",
            )
        if usage["art_used"] >= user_art_cap:
            warn = (not silent) and (not bool(usage["warned_art"]))
            if warn:
                await self.db.mark_user_warned(day, chat_id, user_id, "art")
            return QuotaDecision(
                allowed=False,
                should_warn=warn,
                warning_text="" if silent else "По картинкам у тебя лимит на сегодня кончился, завтра нарисую",
                reason="user_daily_art_limit",
                tier=tier,
                detail=(f"личный дневной лимит картинок исчерпан у этого человека ({usage['art_used']}/{user_art_cap}); "
                        "у остальных участников свои лимиты, этот на них не распространяется"),
            )

        await self.db.increment_usage(day, chat_id, user_id, "art", now)
        return QuotaDecision(
            allowed=True,
            tier=tier,
            dynamic_throttled=dyn_active,
            remaining_daily=max(0, user_daily_cap - usage["msg_used"]),
            remaining_5h=max(0, user_5h_cap - w5h_msg),
            remaining_art=max(0, user_art_cap - (usage["art_used"] + 1)),
            remaining_music=max(0, user_music_cap - int(usage.get("music_used") or 0)),
            charged="user",
            charged_day=day,
        )

    async def format_user_status(self, chat_id: int, user_id: int, display_name: str = "") -> str:
        day = today_str()
        now = time.time()
        chat = await self.db.get_chat(chat_id)
        is_dm_chat = int(chat_id) > 0 or str((chat or {}).get("chat_type") or "") == "dm"
        limit_owner = bool((chat or {}).get("limit_owner"))
        if user_id == self.owner_id and not limit_owner:
            return "Тариф: <b>OWNER</b> (безлимит по сообщениям, картинкам и песням)"
        tier, bonus_msg, bonus_art, exp, tier_src = await self.get_effective_tier_with_source(
            chat_id, user_id, ignore_owner=limit_owner
        )
        bonus_music = await self.get_user_bonus_music(chat_id, user_id, ignore_owner=limit_owner)
        dyn_active, act_users, pct = await self.is_dynamic_throttle_active(chat, day, now)
        d_cap, w_cap, a_cap = self.compute_user_caps(
            chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=is_dm_chat
        )
        mu_cap = self.compute_user_music_cap(chat, tier, bonus_music, dyn_active)
        usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
        mu_used = int(usage.get("music_used") or 0)
        w5h_msg = await self.db.count_window_usage(chat_id, user_id, now - 5 * 3600, "msg")

        exp_txt = ""
        if exp:
            exp_txt = f" (до {datetime.fromtimestamp(exp, TZ_LOCAL).strftime('%d.%m.%Y')})"
        src_txt = ""
        if is_dm_chat and tier != "free":
            src_txt = " <i>(из группы)</i>" if tier_src == "group" else " <i>(личный в ЛС)</i>"
        # Output is sent with parse_mode=html: user-controlled names must be escaped
        who = f" ({html.escape(display_name)})" if display_name else ""
        head = "<b>Лимиты в ЛС (отдельно от групп)</b>\n" if is_dm_chat else ""
        music_line = ""
        if int((chat or {}).get("allow_music", 1)):
            music_line = f"\n• Песни Lyria (день): <b>{mu_used}/{mu_cap}</b> (осталось {max(0, mu_cap - mu_used)})"
        dyn_line = ""
        if dyn_active and tier != "free":
            dyn_line = f"\n⚠️ <i>Динамический лимит активен ({act_users} чел. за 5ч, бюджет {pct}%) — тариф временно сжат до FREE</i>"
        return (
            f"{head}"
            f"Тариф{who}: <b>{tier.upper()}</b>{src_txt}{exp_txt}\n"
            f"• Сообщения (день): <b>{usage['msg_used']}/{d_cap}</b> (осталось {max(0, d_cap - usage['msg_used'])})\n"
            f"• Сообщения (5ч окно): <b>{w5h_msg}/{w_cap}</b>\n"
            f"• Картинки (день): <b>{usage['art_used']}/{a_cap}</b> (осталось {max(0, a_cap - usage['art_used'])})"
            f"{music_line}"
            f"{dyn_line}"
        )

    async def format_user_status_plain(
        self, chat_id: int, user_id: int, display_name: str = "", *, include_chat_budget: bool = True
    ) -> str:
        """Plain-text read-only quota snapshot for LLM tool check_my_quota (safe for all users)."""
        day = today_str()
        now = time.time()
        chat = await self.db.get_chat(chat_id) or {}
        is_dm_chat = int(chat_id) > 0 or str(chat.get("chat_type") or "") == "dm"
        limit_owner = bool(chat.get("limit_owner"))
        strict_hard = (not is_dm_chat) and bool(chat.get("strict_hard_limits"))
        allow_music = bool(int(chat.get("allow_music", 1)))
        cb = await self.db.get_chat_budget_daily(day, chat_id)
        raw_cm = int(chat.get("daily_msg_limit") or 0)
        raw_ca = int(chat.get("daily_art_limit") or 0)
        raw_cmu = int(chat.get("daily_music_limit") or 0)
        cm_cap = (raw_cm + int(cb.get("extra_msg") or 0)) if raw_cm > 0 else 0
        ca_cap = (raw_ca + int(cb.get("extra_art") or 0)) if raw_ca > 0 else 0
        cmu_cap = (raw_cmu + int(cb.get("extra_music") or 0)) if raw_cmu > 0 else 0

        lines: list[str] = []
        who = f" ({display_name})" if display_name else ""
        if user_id == self.owner_id and not limit_owner:
            lines.append(f"Тариф{who}: OWNER (безлимит по сообщениям, картинкам и песням в этом чате)")
        else:
            tier, bonus_msg, bonus_art, exp, tier_src = await self.get_effective_tier_with_source(
                chat_id, user_id, ignore_owner=limit_owner
            )
            bonus_music = await self.get_user_bonus_music(chat_id, user_id, ignore_owner=limit_owner)
            dyn_active, act_users, pct = await self.is_dynamic_throttle_active(chat, day, now)
            d_cap, w_cap, a_cap = self.compute_user_caps(
                chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=is_dm_chat
            )
            mu_cap = self.compute_user_music_cap(chat, tier, bonus_music, dyn_active)
            usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
            mu_used = int(usage.get("music_used") or 0)
            w5h_msg = await self.db.count_window_usage(chat_id, user_id, now - 5 * 3600, "msg")
            exp_txt = f" (до {datetime.fromtimestamp(exp, TZ_LOCAL).strftime('%d.%m.%Y')})" if exp else ""
            src_txt = (" [из группы]" if tier_src == "group" else " [личный в ЛС]") if (is_dm_chat and tier != "free") else ""
            mode_txt = " [отдельный лимит ЛС]" if is_dm_chat else (" [строгий лимит чата]" if strict_hard else "")
            lines.append(f"Тариф{who}: {tier.upper()}{src_txt}{exp_txt}{mode_txt}")
            lines.append(f"• Сообщения (сутки): {usage['msg_used']}/{d_cap} (осталось {max(0, d_cap - usage['msg_used'])})")
            if not strict_hard or w_cap != d_cap:
                lines.append(f"• Сообщения (5ч окно): {w5h_msg}/{w_cap} (осталось {max(0, w_cap - w5h_msg)})")
            lines.append(f"• Картинки/арты (сутки): {usage['art_used']}/{a_cap} (осталось {max(0, a_cap - usage['art_used'])})")
            if allow_music:
                lines.append(f"• Песни Lyria (сутки, отдельный лимит): {mu_used}/{mu_cap} (осталось {max(0, mu_cap - mu_used)})")
            else:
                lines.append("• Песни Lyria: отключены в этом чате")
            if dyn_active and tier != "free" and not strict_hard:
                lines.append(f"• Динамическое сжатие активно ({act_users} чел./5ч, бюджет {pct}%)")

        if include_chat_budget and not is_dm_chat:
            m_chat_s = f"{cb['msg_used']}/{cm_cap} (осталось {max(0, cm_cap - cb['msg_used'])})" if cm_cap > 0 else f"{cb['msg_used']} (без общего потолка)"
            a_chat_s = f"{cb['art_used']}/{ca_cap} (осталось {max(0, ca_cap - cb['art_used'])})" if ca_cap > 0 else f"{cb['art_used']} (без общего потолка)"
            mu_cb_used = int(cb.get("music_used") or 0)
            mu_chat_s = f"{mu_cb_used}/{cmu_cap} (осталось {max(0, cmu_cap - mu_cb_used)})" if cmu_cap > 0 else f"{mu_cb_used} (без общего потолка)"
            music_budget_bit = f"; песни Lyria {mu_chat_s}" if allow_music else ""
            lines.append(f"• Общий бюджет чата на сегодня: сообщения {m_chat_s}; арты {a_chat_s}{music_budget_bit}")
            cd_sec = int(chat.get("art_cooldown_sec") or 0)
            if cd_sec > 0:
                lines.append(f"• Кулдаун на генерацию арта в чате: {cd_sec} сек")
        return "\n".join(lines)

    async def peek_music_remaining(self, chat_id: int, user_id: int) -> tuple[int, int, str]:
        """Read-only pre-flight peek of remaining daily Lyria 4 song quota for (chat_id, user_id)."""
        try:
            day = today_str()
            now = time.time()
            chat = await self.db.get_chat(chat_id) or {}
            if not int(chat.get("allow_music", 1)):
                return 0, 0, "генерация песен Lyria 4 отключена в этом чате"
            limit_owner = bool(chat.get("limit_owner"))
            strict_hard = bool(chat.get("strict_hard_limits"))
            cb = await self.db.get_chat_budget_daily(day, chat_id)
            raw_cmu = int(chat.get("daily_music_limit") or 0)
            chat_mu_cap = (raw_cmu + int(cb.get("extra_music") or 0)) if raw_cmu > 0 else 0
            chat_rem = max(0, chat_mu_cap - int(cb.get("music_used") or 0)) if chat_mu_cap > 0 else 9999
            if user_id == self.owner_id and not limit_owner:
                if strict_hard and chat_mu_cap > 0 and chat_rem <= 0:
                    return 0, chat_mu_cap, "исчерпан общий дневной лимит песен Lyria 4 чата"
                return chat_rem, chat_mu_cap or 9999, ""
            tier, _, _, _ = await self.get_effective_tier(
                chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
            )
            bonus_music = await self.get_user_bonus_music(
                chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
            )
            dyn_active, _, _ = await self.is_dynamic_throttle_active(chat, day, now)
            user_mu_cap = self.compute_user_music_cap(chat, tier, bonus_music, dyn_active)
            usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
            mu_used = int(usage.get("music_used") or 0)
            user_rem = max(0, user_mu_cap - mu_used)
            if chat_mu_cap > 0 and chat_rem <= 0:
                return 0, chat_mu_cap, "исчерпан общий дневной лимит песен Lyria 4 чата"
            if user_rem <= 0:
                return 0, user_mu_cap, f"исчерпан лимит песен Lyria 4 участника ({mu_used}/{user_mu_cap})"
            eff_rem = min(user_rem, chat_rem) if chat_mu_cap > 0 else user_rem
            return eff_rem, user_mu_cap, ""
        except Exception:
            return 9999, 9999, ""

    async def peek_art_remaining(self, chat_id: int, user_id: int) -> tuple[int, int, str]:
        """Read-only pre-flight peek of remaining daily art quota for (chat_id, user_id).
        Returns (remaining, effective_cap, reason_if_zero). Never mutates counters."""
        try:
            day = today_str()
            now = time.time()
            chat = await self.db.get_chat(chat_id) or {}
            limit_owner = bool(chat.get("limit_owner"))
            strict_hard = bool(chat.get("strict_hard_limits"))
            cb = await self.db.get_chat_budget_daily(day, chat_id)
            raw_ca = int(chat.get("daily_art_limit") or 0)
            chat_art_cap = (raw_ca + int(cb.get("extra_art") or 0)) if raw_ca > 0 else 0
            chat_rem = max(0, chat_art_cap - int(cb.get("art_used") or 0)) if chat_art_cap > 0 else 9999
            if user_id == self.owner_id and not limit_owner:
                if strict_hard and chat_art_cap > 0 and chat_rem <= 0:
                    return 0, chat_art_cap, "исчерпан общий дневной лимит артов чата"
                return chat_rem, chat_art_cap or 9999, ""
            tier, bonus_msg, bonus_art, _ = await self.get_effective_tier(
                chat_id, user_id, ignore_owner=(user_id == self.owner_id and limit_owner)
            )
            dyn_active, _, _ = await self.is_dynamic_throttle_active(chat, day, now)
            _, _, user_art_cap = self.compute_user_caps(
                chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=(int(chat_id) > 0)
            )
            usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
            user_rem = max(0, user_art_cap - int(usage.get("art_used") or 0))
            if chat_art_cap > 0 and chat_rem <= 0:
                return 0, chat_art_cap, "исчерпан общий дневной лимит артов чата"
            if user_rem <= 0:
                return 0, user_art_cap, f"исчерпан лимит артов участника ({usage.get('art_used', 0)}/{user_art_cap})"
            eff_rem = min(user_rem, chat_rem) if chat_art_cap > 0 else user_rem
            return eff_rem, user_art_cap, ""
        except Exception:
            return 9999, 9999, ""

    async def format_compact_quota_hint(self, chat_id: int, user_id: int) -> str:
        """Ultra-compact 1-line quota hint for volatile dynamic_context (~15 tokens)."""
        try:
            day = today_str()
            now = time.time()
            chat = await self.db.get_chat(chat_id) or {}
            is_dm_chat = int(chat_id) > 0 or str(chat.get("chat_type") or "") == "dm"
            limit_owner = bool(chat.get("limit_owner"))
            strict_hard = (not is_dm_chat) and bool(chat.get("strict_hard_limits"))
            cb = await self.db.get_chat_budget_daily(day, chat_id)
            raw_cm = 0 if is_dm_chat else int(chat.get("daily_msg_limit") or 0)
            cm_cap = (raw_cm + int(cb.get("extra_msg") or 0)) if raw_cm > 0 else 0
            if cm_cap > 0:
                cm_rem = max(0, cm_cap - int(cb.get("msg_used") or 0))
                chat_part = (
                    f", СТРОГИЙ бюджет чата {cb['msg_used']}/{cm_cap} (ост {cm_rem}, экономь сообщения!)"
                    if strict_hard
                    else f", бюджет чата {cb['msg_used']}/{cm_cap}"
                )
            else:
                chat_part = ""
            ca = 0 if is_dm_chat else int(chat.get("daily_art_limit") or 0)
            if ca > 0:
                ca += int(cb.get("extra_art") or 0)
                ca_rem = max(0, ca - int(cb.get("art_used") or 0))
                if ca_rem == 0:
                    chat_part += f", GPT Image на чат 0/{ca} (ОБЩИЙ ЛИМИТ АРТОВ ЧАТА ИСЧЕРПАН до 00:00 UTC+5 — НЕ вызывай generate_art!)"
                else:
                    chat_part += f", GPT Image на чат осталось {ca_rem}/{ca}"
            if user_id == self.owner_id and not limit_owner:
                return f"OWNER безлимит{chat_part}"
            tier, bonus_msg, bonus_art, _ = await self.get_effective_tier(chat_id, user_id, ignore_owner=limit_owner)
            bonus_music = await self.get_user_bonus_music(chat_id, user_id, ignore_owner=limit_owner)
            dyn_active, _, _ = await self.is_dynamic_throttle_active(chat, day, now)
            d_cap, w_cap, a_cap = self.compute_user_caps(
                chat, tier, bonus_msg, bonus_art, dyn_active, is_dm=is_dm_chat
            )
            mu_cap = self.compute_user_music_cap(chat, tier, bonus_music, dyn_active)
            usage = await self.db.get_user_daily_usage(day, chat_id, user_id)
            w5h_msg = await self.db.count_window_usage(chat_id, user_id, now - 5 * 3600, "msg")
            w_part = f", 5ч {w5h_msg}/{w_cap}" if w_cap != d_cap else ""
            mu_part = f", песни {int(usage.get('music_used') or 0)}/{mu_cap}" if int(chat.get("allow_music", 1)) else ""
            u_art_rem = max(0, a_cap - usage["art_used"])
            u_art_note = (
                "личный лимит артов 0 — НЕ вызывай generate_art!"
                if u_art_rem == 0
                else f"личный остаток GPT Image {u_art_rem}"
            )
            dm_lbl = " [ЛС, отдельный лимит от групп]" if is_dm_chat else ""
            return (
                f"тариф {tier.upper()}{dm_lbl}, запросов {usage['msg_used']}/{d_cap} (ост {max(0, d_cap - usage['msg_used'])})"
                f"{w_part}. Отдельно арты {usage['art_used']}/{a_cap}"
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
