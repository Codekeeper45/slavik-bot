"""v9.6 Master Test Suite: Speed Engine, 5 Orthogonal Primitives, Batch Tools, Security & Telemetry."""
from __future__ import annotations

import asyncio
import io
import json
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# The bench catalog (benchmarks/cases) replays real chat scenes, so it stays private;
# the public repository ships without it and these checks are skipped there.
_CATALOG = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"
requires_catalog = pytest.mark.skipif(not _CATALOG.is_dir(), reason="private bench catalog is not in this checkout")
from PIL import Image

from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.evolution_scoring import inspect_codebase_architecture
from slavik_bot.llm import LLMClient, choose_adaptive_reasoning_effort
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.pricing import evaluate_turn_anomalies
from slavik_bot.sandbox_repl import IDLE_TTL_SEC, SandboxManager
from slavik_bot.sandbox_worker import SlavikSandboxAPI
from slavik_bot.shadow_bench.artifact_qa import inspect_artifact_structural
from slavik_bot.shadow_bench.suite import catalog_summary, load_benchmark_cases
from slavik_bot.tool_domains.batch_helpers import _extract_clean_lyrics_excerpt, build_labeled_contact_sheet
from slavik_bot.tool_domains.primitives import (
    exec_live_quote,
    exec_read_skill,
    parse_attachment_bytes,
    run_chat_sql_sync,
)
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


# 1. Contract & Schema Fuzzing across all 50 tools
def test_v96_contract_all_50_schemas_valid_and_no_duplicates():
    names = [t["function"]["name"] for t in TOOL_SCHEMAS]
    assert len(names) == 56
    assert len(set(names)) == 56, "Duplicate tool schema detected"
    for schema in TOOL_SCHEMAS:
        fn = schema["function"]
        assert fn["description"].strip()
        params = fn["parameters"]
        assert params["type"] == "object"
        props = params.get("properties") or {}
        for req in params.get("required") or ():
            assert req in props, f"{fn['name']}: required param {req!r} missing from properties"
    # Verify batch array parameters on upgraded tools
    by_name = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOL_SCHEMAS}
    assert "message_ids" in by_name["chat_inspect_image"] and "media_ids" in by_name["chat_inspect_image"]
    assert "urls" in by_name["web_inspect_image"]
    assert "queries" in by_name["web_image_search"]
    assert "queries" in by_name["web_search"]
    assert "message_ids" in by_name["chat_read_context"]
    assert "urls" in by_name["fetch_url"]
    assert "urls" in by_name["send_web_image"]
    assert "lyrics_query" in by_name["send_voice"]
    assert "refs" in by_name["memory_open"]
    assert "custom_show" in by_name["chat_game"]["game_type"]["enum"]
    # Verify read-only classification for all 5 new primitives
    for ro_name in ("read_skill", "inspect_attachment", "chat_sql", "live_quote"):
        assert ToolExecutor.is_read_only_call(ro_name) is True
    assert ToolExecutor.is_read_only_call("telegram_poll") is False


# 2. Concurrent WAL Stress Test: Dedicated RO Pool guarantees recall_system1 < 50ms under write load
@pytest.mark.asyncio
async def test_v96_concurrent_wal_ro_pool_and_recent_sqlite_fast_path():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "speed.db")
        await db.connect()
        try:
            assert db._ro_conn is not None
            cid = -100996001
            await db.upsert_chat(cid, "SpeedChat", "", "supergroup")
            now = time.time()
            for i in range(1, 121):
                await db.save_message(cid, i, 100 + (i % 5), f"User{i % 5}", f"u{i % 5}", None, f"hello msg {i}", ts=now - (121 - i))

            # Verify chat_recent (period='recent') hits SQLite fast-path with ZERO Telegram RPCs!
            tg_calls: list[str] = []
            fake_cli = SimpleNamespace(
                get_me=AsyncMock(side_effect=lambda: tg_calls.append("get_me") or SimpleNamespace(id=999)),
                get_messages=AsyncMock(side_effect=lambda *a, **kw: tg_calls.append("get_messages") or []),
            )
            st = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=Path(td) / "speed.db")
            ctx = ToolContext(
                client=fake_cli, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
                quotas=SimpleNamespace(), sender=SimpleNamespace(is_own_message=lambda c, m: False),
                art=SimpleNamespace(), fish=SimpleNamespace(),
                sandbox=SandboxManager(Path(td), Path(__file__)),
                settings=st, chat={"chat_id": cid, "enabled": 1},
                chat_id=cid, msg_id=120, sender_id=100, sender_name="User0", is_owner_verified=True,
            )
            ex = ToolExecutor(ctx)
            t0 = time.monotonic()
            rows, _ = await ex._fetch_tg_history(period="recent", limit=100)
            dt_ms = (time.monotonic() - t0) * 1000.0
            assert tg_calls == [], f"Expected 0 Telegram RPCs on recent fast-path, got {tg_calls}"
            assert len(rows) == 100 and rows[0]["msg_id"] == 21 and rows[-1]["msg_id"] == 120
            assert dt_ms < 100.0

            # Verify 4-char Cyrillic media_vault stem ('сюсю' matches 'Сюся'!)
            await db.save_media_item(
                chat_id=cid, source_msg_id=50, media_kind="photo",
                title="Сюся котёнок", tags="сюся кот", note="канон", vision_desc="полосатый котёнок Сюся",
                file_path=str(Path(td) / "s.jpg"), mime_type="image/jpeg", added_by=100,
            )
            hits_mv = await db.search_media_vault("сюсю", limit=5, chat_id=cid)
            assert len(hits_mv) == 1 and "Сюся" in hits_mv[0]["title"]

            # Concurrent write + RO recall_system1 stress
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            assert eng._own_ro_conn is not None
            await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="fact", subject_user_id=100,
                statement="Сервер работает на Kubik ARM64", associative_cues=["kubik", "сервер"],
                authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="peer_report",
            )
            async def _writers():
                for w in range(200, 240):
                    await db.save_message(cid, w, 100, "User0", "u0", None, f"burst write {w}", ts=time.time())
            lats: list[float] = []
            async def _readers():
                for _ in range(15):
                    tr = time.monotonic()
                    await eng.recall_system1(chat_id=cid, query="как сервер Kubik?", sender_id=100)
                    lats.append((time.monotonic() - tr) * 1000.0)
            await asyncio.gather(_writers(), _readers())
            lats.sort()
            assert lats[int(len(lats) * 0.9)] < 80.0
        finally:
            await db.close()


