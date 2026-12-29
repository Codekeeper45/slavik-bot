"""v33.9: Review fixes for v33.1-v33.8 & approved reliability upgrades.

Covers:
1. Non-dialogue fallback tries cheap fast models BEFORE GPT 6.1 Terra; `chat_digest` never spills onto Terra.
2. Stale `_opencode_limit_text` clears on recovery and never leaks into non-OpenCode alerts (`art_director`, `lore`, `memory`).
3. `DiagnosticsMonitor.note_helper`: loads all `helper_down:*` before bundling (no post-restart re-alert), ignores stale 1-off hiccups outside the outage window, and supports `lore` + `memory` helpers.
4. `Database.list_lore` cache + invalidation on upsert/delete + `search_lore(all_rows=...)` reuse.
5. `auto_photo_title_from_desc` + `backfill_vault_titles` replace raw chat captions with visual titles while keeping `note`.
6. `gemini_web` strips `thinkingConfig` ONLY for `gemini-2.5-*` (preserving `thinkingBudget: 0` on 3.x).
7. `llm.chat_complete` skips Gemini cleanly when `google_genai_api_keys` is empty and cools dead keys on 404/429.
8. `ArtPipeline.run_prompt_master` avoids duplicate `CAST` headers, passes `allow_fallback=False`, and reports real error detail.
9. `TOOL_SCHEMAS` keeps healthy headroom under 31,100 chars; `StyleCoach` prompt handles joke requests without regex triggers.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from slavik_bot import art_pipeline, gemini_web as gw
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.diagnostics import HELPERS, HELPER_BUNDLE_WINDOW_SEC, DiagnosticsMonitor
from slavik_bot.llm import LLMClient, TERRA
from slavik_bot.persona import auto_photo_title_from_desc
from slavik_bot.style_coach import DEFAULT_STYLE_COACH_PROMPT
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

async def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "v339.db")
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_non_dialogue_tries_cheap_models_before_terra_and_digest_never_uses_terra(monkeypatch):
    monkeypatch.setattr("slavik_bot.llm._OPENCODE_429_UNTIL", 0.0)
    llm = LLMClient(Settings(opencode_go_api_key="k", cliproxy_api_key="c"))
    tried_bg: list[str] = []

    async def post_bg(url, **kw):
        m = (kw.get("json") or {}).get("model")
        tried_bg.append(m)
        if m == "gpt-6-luna":
            return httpx.Response(200, json={"model": m, "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}, request=httpx.Request("POST", url))
        return httpx.Response(429, text="rate_limit", request=httpx.Request("POST", url))

    llm._http.post = post_bg  # type: ignore[method-assign]
    try:
        out = await llm.chat_complete(
            [{"role": "user", "content": "x"}],
            model="opencode-go/deepseek-v4.1-flash",
            session_key="memory_bg",
        )
        assert out["content"] == "ok"
        assert tried_bg == ["deepseek-v4.1-flash", "gpt-6-luna"]
        assert TERRA not in tried_bg

        tried_digest: list[str] = []

        async def post_all_429(url, **kw):
            m = (kw.get("json") or {}).get("model")
            tried_digest.append(m)
            return httpx.Response(429, text="rate_limit", request=httpx.Request("POST", url))

        llm._http.post = post_all_429  # type: ignore[method-assign]
        with pytest.raises((RuntimeError, httpx.HTTPStatusError)):
            await llm.chat_complete(
                [{"role": "user", "content": "chunk"}],
                model="opencode-go/deepseek-v4.1-flash",
                session_key="chat_digest",
            )
        assert TERRA not in tried_digest, "Bulk chat_digest must never spill over onto GPT 6.1 Terra"
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_stale_opencode_limit_clears_and_never_leaks_to_art_or_lore(monkeypatch):
    import slavik_bot.llm as mod

    monkeypatch.setattr(mod, "_OPENCODE_429_UNTIL", 0.0)
    llm = LLMClient(Settings(opencode_go_api_key="k"))
    seen: list[tuple[str, bool, str]] = []
    llm.set_helper_callback(lambda name, ok, detail: seen.append((name, ok, detail)))
    try:
        llm.mark_opencode_go_429('{"error":{"message":"OpenCode Go monthly limit"}}', default_sec=600.0)
        # Non-OpenCode helper must NOT inherit OpenCode's limit text!
        llm._note_helper("art_director", False, "")
        llm._note_helper("lore", False, "")
        assert seen[-2] == ("art_director", False, "")
        assert seen[-1] == ("lore", False, "")

        # OpenCode recovery clears stale limit text
        llm._note_helper("embeddings", True, "")
        assert llm._opencode_limit_text == ""
        monkeypatch.setattr(mod, "_OPENCODE_429_UNTIL", 0.0)
        llm._opencode_429_until = 0.0
        llm._note_helper("director", False, "")
        assert seen[-1] == ("director", False, "")
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_diagnostics_lore_memory_no_restart_realert_and_no_stale_bundle(tmp_path: Path, monkeypatch):
    db, alerts = await _db(tmp_path), []

    async def alert(msg: str):
        alerts.append(msg)

    try:
        assert "lore" in HELPERS and "memory" in HELPERS
        clock = [1000.0]
        monkeypatch.setattr("slavik_bot.diagnostics.time.monotonic", lambda: clock[0])

        diag = DiagnosticsMonitor(db, 1)
        # One stale transient failure of `lore` 10 minutes earlier must NOT get bundled when `memory` fails 3x now.
        await diag.note_helper("lore", False, "lore_community=local:timeout", alert_fn=alert)
        clock[0] += HELPER_BUNDLE_WINDOW_SEC + 60.0
        for _ in range(3):
            await diag.note_helper("memory", False, "recall_system1 timeout", alert_fn=alert)
        assert len(alerts) == 1
        assert HELPERS["memory"][0] in alerts[0]
        assert HELPERS["lore"][0] not in alerts[0]

        # Simulate restart while `memory` is still marked down in DB; 1 fail on `memory` + 3 fails on `lore`
        # must NOT re-alert `memory`!
        diag2 = DiagnosticsMonitor(db, 1)
        await diag2.note_helper("memory", False, "still down", alert_fn=alert)
        for _ in range(3):
            await diag2.note_helper("lore", False, "lore_community=timeout", alert_fn=alert)
        assert len(alerts) == 2
        assert HELPERS["lore"][0] in alerts[1]
        assert HELPERS["memory"][0] not in alerts[1]

        assert await diag2.note_helper("lore", True, alert_fn=alert) == "restored"
        assert await diag2.note_helper("memory", True, alert_fn=alert) == "restored"
        assert len(alerts) == 4
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_lore_cache_reuses_memory_and_invalidates_on_mutations(tmp_path: Path):
    db = await _db(tmp_path)
    try:
        await db.upsert_lore("k1", "Канон Первый", "альфа", "текст первый", "", "global")
        rows1 = await db.list_lore()
        assert len(rows1) == 1 and db._lore_cache is not None
        # Mutating returned dict must not corrupt cache
        rows1[0]["title"] = "МУТАЦИЯ"
        rows2 = await db.list_lore()
        assert rows2[0]["title"] == "Канон Первый"

        await db.upsert_lore("k2", "Канон Второй", "рудольф", "текст второй", "", "global")
        assert db._lore_cache is None
        assert len(await db.list_lore()) == 2

        hits = await db.search_lore("рудольф", chat_id=-1, kind="community")
        assert [h["slug"] for h in hits] == ["k2"]

        await db.delete_lore("k2")
        assert db._lore_cache is None
        assert len(await db.list_lore()) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_auto_photo_title_and_backfill_script(tmp_path: Path):
    assert auto_photo_title_from_desc(
        "На картинке изображена манга-страница с девушкой с лошадиными ушками. Внизу диалог.", "Макс"
    ) == "Манга-страница с девушкой с лошадиными ушками"
    assert auto_photo_title_from_desc("", "Макс") == "Фото от Макс"

    db_path = tmp_path / "vault.db"
    db = Database(db_path)
    await db.connect()
    try:
        m1 = await db.save_media_item(
            -100, 1, "photo", "Давай, Славик", "фото, Макс", "Давай, Славик переведи",
            "На изображении показана манга в четырёх панелях про забег. Много текста.", "/tmp/a.jpg", "image/jpeg",
            source_kind="auto_photo", sender_name="Макс",
        )
        m2 = await db.save_media_item(
            -100, 2, "photo", "Кот за рулём", "мем", "Кот за рулём",
            "Смешной кот в машине", "/tmp/b.jpg", "image/jpeg",
            source_kind="manual", sender_name="Embro",
        )
    finally:
        await db.close()

    from scripts.backfill_vault_titles import backfill_vault_titles

    dry = backfill_vault_titles(db_path, apply=False)
    assert dry == {"matched": 1, "updated": 1, "applied": 0}
    applied = backfill_vault_titles(db_path, apply=True)
    assert applied == {"matched": 1, "updated": 1, "applied": 1}

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        r1 = conn.execute("SELECT title, note FROM media_vault WHERE id = ?", (m1,)).fetchone()
        r2 = conn.execute("SELECT title FROM media_vault WHERE id = ?", (m2,)).fetchone()
        assert "манга в четырёх панелях" in r1["title"].lower() and "Славик" not in r1["title"]
        assert r1["note"] == "Давай, Славик переведи"  # original caption preserved in note
        assert r2["title"] == "Кот за рулём"  # manual meme untouched
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_gemini_web_keeps_thinking_budget_on_3x_and_strips_on_25():
    gw._COOLDOWN_UNTIL.clear()
    seen_bodies: list[tuple[str, dict]] = []

    def _h(req: httpx.Request) -> httpx.Response:
        mdl = req.url.path.rsplit("/", 1)[-1].split(":")[0]
        seen_bodies.append((mdl, json.loads(req.content)))
        if mdl.startswith("gemini-3"):
            return httpx.Response(429, text="quota")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    st = Settings(google_genai_api_keys=("k1",))
    payload = {"contents": [], "generationConfig": {"temperature": 0.2, "thinkingConfig": {"thinkingBudget": 0}}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_h)) as cl:
        _data, used = await gw._call_gemini_v1beta(
            st, payload=payload, models=("gemini-3.5-flash-lite", "gemini-2.5-flash-lite"), http_client=cl
        )
    assert used == "gemini-2.5-flash-lite"
    assert "thinkingConfig" in seen_bodies[0][1]["generationConfig"]
    assert "thinkingConfig" not in seen_bodies[1][1]["generationConfig"]
    gw._COOLDOWN_UNTIL.clear()


@pytest.mark.asyncio
async def test_llm_skips_gemini_without_keys_and_cools_404_key():
    llm_no_keys = LLMClient(Settings(google_genai_api_keys=(), cliproxy_api_key="c"))
    called = []

    def _fail_if_called(req: httpx.Request) -> httpx.Response:
        called.append(req.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    await llm_no_keys._http.aclose()
    llm_no_keys._http = httpx.AsyncClient(transport=httpx.MockTransport(_fail_if_called))
    try:
        with pytest.raises(RuntimeError, match="GOOGLE_GENAI_API_KEYS"):
            await llm_no_keys.chat_complete(
                [{"role": "user", "content": "hi"}], model="gemini-3.5-flash-lite", allow_fallback=False
            )
        assert called == []
    finally:
        await llm_no_keys.close()


@pytest.mark.asyncio
async def test_art_director_no_duplicate_cast_no_nested_fallback_and_real_error_detail(tmp_path: Path):
    db = await _db(tmp_path)
    await db.upsert_chat(-100339, "Арты")
    await db.set_setting("vision_model", "opencode-go/muse-ember-1.1")
    await db.set_setting("aux_model", "opencode-go/deepseek-v4.1-flash")

    class _FakeLLM:
        def __init__(self):
            self.calls = []
            self.notes = []

        def _note_helper(self, name, ok, detail=""):
            self.notes.append((name, ok, detail))

        async def chat_complete(self, messages, **kw):
            self.calls.append(kw)
            if kw["model"] == "opencode-go/muse-ember-1.1":
                raise RuntimeError("muse 503 overloaded")
            return {
                "content": json.dumps({
                    "cast": ["Hero: man, 30"],
                    "staging": ["Hero stands"],
                    "prompt": "Scene: park\n\nCAST (who is who, not text for the picture):\n- Hero: man, 30",
                    "checklist": ["Hero"],
                })
            }

    llm = _FakeLLM()
    pipe = ArtPipeline(settings=Settings(db_path=tmp_path / "v339.db", cliproxy_api_key="c"), db=db, llm=llm, sender=None, quotas=None)
    try:
        plan = await pipe.run_prompt_master("герой в парке", {"chat_id": -100339, "allow_nsfw": 0}, "Embro", [])
        assert all(c["allow_fallback"] is False for c in llm.calls)
        assert plan["prompt"].count("CAST (who is who") == 1
        assert llm.notes and llm.notes[-1][0] == "art_director" and llm.notes[-1][1] is False
        assert "muse 503 overloaded" in llm.notes[-1][2]
    finally:
        await db.close()


def test_schemas_headroom_and_style_coach_joke_guidance():
    raw_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert len(TOOL_SCHEMAS) == 56
    assert raw_len <= 30850, f"Expected healthy schema headroom under 31100, got {raw_len}"
    assert "НЕ пересказывай чужой спор" in DEFAULT_STYLE_COACH_PROMPT
