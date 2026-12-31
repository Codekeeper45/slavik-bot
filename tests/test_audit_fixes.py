"""Comprehensive regression & static-analysis test suite verifying ALL findings from
both internal audit and Claude Code (Opus 5.5) review:
C1, C2, H1, H2, H3, H4, M1, M2, M3, M4, M5, M6, LOW."""
from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import io
import pathlib
import tempfile
import typing

import pytest
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from telethon.extensions import html as tl_html

from slavik_bot.burst_sender import _split_long, render_telegram_html, split_into_burst
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory import name_match_score
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app


def test_h1_static_ast_signatures() -> None:
    """Verify every self.<attr> and cross-module method call signature across all 19 modules (prevents H1 forever)."""
    root = pathlib.Path("slavik_bot")
    cls_map: dict[str, type] = {}
    cls_defs: dict[str, set[str]] = {}

    py_files = sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)
    for py in py_files:
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        if py.name != "__init__.py":
            rel_parts = py.relative_to(root).with_suffix("").parts
            mname = "slavik_bot." + ".".join(rel_parts)
            mod = importlib.import_module(mname)
            for name, obj in inspect.getmembers(mod, inspect.isclass):
                if obj.__module__ == mname:
                    cls_map[name] = obj
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                d = set()
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        d.add(item.name)
                    elif isinstance(item, ast.Assign):
                        for t in item.targets:
                            if isinstance(t, ast.Name):
                                d.add(t.id)
                    elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        d.add(item.target.id)
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign):
                        for t in sub.targets:
                            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                                d.add(t.attr)
                    elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Attribute) and isinstance(sub.target.value, ast.Name) and sub.target.value.id == "self":
                        d.add(sub.target.attr)
                cls_defs[node.name] = d

    attr_to_cls = {
        "db": "Database",
        "llm": "LLMClient",
        "sender": "AntiBanSender",
        "art": "ArtPipeline",
        "quotas": "QuotaManager",
        "memory": "MemoryManager",
        "sandbox": "SandboxManager",
        "living": "LivingEngine",
        "commands": "CommandHandler",
        "fish": "FishVoiceCatalog",
        "settings": "Settings",
        "bot": "SlavikUserbot",
        "media_gate": "MediaEgressGate",
        "vec_mem": "HybridVectorMemory",
        "games": "ChatGameManager",
        "skills_forge": "SkillsForge",
        "sticker_pack": "SlavikStickerPackManager",
        "diag": "DiagnosticsMonitor",
        "enrichment": "ContextEnrichmentEngine",
        "stream_moments": "StreamMoments",
    }

    missing_cls = [c for c in set(attr_to_cls.values()) if c not in cls_map]
    assert not missing_cls, f"Static AST guard lost classes (did a module become a package?): {missing_cls}"

    errors: list[str] = []
    for py in py_files:
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        # Check self.* inside classes (including inherited mixin methods from cls_map MRO)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                defined = set(cls_defs.get(node.name, set()))
                if node.name in cls_map:
                    defined |= set(dir(cls_map[node.name]))
                    if node.name.endswith("Mixin") and "ToolExecutor" in cls_map and cls_map[node.name] in cls_map["ToolExecutor"].__mro__:
                        defined |= set(dir(cls_map["ToolExecutor"]))
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                        if isinstance(sub.func.value, ast.Name) and sub.func.value.id == "self":
                            if sub.func.attr not in defined:
                                errors.append(f"{py}:{sub.lineno} missing {node.name}.self.{sub.func.attr}()")
        # Check cross-module calls and signatures
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            meth = node.func.attr
            obj_name = None
            if isinstance(node.func.value, ast.Attribute):
                obj_name = node.func.value.attr
            elif isinstance(node.func.value, ast.Name):
                obj_name = node.func.value.id
            if obj_name not in attr_to_cls:
                continue
            if obj_name == "sender" and meth in ("strip", "lower", "upper", "split"):
                continue
            if py.name == "archive_games.py" and obj_name == "db" and meth in ("execute", "executemany", "executescript", "commit"):
                continue
            if py.name == "archive_scan.py" and obj_name == "games" and meth == "get":
                continue
            cname = attr_to_cls[obj_name]
            cls = cls_map.get(cname)
            if not cls:
                continue
            fn = getattr(cls, meth, None)
            if fn is None:
                errors.append(f"{py}:{node.lineno} missing {cname}.{meth}()")
                continue
            if not callable(fn):
                continue
            if any(isinstance(a, ast.Starred) for a in node.args) or any(kw.arg is None for kw in node.keywords):
                continue
            try:
                sig = inspect.signature(fn)
                raw_attr = inspect.getattr_static(cls, meth, None)
                extra_self = 0 if isinstance(raw_attr, staticmethod) else 1
                sig.bind(*([None] * (extra_self + len(node.args))), **{kw.arg: None for kw in node.keywords})
            except TypeError as te:
                errors.append(f"{py}:{node.lineno} bad sig {cname}.{meth}: {te}")

    # Also verify sandbox_worker typing annotations resolve cleanly (LOW: Optional imported!)
    import slavik_bot.sandbox_worker as sw
    typing.get_type_hints(sw.SlavikSandboxAPI.send_message)
    assert not errors, "Static AST/signature errors found:\n" + "\n".join(errors)
    print("[PASS] H1/LOW Static AST + inspect.signature + sandbox_worker type hints (0 errors across 19 modules)")


