"""v36.3: Playful 18+ art framing skill, moderation='low' for allow_nsfw=1 chats, and self_look / no_refs consistency."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.persona import DEFAULT_PERSONAS, SELF_LORE, build_static_system_prompt
from slavik_bot.skills_forge import _BUILTIN_SKILL_SLUGS
from slavik_bot.tool_domains.primitives import exec_read_skill

CID = -100363
V3602_NEW_SCENE_CHARS = 9998

# Minimal valid 1x1 PNG bytes for /images/edits test
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def test_art_18plus_skill_is_discoverable_and_referenced():
    assert "art_18plus_framing" in _BUILTIN_SKILL_SLUGS
    listing = exec_read_skill()
    assert "`art_18plus_framing`" in listing
    body = exec_read_skill(name="art_18plus_framing")
    assert "moderation=\"low\"" in body or 'moderation="low"' in body
    assert "headscissors" in body
    assert "21+" in body
    art_ref = exec_read_skill(name="art_and_references")
    assert "art_18plus_framing" in art_ref


def test_persona_self_look_aliases_and_nsfw_art_guidance():
    self_look = next(it for it in SELF_LORE if it["slug"] == "self_look")
    assert "сгенерировать как ты" in self_look["aliases"]
    assert "нарисуй как ты" in self_look["aliases"]

    p = DEFAULT_PERSONAS[0]
    nsfw_sys = build_static_system_prompt(p, {"chat_id": CID, "allow_nsfw": 1}, [])
    sfw_sys = build_static_system_prompt(p, {"chat_id": CID, "allow_nsfw": 0}, [])
    assert "read_skill('art_18plus_framing')" in nsfw_sys
    assert "read_skill('art_18plus_framing')" not in sfw_sys


@pytest.mark.asyncio
async def test_art_director_context_skips_self_look_on_no_refs_or_alternate_look(tmp_path: Path):
    db = Database(tmp_path / "v363.db")
    await db.connect()
    try:
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")
        st = Settings(db_path=tmp_path / "v363.db", cliproxy_api_key="k")
        pipe = ArtPipeline(settings=st, db=db, llm=SimpleNamespace(), sender=None, quotas=None)  # type: ignore[arg-type]

        canon_default, _, _ = await pipe.art_director_context(
            CID, allow_nsfw=True, order_text="нарисуй как ты бегаешь по лесу", no_refs=False
        )
        assert "Как он выглядит на картинках" in canon_default
        assert "Рисование" in canon_default

        canon_no_refs, _, _ = await pipe.art_director_context(
            CID, allow_nsfw=True, order_text="нарисуй как ты бегаешь по лесу", no_refs=True
        )
        assert "Как он выглядит на картинках" not in canon_no_refs
        assert "Рисование" in canon_no_refs

        canon_alt, _, _ = await pipe.art_director_context(
            CID,
            allow_nsfw=True,
            order_text="Славик, нарисуй себя на кухне",
            no_refs=False,
            requester_preferences={"slavik_look": "всегда рисовать Славика парнем"},
            requester_name="Усатый Шпион",
        )
        assert "Как он выглядит на картинках" not in canon_alt
        assert "всегда рисовать Славика парнем" in canon_alt
        assert "Рисование" in canon_alt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_prompt_master_nsfw_rule_within_char_budget(tmp_path: Path):
    db = Database(tmp_path / "v363_pm.db")
    await db.connect()
    try:
        calls: list[dict] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                calls.append({"messages": messages, **kw})
                return {"content": json.dumps({"prompt": "Scene, Medium & Mood: anime comedy tavern"})}

        st = Settings(db_path=tmp_path / "v363_pm.db", cliproxy_api_key="k")
        pipe = ArtPipeline(settings=st, db=db, llm=_LLM(), sender=None, quotas=None)  # type: ignore[arg-type]

        for allow_nsfw in (0, 1):
            calls.clear()
            await pipe.run_prompt_master("сцена в таверне", {"chat_id": CID, "allow_nsfw": allow_nsfw}, "Айзек", [])
            sys_txt = calls[0]["messages"][0]["content"]
            assert len(sys_txt) <= V3602_NEW_SCENE_CHARS, f"allow_nsfw={allow_nsfw}: {len(sys_txt)} > {V3602_NEW_SCENE_CHARS}"
            if allow_nsfw:
                assert "не стерилизуй" in sys_txt
                assert "без наготы" in sys_txt
            else:
                assert "СТРОГО SFW" in sys_txt
            # Universal occlusion-first 3D staging + v36.4 Reach Geometry invariants
            assert "скрыты преградой/кадром" in sys_txt
            assert "НЕ вытаскивай скрытую ногу/руку с другой стороны чужого тела" in sys_txt
            assert "без прохода сквозь тела" in sys_txt
            assert "каждую конечность описывай 1 раз" in sys_txt
            assert "нескрещённые позы с разницей высоты/глубины" in sys_txt
            assert "в пределах реальной длины конечности" in sys_txt
            assert "без «резиновых» вытянутых ног/рук" in sys_txt
            assert "названных там существ/героев" in sys_txt

        # v36.4: Muse charm bridge in ideas_block & MUSE_ART_SYS_PROMPT
        calls.clear()
        await pipe.run_prompt_master(
            "крыша на закате и рыжий кот",
            {"chat_id": CID, "allow_nsfw": 0},
            "Айзек",
            [],
            creative_ideas="Бельё на верёвке, герань, прищуренный хохот.",
            creative_source="Muse",
        )
        user_txt = calls[0]["messages"][1]["content"]
        assert "2–3 живые бытовые детали обстановки" in user_txt
        assert "полный пик комедии/эмоций" in user_txt
        assert "геометрии досягаемости" in user_txt
        from slavik_bot.art_evidence import MUSE_ART_SYS_PROMPT
        assert "2–3 живые обжитые бытовые детали места" in MUSE_ART_SYS_PROMPT
        assert "прищуренный хохот" in MUSE_ART_SYS_PROMPT
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_visual_qa_enforces_anatomy_defects_and_medium_effort_on_single_ref(tmp_path: Path):
    db = Database(tmp_path / "v363_qa.db")
    await db.connect()
    try:
        calls: list[dict] = []

        class _LLM:
            def __init__(self, reply: dict):
                self.reply = reply

            async def chat_complete(self, messages, **kw):
                calls.append({"messages": messages, **kw})
                return {"content": json.dumps(self.reply, ensure_ascii=False)}

        st = Settings(db_path=tmp_path / "v363_qa.db", cliproxy_api_key="k")

        # 1) Single-ref scene must run at reasoning_effort="medium" and prompt must enforce physical 3D skeleton over prompt
        llm_ok = _LLM({"ok": True, "severity": "none", "transcribed_text": [], "visible_text_count": 0, "problems": [], "anatomy_observations": []})
        pipe_ok = ArtPipeline(settings=st, db=db, llm=llm_ok, sender=None, quotas=None)  # type: ignore[arg-type]
        ok, _ = await pipe_ok.visual_qa_check(
            _TINY_PNG, "image/png", "scene", "gpt-6.1-terra", True,
            ref_images=[(_TINY_PNG, "image/png")],
        )
        assert ok is True
        assert calls[0]["reasoning_effort"] == "medium"
        qa_txt = calls[0]["messages"][0]["content"][0]["text"]
        assert "Физическая 3D-анатомия ВСЕГДА главнее промпта генератора" in qa_txt
        assert "ровно 2 руки от плеч до кистей и ровно 2 ноги" in qa_txt
        assert "телепортация конечности" in qa_txt
        assert "«резиновая» нога/рука" in qa_txt
        assert "недосчёт 2–4 пальцев" in qa_txt
        assert "ровно 4 лапы" in qa_txt

        # 2) Any `assessment="defect"` in anatomy_observations MUST force ok=False even if VLM hedged ok=True / severity="minor"!
        calls.clear()
        llm_hedge = _LLM({
            "ok": True,
            "severity": "minor",
            "transcribed_text": [],
            "visible_text_count": 0,
            "problems": [],
            "anatomy_observations": [
                {"region": "Демоница — правая нога", "visible": "голень телепортировалась за спину рыцаря", "assessment": "defect"}
            ],
            "repair_hint": "Keep her far lower leg occluded behind his armor instead of emerging behind his back.",
        })
        pipe_hedge = ArtPipeline(settings=st, db=db, llm=llm_hedge, sender=None, quotas=None)  # type: ignore[arg-type]
        ok2, hint2 = await pipe_hedge.visual_qa_check(_TINY_PNG, "image/png", "scene", "gpt-6.1-terra", True)
        assert ok2 is False
        assert "Демоница — правая нога" in hint2 and "телепортировалась" in hint2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_generate_image_moderation_low_only_in_nsfw_and_400_fallback():
    llm = LLMClient(Settings(cliproxy_api_key="k"))
    seen_json: list[dict] = []
    seen_data: list[dict] = []

    async def fake_post(url, **kw):
        if "/images/generations" in url:
            body = dict(kw.get("json") or {})
            seen_json.append(body)
            # Simulate first call rejecting moderation -> must retry cleanly without moderation
            if len(seen_json) == 1 and body.get("moderation") == "low":
                return httpx.Response(400, text="unknown parameter: moderation", request=httpx.Request("POST", url))
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(_TINY_PNG).decode()}]},
                request=httpx.Request("POST", url),
            )
        if "/images/edits" in url:
            data = dict(kw.get("data") or {})
            seen_data.append(data)
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(_TINY_PNG).decode()}]},
                request=httpx.Request("POST", url),
            )
        raise AssertionError(f"Unexpected URL: {url}")

    llm._http.post = fake_post  # type: ignore[method-assign]
    try:
        # 1) allow_nsfw=True on /images/generations -> sends moderation="low", strips on 400 and succeeds
        await llm.generate_image("playful anime scene", model="gpt-image-2.6", allow_nsfw=True)
        assert seen_json[0].get("moderation") == "low"
        assert "moderation" not in seen_json[1]

        # 2) allow_nsfw=False on /images/generations -> never sends moderation
        seen_json.clear()
        await llm.generate_image("quiet landscape", model="gpt-image-2.6", allow_nsfw=False)
        assert "moderation" not in seen_json[0]

        # 3) allow_nsfw=True vs False on /images/edits
        await llm.generate_image(
            "playful edit", ref_images=[(_TINY_PNG, "image/png")], model="gpt-image-2.6", allow_nsfw=True
        )
        assert seen_data[-1].get("moderation") == "low"
        await llm.generate_image(
            "sfw edit", ref_images=[(_TINY_PNG, "image/png")], model="gpt-image-2.6", allow_nsfw=False
        )
        assert "moderation" not in seen_data[-1]
    finally:
        await llm.close()
