from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from slavik_bot import db as db_mod, knowledge_base as kb, llm as llm_mod, media_cache, persona
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tool_domains.toster_archive import TosterArchive


def test_dialogue_messages_preserves_static_prefix():
    msgs = [
        {"role": "system", "content": "STATIC_SYSTEM_PROMPT_PREFIX"},
        {"role": "system", "content": "- Сейчас: 2026-12-18\n- Твоя активная модель в этом ходе: gpt-6.1-terra"},
        {"role": "user", "content": "привет"},
    ]
    out = llm_mod.dialogue_messages(msgs, "opencode-go/glm-5.3-flash")
    assert out[0]["content"] == "STATIC_SYSTEM_PROMPT_PREFIX"
    assert "opencode-go/glm-5.3-flash" in out[1]["content"]
    assert "gpt-6.1-terra" not in out[1]["content"]


def test_dialogue_messages_inserts_before_user_without_mutating_prefix():
    msgs = [
        {"role": "system", "content": "STATIC_PREFIX"},
        {"role": "user", "content": "hi"},
    ]
    out = llm_mod.dialogue_messages(msgs, "gpt-6.1-terra")
    assert out[0]["content"] == "STATIC_PREFIX"
    assert len(out) == 3
    assert "gpt-6.1-terra" in out[1]["content"]
    assert out[2]["content"] == "hi"


def test_chinese_policy_refusal_detected():
    txt = "抱歉，我无法处理这个请求。图片包含露骨的成人内容，因此我不能描述其中的角色细节。"
    assert llm_mod.is_policy_refusal(txt, is_error=False) is True


def test_media_cache_single_flight():
    calls = 0

    class FakeClient:
        async def download_media(self, msg, file=bytes):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return b"PNGDATA123"

    async def _run():
        msg = SimpleNamespace(chat_id=-1001, id=777)
        c = FakeClient()
        res1, res2 = await asyncio.gather(
            media_cache.download_media_cached(c, msg, chat_id=-1001, msg_id=777, timeout=5.0),
            media_cache.download_media_cached(c, msg, chat_id=-1001, msg_id=777, timeout=5.0),
        )
        assert res1 == b"PNGDATA123"
        assert res2 == b"PNGDATA123"
        assert calls == 1

    asyncio.run(_run())


def test_event_subscriptions_db_crud_and_idempotency(tmp_path):
    async def _run():
        db = db_mod.Database(tmp_path / "test.db")
        await db.connect()
        try:
            sid = await db.create_event_subscription(
                -10042, "member_join", "Встречай новичка гифкой", created_by=111, thread_id=5
            )
            assert sid > 0
            subs = await db.list_event_subscriptions(-10042)
            assert len(subs) == 1
            assert subs[0]["instruction"] == "Встречай новичка гифкой"
            assert await db.record_event_subscription_run(sid, -10042, 999, 5001) is True
            assert await db.record_event_subscription_run(sid, -10042, 999, 5001) is False
            assert await db.cancel_event_subscription(sid, chat_id=-10042) is True
            assert await db.list_event_subscriptions(-10042) == []
        finally:
            await db.close()

    asyncio.run(_run())


def test_toster_archive_videos_pagination_and_alpha(tmp_path):
    import sqlite3

    dbp = tmp_path / "arch.db"
    conn = sqlite3.connect(dbp)
    conn.execute("CREATE TABLE videos (video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INTEGER)")
    conn.executemany(
        "INSERT INTO videos VALUES (?, ?, ?, ?, 'done', '', '[]', 10)",
        [
            ("v1", "Яблоко", "20260101", 10.0),
            ("v2", "Альфа", "20260102", 20.0),
            ("v3", "Бета", "20260103", 30.0),
        ],
    )
    conn.commit()
    conn.close()

    arch = TosterArchive(str(dbp))
    p1 = arch.videos(order="alpha", offset=0, limit=2)
    assert p1["matched"] == 3
    assert p1["has_more"] is True
    assert p1["next_offset"] == 2
    assert [v["title"] for v in p1["videos"]] == ["Альфа", "Бета"]
    p2 = arch.videos(order="alpha", offset=2, limit=2)
    assert p2["has_more"] is False
    assert [v["title"] for v in p2["videos"]] == ["Яблоко"]


