"""Regression tests for the redesigned v35.5 Admin Panel APIs, read models, static assets & Decision-1 split."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from slavik_bot import marinara_craft as mc
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.panel.routers.telemetry import split_decision_scores
from slavik_bot.web_panel import create_app


def _make_stub_bot(db: Database, llm: object, tmp_path: Path):
    living = LivingEngine(db, llm, data_dir=tmp_path, aux_model_default="mock/aux")
    return SimpleNamespace(
        authorized=True,
        connected=True,
        me=SimpleNamespace(id=999, username="slavik_test", first_name="Славик"),
        llm=llm,
        db=db,
        living=living,
        proactive_pacing=mc.ProactivePacingTracker(),
        _last_proactive={},
        diag=SimpleNamespace(get_health_snapshot=lambda: {"status": "ok", "consecutive_llm_errors": 0}),
        art=SimpleNamespace(get_active_jobs=lambda cid=0: []),
        quotas=None,
        memory_engine=None,
        vec_mem=None,
        sandbox=None,
    )


def test_split_decision_scores_parses_v2_fields():
    parsed = split_decision_scores({
        "subsystem": "context_ai",
        "meta": {
            "addressed_score": 0.10,
            "other_score": 0.92,
            "interject_score": 0.20,
            "other_veto": True,
            "interject_in_cooldown": True,
            "eff_interject_cd": 180,
            "consecutive_ignored": 2,
        },
    })
    assert parsed["addressed"] == pytest.approx(0.10)
    assert parsed["other_1on1"] == pytest.approx(0.92)
    assert parsed["reply_score"] == pytest.approx(0.20)
    assert parsed["veto"] == "other_1on1"
    assert parsed["brake"] == {"active": True, "cooldown_sec": 180, "ignored_in_row": 2}

    empty = split_decision_scores({"subsystem": "direct", "meta": {}})
    assert empty["addressed"] is None and empty["veto"] is None


@pytest.mark.asyncio
async def test_v355_admin_panel_endpoints_and_static_assets(tmp_path: Path):
    db = Database(tmp_path / "panel.db")
    await db.connect()
    try:
        cid = -100777123
        await db.upsert_chat(cid, "Мастерская тостеров")
        await db.update_chat(cid, enabled=1, allow_context_ai=1, allow_proactive=1, dream_enabled=1)
        await db.set_setting("slavik_v35_mode", "hybrid")
        await db.save_message(cid, 1, 555, "Марина", "marina", None, "Привет Славик", ts=time.time() - 600)
        # Seed a day arc and a pending evolution proposal
        await db.set_setting(
            f"chat_day_arcs_{cid}",
            json.dumps({
                "2026-12-23": {
                    "date": "2026-12-23",
                    "summary": "Спокойный вечер с обсуждением релиза.",
                    "key_details": ["Марина обещала прислать эскиз"],
                }
            }, ensure_ascii=False),
        )
        await db.set_setting(
            mc._EVOLUTION_PROPOSALS_KEY,
            json.dumps([{
                "id": "prop1234",
                "status": "pending",
                "slug": "self_filter_coffee",
                "title": "Фильтр-кофе",
                "aliases": "кофе, фильтр",
                "content": "Перешёл на фильтр-кофе и спорит за него по утрам.",
                "reason": "Заметил в чате",
                "created_at": time.time(),
                "decided_at": 0.0,
            }], ensure_ascii=False),
        )

        llm = SimpleNamespace(
            chat_complete=AsyncMock(return_value={"content": "{}"}),
            provider_health=lambda: {},
        )
        bot = _make_stub_bot(db, llm, tmp_path)
        settings = Settings(db_path=tmp_path / "panel.db", web_panel_token="test-secret-token-355", owner_id=777)
        app = create_app(settings, db, llm, bot)

        client = TestClient(app)
        hdrs = {"Authorization": "Bearer test-secret-token-355"}

        # 1. HTML shell and new modular static assets serve cleanly
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert "shell.css" in r_html.text and "Пульт" in r_html.text
        for asset in (
            "/static/panel/shell.css",
            "/static/panel/core.js",
            "/static/panel/views/pult.js",
            "/static/panel/views/slava.js",
        ):
            r_a = client.get(asset)
            assert r_a.status_code == 200, f"missing static asset {asset}"

        # 2. /api/v2/attention
        r_att = client.get("/api/v2/attention", headers=hdrs)
        assert r_att.status_code == 200
        att = r_att.json()
        assert att["badges"]["evolution"] == 1
        assert any(i["kind"] == "evolution" for i in att["items"])

        # 3. /api/v2/facets/meta enforces v35 pairs & includes melancholy + philosophical
        r_fm = client.get("/api/v2/facets/meta", headers=hdrs)
        assert r_fm.status_code == 200
        fm = r_fm.json()
        assert fm["limit"] == 2 and fm["pairs_enforced"] is True
        assert "philosophical" in fm["pairs"]["melancholy"]
        assert "melancholy" in fm["pairs"]["philosophical"]
        assert len(fm["facets"]) == 13

        # 4. /api/v2/slavik_now returns full day plan (panel-only) + chat initiative/night status
        r_now = client.get("/api/v2/slavik_now", headers=hdrs)
        assert r_now.status_code == 200
        now_d = r_now.json()
        assert now_d["mode"] == "hybrid"
        assert now_d["day"] and len(now_d["day"]["blocks"]) >= 3
        assert now_d["auditor"]["pending"] == 1
        assert len(now_d["chats"]) == 1

        # 5. /api/v2/chats/{id}/arcs GET -> PATCH -> DELETE
        r_ag = client.get(f"/api/v2/chats/{cid}/arcs", headers=hdrs)
        assert r_ag.status_code == 200
        assert len(r_ag.json()["days"]) == 1

        r_ap = client.patch(
            f"/api/v2/chats/{cid}/arcs",
            headers=hdrs,
            json={"level": "day", "key": "2026-12-23", "summary": "Обновлённый итог вечера.", "key_details": ["Эскиз готов"]},
        )
        assert r_ap.status_code == 200
        assert r_ap.json()["days"][0]["summary"] == "Обновлённый итог вечера."
        assert "Эскиз готов" in r_ap.json()["in_context"]

        r_ad = client.delete(f"/api/v2/chats/{cid}/arcs?level=day&key=2026-12-23", headers=hdrs)
        assert r_ad.status_code == 200
        assert r_ad.json()["days"] == []

        # 6. /api/v2/evolution_proposals PATCH + approve writes to self_lore
        r_ep = client.patch(
            "/api/v2/evolution_proposals/prop1234",
            headers=hdrs,
            json={"title": "Фильтр-кофе утром", "aliases": "кофе, фильтр, утро", "content": "Заваривает фильтр-кофе утром и спорит за него в чате."},
        )
        assert r_ep.status_code == 200
        assert r_ep.json()["proposal"]["title"] == "Фильтр-кофе утром"

        r_ea = client.post("/api/v2/evolution_proposals/prop1234/approve", headers=hdrs)
        assert r_ea.status_code == 200
        saved_lore = await db.get_lore("self_filter_coffee", raw=True)
        assert saved_lore is not None and saved_lore["title"] == "Фильтр-кофе утром"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_tailscale_passwordless_auth_with_whois_and_csrf_guard(tmp_path: Path, monkeypatch):
    from slavik_bot import web_panel as wp

    db = Database(tmp_path / "ts.db")
    await db.connect()
    try:
        llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "{}"}), provider_health=lambda: {})
        bot = _make_stub_bot(db, llm, tmp_path)
        settings = Settings(
            db_path=tmp_path / "ts.db",
            web_panel_token="tok-ts-355",
            web_trust_tailscale=True,
            web_tailscale_allowed_user="yapparov.emir@gmail.com",
            owner_id=777,
        )
        app = create_app(settings, db, llm, bot)
        monkeypatch.setattr(wp.shutil, "which", lambda name: "/usr/bin/tailscale")

        def _fake_run(cmd, **kw):
            ip = cmd[-1]
            login = "yapparov.emir@gmail.com" if ip == "100.114.64.52" else "stranger@example.com"
            return SimpleNamespace(returncode=0, stdout=json.dumps({"UserProfile": {"LoginName": login}}))

        monkeypatch.setattr(wp.subprocess, "run", _fake_run)

        # 1. Non-Tailscale client IP -> still 401 without token
        c_local = TestClient(app, client=("127.0.0.1", 50000))
        assert c_local.get("/api/v2/facets/meta").status_code == 401

        # 2. Wrong Tailscale user -> 401
        c_other = TestClient(app, client=("100.99.1.2", 50000))
        assert c_other.get("/api/v2/facets/meta").status_code == 401

        # 3. Verified Embro Tailscale peer -> 200 OK without token!
        c_ts = TestClient(app, client=("100.114.64.52", 50000))
        assert c_ts.get("/api/v2/facets/meta").status_code == 200

        # 4. Cross-origin CSRF POST from Tailscale peer -> blocked (403)!
        r_csrf = c_ts.post(
            "/api/v2/evolution_proposals/scan",
            headers={"Origin": "https://evil.example", "Host": "100.85.202.124:8790"},
        )
        assert r_csrf.status_code == 403
    finally:
        await db.close()
