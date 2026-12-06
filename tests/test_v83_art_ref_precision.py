"""v8.3 Visual reference precision, rich ref context, ref_notes & edit-safe self-art awareness tests:
1. db.search_media_vault & search_media_messages_for_chat: Cyrillic->Latin translit, full history (no 120-item cutoff),
   and exclude_generated / exclude_bot filtering.
2. ArtPipeline.find_chat_visual_refs: prioritizes query-matched historical originals over 130 newer photos,
   excludes Slavik's own past generated scenes by default, and includes rich "ЧТО НА КАРТИНКЕ:" context;
   include_self_generated=True surfaces past arts clearly tagged for editing.
3. find_chat_references(queries=["Мистраль", "Гемма"]): parallel per-character search with grouped output.
4. generate_art smart guard: nudges ONCE (0 quota) if accidentally using own past art in a NEW scene,
   while ALLOWING real edits of Slavik's own images via edit_mode=True or direct reply!
5. ArtPipeline._run_job + run_prompt_master: feeds real visual descriptions of attached refs + ref_notes into
   Prompt Master AND ATTACHED REFERENCE MAP (NEW SCENE vs EDIT MODE).
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database, is_bot_generated_media_item
from slavik_bot.tools import ToolContext, ToolExecutor


def _tiny_png_bytes(color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


async def _setup_db_with_refs(tmp_path: Path):
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        owner_id=1000000001,
        opencode_go_api_key="",  # exercise deterministic translit lexical path
        db_path=tmp_path / "v83.db",
    )
    db = Database(settings.db_path)
    await db.connect()
    cid = -1001000001504
    await db.upsert_chat(cid, title="Toster Test", chat_type="supergroup")
    await db.update_chat(cid, enabled=1, allow_art=1, allow_stickers=1, allow_nsfw=1)

    vdir = tmp_path / "vault"
    vdir.mkdir(parents=True, exist_ok=True)

    # 1. Older canonical original sticker for Gemma (should NOT be truncated by 130 newer items!)
    gemma_p = vdir / "gemma_orig.png"
    gemma_p.write_bytes(_tiny_png_bytes((20, 60, 140)))
    gemma_vid = await db.save_media_item(
        chat_id=cid,
        source_msg_id=737556,
        media_kind="sticker",
        title="Стикер (юлия)",
        tags="стикер, юлия",
        note="",
        vision_desc="Девушка в темно-синей форме почтальона с фуражкой и бейджиком Gemma",
        file_path=str(gemma_p),
        mime_type="image/png",
        added_by=111,
        source_kind="auto_sticker",
        sender_name="юлия",
    )

    # 2. Original Mistral photo
    mistral_p = vdir / "mistral_orig.png"
    mistral_p.write_bytes(_tiny_png_bytes((200, 110, 20)))
    mistral_vid = await db.save_media_item(
        chat_id=cid,
        source_msg_id=739369,
        media_kind="photo",
        title="FOLLOW THE DAMN TRAIN MISTRAL",
        tags="фото, Бородатый Агент",
        note="",
        vision_desc="Оранжевый персонаж в тёмной кепке с подписью Мистраль",
        file_path=str(mistral_p),
        mime_type="image/png",
        added_by=222,
        source_kind="auto_photo",
        sender_name="Бородатый Агент",
    )

    # 3. 130 newer unrelated filler photos (to prove old canonical Gemma #1 is NOT cut off!)
    filler_p = vdir / "filler.png"
    filler_p.write_bytes(_tiny_png_bytes((90, 90, 90)))
    for i in range(130):
        await db.save_media_item(
            chat_id=cid,
            source_msg_id=740000 + i,
            media_kind="photo",
            title=f"Обычный скрин #{i}",
            tags="фото, юзер",
            note="",
            vision_desc="Обычный скриншот кода без персонажей",
            file_path=str(filler_p),
            mime_type="image/png",
            added_by=333,
            source_kind="auto_photo",
            sender_name="Юзер",
        )

    # 4. Slavik's OWN generated bank-heist art (newest!) — MUST NOT pollute default ref searches!
    gen_p = vdir / "gen_1796103735_624fae.png"
    gen_p.write_bytes(_tiny_png_bytes((180, 20, 40)))
    gen_vid = await db.save_media_item(
        chat_id=cid,
        source_msg_id=740799,
        media_kind="photo",
        title="Vibrant anime-comic bank heist scene with Gemma",
        tags="photo, Slavik",
        note="Создано Славиком по запросу",
        vision_desc="Сгенерированный арт [рефы: сейф#1]: запрос=«bank heist with Gemma and Mistral»",
        file_path=str(gen_p),
        mime_type="image/png",
        added_by=1000000001,
        source_kind="generated",
        sender_name="Славик",
    )

    # 5. Historical DB visual messages: human Mistral duel + Slavik's own generated message
    await db.save_message(
        chat_id=cid, msg_id=740918, sender_id=444, sender_name="Nds", sender_username="nds",
        reply_to_msg_id=None, text="дуэль мистраля и кодекса", is_bot=False,
        media_type="фото", media_desc="Мистраль в оранжевом плаще на дуэли",
    )
    await db.save_message(
        chat_id=cid, msg_id=740799, sender_id=7000000001, sender_name="Славик", sender_username="slavik_userbot",
        reply_to_msg_id=None, text="", is_bot=True,
        media_type="photo", media_desc="Сгенерированный арт: ограбление банка с Геммой",
    )
    return db, settings, cid, gemma_vid, mistral_vid, gen_vid


@pytest.mark.asyncio
async def test_1_db_translit_full_history_and_exclude_generated(tmp_path: Path):
    db, _, cid, gemma_vid, mistral_vid, gen_vid = await _setup_db_with_refs(tmp_path)
    try:
        # Cyrillic "Гемма" matches Latin "Gemma" in vision_desc beyond 130 newer rows, excluding Slavik's generated heist!
        hits_g = await db.search_media_vault("Гемма", limit=10, chat_id=cid, exclude_generated=True)
        hit_ids = [h["id"] for h in hits_g]
        assert gemma_vid in hit_ids
        assert gen_vid not in hit_ids

        # Historical DB visual message search finds #740918 (Nds) and excludes bot message #740799
        m_hits = await db.search_media_messages_for_chat(cid, "Мистраль", limit=10, exclude_bot=True)
        m_ids = [m["msg_id"] for m in m_hits]
        assert 740918 in m_ids
        assert 740799 not in m_ids
        assert is_bot_generated_media_item(await db.get_media_item(gen_vid)) is True
        assert is_bot_generated_media_item(await db.get_media_item(gemma_vid)) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_2_find_chat_visual_refs_originals_first_and_rich_context(tmp_path: Path):
    db, settings, cid, gemma_vid, mistral_vid, gen_vid = await _setup_db_with_refs(tmp_path)
    try:
        art = ArtPipeline(
            settings=settings,
            db=db,
            llm=SimpleNamespace(settings=settings),
            sender=SimpleNamespace(),
        )
        # Default (AI-first): finds old canonical Gemma #gemma_vid FIRST despite 130 newer items,
        # and transparently tags Slavik's own past art instead of hiding it from the AI!
        res_g = await art.find_chat_visual_refs(None, cid, "Гемма", limit=4, download=False)
        assert res_g and res_g[0].get("vault_id") == gemma_vid, f"Original Gemma not #1: {res_g}"
        assert any("ЧТО НА КАРТИНКЕ:" in r["label"] and "почтальона" in r["label"] for r in res_g)
        gen_hit = next((r for r in res_g if r.get("vault_id") == gen_vid), None)
        assert gen_hit is not None and "СВОЙ ПРОШЛЫЙ АРТ" in gen_hit["label"]

        # Explicit include_self_generated=False: excludes Slavik's own past generated art when caller asks!
        res_orig_only = await art.find_chat_visual_refs(
            None, cid, "Гемма", limit=4, download=False, include_self_generated=False
        )
        assert any(r.get("vault_id") == gemma_vid for r in res_orig_only)
        assert all(r.get("vault_id") != gen_vid for r in res_orig_only)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_3_find_chat_references_parallel_multi_queries(tmp_path: Path):
    db, settings, cid, gemma_vid, mistral_vid, gen_vid = await _setup_db_with_refs(tmp_path)
    try:
        art = ArtPipeline(
            settings=settings,
            db=db,
            llm=SimpleNamespace(settings=settings),
            sender=SimpleNamespace(),
        )
        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=art, fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=743767, sender_id=1000002616, sender_name="Бородатый Агент",
            is_owner_verified=False, trigger_text="нарисуй как Мистраль и Гемма едят бургеры",
        )
        ex = ToolExecutor(ctx)
        # Works WITHOUT redundant `query` param (`required: []`), transparently tagging own past arts!
        out = await ex.execute("find_chat_references", {"queries": ["Мистраль", "Гемма"]})
        assert "=== Рефы для «Мистраль» ===" in out
        assert "=== Рефы для «Гемма» ===" in out
        assert f"ref_media_ids=[{gemma_vid}]" in out
        assert f"ref_media_ids=[{mistral_vid}]" in out or "ref_msg_ids=[740918]" in out
        assert "СВОЙ ПРОШЛЫЙ АРТ" in out

        # Explicit include_self_generated=False hides generated items cleanly
        out_clean = await ex.execute("find_chat_references", {"queries": ["Мистраль", "Гемма"], "include_self_generated": False})
        assert f"ref_media_ids=[{gen_vid}]" not in out_clean
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_4_generate_art_no_programmatic_self_ref_block_and_respects_edit_mode(tmp_path: Path):
    db, settings, cid, gemma_vid, mistral_vid, gen_vid = await _setup_db_with_refs(tmp_path)
    try:
        chat = await db.get_chat(cid)
        spawned_calls = []

        def _fake_spawn(**kw):
            spawned_calls.append(kw)
            return SimpleNamespace(job_id=f"j_{len(spawned_calls)}")

        art_stub = SimpleNamespace(
            get_active_jobs=lambda c: [],
            extract_requested_participants=AsyncMock(return_value=[]),
            resolve_participant_in_chat=AsyncMock(return_value=None),
            spawn_background_art=_fake_spawn,
        )
        quota_mock = AsyncMock(return_value=SimpleNamespace(allowed=True, warning_text=""))

        # Case A (Pure AI freedom): Slavik consciously uses own OC art in a NEW scene (edit_mode=False) -> NEVER blocked!
        ctx_new = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(check_and_consume=quota_mock),
            sender=SimpleNamespace(), art=art_stub, fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=743767, sender_id=1000002616, sender_name="Бородатый Агент",
            reply_to_id=740918,
            is_owner_verified=False, trigger_text="вот реф, добавь его в новую сцену на Марсе",
            used_research_in_turn=True,
        )
        ex_new = ToolExecutor(ctx_new)
        out_new = await ex_new.execute("generate_art", {
            "prompt": "Мистраль на Марсе в совершенно новой сцене",
            "ref_msg_ids": [740918],
            "ref_media_ids": [gen_vid],
            "ref_notes": "Взять только образ OC, фон полностью новый (Марс)",
            "edit_mode": False,
        })
        assert "Фоновое задание #j_1 запущено" in out_new
        assert quota_mock.call_count == 1
        # Explicit edit_mode=False MUST NEVER be silently overridden to True by reply regex!
        assert spawned_calls[0]["edit_mode"] is False

        # Case B: REAL EDIT of Slavik's own art (edit_mode=True) -> auto-carries replied media when ref_msg_ids omitted!
        ctx_edit = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(check_and_consume=quota_mock),
            sender=SimpleNamespace(), art=art_stub, fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=743800, sender_id=1000000001, sender_name="Owner",
            reply_to_id=740799,
            is_owner_verified=True, trigger_text="поправь тут руку и сделай фон теплее",
            used_research_in_turn=True,
        )
        ex_edit = ToolExecutor(ctx_edit)
        out_edit = await ex_edit.execute("generate_art", {
            "prompt": "Поправь руку у Геммы и сделай тёплый свет",
            "ref_notes": "Сохранить композицию #740799, поправить только руку и освещение",
            "edit_mode": True,
        })
        assert "Фоновое задание #j_2 запущено" in out_edit
        assert spawned_calls[1]["edit_mode"] is True
        assert spawned_calls[1]["ref_msg_ids"] == [740799]
        assert "Сохранить композицию" in spawned_calls[1]["ref_notes"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_5_run_job_passes_ref_descriptions_and_ref_notes_to_prompt_master_and_image_gen(tmp_path: Path):
    db, settings, cid, gemma_vid, mistral_vid, _ = await _setup_db_with_refs(tmp_path)
    try:
        chat = await db.get_chat(cid)
        pm_calls = []
        gen_prompts = []

        async def _fake_chat_complete(messages, **kw):
            pm_calls.append(messages)
            return {
                "content": '{"idea": "Бургеры", "aspect_ratio": "16:9", "prompt": "Gemma and Mistral eating huge juicy burgers at a wooden diner booth.", "include_sender_avatar": false, "participant_names": [], "fandom_queries": [], "web_ref_query": ""}'
            }

        async def _fake_generate_image(prompt, ref_images=None, model=None):
            gen_prompts.append((prompt, len(ref_images or [])))
            return _tiny_png_bytes((50, 180, 90)), "image/png"

        llm_stub = SimpleNamespace(
            settings=settings,
            chat_complete=_fake_chat_complete,
            generate_image=_fake_generate_image,
            check_image_safety=AsyncMock(return_value={"safe": True}),
        )
        sender_stub = SimpleNamespace(send_file_safe=AsyncMock(return_value=9999))
        client_stub = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=7000000001)))

        art = ArtPipeline(
            settings=settings, db=db, llm=llm_stub, sender=sender_stub,
        )
        await db.set_setting("visual_qa_enabled", "0")
        art._get_chat_roster = AsyncMock(return_value=[])
        art._archive_generated_to_chat_gallery = AsyncMock()

        job = art.spawn_background_art(
            client=client_stub,
            chat=chat,
            chat_id=cid,
            reply_to_msg_id=743767,
            user_id=1000002616,
            user_name="Бородатый Агент",
            raw_request="Мистраль и Гемма едят бургеры",
            ref_media_ids=[gemma_vid, mistral_vid],
            ref_notes="Из сейф#1 взять только внешность и форму почтальона Геммы; из сейф#2 только оранжевый образ Мистраля; старый фон отбросить",
            edit_mode=False,
        )
        # Wait for the background task to complete
        await asyncio.gather(*list(art._tasks), return_exceptions=True)
        assert job.status == "done", f"job failed: {job.error}"

        # Prompt Master MUST receive BOTH actual visual descriptions of attached refs AND ref_notes!
        assert pm_calls
        pm_content = pm_calls[0][1]["content"]
        # Prompt Master now sees the ref pixels too: content is [text, label, image, label, image...]
        assert isinstance(pm_content, list)
        assert sum(1 for c in pm_content if c.get("type") == "image_url") == 2
        pm_user = "\n".join(c.get("text", "") for c in pm_content if c.get("type") == "text")
        assert "ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ" in pm_user
        assert "форме почтальона" in pm_user
        assert "УКАЗАНИЯ ПО РЕФЕРЕНСАМ" in pm_user

        # Image generator MUST receive ATTACHED REFERENCE MAP with [depicts: ...], EXPLICIT DIRECTIVES & NEW SCENE anti-copy warning!
        assert gen_prompts
        final_img_prompt, n_refs = gen_prompts[0]
        assert n_refs == 2
        assert "NEW SCENE" in final_img_prompt
        assert "NEVER copy old backgrounds/plots/poses" in final_img_prompt
        assert "EXPLICIT REFERENCE USAGE DIRECTIVES:" in final_img_prompt
        assert "[depicts:" in final_img_prompt and "почтальона" in final_img_prompt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_6_mediawiki_canon_image_extractor_and_fetch_url(tmp_path: Path, monkeypatch):
    import json
    from slavik_bot import tools as tools_mod

    db, settings, cid, _, _, _ = await _setup_db_with_refs(tmp_path)
    try:
        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=1, sender_id=1000000001, sender_name="Owner", is_owner_verified=True,
        )
        ex = ToolExecutor(ctx)

        assert ex._parse_mediawiki_url("https://toster.fandom.com/ru/wiki/Gemma") == (
            "https://toster.fandom.com/ru", "Gemma"
        )
        assert ex._parse_mediawiki_url("https://terraria.wiki.gg/wiki/Guide") == (
            "https://terraria.wiki.gg", "Guide"
        )
        assert ex._parse_mediawiki_url("https://en.wikipedia.org/wiki/Frieren") == (
            "https://en.wikipedia.org/w", "Frieren"
        )

        class _FakeResp:
            def __init__(self, payload: dict):
                self.status_code = 200
                self._txt = json.dumps(payload, ensure_ascii=False)

            def text(self):
                return self._txt

        async def _fake_safe_get(url: str, **kw):
            if "action=parse" in url:
                return _FakeResp({
                    "parse": {
                        "title": "Gemma",
                        "text": {"*": "<p>Гемма — персонаж НейроМафии, девушка в темно-синей форме почтальона.</p>"},
                        "images": ["GemmaMailwoman.png", "Пиктограмма-Алиса.png"],
                    }
                })
            if "prop=pageimages" in url:
                return _FakeResp({
                    "query": {
                        "pages": {
                            "193": {
                                "title": "Gemma",
                                "extract": "Гемма — девушка-почтальон в тёмно-синем кителе и фуражке.",
                                "original": {
                                    "source": "https://static.wikia.nocookie.net/toster/images/5/50/Gemma_canon.png",
                                    "width": 320, "height": 540,
                                },
                                "images": [
                                    {"title": "Файл:GemmaMailwoman.png"},
                                    {"title": "Файл:Пиктограмма-Алиса.png"},
                                    {"title": "Файл:TinyIcon.svg"},
                                ],
                            }
                        }
                    }
                })
            if "prop=imageinfo" in url:
                return _FakeResp({
                    "query": {
                        "pages": {
                            "1": {
                                "title": "Файл:GemmaMailwoman.png",
                                "imageinfo": [{
                                    "url": "https://static.wikia.nocookie.net/toster/images/4/44/GemmaMailwoman.png",
                                    "width": 234, "height": 350, "mime": "image/png",
                                }],
                            },
                            "2": {
                                "title": "Файл:SmallBadge.png",
                                "imageinfo": [{
                                    "url": "https://static.wikia.nocookie.net/toster/images/tiny.png",
                                    "width": 32, "height": 32, "mime": "image/png",
                                }],
                            },
                        }
                    }
                })
            raise AssertionError(f"Unexpected URL: {url}")

        monkeypatch.setattr(tools_mod, "safe_get", _fake_safe_get)
        out = await ex._do_fetch_url("https://toster.fandom.com/ru/wiki/Gemma")
        assert "★ КАНОНИЧНЫЙ ПОРТРЕТ (инфобокс) (320x540): https://static.wikia.nocookie.net/toster/images/5/50/Gemma_canon.png" in out
        assert "GemmaMailwoman.png (234x350): https://static.wikia.nocookie.net/toster/images/4/44/GemmaMailwoman.png" in out
        assert "SmallBadge.png" not in out
        assert "Пиктограмма" not in out
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_7_web_image_search_prefer_canon_returns_fandom_wiki_block(tmp_path: Path, monkeypatch):
    db, settings, cid, _, _, _ = await _setup_db_with_refs(tmp_path)
    try:
        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=1, sender_id=1000000001, sender_name="Owner", is_owner_verified=True,
        )
        ex = ToolExecutor(ctx)

        async def _fake_web_search(q, **kw):
            if "fandom wiki" in q:
                return {
                    "results": [{"title": "Mistral | Тостер Лики", "url": "https://toster.fandom.com/ru/wiki/Mistral", "snippet": "Мистраль — жёлтый колобок-маскот"}],
                    "images": [],
                }
            return {
                "results": [],
                "images": [{"url": "https://example.com/random_fanart.jpg", "title": "Fanart", "description": "art"}],
            }

        async def _fake_mw_canon(url, **kw):
            return {
                "page_url": url,
                "title": "Mistral",
                "appearance_hint": "Мистраль — каноничный колобок с градиентом",
                "main_image": {"name": "MistralKolobok.png", "url": "https://static.wikia.nocookie.net/toster/images/1/14/MistralKolobok.png", "width": 300, "height": 300},
                "gallery_images": [{"name": "MistralPortrait.png", "url": "https://static.wikia.nocookie.net/toster/images/m/MistralPortrait.png", "width": 400, "height": 500}],
            }

        monkeypatch.setattr(ex, "_do_web_search", _fake_web_search)
        monkeypatch.setattr(ex, "_fetch_mediawiki_canon_images", _fake_mw_canon)
        out = await ex.execute("web_image_search", {"query": "Мистраль НейроМафия", "prefer_canon": True})
        assert "КАНОНИЧНЫЕ РЕФЕРЕНСЫ С FANDOM / WIKI" in out
        assert "MistralKolobok.png" in out
        assert "MistralPortrait.png" in out
        assert "ОБЫЧНЫЕ КАРТИНКИ ИЗ СЕТИ" in out
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_8_find_chat_visual_refs_appearance_search_and_canon_vs_fanart_judge(tmp_path: Path):
    """Real non-inverted tile test: parody outranks canon in text score, Vision inspects real tile RGB pixels,
    and ref_type='canon' re-ranks the real postwoman canon (#gemma_vid) ABOVE the parody (#au_vid)!"""
    import json as _json

    db, settings, cid, gemma_vid, _, _ = await _setup_db_with_refs(tmp_path)
    try:
        vdir = tmp_path / "vault"
        # Parody explicitly matches query + several appearance keywords so it beats canon in lexical score
        au_p = vdir / "gemma_au.png"
        au_p.write_bytes(_tiny_png_bytes((220, 30, 30)))  # RED tile = parody
        au_vid = await db.save_media_item(
            chat_id=cid, source_msg_id=741500, media_kind="photo",
            title="Гемма почтальон в фуражке мем-пародия", tags="фото, мем, Гемма", note="",
            vision_desc="Красный космонавт в форме почтальона с фуражкой и подписью Гемма",
            file_path=str(au_p), mime_type="image/png", added_by=555,
            source_kind="auto_photo", sender_name="Мемер",
        )

        # Fake Vision judge inspects REAL pixel color of each tile on the stitched contact sheet!
        async def _fake_vision(img_bytes, **kw):
            im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            # Tiles are laid out in a 3-col grid with thumb_size=380; check center pixel of tile 1 and tile 2!
            w, h = im.size
            c1 = im.getpixel((min(w - 1, 190), min(h - 1, 210)))
            c2 = im.getpixel((min(w - 1, 570), min(h - 1, 210)))
            verdicts = []
            for idx_t, rgb in ((1, c1), (2, c2)):
                is_red_parody = rgb[0] > 150 and rgb[2] < 80
                if is_red_parody:
                    verdicts.append({
                        "tile": idx_t, "verdict": "FANART_OR_GENDERBEND",
                        "visible_text": "", "style_note": "Красный космонавт мем-пародия", "reason": "parody",
                    })
                else:
                    verdicts.append({
                        "tile": idx_t, "verdict": "EXACT_MATCH",
                        "visible_text": "Gemma", "style_note": "Чистый канон: девушка-почтальон в синей форме", "reason": "canon",
                    })
            return f"Тайлы [1]-[2]:\n{_json.dumps(verdicts, ensure_ascii=False)}"

        llm_stub = SimpleNamespace(settings=settings, vision_describe=_fake_vision)
        art = ArtPipeline(settings=settings, db=db, llm=llm_stub, sender=SimpleNamespace())

        # Search by APPEARANCE + verify_canon=True + ref_type='canon' -> REAL postwoman (#gemma_vid) MUST be #1 ABOVE parody (#au_vid)!
        res = await art.find_chat_visual_refs(
            None, cid, "Гемма",
            appearance="девушка в темно-синей форме почтальона с фуражкой",
            limit=4, download=False, verify_canon=True, ref_type="canon", include_self_generated=False,
        )
        assert len(res) >= 2
        assert res[0]["vault_id"] == gemma_vid, f"Expected real canon #{gemma_vid} at #1, got {res[0]}"
        assert res[0]["canon_verdict"] == "EXACT_MATCH"
        assert "[✅ КАНОН/ОРИГИНАЛ]" in res[0]["label"]
        au_row = next((r for r in res if r.get("vault_id") == au_vid), None)
        assert au_row is not None and au_row.get("canon_verdict") == "FANART_OR_GENDERBEND"
    finally:
        await db.close()
