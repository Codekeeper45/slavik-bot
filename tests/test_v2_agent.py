from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from slavik_bot.config import settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.living_engine import LivingEngine
from slavik_bot.persona import SLAVIK_DEEP_PROMPT
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import _is_ssrf_blocked
from slavik_bot.typos import maybe_inject_human_typo
from slavik_bot.web_panel import create_app


async def main():
    # 1. Privacy guard on updated SLAVIK_DEEP_PROMPT
    low_p = SLAVIK_DEEP_PROMPT.lower()
    for forbidden in ("ворзел", "буча", "мариупол", "киев", "общаг", "интисар", "васил", "психиатр", "надув", "груш", "стопы"):
        assert forbidden not in low_p, f"Privacy leak: {forbidden}"
    assert "python_repl" in low_p and "save_chat_media" in low_p
    print("[PASS] Privacy guard + agentic prompt directives")

    # 2. SSRF guard tests
    for bad in ("http://127.0.0.1:8317/v1/models", "http://127.0.0.1:8790/", "http://localhost/x", "http://169.254.169.254/", "file:///etc/passwd"):
        assert _is_ssrf_blocked(bad), f"SSRF guard failed to block {bad}"
    assert not _is_ssrf_blocked("https://example.com/page")
    print("[PASS] SSRF URL guard")

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        db = Database(td_path / "test_v2.db")
        await db.connect()

        # Media vault DB CRUD
        mv_id = await db.save_media_item(
            chat_id=-1001, source_msg_id=55, media_kind="photo",
            title="Кот программист", tags="кот,мем,код", note="кидать когда баг",
            vision_desc="Рыжий кот за ноутбуком", file_path="/tmp/fake.jpg",
            mime_type="image/jpeg", added_by=1000000001,
        )
        assert mv_id > 0
        hits = await db.search_media_vault("программист")
        assert len(hits) == 1 and hits[0]["id"] == mv_id
        print("[PASS] Media Vault SQLite CRUD + search")

        # Persistent Docker IPython Sandbox Security + Persistence + Matplotlib + RPC tests
        worker_script = Path(__file__).resolve().parent.parent / "slavik_bot" / "sandbox_worker.py"
        sbx = SandboxManager(td_path, worker_script)

        # Path traversal guard
        try:
            sbx.resolve_workspace_path(-999, "../../.env")
            raise AssertionError("Path traversal should have raised ValueError")
        except ValueError:
            pass
        print("[PASS] Workspace path-traversal guard")

        rpc_log: list[tuple[str, dict]] = []

        async def mock_rpc(method: str, args: dict):
            rpc_log.append((method, args))
            if method == "web_search":
                return {"answer": "Mock search OK", "results": [{"title": "Test", "url": "https://example.com"}]}
            if method == "remember_user":
                return {"ok": True, "saved": args}
            return {"ok": True, "method": method}

        try:
            # Security isolation test inside real Docker container
            sec_code = """
import os, socket
env_str = str(dict(os.environ))
assert "OPENCODE" not in env_str and "TELEGRAM" not in env_str and "CLIPROXY" not in env_str and "TAVILY" not in env_str
host_secret_visible = os.path.exists("/home/slavik/projects/slavik_bot/.env")
readonly_ok = False
try:
    open("/app/sandbox_worker.py", "a").write("x")
except Exception:
    readonly_ok = True
net_blocked = False
try:
    socket.create_connection(("1.1.1.1", 80), timeout=1.5)
except Exception:
    net_blocked = True
print(f"SEC_OK host_secret={host_secret_visible} readonly={readonly_ok} net_blocked={net_blocked}")
assert not host_secret_visible and readonly_ok and net_blocked
"""
            r_sec = await sbx.execute(chat_id=-999, code=sec_code, context={"chat_id": -999, "sender_name": "Owner"}, rpc_handler=mock_rpc)
            assert r_sec["ok"] and "SEC_OK" in r_sec["stdout"], f"Security test failed: {r_sec}"
            print("[PASS] Docker Sandbox isolation (zero secrets, read-only rootfs, --network=none):", r_sec["stdout"].strip())

            # Unharnessed persistence test across 2 separate turns
            r1 = await sbx.execute(
                chat_id=-999,
                code="import numpy as np\nsecret_val = 21 * 2\narr = np.array([1, 2, 3, 4])\nprint('TURN1:', secret_val)",
                context={"chat_id": -999, "sender_name": "Owner"},
                rpc_handler=mock_rpc,
            )
            assert r1["ok"] and "TURN1: 42" in r1["stdout"], r1
            r2 = await sbx.execute(
                chat_id=-999,
                code="print('TURN2:', secret_val + int(arr.sum()), 'SENDER:', SENDER_NAME)",
                context={"chat_id": -999, "sender_name": "Owner"},
                rpc_handler=mock_rpc,
            )
            assert r2["ok"] and "TURN2: 52 SENDER: Owner" in r2["stdout"], r2
            print("[PASS] Persistent IPython state across turns:", r2["stdout"].strip(), "vars=", r2["vars"])

            # Matplotlib + Pillow + RPC bridge inside --network=none container!
            r3 = await sbx.execute(
                chat_id=-999,
                code="""
import matplotlib.pyplot as plt
from PIL import Image
plt.figure(figsize=(4, 2.5))
plt.plot([1, 2, 3, 4], [10, 25, 18, 42], marker='o')
plt.title('Slavik Unharnessed Test')
plt.tight_layout()
plt.savefig('/workspace/test_chart.png', dpi=120)
plt.close()
im = Image.open('/workspace/test_chart.png')
sr = web_search('Python 3.14')
mem = remember_user('Owner', 'тестирует Unharnessed песочницу')
print('CHART_SIZE:', im.size, 'RPC_SEARCH:', sr['answer'], 'RPC_MEM:', mem['ok'])
""",
                context={"chat_id": -999, "sender_name": "Owner"},
                rpc_handler=mock_rpc,
            )
            assert r3["ok"] and "RPC_SEARCH: Mock search OK" in r3["stdout"], r3
            chart_host = sbx.resolve_workspace_path(-999, "/workspace/test_chart.png")
            assert chart_host.is_file() and chart_host.stat().st_size > 4000
            print(f"[PASS] Matplotlib + Pillow + Capability RPC inside locked container ({chart_host.stat().st_size} bytes PNG)")

            # Timeout recovery test
            r_to = await sbx.execute(
                chat_id=-999,
                code="while True: pass",
                context={"chat_id": -999},
                rpc_handler=mock_rpc,
                timeout_sec=2.5,
            )
            assert not r_to["ok"] and "timed out" in r_to["stderr"].lower(), r_to
            r_rec = await sbx.execute(
                chat_id=-999,
                code="print('RECOVERED_OK')",
                context={"chat_id": -999},
                rpc_handler=mock_rpc,
            )
            assert r_rec["ok"] and "RECOVERED_OK" in r_rec["stdout"], r_rec
            print("[PASS] Runaway loop killed on timeout + clean container recovery")

            # FastAPI v2 endpoints check
            llm = LLMClient(settings)
            bot = SlavikUserbot(settings, db, llm)
            await bot.bootstrap_defaults()
            app = create_app(settings, db, llm, bot)
            tc = TestClient(app)
            hdrs = {"Authorization": f"Bearer {settings.web_panel_token}"}
            assert tc.get("/api/media_vault", headers=hdrs).status_code == 200
            assert tc.get("/api/sandbox/sessions", headers=hdrs).status_code == 200
            r_st = tc.get("/api/status", headers=hdrs).json()
            assert "sandbox_sessions" in r_st and "media_vault_count" in r_st["stats"]
            assert "daily_life" in r_st and "agenda" in r_st
            print("[PASS] Web Panel v2 API (/api/media_vault, /api/sandbox/sessions, daily_life, agenda)")

            # Living Engine (girl-agent inspired): typos guard, Memory Palace, attitude, agenda
            assert maybe_inject_human_typo("```python\nprint(1)\n```", chance=1.0) == "```python\nprint(1)\n```"
            assert maybe_inject_human_typo("смотри https://girl-agent.com/", chance=1.0) == "смотри https://girl-agent.com/"
            changed = any(maybe_inject_human_typo("по факту всё работает отлично", chance=1.0) != "по факту всё работает отлично" for _ in range(5))
            assert changed, "Typo injector should mutate casual Russian text at chance=1.0"
            liv = LivingEngine(db, llm, td_path, settings.default_aux_model)
            me = bot.memory_engine
            await me.upsert_memory_item(chat_id=-1001, family="atomic", kind="open_loop", statement="Owner вечером тестит новый билд бота", associative_cues=["owner", "билд", "бот"], salience=9)
            await me.upsert_memory_item(chat_id=-1001, family="culture", kind="meme", statement="Шутка про GTX 1050 и нейронки", associative_cues=["gtx", "видеокарта", "мем"], salience=7)
            s1 = await me.recall_system1(chat_id=-1001, query="как там билд и видеокарта?")
            assert (len(s1.facts_situations) + len(s1.open_loops)) >= 1, f"Expected recalled items, got {s1}"
            await me.nudge_portrait(chat_id=-1001, user_id=4242, display_name="TestUser", trust_delta=3, friction_delta=0)
            cat, rd, ad = liv.classify_reaction("🔥")
            assert cat == "positive" and rd > 0
            aid = await db.create_agenda_item(-1001, "Owner", "спросить как прошёл тест", 1.0)
            due = await db.list_due_agenda(10.0)
            assert any(x["id"] == aid for x in due)
            print("[PASS] Living Engine (girl-agent): ЙЦУКЕН typos, Memory 3.0 recall, reactions, agenda")

            await llm.close()
        finally:
            await sbx.stop_all()
            await db.close()

    print("ALL V2 AGENT & SANDBOX TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