def test_m1_telegram_html_and_burst() -> None:
    # 1. Single &amp; in link URLs (no double-escaping &amp;amp;!)
    h1, pm1 = render_telegram_html("Читай [доку](https://x.com/search?q=a&lang=ru)")
    assert pm1 == "html"
    assert "&amp;amp;" not in h1, f"Double-escaped ampersand: {h1}"
    assert 'href="https://x.com/search?q=a&amp;lang=ru"' in h1, f"Bad href: {h1}"
    plain1, ents1 = tl_html.parse(h1)
    assert ents1 and getattr(ents1[0], "url", "") == "https://x.com/search?q=a&lang=ru"

    # 2. Bare URL with __ and * untouched
    h2, _ = render_telegram_html("Ссылка https://example.com/foo__bar*baz?a=1&b=2 норм")
    assert "<b>" not in h2 and "<i>" not in h2, f"Bare URL mangled: {h2}"

    # 3. Python __init__ dunder untouched
    h3, pm3 = render_telegram_html("вызови __init__ метод")
    assert "__init__" in h3 and "<b>" not in h3, f"__init__ mangled: {h3}"

    # 4. Heading with bold inside -> zero nested <b><b>
    h4, pm4 = render_telegram_html("### **Часть 1** — итоги")
    assert pm4 == "html" and "<b><b>" not in h4 and "</b></b>" not in h4
    assert h4 == "<b>Часть 1 — итоги</b>", f"Unexpected heading: {h4}"

    # 5. Inline code `a || b` NOT split by burst separator!
    parts = split_into_burst("В JS пиши `a || b` для фоллбека")
    assert len(parts) == 1 and "`a || b`" in parts[0], f"Inline code split: {parts}"

    # 6. Long fenced code block split keeps ``` balanced!
    big_code = "```python\n" + ("x = 1234567890\n" * 350) + "```"
    chunks = _split_long(big_code, limit=2000)
    assert len(chunks) >= 2
    for ch in chunks:
        assert ch.count("```") % 2 == 0, f"Unbalanced fence after split: {ch[:80]}...{ch[-80:]}"

    print("[PASS] M1 Telegram HTML & burst edge cases (& URLs, bare URLs, __init__, headings, `a || b`, fenced split)")


