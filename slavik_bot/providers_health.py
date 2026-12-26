"""Live provider health snapshot and CliProxy account limits inspector (v12.0).

Read-only diagnostics for the Slavik Control Panel Dashboard:
- CliProxy reachability (/v1/models) + optional official management API account pool & quota probes
  (/v0/management/auth-files and read-only /v0/management/api-call when CLIPROXY_MANAGEMENT_PASSWORD is set).
- OpenCode Go, OpenRouter, Fish Audio (20 verified TosterScript voices), Google GenAI Direct STT key health
  (active / 429 cooldown sec / dead counts — NEVER exposing keys), Kimo MCP, Toster Archive, bad_speakers cache,
  and yt-dlp / JS runtimes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

import httpx

log = logging.getLogger("slavik.providers_health")

_CACHE_TTL_SEC = 30.0
_PROBE_CACHE_TTL_SEC = 180.0
_cache_basic: tuple[float, dict[str, Any]] = (0.0, {})
_cache_probed: tuple[float, dict[str, Any]] = (0.0, {})

_EMAIL_RE = re.compile(r"([\w.+-]{1,2})[\w.+-]*@([\w.-]+)")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[^\s\"\\]+")
_http_client_factory = httpx.AsyncClient


def mask_account_label(raw: str) -> str:
    """Mask email/account names safely so credentials/PII never reach the browser."""
    s = str(raw or "").strip()
    if not s:
        return "—"
    if _BEARER_RE.search(s):
        return _BEARER_RE.sub(r"\1[REDACTED]", s)[:64]
    if "@" in s:
        s = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", s)
    elif len(s) > 6:
        s = f"{s[:3]}***{s[-2:]}"
    return s[:64]


def _sanitize_status_message(raw: str) -> str:
    """Keep human-readable provider status messages while redacting secrets and emails."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = _BEARER_RE.sub(r"\1[REDACTED]", s)
    s = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", s)
    return s[:120]


def _cliproxy_root_url(base_url: str) -> str:
    u = (base_url or "http://127.0.0.1:8317/v1").strip().rstrip("/")
    return u[:-3] if u.endswith("/v1") else u


def _safe_json(raw: str) -> dict[str, Any]:
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


