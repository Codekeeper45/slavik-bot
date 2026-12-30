"""v15.2: the art director reads the person's own words, Slavik's taste and look, the manner of the chat's last
pictures and (when Embro switches it on) lessons from how people took earlier pictures. All on the real Database."""
from __future__ import annotations

import json
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot import art_lessons as al
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import SELF_LORE
from slavik_bot.quotas import QuotaManager
from slavik_bot.tools import ToolContext, ToolExecutor

CID = -100152000


async def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "art152.db")
    await db.connect()
    return db


def _pipe(db: Database, llm) -> ArtPipeline:
    st = SimpleNamespace(default_aux_model="gpt-6.1-terra", default_image_model="gpt-image-2.6", db_path=db.path if hasattr(db, "path") else "")
    return ArtPipeline(db=db, llm=llm, sender=None, quotas=None, settings=st)  # type: ignore[arg-type]


class _CaptureLLM:
    def __init__(self, plan: dict | None = None):
        self.calls: list[dict] = []
        self.plan = plan or {
            "intent": "хочет хитрую игривую Миту", "idea": "Мита ловит падающий ободок", "style": "ink and gouache anime frame",
            "prompt": "Mita catches her slipping headband", "checklist": ["Мита узнаётся"],
        }

    async def chat_complete(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        if kw.get("session_key") == "prompt_master":
            return {"content": json.dumps(self.plan, ensure_ascii=False)}
        return {"content": json.dumps({"ok": True, "problems": [], "repair_hint": ""})}

    async def embed_texts(self, texts, dimensions=768):
        # a tiny deterministic embedding: one axis per topic word
        out = []
        for t in texts:
            t = t.lower()
            out.append([float("мем" in t), float("аватар" in t or "аву" in t), float("перевод" in t), 0.1])
        return out


async def _save(db: Database, mid: int, sender: str, text: str, *, reply_to=None, is_bot=False, sid=11, media=""):
    await db.save_message(CID, mid, 0 if is_bot else sid, sender, "", reply_to, text, media_type=media, is_bot=is_bot, ts=time.time() - 1000 + mid)


@pytest.mark.asyncio
async def test_order_context_has_the_persons_words_the_reply_and_nothing_after(tmp_path):
    db = await _db(tmp_path)
    try:
        await _save(db, 5, "Макс", "вот страница манги", media="фото")
        for i in range(6, 19):
            await _save(db, i, "Лур", f"болтовня {i}")
        await _save(db, 20, "Макс", "переведи её нормально, не дословно", reply_to=5)
        await _save(db, 21, "Лур", "это было уже после заказа")
        pipe = _pipe(db, _CaptureLLM())
        ctx = await pipe.order_context(CID, {"msg_id": 20, "author": "Макс", "text": "переведи её нормально", "reply_to": 5})
        assert "#20 Макс: переведи её нормально, не дословно   ← ЗАКАЗ" in ctx
        assert ctx.splitlines()[0].startswith("(заказ отвечает на это сообщение) #5 Макс: вот страница манги [фото]")
        assert "после заказа" not in ctx and "болтовня 6" not in ctx and "болтовня 18" in ctx
        # an order that is not in the base yet still comes through as the person wrote it
        ctx2 = await pipe.order_context(CID, {"msg_id": 99, "author": "Нова", "text": "нарисуй ёжика", "reply_to": 0})
        assert ctx2.splitlines()[-1] == "Нова: нарисуй ёжика   ← ЗАКАЗ"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_director_context_gives_taste_look_recent_manner_and_no_lessons_while_off(tmp_path):
    db = await _db(tmp_path)
    try:
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")
        await db.save_art_generation(
            chat_id=CID, msg_id=300, job_id="j1", raw_request="кот", scene_prompt="a cat",
            plan={"idea": "кот спорит с пылесосом", "style": "risograph print, two inks", "intent": "посмеяться"},
        )
        await db.save_art_generation(chat_id=CID, msg_id=301, job_id="j2", raw_request="старый арт без плана", scene_prompt="x")
        pipe = _pipe(db, _CaptureLLM())
        canon, recent, lessons = await pipe.art_director_context(CID, allow_nsfw=False, order_text="мем про кота")
        assert "Как он выглядит на картинках" in canon and "розовым бантом" in canon
        assert "чистую линию" in canon
        assert recent == ["кот спорит с пылесосом → risograph print, two inks"]
        assert lessons == []
        row = await db.get_art_generation(CID, 300)
        assert row["plan"]["style"] == "risograph print, two inks"
        assert (await db.get_art_generation(CID, 301))["plan"] == {}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_prompt_master_reads_order_taste_and_lessons_and_returns_intent(tmp_path):
    db = await _db(tmp_path)
    try:
        llm = _CaptureLLM()
        pipe = _pipe(db, llm)
        plan = await pipe.run_prompt_master(
            "Нарисуй Миту в обаятельном образе, без откровенных поз", {"chat_id": CID, "allow_nsfw": 1}, "Найн", [],
            order_context="#9 Найн: Славик, рисуй Миту Соблазняшку   ← ЗАКАЗ",
            art_canon="Рисование: чистая линия", recent_styles=["кот → risograph"], lessons=["[мимо] мем → шутка не читалась"],
        )
        assert plan["intent"] == "хочет хитрую игривую Миту" and plan["style"] == "ink and gouache anime frame"
        call = llm.calls[0]
        sys_txt, user_txt = call["messages"][0]["content"], call["messages"][1]["content"]
        assert call["reasoning_effort"] == "medium"
        assert "ЗАКАЗ ИЗ ЧАТА" in user_txt and "рисуй Миту Соблазняшку" in user_txt
        assert "ВКУС И ОБЛИК СЛАВИКА" in user_txt and "ПОСЛЕДНИЕ АРТЫ ЭТОГО ЧАТА" in user_txt
        assert "ОПЫТ ПРОШЛЫХ АРТОВ" in user_txt and "шутка не читалась" in user_txt
        assert user_txt.rstrip().endswith("Заказ Славика (его пересказ и черновик): Нарисуй Миту в обаятельном образе, без откровенных поз")
        # in a chat where Embro allowed 18+: strictly adults 21+, no nudity/explicit sex, but playful comedy/teasing in canonical outfit is adapted rather than sterilized
        assert "без наготы" in sys_txt and "каноничный наряд" in sys_txt and "не стерилизуй" in sys_txt
        assert "Pocket Bitik" not in sys_txt and "candid 35mm film" not in sys_txt  # no ready-made styles to copy
        llm.calls.clear()
        await pipe.run_prompt_master("кот", {"chat_id": CID, "allow_nsfw": 0}, "Найн", [])
        sys2, user2 = llm.calls[0]["messages"][0]["content"], llm.calls[0]["messages"][1]["content"]
        assert "СТРОГО SFW" in sys2 and "ЗАКАЗ ИЗ ЧАТА" not in user2 and "ОПЫТ ПРОШЛЫХ" not in user2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_visual_check_sees_the_persons_words_and_the_intent(tmp_path):
    db = await _db(tmp_path)
    try:
        llm = _CaptureLLM()
        pipe = _pipe(db, llm)
        ok, _ = await pipe.visual_qa_check(
            b"img", "image/png", "Claude-tan on a TIME cover", "gpt-6.1-terra", False,
            raw_request="замени Дарио на Клод-тян", order_context="#1 Embro: в ретро аниме стиле из клипа   ← ЗАКАЗ",
            intent="Клод-тян на обложке в ретро-аниме манере клипа",
        )
        assert ok is True
        system, request = llm.calls[0]["messages"]
        assert system["role"] == "system" and request["role"] == "user"
        txt = request["content"][0]["text"]
        assert "Что хотел человек" in txt and "в ретро аниме стиле из клипа" in txt
        assert "Суть заказа: Клод-тян на обложке" in txt
        assert "правы слова человека" in system["content"]
        assert "стиль, который человек прямо назвал, — требование" in system["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_generate_art_tool_hands_the_order_message_to_the_pipeline(tmp_path):
    db = await _db(tmp_path)
    try:
        await db.upsert_chat(CID, "Art 152", "supergroup")
        await db.update_chat(CID, enabled=1, allow_art=1)
        chat = await db.get_chat(CID)

        class _FakeArt:
            def get_active_jobs(self, cid):
                return []

            async def resolve_participant_in_chat(self, client, cid, pn):
                return None

            def spawn_background_art(self, **kw):
                self.kw = kw
                return types.SimpleNamespace(job_id="abc15200")

        art = _FakeArt()
        ctx = ToolContext(
            client=types.SimpleNamespace(), db=db, llm=types.SimpleNamespace(), memory=types.SimpleNamespace(),
            quotas=QuotaManager(db, owner_id=999), sender=types.SimpleNamespace(), art=art, fish=types.SimpleNamespace(),
            sandbox=types.SimpleNamespace(), settings=Settings(), chat=chat, chat_id=CID, msg_id=4242, sender_id=555,
            sender_name="Лур", sender_username="lur", is_dm=False, reply_to_id=4200,
            trigger_text="Славик, перерисуй, чтобы на столе были сырники!!!",
        )
        out = await ToolExecutor(ctx).execute("generate_art", {"prompt": "сырники на столе", "no_refs": True})
        assert "abc15200" in out
        assert art.kw["ask"] == {"msg_id": 4242, "author": "Лур", "text": "Славик, перерисуй, чтобы на столе были сырники!!!", "reply_to": 4200, "composition": None}
        assert art.kw["raw_request"] == "сырники на столе"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_spawned_job_keeps_the_order_for_resume(tmp_path):
    db = await _db(tmp_path)
    try:
        pipe = _pipe(db, _CaptureLLM())

        async def _no_run(**kw):
            return None

        pipe._run_job = _no_run  # type: ignore[method-assign]
        job = pipe.spawn_background_art(
            client=None, chat={"chat_id": CID}, chat_id=CID, reply_to_msg_id=1, user_id=2, user_name="Лур",
            raw_request="сырники", ask={"msg_id": 7, "author": "Лур", "text": "сырники!!!", "reply_to": 0, "junk": "x"},
        )
        assert job.ask == {"msg_id": 7, "author": "Лур", "text": "сырники!!!", "reply_to": 0}
        spec = next(sp for j, sp in pipe._task_specs.values() if j is job)
        assert spec["ask"] == job.ask
    finally:
        await db.close()


async def _art_with_feedback(db: Database, mid: int, ask_mid: int, ask: str, after: list[tuple[str, str]], emoji: str = ""):
    await _save(db, ask_mid, "Лур", ask, sid=77)
    now = time.time() - 3000
    await db.save_art_generation(
        chat_id=CID, msg_id=mid, job_id=f"j{mid}", raw_request=ask, scene_prompt="a prompt",
        plan={"ask": ask, "ask_author": "Лур", "ask_msg_id": str(ask_mid), "style": "flat meme style"},
    )
    await db.conn.execute("UPDATE art_generations SET created_at = ? WHERE chat_id = ? AND msg_id = ?", (now, CID, mid))
    for i, (who, text) in enumerate(after):
        await db.save_message(CID, mid + 1 + i, 77 if who == "Лур" else 78, who, "", mid, text, ts=now + 30 + i)
    if emoji:
        await db.conn.execute(
            "INSERT INTO message_reactions(chat_id, msg_id, user_id, user_name, emoji, is_bot_self, ts) VALUES(?,?,?,?,?,0,?)",
            (CID, mid, 78, "Вера", emoji, now + 5),
        )
    await db.conn.commit()


@pytest.mark.asyncio
async def test_art_lessons_collect_review_store_and_find_with_scope_nsfw_and_switch(tmp_path):
    db = await _db(tmp_path)
    try:
        await db.upsert_chat(CID, "Art 152", "supergroup")
        await _art_with_feedback(db, 500, 499, "сделай мем про понедельник", [("Вера", "ахаха золото")], emoji="🔥")
        await _art_with_feedback(db, 600, 599, "сделай мне аватарку", [("Лур", "не похоже вообще, переделай")])
        batch = await al.collect_art_batch(al.db_fetch(db), since_ts=time.time() - 86400, until_ts=time.time())
        by = {c["src"]: c for c in batch}
        assert by[f"{CID}:500"]["ask"] == "сделай мем про понедельник" and by[f"{CID}:500"]["reactions"] == "🔥×1"
        assert by[f"{CID}:500"]["after"] == ["Вера (ответ на арт): ахаха золото"]
        assert by[f"{CID}:600"]["after"] == ["Лур (ответ на арт): не похоже вообще, переделай"]

        class _ReviewLLM(_CaptureLLM):
            async def chat_complete(self, messages, **kw):
                self.calls.append({"messages": messages, **kw})
                return {"content": json.dumps([
                    {"n": 1, "итог": "зашло", "сила": 3, "ситуация": "мем про будни", "урок": "одна шутка, крупно и плоско", "область": "все"},
                    {"n": 2, "итог": "мимо", "сила": 2, "ситуация": "аватарка по просьбе", "урок": "Лур любит точное сходство", "область": "чат"},
                ], ensure_ascii=False)}

        llm = _ReviewLLM()
        reviewed = await al.review_arts(llm, batch, model="m")
        assert "Просил: Лур: сделай мем про понедельник" in llm.calls[0]["messages"][1]["content"]
        kept = al.keepable(reviewed)
        assert [r["src"] for r in kept] == [f"{CID}:500"]  # the lesson that names a person is not kept
        assert await al.store_lessons(db, llm, reviewed) == 1
        assert await al.store_lessons(db, llm, reviewed) == 0  # the same picture once

        # a chat-only lesson and an 18+ lesson, stored directly
        reviewed2 = [
            {**reviewed[0], "src": f"{CID}:700", "situation": "мем для этого чата", "lesson": "здесь любят чиби", "scope": "chat"},
            {**reviewed[0], "src": f"{CID}:800", "situation": "мем откровенный", "lesson": "жёстче", "nsfw": 1},
        ]
        assert await al.store_lessons(db, llm, reviewed2) == 2

        q = dict(chat_id=CID, nsfw=False, order_text="мем про пятницу")
        assert await al.lessons_for_order(db, llm, **q) == []  # switched off
        await db.set_setting("art_lessons_enabled", "1")
        got = await al.lessons_for_order(db, llm, **q)
        assert "[зашло] мем про будни → одна шутка, крупно и плоско" in got
        assert any("чиби" in x for x in got) and not any("жёстче" in x for x in got)
        assert not any("чиби" in x for x in await al.lessons_for_order(db, llm, chat_id=-1, nsfw=False, order_text="мем"))
        assert any("жёстче" in x for x in await al.lessons_for_order(db, llm, chat_id=CID, nsfw=True, order_text="мем"))
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_nightly_art_review_runs_once_a_day_and_only_when_switched_on(tmp_path):
    db = await _db(tmp_path)
    try:
        llm = _CaptureLLM()
        assert (await al.nightly_art_review(db, llm))["skipped"] == "off"
        await db.set_setting("art_lessons_enabled", "1")
        res = await al.nightly_art_review(db, llm)
        assert res["ok"] is True and res["arts"] == 0
        assert (await al.nightly_art_review(db, llm))["skipped"] == "done_today"
    finally:
        await db.close()
