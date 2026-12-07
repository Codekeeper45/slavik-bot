"""Targeted v7.5 regression tests (Codex GPT-6.2-Astra Groups 1 & 2):
1. MemoryEngine dedicated WAL connection, record_verified_use clean rollback, vec_index memory_item tombstone guard, open_loop->local migration
2. memory_open(view='related') and panel graph.py cross-chat & quarantine isolation + RETURNING id
3. netguard.safe_get(return_redirect=True) + pinterest.fetch_pin('https://pin.it/...') redirect following
4. RefEngine prefer_canon=True (namespace, slug) dedup + per-call found_refs/<run_id>/ isolation
5. Owner /chat_workspace read via _read_ws_file + for_write=True isolation + sandbox_worker._RPC_LOCK concurrency
6. ArtPipeline drain/resume: no duplicate delivery, accurate persisted count, queue tail >5 preserved, allow_stickers=0 respected
"""
from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slavik_bot import sandbox_worker
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.netguard import SafeResponse, safe_get
from slavik_bot.panel.deps import PanelContext
from slavik_bot.panel.routers.graph import build_router as build_graph_router
from slavik_bot.pinterest import PinterestClient
from slavik_bot.ref_engine import RefEngine
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.tools import ToolContext, ToolExecutor


@pytest.mark.asyncio
async def test_1_memory_dedicated_conn_verified_use_vec_tombstone_and_open_loop(tmp_path: Path):
    db = Database(tmp_path / "m1.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        # v10.9: Single shared SQLite writer (`db.conn`) eliminates WAL cross-connection write-lock deadlocks,
        # while dedicated read-only WAL connection (`ro_conn`) isolates hot System-1 reads cleanly.
        assert eng.conn is db.conn
        assert eng.ro_conn is not db.conn
        assert eng.ro_conn in db._extra_conns

        cid = -1007501
        r = await eng.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=10,
            statement="У Алисы рыжий кот", provenance="self_asserted", authority_tier=3,
        )
        mid = int(r["id"])

        # Verified use duplicate must rollback cleanly (not leave open transaction)
        assert await eng.record_verified_use(turn_id="t1", item_version_id=mid) is True
        assert await eng.record_verified_use(turn_id="t1", item_version_id=mid) is False
        assert eng.conn.in_transaction is False

        # Active memory_item can be indexed in vec_index
        vid1 = await db.upsert_vec_item(
            chat_id=cid, thread_id=0, kind="memory_item", ref_id=mid,
            ts=time.time(), author="Славик", text="У Алисы рыжий кот", vec_blob=None, dim=0,
        )
        assert vid1 > 0

        # Once archived/erased, delayed vec indexing MUST NOT resurrect it!
        await eng.change_item(item_id=mid, op="archive", reason="test", expected_chat_id=cid)
        vid2 = await db.upsert_vec_item(
            chat_id=cid, thread_id=0, kind="memory_item", ref_id=mid,
            ts=time.time(), author="Славик", text="У Алисы рыжий кот", vec_blob=None, dim=0,
        )
        assert vid2 == 0

        # Legacy federated open_loop migrates to local on ensure_schema()
        ol = await eng.upsert_memory_item(
            chat_id=cid, family="atomic", kind="open_loop", subject_user_id=10,
            statement="Прислать презентацию", provenance="self_asserted", authority_tier=3, share_scope="federated",
        )
        eng._schema_ready = False
        await eng.ensure_schema()
        cur = await eng.conn.execute("SELECT share_scope FROM memory_items WHERE id = ?", (int(ol["id"]),))
        row = await cur.fetchone()
        assert row["share_scope"] == "local"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_2_memory_related_and_graph_router_isolation(tmp_path: Path):
    db = Database(tmp_path / "m2.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        chat_a, chat_b = -1007510, -1007520

        a1 = int((await eng.upsert_memory_item(chat_id=chat_a, family="atomic", kind="fact", statement="Факт чата А1")).get("id"))
        a2 = int((await eng.upsert_memory_item(chat_id=chat_a, family="atomic", kind="fact", statement="Факт чата А2")).get("id"))
        b_secret = int((await eng.upsert_memory_item(
            chat_id=chat_b, family="atomic", kind="fact", statement="СЕКРЕТ ЧАТА Б", share_scope="local"
        )).get("id"))
        a_quar = int((await eng.upsert_memory_item(chat_id=chat_a, family="atomic", kind="fact", statement="КАРАНТИН ЧАТА А")).get("id"))
        await eng.conn.execute("UPDATE memory_items SET status = 'quarantined' WHERE id = ?", (a_quar,))
        # Inject a cross-chat edge directly into memory_edges to simulate legacy/corrupt edge
        await eng.conn.execute(
            "INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at) "
            "VALUES(?, ?, ?, 'verified_relation', 'directed', 0.8, 'test', 1, 0, ?)",
            (chat_a, a1, b_secret, time.time()),
        )
        await eng.conn.commit()

        # memory_open(view='related') MUST NOT leak b_secret from chat_b!
        opened = await eng.memory_open(chat_id=chat_a, ref=f"M{a1}", view="related")
        assert opened["ok"] is True
        assert all(int(r["target_id"]) != b_secret for r in (opened.get("related") or []))

        # FastAPI graph router MUST NOT return cross-chat or quarantined nodes, and MUST return exact edge_id on conflict
        app = FastAPI()
        pctx = PanelContext(
            db=db,
            llm=SimpleNamespace(),
            bot=SimpleNamespace(memory_engine=eng),
            settings=Settings(db_path=tmp_path / "m2.db"),
            memory_engine=eng,
        )
        app.include_router(build_graph_router(pctx), prefix="/api/v2")
        client = TestClient(app)

        g_sec = client.get(f"/api/v2/chats/{chat_a}/neighborhood?ref={b_secret}")
        assert g_sec.status_code == 200
        assert g_sec.json()["nodes"] == []

        g_quar = client.get(f"/api/v2/chats/{chat_a}/neighborhood?ref={a_quar}")
        assert g_quar.status_code == 200
        assert g_quar.json()["nodes"] == []

        # Cross-chat / quarantined edge creation rejected with 404
        assert client.post("/api/v2/edges", json={"chat_id": chat_a, "src_version": a1, "dst_version": b_secret}).status_code == 404
        assert client.post("/api/v2/edges", json={"chat_id": chat_a, "src_version": a1, "dst_version": a_quar}).status_code == 404

        # Valid edge UPSERT returns exact ID even after another edge is inserted
        e1 = client.post("/api/v2/edges", json={"chat_id": chat_a, "src_version": a1, "dst_version": a2, "edge_type": "verified_relation"}).json()
        e2 = client.post("/api/v2/edges", json={"chat_id": chat_a, "src_version": a2, "dst_version": a1, "edge_type": "supports"}).json()
        e1_again = client.post("/api/v2/edges", json={"chat_id": chat_a, "src_version": a1, "dst_version": a2, "edge_type": "verified_relation"}).json()
        assert e1["edge_id"] != e2["edge_id"]
        assert e1_again["edge_id"] == e1["edge_id"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_3_pinterest_pin_it_redirect_uses_return_redirect():
    calls = []

    async def _fake_safe_get(url, **kw):
        calls.append((url, kw.get("return_redirect"), kw.get("max_redirects")))
        if "pin.it/" in url:
            return SafeResponse(
                url=url,
                status_code=302,
                headers={"location": "https://www.pinterest.com/pin/987654321/"},
                content=b"",
            )
        html = (
            '<html><head><meta property="og:title" content="Cyber Cat"/>'
            '<meta property="og:image" content="https://i.pinimg.com/736x/ab/cd/ef/abcdef123456.jpg"/></head></html>'
        ).encode("utf-8")
        return SafeResponse(url=url, status_code=200, headers={"content-type": "text/html"}, content=html)

    with patch("slavik_bot.pinterest.safe_get", side_effect=_fake_safe_get):
        res = await PinterestClient().fetch_pin("https://pin.it/short123")
    assert res.get("error") is None
    assert res["url"] == "https://www.pinterest.com/pin/987654321/"
    assert res["image_url"].startswith("https://i.pinimg.com/")
    assert calls[0][1] is True and calls[0][2] == 0


@pytest.mark.asyncio
async def test_4_prefer_canon_keeps_global_and_found_refs_run_id_isolation(tmp_path: Path):
    db = Database(tmp_path / "r4.db")
    await db.connect()
    try:
        await MemoryEngine(db).ensure_schema()
        ref = RefEngine(db, llm=SimpleNamespace())
        cid = -1007540
        await ref.upsert_visual_entity(
            chat_id=cid, name="Гемма", slug="gemma", namespace="community_oc",
            must_have="розовая хуманизация чата",
        )
        await ref.upsert_visual_entity(
            chat_id=0, name="Гемма", slug="gemma", namespace="public_canon",
            must_have="официальный логотип Google Gemma",
        )
        ent_local = await ref.resolve_visual_entity(cid, "гемма", prefer_canon=False)
        ent_canon = await ref.resolve_visual_entity(cid, "гемма", prefer_canon=True)
        assert ent_local and ent_local["namespace"] == "community_oc"
        assert ent_canon and ent_canon["namespace"] == "public_canon"

        # Two isolated run_id deep_visual_search exports do NOT wipe each other!
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 200, 120)).save(buf, format="JPEG")
        jpg = buf.getvalue()

        ws = tmp_path / "ws"
        ws.mkdir()
        # Fake finalists via mocked _judge_finalists
        ref._judge_finalists = AsyncMock(return_value=[{
            "tile": 1, "verdict": "EXACT_MATCH", "visible_text": "тест", "style_note": "ok",
        }])
        ref.llm = SimpleNamespace(vision_describe=AsyncMock(return_value='{"matches": [1]}'))
        r1 = await ref.deep_visual_search(
            client=None, chat_id=cid, query="кот", on_image_text="тест", media_kind="photo",
            workspace_dir=ws, run_id="s_run1",
            extra_media_candidates=[{"source_kind": "chat_photo", "msg_id": 11, "bytes": jpg, "caption": "кот"}],
        )
        r2 = await ref.deep_visual_search(
            client=None, chat_id=cid, query="пес", on_image_text="тест", media_kind="photo",
            workspace_dir=ws, run_id="s_run2",
            extra_media_candidates=[{"source_kind": "chat_photo", "msg_id": 22, "bytes": jpg, "caption": "пес"}],
        )
        assert r1["comparison_sheet_path"] == "/workspace/found_refs/s_run1/_comparison_sheet.jpg"
        assert r2["comparison_sheet_path"] == "/workspace/found_refs/s_run2/_comparison_sheet.jpg"
        assert (ws / "found_refs" / "s_run1" / "_comparison_sheet.jpg").is_file()
        assert (ws / "found_refs" / "s_run2" / "_comparison_sheet.jpg").is_file()
    finally:
        await db.close()


