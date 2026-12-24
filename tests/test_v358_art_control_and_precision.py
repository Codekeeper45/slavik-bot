from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from slavik_bot import art_evidence
from slavik_bot.art_pipeline import ArtPipeline, _extract_isolation_crop
from slavik_bot.burst_sender import split_into_burst
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.image_utils import resolve_art_director_model
from slavik_bot.style_coach import generate_style_coach_hint


def _png_bytes(w: int = 320, h: int = 180) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (80, 110, 140)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_composition_survives_art_job_and_solo_makes_zero_advisor_calls(tmp_path: Path):
    db = Database(tmp_path / "comp_v358.db")
    await db.connect()
    concept_calls: list[dict] = []
    sent_captions: list[str] = []

    class _StubLLM:
        custom_base_url = "https://api.ikhdev.net/v1"
        custom_api_key = "sk-test"
        custom_models = ["gemini-4-helium"]

        async def chat_complete(self, messages, **kw):
            sk = kw.get("session_key", "")
            if sk == "art_concepts":
                concept_calls.append(dict(kw, messages=messages))
                return {"content": "1. Идея от Helium.", "model": "custom/gemini-4-helium"}
            return {
                "content": json.dumps({
                    "intent": "нарисовать сцену",
                    "idea": "герой в баре",
                    "style": "clean anime cel shading",
                    "aspect_ratio": "16:9",
                    "cast": ["Hero: anime man"],
                    "staging": ["Герой в центре"],
                    "prompt": "Scene & Framing: Gothic bar.",
                    "checklist": ["Герой в кадре"],
                })
            }

        async def generate_image(self, prompt, ref_images=None, model=None, meta_out=None, **kw):
            if isinstance(meta_out, dict):
                meta_out.update({"actual_model": "gpt-image-2.6", "used_refs": bool(ref_images), "degraded_no_refs": False})
            return _png_bytes(), "image/png"

    class _StubSender:
        async def send_file_safe(self, client, chat_id, file_obj, caption="", **kw):
            sent_captions.append(caption)
            return 9001

        async def send_burst(self, *a, **kw):
            return [9002]

    try:
        await db.upsert_chat(-100777, "TestArt")
        await db.set_setting("visual_qa_enabled", "0")
        await db.set_setting("art_concepts_enabled", "1")
        st = Settings(db_path=tmp_path / "comp_v358.db", cliproxy_api_key="cp-key")
        pipe = ArtPipeline(settings=st, db=db, llm=_StubLLM(), sender=_StubSender(), quotas=None)

        # 1. composition="solo" MUST persist into job.ask & _task_specs and make ZERO calls to art_concepts!
        job = pipe.spawn_background_art(
            client=None,
            chat={"chat_id": -100777, "title": "TestArt", "allow_nsfw": 0},
            chat_id=-100777,
            reply_to_msg_id=10,
            user_id=1,
            user_name="Embro",
            raw_request="просто портрет рыцаря",
            ask={"msg_id": 10, "author": "Embro", "text": "нарисуй рыцаря", "composition": "solo"},
        )
        assert job.ask.get("composition") == "solo"
        spec = next(spec for j, spec in pipe._task_specs.values() if j.job_id == job.job_id)
        assert spec["ask"].get("composition") == "solo"
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done"
        assert concept_calls == []

        # 2. DM chat with composition="creative" MUST NOT leak DM history (`order_ctx`) into concepts brief!
        await db.upsert_chat(1529155574, "Embro", chat_type="dm")
        await db.save_message(
            chat_id=1529155574,
            msg_id=500,
            sender_id=1529155574,
            sender_name="Embro",
            sender_username="Embro",
            reply_to_msg_id=None,
            text="СЕКРЕТНАЯ_ЛИЧНАЯ_РЕПЛИКА_12345",
            media_type="",
            media_desc="",
            is_bot=False,
        )
        job_dm = pipe.spawn_background_art(
            client=None,
            chat={"chat_id": 1529155574, "title": "Embro", "chat_type": "dm", "allow_nsfw": 0},
            chat_id=1529155574,
            reply_to_msg_id=501,
            user_id=1529155574,
            user_name="Embro",
            raw_request="кот в скафандре на луне",
            ask={"msg_id": 501, "author": "Embro", "text": "нарисуй кота", "composition": "creative"},
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job_dm.status == "done"
        assert len(concept_calls) == 1
        sent_brief = concept_calls[0]["messages"][1]["content"]
        assert "кот в скафандре на луне" in sent_brief
        assert "СЕКРЕТНАЯ_ЛИЧНАЯ_РЕПЛИКА_12345" not in sent_brief
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_supervisor_model_override_priority_for_director_vs_qa(tmp_path: Path):
    db = Database(tmp_path / "prio_v358.db")
    await db.connect()
    try:
        st = Settings(db_path=tmp_path / "prio_v358.db", default_aux_model="aux-default")
        await db.set_setting("vision_model", "custom/muse-ember-1.1")
        await db.set_setting("art_director_model", "gpt-6.1-terra")

        chat_with_override = {"chat_id": -1001, "supervisor_model_override": "custom/gemini-4-helium"}
        chat_plain = {"chat_id": -1002}

        # Art Director honors per-chat supervisor_model_override FIRST, then global art_director_model
        assert await resolve_art_director_model(db, chat_with_override, st, include_chat_override=True) == "custom/gemini-4-helium"
        assert await resolve_art_director_model(db, chat_plain, st, include_chat_override=True) == "gpt-6.1-terra"

        # Art QA uses global art_director_model (decoupled from per-chat prompt override)
        assert await resolve_art_director_model(db, chat_with_override, st, include_chat_override=False) == "gpt-6.1-terra"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_degraded_no_refs_fallback_does_not_claim_refs_in_caption_or_db(tmp_path: Path):
    db = Database(tmp_path / "degraded_v358.db")
    await db.connect()
    ref_file = tmp_path / "hero_ref.png"
    ref_file.write_bytes(_png_bytes(200, 200))
    sent_captions: list[str] = []

    class _DegradingLLM:
        async def chat_complete(self, messages, **kw):
            return {
                "content": json.dumps({
                    "intent": "портрет героя",
                    "idea": "герой",
                    "style": "anime",
                    "aspect_ratio": "1:1",
                    "cast": ["Hero: from Image 1"],
                    "staging": ["Герой в центре"],
                    "prompt": "Scene & Framing: Hero portrait.",
                    "checklist": ["Герой"],
                })
            }

        async def generate_image(self, prompt, ref_images=None, model=None, meta_out=None, **kw):
            if isinstance(meta_out, dict):
                meta_out.update({
                    "actual_model": "fallback-text-image-model",
                    "used_refs": False,
                    "degraded_no_refs": True,
                })
            return _png_bytes(), "image/png"

    class _StubSender:
        async def send_file_safe(self, client, chat_id, file_obj, caption="", **kw):
            sent_captions.append(caption)
            return 9501

        async def send_burst(self, *a, **kw):
            return [9502]

    try:
        await db.upsert_chat(-100888, "DegChat")
        await db.set_setting("visual_qa_enabled", "0")
        await db.set_setting("art_concepts_enabled", "0")
        st = Settings(db_path=tmp_path / "degraded_v358.db", cliproxy_api_key="cp-key")
        pipe = ArtPipeline(settings=st, db=db, llm=_DegradingLLM(), sender=_StubSender(), quotas=None)

        job = pipe.spawn_background_art(
            client=None,
            chat={"chat_id": -100888, "title": "DegChat", "allow_nsfw": 0},
            chat_id=-100888,
            reply_to_msg_id=12,
            user_id=1,
            user_name="Embro",
            raw_request="нарисуй героя с рефа",
            extra_ref_paths=[ref_file],
            ask={"msg_id": 12, "author": "Embro", "text": "нарисуй героя", "composition": "solo"},
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done"
        assert job.model == "fallback-text-image-model"
        assert job.refs_count == 0
        # Caption must NOT falsely attribute hero_ref.png as used when degraded_no_refs=True!
        assert "hero_ref.png" not in (sent_captions[0] or "")
        saved = await db.get_art_generation(-100888, 9501)
        assert saved is not None
        assert saved["model"] == "fallback-text-image-model"
        assert saved["refs"] == []
    finally:
        await db.close()


def test_extract_isolation_crop_protects_single_refs():
    # Plain legacy box without isolate_subject + reason is rejected so single refs stay intact
    assert _extract_isolation_crop({"1": [100, 100, 600, 900]}, 1) is None
    assert _extract_isolation_crop([{"slot": 1, "operation": "crop", "reason": "tighter", "box": [10, 10, 500, 500]}], 1) is None
    assert _extract_isolation_crop([{"slot": 1, "operation": "isolate_subject", "reason": "", "box": [10, 10, 500, 500]}], 1) is None

    # Valid explicit multi-subject isolation IS accepted
    valid = [{"slot": 2, "operation": "isolate_subject", "subject": "Famm Sul", "reason": "multiple characters in source", "box": [120, 30, 650, 980]}]
    assert _extract_isolation_crop(valid, 2) == [120, 30, 650, 980]
    assert _extract_isolation_crop(valid, 1) is None


@pytest.mark.asyncio
async def test_long_ref_notes_and_qa_crop_labeling_preserved(tmp_path: Path):
    db = Database(tmp_path / "qa_v358.db")
    await db.connect()
    seen_qa: list[list] = []

    class _CaptureQALLM:
        async def chat_complete(self, messages, **kw):
            seen_qa.append(messages[0]["content"])
            return {
                "content": json.dumps({
                    "visible_text_count": 0,
                    "transcribed_text": [],
                    "neighbor_preserved": True,
                    "anatomy_observations": [
                        {"region": "Famm Sul left hand", "visible": "thumb visible, fingers behind mug", "assessment": "uncertain"}
                    ],
                    "ok": True,
                    "severity": "none",
                    "problems": [],
                    "missing_people": [],
                    "unverified_resemblance": [],
                    "repair_hint": "",
                })
            }

    try:
        st = Settings(db_path=tmp_path / "qa_v358.db", cliproxy_api_key="cp-key")
        pipe = ArtPipeline(settings=st, db=db, llm=_CaptureQALLM(), sender=None, quotas=None)
        long_notes = "Image 1: " + ("детальное описание мимики и роли рефа " * 25) + "ХВОСТ_НЕ_ОБРЕЗАН"
        assert len(long_notes) > 800

        ok, hint = await pipe.visual_qa_check(
            _png_bytes(1536, 896),
            "image/png",
            "Scene & Framing: Wide bar.",
            "gpt-6.1-terra",
            False,
            ref_notes=long_notes,
            ref_images=[(_png_bytes(256, 256), "image/png")],
            ref_labels=["Image 1: Famm Sul"],
        )
        assert ok is True
        assert hint == ""
        qa_text = seen_qa[0][0]["text"]
        assert "ХВОСТ_НЕ_ОБРЕЗАН" in qa_text
        assert "УВЕЛИЧЕННЫЕ ФРАГМЕНТЫ ТОГО ЖЕ РЕЗУЛЬТАТА" in qa_text
        assert "uncertain" in qa_text
    finally:
        await db.close()


def test_dm_burst_protects_multiline_bullet_paragraphs_and_style_coach_single_msg():
    mixed_list = "Вот два рабочих варианта:\n- Первый вариант с объяснением.\n- Второй вариант с деталями.\n\nЯ бы брал второй."
    assert len(split_into_burst(mixed_list, burst_enabled=True, max_burst=3, is_dm=True)) == 1

    calls: list[dict] = []

    class _CapLLM:
        async def chat_complete(self, messages, **kw):
            calls.append({"sys": messages[0]["content"]})
            return {"content": "короткий ответ"}

    asyncio.run(
        generate_style_coach_hint(
            _CapLLM(),
            chat_id=1529155574,
            chat_title="Embro",
            sender_name="Embro",
            trigger_text="привет",
            recent_msgs=[],
            is_owner=True,
            is_dm=True,
            allow_burst=False,
            owner_id=1529155574,
        )
    )
    assert "НЕ используй `||`" in calls[0]["sys"]
