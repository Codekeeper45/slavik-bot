"""Tests for v12.1.0 Sticker & GIF Intelligence Upgrade (Variant A)."""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from slavik_bot import sticker_gif_engine as sge
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import DEFAULT_PERSONAS, build_dynamic_context_block, build_static_system_prompt
from slavik_bot.style_coach import build_style_coach_context
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


def _sample_rgba(color=(220, 80, 60, 255)) -> Image.Image:
    im = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    for x in range(20, 108):
        for y in range(20, 108):
            im.putpixel((x, y), color)
    return im


def test_constitution_budgets_after_variant_a_upgrade():
    fake_st = [
        {"doc_id": i, "alt_emoji": "🔥", "pack_short": f"p{i}", "pack_title": "x" * 24, "description": "d" * 85, "vision_done": 1}
        for i in range(1, 13)
    ]
    sys_p = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_nsfw": 1, "allow_stickers": 1}, fake_st)
    schema_sz = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert len(sys_p) <= 18500, f"static_sys exceeded budget: {len(sys_p)}/18500"
    assert schema_sz < 31100, f"TOOL_SCHEMAS exceeded budget: {schema_sz}/31100"

    st_schema = next(s for s in TOOL_SCHEMAS if s["function"]["name"] == "send_sticker")
    props = st_schema["function"]["parameters"]["properties"]
    assert {"kind", "doc_id", "query", "emoji", "pack", "live_search", "caption"} <= set(props)
    assert props["kind"]["enum"] == ["sticker", "gif"]


def test_format_all_sticker_packs_summary_shows_all_packs_no_10_cap():
    stickers = [
        {"doc_id": i * 100 + j, "pack_short": f"pack_{i:02d}", "pack_title": f"Пак {i:02d}", "description": f"Описание стикера {i}", "vision_done": 1, "chat_scope": 0}
        for i in range(1, 21)
        for j in range(5)
    ]
    stickers.append({"doc_id": 99999, "pack_short": "chat_local", "pack_title": "Чат", "description": "локальный стикер", "vision_done": 1, "chat_scope": -100123})
    summary = sge.format_all_sticker_packs_summary(stickers, max_chars=900)
    assert "всего 20 паков (100 стик. + 1 из чата)" in summary
    assert "pack_01" in summary and "pack_20" in summary


def test_blind_detection_and_contact_sheet_and_ru_to_en_gif_query():
    assert sge.is_blind_sticker_desc({"pack_title": "Lady Noir", "pack_short": "MiladyNoir", "description": "Lady Noir (🚗)", "vision_done": 0}) is True
    assert sge.is_blind_sticker_desc({"pack_title": "Lady Noir", "pack_short": "MiladyNoir", "description": "кошка удивлённо смотрит вбок", "vision_done": 1}) is False
    assert sge.is_blind_gif_desc({"description": "", "vision_done": 0}) is True
    assert sge.is_blind_gif_desc({"description": "кот скептически щурится в камеру", "vision_done": 1}) is False

    sheet = sge.build_labeled_contact_sheet([_sample_rgba(), _sample_rgba((40, 160, 220, 255))], cols=2, tile_size=128)
    assert sheet[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(sheet)) as im:
        assert im.width > 200 and im.height > 120

    assert "facepalm" in sge.to_gif_search_query("рукалицо")
    assert "cat" in sge.to_gif_search_query("кот подозрение")
    assert sge.to_gif_search_query("anime shocked") == "anime shocked"


