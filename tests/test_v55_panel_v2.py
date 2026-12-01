"""End-to-end API & UI Asset tests for Slavik Admin Panel 2.0 (/panel & /api/v2/*)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.ref_engine import RefEngine
from slavik_bot.web_panel import create_app


class _DummyBot:
    def __init__(self, db: Database):
        self.memory_engine = MemoryEngine(db)
        self.ref_engine = RefEngine(db, llm=None, memory_engine=self.memory_engine)


def _make_settings(tmp_path: Path):
    return SimpleNamespace(
        db_path=tmp_path / "panel_test.db",
        web_panel_token="test-secret-panel-token",
        owner_id=1529155574,
        owner_username="Embir1",
        live_context_char_budget=24000,
    )


@pytest.mark.asyncio
async def test_panel_v2_full_control_plane_and_security(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.connect()
    bot = _DummyBot(db)
    await bot.memory_engine.ensure_schema()

    chat_id = -1003090698883
    await db.upsert_chat(chat_id, "Omni AI", "supergroup")
    await db.update_chat(chat_id, enabled=1)

    app = create_app(settings=settings, db=db, llm=None, bot=bot)
    headers = {"Authorization": f"Bearer {settings.web_panel_token}"}
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://100.85.202.124:8790") as client:
            # 1. Unified single Admin Panel on `/` + /panel 302 redirect + all 5 Memory 3.0 ES modules serve cleanly (200 OK)
            r_redir = await client.get("/panel", follow_redirects=False)
            assert r_redir.status_code == 302
            assert r_redir.headers.get("location") == "/#mem_workbench"

            for asset in (
                "/static/panel/panel.css",
                "/static/panel/api.js",
                "/static/panel/app.js",
                "/static/panel/views/workbench.js",
                "/static/panel/views/participants.js",
                "/static/panel/views/world.js",
                "/static/panel/views/graph.js",
                "/static/panel/views/policy.js",
            ):
                ra = await client.get(asset)
                assert ra.status_code == 200, f"Asset missing: {asset}"

            # Unified Astryx UI embeds all 5 Memory 3.0 tabs natively and never uses 'Эмир'
            r_classic = await client.get("/")
            assert r_classic.status_code == 200
            for tab_id in ("mem_workbench", "mem_participants", "mem_world", "mem_graph", "mem_policy"):
                assert f'data-tab="{tab_id}"' in r_classic.text, f"Missing embedded Memory 3.0 tab: {tab_id}"
            assert "/static/panel/app.js" in r_classic.text
            assert "/static/panel/panel.css" in r_classic.text
            assert 'href="/panel"' not in r_classic.text
            assert "Эмир" not in r_classic.text

            # 2. Fail-closed Auth & Cross-Origin Cookie CSRF Guard
            assert (await client.get(f"/api/v2/policy/{chat_id}")).status_code == 401
            login_res = await client.post("/api/login", json={"token": settings.web_panel_token})
            assert login_res.status_code == 200
            cookie = login_res.cookies.get("slavik_token")
            assert cookie

            csrf_bad = await client.post(
                f"/api/v2/chats/{chat_id}/culture",
                json={"statement": "evil"},
                headers={"Origin": "https://evil.example.com", "Cookie": f"slavik_token={cookie}"},
            )
            assert csrf_bad.status_code == 403

            # 3. Screen 2 — Participants 360°: Portrait, Alias, Fact, 409 Stale Conflict, Supersede, Forget
            uid = 777001
            r_p = await client.patch(
                f"/api/v2/chats/{chat_id}/people/{uid}/portrait",
                json={
                    "display_name": "Артур",
                    "username": "artur_dev",
                    "portrait": "Любит Rust и кофе без сахара",
                    "respect": 6,
                    "trust": 5,
                    "friction": -1,
                },
                headers=headers,
            )
            assert r_p.status_code == 200 and r_p.json()["ok"] is True

            r_al = await client.post(
                f"/api/v2/chats/{chat_id}/people/{uid}/aliases",
                json={"alias": "Арти"},
                headers=headers,
            )
            assert r_al.status_code == 200

            r_f = await client.post(
                f"/api/v2/chats/{chat_id}/people/{uid}/facts",
                json={
                    "statement": "Артур живёт в Алматы",
                    "slot_key": "city",
                    "cues": ["алматы", "город"],
                    "authority_tier": int(AuthorityTier.ADMIN_POLICY),
                    "pinned": True,
                },
                headers=headers,
            )
            assert r_f.status_code == 200
            fact_id = int(r_f.json()["id"])

            # Verify admin-chosen T3 (EXPLICIT_SELF_CONFIRMATION) fact is preserved and not downgraded to T1
            r_f3 = await client.post(
                f"/api/v2/chats/{chat_id}/people/{uid}/facts",
                json={
                    "statement": "Артур кодит на Go",
                    "slot_key": "lang_go",
                    "authority_tier": int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                },
                headers=headers,
            )
            assert r_f3.status_code == 200
            f3_id = int(r_f3.json()["id"])

            # Verify adding a new alias AFTER fact creation re-indexes FTS5 so recall finds the fact by the new alias
            r_al2 = await client.post(
                f"/api/v2/chats/{chat_id}/people/{uid}/aliases",
                json={"alias": "Артурчик"},
                headers=headers,
            )
            assert r_al2.status_code == 200
            r_wb_al = await client.post(
                "/api/v2/recall/preview",
                json={"chat_id": chat_id, "query": "Артурчик", "sender_id": uid, "mode_override": "pro"},
                headers=headers,
            )
            assert r_wb_al.status_code == 200
            assert any("Алматы" in f["statement"] for f in r_wb_al.json()["recall"]["facts_situations"])

            r_list = await client.get(f"/api/v2/chats/{chat_id}/people?q=Артур", headers=headers)
            assert r_list.status_code == 200
            assert any(p["user_id"] == uid for p in r_list.json()["people"])

            r_360 = await client.get(f"/api/v2/chats/{chat_id}/people/{uid}", headers=headers)
            assert r_360.status_code == 200
            d360 = r_360.json()
            assert any(a["alias_norm"] == "арти" for a in d360["aliases"])
            assert any(f["id"] == fact_id for f in d360["facts"])
            f3_row = next((f for f in d360["facts"] if f["id"] == f3_id), None)
            assert f3_row is not None and int(f3_row["authority_tier"]) == int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION)

            # Optimistic concurrency 409 Conflict on wrong expected_version
            r_409 = await client.post(
                f"/api/v2/memory/{fact_id}/changes",
                json={"op": "supersede", "expected_version": 999, "statement": "Wrong ver"},
                headers=headers,
            )
            assert r_409.status_code == 409
            assert r_409.json()["detail"]["error"] == "stale_ref"

            # Valid supersede with expected_version=1
            r_sup = await client.post(
                f"/api/v2/memory/{fact_id}/changes",
                json={"op": "supersede", "expected_version": 1, "statement": "Артур переехал в Астану"},
                headers=headers,
            )
            assert r_sup.status_code == 200
            new_fact_id = int(r_sup.json()["new_id"])

            # 4. Screen 3 — World: Culture, Situations, Publish Snapshot, Visual Entities CRUD
            r_cult = await client.post(
                f"/api/v2/chats/{chat_id}/culture",
                json={"statement": "По пятницам в чате день мемов про деплой", "cues": ["пятница", "деплой"], "pinned": True},
                headers=headers,
            )
            assert r_cult.status_code == 200

            r_sit = await client.post(
                f"/api/v2/chats/{chat_id}/situations",
                json={"title": "Миграция на ARM64", "statement": "Переносим бота на Kubik ARM64", "cues": ["kubik", "arm64"]},
                headers=headers,
            )
            assert r_sit.status_code == 200
            sit_id = int(r_sit.json()["item"]["id"])

            r_ve = await client.post(
                f"/api/v2/chats/{chat_id}/visual-entities",
                json={
                    "slug": "gemma",
                    "name": "Гемма",
                    "aliases": "Геммочка",
                    "namespace": "community_oc",
                    "anchor_media_ids": [12, 34],
                    "must_have": "розовые очки",
                    "not_to_confuse_with": "Зая",
                },
                headers=headers,
            )
            assert r_ve.status_code == 200

            r_world = await client.get(f"/api/v2/chats/{chat_id}/world", headers=headers)
            assert r_world.status_code == 200
            wj = r_world.json()
            assert len(wj["culture"]) >= 1
            assert len(wj["situations"]) >= 1
            assert wj["snapshot"] is not None
            assert any(v["slug"] == "gemma" for v in wj["visual_entities"])

            # 5. Screen 4 — Graph Explorer: Create Edge, Neighborhood, Suppress & Restore
            r_ed = await client.post(
                "/api/v2/edges",
                json={"chat_id": chat_id, "src_version": new_fact_id, "dst_version": sit_id, "edge_type": "verified_relation"},
                headers=headers,
            )
            assert r_ed.status_code == 200
            edge_id = int(r_ed.json()["edge_id"])

            r_nb = await client.get(f"/api/v2/chats/{chat_id}/neighborhood?ref={new_fact_id}&depth=1", headers=headers)
            assert r_nb.status_code == 200
            assert any(e["id"] == edge_id for e in r_nb.json()["edges"])

            assert (await client.post(f"/api/v2/edges/{edge_id}/suppress", json={"reason": "test_noise"}, headers=headers)).status_code == 200
            r_nb_after = await client.get(f"/api/v2/chats/{chat_id}/neighborhood?ref={new_fact_id}&depth=1", headers=headers)
            assert not any(e["id"] == edge_id for e in r_nb_after.json()["edges"])

            assert (await client.post(f"/api/v2/edges/{edge_id}/restore", headers=headers)).status_code == 200

            # 6. Screen 1 — Recall Workbench Preview (zero side-effects!) & Turns
            r_wb = await client.post(
                "/api/v2/recall/preview",
                json={"chat_id": chat_id, "query": "Артур Астана", "sender_id": uid, "mode_override": "ultra"},
                headers=headers,
            )
            assert r_wb.status_code == 200
            wb = r_wb.json()
            assert wb["side_effects"] == 0
            assert wb["prompt_stats"]["prefix_hash"]
            assert any("Астану" in f["statement"] for f in wb["recall"]["facts_situations"])

            # 7. Screen 5 — Policy Inheritance, Jobs, Exports, Online Backup, Forget Me
            assert (await client.patch("/api/v2/policy/0", json={"mode": "pro", "patch": {"l1_char_budget": 1400}}, headers=headers)).status_code == 200
            r_pol = await client.get(f"/api/v2/policy/{chat_id}", headers=headers)
            assert r_pol.status_code == 200
            assert r_pol.json()["effective"]["l1_char_budget"] == 1400
            assert r_pol.json()["sources"]["l1_char_budget"] == "global"

            # Dead 'legacy' mode must be rejected cleanly with 400
            r_bad_mode = await client.patch(f"/api/v2/policy/{chat_id}", json={"mode": "legacy"}, headers=headers)
            assert r_bad_mode.status_code == 400

            assert (await client.patch(f"/api/v2/policy/{chat_id}", json={"mode": "ultra"}, headers=headers)).status_code == 200
            r_pol2 = await client.get(f"/api/v2/policy/{chat_id}", headers=headers)
            assert r_pol2.json()["effective"]["mode"] == "ultra"
            assert r_pol2.json()["effective"]["enable_graph"] is True

            r_job = await client.post("/api/v2/jobs", json={"chat_id": chat_id, "job_type": "defrag_plan"}, headers=headers)
            assert r_job.status_code == 200 and r_job.json()["status"] == "completed"

            r_exp = await client.post("/api/v2/exports", json={"chat_id": chat_id, "format": "markdown"}, headers=headers)
            assert r_exp.status_code == 200 and "Slavik Memory Export" in r_exp.json()["content"]

            r_bak = await client.post("/api/v2/backups", headers=headers)
            assert r_bak.status_code == 200 and r_bak.json()["integrity_check"] == "ok"

            r_fgt = await client.post(f"/api/v2/chats/{chat_id}/people/{uid}/forget", json={"all_chats": False}, headers=headers)
            assert r_fgt.status_code == 200 and r_fgt.json()["ok"] is True

            # Cleanup visual entity delete endpoint
            assert (await client.delete(f"/api/v2/chats/{chat_id}/visual-entities/gemma", headers=headers)).status_code == 200
    finally:
        await db.close()
