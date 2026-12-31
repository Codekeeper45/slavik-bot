"""Regression tests for AI Review #16 fixes (v2.9.4):
1. Forum-topic isolation for `reply_to_message(target_user=...)` (Sharys #5594).
2. Sandbox `SlavikSandboxAPI.read_skill` signature parity (`names=[...]`, `include_api_help=[...]`, #5580).
3. Astral unassigned Unicode (`\U0005fb7f`, #5522) and trailing `∎` (`#5512`) EOS sanitization preserving emojis & Kazakh.
4. `active_model` injection in `build_dynamic_context_block` (#5593) + GPT Terra fallback/pricing.
5. Prompt diet & diligence-first / anti-looping rules without breaking peak-8 SHA-256 digests.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot import art_pipeline, llm, persona, pricing, sandbox_worker, style_coach
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor


def test_fallback_models_use_gpt61_terra_only():
    # Embro, 22.12: helpers fall back to 6.1 Terra too; 5.6 stays only in the price list for old records
    assert llm.FALLBACK_CHAT_MODELS[0] == llm.FALLBACK_VISION_MODELS[0] == "gpt-6.1-terra"
    assert "gpt-5.6-terra" not in llm.FALLBACK_CHAT_MODELS
    assert "gpt-5.6-sol" not in llm.FALLBACK_CHAT_MODELS
    assert "gpt-5.6-terra" not in llm.FALLBACK_VISION_MODELS
    assert "gpt-5.6-terra" in pricing.DEFAULT_MODEL_PRICING


def test_art_pipeline_no_hardcoded_sorry():
    from tests._source_sets import read_source_set
    src = read_source_set("art_pipeline")
    assert "Не вышло с картинкой, сорян" not in src
    assert "Картинка не сгенерировалась" in src


def test_astral_and_tombstone_eos_sanitization():
    # Unassigned Plane 5 BPE token (#5522) removed, emojis & Kazakh untouched
    dirty = "Да тут всё понятно \U0005fb7f🔥 Сәлем, қалайсың?"
    cleaned = SlavikUserbot._clean_final_text(dirty, trigger_text="привет")
    assert "\U0005fb7f" not in cleaned
    assert "🔥" in cleaned and "Сәлем, қалайсың?" in cleaned
    assert SlavikUserbot._text_integrity_issue(dirty, trigger_text="привет")

    # Trailing math EOS tombstone '∎' (#5512) stripped unless in trigger
    assert SlavikUserbot._clean_final_text("Короткий ответ по делу.∎", trigger_text="ну?") == "Короткий ответ по делу."
    assert SlavikUserbot._clean_final_text("Короткий ответ.∎", trigger_text="поставь ∎") == "Короткий ответ.∎"

    # Replacement char stripped
    assert "\ufffd" not in SlavikUserbot._clean_final_text("Нормальный текст\ufffd и точка.", trigger_text="ок")


def test_sandbox_read_skill_accepts_names_and_api_help(monkeypatch):
    repo_skills = Path(__file__).resolve().parent.parent / "skills"
    assert repo_skills.is_dir()
    monkeypatch.setattr(sandbox_worker, "SKILLS_DIR", repo_skills)
    api = sandbox_worker.SlavikSandboxAPI()

    one = api.read_skill("art_and_references")
    assert "Скилл 'art_and_references' не найден" not in one and len(one) > 100

    via_names = api.read_skill(names=["art_and_references"])
    assert via_names == one

    multi = api.read_skill(names=["art_and_references", "video_studio"], include_api_help=["help_api"])
    assert "═══ SKILL: art_and_references ═══" in multi
    assert "═══ SKILL: video_studio ═══" in multi
    assert "═══ SANDBOX API: help_api ═══" in multi

    via_list_pos = api.read_skill(["art_and_references"])
    assert via_list_pos == one


def test_prompt_diet_diligence_and_active_model():
    p = next(x for x in persona.DEFAULT_PERSONAS if x["id"] == "slavik")
    static = persona.build_static_system_prompt(p, {"allow_stickers": 0}, [])
    # Significantly leaner than old ~18.3k prompt while keeping peak-8 deep prompt intact
    assert len(static) < 15700, f"Static prompt unexpectedly long: {len(static)}"
    assert "СНАЧАЛА ДЕЛО, ПОДКОЛ ПОВЕРХ РЕЗУЛЬТАТА" in static
    assert "чистой отдельной строкой" in static

    dyn = persona.build_dynamic_context_block(
        chat={"chat_id": -100123, "title": "Sharys", "chat_type": "supergroup"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=42,
        sender_name="Макс",
        sender_username="max",
        summary_row={},
        matched_lore=[],
        active_model="gpt-6.1-terra",
    )
    assert "Твоя активная модель в этом ходе: gpt-6.1-terra" in dyn
    assert "Не крути один и тот же гэг/образ дольше 1–2 реплик" in style_coach.DEFAULT_STYLE_COACH_PROMPT
    assert "сначала сделай дело" in style_coach.format_style_coach_tail_block("Заход")


@pytest.mark.asyncio
async def test_reply_to_message_target_user_isolated_to_current_forum_topic(tmp_path, monkeypatch):
    db_path = tmp_path / "slavik_forum.db"
    db = Database(db_path)
    await db.connect()
    try:
        cid = -1004455207724
        await db.upsert_chat(cid, "Sharys", "supergroup")
        # Admin posted in subtopic 14794 (NSFW arts) ONLY at first
        await db.save_message(cid, 38075, 0, "Sharys", "", None, "[фото]", is_bot=False, thread_id=14794)
        # Current trigger in General (thread_id=0)
        await db.save_message(cid, 38101, 777, "Участник", "u777", None, "Славик ответь админу", is_bot=False, thread_id=0)

        sent_calls: list[dict] = []

        class _FakeSender:
            def is_own_message(self, _cid, _mid):
                return False

            async def send_burst(self, _client, chat_id, text, reply_to=None, thread_id=0, **_kw):
                sent_calls.append({"chat_id": chat_id, "text": text, "reply_to": reply_to, "thread_id": thread_id})
                return [{"msg_id": 38200 + len(sent_calls), "text": text, "reply_to": reply_to}]

        async def _fake_resolve(_client, _chat_id, topic=None, reply=None):
            row = await db.get_message_by_id(cid, int(reply))
            tid = int((row or {}).get("thread_id") or 0)
            return SimpleNamespace(topic=(0 if tid == 1 else tid), reply=int(reply))

        monkeypatch.setattr("slavik_bot.turn_context.resolve", _fake_resolve)

        settings = Settings(db_path=db_path)
        tc = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=_FakeSender(),
            art=None, fish=None, sandbox=None, settings=settings,
            chat={"chat_id": cid, "allow_tg_links": 1},
            chat_id=cid, msg_id=38101, sender_id=777, sender_name="Участник", thread_id=0,
        )
        ex = ToolExecutor(tc)

        # 1. Must NOT jump into subtopic 14794 behind Slavik's back!
        res1 = json.loads((await ex.execute("reply_to_message", {"target_user": "админ", "text": "Привет"})).splitlines()[0])
        assert res1["ok"] is False
        assert "14794" in res1["error"] and "#38075" in res1["error"]
        assert not sent_calls

        # 2. Now add an admin message in General (thread_id=0) and an even newer one in topic 14794
        await db.save_message(cid, 38090, 0, "Sharys", "", None, "Пост админа в General", is_bot=False, thread_id=0)
        await db.save_message(cid, 38099, 0, "Sharys", "", None, "Новее пост админа в 14794", is_bot=False, thread_id=14794)

        res2 = json.loads((await ex.execute("reply_to_message", {"target_user": "админ", "text": "Отвечаю в General"})).splitlines()[0])
        assert res2["ok"] is True, res2
        assert sent_calls[-1]["reply_to"] == 38090
        assert sent_calls[-1]["thread_id"] == 0

        # 3. Trigger from subtopic 14794 picks #38099 in 14794 (NOT #38090 from General!)
        tc_sub = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=_FakeSender(),
            art=None, fish=None, sandbox=None, settings=settings,
            chat={"chat_id": cid, "allow_tg_links": 1},
            chat_id=cid, msg_id=38105, sender_id=777, sender_name="Участник", thread_id=14794,
        )
        ex_sub = ToolExecutor(tc_sub)
        res3 = json.loads((await ex_sub.execute("reply_to_message", {"target_user": "админ", "text": "Отвечаю в 14794"})).splitlines()[0])
        assert res3["ok"] is True, res3
        assert sent_calls[-1]["reply_to"] == 38099
        assert sent_calls[-1]["thread_id"] == 14794
    finally:
        await db.close()