def test_hybrid_sticker_and_gif_search_isolation_ocr_and_antirepeat(tmp_path):
    async def _run():
        db = Database(tmp_path / "sg.db")
        await db.connect()
        try:
            # Account sticker #1 (blind) vs #2 (Vision + OCR) vs #3 (other chat — must NOT leak!)
            await db.upsert_sticker(101, 1, "", "p1", "Pack 1", "😂", "Pack 1 (😂)", "😂 смех", chat_scope=0, vision_done=0)
            await db.upsert_sticker(102, 2, "", "p2", "Pack 2", "🤨", "кот в шляпе с подозрительным прищуром", "🤨 скепсис прищур", ocr_text="ДОПУСТИМ ТАК", chat_scope=0, vision_done=1)
            await db.upsert_sticker(103, 3, "", "chat_other", "Другой чат", "🤨", "секретный стикер другого чата допустим так", "допустим", ocr_text="ДОПУСТИМ ТАК", chat_scope=-100999, vision_done=1)
            await db.upsert_sticker(104, 4, "", "chat_this", "Этот чат", "🔥", "горящий кот в этом чате", "огонь кринж", chat_scope=-100111, vision_done=1)

            await db.upsert_saved_gif(201, 11, "", chat_scope=0, source="account", description="мужик ест попкорн на диване", mood_tags="попкорн драма", vision_done=1)
            await db.upsert_saved_gif(202, 12, "", chat_scope=-100999, source="chat", description="гифка другого чата с попкорном", mood_tags="попкорн", vision_done=1)

            class _FakeVec:
                async def hybrid_search(self, scope_id, query, kinds=None, limit=10, use_rerank=False):
                    if kinds == ["sticker"] and scope_id == 0 and "подозр" in query.lower():
                        return {"hits": [{"kind": "sticker", "ref_id": 102, "cosine": 0.78}]}
                    if kinds == ["gif"] and scope_id == 0 and "драм" in query.lower():
                        return {"hits": [{"kind": "gif", "ref_id": 201, "cosine": 0.75}]}
                    return {"hits": []}

            rows, sc = await sge.search_stickers_hybrid(db, _FakeVec(), query="допустим так подозрительно", chat_id=-100111, limit=5)
            ids = [r["doc_id"] for r in rows]
            assert 102 == ids[0]
            assert 103 not in ids  # strict cross-chat isolation!
            assert sc > 0.7

            # Anti-repeat cooldown drops recently sent sticker below fresh alternatives
            sge.record_sent_doc(-100111, 102, msg_id=501, kind="sticker")
            assert sge.lookup_sent_msg_doc(-100111, 501) == ("sticker", 102)
            rows_after, _ = await sge.search_stickers_hybrid(db, None, query="", chat_id=-100111, limit=5)
            assert rows_after[-1]["doc_id"] == 102

            # Saved GIF search respects chat isolation
            grows, gsc = await sge.search_gifs_hybrid(db, _FakeVec(), query="драма попкорн", chat_id=-100111, limit=5)
            gids = [r["doc_id"] for r in grows]
            assert gids == [201]
            assert 202 not in gids
            assert gsc > 0.7

            await db.bump_sticker_like(102, 2)
            await db.bump_saved_gif_like(201, 3)
            assert (await db.get_sticker(102))["likes_count"] == 2
            assert (await db.get_saved_gif(201))["likes_count"] == 3
        finally:
            await db.close()

    asyncio.run(_run())


def test_sync_all_account_stickers_and_gifs_full_pack_and_vision_batch(tmp_path):
    async def _run():
        from telethon.tl.functions.messages import (
            GetAllStickersRequest,
            GetFavedStickersRequest,
            GetRecentStickersRequest,
            GetSavedGifsRequest,
            GetStickerSetRequest,
        )
        from telethon.tl.types import DocumentAttributeSticker

        db = Database(tmp_path / "sync.db")
        await db.connect()
        try:
            # Build a 25-sticker pack (> old 20-cap!) + 2 saved GIFs
            buf = io.BytesIO()
            _sample_rgba().save(buf, format="WEBP")
            webp_bytes = buf.getvalue()

            docs = [
                SimpleNamespace(
                    id=5000 + i,
                    access_hash=900 + i,
                    file_reference=b"ref",
                    mime_type="image/webp",
                    size=len(webp_bytes),
                    thumbs=[],
                    attributes=[DocumentAttributeSticker(alt="😎", stickerset=SimpleNamespace(short_name="big_pack"))],
                )
                for i in range(25)
            ]
            gif_docs = [
                SimpleNamespace(
                    id=8000 + i,
                    access_hash=700 + i,
                    file_reference=b"gref",
                    mime_type="video/mp4",
                    size=50000,
                    thumbs=[SimpleNamespace(type="m")],
                )
                for i in range(2)
            ]

            class _FakeClient:
                async def __call__(self, req):
                    if isinstance(req, GetAllStickersRequest):
                        return SimpleNamespace(sets=[SimpleNamespace(id=1, access_hash=2, short_name="big_pack", title="Big Pack")])
                    if isinstance(req, GetStickerSetRequest):
                        return SimpleNamespace(documents=docs, packs=[])
                    if isinstance(req, (GetFavedStickersRequest, GetRecentStickersRequest)):
                        return SimpleNamespace(stickers=[])
                    if isinstance(req, GetSavedGifsRequest):
                        return SimpleNamespace(gifs=gif_docs)
                    raise AssertionError(f"Unexpected req: {req}")

                async def download_media(self, doc, file=bytes, thumb=None):
                    return webp_bytes

            vision_calls = []

            class _FakeLLM:
                async def vision_describe(self, img_bytes, mime_type="", prompt="", model="", **kw):
                    vision_calls.append(len(img_bytes))
                    # Return JSON entries for all 1..16 slots
                    return json.dumps({
                        str(i): {"desc": f"стикер кот #{i} с ухмылкой", "tags": "кот ухмылка крутой", "ocr": f"ТЕКСТ {i}"}
                        for i in range(1, 17)
                    }, ensure_ascii=False)

            indexed = []

            class _FakeVec:
                async def index_items(self, items):
                    indexed.extend(items)
                    return len(items)

            res = await sge.sync_all_account_stickers_and_gifs(
                _FakeClient(),
                db,
                _FakeLLM(),
                Settings(db_path=tmp_path / "sync.db", owner_id=1),
                vec_mem=_FakeVec(),
                describe_with_vision=True,
                max_vision_batches=10,
                batch_size=16,
                enable_ocr=False,
            )
            assert res["packs"] == 1
            assert res["stickers"] == 25  # ALL 25 indexed (no 20-cap!)
            assert res["gifs"] == 2
            assert res["described_stickers"] == 25
            assert res["described_gifs"] == 2
            # 25 stickers -> 2 batches (16 + 9) + 1 GIF batch = 3 Vision calls total!
            assert len(vision_calls) == 3
            assert any(it["kind"] == "sticker" for it in indexed)
            assert any(it["kind"] == "gif" for it in indexed)
        finally:
            await db.close()

    asyncio.run(_run())