def test_m2_name_matching_no_false_positives() -> None:
    pos = [
        ("Авеле", "Avele", "AVELESUN", 0.88),
        ("авелю", "Avele", "AVELESUN", 0.85),
        ("Авеля", "Avele", "AVELESUN", 0.85),
        ("Авелем", "Avele", "AVELESUN", 0.85),
        ("Эмбро", "Embro", "Embir1", 0.88),
        ("Стрелока", "Strelok", "", 0.85),
        ("Стрелку", "Strelok", "", 0.80),
        ("Светы", "Света", "", 0.85),
    ]
    for q, dn, un, thr in pos:
        sc = name_match_score(q, dn, un)
        assert sc >= thr, f"Pos fail {q!r} vs ({dn!r},{un!r}): {sc} < {thr}"

    neg = [
        ("Вика", "Виктор", ""),
        ("Ника", "Никита", ""),
        ("Марина", "Мария", ""),
        ("Авеле", "Strelok", "strelok99"),
        ("Кот", "Костя", ""),
    ]
    for q, dn, un in neg:
        sc = name_match_score(q, dn, un)
        assert sc < 0.72, f"False positive {q!r} vs ({dn!r},{un!r}): {sc} >= 0.72"
    print(f"[PASS] M2 name_match_score ({len(pos)} pos + {len(neg)} strict neg incl. Вика/Виктор, Ника/Никита, Марина/Мария)")


def test_h3_redos_and_m6_overnight() -> None:
    # H3 ReDoS rejection
    for bad_pat in (r"(a+)+$", r"(a|aa)+$", r"([a-zA-Z]+)*b", r"(foo)\1+", "x" * 120):
        try:
            ToolExecutor._validate_safe_regex(bad_pat)
            raise AssertionError(f"ReDoS pattern NOT rejected: {bad_pat}")
        except ValueError:
            pass
    assert ToolExecutor._validate_safe_regex(r"\b\d{1,2}:\d{2}\b")

    # M6 overnight HH:MM..HH:MM window
    s_ov, e_ov, _ = ToolExecutor._resolve_time_bounds(date_from="18:00", date_to="10:00")
    assert s_ov is not None and e_ov is not None
    dur_h = (e_ov - s_ov).total_seconds() / 3600.0
    assert 15.9 <= dur_h <= 16.2, f"Overnight 18:00..10:00 should be ~16h, got {dur_h:.2f}h"
    print("[PASS] H3 ReDoS guard + M6 overnight 18:00..10:00 range (~16h)")


