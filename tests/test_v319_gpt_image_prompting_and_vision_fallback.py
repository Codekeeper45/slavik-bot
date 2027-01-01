"""v31.9 regression tests:
1. Cross-provider vision-preserving fallback in Art Director (`run_prompt_master`), Visual QA, and `art_review`
   so OpenCode Go weekly 429 NEVER drops art edits into blind text-only mode.
2. Full untruncated previous generation metadata (`scene_prompt` + `raw_request`) preserved for Art Director
   in `edit_mode` (`rc[:2200]` + `PREVIOUS GENERATION PLAN`), while NEVER leaking into `gen_ref_labels` sent to
   the image generator.
3. Official OpenAI GPT-Image-2 / GPT-Image-2.6 API hygiene in `LLMClient.generate_image`:
   - omits deprecated `input_fidelity` on `gpt-image-2*`, keeps it on `gpt-image-1.5`;
   - forwards `complexity` on `gpt-image-2.6*` and strips ONLY `complexity`/`input_fidelity` on first HTTP 400
     while preserving `size`, `quality`, `background`, `output_format`.
4. GPT-Image-2 / 2.6 structured prompting, 3D near/far hand geometry, explicit `Image N` TAKE/IGNORE roles,
   transparent sticker prompt alignment, and upgraded `skills/art_and_references.md`.
"""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.image_utils import build_vision_fallback_chain
from slavik_bot.llm import LLMClient


def _sample_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (128, 128), (110, 140, 175)).save(buf, format="PNG")
    return buf.getvalue()


def test_build_vision_fallback_chain_crosses_providers_and_skips_cooled(monkeypatch):
    # _mark_model_cooldown updates the process-wide provider clock.
    monkeypatch.setattr("slavik_bot.llm._OPENCODE_429_UNTIL", 0.0)
    settings = Settings(openrouter_api_key="or-key", cliproxy_api_key="cp-key")
    llm = LLMClient(settings)
    # Primary & aux are BOTH on opencode-go -> cross-provider fallbacks MUST come BEFORE same-provider aux!
    chain_sfw = build_vision_fallback_chain(
        "opencode-go/muse-ember-1.1",
        aux_model="opencode-go/deepseek-v4.1-flash",
        allow_nsfw=False,
        settings=settings,
        llm=llm,
    )
    assert chain_sfw[0] == "opencode-go/muse-ember-1.1"
    assert not any("gemini" in m for m in chain_sfw), "CLIProxy Gemini is Embro's Antigravity account (v33.1)"
    assert chain_sfw.index("gpt-6.1-terra") < chain_sfw.index("opencode-go/deepseek-v4.1-flash")
    assert "openrouter/meta/muse-ember-1.1" in chain_sfw

    # In allow_nsfw=True chats, prefer gpt-6.1-terra / OpenRouter Muse ahead of Gemini
    chain_nsfw = build_vision_fallback_chain(
        "opencode-go/muse-ember-1.1",
        aux_model="opencode-go/deepseek-v4.1-flash",
        allow_nsfw=True,
        settings=settings,
        llm=llm,
    )
    assert chain_nsfw[1] == "gpt-6.1-terra" and not any("gemini" in m for m in chain_nsfw)

    # Mark OpenCode Go weekly 429 cooldown -> cooled models must be deprioritized immediately!
    llm._mark_model_cooldown(
        "opencode-go/muse-ember-1.1",
        429,
        "GoUsageLimitError: OpenCode Go usage limit reached (weekly, resets in 8h)",
    )
    assert llm._cooldown_remaining("opencode-go/muse-ember-1.1") >= 150.0
    chain_after_429 = build_vision_fallback_chain(
        "opencode-go/muse-ember-1.1",
        aux_model="opencode-go/deepseek-v4.1-flash",
        allow_nsfw=True,
        settings=settings,
        llm=llm,
    )
    assert chain_after_429[0] == "gpt-6.1-terra"
    assert "opencode-go/muse-ember-1.1" not in chain_after_429


