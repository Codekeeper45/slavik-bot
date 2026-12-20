"""The fixtures deliberately have no fandom, archive, real chats or network."""
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from PIL import Image

from slavik_bot import visual_fragments as vf, visual_identity as vi
from slavik_bot.connections import connections
from slavik_bot.db import Database
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.sandbox_worker import SlavikSandboxAPI
from slavik_bot.search_notebook import research_history, research_step
from slavik_bot.skills_forge import SkillsForge
from slavik_bot.tools import ToolContext, ToolExecutor


@pytest_asyncio.fixture
async def ex(tmp_path):
    db = Database(tmp_path / "e.db")
    await db.connect()
    try:
        await MemoryEngine(db).ensure_schema()
        for cid in (-51, -52, 81):
            await db.upsert_chat(cid, "Fixture")
        yield ToolExecutor(ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "e.db"), chat={}, chat_id=-51,
            msg_id=99, sender_id=81, sender_name="Вера", thread_id=7, trigger_text="Проверь",
            skills_forge=SkillsForge(db, tmp_path / "skills")))
    finally:
        await db.close()


async def test_sources_replies_and_scope(ex):
    c = ex.ctx
    for cid, topic, mid, uid, parent, text in [
        (-51, 7, 1, 81, None, "Катер"),
        (-51, 7, 2, 82, 1, "Ещё в пути"),
        (-51, 7, 3, 81, None, "Маяк"),
        (-51, 7, 4, 83, 2, "Катер и маяк"),
        (-51, 7, 5, 84, 2, "Катер игнор"),
        (-51, 7, 6, 81, None, "Катер удалён"),
        (-51, 8, 7, 81, 1, "Катер другая тема"),
        (-52, 7, 1, 81, None, "Катер другая группа"),
        (81, 0, 1, 81, None, "Катер лично"),
    ]:
        await c.db.save_message(cid, mid, uid, str(uid), "", parent, text, thread_id=topic)
    await c.db.conn.execute("INSERT INTO ignored_users(user_id) VALUES(84)")
    await c.db.conn.execute("""INSERT INTO memory_source_state(chat_id,msg_id,availability,updated_at)
                                VALUES(-51,6,'erased',1)""")
    await c.db.conn.commit()
    q = "КАТЕР|Маяк"
    a = await connections(c, q)
    assert a["scanned"] == 4 and a["hits"] == 3 and a["co_mentions"] == 1
    assert (1, 2) in a["reply_pairs"] and a["shared_authors"] == 2
    assert [r["id"] for r in a["sample"]] == [1, 2, 3, 4]
    assert (await connections(c, q, 3))["hits"] == 1
    result = await ex.execute_outcome("recall", dict(lane="connections", query=q))
    assert result.ok and "Ещё в пути" in result.display_out and "другая" not in result.display_out
    c.chat_id, c.thread_id, c.is_dm = 81, 0, True
    a = await connections(c, q)
    assert a["hits"] == 1 and a["sample"][0]["text"] == "Катер лично"


async def test_seek_window_no_loss(ex):
    c = ex.ctx
    await c.db.save_messages_batch([(-51, i, 81, "В", "", None, f"запись {i}", "", "", 0, i, 7)
                                     for i in range(1, 5003)])
    a = await connections(c, "запись")
    b = await connections(c, "запись", a["next_msg_id"])
    assert (a["hits"], b["hits"], b["next_msg_id"]) == (5000, 2, None)


def test_comparison():
    api = SlavikSandboxAPI()
    values = [("a", True, 1), ("a", True, 1), ("a", False, 2), ("b", None, 3),
              ("d", True, 4), ("g", False, 5), ("c", True, 6), (None, True, 7)]
    rows = [dict(who=p, flag="release", day=int(ref==6), value=v, ref=ref) for p,v,ref in values]
    out = api.compare_records(rows, entity="who", feature="flag", period="day", source="ref",
                              value="value", focus=list("abc"), universe=list("abcdg"))
    today, later = out["comparisons"]
    assert out["skipped"] == 1 and today["focus"]["conflicts"] == ["a"]
    assert today["outside"]["yes"] == ["d"] and today["outside"]["no"] == ["g"]
    assert today["focus"]["missing"] == ["c"] and today["focus"]["unknown"] == ["b"]
    assert later["focus"]["yes"] == ["c"]
    assert today["observations"][0] == dict(entity="a", count=2, sources=[1], value=True)
    assert "compare_records" in api.help_api("compare_records")
    assert api.compare_records([], entity="id", feature="f", features=["x"],
                               universe=[1])["comparisons"][0]["focus"]["missing"] == [1]


def picture():
    buf = io.BytesIO()
    img = Image.new("RGB", (96, 48), "red")
    img.paste("blue", (48, 0, 96, 48))
    img.save(buf, "PNG")
    return buf.getvalue()