async def _probe_cliproxy_account_quota(
    client: httpx.AsyncClient,
    root_url: str,
    mgmt_hdr: dict[str, str],
    row: dict[str, Any],
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    """Read-only per-account quota probe through CliProxy's official /v0/management/api-call."""
    provider = str(row.get("provider") or row.get("type") or "unknown").lower()
    auth_index = row.get("auth_index")
    out: dict[str, Any] = {}
    if not auth_index:
        return out

    async def _native(method: str, url: str, headers: Optional[dict[str, str]] = None, data: Any = None) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {
            "authIndex": auth_index,
            "method": method,
            "url": url,
            "header": {"Authorization": "Bearer $TOKEN$", **(headers or {})},
        }
        if data is not None:
            payload["data"] = json.dumps(data, ensure_ascii=False)
        try:
            r = await client.post(f"{root_url}/v0/management/api-call", headers=mgmt_hdr, json=payload, timeout=14.0)
            if r.status_code != 200:
                return 0, {}
            body = r.json() if r.content else {}
            return int(body.get("status_code") or 0), _safe_json(str(body.get("body") or ""))
        except Exception:
            return 0, {}

    async with sem:
        if provider == "antigravity":
            proj = row.get("project_id")
            hdr = {"Content-Type": "application/json", "User-Agent": "antigravity/1.20.5 linux/x86_64"}
            st, d = await _native(
                "POST",
                "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
                headers=hdr,
                data={"project": proj} if proj else {},
            )
            out["probe_http"] = st
            models = d.get("models") if isinstance(d.get("models"), dict) else {}
            fracs: list[float] = []
            resets: list[str] = []
            model_quotas: list[dict[str, Any]] = []
            for mkey, mval in models.items():
                if not isinstance(mval, dict):
                    continue
                qi = mval.get("quotaInfo") or {}
                if not isinstance(qi, dict):
                    continue
                rf = qi.get("remainingFraction")
                rt = str(qi.get("resetTime") or "")
                if rf is not None:
                    try:
                        pct = round(max(0.0, min(100.0, float(rf) * 100.0)), 1)
                        fracs.append(pct)
                        model_quotas.append({"model": str(mval.get("displayName") or mkey)[:32], "remaining_pct": pct, "reset_at": rt})
                    except (TypeError, ValueError):
                        pass
                if rt:
                    resets.append(rt)
            if fracs:
                out["remaining_pct"] = round(min(fracs), 1)
                out["avg_remaining_pct"] = round(sum(fracs) / len(fracs), 1)
                out["models_checked"] = len(fracs)
                out["top_limits"] = sorted(model_quotas, key=lambda x: x["remaining_pct"])[:3]
            if resets:
                out["reset_at"] = sorted(resets)[0]
        elif provider == "codex":
            hdr = {"Accept": "application/json"}
            if row.get("account_id"):
                hdr["Chatgpt-Account-Id"] = str(row["account_id"])
            st, d = await _native("GET", "https://chatgpt.com/backend-api/wham/usage", headers=hdr)
            out["probe_http"] = st
            if st == 200:
                if d.get("plan_type"):
                    out["plan_type"] = str(d["plan_type"])
                rl = d.get("rate_limit") or {}
                if isinstance(rl, dict):
                    pw = rl.get("primary_window") or {}
                    sw = rl.get("secondary_window") or {}
                    used_p = pw.get("used_percent")
                    used_s = sw.get("used_percent")
                    if used_p is not None:
                        try:
                            out["remaining_pct"] = round(max(0.0, min(100.0, 100.0 - float(used_p))), 1)
                            out["primary_used_pct"] = round(float(used_p), 1)
                        except (TypeError, ValueError):
                            pass
                    if used_s is not None:
                        try:
                            out["secondary_used_pct"] = round(float(used_s), 1)
                        except (TypeError, ValueError):
                            pass
                    if pw.get("reset_at"):
                        out["reset_at"] = str(pw["reset_at"])
        else:
            # xAI / other providers: auth-files already carries disabled/unavailable/quota_exceeded/next_retry_after
            out["probe_http"] = 200 if not row.get("unavailable") and not row.get("disabled") else 0
    return out


async def _collect_cliproxy(
    settings: Any,
    mgmt_password: str,
    *,
    probe_limits: bool = False,
) -> dict[str, Any]:
    base_v1 = str(getattr(settings, "cliproxy_base_url", "") or "http://127.0.0.1:8317/v1").rstrip("/")
    api_key = str(getattr(settings, "cliproxy_api_key", "") or "").strip()
    root_url = _cliproxy_root_url(base_v1)
    res: dict[str, Any] = {
        "status": "unconfigured" if not api_key else "down",
        "reachable": False,
        "latency_ms": 0,
        "models_count": 0,
        "models_by_owner": {},
        "management_configured": bool(mgmt_password),
        "management_ok": False,
        "accounts_total": 0,
        "accounts_active": 0,
        "accounts_limited": 0,
        "by_provider": {},
        "accounts": [],
        "probed_limits": False,
        "error": "",
    }
    if not api_key:
        return res

    async with _http_client_factory(timeout=8.0) as client:
        t0 = time.monotonic()
        try:
            r = await client.get(f"{base_v1}/models", headers={"Authorization": f"Bearer {api_key}"}, timeout=5.0)
            res["latency_ms"] = int((time.monotonic() - t0) * 1000)
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or []
                res["reachable"] = True
                res["status"] = "ok"
                res["models_count"] = len(data)
                owners = Counter(str(m.get("owned_by") or "other") for m in data if isinstance(m, dict))
                res["models_by_owner"] = dict(owners.most_common(10))
            else:
                res["error"] = f"HTTP {r.status_code}"
        except Exception as e:
            res["latency_ms"] = int((time.monotonic() - t0) * 1000)
            res["error"] = type(e).__name__
            return res

        if not mgmt_password:
            return res

        mgmt_hdr = {"Authorization": f"Bearer {mgmt_password}"}
        try:
            ra = await client.get(f"{root_url}/v0/management/auth-files", headers=mgmt_hdr, timeout=8.0)
            if ra.status_code != 200:
                res["error"] = f"management HTTP {ra.status_code}"
                return res
            body = ra.json() or {}
            rows = body.get("files") if isinstance(body, dict) else (body if isinstance(body, list) else [])
            res["management_ok"] = True
            res["accounts_total"] = len(rows)
            by_prov: dict[str, dict[str, int]] = {}
            acct_list: list[dict[str, Any]] = []
            probe_targets: list[tuple[int, dict[str, Any]]] = []

            for row in rows:
                if not isinstance(row, dict):
                    continue
                prov = str(row.get("provider") or row.get("type") or "unknown").lower()
                disabled = bool(row.get("disabled"))
                unavail = bool(row.get("unavailable"))
                q_exc = bool(row.get("quota_exceeded"))
                retry_at = str(row.get("next_retry_after") or "")
                st_str = str(row.get("status") or ("disabled" if disabled else ("quota" if q_exc else ("error" if unavail else "active"))))
                bp = by_prov.setdefault(prov, {"total": 0, "active": 0, "disabled": 0, "limited": 0, "unavailable": 0})
                bp["total"] += 1
                if disabled:
                    bp["disabled"] += 1
                elif q_exc:
                    bp["limited"] += 1
                    res["accounts_limited"] += 1
                elif unavail:
                    bp["unavailable"] += 1
                else:
                    bp["active"] += 1
                    res["accounts_active"] += 1

                item: dict[str, Any] = {
                    "provider": prov,
                    "account": mask_account_label(str(row.get("email") or row.get("name") or row.get("id") or "")),
                    "status": st_str,
                    "disabled": disabled,
                    "unavailable": unavail,
                    "quota_exceeded": q_exc,
                    "next_retry_after": retry_at,
                    "status_message": _sanitize_status_message(str(row.get("status_message") or "")),
                }
                if isinstance(row.get("quota"), dict) and row["quota"]:
                    q_d = row["quota"]
                    if q_d.get("remaining_pct") is not None:
                        item["remaining_pct"] = q_d["remaining_pct"]
                idx_pos = len(acct_list)
                acct_list.append(item)
                if probe_limits and not disabled and prov in ("antigravity", "codex"):
                    probe_targets.append((idx_pos, row))

            if probe_limits and probe_targets:
                sem = asyncio.Semaphore(3)
                probe_outs = await asyncio.gather(
                    *(_probe_cliproxy_account_quota(client, root_url, mgmt_hdr, r_obj, sem) for _, r_obj in probe_targets),
                    return_exceptions=True,
                )
                for (pos, _), pout in zip(probe_targets, probe_outs):
                    if isinstance(pout, dict):
                        acct_list[pos].update(pout)
                        if pout.get("probe_http") in (401, 403):
                            acct_list[pos]["status"] = f"auth_{pout['probe_http']}"
                        elif pout.get("remaining_pct") is not None and float(pout["remaining_pct"]) <= 5.0:
                            acct_list[pos]["quota_exceeded"] = True
                res["probed_limits"] = True

            # Order: codex & antigravity first (with numeric quotas), then xai/others; limited/errors float up
            prov_order = {"codex": 0, "antigravity": 1, "xai": 2}
            acct_list.sort(key=lambda a: (
                prov_order.get(a["provider"], 5),
                0 if (a["quota_exceeded"] or a["unavailable"]) else 1,
                a["remaining_pct"] if a.get("remaining_pct") is not None else 999.0,
                a["account"],
            ))
            res["by_provider"] = by_prov
            res["accounts"] = acct_list[:60]
            if res["accounts_total"] > 0 and res["accounts_active"] == 0:
                res["status"] = "degraded"
            elif res["accounts_limited"] > 0:
                res["status"] = "warn"
        except Exception as e:
            res["error"] = f"management {type(e).__name__}"
    return res


def _collect_google_stt_health(llm: Any, settings: Any) -> dict[str, Any]:
    keys = list(getattr(settings, "google_genai_api_keys", ()) or ())
    n_keys = len(keys)
    now_m = time.monotonic()
    dead_km = getattr(llm, "_gemini_dead_km", set()) or set()
    cd_km = getattr(llm, "_gemini_429_until", {}) or {}
    models = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3-flash-preview", "gemini-3.5-flash-lite")
    per_model: dict[str, dict[str, int]] = {}
    any_active = False
    max_cd = 0
    for gm in models:
        active = cooling = dead = 0
        for ki in range(n_keys):
            if (gm, ki) in dead_km:
                dead += 1
            else:
                rem = int(max(0.0, float(cd_km.get((gm, ki), 0.0)) - now_m))
                if rem > 0:
                    cooling += 1
                    max_cd = max(max_cd, rem)
                else:
                    active += 1
                    any_active = True
        per_model[gm] = {"active": active, "cooling_429": cooling, "dead": dead}

    proxy_cd = int(max(0.0, float(getattr(llm, "_audio_proxy_cooldown_until", 0.0) or 0.0) - now_m))
    bad_aud = sorted(str(x) for x in (getattr(llm, "_audio_proxy_bad_models", set()) or set()))
    status = "unconfigured" if n_keys == 0 else ("ok" if any_active else "warn")
    return {
        "status": status,
        "keys_total": n_keys,
        "any_key_active": any_active,
        "max_429_cooldown_sec": max_cd,
        "models": per_model,
        "audio_proxy_cooldown_sec": proxy_cd,
        "bad_audio_models": bad_aud,
    }


def _collect_studio_tools(settings: Any) -> dict[str, Any]:
    from .archive_clips import load_bad_speakers
    from .kimo_mcp import get_kimo_manager
    from .video_studio import _detect_js_runtimes

    ta_path = str(getattr(settings, "toster_archive_db", "") or "").strip()
    ta_info: dict[str, Any] = {"available": False, "videos_done": 0, "utterances": 0}
    if ta_path and Path(ta_path).is_file():
        ta_info["available"] = True
        try:
            with closing(sqlite3.connect(f"file:{ta_path}?mode=ro", uri=True, timeout=3.0)) as conn:
                r1 = conn.execute("SELECT COUNT(*) FROM videos WHERE stage='done'").fetchone()
                r2 = conn.execute("SELECT COUNT(*) FROM utterances").fetchone()
                ta_info["videos_done"] = int(r1[0] if r1 else 0)
                ta_info["utterances"] = int(r2[0] if r2 else 0)
        except Exception:
            pass

    ytdlp_ver = ""
    try:
        import yt_dlp
        ytdlp_ver = str(getattr(getattr(yt_dlp, "version", None), "__version__", "") or "")
    except Exception:
        ytdlp_ver = ""

    js_rt = list(_detect_js_runtimes().keys())
    bad_sp_cnt = len(load_bad_speakers(Path(settings.cache_dir)))
    kimo_ok = bool(get_kimo_manager().available)
    return {
        "kimo_mcp_available": kimo_ok,
        "toster_archive": ta_info,
        "bad_speakers_cached": bad_sp_cnt,
        "yt_dlp_version": ytdlp_ver,
        "js_runtimes": js_rt,
    }


async def _recent_usage_errors(db: Any) -> dict[str, dict[str, int]]:
    """Summarize last-1h LLM call volume and failures grouped by provider hint."""
    if db is None or not hasattr(db, "ro_conn"):
        return {}
    cutoff = time.time() - 3600.0
    out: dict[str, dict[str, int]] = {}
    try:
        cur = await db.ro_conn.execute(
            "SELECT model, ok, COUNT(*) AS cnt FROM model_usage_log WHERE ts >= ? GROUP BY model, ok",
            (cutoff,),
        )
        for r in await cur.fetchall():
            mdl = str(r["model"] or "").lower()
            ok = int(r["ok"] or 0)
            cnt = int(r["cnt"] or 0)
            if mdl.startswith("opencode-go/") or "decision-1" in mdl or "luna-decision" in mdl:
                prov = "opencode_go"
            elif mdl.startswith("openrouter/"):
                prov = "openrouter"
            elif mdl.startswith("fish"):
                prov = "fish_audio"
            elif mdl.startswith("gemini-2.5") or mdl.startswith("gemini-3-flash-preview"):
                prov = "google_stt"
            else:
                prov = "cliproxy"
            b = out.setdefault(prov, {"calls_1h": 0, "errors_1h": 0})
            b["calls_1h"] += cnt
            if not ok:
                b["errors_1h"] += cnt
    except Exception:
        pass
    return out


async def collect_providers_health(
    settings: Any,
    db: Any,
    llm: Any,
    bot: Any,
    *,
    probe_cliproxy_limits: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Assemble full live provider health snapshot (cached 30s basic / 180s with CliProxy quota probes)."""
    global _cache_basic, _cache_probed
    now = time.monotonic()
    if not force:
        if probe_cliproxy_limits and _cache_probed[1] and (now - _cache_probed[0]) < _PROBE_CACHE_TTL_SEC:
            return {**_cache_probed[1], "cached": True}
        if not probe_cliproxy_limits and _cache_basic[1] and (now - _cache_basic[0]) < _CACHE_TTL_SEC:
            return {**_cache_basic[1], "cached": True}

    mgmt_pw = str(getattr(settings, "cliproxy_management_password", "") or "").strip()
    if not mgmt_pw and db is not None and hasattr(db, "get_setting"):
        try:
            mgmt_pw = str(await db.get_setting("cliproxy_management_password", "") or "").strip()
        except Exception:
            mgmt_pw = ""

    cliproxy_res, usage_1h, studio_res = await asyncio.gather(
        _collect_cliproxy(settings, mgmt_pw, probe_limits=probe_cliproxy_limits),
        _recent_usage_errors(db),
        asyncio.to_thread(_collect_studio_tools, settings),
    )

    from .fish_voice import TOSTERSCRIPT_FISH_VOICES, UNVOICED_TOSTER_CHARACTERS

    dec_cd = int(max(0.0, float(getattr(llm, "_decision_cooldown_until", 0.0) or 0.0) - time.monotonic()))
    opencode_ok = bool(getattr(settings, "opencode_go_api_key", ""))
    openrouter_ok = bool(getattr(settings, "openrouter_api_key", ""))
    fish_ok = bool(getattr(getattr(bot, "fish", None), "available", False) or getattr(settings, "fish_audio_api_key", ""))
    vid_model = (
        await db.get_setting("video_model", getattr(settings, "default_video_model", "opencode-go/muse-ember-1.1"))
        if (db is not None and hasattr(db, "get_setting"))
        else getattr(settings, "default_video_model", "opencode-go/muse-ember-1.1")
    )

    google_stt = _collect_google_stt_health(llm, settings)
    snap: dict[str, Any] = {
        "ok": True,
        "ts": round(time.time(), 1),
        "cached": False,
        "providers": {
            "cliproxy": {**cliproxy_res, **(usage_1h.get("cliproxy") or {"calls_1h": 0, "errors_1h": 0})},
            "opencode_go": {
                "status": "unconfigured" if not opencode_ok else ("warn" if dec_cd > 0 else "ok"),
                "configured": opencode_ok,
                "decision_cooldown_sec": dec_cd,
                **(usage_1h.get("opencode_go") or {"calls_1h": 0, "errors_1h": 0}),
            },
            "openrouter": {
                "status": "ok" if openrouter_ok else "unconfigured",
                "configured": openrouter_ok,
                "video_model": str(vid_model or ""),
                "word_time_models": list(getattr(llm, "WORD_TIME_MODELS", ()) or ()),
                **(usage_1h.get("openrouter") or {"calls_1h": 0, "errors_1h": 0}),
            },
            "fish_audio": {
                "status": "ok" if fish_ok else "unconfigured",
                "available": fish_ok,
                "model": str(getattr(settings, "fish_audio_model", "s3-pro-free") or "s3-pro-free"),
                "verified_cast_count": len(TOSTERSCRIPT_FISH_VOICES),
                "unvoiced_guarded_count": len(UNVOICED_TOSTER_CHARACTERS),
                **(usage_1h.get("fish_audio") or {"calls_1h": 0, "errors_1h": 0}),
            },
            "google_stt": {**google_stt, **(usage_1h.get("google_stt") or {"calls_1h": 0, "errors_1h": 0})},
            "studio": studio_res,
        },
    }
    if probe_cliproxy_limits:
        _cache_probed = (time.monotonic(), snap)
        _cache_basic = (time.monotonic(), snap)
    else:
        _cache_basic = (time.monotonic(), snap)
    return snap


def invalidate_providers_health_cache() -> None:
    global _cache_basic, _cache_probed
    _cache_basic = (0.0, {})
    _cache_probed = (0.0, {})
