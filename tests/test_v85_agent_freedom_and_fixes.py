"""v8.5 Comprehensive regression tests for AI-First Agent Freedom & all review bugfixes:
1. Active hours parser supports BOTH HH-HH and HH:MM-HH:MM (and every web_ui.html preset works!).
2. Structured provenance: human named 'Славик' & bot-sent canonical web/Fandom images NEVER misclassified;
   SQL LIMIT-before-filter starvation fixed; search_media_messages_for_chat >4-word queries & gif support.
3. Neutral ref_type='any' branch in gemini-decision-1 scoring (plus canon/fanart), no cross-character appearance poisoning,
   explicit refs prioritized BEFORE avatars in 6-image cap, edit_mode=True skips lore image injection.
4. RefEngine: robust JSON array parser immune to '[1]..[N]' prose; 2-char stem ('Зая' != 'запрос') fixed.
5. MediaWiki: Miraheze /w/api.php, skip Special:/Category:, Unicorn/Jack_Sparrow/Meredith NEVER deleted,
   fetch_url NEVER slices CDN URLs in half, 'Canon EOS R5' does NOT trigger fandom wiki search.
6. TTS & Commands: Gemini voice_override honored under Fish, no silent Puck overwrite, 'Gemini' character search
   not hijacked, Fish provider hijack & double Gemini retry fixed, empty Fish body fallback, word-bounded S2.1
   style tags + unclosed bracket strip, Fish error cache not poisoned & popularity sort, /слскажи [singing]/[chuckle],
   /слголос bare поиск & unknown voice safety.
7. Web Panel: POST /api/personas clears voice_id/tts_provider (overwrite_voice=True) & rejects empty ID/name,
   PATCH /api/chats validates active_hours, GET /api/fish/search returns available flag safely.
"""
from __future__ import annotations

import asyncio
import io
import json
import re
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.commands import CommandHandler
from slavik_bot.config import Settings
from slavik_bot.db import Database, is_bot_generated_media_item, is_bot_generated_message
from slavik_bot.fish_voice import FishVoiceCatalog
from slavik_bot.llm import LLMClient
from slavik_bot.persona import TZ_LOCAL, _vault_line
from slavik_bot.ref_engine import _entity_name_matches_query, _extract_json_array
from slavik_bot.tg_client import SlavikUserbot, _in_active_hours
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app


