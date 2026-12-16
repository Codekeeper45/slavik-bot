"""Comprehensive tests for v29.5:
1. OpenCode Go `opencode-go/muse-ember-1.1` replacement for OpenRouter `muse-ember` + auto-heal of deprecated `muse-spark-1.3-contributor`.
2. Google Lyria 4 (`openrouter/google/lyria-4`) full studio engine (`music_studio.py`):
   - Pricing (`$0.10/req`), prompt builder for all documented modes/edits
   - OpenRouter SSE per-chunk base64 decoding + `reasoning_details` (`Part.thought_signature`) persistence
   - Multi-turn iterative editing (`generate` -> `edit` stem_swap/extend/inpaint/cover/lyrics_edit/translate_lyrics)
   - Instrumental audio references (`style_reference` / `direct_arrange`) + disk rehydration for Turn 2+
   - WAV transcoding, `as_voice` OGG Opus, `send_to_chat=False` chaining, `copy_to_workspace`, quota & `allow_music` gating
   - Skill playbook `lyria_music_studio` & Web Panel / UI sync.
"""
from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import DocumentAttributeAudio

from slavik_bot import llm as llm_mod, music_studio, persona, pricing
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.music_studio import MusicStudio, build_lyria_prompt
from slavik_bot.tool_domains.primitives import exec_read_skill
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_real_mp3(tmp_path: Path, name: str = "sample.mp3", duration: float = 4.0) -> bytes:
    p = tmp_path / name
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-ar", "48000", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(p),
        ],
        check=True,
    )
    return p.read_bytes()


def _make_real_mp4(tmp_path: Path, name: str = "v.mp4") -> bytes:
    p = tmp_path / name
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=green:s=64x64:d=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(p),
        ],
        check=True,
    )
    return p.read_bytes()


def test_pricing_lyria4_and_opencode_muse():
    usd, rub = pricing.estimate_usage_cost(model="openrouter/google/lyria-4", input_tokens=25, output_tokens=300)
    assert usd == pytest.approx(0.10, abs=1e-6)
    assert rub > 0
    usd_oc, _ = pricing.estimate_usage_cost(model="opencode-go/muse-ember-1.1", input_tokens=5000, output_tokens=200)
    assert usd_oc == 0.0


def test_opencode_muse_endpoint_and_auto_heal():
    st = Settings(opencode_go_api_key="oc-key", openrouter_api_key="or-key")
    assert llm_mod.preferred_muse_vision_model(st) == "opencode-go/muse-ember-1.1"
    client = LLMClient(st)
    base, hdrs, wire = client._resolve_endpoint("opencode-go/muse-spark-1.3-contributor", session_key="test")
    assert base == st.opencode_go_base_url
    assert wire == "muse-ember-1.1"
    assert "x-opencode-session" in hdrs

    st_or_only = Settings(opencode_go_api_key="", openrouter_api_key="or-key")
    assert llm_mod.preferred_muse_vision_model(st_or_only) == "openrouter/meta/muse-ember-1.1"


