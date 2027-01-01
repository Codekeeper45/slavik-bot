"""v33.3: the art director stages the frame before writing, never writes blind, and Embro hears when a stand-in writes.

Cases behind it (14-22.12.2026): both hands of one hero scripted on the same side of the partner, a leaning hero whose
second hand nobody mentioned, eight prompts written without seeing the references."""

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from slavik_bot import art_pipeline
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor

CID = -100333


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (90, 120, 160)).save(buf, "PNG")
    return buf.getvalue()


class _LLM:
    def __init__(self, broken=(), reply=None):
        self.broken, self.calls, self.notes = set(broken), [], []
        self.reply = reply or json.dumps({"staging": ["Кирилл: слева, корпус вправо; ближняя рука держит фонарик; дальняя за спиной Даши"],
                                          "prompt": "Scene & Framing: a hallway", "checklist": ["двое в кадре"]}, ensure_ascii=False)

    def _note_helper(self, name, ok, detail=""):
        self.notes.append((name, ok))

    async def chat_complete(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        if kw["model"] in self.broken or "*" in self.broken:
            raise RuntimeError("429 weekly limit")
        return {"content": self.reply}


async def _pipe(tmp_path: Path, llm) -> tuple[Database, ArtPipeline]:
    db = Database(tmp_path / "staging.db")
    await db.connect()
    await db.upsert_chat(CID, "Арты")
    await db.set_setting("vision_model", "opencode-go/muse-ember-1.1")
    await db.set_setting("aux_model", "opencode-go/deepseek-v4.1-flash")
    st = Settings(db_path=tmp_path / "staging.db", cliproxy_api_key="k", openrouter_api_key="")
    return db, ArtPipeline(settings=st, db=db, llm=llm, sender=None, quotas=None)


async def _plan(pipe: ArtPipeline, **kw):
    return await pipe.run_prompt_master("двое с фонариком", {"chat_id": CID, "allow_nsfw": 0}, "Даша", [], **kw)


@pytest.mark.asyncio
async def test_staging_comes_before_the_prompt_and_reaches_the_plan(tmp_path):
    llm = _LLM()
    db, pipe = await _pipe(tmp_path, llm)
    try:
        plan = await _plan(pipe, ref_images=[(_png(), "image/png")], ref_image_labels=["Image 1"])
        rules = llm.calls[0]["messages"][0]["content"]
        assert rules.index('"staging"') < rules.index('"prompt"')
        assert "Расписаны ОБЕ руки" in rules and "что именно на нём" in rules and "without quotation marks" in rules
        # shadow replay 22.12: mismatched eyes and a hat lost to the reference, a hero without one got the toaster's looks
        assert "главнее рефа" in rules and "Герою без рефа" in rules and "с той же стороны, где его тело" in rules
        # calm poses are for touching hands only; everywhere else the heroes move boldly (Embro 22.12)
        assert "Герой никого не касается: двигай смело" in rules and "руки простые, а живость в наклоне" in rules
        assert "второго места у неё нет" in rules  # a held sleeve plus an arm flung back made three arms
        assert "что делает всем телом в пик момента" in rules and "Один предмет держит один герой" in rules
        assert "названа форма кисти" in rules  # an empty flung arm came out as a reversed palm
        assert plan["staging"][0].startswith("Кирилл: слева")
        assert llm.notes == [("art_director", True)]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_references_nobody_saw_never_become_a_blind_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(art_pipeline, "ART_DIRECTOR_RETRY_SEC", 0)
    llm = _LLM(broken=["*"])
    db, pipe = await _pipe(tmp_path, llm)
    try:
        with pytest.raises(RuntimeError, match="Вслепую не рисую"):
            await _plan(pipe, ref_images=[(_png(), "image/png")], ref_image_labels=["Image 1"])
        assert len(llm.calls) >= 4  # the whole chain, twice
        assert all(any(p.get("type") == "image_url" for p in c["messages"][1]["content"]) for c in llm.calls)
        assert llm.notes == [("art_director", False)]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_stand_in_writes_with_the_pictures_and_is_reported(tmp_path):
    llm = _LLM(broken=["opencode-go/muse-ember-1.1"])
    db, pipe = await _pipe(tmp_path, llm)
    try:
        plan = await _plan(pipe, ref_images=[(_png(), "image/png")], ref_image_labels=["Image 1"])
        assert plan["prompt"] and llm.calls[-1]["model"] == "gpt-6.1-terra"
        assert isinstance(llm.calls[-1]["messages"][1]["content"], list)
        assert llm.notes == [("art_director", False)]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_order_without_pictures_has_the_same_director_and_writers_behind_it(tmp_path):
    """v33.7: the quick text-only writer ran out of room on hard scenes, so the main art director takes these orders too.
    Since 01.01 the strong reserve stands before the quick writer: a cheap model directed 17 of 23 live orders."""
    llm = _LLM(broken=["opencode-go/muse-ember-1.1", "gpt-6.1-terra"])
    db, pipe = await _pipe(tmp_path, llm)
    try:
        plan = await _plan(pipe)
        assert plan["prompt"].startswith("Scene & Framing")
        assert [c["model"] for c in llm.calls] == ["opencode-go/muse-ember-1.1", "gpt-6.1-terra", "opencode-go/deepseek-v4.1-flash"]
        assert {c["reasoning_effort"] for c in llm.calls} == {"medium"} and min(c["max_tokens"] for c in llm.calls) >= 6000
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_every_hero_gets_a_look_before_the_prompt(tmp_path):
    """v33.7: a spy without a reference came out as Gemini, a fair-haired elf took red hair from an avatar."""
    reply = json.dumps({"cast": ["Spy: no reference: man, 40; black hair, grey coat, moustache", " "], "staging": ["x"],
                        "prompt": "Scene & Framing: a shop", "checklist": ["шпион с усами"]}, ensure_ascii=False)
    llm = _LLM(reply=reply)
    db, pipe = await _pipe(tmp_path, llm)
    try:
        plan = await _plan(pipe)
        assert plan["cast"] == ["Spy: no reference: man, 40; black hair, grey coat, moustache"]
        assert plan["prompt"].startswith("Scene & Framing: a shop") and plan["prompt"].endswith("- Spy: no reference: man, 40; black hair, grey coat, moustache")
        edit = await _plan(pipe, edit_mode=True)  # an edit keeps the looks of its base picture
        assert "CAST" not in edit["prompt"]
        rules = llm.calls[0]["messages"][0]["content"]
        assert rules.index('"cast"') < rules.index('"staging"') < rules.index('"prompt"')
        assert "одного имени и шляпы мало" in rules and "cook уже никто" in rules and "и на безымянных тоже" in rules and "FIRST every trait the order itself names" in rules and "значит светлые" in rules and "Зеркало за героем" in rules
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_owner_hears_once_about_the_stand_in_art_director(tmp_path):
    db = Database(tmp_path / "alert.db")
    await db.connect()
    sent: list[str] = []

    async def _alert(text, **_kw):
        sent.append(text)

    try:
        diag = DiagnosticsMonitor(db, 1)
        for _ in range(5):
            await diag.note_helper("art_director", False, alert_fn=_alert)
        assert len(sent) == 1 and "арт-директор картинок" in sent[0]
        await diag.note_helper("art_director", True, alert_fn=_alert)
        assert len(sent) == 2 and "Снова работает: арт-директор картинок" in sent[1]
    finally:
        await db.close()


def test_recorded_director_input_is_cut_back_into_arguments():
    from scripts.art_replay import recorded_blocks

    got = recorded_blocks(
        "Автор запроса: Даша\nЗАКАЗ ИЗ ЧАТА (слова человека, это главное):\n#1 Даша: нарисуй\n#2 Даша: нас   ← ЗАКАЗ\n"
        "ВКУС И ОБЛИК СЛАВИКА:\nлюбит линию\nПОСЛЕДНИЕ АРТЫ ЭТОГО ЧАТА (идея → манера):\n- кот → тушь\n- дом → гуашь\n"
        "Режим: НОВАЯ СЦЕНА\nЗаказ Славика: двое"
    )
    assert got == {"order_context": "#1 Даша: нарисуй\n#2 Даша: нас   ← ЗАКАЗ", "art_canon": "любит линию",
                   "recent_styles": ["кот → тушь", "дом → гуашь"]}


@pytest.mark.asyncio
async def test_panel_gives_past_references_only_with_the_token(tmp_path):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from slavik_bot.web_panel import create_app

    db, pipe = await _pipe(tmp_path, _LLM())
    try:
        await db.save_art_generation(
            chat_id=CID, msg_id=7, job_id="j7", kind="photo", model="gpt-image-2.6", edit_mode=False, raw_request="двое",
            scene_prompt="x", ref_notes="", refs=[{"kind": "avatar", "name": "Даша"}, {"kind": "web_url", "url": "https://e.x/a.png"}],
            participants=[], qa_verdict="OK",
        )

        async def _who(_client, _chat, _q):
            return 5, "Даша", ""

        async def _avatar(_client, _uid):
            return _png(), "image/png"

        pipe.resolve_participant_in_chat, pipe._fetch_avatar = _who, _avatar
        st = Settings(db_path=tmp_path / "staging.db", web_panel_token="tok_for_refs_test")
        app = create_app(st, db, _LLM(), SimpleNamespace(client=object(), authorized=True, art=pipe))  # type: ignore[arg-type]
        tc, url = TestClient(app), f"/api/arts/{CID}/7/refs/"
        assert tc.get(url + "0").status_code == 401
        auth = {"Authorization": "Bearer tok_for_refs_test"}
        got = tc.get(url + "0", headers=auth)
        assert got.status_code == 200 and got.content == _png() and got.headers["content-type"] == "image/png"
        assert tc.get(url + "1", headers=auth).status_code == 404 and tc.get(url + "9", headers=auth).status_code == 404
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_comic_is_staged_panel_by_panel(tmp_path):
    """v33.7: staged per hero, the masquerade comic lost its panels and the wrong guest vanished."""
    import inspect
    from slavik_bot.art_pipeline import ArtPipeline
    rules = inspect.getsource(ArtPipeline.run_prompt_master)
    assert "строка на КАДР, а не на героя" in rules and "в комиксе строка на кадр" in rules
    assert "даже если на рефе другой момент истории" in rules


def test_invented_order_takes_the_chat_but_not_the_old_talk(monkeypatch):
    from scripts import art_replay
    past = {"job": "old", "gen": {"chat_id": 5, "msg_id": 7, "raw_request": "старый заказ", "ref_notes": "x", "edit_mode": 1},
            "old": {"refs": [{"kind": "avatar", "name": "A"}, {"kind": "avatar", "name": "B"}], "labels": ["A", "B"], "aspect_ratio": "1:1"},
            "blocks": {"order_context": "старый разговор", "creative_ideas": "старые идеи", "art_canon": "вкус", "ref_context": ["про A", "про B"]}}
    monkeypatch.setattr(art_replay, "load_case", lambda db, job: past)
    case = art_replay.invented_case(None, {"id": "t1", "base": "old", "request": "двое играют на пианино", "refs": [1]})
    assert case["ref_index"] == [1] and case["old"]["refs"] == [{"kind": "avatar", "name": "B"}] and case["old"]["labels"] == ["B"]
    assert case["blocks"]["ref_context"] == ["про B"] and case["blocks"]["art_canon"] == "вкус" and "creative_ideas" not in case["blocks"]
    assert "старый" not in case["blocks"]["order_context"] and case["gen"]["raw_request"] == "двое играют на пианино" and not case["gen"]["edit_mode"]
    bare = art_replay.invented_case(None, {"id": "t2", "base": "old", "request": "гора"})
    assert bare["old"]["refs"] == [] and bare["old"]["labels"] == [] and "ref_context" not in bare["blocks"]
