"""Art self-check (review 06.12, comic #26583 → #26600/#26613: bubbles left empty, lines shifted, QA said OK).

General contract, no special mode per task:
1. Prompt Master sees the pixels of every loaded reference and returns a checklist of verifiable requirements.
2. The visual self-check ALWAYS receives the result, every reference the generator got (with what to take from it),
   the user request and the checklist.
3. When the self-check finds artifacts, inaccuracies, a forgotten ref or missing text, the job regenerates with the
   findings and checks the new image again; the outcome is recorded where Slavik can read it.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from slavik_bot.art_pipeline import ArtPipeline
from tests.test_v83_art_ref_precision import _setup_db_with_refs, _tiny_png_bytes

CHECKLIST = [
    "Средний кадр: три отдельных текстовых места, ни одно не пустое",
    "Нижний кадр, облако рыжей: «Теперь я как ты, Аруву-сан»",
]


def _images(content) -> int:
    return sum(1 for c in content if isinstance(c, dict) and c.get("type") == "image_url") if isinstance(content, list) else 0


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")


async def _run(tmp_path: Path, qa_answers: list[dict]):
    db, settings, cid, gemma_vid, mistral_vid, _ = await _setup_db_with_refs(tmp_path)
    calls: dict[str, list] = {"pm": [], "qa": [], "gen": []}

    async def _chat_complete(messages, **kw):
        sk = kw.get("session_key")
        if sk == "prompt_master":
            calls["pm"].append(messages[-1]["content"])
            return {"content": json.dumps({
                "idea": "перевод", "aspect_ratio": "1:1", "prompt": "Edit the comic, replace every text element.",
                "include_sender_avatar": False, "participant_names": [], "fandom_queries": [], "web_ref_query": "",
                "checklist": CHECKLIST,
            }, ensure_ascii=False)}
        if sk == "vision_art_qa":
            calls["qa"].append(messages[-1]["content"])
            return {"content": json.dumps(qa_answers[min(len(calls["qa"]) - 1, len(qa_answers) - 1)], ensure_ascii=False)}
        raise AssertionError(f"unexpected LLM call {sk}")

    async def _generate_image(prompt, ref_images=None, model=None):
        calls["gen"].append((prompt, len(ref_images or [])))
        return _tiny_png_bytes((50 + 40 * len(calls["gen"]), 90, 90)), "image/png"

    llm = SimpleNamespace(settings=settings, chat_complete=_chat_complete, generate_image=_generate_image,
                          check_image_safety=AsyncMock(return_value={"safe": True}))
    art = ArtPipeline(settings=settings, db=db, llm=llm, sender=SimpleNamespace(send_file_safe=AsyncMock(return_value=9001)))
    art._get_chat_roster = AsyncMock(return_value=[])
    art._archive_generated_to_chat_gallery = AsyncMock()
    await db.set_setting("visual_qa_enabled", "1")
    await db.set_setting("vision_model", "vision-test")
    chat = await db.get_chat(cid)
    job = art.spawn_background_art(
        client=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=7000000001, username="slavik"))),
        chat=chat, chat_id=cid, reply_to_msg_id=26607, user_id=1000001066, user_name="Антон",
        raw_request="Переведи комикс прямо на картинке, ничего не пропуская",
        ref_media_ids=[gemma_vid, mistral_vid], edit_mode=True,
    )
    await asyncio.gather(*list(art._tasks), return_exceptions=True)
    return db, cid, job, calls


async def test_prompt_master_sees_refs_and_qa_gets_every_ref_and_checklist(tmp_path: Path):
    db, cid, job, calls = await _run(tmp_path, [{"ok": True, "problems": [], "repair_hint": ""}])
    try:
        assert job.status == "done", job.error
        assert _images(calls["pm"][0]) == 2, "Prompt Master must see the pixels of both refs"
        assert len(calls["qa"]) == 1
        qa = calls["qa"][0]
        assert _images(qa) == 3, "self-check gets the result plus every reference"
        qa_txt = _text(qa)
        assert "ничего не пропуская" in qa_txt and CHECKLIST[0] in qa_txt and "ПРАВКА" in qa_txt
        assert "РЕФЕРЕНС 2:" in qa_txt
        assert len(calls["gen"]) == 1 and job.qa_verdict == "OK"
    finally:
        await db.close()


async def test_failed_self_check_regenerates_and_rechecks_and_reports(tmp_path: Path):
    bad = {"ok": False, "problems": ["в нижнем кадре облако пустое", "реплика сдвинута в средний кадр"],
           "repair_hint": "Fill the empty bottom balloon, move the last line back"}
    db, cid, job, calls = await _run(tmp_path, [bad, {"ok": True, "problems": [], "repair_hint": ""}])
    try:
        assert job.status == "done", job.error
        assert len(calls["gen"]) == 2, "a failed self-check regenerates once"
        assert "облако пустое" in calls["gen"][1][0] and calls["gen"][1][1] == 2, "repair keeps refs and carries findings"
        assert len(calls["qa"]) == 2 and _images(calls["qa"][1]) == 3, "the regenerated image is checked again with refs"
        assert job.qa_verdict.startswith("ПЕРЕГЕНЕРИРОВАНО, проверка OK")
        row = await db.get_art_generation(cid, 9001)
        assert row and "облако пустое" in row["qa_verdict"]
        traces = await db.conn.execute_fetchall("SELECT steps_json FROM turn_traces WHERE trigger_kind='art_bg'")
        assert any("самопроверка: ПЕРЕГЕНЕРИРОВАНО" in t[0] for t in traces), "Slavik must see the self-check outcome"
    finally:
        await db.close()


async def test_still_failing_after_regeneration_is_reported_honestly(tmp_path: Path):
    bad = {"ok": False, "problems": ["английский текст остался в верхнем облаке"], "repair_hint": "Replace it"}
    db, cid, job, calls = await _run(tmp_path, [bad, bad])
    try:
        assert len(calls["gen"]) == 2
        assert job.qa_verdict.startswith("ПЕРЕГЕНЕРИРОВАНО, но осталось:")
        assert "английский текст" in job.qa_verdict
    finally:
        await db.close()