@pytest.mark.asyncio
async def test_prompt_master_preserves_vision_across_opencode_429_and_keeps_full_edit_meta(tmp_path: Path):
    db = Database(tmp_path / "art_v319.db")
    await db.connect()
    img_b = _sample_png()
    pm_calls: list[dict] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            pm_calls.append({"model": kw.get("model"), "messages": messages, "kw": kw})
            mdl = str(kw.get("model") or "")
            if mdl.startswith("opencode-go/"):
                raise RuntimeError(f"429 on {mdl}: GoUsageLimitError")
            return {
                "content": json.dumps({
                    "intent": "починить две правые руки",
                    "idea": "естественные левая и правая кисть",
                    "style": "clean expressive anime",
                    "aspect_ratio": "1:1",
                    "prompt": "Base Reference: Image 1.\nChange: Redraw the groom's left hand.\nPreserve: Faces and dress.",
                    "checklist": ["У блондина одна левая и одна правая рука"],
                })
            }

    try:
        await db.upsert_chat(-10099, "ExlessTest")
        await db.set_setting("vision_model", "opencode-go/muse-ember-1.1")
        await db.set_setting("aux_model", "opencode-go/deepseek-v4.1-flash")
        settings = Settings(
            db_path=tmp_path / "art_v319.db",
            cliproxy_api_key="cp-key",
            openrouter_api_key="or-key",
            default_aux_model="opencode-go/deepseek-v4.1-flash",
        )
        pipe = ArtPipeline(settings=settings, db=db, llm=_FakeLLM(), sender=None, quotas=None)

        long_meta = (
            "сообщ.#20427 (прошлый сгенерированный арт Славика — ПОЛНЫЕ МЕТАДАННЫЕ): "
            + ("A" * 400)
            + " | SCENE_MARKER_RIGHT_HAND_ON_HIP_LEFT_HAND_ON_CHEEK"
        )
        plan = await pipe.run_prompt_master(
            "Исправь две правые руки",
            {"chat_id": -10099, "allow_nsfw": 1},
            "Embro",
            [],
            ref_context=[long_meta],
            ref_images=[(img_b, "image/png")],
            ref_image_labels=["Reference image #1 (chat msg #20427 [PREVIOUS GENERATION PLAN — scene: SCENE_MARKER])"],
            edit_mode=True,
        )
        assert "Change:" in plan["prompt"]
        # First call tried OpenCode Go primary with image, failed 429 -> second call MUST STILL HAVE THE IMAGE on cross-provider fallback!
        assert len(pm_calls) == 2
        assert pm_calls[0]["model"] == "opencode-go/muse-ember-1.1"
        assert pm_calls[1]["model"] == "gpt-6.1-terra"
        assert pm_calls[1]["kw"]["reasoning_effort"] == "medium"
        second_user = pm_calls[1]["messages"][1]["content"]
        assert isinstance(second_user, list), "Art Director MUST NOT drop to blind text-only when cross-provider vision exists!"
        assert any(p.get("type") == "image_url" for p in second_user)
        # Full >320 char generation metadata MUST NOT be truncated!
        joined_text = "\n".join(p.get("text", "") for p in second_user if p.get("type") == "text")
        assert "SCENE_MARKER_RIGHT_HAND_ON_HIP_LEFT_HAND_ON_CHEEK" in joined_text
        # System prompt includes GPT-Image-2 / 2.6 structured format + 3D near/far hand geometry
        sys_txt = pm_calls[1]["messages"][0]["content"]
        assert "Base Reference:" in sys_txt and "Preserve:" in sys_txt
        assert "3D-ориентацию ближней/дальней руки" in sys_txt
        assert "Preserve the original contact positions" in sys_txt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_edit_mode_feeds_previous_plan_to_prompt_master_but_not_to_image_generator(tmp_path: Path):
    db = Database(tmp_path / "art_edit_plan.db")
    await db.connect()
    img_b = _sample_png()
    pm_seen_user: list[str] = []
    gen_seen_prompts: list[str] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            if kw.get("session_key") == "prompt_master":
                u = messages[1]["content"]
                pm_seen_user.append(
                    "\n".join(p.get("text", "") for p in u if p.get("type") == "text") if isinstance(u, list) else str(u)
                )
                return {"content": json.dumps({
                    "idea": "fix hands",
                    "prompt": "Base Reference: Image 1.\nChange: Redraw the groom's cheek hand as a natural left hand.\nPreserve: Faces, dress, burning street.",
                    "checklist": ["Ровно одна левая и одна правая рука"],
                })}
            return {"content": json.dumps({"ok": True, "severity": "none", "problems": [], "repair_hint": ""})}

        async def generate_image(self, prompt, **kw):
            gen_seen_prompts.append(str(prompt))
            return img_b, "image/png"

    class _FakeClient:
        async def get_messages(self, chat_id, ids=None):
            return SimpleNamespace(media=object(), raw_text="")

        async def get_me(self):
            return SimpleNamespace(id=1, username="slavik_bot")

    class _FakeSender:
        async def send_file(self, *a, **kw):
            return [SimpleNamespace(id=999)]

    try:
        await db.upsert_chat(-10055, "EditTest")
        await db.save_art_generation(
            chat_id=-10055,
            msg_id=20427,
            job_id="prev1",
            kind="photo",
            model="gpt-image-2.6",
            edit_mode=False,
            raw_request="Свадьба Славика и ai " + ("подробность " * 35),
            scene_prompt="PREVIOUS_SCENE_MARKER_SLAVIK_ON_LEFT_RIGHT_ARM_ON_HIP",
            ref_notes="",
            refs=[],
            participants=["Slavik", "ai"],
            qa_verdict="OK",
        )
        settings = Settings(
            db_path=tmp_path / "art_edit_plan.db",
            cliproxy_api_key="cp-key",
            default_aux_model="gpt-6.1-terra",
            default_image_model="gpt-image-2.6",
        )
        pipe = ArtPipeline(settings=settings, db=db, llm=_FakeLLM(), sender=_FakeSender(), quotas=None)

        import slavik_bot.art_pipeline as ap_mod
        orig_dl = ap_mod.download_best_visual

        async def _fake_dl(_c, _m, max_bytes=16_000_000):
            return img_b, "image/png"

        ap_mod.download_best_visual = _fake_dl
        try:
            job = ArtJob(
                job_id="edit319",
                chat_id=-10055,
                user_id=7,
                user_name="Embro",
                raw_request="Исправь две правые руки на #20427",
                reply_to_msg_id=20427,
            )
            await pipe._run_job(
                job=job,
                client=_FakeClient(),
                chat={"chat_id": -10055, "allow_nsfw": 1},
                reply_to_msg_id=20427,
                direct_prompt="",
                participant_names=[],
                include_sender_avatar=False,
                ref_msg_ids=[20427],
                ref_media_ids=[],
                extra_ref_paths=[],
                use_prompt_master=True,
                as_sticker=False,
                edit_mode=True,
            )
        finally:
            ap_mod.download_best_visual = orig_dl

        assert pm_seen_user and "PREVIOUS_SCENE_MARKER_SLAVIK_ON_LEFT_RIGHT_ARM_ON_HIP" in pm_seen_user[0]
        assert "Данные родительского арта (история):" in pm_seen_user[0]
        assert gen_seen_prompts and "PREVIOUS_SCENE_MARKER_SLAVIK_ON_LEFT_RIGHT_ARM_ON_HIP" not in gen_seen_prompts[0]
        assert "ORIGINAL GENERATION METADATA" not in gen_seen_prompts[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_gpt_image_26_omits_input_fidelity_forwards_complexity_and_surgically_strips_on_400():
    good_png = _sample_png()
    good_b64 = base64.b64encode(good_png).decode("ascii")
    calls: list[tuple[str, dict]] = []

    class _FakeResp:
        def __init__(self, code: int, payload: dict):
            self.status_code = code
            self.is_success = 200 <= code < 300
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    llm = LLMClient(Settings(cliproxy_api_key="k", default_image_model="gpt-image-2.6"))
    try:
        async def _post_400_complexity_then_ok(url, **kw):
            calls.append((url, dict(kw.get("data") or {})))
            if len(calls) == 1:
                return _FakeResp(400, {"error": {"message": "unknown field complexity"}})
            return _FakeResp(200, {"data": [{"b64_json": good_b64}]})

        llm._http.post = _post_400_complexity_then_ok  # type: ignore[method-assign]
        out_b, out_m = await llm.generate_image(
            "fix hands",
            ref_images=[(good_png, "image/png")],
            model="gpt-image-2.6",
            aspect_ratio="16:9",
            transparent_bg=True,
            edit_mode=True,
            complexity="medium",
        )
        assert out_b == good_png and out_m == "image/png"
        assert len(calls) == 2
        # 1st call: gpt-image-2.6 MUST omit input_fidelity and include complexity="medium"
        assert "input_fidelity" not in calls[0][1]
        assert calls[0][1]["complexity"] == "medium"
        assert calls[0][1]["size"] == "1536x864"
        assert calls[0][1]["quality"] == "high"
        assert calls[0][1]["background"] == "transparent"
        # 2nd call: surgical retry drops ONLY complexity while PRESERVING size/quality/background!
        assert "complexity" not in calls[1][1]
        assert calls[1][1]["size"] == "1536x864"
        assert calls[1][1]["quality"] == "high"
        assert calls[1][1]["background"] == "transparent"

        # Legacy gpt-image-1.5 STILL sends input_fidelity
        calls.clear()
        async def _post_ok(url, **kw):
            calls.append((url, dict(kw.get("data") or {})))
            return _FakeResp(200, {"data": [{"b64_json": good_b64}]})

        llm._http.post = _post_ok  # type: ignore[method-assign]
        await llm.generate_image(
            "edit",
            ref_images=[(good_png, "image/png")],
            model="gpt-image-1.5",
            edit_mode=True,
        )
        assert calls[0][1]["input_fidelity"] == "high"
        assert "complexity" not in calls[0][1]
    finally:
        await llm.close()


def test_art_skill_has_gpt_image_2_and_26_best_practices():
    skill = (Path(__file__).resolve().parent.parent / "skills" / "art_and_references.md").read_text(encoding="utf-8")
    assert "GPT-Image-2.6" in skill
    assert "References & Roles:" in skill
    assert "Change:" in skill and "Preserve:" in skill
    assert "ref_notes" in skill
    assert "TAKE" in skill and "IGNORE" in skill
    assert "ближней и дальней руки" in skill
    assert 'background="transparent"' in skill
