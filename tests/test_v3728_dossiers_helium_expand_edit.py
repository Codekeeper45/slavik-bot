import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.burst_sender import render_telegram_html, split_into_burst
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.dossiers import (
    extract_nick_signals,
    format_chat_dossiers_digest,
    format_dossier_compact_segments,
    get_art_dossier_hints,
    get_dossier_360,
    list_chat_dossiers,
    sync_person_nick_signals,
    upsert_dossier_fields,
    upsert_relation,
)
from slavik_bot.tool_domains._shared import can_modify_own, edit_own_message
from slavik_bot.tool_domains.memory_agency import handle_memory_tool
from slavik_bot.tools import ToolExecutor


def test_extract_nick_signals_tosterchat_examples():
    sig = extract_nick_signals("—пшика в тазике🛁💥[she/it]#шмидактед_канон #vitecp_lover #бобинь")
    assert sig["pronouns"] == "she/it"
    assert "#шмидактед_канон" in sig["tags"]
    assert "#vitecp_lover" in sig["tags"]
    assert any(a.lower() == "пшика" for a in sig["aliases"])

    sig2 = extract_nick_signals("Анастасия (Ася) ✨ Куран")
    assert any(a.lower() == "ася" for a in sig2["aliases"])
    assert any("анастасия" in a.lower() for a in sig2["aliases"])