def test_budgets_and_culture_lore_present():
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31500
    sp = persona.build_static_system_prompt({"name": "Славик", "prompt": "Тест"}, {"chat_id": -1}, [])
    assert len(sp) < 15700
    slugs = {x["slug"] for x in kb.TELEGRAM_CULTURE_LORE}
    assert "tg_media_ai_models_culture" in slugs
    assert "tg_chat_norms_and_disputes" in slugs


def test_style_coach_skip_and_speaker_guard():
    from slavik_bot import style_coach as sc

    captured = {}

    class FakeLLM:
        async def chat_complete(self, messages, **kwargs):
            captured["user"] = messages[1]["content"]
            return {"content": "[SKIP_COACH]", "model": "opencode-go/glm-5.3-flash"}

    async def _run():
        msgs = [{"msg_id": i, "sender_id": 10 + (i % 2), "sender_name": f"User{i%2}", "text": f"msg {i}"} for i in range(30)]
        res = await sc.generate_style_coach_hint(
            FakeLLM(), chat_id=-1, chat_title="Test", sender_name="z",
            trigger_text="а 5070 ti скока?", recent_msgs=msgs,
        )
        assert res["ok"] is True
        assert res["hint"] == ""
        assert res.get("skipped") is True
        assert "ВАЖНО ПРО АВТОРОВ: сейчас тебе пишет именно z" in captured["user"]
        # Verify 28-message window (msg 2..29 included, not capped at 16)
        assert "msg 5" in captured["user"]

    asyncio.run(_run())


def test_llm_route_health_and_effective_dialogue_route():
    from slavik_bot.config import Settings

    client = llm_mod.LLMClient(Settings())
    assert client.effective_dialogue_route("gpt-6.1-terra") == "gpt-6.1-terra"
    client._mark_model_cooldown("gpt-6.1-terra", 503, "usage_limit_reached")
    assert client.effective_dialogue_route("gpt-6.1-terra") == "opencode-go/glm-5.3-flash"
    rh = client.get_route_health()
    assert rh["effective_dialogue_route"] == "opencode-go/glm-5.3-flash"
    assert "gpt-6.1-terra" in rh["cooldowns"]
    assert rh["cooldowns"]["gpt-6.1-terra"]["retry_after_s"] > 0


def test_turn_ledger_record_artifact():
    from slavik_bot.harness import TurnLedger

    led = TurnLedger(turn_id="t1", requested_model="gpt-6.1-terra")
    led.record_artifact(kind="voice", msg_id=123, voice_id="abc", recipient_msg_id=120)
    assert len(led.artifacts) == 1
    assert led.artifacts[0]["kind"] == "voice"
    assert led.artifacts[0]["voice_id"] == "abc"


def test_sandbox_compose_layers_and_obj_mesh(tmp_path, monkeypatch):
    from PIL import Image
    from slavik_bot import sandbox_worker as sw

    monkeypatch.setattr(sw, "WORKSPACE", tmp_path)
    api = sw.SlavikSandboxAPI()

    # Non-destructive layer compositing
    p1 = tmp_path / "base.png"
    p2 = tmp_path / "sketch.png"
    Image.new("RGBA", (64, 64), (20, 30, 40, 255)).save(p1)
    sk = Image.new("RGBA", (32, 32), (255, 255, 255, 255))
    sk.putpixel((10, 10), (0, 0, 0, 255))
    sk.save(p2)
    orig_bytes = p1.read_bytes()
    out = api.compose_layers(
        [
            {"path": str(p1), "x": 0, "y": 0, "grayscale": True},
            {"path": str(p2), "x": 16, "y": 16, "flip_h": True, "remove_white_bg": True},
        ],
        out_path=str(tmp_path / "out.png"),
    )
    assert out["ok"] is True
    assert out["width"] == 64 and out["height"] == 64
    assert p1.read_bytes() == orig_bytes  # Original file untouched!

    # Real verified 3D .obj mesh
    verts = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
    faces = [(1, 2, 3), (1, 2, 4), (2, 3, 4), (1, 3, 4)]
    mres = api.save_obj_mesh(verts, faces, out_path=str(tmp_path / "tetra.obj"), name="tetra")
    assert mres["ok"] is True
    assert mres["artifact_kind"] == "3d_mesh_obj"
    assert mres["vertices"] == 4 and mres["faces"] == 4
    assert mres["bbox_size"] == [1.0, 1.0, 1.0]