def test_variant_a_send_sticker_gif_live_search_and_auto_cache(tmp_path):
    async def _run():
        from telethon.tl.functions.messages import GetInlineBotResultsRequest

        db = Database(tmp_path / "gif.db")
        await db.connect()
        try:
            buf = io.BytesIO()
            _sample_rgba((50, 200, 120, 255)).convert("RGB").save(buf, format="JPEG")
            jpg_bytes = buf.getvalue()

            gif_doc = SimpleNamespace(
                id=777001, access_hash=888, file_reference=b"gf", mime_type="video/mp4", size=40000, thumbs=[SimpleNamespace(type="m")]
            )

            class _FakeClient:
                async def get_input_entity(self, target):
                    return target

                async def __call__(self, req):
                    if isinstance(req, GetInlineBotResultsRequest):
                        return SimpleNamespace(
                            query_id=555,
                            results=[SimpleNamespace(id="res_1", document=gif_doc)],
                        )
                    raise AssertionError(req)

                async def download_media(self, doc, file=bytes, thumb=None):
                    return jpg_bytes

            sent_files = []

            class _FakeSender:
                async def send_file_safe(self, client, chat_id, file_obj, **kw):
                    sent_files.append((chat_id, file_obj, kw))
                    return 9101

            class _FakeLLM:
                async def vision_describe(self, *a, **kw):
                    return json.dumps({"pick": 1, "safe": True, "desc": "кот делает фейспалм", "tags": "кот фейспалм кринж"}, ensure_ascii=False)

            tctx = ToolContext(
                client=_FakeClient(),
                db=db,
                llm=_FakeLLM(),
                sender=_FakeSender(),
                art=SimpleNamespace(),
                quotas=SimpleNamespace(),
                memory=SimpleNamespace(),
                sandbox=SimpleNamespace(),
                fish=None,
                settings=Settings(db_path=tmp_path / "gif.db", owner_id=1),
                chat={"chat_id": -100555, "allow_stickers": 1, "allow_nsfw": 0},
                chat_id=-100555,
                msg_id=42,
                sender_id=1,
                sender_name="Embro",
            )
            ex = ToolExecutor(tctx)
            out = await ex._send_sticker_by_id(0, query="рукалицо", kind="gif")
            assert "Гифка найдена в @gif и отправлена" in out
            assert len(sent_files) == 1
            assert sent_files[0][1] is gif_doc
            assert tctx.sent_media_in_turn is True
            # Auto-cached in saved_gifs for future instant local hits!
            cached = await db.get_saved_gif(777001)
            assert cached is not None
            assert "фейспалм" in cached["description"]
            assert cached["use_count"] == 1
        finally:
            await db.close()

    asyncio.run(_run())


