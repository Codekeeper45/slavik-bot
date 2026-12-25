"""v36.6: Exhaustive deep research, anti-truncation auto-continuation, main->bg evidence handoff,
balanced multi-query chat_search, historical thread reader, and archive batch find budget."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import background_tasks as bt
from slavik_bot.tool_domains.chat_history_dispatch import dispatch_chat_history_tool
from slavik_bot.tools import ToolContext, ToolExecutor


def test_bg_limits_and_research_anti_laziness_prompts():
    assert bt.MAX_BG_STEPS >= 40
    assert bt.MAX_BG_WALL_SEC >= 1200.0
    assert bt.MAX_BG_CONTEXT_CHARS >= 260_000
    assert bt.BG_MAX_OUTPUT_TOKENS >= 12288

    sys_p = bt._build_worker_system_prompt(None, focus="research")
    assert "40 шагов" in sys_p
    assert "ЗАПРЕТ НА ЛЕНИВОЕ" in sys_p
    assert "chat_search(queries=[...], deep=True)" in sys_p
    assert "УЖЕ СОБРАНО В ОСНОВНОМ ХОДЕ" in sys_p
    assert "живым человеческим языком" in sys_p

    skill = (Path(__file__).resolve().parent.parent / "skills" / "deep_research_and_context.md").read_text(encoding="utf-8")
    assert "Разбор больших списков" in skill
    assert "ЗАПРЕТ НА ЛЕНИВОЕ" in skill


def test_looks_truncated_handles_finish_reason_and_codex_empty_finish():
    # Standard finish_reason="length"
    assert bt._looks_truncated("Конец предложения.", {"finish_reason": "length", "completion_tokens": 500}, 12288) is True
    # Codex Responses: empty finish_reason, hit max_tokens mid-word (exact #817479 bug!)
    assert bt._looks_truncated("строгом отношении к ссылкам после ряда ин", {"finish_reason": "", "completion_tokens": 4096}, 4096) is True
    # Unclosed [expand] at max_tokens
    assert bt._looks_truncated("[expand]\n• пункт 1.", {"finish_reason": "", "completion_tokens": 4090}, 4096) is True
    # Clean normal completion well below max_tokens
    assert bt._looks_truncated("Всё готово.", {"finish_reason": "stop", "completion_tokens": 500}, 12288) is False
    assert bt._looks_truncated("Всё готово.\n[/expand]", {"finish_reason": "", "completion_tokens": 4096}, 4096) is False


@pytest.mark.asyncio
async def test_continue_if_truncated_stitches_mid_word_and_closes_expand():
    calls: list[list[dict]] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            calls.append(list(messages))
            if len(calls) == 1:
                return {
                    "content": "цидентов.\n\n• **Ivan**: авторка пишет про папку.\n• **Сухой 33 и Оффтопщина**: бывший модер.\n[/expand]",
                    "finish_reason": "stop",
                    "completion_tokens": 120,
                }
            raise AssertionError("Should not call a 2nd continuation after clean stop")

    first = "[expand]\n• Конфликт: говорил о ссылкам после ряда ин"
    out = await bt._continue_if_truncated(
        _FakeLLM(),
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        first,
        {"finish_reason": "", "completion_tokens": 4096},
        model="gpt-6.1-terra",
        temperature=0.7,
        reasoning_effort="medium",
        max_tokens=4096,
        session_key="test_cont",
        timeout=60.0,
    )
    assert len(calls) == 1
    assert "после ряда инцидентов." in out
    assert "Сухой 33 и Оффтопщина" in out
    assert out.rstrip().endswith("[/expand]")


@pytest.mark.asyncio
async def test_background_worker_receives_main_turn_findings_and_tool_results(tmp_path):
    seen_prompts: list[str] = []
    seen_max_tokens: list[int] = []

    async def _chat_complete(messages, **kw):
        seen_prompts.append(messages[1]["content"])
        seen_max_tokens.append(int(kw.get("max_tokens") or 0))
        return {"content": "Полный разбор готов.", "finish_reason": "stop", "completion_tokens": 30}

    bg_send = AsyncMock(return_value=[{"msg_id": 777, "text": "ok", "clean_text": "ok", "reply_to": 101}])
    bg_bot = SimpleNamespace(
        _is_write_blocked=lambda cid: False,
        _save_bot_message=AsyncMock(),
        finalize_completed_work=AsyncMock(side_effect=lambda **kw: kw["work_result"]),
    )
    mgr = bt.BackgroundTaskManager(bg_bot)
    ctx = ToolContext(
        client=None,
        db=None,
        llm=SimpleNamespace(chat_complete=_chat_complete),
        memory=None,
        quotas=None,
        sender=SimpleNamespace(send_burst=bg_send),
        art=None,
        fish=None,
        sandbox=None,
        settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "x.db", default_chat_model="gpt-6.1-terra", default_reasoning_effort="medium"),
        chat={"chat_id": -1001, "enabled": 1},
        chat_id=-1001,
        msg_id=101,
        sender_id=1,
        sender_name="Embro",
        trigger_text="разбери айсберг",
        bg_turn_tools=[],
        bg_recent_snapshot="#101 Embro: разбери айсберг",
        bg_turn_findings=[{
            "tool": "chat_inspect_image",
            "args": '{"message_id": 553514}',
            "handle": "res#1",
            "content": "- Эмоция: Хитрость\n- Джемма\n- Сухой 33 и Оффтопщина",
            "full_len": 2500,
        }],
    )
    ctx.tool_results["res#1"] = "FULL_OCR_PAYLOAD"
    res = mgr.spawn(ctx, task="Разбери все уровни", focus="research")
    assert res["ok"] is True
    await asyncio.wait_for(mgr._jobs[res["job_id"]]._asyncio_task, timeout=5.0)
    assert seen_prompts and "УЖЕ СОБРАНО В ОСНОВНОМ ХОДЕ" in seen_prompts[0]
    assert "Эмоция: Хитрость" in seen_prompts[0]
    assert "res#1" in seen_prompts[0]
    assert seen_max_tokens[0] == bt.BG_MAX_OUTPUT_TOKENS


@pytest.mark.asyncio
async def test_chat_search_balanced_multi_query_preserves_rare_hits_and_shows_counts(tmp_path):
    """A 150-hit flood term ('сухого 33') must NOT drown out a 1-hit rare term ('demon bluff') in the same batch."""

    def _mk_msg(mid: int, text: str):
        return SimpleNamespace(
            id=mid,
            date=datetime.fromtimestamp(1770000000 + mid, timezone.utc),
            sender_id=10 + (mid % 5),
            sender=SimpleNamespace(first_name=f"U{mid % 5}", last_name="", username=f"u{mid % 5}"),
            raw_text=text,
            text=text,
            entities=None,
            media=None,
            reply_to=None,
            reply_to_msg_id=None,
            action=None,
        )

    all_msgs = (
        [_mk_msg(100000 + i, f"Я люблю Сухого 33 пост #{i}") for i in range(150)]
        + [_mk_msg(260245, "кстати там рекламировали demon bluff однажды")]
        + [_mk_msg(324249, "игра без американских ии на стриме")]
        + [_mk_msg(434473, "почему эмоцию хитрость никто не юзает?")]
    )

    class _FakeClient:
        async def iter_messages(self, chat_id, **kw):
            s = (kw.get("search") or "").lower()
            lim = int(kw.get("limit") or 100)
            cnt = 0
            for m in reversed(all_msgs):
                if not s or s in m.raw_text.lower():
                    yield m
                    cnt += 1
                    if cnt >= lim:
                        break

    class _FakeDB:
        async def search_messages(self, *a, **kw):
            return []

        async def get_recent_messages(self, *a, **kw):
            return []

    ctx = ToolContext(
        client=_FakeClient(),
        db=_FakeDB(),
        llm=None,
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "cs.db"),
        chat={"chat_id": -1002567687026, "username": "TosterScriptChat", "allow_tg_links": 1},
        chat_id=-1002567687026,
        msg_id=817470,
        sender_id=1,
        sender_name="Embro",
    )
    ex = ToolExecutor(ctx)
    # 11 queries passed -> first 10 run, 11th reported in dropped warning
    qs = [
        "сухого 33", "demon bluff", "без американских", "хитрость", "несуществующее_слово_1",
        "q6", "q7", "q8", "q9", "q10", "q11_overflow",
    ]
    out = await dispatch_chat_history_tool(
        ex,
        "chat_search",
        {"queries": qs, "deep": True, "limit": 20},
    )
    assert out is not None
    # Rare 1-hit terms MUST survive even though 'сухого 33' had 150 hits and limit=20!
    assert "#260245" in out and "demon bluff" in out
    assert "#324249" in out and "без американских" in out
    assert "#434473" in out and "хитрость" in out
    assert "🔎 По каждому запросу:" in out
    assert "«demon bluff»=1" in out
    assert "«несуществующее_слово_1»=0" in out
    assert "q11_overflow" in out


@pytest.mark.asyncio
async def test_historical_thread_mode_captures_deep_live_replies_and_author_answers(tmp_path):
    """mode='thread' on an old post (absent from SQLite) must scan beyond +6 messages to catch replies & author Q&A."""

    def _mk(mid: int, sender: str, text: str, reply_to: int | None = None):
        return SimpleNamespace(
            id=mid,
            date=datetime.fromtimestamp(1789000000 + mid, timezone.utc),
            sender_id=hash(sender) % 10000,
            sender=SimpleNamespace(first_name=sender, last_name="", username=""),
            raw_text=text,
            text=text,
            entities=None,
            media=None,
            reply_to=SimpleNamespace(reply_to_msg_id=reply_to, forum_topic=False) if reply_to else None,
            reply_to_msg_id=reply_to,
        )

    timeline = [
        _mk(553513, "Author", "Оцените айсберг"),
        _mk(553514, "Author", "Айсберг по Тостеру"),
        # 15 parallel noise messages between 553515..553529
        *[_mk(553515 + i, "Noise", f"оффтоп {i}") for i in range(15)],
        _mk(553530, "Strelok", "о конфликт с нейробункером", reply_to=553514),
        _mk(553531, "Author", "стрим нейробункера скинули в чат", reply_to=553530),
        _mk(553532, "Avele", "а сухой это кто"),
        _mk(553535, "Avele", "и что такое иван"),
        _mk(553537, "Author", "Бывший модер, создал оффтопщину", reply_to=553532),
        _mk(553540, "Author", "Тостер спалил папку Ivan на угадайке", reply_to=553535),
        _mk(553590, "RandomFar", "совсем чужой диалог далеко"),
    ]
    by_mid = {m.id: m for m in timeline}

    class _FakeClient:
        async def get_messages(self, chat_id, ids):
            return by_mid.get(int(ids))

        async def iter_messages(self, chat_id, **kw):
            lim = int(kw.get("limit") or 10)
            if kw.get("reverse"):
                min_id = int(kw.get("min_id") or 0)
                seq = [m for m in timeline if m.id > min_id][:lim]
            else:
                off_id = int(kw.get("offset_id") or 999999999)
                seq = [m for m in reversed(timeline) if m.id < off_id][:lim]
            for m in seq:
                yield m

    ctx = ToolContext(
        client=_FakeClient(),
        db=None,
        llm=None,
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "th.db"),
        chat={"chat_id": -1002567687026, "allow_tg_links": 1},
        chat_id=-1002567687026,
        msg_id=817470,
        sender_id=1,
        sender_name="Embro",
    )
    ex = ToolExecutor(ctx)
    rows = await ex._do_chat_read_context(553514, before=4, after=6, mode="thread")
    got_ids = {r["msg_id"] for r in rows}
    # Deep replies & author answers at +16..+26 MUST be captured!
    assert {553514, 553530, 553531, 553532, 553537, 553535, 553540} <= got_ids
    # Far unrelated parallel chatter past neighbor_a MUST be trimmed!
    assert 553590 not in got_ids


@pytest.mark.asyncio
async def test_chat_inspect_image_enforces_line_by_line_bullets_on_transcription(tmp_path):
    seen_prompt: list[str] = []

    class _FakeLLM:
        async def vision_describe(self, raw, **kw):
            seen_prompt.append(str(kw.get("prompt") or ""))
            return "- Эмоция: Хитрость\n- Джемма"

    ws = tmp_path / "ws"
    ws.mkdir()
    img = ws / "iceberg.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    class _FakeDB:
        async def get_setting(self, k, d=""):
            return d

    ctx = ToolContext(
        client=None,
        db=_FakeDB(),
        llm=_FakeLLM(),
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=SimpleNamespace(
            workspace_for=lambda cid, is_owner=False: ws,
            resolve_workspace_read=lambda cid, p, is_owner=False: (img, ws),
        ),
        settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "v.db", default_aux_model="gpt-6.1-terra"),
        chat={"chat_id": -1, "allow_nsfw": 0},
        chat_id=-1,
        msg_id=1,
        sender_id=1,
        sender_name="Embro",
    )
    ex = ToolExecutor(ctx)
    await ex._do_inspect_image("iceberg.png", question="Перепиши все надписи айсберга по уровням")
    assert seen_prompt
    assert "С НОВОЙ СТРОКИ отдельным маркером" in seen_prompt[0]
    assert "НИКОГДА не склеивай две отдельные подписи" in seen_prompt[0]


@pytest.mark.asyncio
async def test_toster_archive_multi_query_find_respects_limit_and_prevents_bloat(tmp_path):
    import sqlite3
    from slavik_bot.tool_domains import toster_archive as ta

    db_p = tmp_path / "toster.db"
    con = sqlite3.connect(db_p)
    con.executescript("""
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL,
                            channel_pos INT, stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INT);
        CREATE TABLE utterances(id INT PRIMARY KEY, video_id TEXT, start REAL, end REAL,
                                speaker TEXT, source TEXT, confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE passages(id INT PRIMARY KEY, video_id TEXT, start REAL, end REAL, speakers TEXT, text TEXT, vec BLOB);
    """)
    con.execute("INSERT INTO videos VALUES ('AAAAAAAAAAA','Выпуск 1','20260501',3600,0,'done','bubbles','[]',120)")
    for i in range(60):
        txt = f"Реплика {i} про яндекса и элитные гугловские сервера"
        con.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", (i + 1, "AAAAAAAAAAA", i * 5.0, i * 5.0 + 4.0, "Тостер", "bubble", 1.0, txt))
        con.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)", (txt, "Тостер", "AAAAAAAAAAA", i + 1))
    con.commit()
    con.close()

    ctx = SimpleNamespace(
        chat_id=-1002567687026,
        db=None,
        llm=None,
        settings=SimpleNamespace(toster_archive_db=str(db_p), toster_archive_chats="-1002567687026"),
    )
    res = await ta.exec_toster_archive(
        ctx,
        {"action": "find", "queries": ["яндекса", "элитные гугловские"], "limit": 20, "meaning": False},
    )
    assert res["ok"] is True
    assert len(res["totals"]) == 2
    assert res["totals"][0]["lines"] == 60
    # Explicit limit=20 across 2 queries must NOT force 40 rows per query anymore!
    assert len(res["by_query"][0]["rows"]) <= 12
    assert len(json.dumps(res, ensure_ascii=False)) <= 65000