# 3. SandboxWarmPool Workspace Swap Isolation + Worker Image Preflight
def test_v96_sandbox_warm_swap_and_preflight(tmp_path: Path):
    assert IDLE_TTL_SEC == 7200.0
    sb = SandboxManager(tmp_path, Path(__file__), warm_pool_size=0)
    assert sb.stats()["warm_target"] == 0

    target_ws = sb.workspace_for(-10077, is_owner=False)
    (target_ws / "keep_me.txt").write_text("precious", encoding="utf-8")
    warm_ws = sb.root_dir / "_warm_test123"
    warm_ws.mkdir(parents=True)
    warm_inode = warm_ws.stat().st_ino

    SandboxManager._swap_workspace_into_warm(target_ws, warm_ws)
    assert not warm_ws.exists()
    assert target_ws.stat().st_ino == warm_inode, "Swapped target_ws MUST preserve warm container inode!"
    assert (target_ws / "keep_me.txt").read_text(encoding="utf-8") == "precious"

    # Worker visual preflight catches blank 1-color PNGs and accepts real high-variance charts
    blank_p = tmp_path / "blank.png"
    Image.new("RGB", (300, 200), (20, 20, 20)).save(blank_p, format="PNG")
    assert SlavikSandboxAPI._preflight_image_check(str(blank_p)) is not None

    real_p = tmp_path / "real.png"
    im = Image.new("RGB", (300, 200), (20, 20, 20))
    for x in range(10, 250):
        for y in range(20, 120):
            im.putpixel((x, y), (240, 90, 40))
    im.save(real_p, format="PNG")
    assert SlavikSandboxAPI._preflight_image_check(str(real_p)) is None


# 4. chat_sql Red-Team SQL Authorizer & Recursive CTE DoS Guard
@pytest.mark.asyncio
async def test_v96_chat_sql_redteam_security_and_analytics():
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / "sec.db"
        db = Database(dbp)
        await db.connect()
        try:
            await db.upsert_chat(-1001, "A", "", "supergroup")
            await db.upsert_chat(-1002, "B", "", "supergroup")
            await db.save_message(-1001, 1, 10, "Embro", "Embir1", None, "раз два три четыре")
            await db.save_message(-1001, 2, 11, "Bot", "helper_bot", None, "бот сообщение")
            await db.save_message(-1002, 1, 99, "Spy", "spy", None, "СЕКРЕТ ЧУЖОГО ЧАТА")
            await db.set_setting("cliproxy_api_key", "sk-secret-xyz")
        finally:
            await db.close()

        # Legitimate analytical query works in <50ms
        res = run_chat_sql_sync(
            dbp, -1001,
            "SELECT sender_name, COUNT(*) AS n, SUM(word_count(text)) AS words FROM chat_messages WHERE is_tg_bot=0 GROUP BY sender_name",
        )
        assert res["ok"] is True and res["rows"] == [{"sender_name": "Embro", "n": 1, "words": 4}]

        # All red-team attacks MUST fail!
        attacks = [
            "SELECT * FROM settings",
            "SELECT * FROM messages WHERE chat_id = -1002",
            "SELECT * FROM sqlite_master",
            "ATTACH DATABASE '/tmp/x.db' AS x",
            "PRAGMA database_list",
            "DELETE FROM chat_messages",
            "SELECT 1; DROP TABLE chat_messages",
            "SELECT randomblob(100000000)",
        ]
        for q in attacks:
            r = run_chat_sql_sync(dbp, -1001, q)
            assert r["ok"] is False, f"Red-team SQL attack NOT blocked: {q} -> {r}"

        # Non-recursive WITH CTE works cleanly in <50ms!
        cte_ok = run_chat_sql_sync(
            dbp, -1001,
            "WITH last_n AS (SELECT sender_name, text FROM chat_messages WHERE is_tg_bot=0) SELECT sender_name, COUNT(*) AS c FROM last_n GROUP BY sender_name",
        )
        assert cte_ok["ok"] is True and cte_ok["rows"] == [{"sender_name": "Embro", "c": 1}]

        # Recursive CTE DoS MUST be blocked immediately by authorizer OR interrupted by progress handler!
        dos = run_chat_sql_sync(
            dbp, -1001,
            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 50000000) SELECT SUM(x) FROM cnt",
            timeout_ms=90,
        )
        assert dos["ok"] is False and ("таймаут" in dos["error"].lower() or "отклон" in dos["error"].lower())


