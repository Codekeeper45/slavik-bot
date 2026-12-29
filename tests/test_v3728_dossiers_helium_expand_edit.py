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
        assert r_oc["ok"] and r_oc["entity_key"] == "oc:звёздочка"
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
    me = SimpleNamespace(id=6783932220)
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    bot_msg = SimpleNamespace(
        id=829848,
        sender_id=me.id,
        date=now_dt,
        raw_text="Подтверждённый:\n• Рия × Стрелок\nМаловероятный:\n• Postavshchik × Усатый Шпион",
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

