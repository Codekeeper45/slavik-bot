"""v29.6 tests: Dedicated independent music studio quota (3 songs/user default) + songwriting_and_genres skill."""
from __future__ import annotations

import asyncio
import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot.commands import CommandHandler
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.music_studio import MusicStudio, TOOL_SCHEMA as MUSIC_TOOL_SCHEMA
from slavik_bot.quotas import DEFAULT_TIER_SPECS, QuotaManager, TIER_SPECS, normalize_tier_specs
from slavik_bot.tool_domains.primitives import exec_read_skill
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_real_mp3(tmp_path: Path, name: str = "sample.mp3", duration: float = 3.5) -> bytes:
    out = tmp_path / name
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-ar", "48000", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(out),
        ],
        check=True,
    )
    return out.read_bytes()


def test_tier_specs_music_mult_defaults_to_one_across_all_tiers():
    for tier, spec in DEFAULT_TIER_SPECS.items():
        assert spec["music_mult"] == 1, f"Tier {tier} must default music_mult=1 (decoupled from art_mult)"
    norm = normalize_tier_specs({"pro": {"art_mult": 9, "music_mult": 3}, "max": {"art_mult": 20}})
    assert norm["pro"]["art_mult"] == 9
    assert norm["pro"]["music_mult"] == 3
    assert norm["max"]["art_mult"] == 20
    assert norm["max"]["music_mult"] == 1


