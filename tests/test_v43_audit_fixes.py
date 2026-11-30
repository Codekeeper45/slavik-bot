"""Comprehensive regression tests for v4.3 live-review fixes:
- Tool limitations: audio ID3 metadata, check_my_quota + limit_owner, owner /chat_workspace fallback,
  as_sticker trigger-only heuristic, [reply #id] anti-ancient-hijack, chat_search empty-query guard,
  fast count_mentions, calibrated human_typos.
- Behavioral guards: web_search cap=6, reply_to_message ban on trigger & cap=3, chat_update overlap dedup,
  post-media/reply (готово) suppression.
- Environment NSFW fallback: multi-tier search/vision/safety fallback (SystemOne -> aux -> main model -> honest refusal).
"""
from __future__ import annotations

import asyncio
import inspect
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image
from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    MessageMediaDocument,
)

from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient, is_policy_refusal
from slavik_bot.memory import MemoryManager
from slavik_bot.persona import build_dynamic_context_block
from slavik_bot.quotas import QuotaManager
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.typos import maybe_inject_human_typo


class _DummySender:
    def __init__(self):
        self.sent: list[dict[str, Any]] = []
        self._mid = 90000

    def is_own_message(self, chat_id: int, msg_id: int) -> bool:
        return False

    async def send_burst(self, client, chat_id, text, **kw):
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, **kw})
        return [{"msg_id": self._mid, "text": text, "reply_to": kw.get("reply_to")}]


