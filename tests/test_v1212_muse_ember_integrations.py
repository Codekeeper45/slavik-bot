"""v12.1.2 tests: Meta Muse Ember 1.1 multimodal integrations (OCR, PDF, STT fallback, mashup QA, auto_gallery, sandbox)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_ocr_image_routes_muse_ember_minimal_and_respects_nsfw_and_none(tmp_path):
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    s = Settings(
        db_path=tmp_path / "s.db",
        opencode_go_api_key="",
        openrouter_api_key="or-key",
        default_aux_model="opencode-go/gpt-6.1-terra",
    )
    llm = LLMClient(s)
    calls: list[dict] = []

    async def _fake_vision(img_b, **kw):
        calls.append(kw)
        if kw.get("hint_mode") == "none":
            return "NONE"
        return "ПРИВЕТ МИР\n42" if not kw.get("allow_nsfw") else "NSFW TEXT"

    llm.vision_describe = _fake_vision  # type: ignore[method-assign]

    # 1. SFW chat -> Meta Muse Ember 1.1 primary + minimal reasoning + vision_ocr session key
    out = await llm.ocr_image(b"\xff\xd8\xff" + b"0" * 120, mime_type="image/jpeg", hint="заголовок")
    assert out == "ПРИВЕТ МИР\n42"
    assert calls[-1]["model"] == "openrouter/meta/muse-ember-1.1"
    assert calls[-1]["reasoning_effort"] == "minimal"
    assert calls[-1]["session_key"] == "vision_ocr"
    assert "opencode-go/gpt-6.1-terra" in calls[-1]["fallback_models"]
    assert "заголовок" in calls[-1]["prompt"]

    # 2. NSFW chat -> NEVER route to moderated meta/muse-ember; stay on non-moderated vision model
    out_nsfw = await llm.ocr_image(b"\xff\xd8\xff" + b"0" * 120, allow_nsfw=True, fallback_model="opencode-go/gpt-6.1-terra")
    assert out_nsfw == "NSFW TEXT"
    assert calls[-1]["model"] == "opencode-go/gpt-6.1-terra"
    assert calls[-1]["allow_nsfw"] is True

    # 3. "NONE" / "текста нет" boilerplate normalizes cleanly to empty string
    async def _fake_none(img_b, **kw):
        return "Текста нет."

    llm.vision_describe = _fake_none  # type: ignore[method-assign]
    assert await llm.ocr_image(b"\xff\xd8\xff" + b"0" * 120) == ""
    await llm.close()


@pytest.mark.asyncio
async def test_describe_file_native_pdf_payload_and_429_paid_fallback(tmp_path):
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    s = Settings(db_path=tmp_path / "s.db", opencode_go_api_key="", openrouter_api_key="or-key")
    llm = LLMClient(s)
    usage: list[dict] = []
    llm.set_usage_callback(lambda r: usage.append(r))
    sent_bodies: list[dict] = []

    class _Resp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data
            self.text = json.dumps(data)

        def json(self):
            return self._data

    async def _fake_post(url, **kw):
        body = kw.get("json") or {}
        sent_bodies.append(body)
        if body.get("model") == "meta/muse-ember-1.1":
            return _Resp(429, {"error": {"code": 429, "message": "rate limit"}})
        return _Resp(200, {
            "choices": [{"message": {"content": "Отчёт за 2026 год: выручка +42%"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 320, "completion_tokens": 24},
        })

    llm._http.post = _fake_post  # type: ignore[method-assign]
    pdf_raw = b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n" + b"0" * 64
    res = await llm.describe_file(pdf_raw, filename="Отчёт 2026.pdf", prompt="Вытащи ключевую цифру.")
    assert res["ok"] is True
    assert res["engine"] == "openrouter/meta/muse-ember"
    assert "+42%" in res["text"]
    assert len(sent_bodies) == 2
    assert sent_bodies[0]["model"] == "meta/muse-ember-1.1"
    assert sent_bodies[1]["model"] == "meta/muse-ember"
    assert sent_bodies[0]["reasoning"] == {"effort": "low"}
    parts = sent_bodies[0]["messages"][0]["content"]
    file_part = next(p for p in parts if p.get("type") == "file")
    assert file_part["file"]["file_data"].startswith("data:application/pdf;base64,")
    assert any(u.get("subsystem") == "document_vision" and u.get("ok") for u in usage)

    # Size guard rejects oversized payloads without hitting network
    too_big = await llm.describe_file(b"x" * (2 * 1024 * 1024), max_mb=1.0)
    assert too_big["ok"] is False and "большой" in too_big["error"]
    await llm.close()


@pytest.mark.asyncio
async def test_muse_ember_stt_fallback_in_transcribe_audio_and_hear_clip(tmp_path):
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    s = Settings(
        db_path=tmp_path / "s.db",
        google_genai_api_keys=("g-key",),
        openrouter_api_key="or-key",
        default_audio_model="gemini-2.5-flash",
    )
    llm = LLMClient(s)
    llm._audio_proxy_cooldown_until = time.monotonic() + 300.0
    chat_models_tried: list[str] = []

    class _Resp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data
            self.text = json.dumps(data)

        def json(self):
            return self._data

    async def _fake_post(url, **kw):
        if "generativelanguage.googleapis.com" in url:
            return _Resp(429, {"error": "quota"})
        if "/audio/transcriptions" in url:
            return _Resp(429, {"error": "stt limit"})
        if "/chat/completions" in url:
            body = kw.get("json") or {}
            mdl = body.get("model", "")
            chat_models_tried.append(mdl)
            if mdl == "meta/muse-ember-1.1":
                return _Resp(429, {"error": {"code": 429}})
            assert body.get("reasoning") == {"effort": "minimal"}
            aud_part = next(p for p in body["messages"][0]["content"] if p.get("type") == "input_audio")
            assert aud_part["input_audio"]["format"] == "wav"
            return _Resp(200, {
                "choices": [{"message": {"content": "Паштет готов к выходу"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 110, "completion_tokens": 12},
            })
        raise AssertionError(f"Unexpected URL: {url}")

    llm._http.post = _fake_post  # type: ignore[method-assign]
    wav_raw = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 600
    t1 = await llm.transcribe_audio(wav_raw, mime_type="audio/wav")
    assert t1 == "Паштет готов к выходу"
    assert chat_models_tried == ["meta/muse-ember-1.1", "meta/muse-ember"]

    chat_models_tried.clear()
    t2 = await llm.hear_clip(wav_raw, "Что сказано?")
    assert t2 == "Паштет готов к выходу"
    assert "meta/muse-ember" in chat_models_tried
    await llm.close()


def test_verify_mashup_speakers_routes_muse_ember_unless_overridden(tmp_path):
    from slavik_bot.tool_domains import archive_mashup as am

    mp4 = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x224466:s=1280x720:r=30:d=0.4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(mp4),
        ],
        check=True,
    )
    clips = [{"kind": "archive", "src": "/workspace/clip.mp4", "speaker": "Гемини", "word": "тест", "video_id": "v1", "cut": [1.0, 2.0]}]
    captured: list[dict] = []

    class _CapLLM:
        async def vision_describe(self, data: bytes, **kw):
            captured.append(kw)
            return '{"seen": {"1": "Гемини"}, "bad": []}'

    # 1. With OpenRouter key and no override -> routes through Meta Muse Ember free -> paid -> base
    res = asyncio.run(
        am.verify_mashup_speakers_async(
            clips,
            read_ws_file=lambda p, max_bytes=0: (mp4, b""),
            llm=_CapLLM(),
            db=None,
            chat={},
            settings=SimpleNamespace(default_aux_model="fake-vis", openrouter_api_key="or-k"),
        )
    )
    assert res["ok"] is True and res["bad_indices"] == []
    assert captured[-1]["model"] == "openrouter/meta/muse-ember-1.1"
    assert "openrouter/meta/muse-ember" in captured[-1]["fallback_models"]
    assert "fake-vis" in captured[-1]["fallback_models"]
    assert captured[-1]["reasoning_effort"] == "minimal"

    # 2. Explicit per-chat override stays strictly honored
    captured.clear()
    asyncio.run(
        am.verify_mashup_speakers_async(
            clips,
            read_ws_file=lambda p, max_bytes=0: (mp4, b""),
            llm=_CapLLM(),
            db=None,
            chat={"vision_model_override": "custom-vis"},
            settings=SimpleNamespace(default_aux_model="fake-vis", openrouter_api_key="or-k"),
        )
    )
    assert captured[-1]["model"] == "custom-vis"
    assert "fallback_models" not in captured[-1]


@pytest.mark.asyncio
async def test_ref_engine_index_media_record_vlm_ocr_fallback_on_stylized_text(tmp_path, monkeypatch):
    from slavik_bot import ref_engine as re_mod
    from slavik_bot.db import Database
    from slavik_bot.memory_engine import MemoryEngine

    db = Database(tmp_path / "r.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()

    async def _empty_tess(raw):
        return ""

    monkeypatch.setattr(re_mod, "extract_ocr_text_local", _empty_tess)

    ocr_calls: list[bool] = []

    class _FakeLLM:
        settings = SimpleNamespace(openrouter_api_key="or-k")

        async def ocr_image(self, raw, **kw):
            ocr_calls.append(bool(kw.get("allow_nsfw")))
            return "ПАШТЕТ 3000"

    reng = re_mod.RefEngine(db, llm=_FakeLLM(), memory_engine=eng)
    # Stylized sticker text missed by Tesseract -> rescued by VLM OCR and FTS-searchable!
    rec = await reng.index_media_record(
        chat_id=-1001,
        source_kind="vault",
        source_ref="77",
        media_kind="стикер",
        visual_desc="Кот в очках с мемной надписью",
        img_bytes=b"\x89PNG" + b"0" * 120,
        allow_nsfw=False,
    )
    assert rec["ocr_text"] == "ПАШТЕТ 3000"
    assert len(ocr_calls) == 1
    found = await reng.search_media_by_field(chat_id=-1001, query="паштет", field="ocr_text")
    assert found and found[0]["source_ref"] == "77"

    # In NSFW chat, VLM OCR must NOT be invoked
    ocr_calls.clear()
    rec_nsfw = await reng.index_media_record(
        chat_id=-1002,
        source_kind="vault",
        source_ref="88",
        media_kind="стикер",
        visual_desc="Стикер с надписью",
        img_bytes=b"\x89PNG" + b"0" * 120,
        allow_nsfw=True,
    )
    assert rec_nsfw["ocr_text"] == ""
    assert ocr_calls == []
    await db.close()


@pytest.mark.asyncio
async def test_read_attachment_and_digest_link_scanned_pdf_native_fallback(tmp_path, monkeypatch):
    from slavik_bot import link_digest as ld
    from slavik_bot.tool_domains import primitives as prim

    # 1. read_attachment falls back to ctx.llm.describe_file when local PDF parser returns no text body
    monkeypatch.setattr(prim, "parse_attachment_bytes", lambda raw, fn, mime, lim: "📎 Файл: `scan.pdf` (12 КБ)\nPDF: 2 стр.")

    class _FakeMsg:
        id = 55
        photo = None
        media = SimpleNamespace(
            document=SimpleNamespace(
                mime_type="application/pdf",
                size=12000,
                attributes=[SimpleNamespace(file_name="scan.pdf")],
            )
        )

    class _FakeClient:
        async def get_messages(self, cid, ids=None):
            return _FakeMsg()

        async def download_media(self, m, file=bytes):
            return b"%PDF-1.4\n" + b"0" * 200

    class _FakeLLM:
        settings = SimpleNamespace(openrouter_api_key="or-k", default_aux_model="aux")

        async def describe_file(self, raw, **kw):
            return {"ok": True, "text": "Скан договора №99 от 2026 года на сумму 500 000 тенге.", "engine": "openrouter/meta/muse-ember-1.1:free"}

        async def chat_complete(self, messages, **kw):
            assert "500 000 тенге" in messages[0]["content"]
            return {"content": "• Тезис 1: Договор №99 на 500 000 тенге.\nВердикт: важно."}

    ctx = SimpleNamespace(chat_id=-100, reply_to_id=0, client=_FakeClient(), verified_msg_ids=set(), llm=_FakeLLM())
    out_att = await prim.exec_inspect_attachment(ctx, message_id=55)
    assert "Нативный PDF-анализ" in out_att and "500 000 тенге" in out_att

    # 2. digest_link falls back to llm.describe_file on scanned PDF URLs
    async def _fake_fetch(url, tavily_api_key=""):
        return {
            "kind": "pdf",
            "url": url,
            "title": "scan_report.pdf",
            "meta": "PDF, 3 стр., 42 КБ",
            "text": "",
            "has_source_text": False,
            "raw_bytes": b"%PDF-1.4\n" + b"1" * 300,
        }

    monkeypatch.setattr(ld, "fetch_link_content", _fake_fetch)
    out_dig = await ld.digest_link(_FakeLLM(), "https://example.com/scan_report.pdf")
    assert "500 000 тенге" in out_dig and "похоже на скан" not in out_dig


@pytest.mark.asyncio
async def test_sandbox_rpc_ocr_vlm_and_inspect_pdf_and_worker_exports(tmp_path):
    from slavik_bot import sandbox_video_helpers as svh
    from slavik_bot import sandbox_worker as sw
    from slavik_bot.tool_domains.sandbox_bridge import SandboxBridgeMixin

    img_f = tmp_path / "meme.png"
    img_f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 120)
    pdf_f = tmp_path / "doc.pdf"
    pdf_f.write_bytes(b"%PDF-1.4\n" + b"0" * 120)

    class _FakeDB:
        async def get_setting(self, k, default=""):
            return default

    class _FakeLLM:
        async def ocr_image(self, raw, **kw):
            return f"OCR:{kw.get('mime_type')}:{kw.get('hint')}:nsfw={kw.get('allow_nsfw')}"

        async def describe_file(self, raw, **kw):
            return {"ok": True, "text": f"PDF:{kw.get('filename')}:{kw.get('prompt')}", "engine": "openrouter/meta/muse-ember-1.1:free"}

    class _Harness(SandboxBridgeMixin):
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat_id=-100,
                is_owner=True,
                chat={"allow_nsfw": 0},
                db=_FakeDB(),
                llm=_FakeLLM(),
                client=None,
                verified_msg_ids=set(),
                settings=SimpleNamespace(default_aux_model="aux"),
            )

        def _consume_rpc_budget(self, *a, **kw):
            pass

        def _read_ws_file(self, p: str, max_bytes: int = 0):
            fp = tmp_path / Path(p).name
            return fp, fp.read_bytes()

    h = _Harness()
    o_res = await h._sandbox_rpc("ocr_vlm", {"target": "/workspace/meme.png", "hint": "нижняя строка"})
    assert o_res == "OCR:image/png:нижняя строка:nsfw=False"
    p_res = await h._sandbox_rpc("inspect_pdf", {"target": "/workspace/doc.pdf", "question": "Итого?"})
    assert p_res == "PDF:doc.pdf:Итого?"

    # Sandbox mixin exposes both methods and sandbox_worker registers them as protected SDK functions
    assert hasattr(svh.SandboxVideoHelpersMixin, "ocr_vlm")
    assert hasattr(svh.SandboxVideoHelpersMixin, "inspect_pdf")
    sw_src = Path(sw.__file__).read_text(encoding="utf-8")
    assert '"ocr_vlm", "inspect_pdf"' in sw_src
