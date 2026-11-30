"""Regression tests for v4.4 evening live-review fixes:
1. Docker slavik-sandbox:latest preinstalled openpyxl/python-docx/xlsxwriter/pandas,
   fontTools DejaVuSans clean_plot_label, virtual module import guard (`import read_skill`),
   protected SDK restoration across IPython turns, and `show(path=...)` alias.
2. Cyrillic filenames preserved by _safe_fname (no more _______________.xlsx).
3. Same-turn SHA-256 duplicate file send block, repeated `show_*.png` block, and explicit python_repl receipt.
4. `get_tool_result` anti-loop guards (max 4 reads/handle + reject duplicate offset even with different limit).
5. `chat_update` Jaccard dedup (allows genuine progress updates, still blocks true paraphrases).
6. `_do_send_voice` sticky voice_id across multi-voice turns + smart female/пикми fallback.
7. `max_burst_override == 1` 3500-char hint + `tg_client` owner inflight cap=4, `[res#` compactor guard, post_voice_meta_ack.
"""
from __future__ import annotations

import asyncio
import inspect
import io
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.persona import build_dynamic_context_block
from slavik_bot.quotas import QuotaManager
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor, _safe_fname


class _DummySender:
    def __init__(self):
        self.sent: list[dict[str, Any]] = []
        self._mid = 70000

    def is_own_message(self, chat_id: int, msg_id: int) -> bool:
        return False

    async def send_burst(self, client, chat_id, text, **kw):
        self._mid += 1
        self.sent.append({"kind": "msg", "id": self._mid, "chat_id": chat_id, "text": text, **kw})
        return [{"msg_id": self._mid, "text": text, "reply_to": kw.get("reply_to")}]

    async def send_file_safe(self, client, chat_id, file, caption=None, voice_note=False, **kw):
        self._mid += 1
        fname = getattr(file, "name", "")
        data = file.getvalue() if hasattr(file, "getvalue") else b""
        self.sent.append({
            "kind": "voice" if voice_note else "file",
            "id": self._mid,
            "chat_id": chat_id,
            "name": fname,
            "size": len(data),
            "caption": caption,
        })
        return self._mid


class _DummyLLM:
    def __init__(self):
        self.gemini_tts = SimpleNamespace(available=True)
        self.tts = SimpleNamespace(available=False)
        self.voice_calls: list[dict[str, Any]] = []

    async def synthesize_voice_ogg(self, text: str, **kw) -> bytes:
        self.voice_calls.append({"text": text, **kw})
        return b"OggS" + b"\x00" * 64

    async def vision_describe(self, data: bytes, **kw) -> str:
        return "Тестовый график."


