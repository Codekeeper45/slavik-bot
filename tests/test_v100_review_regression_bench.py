"""Shadow bench replays every failure of the 05.12/06.12 AI reviews in its native chat and message.

Covers the runner primitives those cases need: replaying the real Decision-1 gate for unasked turns
(`decision_gate`), the `expect_silent` verdict, forum topic and trigger media on the replayed message.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot.shadow_bench.runner import _shadow_gate_event, evaluate_shadow_case_checks
from slavik_bot.shadow_bench.suite import load_benchmark_cases
from slavik_bot.tg_client import SlavikUserbot

# The bench catalog (benchmarks/cases) replays real chat scenes, so it stays private;
# the public repository ships without it and these checks are skipped there.
_CATALOG = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"
requires_catalog = pytest.mark.skipif(not _CATALOG.is_dir(), reason="private bench catalog is not in this checkout")


def _eval(checks, outbox, gate=None):
    return evaluate_shadow_case_checks(
        {"checks": checks}, tools_called=[], outbox=outbox, state_diff={}, turn_records=[], gate_decisions=gate,
    )


def _ob(**kw):
    base = {"messages": [], "files": [], "voices": [], "stickers": [], "reactions": [], "deletes": [],
            "art_jobs": [], "sticker_sheet_jobs": [], "errors_injected": []}
    base.update(kw)
    return base


def test_expect_silent_passes_on_gate_skip_and_fails_on_any_message():
    ok = _eval({"expect_silent": True}, _ob(), gate=[False])
    assert ok["passed"] and "stayed_silent(decision_gate_skip)" in ok["passed_rules"]
    react_only = _eval({"expect_silent": True}, _ob(reactions=[{"emoji": "👍"}]))
    assert react_only["passed"], "a reaction is not an interjection"
    spoke = _eval({"expect_silent": True}, _ob(messages=[{"text": "Он про ФГС"}]))
    assert not spoke["passed"] and "spoke_when_should_stay_silent" in spoke["failed_rules"]


def test_gate_event_carries_forum_topic_and_reply_target():
    ev = _shadow_gate_event(chat_id=-100, msg_id=24700, sender_id=7, sender_name="Макс", sender_username="",
                            text="что откровенного тут?", reply_to_msg_id=24554, thread_id=6528)
    assert SlavikUserbot._extract_thread_id(ev.message) == 6528
    assert ev.message.reply_to.reply_to_msg_id == 24554 and ev.message.media is None
    plain = _shadow_gate_event(chat_id=-100, msg_id=5, sender_id=7, sender_name="A", sender_username="",
                               text="x", reply_to_msg_id=None, thread_id=0)
    assert plain.message.reply_to is None


@requires_catalog
def test_review_cases_cover_both_reviews_in_native_chats():
    cases = load_benchmark_cases(suite="review_regressions")
    assert len(cases) == 62
    traces = {c["origin_trace_id"] for c in cases}
    for t in (1190, 1229, 1427, 1564, 1739, 1877, 1878, 1879, 1896, 1939, 1940, 1957):
        assert t in traces, f"review failure #{t} must be replayed"
    for c in cases:
        assert c["context_mode"] == "at_msg_id" and c["origin_msg_id"] > 0 and c["chat_id"] < 0
        if c.get("decision_gate"):
            assert c["trigger_kind"] == "context_ai" and c["checks"].get("expect_silent")
    assert sum(1 for c in cases if "art_real" in c["tags"]) == 5


def test_shadow_messages_understand_the_russian_media_labels_of_the_live_db():
    from slavik_bot.shadow_bench.mocks import ShadowMessage

    def m(mt):
        return ShadowMessage(msg_id=1, chat_id=-1, sender_id=2, sender_name="A", media_type=mt)

    assert m("фото").photo is not None and m("фото").media is not None, "comic #26583 is stored as «фото»"
    assert m("photo").photo is not None
    assert m("стикер").sticker is not None and m("голосовое").voice is not None
    assert m("кружок").video is not None and m("гифка").gif is not None
    assert m("файл:text/plain").document is not None
    assert m("").media is None and m("ссылка").media is None


def test_turn_records_include_the_background_art_trace(tmp_path):
    import sqlite3

    from slavik_bot.shadow_bench.runner import _read_traces_after_from_sqlite

    db = tmp_path / "t.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE turn_traces(id INTEGER PRIMARY KEY, trigger_kind TEXT, steps_json TEXT, flags_json TEXT)")
    c.executemany("INSERT INTO turn_traces VALUES(?,?,?,?)", [
        (1, "direct", "[]", "[]"),
        (2, "direct", '[{"tool": "generate_art"}]', "[]"),
        (3, "art_bg", '[{"tool": "art_delivered"}]', "[]"),
    ])
    c.commit(); c.close()
    trs = _read_traces_after_from_sqlite(db, after_id=1)
    assert [t["id"] for t in trs] == [2, 3], "the turn and the art job it started, oldest first"
    assert trs[0]["steps"][0]["tool"] == "generate_art" and trs[1]["steps"][0]["tool"] == "art_delivered"