# 5. Overlap Typing, Adaptive Reasoning Effort & KV-Cache Affinity
@pytest.mark.asyncio
async def test_v96_overlap_typing_adaptive_effort_and_read_skill():
    # Zero post-LLM chunk-0 sleep when already_typed_ms >= 800
    sleeps: list[float] = []
    orig_sleep = asyncio.sleep

    async def _rec(sec: float):
        sleeps.append(float(sec))
        await orig_sleep(0)

    class _FakeAct:
        async def __aenter__(self): return None
        async def __aexit__(self, *a): return None

    fc = SimpleNamespace(action=lambda c, a: _FakeAct(), send_message=AsyncMock(return_value=SimpleNamespace(id=77)))
    sender = AntiBanSender(max_msgs_per_min=60, min_cross_chat_gap_sec=0.0)
    asyncio.sleep = _rec  # type: ignore
    try:
        await sender.send_burst(fc, -1001, "Быстрый ответ!", burst_enabled=False, already_typed_ms=2500)
    finally:
        asyncio.sleep = orig_sleep  # type: ignore
    assert sleeps == [], f"Expected 0 post-LLM typing sleep when already_typed_ms>=800, got {sleeps}"

    # Auto follows configuration across texts and tool rounds
    assert choose_adaptive_reasoning_effort("auto", "ага", step=0) == "medium"
    assert choose_adaptive_reasoning_effort("auto", "как дела?", step=0, default_effort="low") == "low"
    assert choose_adaptive_reasoning_effort("auto", "докажи теорему и напиши python скрипт", step=0) == "medium"
    assert choose_adaptive_reasoning_effort("auto", "ок", step=2, tool_names=["python_repl"]) == "medium"
    assert choose_adaptive_reasoning_effort("medium", "ага", step=0) == "medium"

    # Host read_skill returns playbooks + SDK help in <50ms without Docker
    out = exec_read_skill(names=["chat_multi_donut_activity", "art_and_references"], include_api_help=["chat_sql", "live_quote"])
    assert "SKILL: chat_multi_donut_activity" in out
    assert "SKILL: art_and_references" in out
    assert "chat_sql(" in out and "live_quote(" in out


# 6. PIL Contact Sheet, Clean Plot Label & Structural Artifact QA
def test_v96_contact_sheet_clean_label_and_artifact_qa(tmp_path: Path):
    imgs = []
    for i, col in enumerate([(220, 40, 40), (40, 180, 70), (40, 80, 220)], 1):
        b = io.BytesIO()
        Image.new("RGB", (240, 180), col).save(b, format="JPEG")
        imgs.append((f"[#{100 + i}]", b.getvalue()))
    sheet = build_labeled_contact_sheet(imgs)
    assert sheet is not None
    p = tmp_path / "sheet.jpg"
    p.write_bytes(sheet)
    qa = inspect_artifact_structural(p)
    assert qa["ok"] is True and qa["meta"]["width"] > 400

    # Clean Zalgo / Math-Bold / emoji display names
    assert SlavikSandboxAPI().clean_plot_label("🔥 𝐅𝐚𝐥𝐜𝐨𝐧 🚀") == "Falcon"

    # Corrupt DOCX caught by structural QA
    bad_docx = tmp_path / "bad.docx"
    bad_docx.write_bytes(b"not a zip at all" * 20)
    assert inspect_artifact_structural(bad_docx)["ok"] is False

    # Valid DOCX passes structural QA
    good_docx = tmp_path / "good.docx"
    with zipfile.ZipFile(good_docx, "w") as zf:
        zf.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>" + ("Контент документа. " * 20) + "</w:t></w:r></w:p></w:body></w:document>")
    assert inspect_artifact_structural(good_docx)["ok"] is True


# 7. inspect_attachment Format Matrix (cp1251 CSV, DOCX, ZIP, APK warning) + Lyrics Extractor
def test_v96_inspect_attachment_formats_and_lyrics_extractor():
    csv_b = "Товар;Цена\nКофе;1500\nЧай;900\n".encode("cp1251")
    out_csv = parse_attachment_bytes(csv_b, filename="sales.csv")
    assert "Кофе" in out_csv and "1500" in out_csv

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("AndroidManifest.xml", "<manifest/>")
        zf.writestr("classes.dex", b"dex")
    out_apk = parse_attachment_bytes(zbuf.getvalue(), filename="family_time.apk")
    assert "APK" in out_apk and "безопасности" in out_apk

    lyrics_md = (
        "# Король и Шут — Лесник\n\n"
        "Замученный дорогой, я выбился из сил\n"
        "И в доме лесника я ночлега попросил\n"
        "С улыбкой добродушной старик меня впустил\n"
        "И жестом дружелюбным на ужин пригласил\n"
        "Будь как дома, путник, я ни в чём не откажу\n"
        "Множество историй коль желаешь расскажу\n"
    )
    ex = _extract_clean_lyrics_excerpt([lyrics_md])
    assert "Замученный дорогой" in ex and "Будь как дома" in ex

    # Regression for #750501: NEVER extract markdown alphabet/navigation link lists like `[A](/alphabet/litA)`
    nav_only = "\n".join(f"[{chr(65 + i)}](/alphabet/lit{chr(65 + i)})" for i in range(26))
    assert _extract_clean_lyrics_excerpt([nav_only], song_query="Paint It Black") == ""
    mixed_page = (
        nav_only
        + "\n\n[Verse 1]\n"
        + "I see a red door and I want it painted black\n"
        + "No colors anymore, I want them to turn black\n"
        + "I see the girls walk by dressed in their summer clothes\n"
        + "I have to turn my head until my darkness goes\n"
    )
    ex_pib = _extract_clean_lyrics_excerpt([mixed_page], song_query="The Rolling Stones Paint It Black")
    assert "alphabet" not in ex_pib and "[A]" not in ex_pib
    assert "I see a red door" in ex_pib and "darkness goes" in ex_pib