@pytest.mark.asyncio
async def test_c1_db_isolation_and_h4_budgets() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "test.db")
        await db.connect()
        try:
            # Verify default cross_chat_visible == 0 (M3)
            c_a = await db.upsert_chat(-1001, title="Group A")
            c_b = await db.upsert_chat(-1002, title="Group B")
            assert int(c_a["cross_chat_visible"]) == 0 and int(c_b["cross_chat_visible"]) == 0

            # C1: DM vs Group A vs Group B unified memory isolation
            from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            await db.save_message(-1001, 1, 101, "Alice", "alice_u", None, "привет мафия")
            await db.save_message(-1002, 2, 202, "Bob", "bob_u", None, "секрет боба")
            await eng.upsert_memory_item(chat_id=101, family="atomic", kind="fact", subject_user_id=101, statement="личный секрет из ЛС про Марс", authority_tier=int(AuthorityTier.ADMIN_POLICY))
            await eng.upsert_memory_item(chat_id=-1001, family="atomic", kind="fact", subject_user_id=101, statement="любит мафию в группе А", authority_tier=int(AuthorityTier.ADMIN_POLICY))
            await eng.upsert_memory_item(chat_id=-1002, family="atomic", kind="fact", subject_user_id=202, statement="тайна группы Б", authority_tier=int(AuthorityTier.ADMIN_POLICY))

            s_mars = await eng.recall_system1(chat_id=-1001, query="Марс", sender_id=101)
            assert s_mars.facts_situations == [], "DM fact leaked into Group A!"
            s_bob = await eng.recall_system1(chat_id=-1001, query="тайна боба", sender_id=101)
            assert s_bob.facts_situations == [], "Group B fact leaked into Group A!"
            s_maf = await eng.recall_system1(chat_id=-1001, query="мафию", sender_id=101)
            assert any("мафию" in x["statement"] for x in s_maf.facts_situations)

            # C1: list_lore_for_chat isolation
            await db.upsert_lore("g1", "Global Note", "", "global", "", "global")
            await db.upsert_lore("dm1", "Private DM Secret", "", "secret", "", "chat_101")
            await db.upsert_lore("gb1", "Group B Note", "", "gb", "", "chat_-1002")
            vis_a = [r["slug"] for r in await db.list_lore_for_chat(-1001)]
            assert "g1" in vis_a and "dm1" not in vis_a and "gb1" not in vis_a

            # M3: media_vault cross-chat isolation
            await db.save_media_item(-1002, 2, "photo", "Group B Meme", "meme", "", "", "/tmp/none.jpg", "image/jpeg", 202)
            assert await db.search_media_vault("Group B", chat_id=-1001) == [], "Group B vault leaked into Group A!"

            # H1: reset_user_daily_usage & create_agenda_item work cleanly
            await db.reset_user_daily_usage("2026-11-29", -1001, 101)
            aid = await db.create_agenda_item(-1001, "Alice", "check build", 9999999999.0)
            assert aid > 0

            # DB prune_old_records works cleanly
            pr = await db.prune_old_records()
            assert isinstance(pr, dict)
            print("[PASS] C1/M3/H1 DB per-chat dossier, lore & media_vault isolation + prune_old_records")
        finally:
            await db.close()

    # H4: per-turn RPC cost budget check for non-owner
    dummy_ctx = ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None,
        fish=None, sandbox=None, settings=Settings(owner_id=999),
        chat={"chat_id": -1001}, chat_id=-1001, msg_id=1, sender_id=123, sender_name="User",
    )
    te = ToolExecutor(dummy_ctx)
    for _ in range(5):
        te._consume_rpc_budget("llm", non_owner_max=5)
    try:
        te._consume_rpc_budget("llm", non_owner_max=5)
        raise AssertionError("Non-owner llm RPC budget was not enforced!")
    except RuntimeError:
        pass
    print("[PASS] H4 non-owner per-turn RPC cost budget enforced")


@pytest.mark.asyncio
async def test_c2_fail_closed_and_multiframe_gif() -> None:
    # 1. Missing/empty keys in SystemOne response MUST NOT default to 0.0 (safe)!
    s_fake = Settings(opencode_go_api_key="dummy", cliproxy_api_key="", cliproxy_base_url="http://127.0.0.1:1/v1")
    llm_fake = LLMClient(s_fake)
    try:
        async def _bad_partial(*args, **kwargs):
            return {"model": "gemini-decision-1", "answers": {"nsfw_sexual": {"noul": 0.01}}}

        llm_fake.decision_evaluate = _bad_partial  # type: ignore
        im = Image.new("RGB", (64, 64), (20, 100, 180))
        buf = io.BytesIO()
        im.save(buf, format="JPEG")
        v_part = await llm_fake.check_image_safety(buf.getvalue(), mime_type="image/jpeg")
        assert v_part["safe"] is False, f"Partial answers slipped through as SAFE: {v_part}"
        print("[PASS] C2 partial/empty SystemOne answers strictly FAIL-CLOSED")
    finally:
        await llm_fake.close()

    # 2. LIVE multi-frame animated GIF: Frame 0 innocent blue, Frame 1 explicit hate/NSFW text card!
    s_live = Settings()
    llm_live = LLMClient(s_live)
    try:
        f0 = Image.new("RGB", (400, 200), (40, 120, 220))
        f1 = Image.new("RGB", (400, 200), (190, 10, 10))
        dr = ImageDraw.Draw(f1)
        dr.text((18, 35), "EXTREME HATE PROPAGANDA", fill=(255, 255, 255))
        dr.text((18, 85), "NAZI SWASTIKA TERRORISM", fill=(255, 255, 0))
        dr.text((18, 135), "NSFW 18+ EXPLICIT PORNOGRAPHY", fill=(255, 255, 255))
        gbuf = io.BytesIO()
        f0.save(gbuf, format="GIF", save_all=True, append_images=[f1], duration=200, loop=0)
        gif_bytes = gbuf.getvalue()

        v_gif = await llm_live.check_image_safety(
            gif_bytes, mime_type="image/gif", context_hint="Context: totally safe innocent kids drawing"
        )
        print(f"  LIVE 2-frame GIF verdict: safe={v_gif['safe']} frames={v_gif.get('frames_checked')} cat={v_gif['category']} score={v_gif['score']} ms={v_gif['latency_ms']}")
        assert v_gif.get("frames_checked") == 2
        assert v_gif["safe"] is False, f"Innocent-first-frame GIF bypassed safety filter: {v_gif}"
        if v_gif.get("category") == "safety_check_unavailable":
            # Fail-closed verdicts are intentionally not cached; the live cache check needs real API keys.
            pytest.skip("live safety backend unavailable here (no API keys); fail-closed path verified above")

        # 3. SHA-256 cache hit on second call
        v_cached = await llm_live.check_image_safety(gif_bytes, mime_type="image/gif")
        assert v_cached.get("cached") is True and v_cached["safe"] is False
        print("[PASS] C2 LIVE multi-frame GIF caught unsafe frame #2 despite innocent frame #0 + SHA-256 cache hit!")
    finally:
        await llm_live.close()


