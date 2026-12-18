from __future__ import annotations

import asyncio
import json

from PIL import Image

from slavik_bot import context_threads as ct, db as db_mod, persona, solution_kb
from slavik_bot.harness import TurnLedger
from slavik_bot import sandbox_worker as sw


def test_solution_cards_crud_scoping_search_and_decay(tmp_path):
    async def _run():
        db = db_mod.Database(tmp_path / "sol.db")
        await db.connect()
        try:
            n = await solution_kb.sync_stock_solution_cards(db)
            assert n == len(solution_kb.GLOBAL_SOLUTION_CARDS)
            # Idempotent second sync
            assert await solution_kb.sync_stock_solution_cards(db) == 0

            # Chat-scoped card MUST NOT leak to another chat
            cid_a, cid_b = -100111, -100222
            card_id = await db.upsert_solution_card(
                slug="chat_a_secret_fix",
                scope=f"chat_{cid_a}",
                problem_signature="Уникальный баг плагина Фродо при рендере шейдера",
                non_obvious_fix="Переключи Vulkan на OpenGL и добавь --disable-shader-cache",
                gotchas="На macOS не актуально",
                tags="фродо, шейдер, vulkan, opengl",
                source_kind="chat_proven",
                source_ref="#9001",
            )
            assert card_id > 0

            hits_a = await db.search_solution_cards("баг плагина фродо шейдер", chat_id=cid_a, limit=3)
            assert any(h["slug"] == "chat_a_secret_fix" for h in hits_a)

            hits_b = await db.search_solution_cards("баг плагина фродо шейдер", chat_id=cid_b, limit=3)
            assert not any(h["slug"] == "chat_a_secret_fix" for h in hits_b)

            # Global card matches in any chat
            kv_hits = await db.search_solution_cards("локалка не влезает в vram kv-cache oom", chat_id=cid_b, limit=3)
            assert any(h["slug"] == "sol_local_llm_kv_cache_vram" for h in kv_hits)

            # Decay / Debunk marks card outdated and formats explicit warning
            assert await db.mark_solution_card_outdated(card_id, "Пофиксили в версии 4.2", chat_id=cid_a) is True
            outdated_hits = await db.search_solution_cards("баг плагина фродо шейдер", chat_id=cid_a, limit=3, include_outdated=True)
            blk = solution_kb.format_solution_cards_block(outdated_hits)
            assert "УСТАРЕЛО" in blk
            assert "Пофиксили в версии 4.2" in blk
        finally:
            await db.close()

    asyncio.run(_run())


def test_solution_harvester_and_deep_scout(tmp_path):
    async def _run():
        db = db_mod.Database(tmp_path / "harv.db")
        await db.connect()
        try:
            cid = -100333
            old_id = await db.upsert_solution_card(
                slug="chat_333_old",
                scope=f"chat_{cid}",
                problem_signature="Старый обход очереди активатора",
                non_obvious_fix="Использовать прокси Нидерланды",
                tags="активатор, очередь",
            )

            class FakeHarvLLM:
                async def chat_complete(self, messages, **kwargs):
                    sk = kwargs.get("session_key", "")
                    if "harvest" in sk:
                        return {
                            "content": json.dumps({
                                "new_cards": [{
                                    "slug_hint": "vless_mtu_fix",
                                    "is_universal": True,
                                    "problem_signature": "VLESS висит на мобильном операторе при открытии API (у @Alex #4421)",
                                    "non_obvious_fix": "Поставить MTU 1280 и включить uTLS chrome вместо firefox https://t.me/secret_chat/4421",
                                    "why_it_works": "Снимает фрагментацию пакетов на ТСПУ",
                                    "gotchas": "Снижает пиковую скорость на 5%",
                                    "tags": "vless, mtu, utls, тспу",
                                    "source_msg_id": 4421,
                                }],
                                "outdated_ids": [{"id": old_id, "reason": "Очередь переехала на новый домен"}],
                                "confirmed_ids": [],
                            }, ensure_ascii=False)
                        }
                    if "scout_pick" in sk:
                        return {
                            "content": json.dumps({
                                "problem": "Telethon DC migration hangs on large file download",
                                "search_queries": ["site:github.com LonamiWebs/Telethon dc migration hang download_media"],
                                "tags": "telethon, dc, download_media",
                                "source_msg_id": 4425,
                            })
                        }
                    return {
                        "content": json.dumps({
                            "useful": True,
                            "slug_hint": "telethon_dc_timeout",
                            "problem_signature": "Telethon download_media виснет при миграции на другой DC",
                            "non_obvious_fix": "Оборачивать download_media в asyncio.wait_for + single-flight кэш и пересоздавать exported sender",
                            "why_it_works": "Не держит мёртвый MTProto сокет бесконечно",
                            "gotchas": "Нужен повтор на новом sender при таймауте",
                            "tags": "telethon, dc, download_media, hang",
                            "source_url": "https://github.com/LonamiWebs/Telethon/issues/1234",
                        }, ensure_ascii=False)
                    }

            msgs = [
                {"msg_id": 4420, "sender_name": "Max", "text": "У меня VLESS на мобильном висит при открытии API"},
                {"msg_id": 4421, "sender_name": "Alex", "text": "Поставь MTU 1280 и uTLS chrome вместо firefox, у меня сразу заработало!"},
                {"msg_id": 4422, "sender_name": "Max", "text": "О, реально полетело! А старый обход через Нидерланды уже не работает"},
                {"msg_id": 4425, "sender_name": "Dev", "text": "Кстати Telethon download_media снова завис при миграции на другой DC, кто знает как лечить?"},
            ]
            hres = await solution_kb.harvest_chat_solutions(db, FakeHarvLLM(), chat_id=cid, recent_msgs=msgs)
            assert hres == {"added": 1, "outdated": 1, "confirmed": 0}

            async def fake_ws(q: str) -> str:
                return "- Telethon issue #1234 (https://github.com/LonamiWebs/Telethon/issues/1234): wrap download_media with timeout"

            sres = await solution_kb.scout_unsolved_problems(
                db, FakeHarvLLM(), chat_id=cid, recent_msgs=msgs, web_search_fn=fake_ws
            )
            assert sres["ok"] is True and sres["saved"] == 1 and sres["scope"] == "global"

            # Universal knowledge learned in chat -100333 MUST transfer cleanly to OTHER chat -100999
            # with ZERO leakage of @Alex, #4421, or t.me/secret_chat!
            other_cid = -100999
            found_mtu = await db.search_solution_cards("vless mtu utls", chat_id=other_cid)
            assert any("1280" in f["non_obvious_fix"] and f["scope"] == "global" for f in found_mtu)
            blk_mtu = solution_kb.format_solution_cards_block(found_mtu)
            assert "@Alex" not in blk_mtu
            assert "#4421" not in blk_mtu
            assert "t.me/" not in blk_mtu

            found_dc = await db.search_solution_cards("telethon dc download_media", chat_id=other_cid)
            assert any(f["source_kind"] == "web_deep" and f["scope"] == "global" for f in found_dc)
        finally:
            await db.close()

    asyncio.run(_run())