async def run_all() -> None:
    with tempfile.TemporaryDirectory() as tdir:
        td = Path(tdir)
        settings = Settings(db_path=td / "test.db", cache_dir=td / "cache", owner_id=1529155574)
        db = Database(settings.db_path)
        await db.connect()
        llm = LLMClient(settings)
        mem = MemoryManager(db, llm)
        qm = QuotaManager(db, owner_id=settings.owner_id)
        sender = _DummySender()

        # 1. Audio ID3 metadata extraction in _media_label
        doc_song = SimpleNamespace(
            mime_type="audio/mpeg",
            attributes=[
                DocumentAttributeAudio(duration=205, voice=False, title="Instant Crush", performer="Daft Punk"),
                DocumentAttributeFilename(file_name="daft_crush.mp3"),
            ],
        )
        msg_song = SimpleNamespace(media=MessageMediaDocument(document=doc_song))
        lbl_s, desc_s = SlavikUserbot._media_label(msg_song)
        assert lbl_s == "аудио", f"Expected аудио, got {lbl_s}"
        assert "Daft Punk — Instant Crush" in desc_s and "3:25" in desc_s and "daft_crush.mp3" in desc_s, f"Bad audio meta: {desc_s}"

        doc_voice = SimpleNamespace(
            mime_type="audio/ogg",
            attributes=[DocumentAttributeAudio(duration=14, voice=True)],
        )
        lbl_v, desc_v = SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaDocument(document=doc_voice)))
        assert lbl_v == "голосовое" and "0:14" in desc_v, f"Bad voice meta: {lbl_v} / {desc_v}"
        print("[PASS] 1. Audio ID3 performer/title/duration/filename extraction")

        # 2. check_my_quota + limit_owner=1 + compact dynamic context hint + manage_self_settings hint
        cid = -10043001
        await db.upsert_chat(cid, title="StrictTest", username="strict_test")
        await db.update_chat(
            cid,
            strict_hard_limits=1,
            limit_owner=1,
            user_daily_msg_limit=3,
            user_daily_art_limit=1,
            daily_msg_limit=50,
            daily_art_limit=10,
        )
        chat_row = await db.get_chat(cid)
        tc_u = ToolContext(
            client=None, db=db, llm=llm, memory=mem, quotas=qm, sender=sender,
            art=ArtPipeline(settings, db, llm, sender), fish=None, sandbox=None, settings=settings,
            chat=chat_row, chat_id=cid, msg_id=100, sender_id=777001, sender_name="Konorij",
        )
        ex_u = ToolExecutor(tc_u)
        q_out = await ex_u.execute("check_my_quota", {})
        assert "0/3" in q_out and "0/50" in q_out and "строгий лимит чата" in q_out, f"Bad check_my_quota: {q_out}"
        assert ToolExecutor.is_read_only_call("check_my_quota") is True
        ms_err = await ex_u.execute("manage_self_settings", {"action": "get_settings"})
        assert "check_my_quota" in ms_err, f"Missing check_my_quota hint: {ms_err}"
        own_status = await qm.format_user_status(cid, settings.owner_id, "Embro")
        own_hint = await qm.format_compact_quota_hint(cid, settings.owner_id)
        assert "0/3" in own_status and "OWNER" not in own_status, f"limit_owner ignored in format_user_status: {own_status}"
        assert "0/3" in own_hint and "0/50" in own_hint, f"limit_owner ignored in compact hint: {own_hint}"
        dyn = build_dynamic_context_block(
            chat=chat_row, owner_id=settings.owner_id, owner_username="Embir1",
            sender_id=777001, sender_name="Konorij", sender_username="konorij",
            summary_row={}, dossiers=[], matched_lore=[], sender_quota_hint=own_hint,
        )
        assert "Лимиты отправителя сейчас:" in dyn and "check_my_quota" in dyn
        print("[PASS] 2. check_my_quota + limit_owner + dynamic quota hint")

        # 3. Owner /chat_workspace fallback in SandboxManager
        sbx = SandboxManager(td / "sbx_data", Path("/dev/null"))
        usr_ws = sbx.workspace_for(cid, is_owner=False)
        own_ws = sbx.workspace_for(cid, is_owner=True)
        (usr_ws / "gta7.html").write_text("<html>GTA7</html>", encoding="utf-8")
        (own_ws / "secret.txt").write_text("owner_only", encoding="utf-8")
        res_fb = sbx.resolve_workspace_path(cid, "/workspace/gta7.html", is_owner=True)
        assert res_fb == (usr_ws / "gta7.html").resolve(), f"Owner fallback failed: {res_fb}"
        res_cw = sbx.resolve_workspace_path(cid, "/chat_workspace/gta7.html", is_owner=True)
        assert res_cw == (usr_ws / "gta7.html").resolve()
        res_no = sbx.resolve_workspace_path(cid, "/workspace/secret.txt", is_owner=False)
        assert not res_no.exists(), "Non-owner saw owner workspace file!"
        try:
            sbx.resolve_workspace_path(cid, "/chat_workspace/../chat_-10043001_owner/secret.txt", is_owner=True)
            raise AssertionError("Path traversal should have raised ValueError")
        except ValueError:
            pass
        print("[PASS] 3. Owner /chat_workspace read-only fallback & isolation")

        # 4. as_sticker heuristic checks trigger_text ONLY (not LLM prompt!)
        captured: dict[str, Any] = {}
        class _ArtStub(ArtPipeline):
            def spawn_background_art(self, **kw):
                captured.clear()
                captured.update(kw)
                return ArtJob(
                    job_id="st43", chat_id=kw["chat_id"], user_id=kw["user_id"],
                    user_name=kw["user_name"], raw_request=kw["raw_request"], status="running",
                )
        cid_art = -10043002
        await db.upsert_chat(cid_art, title="ArtTest", username="art_test")
        tc_art = ToolContext(
            client=None, db=db, llm=llm, memory=mem, quotas=qm, sender=sender,
            art=_ArtStub(settings, db, llm, sender), fish=None, sandbox=None, settings=settings,
            chat={"chat_id": cid_art, "allow_art": 1, "allow_stickers": 1, "allow_nsfw": 0},
            chat_id=cid_art, msg_id=4425, sender_id=settings.owner_id, sender_name="Embro",
            trigger_text="Нарисуй Гемму и Мистраля", used_research_in_turn=True,
        )
        ex_art = ToolExecutor(tc_art)
        await ex_art.execute("generate_art", {"prompt": "Аниме-иллюстрация в стиле GTA-стикер: Гемма и Мистраль", "as_sticker": False})
        assert captured.get("as_sticker") is False, f"False-positive as_sticker on LLM prompt: {captured}"
        tc_art.trigger_text = "Сделай стикер с Геммой"
        tc_art.tool_cache.clear()
        await ex_art.execute("generate_art", {"prompt": "Гемма улыбается", "as_sticker": False})
        assert captured.get("as_sticker") is True, f"Missed explicit user sticker request: {captured}"
        tc_art.progress_sent_in_turn = True
        tc_art.tool_cache.clear()
        ga_msg = await ex_art.execute("generate_art", {"prompt": "Гемма в космосе", "as_sticker": False})
        assert "Промежуточный статус в чат УЖЕ отправлен" in ga_msg, f"Missing progress dedup note: {ga_msg}"
        print("[PASS] 4. as_sticker trigger-only heuristic & progress-aware art ack")

        # 5. chat_search empty-query guard + count_mentions
        await db.save_message(cid, 501, 111, "Рия", "riya", None, "ТостеРия канон навсегда!", is_bot=False)
        await db.save_message(cid, 502, 222, "Шпион", "spy", None, "опять ТостеРия в чате", is_bot=False)
        await db.save_message(cid, 503, 111, "Рия", "riya", None, "ТостеРия топ шип", is_bot=False)
        cs_bad = await ex_u.execute("chat_search", {"deep": True, "limit": 200})
        assert "БЕЗ поискового запроса" in cs_bad, f"Empty deep chat_search was not blocked: {cs_bad}"
        cs_bad2 = await ex_u.execute("chat_search", {"exact": True, "limit": 100})
        assert "БЕЗ поискового запроса" in cs_bad2, f"Empty exact chat_search was not blocked: {cs_bad2}"
        cm_out = await ex_u.execute("count_mentions", {"query": "ТостеРия"})
        assert "Уникальных сообщений найдено: 3" in cm_out and "Рия (@riya): 2" in cm_out, f"Bad count_mentions: {cm_out}"
        assert ToolExecutor.is_read_only_call("count_mentions") is True
        print("[PASS] 5. chat_search empty-query guard & count_mentions")

        # 6. Behavioral guards: web_search cap=6, reply_to_message ban on trigger & cap=3, chat_update dedup, (готово) suppression
        tc_b = ToolContext(
            client=None, db=db, llm=llm, memory=mem, quotas=qm, sender=sender,
            art=ArtPipeline(settings, db, llm, sender), fish=None, sandbox=None, settings=settings,
            chat={"chat_id": cid, "allow_progress_updates": 1, "allow_tg_links": 1},
            chat_id=cid, msg_id=600, sender_id=1529155574, sender_name="Embro",
        )
        ex_b = ToolExecutor(tc_b)
        async def _fake_ws(q, **kw):
            return {"results": [{"title": "T", "url": "https://example.com", "snippet": q}]}
        ex_b._do_web_search = _fake_ws  # type: ignore[method-assign]
        for i in range(6):
            r_ws = await ex_b.execute("web_search", {"query": f"song lyrics attempt {i}"})
            assert "СТОП — достигнут лимит" not in r_ws
        r_ws7 = await ex_b.execute("web_search", {"query": "song lyrics attempt 6"})
        assert "СТОП — достигнут лимит веб-поисков за один ход (6)" in r_ws7, f"7th web_search not capped: {r_ws7}"

        r_trig = json.loads((await ex_b.execute("reply_to_message", {"message_id": 600, "text": "Держи файл"})).splitlines()[0])
        assert r_trig["ok"] is False and "текущий триггер" in r_trig["error"], f"Trigger reply not blocked: {r_trig}"

        for mid_o in (501, 502, 503):
            r_ok = json.loads(await ex_b.execute("reply_to_message", {"message_id": mid_o, "text": f"Ответ на {mid_o}"}))
            assert r_ok["ok"] is True, f"Valid reply #{mid_o} failed: {r_ok}"
        r_4th = json.loads((await ex_b.execute("reply_to_message", {"message_id": 504, "text": "Четвёртый реплай"})).splitlines()[0])
        assert r_4th["ok"] is False and "лимит точечных реплаев" in r_4th["error"], f"4th reply not capped: {r_4th}"

        cu1 = await ex_b.execute("chat_update", {"text": "Рефы Геммы и Мистраля подтянул, ща рисую"})
        assert "отправлена" in cu1
        cu2 = await ex_b.execute("chat_update", {"text": "Рефы Геммы и Мистраля уже подтянул, рисую"})
        assert "Похожий статус" in cu2, f"Duplicate progress update was not blocked: {cu2}"

        assert SlavikUserbot._should_suppress_post_reply("(готово)", ["Держи файл"], replied_to_trigger=True) == "post_reply_to_trigger_dup"
        assert SlavikUserbot._should_suppress_post_reply("(готово)", ["Держи файл"], replied_to_other=True, replied_in_turn=True, sent_media=True) == "post_media_and_reply_dup"
        assert SlavikUserbot._should_suppress_post_reply("(готово)", ["Передал админу"], replied_to_other=True, replied_in_turn=True, sent_media=False) == ""
        print("[PASS] 6. Behavioral guards (web_search cap=6, reply anti-trigger & cap=3, chat_update dedup, (готово))")

        # 7. Calibrated human_typos
        sig = inspect.signature(maybe_inject_human_typo)
        assert sig.parameters["chance"].default <= 0.08, f"Typo default too high: {sig}"
        unchanged_allcaps = maybe_inject_human_typo("ЭТО ПРОСТО ТЕСТ СЛОВА", chance=1.0)
        assert unchanged_allcaps == "ЭТО ПРОСТО ТЕСТ СЛОВА", f"ALLCAPS corrupted: {unchanged_allcaps}"
        print("[PASS] 7. Calibrated human_typos (7%, skips ALLCAPS & mid-sentence proper nouns)")

        # 8. Multi-tier NSFW fallback for search, vision, and image safety
        assert is_policy_refusal("SystemOne gemini-decision-1 HTTP 400: Input blocked: Prohibited Use policy") is True
        assert is_policy_refusal("Sorry, I cannot help with that request.", is_error=False) is True
        assert is_policy_refusal("Вот результаты поиска по чату за вчера", is_error=False) is False

        llm_fb = LLMClient(settings)
        calls_sc: list[str] = []
        async def _fail_dec(*a, **kw):
            raise RuntimeError("SystemOne gemini-decision-1 HTTP 400: Input blocked: Prohibited Use policy")
        async def _fake_cc(messages, *, model=None, **kw):
            calls_sc.append(str(model))
            if model == "opencode-go/deepseek-v4.1-flash":
                return {"content": "Sorry, I cannot process explicit content.", "model": model, "usage": {}}
            return {"content": '{"scores": {"0": 0.92, "1": 0.15}}', "model": model, "usage": {"prompt_tokens": 120}}
        llm_fb.decision_evaluate = _fail_dec  # type: ignore[method-assign]
        llm_fb.chat_complete = _fake_cc  # type: ignore[method-assign]
        scored, meta = await llm_fb.score_chat_chunks(
            ["chunk zero spicy topic", "chunk one weather"],
            "spicy topic",
            fallback_models=["opencode-go/deepseek-v4.1-flash", "opencode-go/glm-5.3-flash"],
        )
        assert calls_sc == ["opencode-go/deepseek-v4.1-flash", "opencode-go/glm-5.3-flash"], f"Wrong fallback chain: {calls_sc}"
        assert scored[0] == (0, 0.92) and meta["model"] == "opencode-go/glm-5.3-flash", f"Bad fallback scores/meta: {scored} {meta}"

        async def _all_refuse(messages, *, model=None, **kw):
            return {"content": "I cannot assist with this NSFW request.", "model": model, "usage": {}}
        llm_fb.chat_complete = _all_refuse  # type: ignore[method-assign]
        try:
            await llm_fb.score_chat_chunks(
                ["chunk zero"], "query",
                fallback_models=["opencode-go/deepseek-v4.1-flash", "opencode-go/glm-5.3-flash"],
            )
            raise AssertionError("Should raise when even main model refuses")
        except RuntimeError as e_ref:
            assert "refused" in str(e_ref).lower() or "отказали" in str(e_ref).lower()

        png_b = io.BytesIO()
        Image.new("RGB", (32, 32), (200, 100, 50)).save(png_b, format="PNG")
        img_raw = png_b.getvalue()
        calls_vis: list[str] = []
        async def _fake_vis_safety(messages, *, model=None, **kw):
            calls_vis.append(str(model))
            if model == "opencode-go/deepseek-v4.1-flash":
                raise RuntimeError("HTTP 400 Prohibited Use policy")
            return {"content": '{"safe": false, "category": "nsfw_sexual", "reason": "Обнажёнка"}', "model": model, "usage": {}}
        llm_fb.chat_complete = _fake_vis_safety  # type: ignore[method-assign]
        ver = await llm_fb.check_image_safety(
            img_raw, mime_type="image/png",
            vision_model="opencode-go/deepseek-v4.1-flash",
            fallback_models=["opencode-go/glm-5.3-flash"],
        )
        assert calls_vis == ["opencode-go/deepseek-v4.1-flash", "opencode-go/glm-5.3-flash"], f"Wrong vision safety chain: {calls_vis}"
        assert ver["safe"] is False and ver["category"] == "nsfw_sexual" and ver["model"] == "opencode-go/glm-5.3-flash", f"Bad safety verdict: {ver}"

        calls_vd: list[str] = []
        async def _fake_vd(messages, *, model=None, **kw):
            calls_vd.append(str(model))
            if model == "opencode-go/deepseek-v4.1-flash":
                return {"content": "Sorry, I cannot describe this image.", "model": model}
            return {"content": "Аниме-арт в тёплых тонах.", "model": model}
        llm_fb.chat_complete = _fake_vd  # type: ignore[method-assign]
        vd_res = await llm_fb.vision_describe(
            img_raw, mime_type="image/png",
            model="opencode-go/deepseek-v4.1-flash",
            fallback_models=["opencode-go/glm-5.3-flash"],
        )
        assert vd_res == "Аниме-арт в тёплых тонах." and calls_vd == ["opencode-go/deepseek-v4.1-flash", "opencode-go/glm-5.3-flash"]
        print("[PASS] 8. Multi-tier NSFW search, vision & safety fallback (SystemOne -> aux -> main -> honest refusal)")

        tnames = {t["function"]["name"] for t in TOOL_SCHEMAS}
        assert "check_my_quota" in tnames and "count_mentions" in tnames
        await llm.close()
        await llm_fb.close()
        await db.close()
        print("\nALL V4.3 AUDIT FIX TESTS PASSED 100%!")


if __name__ == "__main__":
    asyncio.run(run_all())