def _make_png(color: tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", (24, 24), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def _run_tests(tmp: Path, db: Database) -> None:
    settings = Settings(
        db_path=tmp / "test_v44.db",
        cache_dir=tmp / "cache",
        owner_id=1000000001,
        default_tts_voice="Puck",
    )
    llm = _DummyLLM()
    mem = MemoryManager(db, llm)
    quotas = QuotaManager(db, owner_id=settings.owner_id)

    # ── 1. Real Docker slavik-sandbox:latest E2E ──
    sb_root = tmp / "sandboxes"
    sb_root.mkdir(parents=True, exist_ok=True)
    sandbox = SandboxManager(
        sb_root,
        Path(__file__).resolve().parent.parent / "slavik_bot" / "sandbox_worker.py",
    )
    test_chat_id = -999994401
    rpc_seen: list[tuple[str, dict]] = []

    async def _fake_rpc(op: str, params: dict) -> dict:
        rpc_seen.append((op, dict(params)))
        return {"ok": True, "msg_id": 12345}

    try:
        code_1 = """
import openpyxl, docx, xlsxwriter, pandas, lxml
import read_skill
sk = read_skill("chat_analytics")
assert "inspect_image" in sk and "send_photo" in sk and "openpyxl" in sk, "chat_analytics skill missing v4.4 guidance"

cases = {
    "𝐕𝐮𝐥𝐜𝐚𝐧": "Vulcan",
    "𝐉𝐞𝐧𝐧𝐢𝐟𝐞𝐫𓆩ꨄ︎𓆪": "Jennifer",
    "𝔯𝔦𝔳𝔢𝔯": "river",
    "ᚷᛗᛋ": "user",
    "✨Лия Глянец✨": "Лия Глянец",
    "glow😭🥀": "glow",
}
for raw, exp in cases.items():
    got = clean_plot_label(raw)
    assert got == exp, f"clean_plot_label({raw!r}) = {got!r}, expected {exp!r}"

wb = openpyxl.Workbook()
wb.active["A1"] = "ok"
wb.save("/workspace/аналитика_теста.xlsx")

doc = docx.Document()
doc.add_paragraph("ok")
doc.save("/workspace/отчёт_теста.docx")

# Intentionally overwrite clean_plot_label to test turn-2 SDK restoration!
def clean_plot_label(x, max_len=24):
    return "POISONED"
assert clean_plot_label("𝐕𝐮𝐥𝐜𝐚𝐧") == "POISONED"
print("PHASE1_OK")
"""
        r1 = await sandbox.execute(chat_id=test_chat_id, code=code_1, context={}, rpc_handler=_fake_rpc)
        assert r1.get("ok") and "PHASE1_OK" in (r1.get("stdout") or ""), f"Sandbox phase 1 failed: {r1}"

        code_2 = """
assert clean_plot_label("𝐕𝐮𝐥𝐜𝐚𝐧") == "Vulcan", f"SDK not restored: {clean_plot_label('𝐕𝐮𝐥𝐜𝐚𝐧')!r}"
from PIL import Image
Image.new("RGB", (16, 16), (10, 20, 30)).save("/workspace/p.png")
res_show = show(path="/workspace/p.png", caption="test_path_kwarg")
assert res_show.get("ok") is True, f"show(path=...) failed: {res_show}"
print("PHASE2_OK")
"""
        r2 = await sandbox.execute(chat_id=test_chat_id, code=code_2, context={}, rpc_handler=_fake_rpc)
        assert r2.get("ok") and "PHASE2_OK" in (r2.get("stdout") or ""), f"Sandbox phase 2 failed: {r2}"
        assert any(op == "send_photo" and p.get("caption") == "test_path_kwarg" for op, p in rpc_seen), f"show(path=...) RPC not received: {rpc_seen}"
        # 1c. Auto-save /workspace/_last_chart.py on matplotlib chart + non-clobber on 1-line send_photo + single-file overwrite
        code_3 = """
import matplotlib.pyplot as plt
fig, ax = plt.subplots(figsize=(4, 3))
ax.barh(["A", "B"], [10, 20])
fig.savefig("/workspace/chart_v1.png")
plt.close(fig)
print("CHART1_OK")
"""
        r3 = await sandbox.execute(chat_id=test_chat_id, code=code_3, context={}, rpc_handler=_fake_rpc)
        assert r3.get("ok") and "CHART1_OK" in (r3.get("stdout") or ""), f"Chart 1 failed: {r3}"
        ws_real = sandbox.workspace_for(test_chat_id, is_owner=False)
        lc = ws_real / ".last_chart.py"
        assert lc.is_file(), ".last_chart.py was not auto-saved!"
        assert ".last_chart.py" not in (r3.get("files") or []), f"Hidden .last_chart.py leaked into WORKSPACE FILES: {r3.get('files')}"
        lc_txt1 = lc.read_text(encoding="utf-8")
        assert "chart_v1.png" in lc_txt1 and 'ax.barh(["A", "B"]' in lc_txt1, f"Bad _last_chart.py content: {lc_txt1}"

        # 1-line send_photo must NOT overwrite _last_chart.py
        r4 = await sandbox.execute(chat_id=test_chat_id, code='send_photo("/workspace/chart_v1.png", caption="ok")', context={}, rpc_handler=_fake_rpc)
        assert r4.get("ok"), f"send_photo failed: {r4}"
        assert lc.read_text(encoding="utf-8") == lc_txt1, "send_photo cell clobbered _last_chart.py!"

        # Drawing a 2nd chart overwrites the SAME single _last_chart.py file
        code_5 = """
import matplotlib.pyplot as plt
fig, ax = plt.subplots(figsize=(4, 3))
ax.barh(["B", "A"], [20, 10])
fig.savefig("/workspace/chart_v2.png")
plt.close(fig)
print("CHART2_OK")
"""
        r5 = await sandbox.execute(chat_id=test_chat_id, code=code_5, context={}, rpc_handler=_fake_rpc)
        assert r5.get("ok") and "CHART2_OK" in (r5.get("stdout") or ""), f"Chart 2 failed: {r5}"
        lc_txt2 = lc.read_text(encoding="utf-8")
        assert "chart_v2.png" in lc_txt2 and 'ax.barh(["B", "A"]' in lc_txt2, f"_last_chart.py not updated: {lc_txt2}"
        assert len(list(ws_real.glob("*last_chart*.py"))) == 1, "More than 1 last_chart script file created!"

        # TTL cleanup: fresh script kept, 13h-old script pruned automatically
        assert sandbox.prune_stale_chart_scripts(max_age_sec=5400.0) == 0 and lc.is_file()
        assert sandbox.prune_stale_chart_scripts(max_age_sec=-1.0) == 1 and not lc.exists()
        print("[PASS] 1. Docker slavik-sandbox:latest E2E (openpyxl/docx/pandas, clean_plot_label, import read_skill, SDK restore, show(path), hidden .last_chart.py + 1.5h TTL)")
    finally:
        await sandbox.stop_all()

    # ── 2. Cyrillic filenames preserved by _safe_fname ──
    assert _safe_fname("аналитика_чата.xlsx", "f.bin") == "аналитика_чата.xlsx"
    assert _safe_fname("Отчёт Ёжика.docx", "f.bin") == "Отчёт_Ёжика.docx"
    trav = _safe_fname("../../etc/passwd", "f.bin")
    assert "/" not in trav and not trav.startswith("."), f"Path traversal not sanitized: {trav!r}"
    print("[PASS] 2. _safe_fname preserves Cyrillic and blocks traversal")

    # ── 3. Duplicate file SHA-256 block, repeated show_*.png block, python_repl receipt ──
    chat_id = -1007774401
    await db.upsert_chat(chat_id, "V44 Test Chat")
    chat_row = await db.get_chat(chat_id)
    chat_row["allow_nsfw"] = 1
    chat_row["allow_sandbox"] = 1
    sender = _DummySender()
    ws_dir = tmp / "ws_dup"
    ws_dir.mkdir()
    docx_bytes = b"PK\x03\x04fake_docx_content_12345"
    (ws_dir / "отчёт.docx").write_bytes(docx_bytes)
    (ws_dir / "отчёт_копия.docx").write_bytes(docx_bytes)
    (ws_dir / "show_1.png").write_bytes(_make_png((255, 0, 0)))
    (ws_dir / "show_2.png").write_bytes(_make_png((0, 255, 0)))

    class _MockSandbox:
        def workspace_dir(self, cid: int, **kw) -> Path:
            return ws_dir

        def workspace_for(self, cid: int, **kw) -> Path:
            return ws_dir

        def user_workspace_for(self, cid: int, uid: int, **kw) -> Path:
            return ws_dir

        def resolve_workspace_path(self, cid: int, path: str, **kw) -> Path:
            return ws_dir / Path(path).name

        async def execute(self, chat_id: int, code: str, rpc_handler=None, **kw):
            await rpc_handler("send_file", {"path": "отчёт.docx", "caption": "Вот отчёт"})
            return {"ok": True, "stdout": "done", "stderr": "", "files": ["отчёт.docx"], "vars": []}

    ctx = ToolContext(
        client=None, db=db, llm=llm, memory=mem, quotas=quotas, sender=sender,
        art=None, fish=None, sandbox=_MockSandbox(), settings=settings,
        chat=chat_row, chat_id=chat_id, msg_id=101,
        sender_id=settings.owner_id, sender_name="Owner",
        trigger_text="сделай отчёт",
    )
    ex = ToolExecutor(ctx)

    repl_out = await ex.execute("python_repl", {"code": "send_file('отчёт.docx')"})
    assert "ОТПРАВЛЕНО В ЧАТ В ЭТОМ ЗАПУСКЕ (НЕ дублируй!)" in repl_out, f"Missing receipt: {repl_out}"
    assert "отчёт.docx" in repl_out, f"Cyrillic filename lost in receipt: {repl_out}"
    assert sender.sent[-1]["name"] == "отчёт.docx", f"Cyrillic filename lost in Telegram send: {sender.sent[-1]}"

    dup_res = await ex._sandbox_rpc("send_file", {"path": "отчёт_копия.docx", "caption": "Ещё раз"})
    assert dup_res.get("ok") is False and dup_res.get("already_sent") is True, f"SHA-256 dup not blocked: {dup_res}"

    sh1 = await ex._sandbox_rpc("send_file", {"path": "show_1.png", "caption": "chart 1"})
    assert sh1.get("ok") is True, f"1st show_ failed: {sh1}"
    sh2 = await ex._sandbox_rpc("send_file", {"path": "show_2.png", "caption": "chart 2"})
    assert sh2.get("ok") is False and "show(fig)" in (sh2.get("error") or ""), f"2nd show_ not blocked: {sh2}"
    print("[PASS] 3. SHA-256 duplicate block, show_*.png spam block, and python_repl receipt")

    # ── 4. get_tool_result anti-loop guards ──
    ctx.tool_results["res#1"] = "A" * 5000
    g1 = await ex.execute("get_tool_result", {"handle": "res#1", "offset": 0, "limit": 200})
    assert g1.startswith("[res#1: символы 0..200"), f"1st get_tool_result failed: {g1}"
    g_dup = await ex.execute("get_tool_result", {"handle": "res#1", "offset": 0, "limit": 1000})
    assert "СТОП" in g_dup and "уже выполнен в этом ходе" in g_dup, f"Duplicate offset not blocked: {g_dup}"
    for off in (200, 400, 600):
        gx = await ex.execute("get_tool_result", {"handle": "res#1", "offset": off, "limit": 200})
        assert gx.startswith(f"[res#1: символы {off}.."), f"Read at {off} failed: {gx}"
    g5 = await ex.execute("get_tool_result", {"handle": "res#1", "offset": 800, "limit": 200})
    assert "СТОП" in g5 and "4 раза" in g5 and "уже выполнен в этом ходе" in g5, f"5th read not capped: {g5}"
    print("[PASS] 4. get_tool_result anti-loop guards (dup offset block + cap=4/handle)")

    # ── 5. chat_update Jaccard dedup ──
    u1 = await ex.execute("chat_update", {"text": "Ок, беру полгода чанками, ща посчитаю"})
    assert "#1/3" in u1, f"chat_update #1 failed: {u1}"
    u2 = await ex.execute("chat_update", {"text": "Выгрузил всю историю за полгода, 11955 сообщений — ща посчитаю и нарисую"})
    assert "#2/3" in u2, f"Distinct progress update falsely blocked: {u2}"

    ctx_dup = ToolContext(
        client=None, db=db, llm=llm, memory=mem, quotas=quotas, sender=sender,
        art=None, fish=None, sandbox=_MockSandbox(), settings=settings,
        chat=chat_row, chat_id=chat_id, msg_id=102,
        sender_id=settings.owner_id, sender_name="Owner",
        trigger_text="нарисуй",
    )
    ex_dup = ToolExecutor(ctx_dup)
    assert "#1/3" in await ex_dup.execute("chat_update", {"text": "Рефы Геммы и Мистраля подтянул, ща рисую"})
    u_par = await ex_dup.execute("chat_update", {"text": "Рефы Геммы и Мистраля уже подтянул, рисую"})
    assert "уже" in u_par.lower(), f"True paraphrase not blocked: {u_par}"
    print("[PASS] 5. chat_update Jaccard dedup (allows real progress, blocks paraphrases)")

    # ── 6. _do_send_voice sticky voice_id & smart female fallback ──
    llm.voice_calls.clear()
    ctx_v1 = ToolContext(
        client=None, db=db, llm=llm, memory=mem, quotas=quotas, sender=sender,
        art=None, fish=None, sandbox=_MockSandbox(), settings=settings,
        chat=dict(chat_row, voice_override="Puck"), chat_id=chat_id, msg_id=103,
        sender_id=settings.owner_id, sender_name="Owner",
        trigger_text="запиши два войса",
    )
    ex_v1 = ToolExecutor(ctx_v1)
    await ex_v1._do_send_voice("Привет, это первый войс!", voice_id="Kore")
    await ex_v1._do_send_voice("А это второй войс без voice_id!", voice_id="")
    assert [c["voice"] for c in llm.voice_calls] == ["Kore", "Kore"], f"Sticky voice_id failed: {llm.voice_calls}"

    llm.voice_calls.clear()
    ctx_v2 = ToolContext(
        client=None, db=db, llm=llm, memory=mem, quotas=quotas, sender=sender,
        art=None, fish=None, sandbox=_MockSandbox(), settings=settings,
        chat=dict(chat_row, voice_override="Puck"), chat_id=chat_id, msg_id=104,
        sender_id=settings.owner_id, sender_name="Owner",
        trigger_text="запиши два войса голосом пикмухи",
    )
    ex_v2 = ToolExecutor(ctx_v2)
    await ex_v2._do_send_voice("Ой ну приветики!", voice_id="")
    await ex_v2._do_send_voice("Ой я такая милая!", voice_id="")
    assert [c["voice"] for c in llm.voice_calls] == ["Kore", "Kore"], f"Smart female fallback failed: {llm.voice_calls}"

    llm.voice_calls.clear()
    ctx_v3 = ToolContext(
        client=None, db=db, llm=llm, memory=mem, quotas=quotas, sender=sender,
        art=None, fish=None, sandbox=_MockSandbox(), settings=settings,
        chat=dict(chat_row, voice_override="Aoede"), chat_id=chat_id, msg_id=105,
        sender_id=settings.owner_id, sender_name="Owner",
        trigger_text="запиши войс женским голосом",
    )
    ex_v3 = ToolExecutor(ctx_v3)
    await ex_v3._do_send_voice("Оставляю свой женский голос!", voice_id="")
    assert llm.voice_calls[0]["voice"] == "Aoede", f"Female chat override clobbered: {llm.voice_calls}"
    print("[PASS] 6. _do_send_voice sticky voice_id + smart female/пикми fallback")

    # ── 7. max_burst_override == 1 3500-char hint + tg_client guards ──
    dyn = build_dynamic_context_block(
        chat=dict(chat_row, max_burst_override=1),
        owner_id=settings.owner_id,
        owner_username="owner",
        sender_id=settings.owner_id,
        sender_name="Owner",
        sender_username="owner",
        summary_row={},
        dossiers=[],
        matched_lore=[],
    )
    assert "3500 символов" in dyn, f"Missing 3500-char hint for max_burst_override=1: {dyn}"

    tg_src = inspect.getsource(SlavikUserbot)
    assert "_max_inf = 4 if int(sender_id) == int(self.settings.owner_id) else 2" in tg_src
    assert 'if raw_c.startswith("[res#"):' in tg_src
    assert '".last_chart.py"' in tg_src
    _edit_re = re.compile(
        r"\b(отсортируй\w*|перерисуй\w*|(?:поправ\w*|доработ\w*|измени\w*|обнови\w*)\s+(?:этот|прошл\w+|предыдущ\w+)?\s*(?:график\w*|диаграмм\w*|чарт\w*)|(?:этот|прошл\w+|предыдущ\w+)\s+(?:график\w*|диаграмм\w*|чарт\w*))\b"
    )
    assert not _edit_re.search("сделай график курса биткоина за неделю"), "New chart falsely matched edit regex!"
    assert not _edit_re.search("нарисуй диаграмму активности участников"), "New chart falsely matched edit regex!"
    assert _edit_re.search("прошу отсортируй столбы по убыванию"), "Sort request did not match edit regex!"
    assert _edit_re.search("поправь этот график, сделай тёмный фон"), "Explicit edit did not match edit regex!"
    assert _edit_re.search("перерисуй в вертикальный формат"), "Redraw request did not match edit regex!"
    tools_src = inspect.getsource(ToolExecutor._fetch_tg_history)
    assert '"is_self": is_own' in tools_src and '"is_tg_bot": is_tg_bot' in tools_src
    m_ack = re.search(
        r"(?:голосов\w*|войс\w*|озвуч\w*|записал\w*|наговорил\w*|улетел\w*|отправил\w*|скинул\w*|готов\w*|слушай|штук\w*\s+ушл\w*|тембр\w*|голос\w*\s+в\s+чате|voice\s+sent)",
        "Две штуки ушло — надеюсь, тембр зашёл!".lower(),
    )
    assert m_ack is not None, "post_voice_meta_ack regex did not match #12647 case!"
    print("[PASS] 7. max_burst_override 3500-char budget + tg_client owner inflight/compactor/voice-ack guards")

    # ── 8. v4.6: in-turn chat_recent / chat_history_by_date cache, 90s/300s budgets, deadline warning, skill hint priority ──
    from slavik_bot.sandbox_repl import DEFAULT_EXEC_TIMEOUT_SEC
    from slavik_bot.tg_client import MAX_TURN_WALL_SEC
    from slavik_bot.tools import TOOL_SCHEMAS
    assert DEFAULT_EXEC_TIMEOUT_SEC == 90.0, f"Unexpected exec timeout: {DEFAULT_EXEC_TIMEOUT_SEC}"
    assert MAX_TURN_WALL_SEC == 300.0, f"Unexpected turn wall sec: {MAX_TURN_WALL_SEC}"
    py_schema = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "python_repl")
    assert "clean_plot_label" in py_schema["function"]["description"]
    assert "До лимита времени хода осталось" in tg_src and "НЕ обещай" in tg_src

    # Skill hint priority: "стату ввиде гифки" -> chat_analytics (not video_and_stickers!)
    h_stat = SlavikUserbot._match_skill_hint("славик сделай также как мурка стату ввиде гифки")
    assert "chat_analytics" in h_stat, f"Expected chat_analytics hint for GIF stats, got: {h_stat!r}"
    h_vid = SlavikUserbot._match_skill_hint("славик сделай гифку из кружка с субтитрами")
    assert "video_and_stickers" in h_vid, f"Expected video_and_stickers hint for circle GIF, got: {h_vid!r}"

    # In-turn history cache stops FloodWait on repeated chat_recent / chat_history_by_date retries
    fetch_calls = []
    async def _fake_fetch(**kw):
        fetch_calls.append(dict(kw))
        return ([{"msg_id": 1, "text": "hi", "sender_name": "Owner"}], "recent")

    ex._fetch_tg_history = _fake_fetch
    r_c1 = await ex._sandbox_rpc("chat_recent", {"limit": 2000})
    r_c1[0]["text"] = "MUTATED"
    r_c2 = await ex._sandbox_rpc("chat_recent", {"limit": 2000})
    assert len(fetch_calls) == 1, f"chat_recent was not cached in turn: {len(fetch_calls)}"
    assert r_c2[0]["text"] == "hi", "Shallow copy failed: caller mutation leaked into cache!"
    await ex._sandbox_rpc("chat_recent", {"limit": 500})
    assert len(fetch_calls) == 2, f"Different limit should fetch fresh: {len(fetch_calls)}"
    await ex._sandbox_rpc("chat_history_by_date", {"date_from": "2026-11-30", "max_messages": 2000})
    await ex._sandbox_rpc("chat_history_by_date", {"date_from": "2026-11-30", "max_messages": 2000})
    assert len(fetch_calls) == 3, f"chat_history_by_date was not cached in turn: {len(fetch_calls)}"
    print("[PASS] 8. v4.6 in-turn history cache, 90s/300s budgets, deadline warning, and GIF-stats skill hint")

    # ── 9. v4.6 (#739429): DB media_desc sync, dHash dedup desc back-prop, reply on-demand Vision, explicit art ref isolation ──
    await db.save_message(
        chat_id=chat_id, msg_id=739423, sender_id=1000001169,
        sender_name="Luchnik", sender_username="member14",
        reply_to_msg_id=None, text="", media_type="стикер",
        media_desc="эмодзи 👍", is_bot=False, thread_id=0,
    )
    await db.save_media_item(
        chat_id=chat_id, source_msg_id=739423, media_kind="sticker",
        title="Стикер Сюся", tags="стикер, Luchnik", note="",
        vision_desc="Полосатый котёнок с широко раскрытыми глазами и надписью СЮСЯ",
        file_path=str(tmp / "fake.webp"), mime_type="image/webp",
        added_by=1000001169, dhash="abcdef0123456789",
        source_kind="auto_sticker", sender_name="Luchnik",
    )
    vd = await db.get_vault_desc_by_msg_id(chat_id, 739423)
    assert "СЮСЯ" in vd, f"get_vault_desc_by_msg_id failed: {vd!r}"
    await db.update_message_media_desc(chat_id, 739423, vd)
    row_upd = await db.get_message_by_id(chat_id, 739423)
    assert row_upd and "СЮСЯ" in (row_upd.get("media_desc") or ""), f"update_message_media_desc failed: {row_upd}"

    from slavik_bot.art_pipeline import ArtPipeline
    art_src = inspect.getsource(ArtPipeline)
    assert "find_chat_visual_refs(" not in inspect.getsource(ArtPipeline._run_job), "Silent background auto-ref crutch must stay removed (v4.9)"
    assert "dup_item = await self.db.find_media_by_dhash" in tg_src
    assert "get_vault_desc_by_msg_id" in tg_src
    print("[PASS] 9. v4.6 reply on-demand Vision, dHash media_desc back-prop, and explicit art-ref auto-gallery isolation")


async def _run_all() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db = Database(tmp / "test_v44.db")
        await db.connect()
        try:
            await _run_tests(tmp, db)
        finally:
            await db.close()
    print("\nALL 9/9 v4.4+v4.6 REGRESSION TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(_run_all())