def test_5_owner_chat_workspace_read_write_and_worker_rpc_lock(tmp_path: Path):
    sb = SandboxManager(tmp_path, Path(__file__))
    cid = -1007550
    chat_ws = sb.workspace_for(cid, is_owner=False)
    owner_ws = sb.workspace_for(cid, is_owner=True)
    (chat_ws / "shared.txt").write_bytes(b"hello-from-chat")

    ctx = ToolContext(
        client=SimpleNamespace(), db=SimpleNamespace(), llm=SimpleNamespace(),
        memory=SimpleNamespace(), quotas=SimpleNamespace(), sender=SimpleNamespace(),
        art=SimpleNamespace(), fish=SimpleNamespace(), sandbox=sb,
        settings=Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1000000001, db_path=tmp_path / "s.db"),
        chat={"chat_id": cid}, chat_id=cid, msg_id=1, sender_id=1000000001, sender_name="Owner", is_owner_verified=True,
    )
    ex = ToolExecutor(ctx)

    # Owner CAN read /chat_workspace/shared.txt AND fallback shared.txt via _read_ws_file!
    fp1, data1 = ex._read_ws_file("/chat_workspace/shared.txt")
    fp2, data2 = ex._read_ws_file("shared.txt")
    assert data1 == b"hello-from-chat" and fp1.parent == chat_ws.resolve()
    assert data2 == b"hello-from-chat" and fp2.parent == chat_ws.resolve()

    # Write resolution with same name MUST stay inside owner_ws (never collide with chat_ws!)
    dest = sb.resolve_workspace_path(cid, "shared.txt", is_owner=True, for_write=True)
    assert dest.parent == owner_ws.resolve()
    with pytest.raises(ValueError):
        sb.resolve_workspace_path(cid, "/chat_workspace/shared.txt", is_owner=True, for_write=True)

    # Concurrent _rpc_call calls are serialized by _RPC_LOCK so responses never cross-steal!
    pending_lines: list[str] = []
    out_lock = threading.Lock()

    class _FakeIn:
        def readline(self):
            while True:
                with out_lock:
                    if pending_lines:
                        return pending_lines.pop(0)
                time.sleep(0.002)

    def _fake_send(obj):
        # Slight delay to trigger interleaving if _RPC_LOCK were missing
        time.sleep(0.01)
        resp = json.dumps({"type": "rpc_res", "req_id": obj["req_id"], "ok": True, "result": obj["args"]["v"]}) + "\n"
        with out_lock:
            pending_lines.append(resp)

    results = {}
    with patch.object(sandbox_worker, "_send", side_effect=_fake_send), patch.object(sandbox_worker, "PROTO_IN", _FakeIn()):
        def _worker(tag):
            results[tag] = sandbox_worker._rpc_call("echo", v=tag)

        t1 = threading.Thread(target=_worker, args=("A",))
        t2 = threading.Thread(target=_worker, args=("B",))
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
    assert results == {"A": "A", "B": "B"}