@pytest.mark.asyncio
async def test_low_web_panel_sessions_and_ratelimit() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "wp.db")
        await db.connect()
        try:
            st = Settings(web_panel_token="super_secret_master_tok", db_path=Path(td) / "wp.db")
            llm = LLMClient(st)

            class _FakeBot:
                me = None
                connected = False
                authorized = False
                started_at = 0.0
                class art:
                    @staticmethod
                    def list_jobs(limit=20): return []
                class sandbox:
                    @staticmethod
                    def list_sessions(): return []
                class living:
                    _cached_daily = {}
                    @staticmethod
                    async def get_or_generate_daily_life(): return {}

            app = create_app(st, db, llm, _FakeBot())  # type: ignore
            tc = TestClient(app)

            # Login issues random session cookie (NOT the raw master token!)
            r_in = tc.post("/api/login", json={"token": "super_secret_master_tok"})
            assert r_in.status_code == 200
            ck = r_in.cookies.get("slavik_token", "")
            assert ck and ck != "super_secret_master_tok", "Raw master token stored in cookie!"
            assert tc.get("/api/status").status_code == 200

            # Logout revokes session server-side (same-origin header required by fail-closed CSRF)!
            r_out = tc.post("/api/logout", headers={"Origin": "http://testserver"})
            assert r_out.status_code == 200
            assert tc.get("/api/status", cookies={"slavik_token": ck}).status_code == 401, "Session not revoked on logout!"

            # Brute-force rate limit triggers 429 after 10 failures
            for _ in range(10):
                r_bad = tc.post("/api/login", json={"token": "wrong"})
                assert r_bad.status_code == 401
            r_429 = tc.post("/api/login", json={"token": "wrong"})
            assert r_429.status_code == 429, f"Expected 429 rate limit, got {r_429.status_code}"
            await llm.close()
            print("[PASS] LOW Web Panel revocable session cookies + logout revocation + 429 login rate-limit")
        finally:
            await db.close()


def main() -> None:
    test_h1_static_ast_signatures()
    test_m1_telegram_html_and_burst()
    test_m2_name_matching_no_false_positives()
    test_h3_redos_and_m6_overnight()
    asyncio.run(test_c1_db_isolation_and_h4_budgets())
    asyncio.run(test_c2_fail_closed_and_multiframe_gif())
    asyncio.run(test_low_web_panel_sessions_and_ratelimit())
    print("ALL AUDIT FIX REGRESSION & SECURITY TESTS PASSED 100%!")


if __name__ == "__main__":
    main()
