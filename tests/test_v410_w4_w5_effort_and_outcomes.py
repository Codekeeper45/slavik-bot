"""Offline turn policy, receipt-bound feedback, Telegram download and DM addressing."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from slavik_bot import dm_bridge, persona
from slavik_bot.flight import save_receipts
from slavik_bot.llm_base import choose_step_effort, consume_step_effort
from slavik_bot.memory_engine.outcome_window import Delivery, OutcomeWindow, claimed
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import media_download_timeout
from slavik_bot.work_projection import load_work_state
from slavik_bot.work_store import WorkStore
from test_v410_w12_work_state_and_batch_manifest import db, executor, tool
from test_v390_wave3_operational_skills_mastery import eng, manager, decision, flush, live, CID, UID


async def test_author_reply_and_one_call_only(db):
    ex = executor(db)
    c = ex.ctx
    p = await tool(ex,"create", goal="Две версии", state="awaiting_confirmation",
                   resume_effort="high", next_reasoning_effort="low")
    assert consume_step_effort(c,"auto",1) == "low"
    assert consume_step_effort(c,"auto",2) == "medium"
    assert await WorkStore(db,c.work_state.scope).bind_proposal(p["plan_id"],1,12)
    for actor,topic,reply,want in [(77,1,12,"high"),(77,1,None,"medium"),(78,1,12,"medium"),(77,2,12,"medium")]:
        ctx = executor(db,actor=actor,topic=topic,reply=reply).ctx
        ctx.work_state = await load_work_state(db,ctx)
        assert consume_step_effort(ctx,"auto",0,allow_resume=True) == want
        assert consume_step_effort(ctx,"auto",1,allow_resume=True) == "medium"
    # In a 1-on-1 DM, immediate sequential follow-up right after proposal_msg_id also inherits resume_effort
    dm_ex = executor(db, chat=77, actor=77, topic=0, reply=None)
    dm_ex.ctx.is_dm = True
    dm_p = await tool(dm_ex, "create", goal="DM план", state="awaiting_confirmation", resume_effort="high")
    assert await WorkStore(db, dm_ex.ctx.work_state.scope).bind_proposal(dm_p["plan_id"], 1, 200)
    dm_next = executor(db, chat=77, actor=77, topic=0, reply=None).ctx
    dm_next.is_dm = True
    dm_next.msg_id = 202
    dm_next.work_state = await load_work_state(db, dm_next)
    assert consume_step_effort(dm_next, "auto", 0, allow_resume=True) == "high"
    # Farther messages in DM (>4 msgs later) do NOT auto-elevate
    dm_far = executor(db, chat=77, actor=77, topic=0, reply=None).ctx
    dm_far.is_dm = True
    dm_far.msg_id = 220
    dm_far.work_state = await load_work_state(db, dm_far)
    assert consume_step_effort(dm_far, "auto", 0, allow_resume=True) == "medium"
    for manual in ("none","minimal","medium","high"):
        assert choose_step_effort(manual,next_reasoning_effort="low",resume_effort="high") == manual


def test_403_group_denied_cooldown():
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient
    llm = LLMClient(Settings())
    llm._mark_model_cooldown("custom/gemini-4-neon", 403, '{"error":{"code":"group_denied","message":"The requested model is not available for this group"}}')
    assert llm._cooldown_remaining("custom/gemini-4-neon") >= 1700.0


def test_agent_prompt_and_dynamic_dm_schema():
    assert "work_plan" in persona.AUTONOMOUS_SKILLS_RULES
    assert len(persona.DEFAULT_PERSONAS) == 16
    for p in persona.DEFAULT_PERSONAS:
        for mode in (0,1):
            assert len(persona.build_static_system_prompt(p,dict(allow_nsfw=mode,allow_stickers=1),[])) <= 18500
    for schema in dm_bridge.augment_tools_for_dm(TOOL_SCHEMAS):
        if schema["function"]["name"] in ("generate_art","generate_sticker_set"):
            props = schema["function"]["parameters"]["properties"]
            assert "participant_chat_id" in props and "dm:" in props["ref_msg_sources"]["description"]
    assert len(TOOL_SCHEMAS) == 56 and len(json.dumps(TOOL_SCHEMAS,ensure_ascii=False)) <= 30464


async def test_urycha_timeout(db, monkeypatch):
    ex = executor(db)
    cached = AsyncMock(return_value=b"video")
    monkeypatch.setattr("slavik_bot.media_cache.download_media_cached",cached)
    assert media_download_timeout(10000) == 35
    for size in (24_000_000,55_000_000):
        msg = SimpleNamespace(id=676,media=True,file=SimpleNamespace(size=size))
        await ex._download_msg_media(msg,max_bytes=55_000_000)
        assert cached.await_args.kwargs["timeout"] == media_download_timeout(size) > 35
    assert cached.await_args.kwargs["timeout"] == 115


@pytest.mark.parametrize("name",["generate_art","generate_sticker_set"])
async def test_strelok_current_dm_and_group(db,name):
    group = -1002882360485
    ex = executor(db,chat=77)
    c = ex.ctx
    c.is_dm = True
    c.shared_groups = [dict(chat_id=group,title="Общая")]
    c.quotas = SimpleNamespace(check_and_consume=AsyncMock(return_value=SimpleNamespace(allowed=True)))
    spawn = Mock(return_value=SimpleNamespace(job_id="test"))
    c.art = SimpleNamespace(spawn_background_art=spawn,spawn_sticker_pack_sheet=spawn)
    await db.save_art_generation(chat_id=77,msg_id=9309,raw_request="Открытка")
    args = dict(prompt="Правка",edit_mode=True,ref_msg_ids=[9309],source_chat_id=group,participant_names=["Автор"])
    out = await ex.execute_outcome(name,args)
    assert out.ok and "dm#9309" in out.raw_out, out.raw_out
    assert spawn.call_args.kwargs["ref_msg_chat_map"] == {9309:77}
    explicit = dict(prompt="Две",participant_chat_id=group,ref_msg_sources=["dm:9309",f"{group}:15"])
    out = await ex.execute_outcome(name,explicit)
    assert out.ok and f"chat:{group}#15" in out.raw_out, out.raw_out
    assert spawn.call_args.kwargs["participant_chat_id"] == group
    assert spawn.call_args.kwargs["ref_msg_chat_map"] == {9309:77,15:group}
    denied = await ex.execute_outcome(name,dict(explicit,participant_chat_id=-111))
    assert not denied.ok and spawn.call_count == 2
    # a photo of this private chat never turns into the group's file with the same number
    await db.save_message(77,9310,77,"Аня","",None,"","фото","торт")
    await db.save_message(group,9311,5,"Боря","",None,"","фото","чужой торт")
    bare = dict(prompt="Правка",edit_mode=True,source_chat_id=group)
    assert (await ex.execute_outcome(name,dict(bare,ref_msg_ids=[9310]))).ok
    assert spawn.call_args.kwargs["ref_msg_chat_map"] == {9310:77}
    assert (await ex.execute_outcome(name,dict(bare,ref_msg_ids=[9311]))).ok
    assert spawn.call_args.kwargs["ref_msg_chat_map"] == {9311:group}
    await db.save_message(group,9310,5,"Боря","",None,"","фото","чужой торт")
    both = await ex.execute_outcome(name,dict(bare,prompt="Ещё правка",ref_msg_ids=[9310]))
    assert not both.ok and "dm:9310" in both.raw_out and f"{group}:9310" in both.raw_out and spawn.call_count == 4


async def test_verified_direct_420_and_ambient(eng):
    await live(eng,1)
    await save_receipts(eng.conn,CID,"turn",[10],[],operation_id="op-art",delivery_kind="generate_art",
        delivery_group_id="D-9",delivery_revision=3,requester_id=UID,thread_id=7,source_msg_id=1,verified=True)
    await eng.conn.commit()
    now = time.time()+420
    mem = manager(eng,lambda *a,**kw: decision(12))
    win = OutcomeWindow(eng,mem,delay=0,clock=lambda:now)
    await win.restore()
    d = win.by_delivery[CID,10]
    assert (d.delivery_group_id,d.delivery_revision,d.verified) == ("D-9",3,True)
    await live(eng,11)
    await live(eng,12)
    assert not await win.observe(CID,11,UID,7,"другая тема",1)
    assert not await win.observe(CID,12,UID,8,"поправка",1,reply_to=10)
    assert await win.observe(CID,12,UID,7,"Всегда текст в баблах",1,reply_to=10)
    assert list(win.pending(CID,7,UID)) and not list(win.pending(CID,8,UID))
    assert not await claimed(eng,CID,[11,12])
    await flush(win)
    assert await claimed(eng,CID,[11,12]) == {12}
    payload = json.loads(mem.llm.chat_complete.await_args.args[0][-1]["content"])
    assert payload["operations"][0]["delivered"][0]["msg_id"] == 10
    assert (await eng.conn.execute_fetchall("SELECT state FROM outcome_candidates"))[0][0] == "matched"
    now += 181
    win.expire()
    assert not win.by_delivery


@pytest.mark.parametrize("failure",[False,True])
async def test_unrelated_or_failed_does_not_claim(eng,failure):
    now = time.time()
    def model(*a,**kw):
        if failure:
            raise RuntimeError("offline")
        return {"content":'{"skills":[]}'}
    win = OutcomeWindow(eng,manager(eng,model),delay=0,clock=lambda:now)
    win.open(Delivery("old",CID,UID,7,10,1,"file",now,"t"))
    win.open(Delivery("new",CID,UID,7,10,2,"file",now,"t"))
    assert (CID,1) not in win.by_source and win.by_delivery[CID,10].verified is None
    await live(eng,13)
    assert await win.observe(CID,13,UID,7,"привет",1)
    assert not await eng.skill_resolver.resolve(CID,UID,topic_id=8)
    await flush(win)
    assert not await claimed(eng,CID,[13])
    assert (await eng.conn.execute_fetchall("SELECT state FROM outcome_candidates"))[0][0] == (
        "failed" if failure else "unrelated")
    now += 181
    assert not await win.observe(CID,14,UID,7,"привет",1,reply_to=10)