@pytest.mark.asyncio
async def test_6_art_drain_delivered_persisted_tail_and_allow_stickers(tmp_path: Path):
    db = Database(tmp_path / "a6.db")
    await db.connect()
    try:
        cid = -1007560
        await db.upsert_chat(cid, title="ArtEdge")
        await db.update_chat(cid, enabled=1, allow_art=1, allow_stickers=0)
        settings = Settings(telegram_api_id=1, telegram_api_hash="h", db_path=tmp_path / "a6.db")
        pipe = ArtPipeline(settings, db, SimpleNamespace(), SimpleNamespace())

        # 6a. Already-delivered job finishing post-send work during drain MUST NOT be persisted!
        async def _already_sent_job(**kw):
            kw["job"].delivered = True
            await asyncio.sleep(5.0)

        pipe._run_job = _already_sent_job
        pipe.spawn_background_art(
            client=SimpleNamespace(), chat={"chat_id": cid, "enabled": 1, "allow_art": 1},
            chat_id=cid, reply_to_msg_id=1, user_id=1, user_name="U", raw_request="Already delivered art",
        )
        await asyncio.sleep(0.02)
        res_d = await pipe.drain_active_jobs(timeout=0.02)
        assert res_d == {"drained": 0, "persisted": 0}
        assert await db.get_setting("pending_art_jobs", "") == ""

        # 6b. Failed set_setting returns persisted=0 (honest count)
        async def _undelivered_job(**kw):
            await asyncio.sleep(5.0)

        pipe._run_job = _undelivered_job
        pipe.spawn_background_art(
            client=SimpleNamespace(), chat={"chat_id": cid, "enabled": 1, "allow_art": 1},
            chat_id=cid, reply_to_msg_id=2, user_id=1, user_name="U", raw_request="Fail persist",
        )
        await asyncio.sleep(0.02)
        with patch.object(db, "set_setting", side_effect=RuntimeError("disk full")):
            res_fail = await pipe.drain_active_jobs(timeout=0.02)
        assert res_fail == {"drained": 0, "persisted": 0}

        # 6c. Resume with 6 jobs + 1 sticker_sheet (chat has allow_stickers=0):
        # sticker_sheet skipped, 5 arts resumed, 6th art preserved in pending_art_jobs!
        now = time.time()
        queued = [
            {"kind": "sticker_sheet", "created_at": now, "chat_id": cid, "raw_request": "Blocked sheet"},
            *[{"kind": "art", "created_at": now, "chat_id": cid, "raw_request": f"Art #{i}"} for i in range(1, 7)],
        ]
        await db.set_setting("pending_art_jobs", json.dumps(queued))

        pipe2 = ArtPipeline(settings, db, SimpleNamespace(), SimpleNamespace())
        resumed_reqs = []
        sheet_calls = []
        pipe2._run_job = AsyncMock(side_effect=lambda **kw: resumed_reqs.append(kw["job"].raw_request))
        pipe2._run_sticker_sheet_job = AsyncMock(side_effect=lambda **kw: sheet_calls.append(kw["job"].raw_request))

        cnt = await pipe2.resume_interrupted_jobs(SimpleNamespace())
        assert cnt == 5
        assert sheet_calls == []
        await pipe2.drain_active_jobs(timeout=1.0)
        assert resumed_reqs == [f"Art #{i}" for i in range(1, 6)]

        # 6th job is still safely queued for next pass (not silently dropped!)
        tail = json.loads(await db.get_setting("pending_art_jobs", "[]"))
        assert len(tail) == 1 and tail[0]["raw_request"] == "Art #6"
    finally:
        await db.close()