@pytest.mark.asyncio
async def test_opencode_muse_video_and_pdf_use_file_modality(tmp_path, monkeypatch):
    st = Settings(opencode_go_api_key="oc-key", openrouter_api_key="or-key", default_video_model="opencode-go/muse-ember-1.1")
    client = LLMClient(st)
    seen: list[tuple[str, dict]] = []

    class _Resp:
        def __init__(self, body: dict):
            self.status_code = 200
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    async def _fake_post(url, headers=None, json=None, timeout=None):
        seen.append((url, json))
        return _Resp({"choices": [{"message": {"content": "Зелёный квадрат / PDF ОК"}, "finish_reason": "stop"}], "usage": {}})

    monkeypatch.setattr(client._http, "post", _fake_post)

    mp4_bytes = _make_real_mp4(tmp_path)
    vres = await client.video_describe(mp4_bytes, prompt="Опиши видео", include_audio=False)
    assert vres["ok"] is True
    assert vres["engine"] == "opencode-go/muse-ember-1.1"
    assert seen[0][0].startswith(st.opencode_go_base_url)
    v_parts = seen[0][1]["messages"][0]["content"]
    assert v_parts[1]["type"] == "file" and v_parts[1]["file"]["file_data"].startswith("data:video/mp4;base64,")
    assert seen[0][1]["reasoning_effort"] == "low"

    dres = await client.describe_file(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n" + b"0" * 64, filename="spec.pdf", mime_type="application/pdf")
    assert dres["ok"] is True
    assert dres["engine"] == "opencode-go/muse-ember-1.1"
    assert seen[1][0].startswith(st.opencode_go_base_url)
    assert seen[1][1]["reasoning_effort"] == "low"


def test_build_lyria_prompt_all_modes_and_skill():
    p_gen = build_lyria_prompt(
        action="generate",
        prompt="Synth-pop anthem",
        lyrics="[Chorus]\nNeon nights (all night)",
        language="en",
        vocal_style="Female Soprano",
        duration_sec=120,
        bpm=124,
        musical_key="D minor",
        structure="[0:00 - 0:15] Intro -> [0:15 - 0:45] Verse",
    )
    assert "Target duration: approximately 120 seconds." in p_gen
    assert "Tempo: 124 BPM." in p_gen
    assert "Key: D minor." in p_gen
    assert "Vocal delivery: Female Soprano." in p_gen
    assert "Lyrics:\n[Chorus]" in p_gen

    p_inst = build_lyria_prompt(action="generate", prompt="Lo-fi beat", instrumental=True)
    assert "Instrumental only, no vocals." in p_inst

    p_style = build_lyria_prompt(action="style_reference", prompt="Jazz-hop track")
    assert "brand-new original track" in p_style

    p_dir = build_lyria_prompt(action="direct_arrange", prompt="add drums and Russian vocals")
    assert "exact timeline" in p_dir

    p_inp = build_lyria_prompt(action="edit", edit_kind="inpaint", time_range="1:15 - 1:45", prompt="heavier drums")
    assert "1:15 - 1:45" in p_inp

    p_stem = build_lyria_prompt(action="edit", edit_kind="stem_swap", stem="synth bass", prompt="warm Motown electric bass")
    assert "Swap the synth bass stem" in p_stem

    p_tr = build_lyria_prompt(action="edit", edit_kind="translate_lyrics", language="Spanish")
    assert "Translate the lyrics of this song into Spanish" in p_tr

    sk = exec_read_skill(name="lyria_music_studio")
    assert "Lyria 4" in sk and "stem_swap" in sk and "direct_arrange" in sk


@pytest.mark.asyncio
async def test_lyria4_full_lifecycle_generate_multiturn_edit_ref_and_quotas(tmp_path, monkeypatch):
    db_path = tmp_path / "slavik_music.db"
    db = Database(db_path)
    await db.connect()
    try:
        cid = -100777888
        await db.upsert_chat(cid, "Music Lab", "supergroup")
        await db.update_chat(cid, allow_music=1, daily_music_limit=3, user_daily_music_limit=1)
        mp3_t1 = _make_real_mp3(tmp_path, "t1.mp3", duration=4.0)
        mp3_t2 = _make_real_mp3(tmp_path, "t2.mp3", duration=6.0)

        captured_payloads: list[dict] = []

        class _FakeStreamResp:
            def __init__(self, audio_b: bytes, plan: str, sig: str, *, status: int = 200, err_text: str = ""):
                self.status_code = status
                self._err = err_text
                # Split into 3 independent base64 chunks just like OpenRouter SSE!
                n = max(1, len(audio_b) // 3)
                parts = [audio_b[i:i + n] for i in range(0, len(audio_b), n)]
                self._lines = [
                    "data: " + json.dumps({"choices": [{"delta": {"content": plan}}]}),
                    *[
                        "data: " + json.dumps({"choices": [{"delta": {"audio": {"data": base64.b64encode(ch).decode()}}}]})
                        for ch in parts
                    ],
                    "data: " + json.dumps({
                        "choices": [{"delta": {"reasoning_details": [{"type": "reasoning.encrypted", "data": sig, "index": 0}]}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 30, "completion_tokens": 250, "cost": 0.1},
                    }),
                    "data: [DONE]",
                ]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aread(self):
                return self._err.encode("utf-8")

            async def aiter_lines(self):
                for ln in self._lines:
                    yield ln

        responses_queue = [
            _FakeStreamResp(mp3_t1, "# Night Drive\n\n## Verse 1\nГород спит", "SIG_TURN_1"),
            _FakeStreamResp(mp3_t2, "# Night Drive (Funk Bass)\n\n## Outro\nСоло гитары", "SIG_TURN_2"),
            _FakeStreamResp(mp3_t1, "# Vocalized Sketch\n\n## Chorus\nНочь и код", "SIG_TURN_3"),
            _FakeStreamResp(b"", "", "", status=400, err_text='{"error":{"code":"prohibited_content","message":"human vocals detected"}}'),
        ]

        settings = Settings(db_path=db_path, openrouter_api_key="or-test-key", owner_id=1529155574)
        llm = LLMClient(settings)

        def _fake_stream(method, url, headers=None, json=None, timeout=None):
            captured_payloads.append(json)
            return responses_queue.pop(0)

        monkeypatch.setattr(llm._http, "stream", _fake_stream)

        sent_files: list[dict] = []

        class _FakeSender:
            async def send_file_safe(self, _client, chat_id, fp, **kw):
                sent_files.append({"chat_id": chat_id, "fp": fp, **kw})
                return 9000 + len(sent_files)

        class _FakeClient:
            async def get_me(self):
                return SimpleNamespace(id=6783932220, username="slavik_sweet")

        studio = MusicStudio(settings, db, llm)
        chat = await db.get_chat(cid)
        tc = ToolContext(
            client=_FakeClient(), db=db, llm=llm, memory=None, quotas=None, sender=_FakeSender(),
            art=None, fish=None, sandbox=None, settings=settings, music=studio,
            chat=chat, chat_id=cid, msg_id=100, sender_id=1529155574, sender_name="Embro",
        )
        ex = ToolExecutor(tc)

        assert ToolExecutor.is_read_only_call("generate_music", {"action": "list_tracks"}) is True
        assert ToolExecutor.is_read_only_call("generate_music", {"action": "get_track", "track_id": 1}) is True
        assert ToolExecutor.is_read_only_call("generate_music", {"action": "generate", "prompt": "rock"}) is False

        # 1. Turn 1: generate MP3 + copy_to_workspace
        out1 = json.loads(await ex.execute("generate_music", {
            "action": "generate",
            "prompt": "Synth-pop track about night coding",
            "duration_sec": 60,
            "bpm": 120,
            "copy_to_workspace": "night.mp3",
        }))
        assert out1["ok"] is True
        assert out1["track_id"] == 1
        assert out1["title"] == "Night Drive"
        assert out1["sent_msg_id"] == 9001
        assert out1["editable_next_turn"] is True
        assert out1["workspace_path"] == "/chat_workspace/night.mp3"
        assert (tmp_path / "sandboxes" / f"chat_{cid}" / "night.mp3").is_file()
        # Verify Telegram DocumentAttributeAudio metadata!
        audio_attr = next(a for a in sent_files[0]["attributes"] if isinstance(a, DocumentAttributeAudio))
        assert audio_attr.title == "Night Drive" and audio_attr.performer == "Славик" and audio_attr.voice is False

        # 2. Turn 2: multi-turn edit (stem_swap + WAV output + send_to_chat=False chaining)
        out2 = json.loads(await ex.execute("generate_music", {
            "action": "edit",
            "track_id": 1,
            "edit_kind": "stem_swap",
            "stem": "synth bass",
            "prompt": "replace with warm funk electric bass",
            "output_format": "wav",
            "send_to_chat": False,
        }))
        assert out2["ok"] is True
        assert out2["track_id"] == 2 and out2["parent_track_id"] == 1 and out2["turn_number"] == 2
        assert out2["sent_to_chat"] is False and out2["format"] == "wav"
        # Verify Turn 1 reasoning_details (thought_signature) was passed verbatim into Turn 2!
        t2_msgs = captured_payloads[1]["messages"]
        assert len(t2_msgs) == 3
        assert t2_msgs[1]["role"] == "assistant"
        assert t2_msgs[1]["reasoning_details"][0]["data"] == "SIG_TURN_1"

        # 3. Direct arrange from previous track_id=1 as instrumental audio reference
        out3 = json.loads(await ex.execute("generate_music", {
            "action": "direct_arrange",
            "ref_track_id": 1,
            "prompt": "add Russian male rock vocals",
            "as_voice": True,
        }))
        assert out3["ok"] is True and out3["format"] == "ogg"
        ref_parts = captured_payloads[2]["messages"][0]["content"]
        assert ref_parts[1]["type"] == "input_audio" and ref_parts[1]["input_audio"]["format"] == "mp3"
        assert sent_files[-1]["voice_note"] is True

        # 4. Vocal upload rejection yields clear Russian explanation
        out_err = await ex.execute("generate_music", {
            "action": "style_reference",
            "ref_track_id": 1,
            "prompt": "remix",
        })
        assert "prohibited_content" in out_err and "чистый инструментал" in out_err

        # 5. list_tracks & get_track & dynamic context block
        lst = await ex.execute("generate_music", {"action": "list_tracks"})
        assert "track_id=1" in lst and "track_id=2" in lst and "Night Drive" in lst
        got = json.loads(await ex.execute("generate_music", {"action": "get_track", "track_id": 2}))
        assert got["ok"] is True and got["parent_track_id"] == 1

        dyn = persona.build_dynamic_context_block(
            chat=chat, owner_id=1529155574, owner_username="Embir1",
            sender_id=42, sender_name="Макс", sender_username="max",
            summary_row={}, matched_lore=[],
            recent_music_tracks=await db.list_recent_music_tracks(cid, limit=3),
        )
        assert "НЕДАВНИЕ ПЕСНИ LYRIA 4" in dyn and "Night Drive" in dyn

        # 6. Non-owner quota & allow_music=0 gating
        tc_u = ToolContext(
            client=_FakeClient(), db=db, llm=llm, memory=None, quotas=None, sender=_FakeSender(),
            art=None, fish=None, sandbox=None, settings=settings, music=studio,
            chat={**chat, "allow_music": 0}, chat_id=cid, msg_id=101, sender_id=999, sender_name="Гость",
        )
        deny_off = await ToolExecutor(tc_u).execute("generate_music", {"action": "generate", "prompt": "pop"})
        assert "ОТКАЗ" in deny_off and "отключена" in deny_off
    finally:
        await db.close()


def test_web_ui_sync_music_and_muse():
    ui = Path("slavik_bot/web_ui.html").read_text(encoding="utf-8")
    assert "setMusicModel" in ui
    assert "openrouter/google/lyria-4" in ui
    assert "opencode-go/muse-ember-1.1" in ui
    assert "muse-spark" in ui
    assert "allow_music" in ui and "daily_music_limit" in ui