def test_dynamic_context_and_style_coach_include_packs_gifs_and_pacing():
    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "allow_stickers": 1},
        owner_id=1,
        owner_username="Embir1",
        sender_id=2,
        sender_name="User",
        sender_username="u",
        summary_row={},
        matched_lore=[],
        matched_stickers=[{"doc_id": 11, "alt_emoji": "🤨", "pack_short": "p1", "description": "кот щурится", "ocr_text": "ЧЕ"}],
        matched_gifs=[{"doc_id": 22, "description": "попкорн драма"}],
        sticker_packs_summary="всего 15 паков (450 стик.): Пак 1 [p1: 30], Пак 15 [p15: 25]",
    )
    assert "Все паки аккаунта: всего 15 паков" in dyn
    assert "[текст: «ЧЕ»]" in dyn
    assert "GIF id=22 | попкорн драма" in dyn
    assert "kind='gif'" in dyn

    sc_due = build_style_coach_context(
        matched_stickers=[{"doc_id": 11, "alt_emoji": "🤨", "description": "кот щурится", "ocr_text": "ЧЕ"}],
        matched_gifs=[{"doc_id": 22, "description": "попкорн драма"}],
        media_turns_ago=5,
    )
    assert "СТИКЕРЫ ПОД РУКОЙ" in sc_due
    assert "GIF id=22" in sc_due
    assert "давно не было стикера/гифки" in sc_due

    sc_recent = build_style_coach_context(
        matched_stickers=[{"doc_id": 11, "alt_emoji": "🤨", "description": "кот щурится"}],
        media_turns_ago=1,
    )
    assert "давно не было стикера/гифки" not in sc_recent


def test_muse_ember_video_describe_fused_audio_and_429_paid_fallback():
    from slavik_bot.llm import LLMClient

    seen_payloads = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class _FakeHTTP:
        async def post(self, url, headers=None, json=None, timeout=None):
            seen_payloads.append(json)
            if json["model"] == "meta/muse-ember-1.1:free":
                return _FakeResp(429, {"error": {"code": 429, "message": "free-models-per-day"}})
            return _FakeResp(200, {
                "choices": [{"message": {"content": "Мужской голос, на табличке Гемма."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1800, "completion_tokens": 40},
            })

    st = Settings(openrouter_api_key="or-key", default_video_model="openrouter/meta/muse-ember-1.1:free")
    client = LLMClient.__new__(LLMClient)
    client.settings = st
    client._http = _FakeHTTP()
    client._openrouter_headers = lambda: {"Authorization": "Bearer or-key"}
    client._dispatch_usage = lambda **kw: None

    async def fake_prep(video_bytes, **kw):
        return (b"0" * 1024, "video/mp4", {"duration": 6.0, "width": 1280, "height": 720, "vcodec": "h264", "has_audio": False})

    client._prepare_video_for_tinsel = fake_prep

    out = asyncio.run(client.video_describe(b"x" * 1024, include_audio=False))
    assert out["ok"] is True
    assert out["engine"] == "openrouter/meta/muse-ember"
    assert [p["model"] for p in seen_payloads] == ["meta/muse-ember-1.1:free", "meta/muse-ember"]
    assert all(p.get("reasoning") == {"effort": "low"} for p in seen_payloads)
    assert all(p.get("max_tokens") == 8192 for p in seen_payloads)


def test_muse_ember_chat_complete_maps_none_effort_to_minimal():
    from slavik_bot.llm import LLMClient

    seen = []

    class _FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}], "usage": {}}

    class _FakeHTTP:
        async def post(self, url, headers=None, json=None, timeout=None):
            seen.append(json)
            return _FakeResp()

        async def aclose(self):
            return None

    st = Settings(openrouter_api_key="or-key")
    client = LLMClient(st)
    client._http = _FakeHTTP()
    res = asyncio.run(
        client.chat_complete(
            [{"role": "user", "content": "OCR test"}],
            model="openrouter/meta/muse-ember-1.1:free",
            reasoning_effort="none",
            allow_fallback=False,
        )
    )
    asyncio.run(client.close())
    assert res["content"] == "OK"
    assert seen[0]["reasoning"] == {"effort": "minimal"}
    assert "reasoning_effort" not in seen[0]