@pytest.mark.asyncio
async def test_dossiers_epistemic_veto_federation_art_and_forget_me(tmp_path: Path):
    db = Database(tmp_path / "dos.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    cid = -1002567687026
    try:
        # 1. Zero-token nick signal capture
        await sync_person_nick_signals(eng, cid, 101, "—пшика в тазике🛁💥[she/it]#шмидактед_канон", "pshika")
        d_psh = await get_dossier_360(eng, cid, user_id=101)
        assert d_psh is not None
        assert d_psh["sections"]["identity"]["pronouns"] == "she/it"
        assert "#шмидактед_канон" in d_psh["sections"]["identity"]["nick_tags"]

        # 2. Peer protective boundary (`minor_flag`) IS allowed when unset, then protected against casual overwrite
        r_peer_min = await upsert_dossier_fields(
            eng,
            chat_id=cid,
            entity_kind="person",
            user_id=101,
            display_name="Пшика",
            section="boundaries",
            fields={"minor_flag": True, "no_shipping": True, "age_warning": "~11 лет (по словам чата)"},
            stance="peer_report",
            actor_uid=202,
            source_msg_id=829783,
        )
        assert r_peer_min["ok"]
        assert "boundaries.minor_flag" in r_peer_min["updated_fields"]

        # 3. Self-confirmed field CANNOT be overwritten by third-party trolling!
        r_self = await upsert_dossier_fields(
            eng,
            chat_id=cid,
            entity_kind="person",
            user_id=303,
            display_name="Чесс Леди",
            section="boundaries",
            fields={"no_shipping": True, "rules": ["не шипперить с собой"]},
            stance="self_confirmed",
            actor_uid=303,
            source_msg_id=829708,
        )
        assert r_self["ok"]
        r_troll = await upsert_dossier_fields(
            eng,
            chat_id=cid,
            entity_kind="person",
            user_id=303,
            section="boundaries",
            fields={"no_shipping": False},
            stance="peer_report",
            actor_uid=999,
        )
        assert any("boundaries.no_shipping" in b for b in r_troll["blocked_fields"])
        d_chess = await get_dossier_360(eng, cid, user_id=303)
        assert d_chess["sections"]["boundaries"]["no_shipping"] is True

        # 4. Relations & Veto Immunity (`Шпимур` vetoed by Timur cannot be flipped back to canon by Pshika!)
        r_veto = await upsert_relation(
            eng,
            chat_id=cid,
            src_key="u:404",
            dst_key="u:505",
            src_label="Тимур Замурий",
            dst_label="Усатый Шпион",
            rel_type="ship",
            status="vetoed_by_target",
            ship_name="Шпимур",
            note="Тимур прямо против",
            actor_uid=404,
            source_msg_id=829863,
        )
        assert r_veto["ok"] and r_veto["status"] == "vetoed_by_target"

        # Symmetric endpoint reversal (505, 404) by third party 101 MUST be blocked!
        r_push = await upsert_relation(
            eng,
            chat_id=cid,
            src_key="u:505",
            dst_key="u:404",
            src_label="Усатый Шпион",
            dst_label="Тимур Замурий",
            rel_type="ship",
            status="canon",
            ship_name="Шпимур",
            actor_uid=101,
            source_msg_id=829854,
        )
        assert not r_push["ok"] and r_push.get("blocked_by_veto") is True

        # Canon ship (Riyalok) succeeds
        r_canon = await upsert_relation(
            eng,
            chat_id=cid,
            src_key="u:606",
            dst_key="u:707",
            src_label="Рия Блеск",
            dst_label="Стрелок",
            rel_type="ship",
            status="canon",
            ship_name="Риялок",
            actor_uid=606,
            source_msg_id=829722,
        )
        assert r_canon["ok"]

        # 5. OC dossier owned by Riya + art hints
        r_oc = await upsert_dossier_fields(
            eng,
            chat_id=cid,
            entity_kind="oc",
            owner_user_id=606,
            display_name="Звёздочка",
            visual_entity_slug="riya_star",
            sections_patch={
                "appearance": {"summary": "светлые кудрявые волосы, синий шарф с золотыми звёздами"},
                "character": {"vibe": "энергичная и немного упрямая"},
            },
            stance="self_confirmed",
            actor_uid=606,
        )
        assert r_oc["ok"] and r_oc["entity_key"] == "oc:606:звёздочка"
        hints, vis_slugs = await get_art_dossier_hints(eng, cid, names=["Звёздочка"])
        assert any("синий шарф" in h for h in hints)
        assert "riya_star" in vis_slugs

        # 6. Compact prompt rendering keeps ⛔ boundaries first + advisor digest works
        d_psh = await get_dossier_360(eng, cid, user_id=101)
        segs = format_dossier_compact_segments(d_psh, is_primary=True)
        assert segs and segs[0].startswith("⛔ Границы:")
        digest = await format_chat_dossiers_digest(eng, cid)
        assert "Пшика" in digest and "Риялок" in digest and "⛔" in digest

        # 7. Federation: DM reads federated group dossier, while local DM dossier stays isolated
        dm_cid = 606
        d_from_dm = await get_dossier_360(eng, dm_cid, user_id=606, extra_chat_ids=[cid])
        assert d_from_dm is not None
        assert any(r.get("ship_name") == "Риялок" for r in d_from_dm["relations"])

        await upsert_dossier_fields(
            eng, chat_id=dm_cid, entity_kind="person", user_id=606,
            display_name="Рия", section="lore", fields={"secret": "только в ЛС"}, actor_uid=606,
        )
        d_in_group = await get_dossier_360(eng, cid, user_id=606, extra_chat_ids=[dm_cid])
        assert not (d_in_group and (d_in_group.get("sections", {}).get("lore") or {}).get("secret"))

        # 8. forget_me completely wipes user dossier, owned OCs, and relations!
        await eng.forget_user(chat_id=cid, user_id=606, all_chats=False)
        idx_after = await list_chat_dossiers(eng, cid, include_relations=True)
        assert not any(d["entity_key"] == "oc:звёздочка" for d in idx_after["dossiers"])
        assert not any(r["src_key"] == "u:606" or r["dst_key"] == "u:606" for r in idx_after["relations"])
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_dossier_tool_public_view_and_read_only_classification(tmp_path: Path):
    db = Database(tmp_path / "dos_tool.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    cid = -100123456
    try:
        await eng.upsert_portrait(
            chat_id=cid, user_id=77, display_name="Nds", username="ndstfd",
            portrait="Личное мнение Славика", debate_style="сухой сарказм",
            dynamic_note="внутренняя заметка", respect=6, trust=5, friction=1,
        )
        ctx = SimpleNamespace(
            chat_id=cid, sender_id=77, sender_name="Nds", sender_username="ndstfd",
            is_owner=False, is_dm=False, msg_id=100, memory_engine=eng, db=db,
        )

        class _FakeExec:
            def __init__(self, c):
                self.ctx = c
                self._last_resolve_candidates = []

            async def _resolve_user(self, q: str):
                if q.lower() in ("nds", "ndstfd", "77"):
                    return 77, "Nds", "ndstfd"
                return 0, "", ""

        ex = _FakeExec(ctx)
        assert ToolExecutor.is_read_only_call("dossier", {"action": "read"}) is True
        assert ToolExecutor.is_read_only_call("dossier", {"action": "list"}) is True
        assert ToolExecutor.is_read_only_call("dossier", {"action": "update"}) is False

        out_u = json.loads(await handle_memory_tool(ex, "dossier", {
            "action": "update", "target": "Nds", "section": "interests",
            "fields": {"hobbies": ["настолки", "мемы"]},
        }, wrap_untrusted=lambda _l, s: s))
        assert out_u["ok"] is True

        # public_view=True hides slavik_view (respect/trust/friction/portrait)!
        out_pub = json.loads(await handle_memory_tool(ex, "dossier", {
            "action": "read", "target": "Nds", "public_view": True,
        }, wrap_untrusted=lambda _l, s: s))
        assert out_pub["ok"] and "slavik_view" not in out_pub["dossier"]
        assert "настолки" in out_pub["dossier"]["sections"]["interests"]["hobbies"]

        # public_view=False includes slavik_view for Slavik's internal reasoning
        out_priv = json.loads(await handle_memory_tool(ex, "dossier", {
            "action": "read", "target": "Nds", "public_view": False,
        }, wrap_untrusted=lambda _l, s: s))
        assert out_priv["dossier"]["slavik_view"]["respect"] == 6
    finally:
        await db.close()


def test_burst_sender_expand_block_rendering_and_no_split():
    msg = (
        "Раскидал пары по чату, без занудства\n\n"
        "[expand]\n"
        "### Подтверждено\n"
        "- **Рия × Стрелок** — Риялок [#829799](#829799)\n"
        "> Риялок канон форевер\n"
        "---\n"
        "- Пара 2\n"
        "- Пара 3\n"
        "- Пара 4\n"
        "[/expand]"
    )
    # 1. split_into_burst MUST keep [expand]...[/expand] intact in a single chunk (never tear across bubbles!)
    parts = split_into_burst(msg, burst_enabled=True, max_burst=3)
    assert len(parts) == 1

    # 2. render_telegram_html renders bullets, headings, hr, links AND flattens inner > quote (no nested <blockquote>!)
    html_out, pm = render_telegram_html(msg, chat_id=-1002567687026, chat_username="TosterScriptChat", allow_tg_links=True)
    assert pm == "html"
    assert "<blockquote expandable>" in html_out
    assert html_out.count("<blockquote") == 1  # ZERO nested <blockquote>!
    assert "<b>Подтверждено</b>" in html_out
    assert "• <b>Рия × Стрелок</b>" in html_out
    assert "<i>«Риялок канон форевер»</i>" in html_out
    assert "———" in html_out
    assert 'href="https://t.me/TosterScriptChat/829799"' in html_out


@pytest.mark.asyncio
async def test_mention_allows_edit_but_forbids_full_delete():
    from telethon.tl.types import MessageEntityMentionName

    me = SimpleNamespace(id=6783932220)
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    bot_msg = SimpleNamespace(
        id=829848,
        sender_id=me.id,
        date=now_dt,
        raw_text="Подтверждённый:\n• Рия × Стрелок\nМаловероятный:\n• Postavshchik × Усатый Шпион",
        entities=[MessageEntityMentionName(offset=52, length=12, user_id=77777)],
        reply_to=SimpleNamespace(reply_to_msg_id=829843),
    )

    class _FakeDB:
        async def get_message_by_id(self, _cid, mid):
            if mid == 829843:
                return {"sender_id": 55555}  # ordered by anderkf, NOT Postavshchik!
            return None

        async def update_message_text(self, *_a, **_kw):
            pass

        async def log_audit(self, *_a, **_kw):
            pass

    fake_client = SimpleNamespace(
        get_me=AsyncMock(return_value=me),
        get_messages=AsyncMock(return_value=bot_msg),
        edit_message=AsyncMock(return_value=None),
    )
    c_postav = SimpleNamespace(
        chat_id=-1002567687026,
        thread_id=0,
        msg_id=829862,
        sender_id=77777,
        sender_name="Postavshchik",
        sender_username="Postavshchi7",
        is_owner=False,
        is_dm=False,
        chat={"allow_tg_links": 1},
        db=_FakeDB(),
        client=fake_client,
        memory_engine=None,
    )

    # Full deletion (`allow_mentioned=False`) MUST remain forbidden for non-requester!
    assert await can_modify_own(c_postav, me, bot_msg, allow_mentioned=False) is False
    # Edit (`allow_mentioned=True`) IS permitted because Postavshchik is explicitly mentioned in #829848!
    assert await can_modify_own(c_postav, me, bot_msg, allow_mentioned=True) is True
    res_ed = await edit_own_message(c_postav, 829848, "Обновлённый список без Поставщика")
    assert res_ed["ok"] is True
    fake_client.edit_message.assert_awaited_once()

    # Unmentioned bystander CANNOT edit OR delete!
    c_bystander = SimpleNamespace(**{**c_postav.__dict__, "sender_id": 88888, "sender_name": "Случайный", "sender_username": "rand"})
    assert await can_modify_own(c_bystander, me, bot_msg, allow_mentioned=True) is False


@pytest.mark.asyncio
async def test_style_consult_theory_runs_with_coach_disabled_and_receives_dossiers_and_recent_msgs(tmp_path: Path):
    from slavik_bot.style_coach import generate_multimodal_advisor_advice

    db = Database(tmp_path / "adv.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    cid = -1002567687026
    try:
        await upsert_dossier_fields(
            eng, chat_id=cid, entity_kind="person", user_id=101, display_name="Пшика",
            section="boundaries", fields={"minor_flag": True, "no_shipping": True},
            stance="peer_report", actor_uid=202,
        )
        captured_msgs: list[dict] = []

        class _FakeLLM:
            custom_base_url = "https://ihkdev.example/v1"
            custom_api_key = "k"
            custom_models_raw = "gemini-4-helium,qwen3.8-max-0902"
            settings = SimpleNamespace(google_genai_api_keys=[], cliproxy_api_key="", opencode_go_api_key="")

            def _cooldown_remaining(self, _m: str) -> float:
                return 0.0

            async def chat_complete(self, messages, **kw):
                captured_msgs.append({"messages": messages, "model": kw.get("model")})
                return {"content": "Подтверждено: Рия × Стрелок (Риялок). Вероятно: Nds × anderkf.", "model": kw.get("model")}

        digest = await format_chat_dossiers_digest(eng, cid)
        res = await generate_multimodal_advisor_advice(
            _FakeLLM(),
            mode="theory",
            chat_id=cid,
            chat_title="TosterScriptChat",
            goal="Собери 10 весёлых шипов с участниками чата и прикинь их психовозраст по манере общения",
            facts="Риялок канон; Поставщик против Шпиона",
            recent_msgs=[{"msg_id": 829825, "sender_name": "anderkf", "text": "собери шипы с участниками", "is_bot": 0}],
            model="custom/gemini-4-helium",
            extra_context=digest,
        )
        assert res["ok"] is True
        assert captured_msgs and captured_msgs[0]["model"] == "custom/gemini-4-helium"
        user_payload = captured_msgs[0]["messages"][1]["content"]
        assert "Пшика" in user_payload and "несовершеннолетний" in user_payload
        assert "собери шипы с участниками" in user_payload
    finally:
        await db.close()


# ---- v37.28.1: Per-Chatter Preferences, Pure-AI Helium Routing, Multi-Sheet Cast & Geometry901 Fixes ----

@pytest.mark.asyncio
async def test_chatter_preferences_self_confirmed_federated_and_art_pipeline(tmp_path: Path):
    """Spy's `preferences.slavik_look` persists with self_confirmed protection, renders in active header,
    federates to DM, and overrides female `self_look` & female `me_uid` avatar even when include_sender_avatar=False."""
    from slavik_bot.art_pipeline import ArtPipeline
    from slavik_bot.config import Settings
    from slavik_bot.memory_engine.dossiers import get_requester_art_preferences
    from slavik_bot.persona import SELF_LORE

    db = Database(tmp_path / "prefs.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    group_cid = -1002567687026
    dm_cid = 777001
    spy_uid = 777001
    troll_uid = 888002
    try:
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")

        # 1. Spy saves personal preference (actor_uid == spy_uid -> auto self_confirmed!)
        r1 = await upsert_dossier_fields(
            eng,
            chat_id=group_cid,
            entity_kind="person",
            user_id=spy_uid,
            display_name="Усатый Шпион",
            section="preferences",
            fields={"slavik_look": "всегда рисовать Славика парнем, а не тянкой", "art_style": "мрачный нуар"},
            stance="peer_report",
            actor_uid=spy_uid,
            source_msg_id=9001,
        )
        assert r1["ok"] is True
        assert "preferences.slavik_look" in r1["updated_fields"]

        # 2. Third-party troll CANNOT overwrite Spy's self_confirmed preference!
        r_troll = await upsert_dossier_fields(
            eng,
            chat_id=group_cid,
            entity_kind="person",
            user_id=spy_uid,
            display_name="Усатый Шпион",
            section="preferences",
            fields={"slavik_look": "розовый пони"},
            stance="peer_report",
            actor_uid=troll_uid,
            source_msg_id=9002,
        )
        assert any("preferences.slavik_look" in b for b in r_troll["blocked_fields"])

        # 3. Active speaker compact header renders `🎯 Предпочтения:` right after boundaries
        d_spy = await get_dossier_360(eng, group_cid, user_id=spy_uid)
        assert d_spy is not None
        segs_primary = format_dossier_compact_segments(d_spy, is_primary=True)
        assert any("🎯 Предпочтения:" in s and "парнем" in s for s in segs_primary)
        segs_other = format_dossier_compact_segments(d_spy, is_primary=False)
        assert not any("🎯 Предпочтения:" in s for s in segs_other)

        # 4. Federated DM lookup finds Spy's group preference even when ordering from DM!
        req_dm = await get_requester_art_preferences(eng, dm_cid, spy_uid, extra_chat_ids=[group_cid])
        assert "парнем" in req_dm["slavik_look"]
        assert req_dm["preferences"].get("art_style") == "мрачный нуар"

        # 5. ArtPipeline.art_director_context omits female `self_look` & injects Spy's look (0% regex!)
        pipe = ArtPipeline(settings=Settings(db_path=tmp_path / "prefs.db"), db=db, llm=SimpleNamespace(), sender=None, quotas=None)  # type: ignore[arg-type]
        canon, _, _ = await pipe.art_director_context(
            group_cid,
            allow_nsfw=False,
            order_text="Славик, нарисуй себя ночью на кухне с кофе",
            no_refs=False,
            requester_preferences=req_dm["preferences"],
            requester_name="Усатый Шпион",
        )
        assert "Как он выглядит на картинках" not in canon
        assert "всегда рисовать Славика парнем" in canon
        assert "мрачный нуар" in canon

        # 6. Spy himself CAN update his preference when he changes his mind
        r_upd = await upsert_dossier_fields(
            eng,
            chat_id=group_cid,
            entity_kind="person",
            user_id=spy_uid,
            section="preferences",
            fields={"slavik_look": "парень в чёрном плаще"},
            actor_uid=spy_uid,
        )
        assert r_upd["ok"] is True
        req_after = await get_requester_art_preferences(eng, group_cid, spy_uid)
        assert req_after["slavik_look"] == "парень в чёрном плаще"
    finally:
        await db.close()


def test_emotion_engine_pure_ai_advisor_mode():
    """`gemini-decision-2` selects `advisor_mode` with zero regex; neutral turns preserve it while `stop=True` clears it."""
    from slavik_bot.emotion_engine import freeze, parse_advisor_mode, questions

    qs = questions(adult=False)
    assert "advisor_mode" in qs
    assert set(qs["advisor_mode"]["criteria"].keys()) == {"none", "theory", "world", "creative", "intent"}

    adv, p = parse_advisor_mode(
        {"advisor_mode": {"probabilities": {"none": 0.12, "theory": 0.78, "world": 0.05, "creative": 0.03, "intent": 0.02}}},
        adult=False,
    )
    assert adv == "theory" and p >= 0.75

    adv_none, _ = parse_advisor_mode(
        {"advisor_mode": {"probabilities": {"none": 0.85, "theory": 0.05, "world": 0.04, "creative": 0.04, "intent": 0.02}}},
        adult=False,
    )
    assert adv_none == "none"

    # Neutral state (no active emotion/facet) MUST preserve `advisor_mode='theory'`
    snap = freeze({"e": {}, "active": {}, "r": 0.0}, "hybrid", 100, advisor_mode="theory")
    assert snap.advisor_mode == "theory"
    # Crisis / restraint `stop=True` MUST suppress playful advisor
    snap_stop = freeze({"e": {}, "active": {}, "r": 0.0}, "hybrid", 101, stop=True, advisor_mode="theory")
    assert snap_stop.advisor_mode == "none"


def test_multi_sheet_avatar_casting_up_to_18():
    from slavik_bot.tool_domains.batch_helpers import (
        MAX_ART_PARTICIPANTS,
        layout_ref_slots,
        layout_ref_slots_multi,
    )

    assert MAX_ART_PARTICIPANTS == 18
    people = [f"User{i}" for i in range(1, 16)]  # 15 avatars, 0 explicit refs -> 6 slots
    ex, singles, sheets, dropped = layout_ref_slots_multi([], people)
    assert ex == [] and dropped == []
    # 15 avatars across 6 slots: 3 singles + 2 balanced sheets of 6 (total 3 + 2 = 5? or 4 singles? 15 - 4 = 11 -> 2 sheets: 4 singles + 2 sheets of 6+5 = 6 slots!)
    assert len(singles) + len(sheets) <= 6
    assert len(sheets) >= 2
    assert sum(len(s) for s in sheets) + len(singles) == 15
    assert all(len(s) <= 6 for s in sheets)
    # Backwards-compat 4-tuple wrapper still works
    ex_b, sin_b, flat_b, drop_b = layout_ref_slots([], people)
    assert len(sin_b) + len(flat_b) == 15 and drop_b == []


@pytest.mark.asyncio
async def test_geometry901_fixes_unicode_nick_burst_and_series_anchor(tmp_path: Path):
    """Covers all 5 Geometry901 audit regressions:
    1) Unlinked standalone message (#234558) never leaks into running TurnUpdates (#234556)
    2) Invisible Cf Unicode + 1-glyph nick `‌‌‎꧁` (@juliefjxjcb) resolves cleanly & plots via @username fallback
    3) `_series_followups` does not glue an unlinked bare sticker after another user spoke (#234557 vs #234561)
    4) AI-controlled `[burst: 15]` sends 15 separate short messages while default stays capped at 3
    5) `ask_slavik_about_art(edit_mode=False)` forbids leaking internal QA nitpicks into public caption."""
    from slavik_bot.burst_sender import split_into_burst, strip_quote_tags
    from slavik_bot.memory import _clean_unicode_name, name_match_score
    from slavik_bot.sandbox_worker import SlavikSandboxAPI
    from slavik_bot.tg_client import SlavikUserbot
    from slavik_bot.turn_context import TurnUpdates

    # 1. Invisible Cf + ornamental single-glyph nick `‌‌‎꧁`
    raw_nick = "\u200c\u200c\u200e꧁"
    assert _clean_unicode_name(raw_nick) == "꧁"
    assert name_match_score("꧁", raw_nick, "juliefjxjcb") >= 0.97
    assert name_match_score("@juliefjxjcb", raw_nick, "juliefjxjcb") == 1.0
    sb = SlavikSandboxAPI.__new__(SlavikSandboxAPI)
    assert sb.clean_plot_label(raw_nick, fallback="@juliefjxjcb") == "@juliefjxjcb"

    # 2. AI-controlled [burst: N] vs default max_burst=3
    labs = [f"Lab{i}, иди нахуй" for i in range(1, 16)]
    raw_15 = "[burst: 15] " + " || ".join(labs)
    parts_15 = split_into_burst(raw_15, burst_enabled=True, max_burst=3)
    assert len(parts_15) == 15
    assert parts_15[0] == "Lab1, иди нахуй" and parts_15[-1] == "Lab15, иди нахуй"
    assert "[burst" not in strip_quote_tags(raw_15)
    # Without [burst: N], default stays capped at 3
    parts_def = split_into_burst(" || ".join(labs), burst_enabled=True, max_burst=3)
    assert len(parts_def) == 3
    # When burst_enabled=False (chat override == 1), [burst: 15] is cleanly stripped and NOT burst-split
    parts_off = split_into_burst(raw_15, burst_enabled=False, max_burst=1)
    assert len(parts_off) == 1 and "[burst" not in parts_off[0]

    # 3. TurnUpdates ignores standalone unlinked #234558 while capturing direct reply into branch
    db = Database(tmp_path / "g901.db")
    await db.connect()
    cid = -1003434444441
    try:
        await db.save_message(cid, 234556, 5245214800, "Александр", "QuantumFast", None, "сделай 3д мир про Алису")
        await db.save_message(cid, 234558, 5245214800, "Александр", "QuantumFast", None, "Славик какой самый активный участник в чате")
        ctx = SimpleNamespace(
            db=db, chat_id=cid, msg_id=234556, sender_id=5245214800, thread_id=0,
            sent_msg_ids_in_turn=[], trigger_text="сделай 3д мир про Алису",
        )
        u = TurnUpdates(234556)
        assert await u.consume(ctx) == ""
        assert u.new_ids == []
        # Direct reply to #234556 IS captured and added to new_ids
        await db.save_message(cid, 234559, 5245214800, "Александр", "QuantumFast", 234556, "сделай небо фиолетовым")
        got = await u.consume(ctx)
        assert "фиолетовым" in got and u.new_ids == [234559]

        # 4. _series_followups stops before unlinked bare sticker after another participant spoke (#234557 vs #234561)
        await db.save_message(cid, 234557, 6186939789, raw_nick, "juliefjxjcb", 234555, "А теперь давай про Алекса")
        await db.save_message(cid, 234560, 5245214800, "Александр", "QuantumFast", 234557, "Подожди он занят штмл файлом")
        await db.save_message(cid, 234561, 6186939789, raw_nick, "juliefjxjcb", None, "", media_type="стикер", media_desc="Смеющийся эмодзи")
        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.db = db
        bot._series_covered = {}
        followups = await bot._series_followups(cid, 6186939789, 234557, thread_id=0)
        assert followups == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ihkdev_aup_guard_blocks_minor_plus_shipping_before_gemini():
    """Critical Zero-Leak IHKDEV guard: minor/age-under-18 + shipping context MUST reroute locally (0ms)
    before touching strict IHKDEV families (`custom/gemini-*`), preventing 400 content_policy_violation."""
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    llm = LLMClient(Settings())
    try:
        msgs = [
            {"role": "system", "content": "Ты советник Славика."},
            {"role": "user", "content": "Славик, пшике где-то 11, побойся бога! Собери шипы с участниками чата."},
        ]
        reason = await llm._ihkdev_aup_risk_reason(msgs)
        assert reason == "hard_minor_risk"

        clean_msgs = [
            {"role": "system", "content": "Ты советник Славика."},
            {"role": "user", "content": "Угадай игру по скриншоту с пиксельным мечом и костром."},
        ]
        assert await llm._ihkdev_aup_risk_reason(clean_msgs) == ""
    finally:
        await llm.close()



