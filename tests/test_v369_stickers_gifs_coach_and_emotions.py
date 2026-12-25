"""Regression tests for v36.9:
- Custom SystemOne (`jev-1.14`) fallback in `decision_evaluate` when OpenCode Go is in 429 cooldown (keeps emotion_v35 + decision_1 alive).
- Google GenAI `gemini-embedding-2-preview` fallback in `embed_texts` when OpenCode Go is in 429 cooldown (keeps semantic sticker/GIF/memory recall alive).
- StyleCoach intra-provider failover (`custom/glm-5.3-flash` -> `custom/glm-5.4` / `custom/gemini-4-helium`), fast reasoning_effort, and media/burst-preserving `_director_tail`.
- Junk sticker filtering, meme-vault screenshot filtering, cross-chat safe public-group GIF matching (zero DM leak, zero NSFW leak into SFW chats).
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import llm as llm_mod
from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import build_dynamic_context_block
from slavik_bot.sticker_gif_engine import (
    is_junk_sticker,
    is_meme_vault_candidate,
    is_nsfw_media_row,
    search_gifs_hybrid,
)


def _make_llm(*, oc_key: str = "oc-k", gkeys: tuple[str, ...] = ("gk-1",), custom_models: str = "glm-5.3-flash,glm-5.4,gemini-4-helium,jev-1.14"):
    st = Settings(
        opencode_go_api_key=oc_key,
        google_genai_api_keys=gkeys,
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="ck-1",
        custom_llm_models=custom_models,
    )
    return llm_mod.LLMClient(st)


@pytest.mark.asyncio
async def test_v369_decision_evaluate_uses_custom_jev_when_opencode_cooled(monkeypatch):
    client = _make_llm()
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", time.monotonic() + 3600.0)
    assert client.is_opencode_go_cooled() is True
    assert client.has_custom_systemone() is True

    captured = {}

    class _FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {
                "model": "jev-1.14",
                "answers": {
                    "affect": {"choice": "joy", "probabilities": {"hold": 0.1, "joy": 0.9}, "type": "choice"},
                    "restraint": {"noul": 0.05, "type": "noul"},
                },
                "usage": {"input_tokens": 120, "output_tokens": 20},
            }

    async def _fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        return _FakeResp()

    monkeypatch.setattr(client._http, "post", _fake_post)
    res = await client.decision_evaluate(
        "Чат: тест",
        {"affect": {"type": "choice", "instructions": "эмоция?", "criteria": {"hold": "нет", "joy": "да"}}},
        model="gemini-decision-2",
        session_key="emotion_v35",
        timeout=4.0,
        allow_short_timeout=True,
        excluded_models={"scaledown"},
    )
    assert captured["url"] == "https://api.ikhdev.net/v1/systemone"
    assert captured["json"]["model"] == "jev-1.14"
    assert res["model"] == "custom/jev-1.14"
    assert res["answers"]["affect"]["probabilities"]["joy"] == 0.9


@pytest.mark.asyncio
async def test_v369_embed_texts_falls_back_to_google_genai_when_opencode_cooled(monkeypatch):
    client = _make_llm(gkeys=("gk-a", "gk-b"))
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", time.monotonic() + 3600.0)
    assert client.has_google_embeddings() is True
    assert client.has_embeddings_available() is True

    calls = []

    class _FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data
            self.text = str(data)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._data

    async def _fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, json))
        if "batchEmbedContents" in url:
            return _FakeResp(200, {"embeddings": [{"values": [0.1] * 768}, {"values": [0.2] * 768}]})
        return _FakeResp(200, {"embedding": {"values": [0.3] * 768}})

    monkeypatch.setattr(client._http, "post", _fake_post)
    single = await client.embed_texts(["кот в очках"], dimensions=768)
    assert len(single) == 1 and len(single[0]) == 768
    assert "gemini-embedding-2-preview:embedContent" in calls[0][0]

    batch = await client.embed_texts(["стикер 1", "стикер 2"], dimensions=768)
    assert len(batch) == 2 and len(batch[1]) == 768
    assert "gemini-embedding-2-preview:batchEmbedContents" in calls[1][0]


def test_v369_style_coach_custom_failover_and_director_tail():
    client = _make_llm()
    # Simulate OpenCode Go 429 cooldown
    client._opencode_429_until = time.monotonic() + 3600.0
    assert client.is_opencode_go_cooled() is True

    # custom/glm-5.3-flash must fail over to custom/glm-5.4 (NOT empty string!)
    fb_flash = sc._style_coach_fallback_model("custom/glm-5.3-flash", client)
    assert fb_flash == "custom/glm-5.4"

    # custom/gemini-4-helium fails over to custom/glm-5.4 when opencode-go is cooled
    fb_hel = sc._style_coach_fallback_model("custom/gemini-4-helium", client)
    assert fb_hel == "custom/glm-5.4"

    # custom/glm-5.4 uses fast 'none' effort for StyleCoach, 'low' for consult
    assert sc._style_effort_for_model("custom/glm-5.4", is_consult=False) == "none"
    assert sc._style_effort_for_model("custom/glm-5.4", is_consult=True) == "low"
    assert sc._style_effort_for_model("opencode-go/glm-5.4", is_consult=False) == "low"
    assert sc._style_effort_for_model("custom/gemini-4-helium", is_consult=False) == "minimal"

    # _director_tail stays within <=360 overhead, preserves all test invariants, and nudges media + burst ||
    hint = "Короткий панч + [sticker: 5213006896138595569]"
    tail = sc.format_style_coach_tail_block(hint, intensity="sharp")
    assert len(tail) - len(hint) <= 360
    assert "прямо из роли" in tail
    assert "покаяний" in tail
    assert "Поручение доведи до результата" in tail
    assert "[sticker: id]" in tail and "||" in tail
    assert "«" not in tail and "»" not in tail

    tail_no_burst = sc.format_style_coach_tail_block(hint, intensity="sharp", is_dm=True, allow_burst=False)
    assert "Двойной ход — через ||" not in tail_no_burst


def test_v369_junk_sticker_and_meme_vault_filters():
    assert is_junk_sticker({"description": "Тёмный круг с надписью «@TgSticker»; изображение стикера", "ocr_text": "@TgSticker"}) is True
    assert is_junk_sticker({"description": "Размытое белое изображение с оранжевыми и жёлтыми пятнами"}) is True
    assert is_junk_sticker({"description": "Кота в очках держат с раскинутыми лапами; реакция на крутость", "ocr_text": "@ya_Jewer2004"}) is False

    # Game/player screenshots & plain photos must NOT pollute 'ЛОКАЛЬНЫЕ МЕМЫ ЭТОГО ЧАТА'
    assert is_meme_vault_candidate({
        "source_kind": "auto",
        "media_kind": "photo",
        "title": "Скриншот мобильного музыкального приложения с тёмным интерфейсом",
        "tags": "фото, Греческий Цифра",
        "vision_desc": "Скриншот мобильного музыкального приложения: список треков",
    }) is False
    assert is_meme_vault_candidate({
        "source_kind": "auto",
        "media_kind": "photo",
        "title": "Фото экрана игрового интерфейса на тёмном фоне",
        "tags": "фото, Agnes",
        "vision_desc": "Скриншот текстовой игры EraUma v3.402",
    }) is False
    assert is_meme_vault_candidate({
        "source_kind": "auto",
        "media_kind": "photo",
        "title": "Аниме-персонаж с тёмно-синими волосами",
        "tags": "фото, Qita-",
        "vision_desc": "Аниме-девушка в красном свитере улыбается в кадр",
    }) is False
    # Actual memes and stickers MUST pass!
    assert is_meme_vault_candidate({
        "source_kind": "auto",
        "media_kind": "photo",
        "title": "Мем с удивлённым рыжим котом и надписью «ЧЕГО?!»",
        "tags": "фото, мем",
        "vision_desc": "Мем: рыжий кот с надписью «ЧЕГО?!»",
    }) is True
    assert is_meme_vault_candidate({
        "source_kind": "manual",
        "media_kind": "photo",
        "title": "Локальная шутка про бусти",
        "tags": "бусти",
        "vision_desc": "Макс улыбается",
    }) is True
    assert is_nsfw_media_row({"description": "Мужчина удручён: «Это, блять, не чат, а порностудия»"}) is True
    assert is_nsfw_media_row({"description": "Тренер аплодирует трибунам на стадионе, радость"}) is False


@pytest.mark.asyncio
async def test_v369_cross_chat_safe_gifs_and_no_dm_or_nsfw_leak(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    try:
        # 1) Public group safe GIF (from chat -100111)
        await db.upsert_saved_gif(
            doc_id=1001, access_hash=1, file_reference_b64="YQ==", chat_scope=-100111,
            source="chat", query_hint="аплодисменты",
            description="Тренер аплодирует трибунам на стадионе, одобрение и поддержка",
            mood_tags="респект одобрение", mime_type="video/mp4", approved=1, vision_done=1,
        )
        # 2) Public group NSFW GIF (from chat -100111)
        await db.upsert_saved_gif(
            doc_id=1002, access_hash=2, file_reference_b64="Yg==", chat_scope=-100111,
            source="chat", query_hint="аплодисменты",
            description="Мужчина удручён: «Это, блять, не чат, а порностудия» — аплодисменты",
            mood_tags="18+", mime_type="video/mp4", approved=1, vision_done=1,
        )
        # 3) Private DM GIF (chat_scope > 0) — MUST NEVER LEAK to any other chat!
        await db.upsert_saved_gif(
            doc_id=1003, access_hash=3, file_reference_b64="Yw==", chat_scope=1529155574,
            source="chat", query_hint="аплодисменты",
            description="Личная гифка аплодисменты из ЛС",
            mood_tags="личное", mime_type="video/mp4", approved=1, vision_done=1,
        )

        # In SFW group -100222: should get ONLY doc 1001 (safe public), NOT 1002 (NSFW) and NOT 1003 (private DM)!
        hits_sfw, _ = await search_gifs_hybrid(
            db, None, query="аплодисменты", chat_id=-100222, limit=5,
            use_vector=False, allow_cross_chat_safe=True, allow_nsfw=False,
        )
        assert [int(x["doc_id"]) for x in hits_sfw] == [1001]

        # In NSFW group -100333: may get 1001 and 1002, STILL NEVER 1003 (private DM)!
        hits_nsfw, _ = await search_gifs_hybrid(
            db, None, query="аплодисменты", chat_id=-100333, limit=5,
            use_vector=False, allow_cross_chat_safe=True, allow_nsfw=True,
        )
        ids_nsfw = {int(x["doc_id"]) for x in hits_nsfw}
        assert ids_nsfw == {1001, 1002}
        assert 1003 not in ids_nsfw
    finally:
        await db.close()


def test_v369_dynamic_context_restores_live_sticker_prompt():
    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "Test", "allow_stickers": 1},
        owner_id=1,
        owner_username="embir1",
        sender_id=2,
        sender_name="Алексей",
        sender_username="alex",
        summary_row={},
        matched_lore=[],
        matched_stickers=[{"doc_id": 5213006896138595569, "alt_emoji": "😎", "pack_short": "slavik_sweet_pack", "description": "Крутой кот"}],
        matched_gifs=[{"doc_id": 1001, "description": "Тренер аплодирует"}],
    )
    assert "Ответный стикер или GIF — полноценный живой ход в 1 шаг" in dyn
    assert "не заменяй сухой строкой" in dyn