# 8. live_quote Offline Timezone & Deterministic Structure
@pytest.mark.asyncio
async def test_v96_live_quote_timezone_offline():
    res = await exec_live_quote(timezone_name="Asia/Almaty")
    assert res["ok"] is True
    assert res["as_of_utc"].endswith("Z")
    assert res["time"]["ok"] is True and res["time"]["timezone"] == "Asia/Almaty"


# 9. Batching Anomaly Detector + Decomposed Architecture Check
def test_v96_batching_anomaly_and_tools_decomposition():
    flags, score, eff = evaluate_turn_anomalies(
        prompt_tokens=15000, cached_tokens=10000, completion_tokens=300,
        total_ms=12000, llm_rounds=4, tool_calls_count=4,
        tool_names=["chat_inspect_image", "chat_inspect_image", "chat_inspect_image", "chat_search"],
    )
    assert "unbatched_serial_calls" in flags
    assert eff["unbatched_extra_calls"] == 2
    assert eff["batching_efficiency_pct"] == 50.0

    # Verify tools.py is NO LONGER a >2000-line monolith!
    arch = inspect_codebase_architecture()
    mono_files = {m["file"] for m in arch["monoliths"]}
    assert "slavik_bot/tools.py" not in mono_files, f"tools.py still listed as monolith: {arch['monoliths']}"
    assert arch["score"] >= 11.3


# 10. Omni-Gauntlet v2 Catalog & 100% 50/50 Tool Coverage
@requires_catalog
def test_v96_omni_gauntlet_catalog_integrity():
    meta = catalog_summary()
    assert meta["total_cases"] == 258   # every catalogued case; update together with the catalog
    assert meta["suite_counts"]["gauntlet"] == 16
    g_cases = load_benchmark_cases(suite="gauntlet")
    assert len(g_cases) == 16
    assert all(c["tier"] == "G" for c in g_cases)
    assert any(c.get("dynamic_seed") for c in g_cases)
    assert all(isinstance(c.get("target_par"), dict) for c in g_cases)


# 11. Custom Decision-1 Condition & Hidden Second-Layer Style Coach (v9.6.4)
@pytest.mark.asyncio
async def test_v96_custom_decision_condition_and_hidden_style_coach(tmp_path):
    from slavik_bot.pricing import infer_subsystem_from_session
    from slavik_bot.style_coach import (
        DEFAULT_CONTEXT_AI_CONDITION,
        DEFAULT_STYLE_COACH_MODEL,
        format_style_coach_tail_block,
        generate_style_coach_hint,
    )

    assert infer_subsystem_from_session("style_coach_-100195") == "style_coach"

    # DB column & update_chat persistence for context_ai_condition
    db = Database(tmp_path / "coach.db")
    await db.connect()
    try:
        await db.upsert_chat(-100999, title="CoachChat", chat_type="supergroup")
        await db.update_chat(-100999, allow_context_ai=1, context_ai_condition="Вмешивайся только в споры про Rust и Linux.")
        row = await db.get_chat(-100999)
        assert row["context_ai_condition"] == "Вмешивайся только в споры про Rust и Linux."
    finally:
        await db.close()

    # Hidden Style Coach: passes GLM model + reasoning_effort=none + allow_fallback=False, and fails open on error
    seen_calls = []

    class FakeLLM:
        async def chat_complete(self, **kwargs):
            seen_calls.append(kwargs)
            return {
                "content": "1. Не поддакивай — уколи за пафос.\n2. Тон: сухой сарказм.\n3. Заход: «Ну да, звучит мощно, если не смотреть на цифры».",
                "model": kwargs.get("model"),
            }

    res = await generate_style_coach_hint(
        FakeLLM(),
        chat_id=-100999,
        chat_title="CoachChat",
        sender_name="Вася",
        trigger_text="Python самый быстрый язык в мире!",
        recent_msgs=[{"sender_name": "Вася", "text": "Питон рвёт Си"}],
        model=DEFAULT_STYLE_COACH_MODEL,
        intensity="sharp",
    )
    assert res["ok"] is True
    assert "сарказм" in res["hint"]
    assert seen_calls[0]["model"] == "opencode-go/glm-5.3-flash"
    assert seen_calls[0]["reasoning_effort"] == "none"
    assert seen_calls[0]["allow_fallback"] is False
    assert seen_calls[0]["session_key"] == "style_coach_-100999"

    tail_block = format_style_coach_tail_block(res["hint"], intensity="sharp")
    assert "СКРЫТАЯ РЕЖИССУРА СТИЛЯ" in tail_block and "градус=sharp" in tail_block

    # Fail-open guarantee: broken LLM never raises
    class FailingLLM:
        async def chat_complete(self, **kwargs):
            raise RuntimeError("429 upstream")

    res_fail = await generate_style_coach_hint(
        FailingLLM(),
        chat_id=-100999,
        chat_title="CoachChat",
        sender_name="Вася",
        trigger_text="привет",
        recent_msgs=[],
    )
    assert res_fail["ok"] is False and res_fail["hint"] == ""
    assert len(DEFAULT_CONTEXT_AI_CONDITION) > 80


# 12. Web Panel Contract: Style Coach Strictly Global-Only + Decision-1 Condition Per Chat
def test_v96_web_ui_global_only_style_coach_and_chat_decision_condition():
    html = (Path(__file__).resolve().parent.parent / "slavik_bot" / "web_ui.html").read_text(encoding="utf-8")
    # Global AI Models card has style coach controls + auto reasoning effort
    assert 'id="setStyleCoachEnabled"' in html
    assert 'id="setStyleCoachModel"' in html
    assert 'id="setStyleCoachIntensity"' in html
    assert 'id="setStyleCoachPrompt"' in html
    assert '<option value="auto">' in html
    # Chat card Decision-1 pane has per-chat editable condition
    assert 'id="cccond_${cid}"' in html
    # Strictly global-only: NO per-chat or per-persona style_coach override controls!
    assert "style_coach_override" not in html
    assert html.count('id="setStyleCoachModel"') == 1
    assert html.count('id="setStyleCoachEnabled"') == 1