def test_claim_evidence_frame_and_dedup_and_sender_jobs(tmp_path):
    async def _run():
        db = db_mod.Database(tmp_path / "claim.db")
        await db.connect()
        try:
            cid = -100555
            steps = json.dumps([
                {"tool": "web_search", "ok": True, "out": "Price 173000 https://example.com/rtx5070ti #88123"},
                {"tool": "final_answer", "ok": True},
            ])
            await db.conn.execute(
                """INSERT INTO turn_traces(ts, chat_id, user_id, trigger_msg_id, model, steps_json, final_text, sent_msg_ids_json)
                   VALUES(1000, ?, 1, 900, 'gpt-6.1-terra', ?, 'Цена от 173к', '[901, 902]')""",
                (cid, steps),
            )
            await db.conn.commit()
            blk = await ct.build_claim_evidence_frame(db, chat_id=cid, bot_msg_id=901)
            assert "ОПОРА ТВОЕГО ПРОШЛОГО ОТВЕТА (#901" in blk
            assert "web_search(ok)" in blk
            assert "https://example.com/rtx5070ti" in blk
        finally:
            await db.close()

    asyncio.run(_run())

    # Dedup dynamic blocks
    existing = "### MEMORY\n• Очень длинный и важный факт про видеокарты 5070 Ti на рынке РФ"
    new_blk = "### EXTRA\n• Очень длинный и важный факт про видеокарты 5070 Ti на рынке РФ\n• Абсолютно новая строка про драйверы"
    deduped = ct.dedup_dynamic_blocks(existing, new_blk)
    assert "Абсолютно новая строка" in deduped
    assert "видеокарты 5070 Ti" not in deduped

    # Sender-isolated active art jobs
    dyn = persona.build_dynamic_context_block(
        chat={"chat_id": -100555, "title": "Test"},
        owner_id=1,
        owner_username="embro",
        sender_id=42,
        sender_name="Alice",
        sender_username="alice",
        summary_row={},
        matched_lore=[],
        active_art_jobs=[
            {"job_id": "j1", "user_id": 42, "user_name": "Alice", "raw_request": "котик"},
            {"job_id": "j2", "user_id": 99, "user_name": "Bob", "raw_request": "дракон"},
        ],
    )
    assert "[ЗАКАЗ ТЕКУЩЕГО СОБЕСЕДНИКА Alice]" in dyn
    assert "[ЧУЖОЙ ЗАКАЗ (Bob) — НЕ блокирует просьбу Alice]" in dyn


def test_ledger_delivery_receipts_and_visual_metrics(tmp_path, monkeypatch):
    led = TurnLedger(turn_id="t99")
    led.record_artifact(kind="3d_mesh_obj", msg_id=501, path="socrat.obj", recipient_msg_id=500)
    led.record_artifact(kind="voice_ogg", msg_id=502, voice_id="v_123", recipient_msg_id=500)
    rcpt = led.format_delivery_receipts()
    assert "kind=3d_mesh_obj, msg=#501, reply_to=#500, file=socrat.obj" in rcpt
    assert "kind=voice_ogg, msg=#502, reply_to=#500, voice=v_123" in rcpt

    monkeypatch.setattr(sw, "WORKSPACE", tmp_path)
    api = sw.SlavikSandboxAPI()
    im = Image.new("RGBA", (100, 100), (255, 255, 255, 255))
    for x in range(10, 50):
        for y in range(0, 40):
            im.putpixel((x, y), (10, 20, 30, 255))
    p_orig = tmp_path / "m40045.png"
    p_out = tmp_path / "result_v1.png"
    im.save(p_orig)
    im.save(p_out)

    vm = api.visual_metrics(str(p_out))
    assert vm["ok"] is True
    assert vm["width"] == 100 and vm["height"] == 100
    assert vm["non_white_pct"] > 10.0
    assert "top" in vm["clipped_edges"]
    assert "bottom" not in vm["clipped_edges"]

    man = api.workspace_manifest()
    assert [x["name"] for x in man["originals"]] == ["m40045.png"]
    assert [x["name"] for x in man["outputs"]] == ["result_v1.png"]
