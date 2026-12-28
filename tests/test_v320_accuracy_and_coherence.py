"""v32.0 regression & contract tests: GLM diagnostics, URL preservation, archive pagination,
web image search + page image map + compare_msg_id, background_task note + 4-state finalizer,
native-format art original cache, visual QA transcription/neighbor/qa_skipped, and budgets.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot import art_pipeline as ap
from slavik_bot import background_tasks as bt
from slavik_bot import burst_sender as bs
from slavik_bot import gemini_web as gw
from slavik_bot import persona as p_mod
from slavik_bot import style_coach as sc
from slavik_bot.context_enrichment import ContextEnrichmentEngine
from slavik_bot.tool_domains import archive_scan as ascan
from slavik_bot.tool_domains import web_dispatch as wd
from slavik_bot.tool_domains import web_suite as ws
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS


def _make_img_bytes(w: int, h: int, fmt: str = "PNG", color=(120, 180, 220)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format=fmt)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. GLM StyleCoach diagnostics & error classification
# ---------------------------------------------------------------------------

async def test_v320_style_coach_classifies_empty_read_timeout_and_429_and_skip():
    # Empty httpx.ReadTimeout("") must never log empty error string
    llm_to = SimpleNamespace(chat_complete=AsyncMock(side_effect=httpx.ReadTimeout("")))
    r_to = await sc.generate_style_coach_hint(
        llm_to, chat_id=-10, chat_title="Chat", sender_name="User", trigger_text="привет как дела", recent_msgs=[]
    )
    assert r_to["ok"] is False
    assert r_to["error_kind"] == "timeout"
    assert r_to["error"] == "ReadTimeout"

    llm_429 = SimpleNamespace(chat_complete=AsyncMock(side_effect=RuntimeError("HTTP 429 usage limit reached")))
    r_429 = await sc.generate_style_coach_hint(
        llm_429, chat_id=-10, chat_title="Chat", sender_name="User", trigger_text="привет как дела", recent_msgs=[]
    )
    assert r_429["ok"] is False
    assert r_429["error_kind"] == "rate_limit_429"
    assert "429" in r_429["error"]

    llm_skip = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "[SKIP_COACH]"}))
    r_skip = await sc.generate_style_coach_hint(
        llm_skip, chat_id=-10, chat_title="Chat", sender_name="User", trigger_text="привет как дела", recent_msgs=[]
    )
    assert r_skip["ok"] is True
    assert r_skip["skipped"] is True
    assert r_skip["error_kind"] == "skip_coach"


# ---------------------------------------------------------------------------
# 2. Lossless URL preservation (HTML + Telegram UTF-16 entities)
# ---------------------------------------------------------------------------

def test_v320_strip_html_keep_links_and_utf16_entity_urls():
    html_s = 'Глянь <a href="https://youtu.be/abc?t=911">Видео на 15:11</a> и <b>ещё</b> <a href="https://xkcd.com/927/">https://xkcd.com/927/</a>'
    kept = bs.strip_html_keep_links(html_s)
    assert "[Видео на 15:11](https://youtu.be/abc?t=911)" in kept
    assert "https://xkcd.com/927/" in kept
    assert "[https://xkcd.com/927/](https://xkcd.com/927/)" not in kept
    assert "<b>" not in kept

    # Emoji before clickable link exercises UTF-16 surrogate pair offset (length 2 in UTF-16!)
    txt = "🔥 Видео на 15:11 тут"
    ent = SimpleNamespace(offset=3, length=14, url="https://youtu.be/abc?t=911")
    msg = SimpleNamespace(raw_text=txt, entities=[ent])
    out = bs.extract_text_with_entity_urls(msg)
    assert out == "🔥 [Видео на 15:11](https://youtu.be/abc?t=911) тут"


# ---------------------------------------------------------------------------
# 3. Archive scan stable pagination
# ---------------------------------------------------------------------------

def test_v320_archive_scan_provisional_vs_stable_pagination():
    res = {
        "task": "победы Гемини",
        "coverage": {"videos_asked": 10, "videos_read_whole": 4},
        "videos": {
            "v1": {"title": "Video 1", "date": "2026-01-01"},
            "v2": {"title": "Video 2", "date": "2026-01-02"},
        },
        "games": {
            "v1": [{"n": 1, "start": 0, "end": 500, "cast": "Гемини дон"}],
            "v2": [{"n": 1, "start": 0, "end": 500, "cast": "Гемини маф"}],
        },
        "hits": [
            {"video_id": "v1", "t": 100, "speaker": "Гемини", "quote": "я мирный", "kind": "прямо", "fact": "победа мафии"},
            {"video_id": "v2", "t": 120, "speaker": "Гемини", "quote": "мы выиграли", "kind": "прямо", "fact": "победа мафии"},
        ],
    }
    prov = ascan.page(res, offset=1, in_progress=True)
    assert prov["provisional"] is True
    assert prov["pagination_stable"] is False
    assert "next_offset" not in prov
    assert "pending_cursor_note" in prov
    assert prov["remaining_videos"] == 6
    assert len(prov["results"]) == 2  # offset forced to 0 while provisional

    res_done = dict(res, coverage={"videos_asked": 10, "videos_read_whole": 10})
    final = ascan.page(res_done, offset=0, in_progress=False)
    assert final["provisional"] is False
    assert final["pagination_stable"] is True
    assert final["remaining_videos"] == 0
    assert final["found"]["game_keys"] == ["v1#1", "v2#1"]


# ---------------------------------------------------------------------------
# 4. Web image search, page image map, Gemini summary label, compare_msg_id & budgets
# ---------------------------------------------------------------------------

def test_v320_extract_html_page_images():
    html_doc = """
    <html><head>
      <meta property="og:image" content="/og_banner.png">
    </head><body>
      <img src="/favicon.ico" width="16" height="16">
      <a href="https://imgs.xkcd.com/comics/standards_2x.png">
        <img src="//imgs.xkcd.com/comics/standards.png" alt="Standards" title="14 competing standards">
      </a>
      <picture>
        <source srcset="/small.webp 400w, /large.webp 1200w">
        <img src="/fallback.jpg" alt="Panel">
      </picture>
    </body></html>
    """
    imgs = ws.extract_html_page_images(html_doc, "https://xkcd.com/927/")
    urls = [x["url"] for x in imgs]
    assert "https://xkcd.com/og_banner.png" in urls
    assert "https://imgs.xkcd.com/comics/standards_2x.png" in urls
    assert not any("favicon" in u for u in urls)


async def test_v320_web_image_search_preserves_direct_files_and_pages():
    class _DummyWS(ws.WebSuiteMixin):
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat={"allow_nsfw": 0},
                chat_id=-10,
                sender_id=1,
                msg_id=1,
                turn_id="t1",
                db=SimpleNamespace(log_audit=AsyncMock()),
                settings=SimpleNamespace(tavily_api_key=""),
            )

        async def _do_web_search(self, *a, **kw):
            return {
                "query": "xkcd 14 standards",
                "results": [
                    {"url": "https://xkcd.com/927/", "title": "xkcd: Standards", "snippet": "14 competing standards"},
                    {"url": "https://imgs.xkcd.com/comics/standards.png", "title": "Standards PNG", "snippet": "comic"},
                ],
                "images": [],
            }

    d = _DummyWS()
    out = await d._do_web_image_search("site:xkcd.com 14 competing standards")
    assert any(im["url"] == "https://imgs.xkcd.com/comics/standards.png" for im in out["images"])
    assert any(pg["url"] == "https://xkcd.com/927/" for pg in out["pages"])


async def test_v320_web_inspect_image_compare_msg_id_and_memo():
    raw_target = _make_img_bytes(200, 200, "PNG", (255, 0, 0))
    raw_cand = _make_img_bytes(200, 200, "PNG", (0, 255, 0))
    vision_mock = AsyncMock(return_value="Кандидат [1] совпадает с [TARGET]")
    fetch_count = 0

    class _DummyWS(ws.WebSuiteMixin):
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat={"allow_nsfw": 0},
                chat_id=-10,
                sender_id=1,
                msg_id=1,
                turn_id="t1",
                db=SimpleNamespace(get_setting=AsyncMock(return_value=""), log_audit=AsyncMock()),
                settings=SimpleNamespace(default_vision_model="gpt-5.6-terra"),
                llm=SimpleNamespace(vision_describe=vision_mock),
                client=None,
            )

        async def _load_chat_compare_image(self, compare_msg_id: int):
            assert compare_msg_id == 41769
            return raw_target

        async def _fetch_and_verify_web_image(self, url: str, *, context_hint: str = ""):
            nonlocal fetch_count
            fetch_count += 1
            if url.endswith("missing.png"):
                raise RuntimeError("404")
            return raw_cand, "image/png", "png", {"safe": True, "model": "test", "score": 0.01}

    d = _DummyWS()
    out = await d._do_web_inspect_image("https://example.com/p1.png", question="та же сцена?", compare_msg_id=41769)
    assert "[TARGET] Исходник из чата #41769" in out
    assert "Кандидат [1] совпадает" in out
    assert fetch_count == 1
    assert vision_mock.await_count == 1
    assert "[TARGET #41769]" in vision_mock.await_args.kwargs["prompt"]
    out = await d._do_batch_web_inspect_images(
        ["https://example.com/missing.png", "https://example.com/p2.png"], compare_msg_id=41769
    )
    assert "[1] https://example.com/p2.png" in out
    assert "[1]..[1]" in vision_mock.await_args.kwargs["prompt"]


def test_v320_budgets_strictly_respected():
    assert len(TOOL_SCHEMAS) == 55
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100
    s_sfw = p_mod.build_static_system_prompt(p_mod.DEFAULT_PERSONAS[0], {"chat_id": -10, "allow_nsfw": 0}, [])
    s_nsfw = p_mod.build_static_system_prompt(p_mod.DEFAULT_PERSONAS[0], {"chat_id": -10, "allow_nsfw": 1}, [])
    assert len(s_sfw) < 15600
    assert len(s_nsfw) < 15600


# ---------------------------------------------------------------------------
# 5. Background task note (#6482) & 4-state finalizer (#6353)
# ---------------------------------------------------------------------------

def test_v320_background_task_note_author_and_child_art_targeting():
    mgr = bt.BackgroundTaskManager()
    job = bt.BackgroundTaskJob(
        job_id="bg1",
        chat_id=-100,
        delivery_topic=0,
        delivery_reply=10,
        msg_id=10,
        sender_id=500,
        sender_name="Макс",
        sender_username="max",
        task="сделай открытку",
        child_art_job_ids=["art_child_1"],
    )
    mgr._jobs["bg1"] = job
    mgr._chat_jobs[-100] = ["bg1"]

    seen_targets: list[str] = []

    class _DummyArt:
        def attach_clarification_to_active_job(self, chat_id, clar, *, user_id=0, target_job_id=""):
            seen_targets.append(target_job_id)
            return {"job_id": target_job_id, "folded": True}

    art = _DummyArt()
    # Non-author participant note -> queued for worker LLM, must NOT directly mutate foreign ArtJob!
    r_other = mgr.add_note(-100, "bg1", "Чур Добряшка рядом со мной", actor_id=600, actor_name="Алексей", is_owner=False, art=art)
    assert r_other["ok"] is True
    assert r_other["is_author_or_owner"] is False
    assert seen_targets == []
    assert job.version == 2
    assert len(job.notes) == 1 and job.notes[0]["read"] is False

    # Author note -> queued AND forwarded strictly by explicit target_job_id="art_child_1"!
    r_auth = mgr.add_note(-100, "bg1", "Поставь Добряшку справа", actor_id=500, actor_name="Макс", is_owner=False, art=art)
    assert r_auth["ok"] is True
    assert r_auth["is_author_or_owner"] is True
    assert seen_targets == ["art_child_1"]
    assert job.version == 3


async def test_v320_background_finalizer_4state_pending_arts_not_marked_sent():
    from slavik_bot.tg_client import SlavikUserbot
    llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "SILENT"}))
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.llm, bot.settings, bot.db = llm, SimpleNamespace(), None
    bot._is_write_blocked = lambda _: False
    mgr = bt.BackgroundTaskManager(bot=bot)
    job = bt.BackgroundTaskJob(
        job_id="bg2",
        chat_id=-100,
        delivery_topic=0,
        delivery_reply=10,
        msg_id=10,
        sender_id=500,
        sender_name="Макс",
        sender_username="max",
        task="переведи 3 комикса",
        child_art_job_ids=["a1", "a2", "a3"],
    )
    art_jobs = [
        SimpleNamespace(job_id="a1", status="running", raw_request="комикс 1", error="", delivered=False),
        SimpleNamespace(job_id="a2", status="running", raw_request="комикс 2", error="", delivered=False),
        SimpleNamespace(job_id="a3", status="running", raw_request="комикс 3", error="", delivered=False),
    ]
    bg_ctx = SimpleNamespace(
        chat={"enabled": 1, "allow_tg_links": 1},
        db=None,
        is_owner=False,
        trigger_text="переведи 3 комикса",
        sent_media_in_turn=False,
        replied_in_turn=False,
        sent_msg_ids_in_turn=[],
        sent_files_log_in_turn=[],
        art_jobs_spawned_in_turn=3,
        art=SimpleNamespace(jobs=art_jobs),
        sender=None,
        client=None,
        verified_msg_ids=set(),
    )
    await mgr._deliver_result(bg_ctx, job, "Запустил перевод всех трёх страниц")
    model_input = llm.chat_complete.await_args.args[0][-1]["content"]
    assert all(f"арт #a{i}" in model_input for i in range(1,4))
    assert "УЖЕ ОТПРАВЛЕНО В ЧАТ (НЕ ДУБЛИРУЙ!)" not in model_input
    assert not job.summary
    assert job.delivered is False  # arts are still rendering, not falsely marked delivered!


# ---------------------------------------------------------------------------
# 6. Art original cache (native format + caps + purge) & Visual QA fixes
# ---------------------------------------------------------------------------

def test_v320_art_original_cache_native_format_and_caps(tmp_path: Path):
    settings = SimpleNamespace(data_dir=str(tmp_path))
    pipe = ap.ArtPipeline(settings, None, None, None)
    pipe._art_orig_cache_max_files = 2
    pipe._art_orig_cache_max_bytes = 500_000

    png_b = _make_img_bytes(120, 120, "PNG", (10, 20, 30))
    jpg_b = _make_img_bytes(120, 120, "JPEG", (40, 50, 60))
    pipe._save_art_original_sync(-10, 101, png_b, "image/png")
    pipe._save_art_original_sync(-10, 102, jpg_b, "image/jpeg")

    got_png = pipe.load_art_original_sync(-10, 101)
    got_jpg = pipe.load_art_original_sync(-10, 102)
    assert got_png is not None and got_png[0] == png_b and got_png[1] == "image/png"
    assert got_jpg is not None and got_jpg[0] == jpg_b and got_jpg[1] == "image/jpeg"
    # Chat isolation
    assert pipe.load_art_original_sync(-99, 101) is None

    # Adding 3rd file evicts oldest (max_files=2)
    pipe._save_art_original_sync(-10, 103, png_b, "image/png")
    files = list((tmp_path / "art_originals").iterdir())
    assert len(files) == 2

    # Explicit delete purge
    removed = pipe.purge_art_originals(-10, [103])
    assert removed == 1
    assert pipe.load_art_original_sync(-10, 103) is None


async def test_v320_visual_qa_missing_ok_is_skipped_and_neighbor_false_fails():
    tall_img = _make_img_bytes(400, 900, "PNG")
    crops = ap._build_qa_zoom_crops(tall_img)
    assert len(crops) == 2
    assert ap._build_qa_zoom_crops(_make_img_bytes(800, 600, "PNG")) == []

    # Missing `ok` key in JSON must return qa_skipped (NOT silent ok=True!)
    llm_missing = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": '{"problems": []}'}))
    pipe = ap.ArtPipeline(SimpleNamespace(), None, llm_missing, None)
    ok, hint = await pipe.visual_qa_check(tall_img, "image/png", "перевод комикса", "gpt-5.6-terra", False)
    assert ok is True and hint == "qa_skipped"

    # neighbor_preserved: false in edit_mode must force ok=False even if model wrote ok: true
    base_img = _make_img_bytes(400, 900, "PNG", (10, 10, 10))
    llm_clone = SimpleNamespace(
        chat_complete=AsyncMock(
            return_value={
                "content": json.dumps({
                    "transcribed_text": ["Привет"],
                    "neighbor_preserved": False,
                    "ok": True,
                    "severity": "critical",
                    "problems": ["маска скопировалась на соседку"],
                    "repair_hint": "Restore neighbor face from Reference 1",
                })
            }
        )
    )
    pipe2 = ap.ArtPipeline(SimpleNamespace(), None, llm_clone, None)
    ok2, hint2 = await pipe2.visual_qa_check(
        tall_img, "image/png", "поправь шею", "gpt-5.6-terra", False, ref_images=[(base_img, "image/png")], edit_mode=True
    )
    assert ok2 is False
    assert "маска" in hint2


async def test_v320_forward_provenance_clearly_marks_foreign_original():
    eng = ContextEnrichmentEngine(db=None, llm=None, settings=SimpleNamespace())
    msg = SimpleNamespace(
        fwd_from=SimpleNamespace(from_name="Иван", from_id=SimpleNamespace(user_id=432), post_author="", date=None, channel_post=0),
        views=0,
    )
    out = await eng.format_forwarded_text_rich(None, msg, "Нарисуй кота")
    assert "чужое сообщение" in out and "Иван" in out and "Нарисуй кота" in out