async def test_fragment_provenance_and_cleanup(ex, monkeypatch):
    c = ex.ctx
    raw = picture()
    left, right = [0, 0, 500, 1000], [500, 0, 1000, 1000]
    assert not vf.fingerprints(raw, [[-1, 0, 1, 2], [True, 0, 800, 900]])
    assert not vf.fingerprints(b"bad", [left])
    for cid in (-51, -52):
        await c.db.save_message(cid, 1, 81, "Вера", "", None, "", media_type="фото")
        objects = [dict(kind="label", look="персонаж", name=n, evidence=n, box=b)
                   for n,b in (("Лис",left), ("Сова",right))]
        await vi.record(c.db, cid, 1, objects, caption="", image=raw)
    await c.db.save_message(-51, 2, 81, "Вера", "", None, "Это я", media_type="фото")
    await vi.record(c.db, -51, 2, [dict(kind="self", box=left, evidence="Это я", look="очки")],
                    caption="Это я", allow_self=True, image=raw)
    a = await vf.similar(c, 3, raw, right)
    assert a["compared"] == 2 and a["candidates"][0]["name"] == "Сова"
    assert a["candidates"][1]["distance"] > a["candidates"][0]["distance"] == 0
    await c.db.save_message(-51, 3, 81, "Вера", "", None, "", media_type="фото")
    c.client = SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(
        id=3, media=True, raw_text="", chat_id=-51)))
    monkeypatch.setattr("slavik_bot.tool_domains._shared.download_best_visual", AsyncMock(return_value=(raw,"image/png")))
    result = await ex.execute_outcome("media_vault", dict(action="similar", message_id=3, box=left))
    assert result.ok and result.display_out.index("Лис") < result.display_out.index("Сова")
    await vi.forget(c.db, -51, mid=1, slug=vi.character_key("Лис"), actor=81)
    assert (await vf.similar(c, 3, raw))["compared"] == 1
    await c.db.conn.execute("UPDATE messages SET text='edit' WHERE chat_id=-51 AND msg_id=1")
    await c.db.conn.commit()
    assert (await vf.similar(c, 3, raw))["compared"] == 0
    assert (await (await c.db.conn.execute("SELECT count(*) FROM visual_fragments")).fetchone())[0] == 2


async def test_method_awaits_owner_and_clipping(ex):
    c = ex.ctx
    result = await ex.execute_outcome("propose_skill", dict(
        slug="counterexample", title="Проверка множеств", method=True,
        code_recipe="Проверь остальные группы, найди исключение."))
    assert result.ok
    draft, = await c.db.list_skill_drafts("pending")
    assert "## Применение" in draft["markdown"] and "python" not in draft["markdown"]
    assert not list(c.skills_forge.skills_dir.glob("*.md"))
    await research_step(c, "chat_search", {"topic_ids":["7"], "deep":True}, "#21 "*200, "completed")
    step = (await research_history(c, "R-99"))["steps"][0]["data"]
    assert step["excerpt_clipped"] and step["source_count"] == 1 and step["request"]["deep"] == "True"
    guide = await ex.execute_outcome("read_skill", {"name":"deep_research_and_context"})
    assert guide.ok and "compare_records" in guide.display_out and "style_consult" in guide.display_out


async def test_inflections_keep_exact_counts_and_sources(ex):
    c = ex.ctx
    for mid, text in enumerate(["На полке белая кружка", "Рисую маяки", "Посёлок Маяковский"], 1):
        await c.db.save_message(-51, mid, 7, "Ира", "", None, text, thread_id=7)
    a = await connections(c, "БЕЛУЮ кружку|маяком")
    assert a["literal_by_term"] == {"белую кружку": 0, "маяком": 0}
    assert a["by_term"] == {"белую кружку": 1, "маяком": 1}
    assert a["sample"][1]["similar_forms"] == {"маяком": "маяки"}
    assert a["shared_authors"] == 1


async def test_vision_new_fragments_and_manual_reindex(ex, monkeypatch):
    c = ex.ctx
    raw = picture()
    import json
    for mid in (30, 31):
        await c.db.save_message(-51, mid, 81, "Вера", "", None, "", media_type="фото")
    obj = dict(kind="label", name="Кот", look="синий", evidence="Кот", box=[500,0,1000,1000])
    c.llm = SimpleNamespace(vision_describe=AsyncMock(return_value="Маскот\n"+vi.MARK+json.dumps([obj])))
    await vi.describe(c, SimpleNamespace(id=30, raw_text=""), {"chat_id":-51}, raw, prompt="Опиши")
    assert (await vf.similar(c, 31, raw, obj["box"]))["compared"] == 1
    c.client = SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(
        id=30, media=True, raw_text="", chat_id=-51)))
    monkeypatch.setattr("slavik_bot.tool_domains._shared.download_best_visual", AsyncMock(return_value=(raw,"image/png")))
    cmd = dict(action="learn_look", query="Кот", note="красный", message_id=30, box=[0,0,0,0])
    assert not (await vi.command(c, cmd))["ok"]
    assert (await vf.similar(c, 31, raw, obj["box"]))["candidates"][0]["distance"] == 0
    cmd["box"] = [0,0,500,1000]
    assert (await vi.command(c, cmd))["ok"]
    assert (await vf.similar(c, 31, raw, cmd["box"]))["candidates"][0]["distance"] == 0
    await c.db.conn.execute("DELETE FROM messages WHERE msg_id=30")
    await c.db.conn.commit()
    assert not (await vf.similar(c, 31, raw))["compared"]