def _tiny_png(color=(30, 90, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


def test_1_active_hours_presets_hh_and_hhmm(monkeypatch):
    import slavik_bot.tg_client as tg_mod

    class _FakeDT:
        cur_hour = 3
        cur_min = 0

        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 2, cls.cur_hour, cls.cur_min, tzinfo=tz or TZ_LOCAL)

    monkeypatch.setattr(tg_mod, "datetime", _FakeDT)

    # At 03:00 AM, ALL daytime/evening presets MUST return False (previously crashed on split(':') -> True!)
    for spec in ("09-23", "08-22", "10-00", "12-02", "09:00-23:00", "08:00-22:00", "10:00-00:00", "12:00-02:00"):
        assert _in_active_hours(spec) is False, f"{spec} should be inactive at 03:00"

    # At 01:30 AM, overnight 12-02 / 12:00-02:00 MUST be True while 09-23 is False
    _FakeDT.cur_hour, _FakeDT.cur_min = 1, 30
    assert _in_active_hours("12-02") is True
    assert _in_active_hours("12:00-02:00") is True
    assert _in_active_hours("09-23") is False

    # At 15:00, all presets are active
    _FakeDT.cur_hour, _FakeDT.cur_min = 15, 0
    for spec in ("09-23", "08-22", "10-00", "12-02", "09:00-23:00", "12:00-02:00"):
        assert _in_active_hours(spec) is True

    # Verify every preset embedded in web_ui.html parses cleanly and actually blocks 03:00!
    ui_txt = (Path(__file__).resolve().parent.parent / "slavik_bot" / "web_ui.html").read_text("utf-8")
    m = re.search(r"const CHAT_HOURS_PRESETS = \[([\s\S]*?)\];", ui_txt)
    assert m is not None
    presets = [v for v in re.findall(r"v:\s*'([^']*)'", m.group(1)) if v]
    assert len(presets) >= 4
    _FakeDT.cur_hour, _FakeDT.cur_min = 3, 0
    for p in presets:
        assert _in_active_hours(p) is False, f"Web UI preset {p!r} failed to block 03:00!"


@pytest.mark.asyncio
async def test_2_structured_provenance_no_human_false_positives_and_db_fixes(tmp_path: Path):
    # Human named 'Славик' uploading a photo MUST NOT be classified as bot-generated!
    human_slavik = {
        "source_kind": "auto_photo",
        "sender_name": "Славик",
        "file_path": "/tmp/gen_z_meme.png",
        "note": "",
        "vision_desc": "Фан-арт персонажа",
    }
    assert is_bot_generated_media_item(human_slavik) is False

    # Bot-sent canonical web/Fandom image (is_bot=1, media_desc="веб-картинка...") MUST NOT be classified as generated art!
    bot_shared_canon = {
        "is_bot": 1,
        "sender_id": 7000000001,
        "media_type": "photo",
        "media_desc": "веб-картинка (https://static.wikia.nocookie.net/toster/Gemma.png)",
    }
    assert is_bot_generated_message(bot_shared_canon, bot_id=7000000001) is False

    # Real generated art IS detected cleanly and labeled by _vault_line
    real_gen = {
        "id": 99,
        "media_kind": "photo",
        "title": "Банк",
        "source_kind": "generated",
        "file_path": "/tmp/gen_1796103735_abcdef.png",
    }
    assert is_bot_generated_media_item(real_gen) is True
    assert "твой прошлый арт" in _vault_line(real_gen)

    # DB: list_chat_media_only(exclude_generated=True) MUST NOT starve when newest rows are legacy generated rows!
    db = Database(tmp_path / "db_fix.db")
    await db.connect()
    try:
        cid = -1008501
        await db.upsert_chat(cid, "Test", "supergroup")
        p = tmp_path / "x.png"
        p.write_bytes(_tiny_png())
        orig_id = await db.save_media_item(
            chat_id=cid, source_msg_id=10, media_kind="photo", title="Оригинал Гемма",
            tags="фото", note="", vision_desc="Портрет Геммы",
            file_path=str(p), mime_type="image/png", added_by=111, source_kind="auto_photo", sender_name="Вася",
        )
        # Insert 12 legacy rows whose source_kind='manual' but note starts with 'Создано Славиком'
        for i in range(12):
            await db.save_media_item(
                chat_id=cid, source_msg_id=100 + i, media_kind="photo", title=f"Legacy gen {i}",
                tags="photo", note="Создано Славиком по запросу", vision_desc="Старый арт",
                file_path=str(p), mime_type="image/png", added_by=222,
                source_kind="manual", sender_name="Славик",
            )
        rows = await db.list_chat_media_only(cid, limit=5, exclude_generated=True)
        assert [r["id"] for r in rows] == [orig_id]

        # search_media_messages_for_chat: handles >4 words without toks[:14] truncation + finds 'gif' media_type!
        await db.save_message(
            cid, 501, 111, "Алиса", "alice", None,
            text="редкий образ с конвертом и фуражкой", media_type="gif",
            media_desc="Девушка почтальон держит конверт", is_bot=False,
        )
        hits = await db.search_media_messages_for_chat(
            cid, "Гемма девушка в темно-синей форме почтальона с конвертом и фуражкой", limit=5
        )
        assert any(h["msg_id"] == 501 for h in hits), f"Truncated >4-word query or missed gif: {hits}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_3_ref_type_any_neutral_scoring_and_explicit_refs_before_avatars(tmp_path: Path):
    settings = Settings(
        telegram_api_id=12345, telegram_api_hash="h", owner_id=1000000001,
        opencode_go_api_key="test-key", db_path=tmp_path / "rt.db",
    )
    db = Database(settings.db_path)
    await db.connect()
    try:
        cid = -1008502
        await db.upsert_chat(cid, "Test", "supergroup")
        await db.update_chat(cid, enabled=1, allow_art=1, allow_nsfw=1)
        p1 = tmp_path / "c1.png"
        p1.write_bytes(_tiny_png((20, 80, 200)))
        vid1 = await db.save_media_item(
            chat_id=cid, source_msg_id=1, media_kind="photo", title="Гемма портрет",
            tags="фото", note="", vision_desc="Девушка-почтальон",
            file_path=str(p1), mime_type="image/png", added_by=111,
        )
        seen_score_queries: list[str] = []

        async def _fake_score(labels, score_q, **kw):
            seen_score_queries.append(score_q)
            return [(0, 0.85)], {}

        art = ArtPipeline(
            settings=settings, db=db,
            llm=types.SimpleNamespace(settings=settings, score_chat_chunks=_fake_score),
            sender=types.SimpleNamespace(),
        )
        await art.find_chat_visual_refs(None, cid, "Гемма", ref_type="any", download=False)
        await art.find_chat_visual_refs(None, cid, "Гемма", ref_type="canon", download=False)
        await art.find_chat_visual_refs(None, cid, "Гемма", ref_type="fanart", download=False)

        # ref_type='any' MUST be neutral (never tell scorer to suppress fanart OR canon!)
        assert "как чистым оригиналам/канонам, так и фанатартам" in seen_score_queries[0]
        assert "ЗАНИЖАЙ" not in seen_score_queries[0]
        assert "ЧИСТЫЙ КАНОНИЧНЫЙ" not in seen_score_queries[0]
        assert "ОРИГИНАЛЬНЫЙ/КАНОНИЧНЫЙ" in seen_score_queries[1]
        assert "ФАНАРТЫ" in seen_score_queries[2]

        # Explicit agent refs MUST be attached BEFORE avatars (never evicted by 6-image cap!),
        # AND edit_mode=True MUST NOT inject lore images!
        lore_p = tmp_path / "lore.png"
        lore_p.write_bytes(_tiny_png((200, 10, 10)))
        await db.upsert_lore("gemma", "Гемма", "gemma", "Канон Геммы", image_path=str(lore_p))

        gen_seen = []

        async def _fake_gen(prompt, ref_images=None, model=None):
            gen_seen.append((prompt, list(ref_images or [])))
            return _tiny_png((10, 200, 10)), "image/png"

        async def _fake_pm(messages, **kw):
            return {"content": '{"prompt": "Edit scene", "include_sender_avatar": true, "participant_names": ["U1","U2","U3","U4","U5"], "fandom_queries": ["Гемма"]}'}

        art2 = ArtPipeline(
            settings=settings, db=db,
            llm=types.SimpleNamespace(
                settings=settings, chat_complete=_fake_pm, generate_image=_fake_gen,
                check_image_safety=AsyncMock(return_value={"safe": True}),
            ),
            sender=types.SimpleNamespace(send_file_safe=AsyncMock(return_value=777)),
        )
        await db.set_setting("visual_qa_enabled", "0")
        art2._get_chat_roster = AsyncMock(return_value=[])
        art2._archive_generated_to_chat_gallery = AsyncMock()
        art2._fetch_avatar = AsyncMock(return_value=(_tiny_png((120, 120, 120)), "image/png"))
        art2.resolve_participant_in_chat = AsyncMock(side_effect=lambda cl, c, nm: (abs(hash(nm)) % 100000, nm, ""))
        chat = await db.get_chat(cid)
        job = art2.spawn_background_art(
            client=types.SimpleNamespace(get_me=AsyncMock(return_value=types.SimpleNamespace(id=7000000001))),
            chat=chat, chat_id=cid, reply_to_msg_id=10, user_id=1000000001, user_name="Owner",
            raw_request="поменять фон на ночной", ref_media_ids=[vid1],
            participant_names=["U1", "U2", "U3", "U4", "U5"], include_sender_avatar=True, edit_mode=True,
        )
        await asyncio.gather(*list(art2._tasks), return_exceptions=True)
        assert job.status == "done"
        prompt_used, imgs_used = gen_seen[0]
        assert len(imgs_used) == 6
        # Explicit vault ref MUST be Reference image #1 (never evicted by 6 avatars!)
        assert "Reference image #1 (vault #" in prompt_used
        # edit_mode=True MUST NOT silently inject lore sheet image!
        assert "canon lore sheet" not in prompt_used
    finally:
        await db.close()


def test_4_ref_engine_json_extractor_and_short_name_matching():
    # Greedy regex used to crash on '[1]-[3]' before JSON array!
    prose = 'Тайлы [1]-[3] проверены:\n```json\n[{"tile": 1, "verdict": "EXACT_MATCH"}, {"tile": 2, "verdict": "WRONG_CHARACTER"}]\n```\nИтог: [1].'
    parsed = _extract_json_array(prose)
    assert len(parsed) == 2 and parsed[0]["tile"] == 1 and parsed[0]["verdict"] == "EXACT_MATCH"

    # Short name 'Зая' MUST match Russian declensions ('Заю', 'Заей') but NEVER unrelated words ('запрос', 'завтра', 'зал')!
    assert _entity_name_matches_query("Зая", ["запрос", "про", "завтра", "зал"], "запрос про завтра зал") is False
    assert _entity_name_matches_query("Кот", ["который", "день"], "который день") is False
    assert _entity_name_matches_query("Кот", ["нарисуй", "кота"], "нарисуй кота") is True
    assert _entity_name_matches_query("Зая", ["нарисуй", "заю"], "нарисуй заю") is True
    assert _entity_name_matches_query("Зая", ["привет", "зая"], "привет зая") is True
    assert _entity_name_matches_query("Мистраль", ["мистраля", "арт"], "мистраля арт") is True


@pytest.mark.asyncio
async def test_5_mediawiki_miraheze_unanchored_skip_url_budget_and_canon_camera(tmp_path: Path, monkeypatch):
    from slavik_bot import tools as tools_mod

    settings = Settings(db_path=tmp_path / "mw.db", owner_id=1000000001)
    db = Database(settings.db_path)
    await db.connect()
    try:
        cid = -1008505
        await db.upsert_chat(cid, "Test", "group")
        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=types.SimpleNamespace(), memory=types.SimpleNamespace(),
            quotas=types.SimpleNamespace(), sender=types.SimpleNamespace(), art=types.SimpleNamespace(),
            fish=types.SimpleNamespace(), sandbox=types.SimpleNamespace(), settings=settings,
            chat=chat, chat_id=cid, msg_id=1, sender_id=1000000001, sender_name="Owner", is_owner_verified=True,
        )
        ex = ToolExecutor(ctx)

        # Miraheze uses /w/api.php; Special:/Category:/File: namespaces are rejected!
        assert ex._parse_mediawiki_url("https://mygame.miraheze.org/wiki/Hero") == ("https://mygame.miraheze.org/w", "Hero")
        assert ex._parse_mediawiki_url("https://toster.fandom.com/ru/wiki/Special:Search") is None
        assert ex._parse_mediawiki_url("https://toster.fandom.com/ru/wiki/Категория:Персонажи") is None
        assert ex._parse_mediawiki_url("ftp://toster.fandom.com/ru/wiki/Hero") is None

        # Token-bounded demotion NEVER kills real character filenames like Unicorn, Jack_Sparrow, Meredith!
        for fname in ("Unicorn.png", "Jack_Sparrow.png", "Meredith.png", "Prologue_Art.png", "Flagship.png"):
            assert not ex._WIKI_DEMOTE_IMG_RE.search(fname), f"False demote on {fname}"
        assert ex._WIKI_DEMOTE_IMG_RE.search("Site-logo.png")
        assert ex._WIKI_DEMOTE_IMG_RE.search("Пиктограмма-Алиса.png")

        # 'Canon EOS R5' with prefer_canon=False MUST NOT fire a spurious 'fandom wiki' Tavily search!
        ws_queries = []

        async def _fake_ws(q, **kw):
            ws_queries.append(q)
            return {"results": [], "images": [{"url": "https://example.com/eos.jpg", "title": "EOS R5", "description": "camera"}]}

        monkeypatch.setattr(ex, "_do_web_search", _fake_ws)
        await ex._do_web_image_search("Canon EOS R5", prefer_canon=False)
        assert ws_queries == ["Canon EOS R5"]

        # _do_fetch_url MUST NEVER truncate direct image URLs mid-URL when body_txt is long!
        long_url = "https://static.wikia.nocookie.net/game/images/a/ab/Very_Long_Character_Portrait_Official_Render_2026_HighRes.png"

        class _R:
            status_code = 200

            def __init__(self, d):
                self._t = json.dumps(d, ensure_ascii=False)

            def text(self):
                return self._t

        async def _fake_sg(url, **kw):
            if "action=parse" in url:
                return _R({"parse": {"title": "Hero", "text": {"*": "<p>" + ("Текст описания героя. " * 400) + "</p>"}, "images": []}})
            if "prop=pageimages" in url:
                return _R({"query": {"pages": {"1": {
                    "title": "Hero",
                    "original": {"source": long_url, "width": 600, "height": 900},
                    "images": [{"title": "File:Unicorn.png"}],
                }}}})
            if "prop=imageinfo" in url:
                return _R({"query": {"pages": {"1": {
                    "title": "File:Unicorn.png",
                    "imageinfo": [{"url": long_url + "?v=2", "width": 500, "height": 500, "mime": "image/png"}],
                }}}})
            raise AssertionError(url)

        monkeypatch.setattr(tools_mod, "safe_get", _fake_sg)
        fetched = await ex._do_fetch_url("https://game.fandom.com/wiki/Hero")
        assert long_url in fetched
        assert (long_url + "?v=2") in fetched
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_6_tts_routing_fish_cache_and_commands_fixes(tmp_path: Path):
    # 1. Word-bounded S2.1 style tags + unclosed bracket strip on 1400-char slice
    t_urok, _ = LLMClient._prepare_fish_s21_text("Открываем тетради", style="как учитель на уроке", pace="обычный")
    assert "[singing]" not in t_urok
    t_tease, _ = LLMClient._prepare_fish_s21_text("Hello", style="teasing", pace="breakfast")
    assert "[singing]" not in t_tease
    t_trunc, _ = LLMClient._prepare_fish_s21_text("а" * 1396 + "[whisper] тест", style="")
    assert not t_trunc.endswith("[whis") and "[" not in t_trunc[-10:]

    # 2. llm.synthesize_voice_ogg: explicit provider='gemini' NOT hijacked by Fish default; Fish fail + Gemini fail = 1 Gemini try (NOT 2!); empty Fish body falls back!
    s = Settings(fish_audio_api_key="fk", google_genai_api_keys=("gk1",))
    llm = LLMClient(s)
    gem_calls = []

    async def _fake_gem(text, **kw):
        gem_calls.append((text, kw))
        return b"OggS\x00\x02GEM", "Puck", "gemini-3.8-flash-tts"

    llm.gemini_tts.synthesize_ogg = _fake_gem  # type: ignore[method-assign]
    try:
        out_g = await llm.synthesize_voice_ogg("Привет", provider="gemini")
        assert out_g.startswith(b"OggS") and len(gem_calls) == 1

        # Empty Fish HTTP 200 body -> falls back to Gemini ONCE (doesn't crash ffmpeg!)
        gem_calls.clear()
        llm._http.post = AsyncMock(return_value=types.SimpleNamespace(status_code=200, content=b"", raise_for_status=lambda: None))  # type: ignore[method-assign]
        out_fb = await llm.synthesize_voice_ogg("Тест", provider="fish")
        assert out_fb.startswith(b"OggS") and len(gem_calls) == 1

        # Fish fail + Gemini fail -> Gemini MUST be attempted ONLY ONCE before Edge (not twice!)
        gem_fail_cnt = 0

        async def _gem_boom(*a, **kw):
            nonlocal gem_fail_cnt
            gem_fail_cnt += 1
            raise RuntimeError("429")

        llm.gemini_tts.synthesize_ogg = _gem_boom  # type: ignore[method-assign]
        try:
            await llm.synthesize_voice_ogg("Тест", provider="fish")
        except Exception:
            pass
        assert gem_fail_cnt == 1, f"Gemini fallback called {gem_fail_cnt} times instead of 1!"
    finally:
        await llm.close()

    # 3. FishVoiceCatalog: transient error MUST NOT poison cache, and RU+global merge ranks popular voice first!
    cat = FishVoiceCatalog("fk")
    attempt = 0

    async def _flaky_fetch(q, lang, lim):
        nonlocal attempt
        attempt += 1
        if attempt <= 2:
            raise RuntimeError("timeout")
        if lang == "ru":
            return [{"voice_id": "a" * 32, "title": "Junk clone", "description": "", "languages": ["ru"], "likes": 0, "uses": 5}]
        return [{"voice_id": "b" * 32, "title": "Real Official", "description": "", "languages": ["en"], "likes": 500, "uses": 50000}]

    cat._fetch = _flaky_fetch  # type: ignore[method-assign]
    assert await cat.search("Шаман", language="ru") == []
    hits2 = await cat.search("Шаман", language="ru")
    assert len(hits2) == 2 and hits2[0]["voice_id"] == "b" * 32, f"Cache poisoned or wrong sort: {hits2}"
    await cat.aclose()

    # 4. Tools: send_voice respects chat Gemini voice_override='Kore', misses honestly without sending,
    #    voice_settings(search, query='Gemini') does NOT hijack to Google Gemini, select(unknown) does NOT overwrite to Puck!
    db = Database(tmp_path / "tts_tools.db")
    await db.connect()
    try:
        cid = -1008506
        await db.upsert_chat(cid, "Test", "group")
        await db.update_chat(cid, allow_voice=1, voice_override="Kore")
        chat = await db.get_chat(cid)
        synth_calls = []

        class _FakeLLM:
            gemini_tts = types.SimpleNamespace(available=True, keys=["k"], models=["gemini-3.8-flash-tts"])

            async def synthesize_voice_ogg(self, text, **kw):
                synth_calls.append(kw)
                return b"OggS\x00\x02AUDIO"

        fish_stub = types.SimpleNamespace(
            available=True,
            search=AsyncMock(side_effect=lambda query="", **kw: (
                [{"voice_id": "c" * 32, "title": "Gemini Character", "description": "char", "languages": ["ru"], "uses": 500}]
                if query == "Gemini" else []
            )),
        )
        sender_stub = types.SimpleNamespace(send_file_safe=AsyncMock(return_value=111), is_own_message=lambda c, m: False)
        ctx = ToolContext(
            client=None, db=db, llm=_FakeLLM(), memory=None, quotas=None, sender=sender_stub,
            art=None, fish=fish_stub, sandbox=None, settings=Settings(fish_audio_api_key="fk", owner_id=1000000001),
            chat=chat, chat_id=cid, msg_id=10, sender_id=1000000001, sender_name="Owner", is_owner_verified=True,
        )
        tex = ToolExecutor(ctx)
        tex._record_bot_media = AsyncMock()

        # Permanent Gemini voice_override='Kore' MUST be honored even when Fish is active!
        await tex.execute("send_voice", {"text": "Привет"})
        assert synth_calls[-1]["provider"] == "gemini" and synth_calls[-1]["voice"] == "Kore"

        # Searching character 'Gemini' MUST query Fish Audio, NOT hijack to Google Gemini reserve!
        out_gem_char = await tex.execute("voice_settings", {"action": "search", "query": "Gemini"})
        assert "Gemini Character" in out_gem_char and ("c" * 32) in out_gem_char

        # send_voice auto-lookup miss MUST NOT silently send default voice or consume media budget!
        before_media = ctx.media_sends_in_turn
        out_miss = await tex.execute("send_voice", {"text": "Тест", "voice_id": "НесуществующийПерс"})
        assert "НЕ отправлено" in out_miss
        assert ctx.media_sends_in_turn == before_media

        # voice_settings(select) on unknown voice MUST NOT overwrite voice_override to Puck!
        out_sel_bad = await tex.execute("voice_settings", {"action": "select", "voice_id": "НесуществующийПерс"})
        assert "НЕ изменены" in out_sel_bad
        assert (await db.get_chat(cid))["voice_override"] == "Kore"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_7_commands_s21_emotion_tags_and_panel_persona_voice_clear(tmp_path: Path):
    st = Settings(
        db_path=tmp_path / "cmd_panel.db",
        session_path=tmp_path / "cmd_panel.session",
        web_panel_token="tok-v85",
        owner_id=1000000001,
        fish_audio_api_key="",  # test unavailable Fish flag in panel
    )
    db = Database(st.db_path)
    await db.connect()
    try:
        cid = -1008507
        await db.upsert_chat(cid, "Test", "group")
        await db.update_chat(cid, enabled=1, voice_override="Kore")
        synth_calls = []

        class _DummyLLM:
            gemini_tts = types.SimpleNamespace(available=True, keys=["k"], models=["gemini-3.8-flash-tts"])

            async def list_models(self):
                return ["opencode-go/deepseek-v4.1-flash", "gpt-image-2.6"]

            async def synthesize_voice_ogg(self, text, **kw):
                synth_calls.append((text, kw))
                return b"OggS\x00\x02VOICE"

        bot = SlavikUserbot(st, db, _DummyLLM())  # type: ignore[arg-type]
        await bot.bootstrap_defaults()
        await bot.memory_engine.ensure_schema()

        # 1. /слскажи [singing] and [chuckle] MUST keep the S2.1 tag in say_text instead of stripping it as a voice name!
        replies = []

        async def _fake_send_file(client, chat_id, bio, **kw):
            return 901

        async def _fake_send_burst(client, chat_id, text, **kw):
            replies.append(text)
            if kw.get("return_receipts"):
                return [{"msg_id": 902, "text": text, "clean_text": text}]
            return [902]

        ch = CommandHandler(
            db=db, llm=_DummyLLM(), memory=bot.memory, quotas=bot.quotas,
            sender=types.SimpleNamespace(send_file_safe=_fake_send_file, send_burst=_fake_send_burst, send_text_safe=_fake_send_burst),
            art=bot.art, fish=FishVoiceCatalog("fk"), settings=st, started_at=0.0, games=bot.games,
        )
        ch.fish.search = AsyncMock(return_value=[])  # type: ignore[method-assign]
        ev_sing = types.SimpleNamespace(
            id=50, chat_id=cid, raw_text="/слскажи [singing] Я русский", is_reply=False,
            reply=AsyncMock(side_effect=lambda t, **kw: replies.append(t)),
        )
        fake_cl = types.SimpleNamespace(get_me=AsyncMock(return_value=types.SimpleNamespace(id=7000000001, username="slavik_userbot")))
        await ch.try_handle(fake_cl, ev_sing, ev_sing.raw_text, 1000000001, "Owner", False, is_owner=True)
        assert synth_calls and synth_calls[-1][0].startswith("[singing]"), f"Tag stripped: {synth_calls}"

        # 2. Bare '/слголос поиск' and '/слголос Несуществующий' MUST NOT overwrite voice_override!
        ev_bare = types.SimpleNamespace(id=51, chat_id=cid, raw_text="/слголос поиск", is_reply=False, reply=AsyncMock(side_effect=lambda t, **kw: replies.append(t)))
        await ch.try_handle(fake_cl, ev_bare, ev_bare.raw_text, 1000000001, "Owner", False, is_owner=True)
        assert (await db.get_chat(cid))["voice_override"] == "Kore"

        ev_typo = types.SimpleNamespace(id=52, chat_id=cid, raw_text="/слголос НесуществующийАртист", is_reply=False, reply=AsyncMock(side_effect=lambda t, **kw: replies.append(t)))
        await ch.try_handle(fake_cl, ev_typo, ev_typo.raw_text, 1000000001, "Owner", False, is_owner=True)
        assert (await db.get_chat(cid))["voice_override"] == "Kore"

        # 3. Web Panel: POST /api/personas clears tts_provider & voice_id back to "" and rejects empty ID/name;
        #    PATCH /api/chats validates active_hours; GET /api/fish/search returns available=False when key missing!
        app = create_app(settings=st, db=db, llm=_DummyLLM(), bot=bot)  # type: ignore[arg-type]
        headers = {"Authorization": "Bearer tok-v85"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8790") as client:
            r_fish = await client.get("/api/fish/search?q=test", headers=headers)
            assert r_fish.status_code == 200 and r_fish.json() == {"items": [], "available": False}

            r_bad_p = await client.post("/api/personas", headers=headers, json={
                "id": "", "name": "", "description": "", "system_prompt": "hi",
            })
            assert r_bad_p.status_code == 400

            # Clear slavik persona tts_provider & voice_id back to global default ""
            p_cur = await db.get_persona("slavik")
            assert p_cur and p_cur["tts_provider"] == "fish" and p_cur["voice_id"]
            r_clr = await client.post("/api/personas", headers=headers, json={
                "id": "slavik", "name": p_cur["name"], "description": p_cur["description"],
                "system_prompt": p_cur["system_prompt"], "tts_provider": "", "voice_id": "",
            })
            assert r_clr.status_code == 200
            p_after = await db.get_persona("slavik")
            assert p_after["tts_provider"] == "" and p_after["voice_id"] == ""

            # PATCH /api/chats validates active_hours
            r_bad_h = await client.patch(f"/api/chats/{cid}", headers=headers, json={"active_hours": "not-hours"})
            assert r_bad_h.status_code == 400
            r_ok_h = await client.patch(f"/api/chats/{cid}", headers=headers, json={"active_hours": "09:00-23:00"})
            assert r_ok_h.status_code == 200 and r_ok_h.json()["chat"]["active_hours"] == "09:00-23:00"
    finally:
        await db.close()