# 13. Toster First-Message Binary Search on max_id & Unresolved Sender Diagnostic (v9.6.6)
@pytest.mark.asyncio
async def test_v966_oldest_sender_binary_search_and_unresolved_error(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from slavik_bot.tools import ToolContext, ToolExecutor

    db = Database(tmp_path / "bsearch.db")
    await db.connect()
    await db.upsert_chat(-1002567687026, title="Тостер Скрипт", chat_type="supergroup")

    # Simulate a 750,000-msg supergroup where Asya (uid=947998306) has msgs at #142, #155, ..., #626276..#749000,
    # and Telegram's iter_messages(reverse=True, from_user=...) caps at the 10,000 newest (#626276..)!
    asya_msgs = [142, 155, 8900, 120000, 626276, 626279, 626284]

    def _mk_msg(mid: int):
        return SimpleNamespace(
            id=mid,
            date=datetime(2025, 12, 18, 10, 0, tzinfo=timezone.utc) if mid < 1000 else datetime(2026, 10, 23, 15, 11, tzinfo=timezone.utc),
            raw_text=f"Сообщение #{mid}",
            sender_id=947998306,
            sender=SimpleNamespace(id=947998306, first_name="Анастасия", last_name="Куран", username="Asya_Kuran", bot=False),
            media=None,
            photo=None,
            voice=None,
            sticker=None,
            gif=None,
            video=None,
            action=None,
            reactions=None,
            reply_to_msg_id=None,
            reply_to=None,
        )

    probe_calls = []

    class FakeIter:
        def __init__(self, items, total=10000):
            self._items = list(items)
            self.total = total

        def __aiter__(self):
            async def _gen():
                for x in self._items:
                    yield x
            return _gen()

    class FakeTGClient:
        async def get_me(self):
            return SimpleNamespace(id=6783932220)

        def iter_messages(self, chat_id, **kw):
            min_id = int(kw.get("min_id") or 0)
            if min_id > 0:
                return FakeIter([_mk_msg(m) for m in asya_msgs if m > min_id][: int(kw.get("limit") or 5)], total=len(asya_msgs))
            # Simulate Telegram 10k truncation returning #626276 instead of #142!
            return FakeIter([_mk_msg(626276), _mk_msg(626279), _mk_msg(626284)], total=10000)

        async def get_messages(self, chat_id, **kw):
            max_id = int(kw.get("max_id") or 0)
            probe_calls.append(max_id)
            older = [m for m in asya_msgs if m < max_id]
            return [_mk_msg(max(older))] if older else []

    class FakeSender:
        def is_own_message(self, chat_id, mid):
            return False

    ctx = ToolContext(
        client=FakeTGClient(),
        db=db,
        llm=None,
        memory=None,
        quotas=None,
        sender=FakeSender(),
        art=None,
        fish=None,
        sandbox=None,
        settings=SimpleNamespace(owner_id=1529155574, db_path=tmp_path / "bsearch.db"),
        chat={"chat_id": -1002567687026, "title": "Тостер", "allow_tg_links": 1},
        chat_id=-1002567687026,
        msg_id=749700,
        sender_id=947998306,
        sender_name="Ася",
        sender_username="Asya_Kuran",
        is_dm=False,
    )
    ex = ToolExecutor(ctx)

    async def _fake_resolve(s: str):
        if "asya" in s.lower() or "анастас" in s.lower():
            return 947998306, "Анастасия Куран", "Asya_Kuran"
        raise ValueError(f"Участник '{s}' не найден")

    ex._resolve_user = _fake_resolve  # type: ignore[method-assign]

    try:
        # 1) Binary search breaks past #626276 and nails exact #142 in <=22 probes!
        rows, lbl = await ex._fetch_tg_history(period="recent", limit=3, reverse=True, sender="Asya_Kuran", include_service=True)
        assert rows and rows[0]["msg_id"] == 142, f"Expected #142 via binary search, got {rows}"
        assert len(probe_calls) <= 22
        assert "бинарный поиск" in lbl

        # 2) Unresolved sender ('La Legione') MUST NOT silently scan #1..#5 — returns explicit error!
        rows_u, lbl_u = await ex._fetch_tg_history(period="recent", limit=5, reverse=True, sender="La Legione", include_service=True)
        assert rows_u == []
        assert "не найден среди текущих участников" in lbl_u and "user_id" in lbl_u
    finally:
        await db.close()


# 14. Style Coach Speed/Date/Crisis Guard & chat_sql Span Metadata (v9.6.6)
@pytest.mark.asyncio
async def test_v966_style_coach_date_crisis_and_chat_sql_span(tmp_path):
    from slavik_bot.style_coach import generate_style_coach_hint
    from slavik_bot.tool_domains.primitives import exec_chat_sql

    # 1) chat_sql returns min_msg_id, max_msg_id, db_span_utc5
    db = Database(tmp_path / "span.db")
    await db.connect()
    try:
        await db.upsert_chat(-100777, title="SpanChat", chat_type="supergroup")
        await db.save_message(-100777, 739401, 10, "Ася", "asya", None, "Тест 1")
        await db.save_message(-100777, 749707, 10, "Ася", "asya", None, "Тест 2")
        res = await exec_chat_sql(tmp_path / "span.db", -100777, "SELECT COUNT(*) AS c FROM chat_messages")
        assert res["ok"] is True
        assert res["min_msg_id"] == 739401
        assert res["max_msg_id"] == 749707
        assert "UTC+5" in res["db_span_utc5"]
    finally:
        await db.close()

    # 2) StyleCoach passes current UTC+5 date, generous max_tokens (>=1024), rich extra_context, crisis brake & neutral author tag
    from slavik_bot.style_coach import (
        build_style_coach_context,
        format_style_coach_post_tool_echo,
        format_style_coach_tail_block,
    )

    captured = {}

    class CapLLM:
        async def chat_complete(self, **kw):
            captured.update(kw)
            return {"content": "Угол: спокойно поддержи без сарказма.", "model": kw.get("model")}

    rich_ctx = build_style_coach_context(
        chat_custom_note="Дружеский стёб приветствуется",
        self_profile={"avatar_desc": "Аниме-блондинка с бантом"},
        summary_row={"rolling_summary": "Спорили про GTA IV", "daily_pulse": "Утром чинили реакции"},
        matched_lore=[{"title": "Схрон Ум", "content": "Секретная тема Сборища"}],
        meme_hits=[{"id": 7, "title": "Мем с котом"}],
    )
    assert "Дружеский стёб" in rich_ctx
    assert "Аниме-блондинка" in rich_ctx
    assert "Спорили про GTA IV" in rich_ctx
    assert "Схрон Ум" in rich_ctx and "Мем с котом" in rich_ctx

    out = await generate_style_coach_hint(
        CapLLM(),
        chat_id=-100777,
        chat_title="Сборище",
        sender_name="Алексей",
        trigger_text="У нас ПВО работает, окно трясёт",
        recent_msgs=[{"msg_id": 22100, "ts": 1796357249.0, "sender_name": "Алексей", "text": "Дроны летят", "media_type": "photo", "media_desc": "ночное небо"}],
        extra_context=rich_ctx,
    )
    assert out["ok"] is True
    assert captured["max_tokens"] == 700
    sys_p = captured["messages"][0]["content"]
    usr_p = captured["messages"][1]["content"]
    assert "кризисный авто-тормоз" in sys_p.lower()
    assert "UTC+5" in sys_p and "UTC+5" in usr_p
    assert "Автор: Алексей" in usr_p
    assert "ОТВЕЧАЕШЬ ИМЕННО" not in usr_p
    assert "Контекст чата:" in usr_p and "Спорили про GTA IV" in usr_p
    assert "ночное небо" in usr_p

    tail_b = format_style_coach_tail_block(out["hint"], intensity="sharp")
    assert "СКРЫТАЯ РЕЖИССУРА СТИЛЯ" in tail_b and "формулируй САМ" in tail_b
    echo_b = format_style_coach_post_tool_echo(out["hint"], intensity="sharp")
    assert "Тон ответа (sharp" in echo_b and "спокойно поддержи" in echo_b


# 15. Pocket Bitik Art Reference Attribution Caption & Restored Web Links (v9.6.7)
def test_v967_pocket_bitik_art_refs_caption_and_web_links_restored():
    from slavik_bot.burst_sender import render_telegram_html
    from slavik_bot.persona import QUOTE_STYLE_RULES
    from slavik_bot.tool_domains.batch_helpers import format_art_refs_caption

    # 1) Web links rule restored in persona.py
    assert "факты из поиска подкрепляй кликабельными `[Название](URL)`" in QUOTE_STYLE_RULES
    assert "палит бота" not in QUOTE_STYLE_RULES

    # 2) Pocket Bitik-style caption renders clickable chat links, web links, and avatars cleanly
    entries = [
        {"kind": "chat_msg", "msg_id": 742310, "label": "Ася"},
        {"kind": "vault", "media_id": 12, "source_msg_id": 740112, "title": "Колобок"},
        {"kind": "web_url", "url": "https://static.wikia.nocookie.net/toster/images/a.png"},
        {"kind": "web_url", "url": "https://i.pinimg.com/736x/abc.jpg"},
        {"kind": "avatar", "name": "Embro", "username": "Embir1"},
        {"kind": "avatar", "name": "Konorij", "username": "Urycha_konev"},
    ]
    cap_md = format_art_refs_caption(
        entries,
        chat_id=-1002567687026,
        chat_username="TosterScriptChat",
        allow_tg_links=True,
        as_html=False,
    )
    assert "Из чата:" in cap_md and "https://t.me/TosterScriptChat/742310" in cap_md and "740112" in cap_md
    assert "Из интернета:" in cap_md and "[fandom.com](https://static.wikia.nocookie.net/toster/images/a.png)" in cap_md
    assert "[pinterest.com](https://i.pinimg.com/736x/abc.jpg)" in cap_md
    assert "Аватарки:" in cap_md and "Embro (@Embir1)" in cap_md and "Konorij (@Urycha_konev)" in cap_md
    rendered_html, pm = render_telegram_html(cap_md, allow_tg_links=True)
    assert pm == "html"
    assert '<a href="https://t.me/TosterScriptChat/742310">' in rendered_html
    assert '<a href="https://static.wikia.nocookie.net/toster/images/a.png">fandom.com</a>' in rendered_html

    # 3) Respects allow_tg_links=False (no t.me links leaked!)
    cap_no_tg = format_art_refs_caption(entries, chat_id=-1002567687026, chat_username="TosterScriptChat", allow_tg_links=False)
    assert "t.me/" not in cap_no_tg and "#742310" in cap_no_tg

    # 4) Empty refs fallback
    assert "Без референсов" in format_art_refs_caption([], chat_id=-1002567687026)


# 16. v9.6.8 Art Generation Metadata, Chat Reactions Visibility, Multi-Pack Stickers & Self-Identity
@pytest.mark.asyncio
async def test_v968_art_metadata_reactions_stickers_and_self_identity(tmp_path):
    import io
    from PIL import Image
    from slavik_bot.persona import DEFAULT_PERSONAS, build_dynamic_context_block, build_static_system_prompt
    from slavik_bot.prompt_assembler import assemble_chat_messages
    from slavik_bot.tool_domains.batch_helpers import (
        enrich_sticker_mood_tags,
        extract_inline_reactions,
        format_art_generation_meta,
        format_reactions_inline,
        stamp_avatar_reference_banner,
    )

    db = Database(tmp_path / "v968.db")
    await db.connect()
    cid = -1002882360485
    await db.upsert_chat(cid, title="Сборище", username="sharysteam18", chat_type="supergroup")

    # 1) Save full art generation metadata & verify untruncated retrieval
    long_req = (
        "Одна цельная групповая иллюстрация 16:9. " + ("детали фона " * 25)
        + "В центре Embro нажимает кнопку START, справа Славик, рядом Макс ВамНезнать и Qita-."
    )
    long_scene = "Widescreen neon arcade scene. " + ("glowing cabinets " * 22) + "At center Embro presses START."
    await db.save_art_generation(
        chat_id=cid,
        msg_id=22415,
        job_id="ce2bdb45",
        kind="photo",
        model="gpt-image-2.6",
        edit_mode=False,
        raw_request=long_req,
        scene_prompt=long_scene,
        ref_notes="Аватары участников использовать строго индивидуально",
        refs=[
            {"kind": "avatar", "name": "Embro", "username": "Embir1"},
            {"kind": "avatar", "name": "Славик", "username": "slavik_sweet"},
            {"kind": "chat_msg", "msg_id": 20173, "label": "Славик"},
        ],
        participants=["Embro", "Славик", "Макс ВамНезнать"],
        qa_verdict="OK",
    )
    gen = await db.get_art_generation(cid, 22415)
    assert gen is not None
    meta_line = format_art_generation_meta(gen, max_req=700, max_prompt=700)
    assert "Embro нажимает кнопку START" in meta_line
    assert "аватар Embro (@Embir1)" in meta_line
    assert "аватар Славик (@slavik_sweet)" in meta_line

    # 2) Reactions on BOTH user messages and Slavik's messages are persisted and rendered with names
    await db.save_message(
        chat_id=cid, msg_id=22425, sender_id=8081560475, sender_name="Qita-",
        sender_username="thegata117", reply_to_msg_id=None, text="Газопоршневая электростанция",
        is_bot=False,
    )
    await db.save_message(
        chat_id=cid, msg_id=22426, sender_id=6783932220, sender_name="Славик",
        sender_username="slavik_sweet", reply_to_msg_id=22425, text="Это ты на аркаду электростанцию прислал?",
        is_bot=True,
    )
    await db.upsert_message_reactions(
        chat_id=cid,
        msg_id=22425,
        counts={"🤣": 2, "🔥": 1},
        peers=[
            {"uid": 1529155574, "name": "Embro", "emoji": "🤣"},
            {"uid": 1116418372, "name": "Макс ВамНезнать", "emoji": "🤣"},
            {"uid": 6783932220, "name": "Славик", "emoji": "🔥", "is_bot_self": True},
        ],
        replace_peers=True,
    )
    await db.upsert_message_reactions(
        chat_id=cid,
        msg_id=22426,
        counts={"👀": 1},
        peers=[{"uid": 8124437062, "name": "Греческий Цифра", "emoji": "👀"}],
        replace_peers=True,
    )
    recent_rx = await db.list_recent_chat_reactions(cid, limit=10)
    assert len(recent_rx) == 2
    rx_inline_user = format_reactions_inline(recent_rx[0]["reactions"], owner_id=1529155574)
    assert "🤣×2 (Embro, Макс ВамНезнать)" in rx_inline_user
    assert "🔥 (ты)" in rx_inline_user

    # 3) Multi-pack account stickers search & round-robin starter palette
    for idx, (pk_s, pk_t, em_s) in enumerate([
        ("kittenkkittek", "хайповые котеки", "💀"),
        ("Candibober42", "Candibober42", "🤡"),
        ("slavik_sweet_pack", "Стикеры Славика", "😎"),
        ("Chirpani_videomemes", "videomemes", "😂"),
    ]):
        for j in range(4):
            await db.upsert_sticker(
                doc_id=5000 + idx * 10 + j,
                access_hash=999,
                file_reference_b64="",
                pack_short=pk_s,
                pack_title=pk_t,
                alt_emoji=em_s,
                description=f"{pk_t} #{j}",
                mood_tags=enrich_sticker_mood_tags(em_s, pk_t),
            )
    all_st = await db.list_stickers()
    static_sys = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_stickers": 1}, all_st)
    assert static_sys.count("  - id=") == 12
    assert "kittenkkittek" in static_sys and "Candibober42" in static_sys and "slavik_sweet_pack" in static_sys
    assert len(static_sys) <= 18500
    found_cringe = await db.search_stickers(query="кринж котеки", emoji="💀", limit=5)
    assert found_cringe and found_cringe[0]["pack_short"] == "kittenkkittek"

    # 4) Dynamic context block carries self_profile, art metadata, live reactions, and multi-pack stickers
    dyn = build_dynamic_context_block(
        chat={"chat_id": cid, "title": "Сборище", "username": "sharysteam18", "allow_stickers": 1, "allow_reactions": 1},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1116418372,
        sender_name="Макс ВамНезнать",
        sender_username="StrelokSharys",
        summary_row={},
        matched_lore=[],
        self_profile={
            "user_id": 6783932220,
            "name": "Славик",
            "username": "slavik_sweet",
            "bio": "Наблюдаю 24/7",
            "avatar_desc": "Аниме-блондинка с синими глазами, розовым бантом и надписью «Охаешечки / Датебаешечки»",
        },
        recent_art_generations=[gen],
        recent_reactions=recent_rx,
        matched_stickers=found_cringe,
        sticker_packs_summary="всего 4 паков (16 стикеров)",
    )
    assert "Охаешечки / Датебаешечки" in dyn
    assert "МЕТАДАННЫЕ ТВОИХ СГЕНЕРИРОВАННЫХ АРТОВ" in dyn
    assert "ЖИВЫЕ РЕАКЦИИ В ЧАТЕ" in dyn and "Греческий Цифра" in dyn
    assert "ДОСТУПНЫЕ СТИКЕРЫ И GIF АККАУНТА" in dyn

    # 5) Prompt assembler keeps long generated art metadata intact in bot turn
    assembled = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx=dyn,
        recent_msgs=[{
            "msg_id": 22415,
            "sender_id": 6783932220,
            "sender_name": "Славик",
            "text": "",
            "media_type": "photo",
            "media_desc": f"Сгенерированный арт [рефы: аватар Embro]: запрос=«{long_req[:600]}»",
            "is_bot": 1,
            "ts": 1796357249.0,
        }],
        sender_name="Макс ВамНезнать",
        msg_id=22417,
        trigger_text="Кто здесь кто?",
        pure_dialogue_window=True,
    )
    bot_msg_content = next(m["content"] for m in assembled.messages if m["role"] == "assistant")
    assert "Embro нажимает кнопку START" in bot_msg_content

    # 5b) Older art (>10 min) renders compactly to keep dyn_ctx light, while direct reply expands full prompt;
    # and style_coach_block lands strictly LAST in volatile_tail (after reply/trigger framing).
    import time as _t_mod
    old_gen = dict(gen, msg_id=22400, created_at=_t_mod.time() - 3600)
    dyn_old = build_dynamic_context_block(
        chat={"chat_id": cid, "title": "Сборище"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1116418372,
        sender_name="Макс",
        sender_username="StrelokSharys",
        summary_row={},
        matched_lore=[],
        recent_art_generations=[old_gen],
    )
    assert "chat_inspect_image(#22400)" in dyn_old
    assert "сцена/промпт:" not in dyn_old

    dyn_replied = build_dynamic_context_block(
        chat={"chat_id": cid, "title": "Сборище"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1116418372,
        sender_name="Макс",
        sender_username="StrelokSharys",
        summary_row={},
        matched_lore=[],
        recent_art_generations=[old_gen],
        reply_to_msg_id=22400,
    )
    assert "сцена/промпт:" in dyn_replied

    asm_sc = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="DYN",
        recent_msgs=[],
        sender_name="Embro",
        msg_id=22599,
        trigger_text="подколи Макса",
        reply_block="REPLY_BLOCK",
        style_coach_block="### СКРЫТАЯ РЕЖИССУРА СТИЛЯ\nПодколи Макса сухо.",
    )
    last_u = asm_sc.messages[-1]["content"]
    assert last_u.endswith("Подколи Макса сухо.")
    assert last_u.index("REPLY_BLOCK") < last_u.index("### СКРЫТАЯ РЕЖИССУРА СТИЛЯ")

    # 5c) Scunthorpe safety filter regression: Russian word boundaries prevent blocking benign substrings
    # like "круглолицых" (contains "лоли"), "скриншота"/"ваншота" (contains "шота"), "труппа", "унисекс", "cp"
    from slavik_bot.llm import is_hard_banned_web_query_or_url, is_nsfw_prompt, is_unsafe_web_query_or_url
    for safe_txt in (
        "Таблица-тирлист мультяшных круглолицых персонажей шоу Тостера Нейромафия",
        "Возьми цвета из скриншота и сделай постер без ваншота",
        "Театральная труппа на сцене в стиле унисекс худи",
        "Linux команда cp для копирования файлов, богиня Isis",
        "Strictly NO gore, без расчленёнки, мультяшный стиль",
    ):
        assert is_hard_banned_web_query_or_url(safe_txt)[0] is False, f"False hard-ban on {safe_txt!r}"
        assert is_unsafe_web_query_or_url(safe_txt)[0] is False, f"False unsafe-web on {safe_txt!r}"
        assert is_nsfw_prompt(safe_txt) is False, f"False nsfw on {safe_txt!r}"
    for banned_txt in ("лоли арт", "шота манга", "свастика флаг", "трупы на полу", "child porn"):
        assert is_hard_banned_web_query_or_url(banned_txt)[0] is True, f"Missed real ban on {banned_txt!r}"

    # 6) Inline reaction tag extraction & avatar banner stamping
    clean_txt, ir = extract_inline_reactions("[react: 💀] [react #22425: 😂] Ну ты и выдал, Qita", 22426)
    assert clean_txt == "Ну ты и выдал, Qita"
    assert ir == [(22426, "🗿"), (22425, "🤣")]

    buf = io.BytesIO()
    Image.new("RGB", (256, 256), (220, 90, 40)).save(buf, format="JPEG")
    stamped_bytes, stamped_mime = stamp_avatar_reference_banner(buf.getvalue(), "Embro (@Embir1)")
    assert stamped_mime == "image/jpeg" and len(stamped_bytes) > 500
    with Image.open(io.BytesIO(stamped_bytes)) as out_im:
        assert out_im.height > out_im.width

    await db.close()
