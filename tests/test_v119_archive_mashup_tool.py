"""toster_archive(action="mashup"): one call from text to a sent video (v11.9)."""
from __future__ import annotations

import asyncio
import json

from slavik_bot.tool_domains import archive_mashup as am
from slavik_bot.tool_domains.toster_archive import TOOL_SCHEMA
from slavik_bot.tools import ToolExecutor


def test_schema_offers_mashup_with_lines():
    f = TOOL_SCHEMA["function"]
    assert "mashup" in f["parameters"]["properties"]["action"]["enum"]
    assert "lines" in f["parameters"]["properties"] and "mashup:" in f["description"]
    assert not ToolExecutor.is_read_only_call("toster_archive", {"action": "mashup"})
    assert ToolExecutor.is_read_only_call("toster_archive", {"action": "words"})


def test_lines_from_query_and_limits():
    assert am._lines_from_args({"query": "привет чат", "speaker": "Гемини"}) == [{"speaker": "Гемини", "text": "привет чат"}]
    many = [{"speaker": "Тостер", "text": "х" * 200}] * 10
    assert len(am._lines_from_args({"lines": many})) == 3          # 600 chars at most
    assert am._lines_from_args({"lines": json.dumps([{"speaker": "Зая", "text": "я горячий"}])})[0]["speaker"] == "Зая"


def test_code_runs_the_whole_chain_and_reports(tmp_path):
    lines = [{"speaker": "Гемма", "text": "у нас будет свадьба"}]
    code = am.build_code(lines, dst=str(tmp_path / "m.mp4"), caption="", vertical=True)
    calls: list[str] = []

    def fetch_archive_words(lines, fresh=False):
        calls.append("fetch")
        assert lines[0]["speaker"] == "Гемма"
        return {"clips": [{"src": "/workspace/a.mp4", "word": "у нас будет"}], "words_total": 4, "from_archive": 3,
                "phrase_clips": ["у нас будет"], "voiced_by_tts": ["свадьба"], "elapsed_sec": 30.0}

    def build_sentence_mashup(clips, dst, **kw):
        calls.append("build")
        assert kw["width"] == 720 and kw["fade_out"] == 0.6 and kw["show_source_badge"]
        return {"ok": True}

    def verify_mashup(path, expected):
        calls.append("verify")
        assert expected == "у нас будет свадьба"
        return {"score": 1.0, "missing": [], "extra": []}

    def send_video(path, caption=""):
        calls.append("send")
        return {"ok": True}

    printed: list[str] = []
    exec(code, {"fetch_archive_words": fetch_archive_words, "build_sentence_mashup": build_sentence_mashup,
                "verify_mashup": verify_mashup, "send_video": send_video, "print": printed.append})
    assert calls == ["fetch", "build", "verify", "send"]
    rep = am.parse_report(printed[-1])
    assert rep["sent"] and rep["phrase_clips"] == ["у нас будет"] and rep["verify"]["score"] == 1.0
    assert (tmp_path / "m_clips.json").is_file()


def test_exec_reports_delivery_and_no_labels():
    class _Ex:
        async def execute(self, name, args):
            assert name == "python_repl" and "fetch_archive_words" in args["code"]
            return am.MARK + json.dumps({"built": True, "sent": True, "verify": {"score": 0.9}, "clips_json": "x.json"})

    rep = asyncio.run(am.exec_archive_mashup(_Ex(), {"lines": [{"speaker": "Дипсик", "text": "люблю Владу"}]}))
    assert rep["ok"] and "УЖЕ ОТПРАВЛЕНО" in rep["status"] and "Без пометок" in rep["answer_rule"]
    bad = asyncio.run(am.exec_archive_mashup(_Ex(), {"lines": [{"text": "без говорящего"}]}))
    assert not bad["ok"] and "speaker" in bad["error"]
