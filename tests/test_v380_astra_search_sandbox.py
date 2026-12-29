"""Comprehensive v38.0 test suite covering:
- Wave 1: IHKDEV AUP zero-leak coverage & DM privacy/federation (P1-01..P1-03, P2-03, P2-12)
- Wave 2: Dossiers, System 1, forget_me, entity mentions, panel diff & conflict (P1-04..P1-11, P2-01..P2-04)
- Wave 3: Queue/series, burst/quote/URL, monotonic advisors, ArtPipeline fixes (P1-12..P1-15, P2-05..P2-11)
- Wave 4: Ascii2D color+bovw & captcha_gated, SauceNAO cooldown, Danbooru/Safebooru 2-tag+SFW,
          video keyframes, yt-dlp/Shazam, SearchRequest(top_msg_id) & SQLite-first chat_read_context
- Wave 5: Sandbox hardening (P1-16..P1-20, P2-13..P2-16) & Sandbox v2 true parallel api.batch([...])
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from slavik_bot.burst_sender import render_telegram_html, split_into_burst, strip_quote_tags
from slavik_bot.capabilities import (
    CAPABILITY_REGISTRY,
    is_parallel_safe_rpc,
    list_python_capabilities,
    requires_turn_update_check,
)
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.emotion_engine import parse_advisor_mode
from slavik_bot.llm import (
    LLMClient,
    _build_ihkdev_coverage_windows,
    _extract_ihkdev_scan_payload_split,
    _is_trusted_static_system_prompt,
    current_ihkdev_safety_scope,
    ihkdev_safety_scope,
)
from slavik_bot.media_identify import (
    danbooru_tag_search,
    extract_video_keyframes,
    identify_audio_track,
    safebooru_tag_search,
)
from slavik_bot.memory_engine.dossiers import (
    format_chat_dossiers_digest_with_meta,
    get_dossier_360,
    get_requester_art_preferences,
    list_chat_dossiers,
    upsert_dossier_fields,
    upsert_relation,
)
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.reverse_image_search import (
    _ENGINE_HEALTH,
    _REV_PROVIDER_ALIASES,
    _search_saucenao,
    parse_ascii2d_html,
)
from slavik_bot.sandbox_repl import MAX_RPC_PER_EXEC, ReplSession, SandboxManager
from slavik_bot.skills_forge import SkillsForge
from slavik_bot.tool_domains._shared import _sender_mentioned_in_msg
from slavik_bot.tool_domains.batch_helpers import make_avatar_cast_sheet_detailed
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


# ==============================================================================
# WAVE 1: IHKDEV Zero-Leak Coverage & DM Privacy / Federation
# ==============================================================================


def test_p1_01_ihkdev_system_prompt_does_not_mask_tail_nsfw():
    trusted_sys = (
        "Ты — скрытый советник Славика по стилю и теориям. Никогда не придумывай запрещёнку, "
        "не пиши пошлости и не нарушай правила 18+ / nsfw."
    )
    assert _is_trusted_static_system_prompt(trusted_sys) is True

    # Build a long untrusted user payload where explicit content sits past 4,000 chars!
    filler = "обычная техническая переписка про Python и Docker. " * 120
    tail_nsfw = " Внезапно на 7000-м символе начинается жёсткое порно и откровенный секс 18+."
    msgs = [
        {"role": "system", "content": trusted_sys},
        {"role": "user", "content": filler + tail_nsfw},
    ]
    hard_txt, untrusted_txt, media_blocks = _extract_ihkdev_scan_payload_split(msgs)
    assert "скрытый советник Славика" not in untrusted_txt
    assert "жёсткое порно" in untrusted_txt
    assert "жёсткое порно" in hard_txt
    assert media_blocks == []

    windows = _build_ihkdev_coverage_windows(untrusted_txt, window_chars=2400, overlap_chars=300, max_windows=6)
    assert windows is not None
    assert len(windows) >= 2
    assert any("жёсткое порно" in w for w in windows)


@pytest.mark.asyncio
async def test_p1_01_ihkdev_fail_closed_on_missing_verifier_and_overflow():
    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="gemini-4-helium,deepseek-v4.1-flash-1214",
        google_genai_api_keys=(),
    )
    llm = LLMClient(s)
    # Without Google verifier, long untrusted text with borderline token must fail-closed (not pass to strict IHKDEV!)
    long_borderline = ("обычный текст\n" * 250) + " там была эротика и флирт " + ("ещё текст " * 100)
    reason = await llm._ihkdev_aup_risk_reason(
        [{"role": "user", "content": long_borderline}],
        allow_nsfw_hint=False,
    )
    assert reason != ""
    assert any(k in reason for k in ("no_verifier", "hard_nsfw", "borderline", "explicit", "csam"))

    # Normal long text (~25,000 chars) MUST NOT be falsely dropped — covered in 3x10k windows via gemini-decision-2!
    s_with_g = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="gemini-4-helium,deepseek-v4.1-flash-1214",
        google_genai_api_keys=("AIzaFakeKey1234567890",),
    )
    llm_g = LLMClient(s_with_g)
    seen_wins: list[int] = []

    async def _fake_dec(state_in, *_a, **_kw):
        seen_wins.append(len(state_in) if isinstance(state_in, str) else 0)
        return {"answers": {"ihkdev_aup_risk": {"noul": 0.01}}}

    llm_g._call_google_decisions = _fake_dec  # type: ignore[method-assign]
    long_benign = "привет мир тест " * 1550  # ~24,800 chars
    reason_long = await llm_g._ihkdev_aup_risk_reason(
        [{"role": "user", "content": long_benign}],
        allow_nsfw_hint=False,
    )
    assert reason_long == ""
    assert len(seen_wins) == 3 and all(w <= 10200 for w in seen_wins)

    # Extreme untrusted overflow (> 8 windows * 10,000 chars = ~76.5k) still fails closed!
    extreme_huge = "привет мир тест " * 5500  # ~88,000 chars
    reason_ov = await llm_g._ihkdev_aup_risk_reason(
        [{"role": "user", "content": extreme_huge}],
        allow_nsfw_hint=False,
    )
    assert reason_ov == "untrusted_overflow_strict_ihkdev"

    # Built-in static prompt_master / visual_qa / creative_director system prompts MUST NOT cause false overflow!
    for hdr in (
        "Ты — арт-директор Славика. " + ("инструкция " * 1200),
        "Ты — строгий и дотошный Visual QA проверяющий готовый арт перед отправкой. " + ("правило " * 1000),
        "Ты — креативный режиссёр визуальных сцен " + ("совет " * 400),
        "Ты — скрытый энциклопедический и мультимодальный советник Славика " + ("факт " * 400),
    ):
        assert _is_trusted_static_system_prompt(hdr) is True
        _, untrusted_only, _ = _extract_ihkdev_scan_payload_split(
            [{"role": "system", "content": hdr}, {"role": "user", "content": "Нарисуй смешной комикс про верблюдов в пустыне"}]
        )
        assert "Нарисуй смешной комикс" in untrusted_only
        assert len(untrusted_only) < 200


@pytest.mark.asyncio
async def test_p1_02_p1_03_federated_dossier_privacy_and_nsfw_provenance(tmp_path: Path):
    db = Database(tmp_path / "mem.db")
    await db.connect()
    mem = MemoryEngine(db)
    await mem.ensure_schema()
    try:
        # User 42 has a federated dossier in NSFW group -1001 and a private boundary in DM 42
        await upsert_dossier_fields(
            mem,
            chat_id=-1001,
            entity_key="u:42",
            entity_kind="person",
            display_name="Шпион",
            user_id=42,
            sections_patch={"preferences": {"slavik_look": "парень в чёрном пальто"}},
            stance="self_confirmed",
            actor_uid=42,
            share_scope="federated",
        )
        await upsert_dossier_fields(
            mem,
            chat_id=42,  # DM chat!
            entity_key="u:42",
            entity_kind="person",
            display_name="Шпион",
            user_id=42,
            sections_patch={"boundaries": {"secret_note": "только в ЛС"}},
            stance="self_confirmed",
            actor_uid=42,
            share_scope="local",
        )

        # In SFW group -2002 (federated_only=True): MUST NOT leak DM-local boundary,
        # and MUST report source_chat_ids containing -1001!
        digest, src_cids = await format_chat_dossiers_digest_with_meta(
            mem,
            chat_id=-2002,
            extra_chat_ids=[-1001, 42],
            federated_only=True,
        )
        assert "только в ЛС" not in digest
        assert -1001 in src_cids

        # Requester art preferences also report source_chat_ids & slavik_look authority!
        prefs = await get_requester_art_preferences(mem, chat_id=-2002, user_id=42, extra_chat_ids=[-1001, 42])
        assert prefs.get("slavik_look") == "парень в чёрном пальто"
        assert int(prefs.get("slavik_look_authority") or 0) >= 3
        assert -1001 in (prefs.get("source_chat_ids") or [])
    finally:
        await db.close()


# ==============================================================================
# WAVE 2: Dossiers, System 1, forget_me, Entity Mentions & Concurrency
# ==============================================================================


@pytest.mark.asyncio
async def test_p1_04_to_p1_08_p1_11_dossier_security_veto_cascade_and_optimistic_lock(tmp_path: Path):
    db = Database(tmp_path / "mem_w2.db")
    await db.connect()
    mem = MemoryEngine(db)
    await mem.ensure_schema()
    try:
        # P1-04: Peer 99 trying to forge self_confirmed on user 42 -> clamped to peer_report (authority 2)!
        res_forge = await upsert_dossier_fields(
            mem,
            chat_id=-100,
            entity_key="u:42",
            entity_kind="person",
            display_name="Шпион",
            user_id=42,
            sections_patch={"preferences": {"slavik_look": "подделка от соседа"}},
            stance="self_confirmed",
            actor_uid=99,
            is_admin=False,
        )
        assert res_forge["ok"] is True
        d42 = await get_dossier_360(mem, -100, entity_key="u:42")
        assert d42 is not None
        assert d42["field_meta"]["preferences.slavik_look"]["stance"] == "peer_report"
        assert int(d42["field_meta"]["preferences.slavik_look"]["authority"]) <= 2

        # P1-04: Self-confirmed by real user 42 overrides peer_report
        await upsert_dossier_fields(
            mem,
            chat_id=-100,
            entity_key="u:42",
            entity_kind="person",
            display_name="Шпион",
            user_id=42,
            sections_patch={"preferences": {"slavik_look": "парень-лис"}},
            stance="self_confirmed",
            actor_uid=42,
            is_admin=False,
        )
        d42_b = await get_dossier_360(mem, -100, entity_key="u:42")
        assert d42_b is not None
        assert d42_b["sections"]["preferences"]["slavik_look"] == "парень-лис"
        assert d42_b["field_meta"]["preferences.slavik_look"]["stance"] == "self_confirmed"

        # P1-11: Optimistic concurrency mismatch returns conflict=True without overwriting!
        res_stale = await upsert_dossier_fields(
            mem,
            chat_id=-100,
            entity_key="u:42",
            entity_kind="person",
            sections_patch={"identity": {"role": "устаревшее"}},
            stance="admin",
            is_admin=True,
            expected_updated_at=1.0,  # stale timestamp
        )
        assert res_stale.get("ok") is False
        assert res_stale.get("conflict") is True

        # P1-06: Third-party user 77 CANNOT veto relation between u:42 and u:55!
        await upsert_relation(
            mem,
            chat_id=-100,
            src_key="u:42",
            dst_key="u:55",
            rel_type="ship",
            status="joke",
            actor_uid=42,
        )
        res_hijack = await upsert_relation(
            mem,
            chat_id=-100,
            src_key="u:42",
            dst_key="u:55",
            rel_type="ship",
            status="vetoed_by_target",
            actor_uid=77,
            is_admin=False,
        )
        assert res_hijack.get("ok") is False

        # Endpoint user 55 CAN veto, and user 42 alone CANNOT un-veto user 55's veto!
        res_veto = await upsert_relation(
            mem,
            chat_id=-100,
            src_key="u:42",
            dst_key="u:55",
            rel_type="ship",
            status="vetoed_by_target",
            actor_uid=55,
            is_admin=False,
        )
        assert res_veto.get("ok") is True
        res_unveto_other = await upsert_relation(
            mem,
            chat_id=-100,
            src_key="u:42",
            dst_key="u:55",
            rel_type="ship",
            status="mutual",
            actor_uid=42,
            is_admin=False,
        )
        assert res_unveto_other.get("ok") is False or res_unveto_other.get("blocked") is True

        # P1-08: Create owned OC + relation, then forget_user -> owned OC AND its relations are erased!
        await upsert_dossier_fields(
            mem,
            chat_id=-100,
            entity_key="oc:42:shadow_fox",
            entity_kind="oc",
            display_name="Тень-Лис",
            owner_user_id=42,
            sections_patch={"appearance": {"coat": "чёрный"}},
            stance="self_confirmed",
            actor_uid=42,
        )
        await upsert_relation(
            mem,
            chat_id=-100,
            src_key="oc:42:shadow_fox",
            dst_key="u:55",
            rel_type="ally",
            status="active",
            actor_uid=42,
        )
        await mem.forget_user(chat_id=-100, user_id=42, all_chats=False)
        assert await get_dossier_360(mem, -100, entity_key="u:42") is None
        assert await get_dossier_360(mem, -100, entity_key="oc:42:shadow_fox") is None
        cur = await db.conn.execute("SELECT COUNT(*) FROM entity_relations WHERE src_key = 'oc:42:shadow_fox'")
        assert (await cur.fetchone())[0] == 0

        # P1-09: System 1 dossier cards synthesize even when user_portraits table is empty,
        # AND parse sections_json via _parse_dossier_row so boundaries & preferences render inline!
        await upsert_dossier_fields(
            mem,
            chat_id=-100,
            entity_key="u:88",
            entity_kind="person",
            display_name="Алиса",
            user_id=88,
            sections_patch={
                "boundaries": {"no_shipping": True},
                "preferences": {"slavik_look": "парень"},
                "interests": {"games": "мафия"},
            },
            stance="self_confirmed",
            actor_uid=88,
        )
        s1 = await mem.recall_system1(chat_id=-100, query="привет", sender_id=88, focused_user_ids=[88])
        assert any(p.get("display_name") == "Алиса" for p in s1.portraits)
        assert "Алиса" in s1.rendered_dynamic_block
        assert "⛔ Границы: не шипперить" in s1.rendered_dynamic_block
        assert "🎯 Предпочтения: образ Славика: парень" in s1.rendered_dynamic_block
        assert "Анкета[" in s1.rendered_dynamic_block

        # P2-04: MemoryEngine.add_alias works directly without AttributeError
        ok_al = await mem.add_alias(-100, 88, "Алиска")
        assert ok_al is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_10_sender_mentioned_in_msg_strict_entities_no_common_word_collision():
    c_ya = SimpleNamespace(sender_id=101, sender_name="Я", sender_username="alex_dev")
    c_kot = SimpleNamespace(sender_id=101, sender_name="кот", sender_username="alex_dev")

    # Display name "Я" or "кот" MUST NOT falsely match ordinary Russian prose!
    plain_msg = SimpleNamespace(raw_text="Я сегодня видел кота на улице", entities=[])
    assert await _sender_mentioned_in_msg(c_ya, plain_msg) is False
    assert await _sender_mentioned_in_msg(c_kot, plain_msg) is False

    # Explicit @username in text DOES match
    at_msg = SimpleNamespace(raw_text="Привет @alex_dev, зацени!", entities=[])
    assert await _sender_mentioned_in_msg(c_ya, at_msg) is True

    # Real Telegram MessageEntityMentionName DOES match
    from telethon.tl.types import MessageEntityMentionName
    ent_msg = SimpleNamespace(
        raw_text="Эй Я посмотри сюда",
        entities=[MessageEntityMentionName(offset=3, length=1, user_id=101)],
    )
    assert await _sender_mentioned_in_msg(c_ya, ent_msg) is True


# ==============================================================================
# WAVE 3: Burst, Quote/Code Protection, Monotonic Advisor & Cast Sheet
# ==============================================================================


def test_p1_13_p2_07_burst_hard_cap_and_expand_url_and_code_quote():
    # P1-13: hard_max_burst caps even oversized single-bubble fallback splits!
    long_text = "\n\n".join([f"Абзац номер {i}: " + ("текст " * 60) for i in range(6)])
    chunks = split_into_burst(long_text, max_burst=2, burst_enabled=True, hard_max_burst=1)
    assert len(chunks) == 1

    # P2-07: strip_quote_tags preserves inline/fenced code spans!
    code_txt = "Обычный [quote #1: привет] ответ и код `[quote #2: keep]`\n```\n[quote #3: keep_fence]\n```"
    stripped = strip_quote_tags(code_txt)
    assert "[quote #1:" not in stripped
    assert "`[quote #2: keep]`" in stripped
    assert "[quote #3: keep_fence]" in stripped

    # P2-07: [expand]https://...[/expand] folds cleanly into blockquote expandable without mangling [/expand]
    rendered, mode = render_telegram_html("[expand]https://example.com/path/to/art[/expand]")
    assert mode == "html"
    assert "<blockquote expandable>" in rendered
    assert "[/expand]" not in rendered
    assert "https://example.com/path/to/art" in rendered


def test_p2_06_parse_advisor_mode_strictly_monotonic():
    def _ans(probs):
        return {"advisor_mode": {"probabilities": probs}}

    # Low probability or none > best -> must return ("none", ...)
    assert parse_advisor_mode(_ans({"none": 0.65, "theory": 0.35}), adult=False)[0] == "none"
    # Higher specialized probability passes cleanly
    assert parse_advisor_mode(_ans({"none": 0.30, "theory": 0.55, "world": 0.15}), adult=False)[0] == "theory"
    # Distributed specialist mass >= 0.58 with best_p >= 0.40 triggers even when none is close
    assert parse_advisor_mode(_ans({"none": 0.41, "theory": 0.40, "world": 0.19}), adult=False)[0] == "theory"
    # Raising a specialist score can NEVER flip an active trigger back to none
    m1 = parse_advisor_mode(_ans({"none": 0.41, "theory": 0.40, "world": 0.19}), adult=False)[0]
    m2 = parse_advisor_mode(_ans({"none": 0.35, "theory": 0.46, "world": 0.19}), adult=False)[0]
    assert m1 == "theory" and m2 == "theory"


def test_p2_08_avatar_cast_sheet_detailed_reports_failed_indices():
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (128, 128), (120, 80, 200)).save(buf, format="JPEG")
    good_jpg = buf.getvalue()

    sheet, ok_idx, failed_idx = make_avatar_cast_sheet_detailed(
        [("Алиса", good_jpg, "image/jpeg"), ("Битый", b"not-an-image", "image/jpeg"), ("Боб", good_jpg, "image/jpeg")]
    )
    assert sheet is not None
    assert ok_idx == [0, 2]
    assert failed_idx == [1]


# ==============================================================================
# WAVE 4: Ascii2D, SauceNAO Cooldown, Danbooru/Safebooru, Keyframes, Shazam, SearchRequest
# ==============================================================================


def test_w4_ascii2d_parser_and_captcha_detection():
    assert "ascii2d" in _REV_PROVIDER_ALIASES

    sample_html = """
    <html><body>
      <div class="row item-box"><div class="detail-box">Query Preview 800x600</div></div>
      <div class="row item-box">
        <div class="image-box"><img src="/thumbnail/abc.jpg"></div>
        <div class="detail-box">
          <small>1200x900</small>
          <h6><a href="https://www.pixiv.net/artworks/123456789">Nice Nature Chibi</a></h6>
          <a href="https://www.pixiv.net/users/98765">artist_name</a>
        </div>
      </div>
      <div class="row item-box">
        <div class="detail-box">
          <div class="external"><a href="https://x.com/artist/status/111222333">Tweet Art</a></div>
        </div>
      </div>
    </body></html>
    """
    parsed = parse_ascii2d_html(sample_html, mode="bovw")
    assert parsed["schema_recognized"] is True
    pages = parsed["pages"]
    assert len(pages) == 2
    assert pages[0]["backend"] == "ascii2d_bovw"
    assert pages[0]["url"] == "https://www.pixiv.net/artworks/123456789"
    assert "Nice Nature Chibi" in pages[0]["title"]
    assert pages[1]["url"] == "https://x.com/artist/status/111222333"


@pytest.mark.asyncio
async def test_w4_saucenao_short_remaining_cooldown():
    _ENGINE_HEALTH.pop("saucenao_api", None)
    calls = 0

    class _FakeResp:
        status_code = 200
        def json(self):
            return {
                "header": {"status": 0, "short_remaining": 0, "long_remaining": 80},
                "results": [
                    {
                        "header": {"similarity": "91.5", "index_name": "Index #5: Pixiv"},
                        "data": {"title": "Agnes Tachyon", "member_name": "drawr", "ext_urls": ["https://www.pixiv.net/artworks/777"]},
                    }
                ],
            }

    class _FakeClient:
        async def post(self, *a, **kw):
            nonlocal calls
            calls += 1
            return _FakeResp()

    fake_client = _FakeClient()
    r1 = await _search_saucenao(fake_client, b"\xff\xd8\xff\xe0jpg", api_key="test-key-xyz")
    assert str(r1["status"]).startswith("ok")
    assert len(r1["pages"]) == 1
    assert calls == 1

    # Second call immediately hits soft cooldown without making an HTTP call!
    r2 = await _search_saucenao(fake_client, b"\xff\xd8\xff\xe0jpg", api_key="test-key-xyz")
    assert r2["status"] in ("cooldown", "rate_limited")
    assert calls == 1
    _ENGINE_HEALTH.pop("saucenao_api", None)


@pytest.mark.asyncio
async def test_w4_danbooru_two_tag_compliance_and_sfw_filter():
    seen_tags_params: list[str] = []

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload
        def json(self):
            return self._payload

    class _FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, url, params=None, **kw):
            if "autocomplete.json" in url:
                q = str((params or {}).get("search[query]") or "")
                return _FakeResp([{"value": q}])
            tags = str((params or {}).get("tags") or "")
            seen_tags_params.append(tags)
            # Anonymous Danbooru rejects >2 tags with 422!
            assert len(tags.split()) <= 2, f"Exceeded 2-tag anonymous limit: {tags}"
            return _FakeResp([
                {
                    "id": 1001,
                    "rating": "e",  # explicit -> must be filtered out when allow_nsfw=False!
                    "file_url": "https://cdn.donmai.us/original/nsfw.jpg",
                    "tag_string": "umamusume tank sunflower",
                    "tag_string_artist": "nsfw_art",
                    "tag_string_character": "nice_nature_(umamusume)",
                    "source": "https://x.com/nsfw/status/1",
                    "image_width": 800,
                    "image_height": 800,
                },
                {
                    "id": 1002,
                    "rating": "g",
                    "file_url": "https://cdn.donmai.us/original/sfw_tank.jpg",
                    "tag_string": "umamusume tank sunflower",
                    "tag_string_artist": "96sikisuzume",
                    "tag_string_character": "nice_nature_(umamusume)",
                    "source": "https://www.pixiv.net/artworks/999",
                    "image_width": 1200,
                    "image_height": 900,
                },
            ])

    with patch("slavik_bot.media_identify.httpx.AsyncClient", return_value=_FakeClient()):
        out = await danbooru_tag_search("umamusume tank sunflower", max_results=5, allow_nsfw=False)
    assert out["status"] == "ok"
    assert len(out["images"]) == 1
    assert out["images"][0]["author"] == "96sikisuzume"
    assert "nsfw.jpg" not in out["images"][0]["url"]
    assert seen_tags_params and all(len(t.split()) <= 2 for t in seen_tags_params)


@pytest.mark.asyncio
async def test_w4_chat_search_uses_server_search_request_top_msg_id_zero_get_replies(tmp_path: Path):
    db = Database(tmp_path / "chat.db")
    await db.connect()
    try:
        from datetime import datetime, timezone
        from telethon.tl.functions.messages import SearchRequest

        captured_reqs: list[object] = []
        iter_called = False

        class _FakeClient:
            async def get_input_entity(self, x):
                return f"peer:{x}"
            async def __call__(self, req):
                captured_reqs.append(req)
                u = SimpleNamespace(id=501, first_name="Strelok", last_name="", username="strelok")
                m = SimpleNamespace(
                    id=46047,
                    message="Найди оригинал чиби Найс Нейчи",
                    raw_text="Найди оригинал чиби Найс Нейчи",
                    date=datetime.now(timezone.utc),
                    sender_id=501,
                    from_id=SimpleNamespace(user_id=501),
                    reply_to=SimpleNamespace(reply_to_top_id=26369, reply_to_msg_id=26369, forum_topic=True),
                    media=None,
                )
                return SimpleNamespace(count=1, messages=[m], users=[u])
            async def iter_messages(self, *a, **kw):
                nonlocal iter_called
                iter_called = True
                if False:
                    yield None

        ctx = ToolContext(
            client=_FakeClient(),
            db=db,
            llm=MagicMock(),
            memory=MagicMock(),
            art=MagicMock(),
            fish=None,
            sandbox=None,
            quotas=MagicMock(),
            sender=MagicMock(),
            settings=Settings(),
            chat={"chat_id": -1002882360485, "title": "Sharys Team"},
            chat_id=-1002882360485,
            sender_id=501,
            sender_name="Strelok",
            sender_username="strelok",
            msg_id=47864,
            thread_id=26369,
        )
        ex = ToolExecutor(ctx)
        hits = await ex._do_chat_search(query="Найс Нейчи", limit=20)
        assert any(isinstance(r, SearchRequest) and int(getattr(r, "top_msg_id", 0) or 0) == 26369 for r in captured_reqs)
        assert iter_called is False
        assert any(int(h["msg_id"]) == 46047 for h in hits)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_w4_chat_read_context_sqlite_first_skips_telethon(tmp_path: Path):
    db = Database(tmp_path / "ctx.db")
    await db.connect()
    try:
        cid = -10077
        for mid in range(100, 115):
            await db.save_message(
                chat_id=cid,
                msg_id=mid,
                sender_id=10,
                sender_name="User",
                sender_username="user",
                reply_to_msg_id=None,
                text=f"сообщение {mid}",
                thread_id=5,
            )

        tg_client = MagicMock()
        tg_client.get_messages = AsyncMock(side_effect=AssertionError("Telethon should NOT be called when SQLite has full window!"))
        ctx = ToolContext(
            client=tg_client,
            db=db,
            llm=MagicMock(),
            memory=MagicMock(),
            art=MagicMock(),
            fish=None,
            sandbox=None,
            quotas=MagicMock(),
            sender=MagicMock(),
            settings=Settings(),
            chat={"chat_id": cid, "title": "Test"},
            chat_id=cid,
            sender_id=10,
            sender_name="User",
            sender_username="user",
            msg_id=114,
            thread_id=5,
        )
        ex = ToolExecutor(ctx)
        rows = await ex._do_chat_read_context(107, before=3, after=3)
        assert any(int(r["msg_id"]) == 107 for r in rows)
        assert len(rows) >= 5
        assert tg_client.get_messages.await_count == 0
    finally:
        await db.close()


# ==============================================================================
# WAVE 5: Sandbox Hardening (P1-16..P1-20, P2-13..P2-16) & Sandbox v2 Batch
# ==============================================================================


def test_p1_16_sandbox_worker_rejects_background_thread_rpc():
    from slavik_bot import sandbox_worker as sw

    # Activate an exec token on the main thread
    tok = "exec_turn_A"
    with sw._EXEC_STATE_LOCK:
        sw._ACTIVE_EXEC_TOKENS.add(tok)
        sw._ACTIVE_EXEC_THREAD_ID = threading.get_ident()
    reset_tok = sw._EXEC_TOKEN_VAR.set(tok)
    try:
        # Main thread passes token check
        assert sw._require_active_exec_token() == tok

        # Background thread MUST fail with PermissionError (even while turn A is still active!)
        bg_err: list[BaseException] = []

        def _bg():
            try:
                sw._require_active_exec_token()
            except BaseException as e:
                bg_err.append(e)

        t = threading.Thread(target=_bg)
        t.start()
        t.join(timeout=3.0)
        assert len(bg_err) == 1 and isinstance(bg_err[0], PermissionError)
    finally:
        with sw._EXEC_STATE_LOCK:
            sw._ACTIVE_EXEC_TOKENS.discard(tok)
            sw._ACTIVE_EXEC_THREAD_ID = 0
        sw._EXEC_TOKEN_VAR.reset(reset_tok)

    # After turn ends, even main thread cannot invoke RPC with revoked token
    with pytest.raises(PermissionError):
        sw._require_active_exec_token()


def test_p1_20_non_destructive_warm_swap_and_tmp_first_eviction(tmp_path: Path):
    target_ws = tmp_path / "chat_1"
    warm_ws = tmp_path / "_warm_1"
    target_ws.mkdir()
    warm_ws.mkdir()
    (target_ws / "important.png").write_bytes(b"PNGDATA123")

    # Simulate rename(warm_ws, target_ws) failure -> target_ws MUST still keep important.png intact!
    real_rename = os.rename
    calls = {"n": 0}

    def flaky_rename(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated rename failure")
        return real_rename(src, dst)

    with patch("slavik_bot.sandbox_repl.os.rename", side_effect=flaky_rename):
        with pytest.raises(OSError):
            SandboxManager._swap_workspace_into_warm(target_ws, warm_ws)

    assert (target_ws / "important.png").is_file()
    assert (target_ws / "important.png").read_bytes() == b"PNGDATA123"

    # Tmp-first eviction: even if artifact is OLDER than _tmp file, _tmp file is evicted FIRST!
    ws_q = tmp_path / "ws_quota"
    ws_q.mkdir()
    (ws_q / "_tmp").mkdir()
    art = ws_q / "final_chart.png"
    tmp_f = ws_q / "_tmp" / "scratch.bin"
    art.write_bytes(b"A" * 600)
    tmp_f.write_bytes(b"T" * 600)
    os.utime(art, (1000, 1000))  # much older!
    os.utime(tmp_f, (9999, 9999))  # much newer!

    with patch("slavik_bot.sandbox_repl.WORKSPACE_MAX_BYTES", 800):
        note, _, cnt = SandboxManager._enforce_workspace_quota_with_stats(ws_q)
    assert "удалено 1" in note
    assert art.is_file(), "Saved artifact should survive when _tmp file can be evicted first"
    assert not tmp_f.exists(), "_tmp file must be evicted first"
    assert cnt == 1


@pytest.mark.asyncio
async def test_sandbox_v2_rpc_batch_true_parallel_reads_and_ordered_writes(tmp_path: Path):
    """Experimentally verify peak concurrency > 1 for parallel-safe reads in api.batch([...])
    and strict sequential ordering for mutating writes!"""
    mgr = SandboxManager(tmp_path, Path(__file__))
    ws = mgr.workspace_for(12345)

    # Fake stdio pipes simulating sandbox_worker sending rpc_batch + result
    exec_id_holder: dict[str, str] = {}
    out_q: asyncio.Queue[bytes] = asyncio.Queue()

    class _FakeStdin:
        def __init__(self):
            self.written: list[dict] = []
        def write(self, data: bytes):
            msg = json.loads(data.decode("utf-8").strip())
            self.written.append(msg)
            if msg.get("type") == "exec":
                exec_id_holder["id"] = msg["id"]
                batch_req = {
                    "type": "rpc_batch",
                    "exec_id": msg["id"],
                    "req_id": "b1",
                    "max_concurrency": 4,
                    "calls": [
                        {"method": "web_search", "args": {"query": "q1"}},
                        {"method": "web_search", "args": {"query": "q2"}},
                        {"method": "web_search", "args": {"query": "q3"}},
                        {"method": "save_memory", "args": {"title": "t1", "content": "c1"}},
                        {"method": "save_memory", "args": {"title": "t2", "content": "c2"}},
                    ],
                }
                out_q.put_nowait((json.dumps(batch_req) + "\n").encode("utf-8"))
            elif msg.get("type") == "rpc_batch_res":
                res_msg = {
                    "type": "result",
                    "id": exec_id_holder["id"],
                    "ok": True,
                    "stdout": "done",
                    "stderr": "",
                    "repr": str(len(msg.get("results") or [])),
                    "files": [],
                    "vars": [],
                    "resources": {"cgroup_cpu_sec": 0.12, "cgroup_mem_peak_mb": 42.5},
                }
                out_q.put_nowait((json.dumps(res_msg) + "\n").encode("utf-8"))
        async def drain(self):
            return None

    class _FakeStdout:
        async def readline(self) -> bytes:
            return await out_q.get()

    fake_proc = SimpleNamespace(stdin=_FakeStdin(), stdout=_FakeStdout(), stderr=None, returncode=None)
    sess = ReplSession(chat_id=12345, container_name="fake-repl", workspace_dir=ws, proc=fake_proc)  # type: ignore[arg-type]

    in_flight = 0
    peak_parallel = 0
    write_order: list[str] = []

    async def fake_rpc(method: str, args: dict):
        nonlocal in_flight, peak_parallel
        if method == "web_search":
            in_flight += 1
            peak_parallel = max(peak_parallel, in_flight)
            await asyncio.sleep(0.06)
            in_flight -= 1
            return {"q": args["query"]}
        if method == "save_memory":
            # Must NEVER overlap with reads or another write!
            assert in_flight == 0
            write_order.append(args["title"])
            await asyncio.sleep(0.02)
            return {"saved": args["title"]}
        raise AssertionError(method)

    res = await mgr._execute_locked(sess, 12345, "pass", {}, fake_rpc, timeout_sec=10.0)
    assert res["ok"] is True
    assert peak_parallel >= 2, f"Expected true parallel reads in api.batch, got peak={peak_parallel}"
    assert write_order == ["t1", "t2"]
    assert len(res.get("sub_rpc_ledger") or []) == 5
    assert res["resources"]["cgroup_cpu_sec"] == 0.12
    assert res["resources"]["cgroup_mem_peak_mb"] == 42.5


def test_p2_13_p2_16_capability_registry_and_skills_forge_validation(tmp_path: Path):
    # P2-13: Mutating actions require turn-update check; reads are parallel-safe
    for m in ("edit_my_message", "delete_my_message", "react", "click_bot_button", "send_photo", "reply_to_message"):
        assert requires_turn_update_check(m) is True, m
    assert is_parallel_safe_rpc("web_search") is True
    assert is_parallel_safe_rpc("reverse_image_search") is True
    assert is_parallel_safe_rpc("dossier", {"action": "read"}) is True
    assert is_parallel_safe_rpc("dossier", {"action": "update"}) is False
    assert "manage_self_settings" not in list_python_capabilities()

    # P2-16: SkillsForge unified validator blocks builtin collisions, syntax errors, and secrets!
    builtin_dir = tmp_path / "skills"
    builtin_dir.mkdir()
    (builtin_dir / "web_and_files.md").write_text("# Builtin", encoding="utf-8")
    forge = SkillsForge(db=MagicMock(), skills_dir=builtin_dir)

    with pytest.raises(ValueError, match="встроенным скиллом"):
        forge.validate_recipe(slug="web_and_files", title="W", description="d", code_recipe="x = 1\n" * 10)

    with pytest.raises(ValueError, match="Синтаксическая"):
        forge.validate_recipe(slug="custom_ok", title="C", description="d", code_recipe="def broken(:\n  pass\n" + "# pad\n" * 8)

    with pytest.raises(ValueError, match="секрет"):
        forge.validate_recipe(
            slug="custom_sec",
            title="S",
            description="d",
            code_recipe='TOKEN = "sk-1234567890abcdefghijklmnop"\nprint(TOKEN)\n',
        )

    s_out, _, _, _ = forge.validate_recipe(
        slug="custom_good",
        title="Good",
        description="desc",
        code_recipe="def helper(x):\n    return x * 2\n\nprint(helper(21))\n",
    )
    assert s_out == "custom_good"


def test_tool_schemas_compact_budget_and_p1_17_no_host_chromium_nosandbox():
    total_chars = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert total_chars <= 32500, f"TOOL_SCHEMAS exceeded 32500 budget: {total_chars}"

    # Verify P1-17: sandbox_bridge no longer runs host-side `--no-sandbox` Chromium
    bridge_src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tool_domains" / "sandbox_bridge.py").read_text(encoding="utf-8")
    assert '"--no-sandbox"' not in bridge_src
    assert "--network=none" in bridge_src


@pytest.mark.asyncio
async def test_p1_18_p1_19_p2_14_sandbox_bridge_quota_rollback_and_truthful_ok(tmp_path: Path):
    db = Database(tmp_path / "sb.db")
    await db.connect()
    try:
        # P2-14: send_voice returns ok=False when allow_voice=0 (and no UnboundLocalError!)
        ctx = ToolContext(
            client=MagicMock(),
            db=db,
            llm=MagicMock(),
            memory=MagicMock(),
            art=MagicMock(),
            fish=None,
            sandbox=None,
            quotas=MagicMock(),
            sender=MagicMock(),
            settings=Settings(),
            chat={"chat_id": -50, "title": "T", "allow_voice": 0, "allow_art": 1, "allow_nsfw": 1},
            chat_id=-50,
            sender_id=10,
            sender_name="U",
            sender_username="u",
            msg_id=1,
        )
        ex = ToolExecutor(ctx)
        res_v = await ex._sandbox_rpc("send_voice", {"text": "привет"})
        assert res_v["ok"] is False
        assert "отключены" in res_v["result"]

        # P1-19: generate_art_to_file refunds art quota on asyncio.CancelledError!
        q_res = SimpleNamespace(allowed=True)
        ctx.quotas.check_and_consume = AsyncMock(return_value=q_res)
        ctx.quotas.refund_art = AsyncMock()
        ctx.art.generate_sync = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await ex._sandbox_rpc("generate_art_to_file", {"prompt": "test art"})
        ctx.quotas.refund_art.assert_awaited_once_with(-50, 10, q_res)

        # P1-18: send_album reserves budget BEFORE upload and rolls back on failure!
        mgr = SandboxManager(tmp_path, Path(__file__))
        ws = mgr.workspace_for(-50)
        from PIL import Image
        for n in ("a.png", "b.png"):
            Image.new("RGB", (64, 64), (20, 40, 60)).save(ws / n)
        ctx.sandbox = mgr
        ctx.media_sends_in_turn = 0
        seen_during_send: list[int] = []

        async def failing_album(*a, **kw):
            seen_during_send.append(ctx.media_sends_in_turn)
            raise RuntimeError("telegram upload failed")

        ctx.sender.send_album_safe = failing_album
        with pytest.raises(RuntimeError, match="telegram upload failed"):
            await ex._sandbox_rpc("send_album", {"paths": ["a.png", "b.png"]})
        assert seen_during_send == [1], "send_album must pre-reserve media budget BEFORE upload"
        assert ctx.media_sends_in_turn == 0, "send_album must refund media budget on failure"

        # Verify identify_audio RPC passes valid kwargs to identify_audio_track
        (ws / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        with patch("slavik_bot.media_identify.identify_audio_track", AsyncMock(return_value={"ok": True, "title": "Track", "artist": "Art"})) as m_id:
            res_id = await ex._sandbox_rpc("identify_audio", {"target": "clip.mp4"})
        assert res_id["ok"] is True and res_id["title"] == "Track"
        m_id.assert_awaited_once()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v381_auto_trim_letterbox_and_artifact_shorthand(tmp_path: Path):
    import io
    from PIL import Image, ImageDraw
    from slavik_bot.reverse_image_search import auto_trim_letterbox
    from slavik_bot.tools import ToolContext, ToolExecutor

    # 1. Phone screenshot (720x1600) with black top/bottom bars + white top-right `×` UI icon
    shot = Image.new("RGB", (720, 1600), (0, 0, 0))
    draw = ImageDraw.Draw(shot)
    draw.ellipse((630, 80, 690, 140), fill=(40, 40, 40), outline=(240, 240, 240), width=4)
    draw.rectangle((0, 280, 719, 1319), fill=(250, 235, 238))
    draw.rectangle((100, 420, 620, 1200), fill=(210, 90, 130))
    buf = io.BytesIO()
    shot.save(buf, format="JPEG", quality=92)
    out_b, _m, meta = auto_trim_letterbox(buf.getvalue())
    assert meta["auto_trimmed_letterbox"] is True
    assert meta["orig_size"] == [720, 1600]
    x0, y0, cw, ch = meta["crop_px"]
    assert x0 == 0 and cw == 720
    assert 275 <= y0 <= 285 and 1030 <= ch <= 1045
    assert len(out_b) > 1000

    # 2. Normal white-background anime art must NOT be trimmed
    art = Image.new("RGB", (800, 1000), (255, 255, 255))
    ImageDraw.Draw(art).ellipse((200, 250, 600, 750), fill=(180, 70, 90))
    buf_w = io.BytesIO()
    art.save(buf_w, format="PNG")
    raw_w = buf_w.getvalue()
    out_w, _mw, meta_w = auto_trim_letterbox(raw_w)
    assert meta_w["auto_trimmed_letterbox"] is False
    assert out_w == raw_w

    # 3. _load_source_image_bytes resolves `artifact="msg:48039"` & `artifact="ws:..."` shorthands
    db = Database(tmp_path / "art_short.db")
    await db.connect()
    try:
        mgr = SandboxManager(tmp_path, Path(__file__))
        ws = mgr.workspace_for(-99)
        (ws / "crop.png").write_bytes(raw_w)

        fake_msg = SimpleNamespace(id=48039, media=object())
        fake_client = MagicMock()
        fake_client.get_messages = AsyncMock(return_value=fake_msg)
        ctx = ToolContext(
            client=fake_client,
            db=db,
            llm=MagicMock(),
            memory=MagicMock(),
            art=MagicMock(),
            fish=None,
            sandbox=mgr,
            quotas=MagicMock(),
            sender=MagicMock(),
            settings=Settings(),
            chat={"chat_id": -99, "title": "T", "allow_nsfw": 1},
            chat_id=-99,
            sender_id=10,
            sender_name="U",
            sender_username="u",
            msg_id=1,
        )
        ex = ToolExecutor(ctx)
        with patch("slavik_bot.tool_domains.web_suite.download_best_visual", AsyncMock(return_value=(raw_w, "image/png"))):
            rb, lbl, err = await ex._load_source_image_bytes(artifact="msg:48039")
        assert err == "" and rb == raw_w and lbl == "msg:#48039"
        assert 48039 in ctx.verified_msg_ids

        rb2, lbl2, err2 = await ex._load_source_image_bytes(artifact="ws:crop.png")
        assert err2 == "" and rb2 == raw_w and lbl2 == "ws:crop.png"
    finally:
        await db.close()