@pytest.mark.asyncio
async def test_independent_lyria_quota_one_song_per_user_and_refund_on_failure(tmp_path, monkeypatch):
    db_path = tmp_path / "slavik_music_quota.db"
    db = Database(db_path)
    await db.connect()
    try:
        owner_id = 1529155574
        qm = QuotaManager(db, owner_id)
        await qm.reset_tier_specs()

        cid = -100999296
        await db.upsert_chat(cid, "Lyria Quota Lab", "supergroup")
        await db.update_chat(cid, art_cooldown_sec=0, user_daily_art_limit=2)
        chat = await db.get_chat(cid)
        assert int(chat["user_daily_music_limit"]) == 3
        assert int(chat["daily_music_limit"]) == 0  # no chat-wide bottleneck blocking other users

        # Even MAX tier subscriber gets strictly 3 songs/day by default (completely decoupled from art_mult=15!)
        u_max = 1001
        u_free = 1002
        u_bonus = 1003
        await db.set_subscription(cid, u_max, "max", None, bonus_msg=50, bonus_art=10)
        await db.set_subscription(cid, u_bonus, "free", None, bonus_msg=0, bonus_art=0, bonus_music=1)

        # Exhausting msg & art quotas does NOT eat music quota, and vice versa
        for _ in range(2):
            q_art = await qm.check_and_consume(cid, u_free, kind="art")
            assert q_art.allowed is True
        q_art_deny = await qm.check_and_consume(cid, u_free, kind="art")
        assert q_art_deny.allowed is False

        # u_free STILL gets their 3 songs even with 0 arts left!
        for expected_rem in (2, 1, 0):
            q_mu = await qm.check_and_consume(cid, u_free, kind="music")
            assert q_mu.allowed is True
            assert q_mu.remaining_music == expected_rem
            assert q_mu.charged == "user"

        # 4th song for u_free is denied
        q_mu_deny = await qm.check_and_consume(cid, u_free, kind="music")
        assert q_mu_deny.allowed is False
        assert q_mu_deny.reason == "user_daily_music_limit"

        # u_max (art_mult=15, bonus_art=10) ALSO gets strictly 3 songs/day by default!
        for expected_rem in (2, 1, 0):
            q_max = await qm.check_and_consume(cid, u_max, kind="music")
            assert q_max.allowed is True and q_max.remaining_music == expected_rem
        q_max_deny = await qm.check_and_consume(cid, u_max, kind="music")
        assert q_max_deny.allowed is False and q_max_deny.reason == "user_daily_music_limit"

        # Concurrent race test on u_bonus (cap = 3 base + 1 bonus_music = 4): 6 parallel calls -> exactly 4 succeed!
        res_race = await asyncio.gather(*(qm.check_and_consume(cid, u_bonus, kind="music") for _ in range(6)))
        allowed_cnt = sum(1 for r in res_race if r.allowed)
        assert allowed_cnt == 4, f"Expected atomic cap=4, got {allowed_cnt}"

        # Refund returns 1 song slot cleanly
        charged_one = next(r for r in res_race if r.allowed)
        assert await qm.refund_music(cid, u_bonus, charged_one) is True
        rem_b, cap_b, _ = await qm.peek_music_remaining(cid, u_bonus)
        assert rem_b == 1 and cap_b == 4

        # Owner Embro stays unlimited unless limit_owner=1
        for _ in range(5):
            q_own = await qm.check_and_consume(cid, owner_id, kind="music")
            assert q_own.allowed is True

        # MusicStudio integration: failed Lyria API call MUST refund the user's song!
        u_fail = 1004
        mp3_ok = _make_real_mp3(tmp_path, "ok.mp3", duration=3.5)

        class _FakeStreamResp:
            def __init__(self, *, status: int = 200, audio_b: bytes = b"", err_text: str = ""):
                self.status_code = status
                self._err = err_text
                self._lines = [
                    "data: " + json.dumps({"choices": [{"delta": {"content": "# One Shot\n\n## Chorus\nОдин дубль"}}]}),
                    "data: " + json.dumps({"choices": [{"delta": {"audio": {"data": base64.b64encode(audio_b).decode()}}}]}),
                    "data: " + json.dumps({
                        "choices": [{"delta": {"reasoning_details": [{"type": "reasoning.encrypted", "data": "SIG1", "index": 0}]}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 100, "cost": 0.1},
                    }),
                    "data: [DONE]",
                ] if status == 200 else []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aread(self):
                return self._err.encode("utf-8")

            async def aiter_lines(self):
                for ln in self._lines:
                    yield ln

        queue = [
            _FakeStreamResp(status=500, err_text="upstream temporary error"),
            _FakeStreamResp(status=200, audio_b=mp3_ok),
            _FakeStreamResp(status=200, audio_b=mp3_ok),
            _FakeStreamResp(status=200, audio_b=mp3_ok),
        ]
        settings = Settings(db_path=db_path, openrouter_api_key="or-test", owner_id=owner_id)
        llm = LLMClient(settings)
        monkeypatch.setattr(llm._http, "stream", lambda *a, **kw: queue.pop(0))

        class _FakeSender:
            async def send_file_safe(self, *a, **kw):
                return 8801

        class _FakeClient:
            async def get_me(self):
                return SimpleNamespace(id=6783932220, username="slavik_sweet")

        studio = MusicStudio(settings, db, llm)
        tc = ToolContext(
            client=_FakeClient(), db=db, llm=llm, memory=None, quotas=qm, sender=_FakeSender(),
            art=None, fish=None, sandbox=None, settings=settings, music=studio,
            chat=chat, chat_id=cid, msg_id=50, sender_id=u_fail, sender_name="Алиса",
        )
        ex = ToolExecutor(tc)

        # Call 1 fails upstream -> refunded!
        err_out = await ex.execute("generate_music", {"action": "generate", "prompt": "1980s post-punk"})
        assert "Не удалось сгенерировать" in err_out
        rem_after_err, _, _ = await qm.peek_music_remaining(cid, u_fail)
        assert rem_after_err == 3, "Failed Lyria call must refund the user's song!"

        # Calls 2..4 succeed -> consume all 3 songs!
        for idx, exp_rem in enumerate((2, 1, 0), start=1):
            ok_out = json.loads(await ex.execute("generate_music", {"action": "generate", "prompt": f"1980s post-punk track {idx}"}))
            assert ok_out["ok"] is True
            assert ok_out["remaining_music_today"] == exp_rem

        # Call 5 is denied (3/3 used)
        deny_out = await ex.execute("generate_music", {"action": "generate", "prompt": "another song"})
        assert "ОТКАЗ" in deny_out and "3/3" in deny_out

        # Quota visibility across all formatters + check_my_quota + Web activity rows
        st_html = await qm.format_user_status(cid, u_fail, "Алиса")
        assert "Песни Lyria" in st_html and "3/3" in st_html
        st_plain = await ex.execute("check_my_quota", {})
        assert "Песни Lyria" in st_plain and "3/3" in st_plain
        hint = await qm.format_compact_quota_hint(cid, u_fail)
        assert "песни 3/3" in hint
        chat_sum = await qm.format_chat_budget_summary(cid)
        assert "Песни Lyria" in chat_sum
        chat_lim = await qm.format_chat_limits(cid)
        assert "Песни Lyria" in chat_lim
        act = await qm.get_chat_activity_rows(cid)
        alice_row = next(r for r in act["users"] if r["user_id"] == u_fail)
        assert alice_row["music_used"] == 3 and alice_row["music_available"] == 3 and alice_row["music_remaining"] == 0

        # Custom tier music_mult override works independently of art_mult
        await qm.save_tier_specs({**TIER_SPECS, "pro": {**TIER_SPECS["pro"], "music_mult": 3}})
        assert qm.compute_user_music_cap(chat, "pro", 0, False) == 9
        assert qm.compute_user_music_cap(chat, "free", 0, False) == 3
        await qm.reset_tier_specs()
    finally:
        await db.close()


def test_parse_limit_op_supports_music_commands():
    assert CommandHandler._parse_limit_op(["песня", "+", "1"]) == ("add_music", 1)
    assert CommandHandler._parse_limit_op(["песни", "=3"]) == ("set_music", 3)
    assert CommandHandler._parse_limit_op(["музыка", "-1"]) == ("add_music", -1)
    assert CommandHandler._parse_limit_op(["lyria", "+2"]) == ("add_music", 2)
    assert CommandHandler._parse_limit_op(["арт", "+2"]) == ("add_art", 2)
    assert CommandHandler._parse_limit_op(["=30"]) == ("set_msg", 30)


def test_songwriting_and_genres_skill_loads_cleanly_without_truncation():
    fp = Path("skills/songwriting_and_genres.md")
    raw = fp.read_text(encoding="utf-8")
    assert raw in exec_read_skill(name="songwriting_and_genres")
    out = exec_read_skill(names=["songwriting_and_genres", "lyria_music_studio"])
    assert "SKILL: songwriting_and_genres" in out
    assert "SKILL: lyria_music_studio" in out
    assert "Комедия на контрасте" in out
    assert "Чёрный список нейросетевых штампов" in out
    assert "Пятислойная формула" in out
    assert "Чеклист перед `generate_music`" in out  # confirms tail was NOT truncated!

    desc = MUSIC_TOOL_SCHEMA["function"]["description"]
    assert "songwriting_and_genres" in desc and "lyria_music_studio" in desc


def test_web_ui_sync_independent_music_quota():
    ui = Path("slavik_bot/web_ui.html").read_text(encoding="utf-8")
    assert "subBMU" in ui and "bonus_music" in ui
    assert "tmum_" in ui and "music_mult" in ui
    assert "cdmus_" in ui and "cudmus_" in ui
    assert "music_available" in ui
