import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.llm import LLMClient, _IHKDEV_HARD_NSFW_RE
from slavik_bot.persona import build_dynamic_context_block


def _make_llm() -> LLMClient:
    s = SimpleNamespace(
        google_genai_api_keys=[],
        openrouter_api_key="",
        opencode_go_api_key="",
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        cliproxy_api_key="test",
        muse_image_api_key="",
        muse_image_base_url="",
        default_aux_model="custom/deepseek-v4.1-flash-1017",
        default_model="gpt-6.1-terra",
        default_image_model="gpt-image-2.6",
        default_embedding_model="gemini-embedding-2",
        http_timeout=30.0,
    )
    llm = LLMClient.__new__(LLMClient)
    llm.settings = s
    llm.custom_base_url = "https://ihkdev.example/v1"
    llm.custom_api_key = "test-custom"
    llm.custom_models_raw = "gemini-4-helium,qwen3.8-max-0902,deepseek-v4.1-flash-1017"
    llm._custom_down_models = set()
    llm._custom_down_updated_mono = 0.0
    llm._custom_live_models = set()
    llm._custom_live_updated_mono = 0.0
    llm._model_cooldowns = {}
    llm._google_key_cooldowns = {}
    llm._google_key_idx = 0
    return llm


@pytest.mark.asyncio
async def test_prompt_master_and_visual_qa_sfw_prompts_do_not_self_trigger_ihkdev_aup():
    """Static SFW boilerplate in run_prompt_master and visual_qa_check must NEVER false-positive trigger IHKDEV AUP guard."""
    llm = _make_llm()

    # 1. Exact SFW system prompt line from ArtPipeline.run_prompt_master
    pm_messages = [
        {
            "role": "system",
            "content": (
                "Ты — арт-директор Славика.\n"
                "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести. Каноничный наряд персонажа остаётся каноничным.\n"
            ),
        },
        {
            "role": "user",
            "content": "Нарисуй человека, который стоит на весах, играет на виолончели и отмечает праздники сегодня.",
        },
    ]
    reason_pm = await llm._ihkdev_aup_risk_reason(pm_messages, allow_nsfw_hint=False)
    assert reason_pm == "", f"SFW prompt_master self-triggered AUP guard: {reason_pm}"

    # 2. Exact anatomy phrase from ArtPipeline.visual_qa_check (sent in role='user'!)
    qa_messages = [
        {
            "role": "user",
            "content": (
                "Проверь анатомию: правая ладонь на левой руке или две одинаковые кисти = critical; "
                "фантомная голая кисть вместо перчатки = СТРОГО critical."
            ),
        }
    ]
    reason_qa = await llm._ihkdev_aup_risk_reason(qa_messages, allow_nsfw_hint=False)
    assert reason_qa == "", f"SFW visual_qa_check self-triggered AUP guard: {reason_qa}"

    # 3. Real explicit NSFW user requests STILL trigger hard_nsfw_text with zero loosening!
    for bad_txt in (
        "Нарисуй голую девушку в аниме стиле",
        "Хочу хентай арт без одежды",
        "Сделай эротику с персонажами",
        "Нарисуй фетиш сцену",
    ):
        assert _IHKDEV_HARD_NSFW_RE.search(bad_txt), f"Real NSFW missed: {bad_txt}"
        r_bad = await llm._ihkdev_aup_risk_reason([{"role": "user", "content": bad_txt}], allow_nsfw_hint=False)
        assert r_bad == "hard_nsfw_text", f"Expected hard_nsfw_text for {bad_txt!r}, got {r_bad!r}"


@pytest.mark.asyncio
async def test_write_ahead_persistence_and_non_hanging_drain():
    """Active art jobs are write-ahead persisted on spawn, cleared on delivering, and drain_active_jobs never hangs."""
    saved: dict[str, str] = {}

    class FakeDB:
        async def set_setting(self, k: str, v: str) -> None:
            saved[k] = v

        async def get_setting(self, k: str, default: str = "") -> str:
            return saved.get(k, default)

    pipe = ArtPipeline.__new__(ArtPipeline)
    pipe.db = FakeDB()
    pipe.jobs = []
    pipe._tasks = set()
    pipe._task_specs = {}
    pipe._persist_lock = asyncio.Lock()
    pipe._draining = False

    # Simulate a job whose cancellation stalls inside cleanup/to_thread
    release_stall = asyncio.Event()

    async def stubborn_job():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # Deliberately ignore fast cancel for 8s to simulate blocking cleanup
            await asyncio.wait_for(release_stall.wait(), timeout=8.0)

    job = ArtJob(job_id="f9c01358", chat_id=-1002567687026, user_id=202195723, user_name="Nds", raw_request="праздники")
    task = asyncio.create_task(stubborn_job())
    spec = {
        "kind": "art",
        "created_at": job.created_at,
        "chat_id": job.chat_id,
        "reply_to_msg_id": 829605,
        "user_id": job.user_id,
        "user_name": job.user_name,
        "raw_request": job.raw_request,
    }
    pipe._tasks.add(task)
    pipe._task_specs[task] = (job, spec)

    # 1. Write-ahead sync writes pending_art_jobs immediately BEFORE shutdown
    cnt = await pipe._sync_pending_art_jobs()
    assert cnt == 1
    persisted = json.loads(saved["pending_art_jobs"])
    assert len(persisted) == 1 and persisted[0]["reply_to_msg_id"] == 829605

    # 2. drain_active_jobs persists BEFORE cancel and finishes within ~3.5s (NOT hanging 8s+)
    t0 = time.monotonic()
    res = await pipe.drain_active_jobs(timeout=0.05)
    elapsed = time.monotonic() - t0
    assert res["persisted"] == 1
    assert elapsed < 4.5, f"drain_active_jobs hung for {elapsed:.2f}s instead of respecting 3s cancel bound!"
    persisted_after = json.loads(saved["pending_art_jobs"])
    assert len(persisted_after) == 1 and persisted_after[0]["reply_to_msg_id"] == 829605

    # Clean up stubborn background task
    release_stall.set()
    await asyncio.wait([task], timeout=1.0)

    # 3. Once job enters 'delivering', write-ahead sync removes it so restart never double-posts
    job2 = ArtJob(job_id="a1b2c3d4", chat_id=-1002567687026, user_id=1, user_name="Embro", raw_request="тест")
    t2 = asyncio.create_task(asyncio.sleep(60))
    pipe._tasks.add(t2)
    pipe._task_specs[t2] = (job2, {"kind": "art", "chat_id": -1002567687026, "reply_to_msg_id": 999})
    assert await pipe._sync_pending_art_jobs() == 1
    job2.status = "delivering"
    assert await pipe._sync_pending_art_jobs() == 0
    assert saved["pending_art_jobs"] == ""
    t2.cancel()
    await asyncio.wait([t2], timeout=1.0)


def test_dynamic_context_exposes_factual_missing_art_job_state():
    """When active_art_jobs is empty but recent_actions queued a job_id not in delivered arts, expose objective runtime fact."""
    chat = {"chat_id": -1002567687026, "title": "TosterScriptChat", "allow_nsfw": 0, "allow_art": 1}
    recent_actions = [
        {
            "trigger_msg_id": 829605,
            "steps": [
                {
                    "tool": "generate_art",
                    "args": '{"prompt":"праздники"}',
                    "out": "Фоновое задание #f9c01358 запущено | job_id=f9c01358 status=queued progress_sent=False",
                }
            ],
        }
    ]

    # Case 1: active_art_jobs=[], recent_art_generations=[] -> objective runtime fact must appear
    ctx_missing = build_dynamic_context_block(
        chat=chat,
        owner_id=1,
        owner_username="embro",
        sender_id=1,
        sender_name="Embro",
        sender_username="embro",
        summary_row={},
        matched_lore=[],
        active_art_jobs=[],
        recent_actions=recent_actions,
        recent_art_generations=[],
    )
    assert "ФАКТ СРЕДЫ: ФОНОВЫЕ АРТ-ЗАДАЧИ В ЭТОМ ЧАТЕ" in ctx_missing
    assert "Активных арт-задач в фоне сейчас нет (0)" in ctx_missing
    assert "#f9c01358" in ctx_missing

    # Case 2: once job_id IS in recent_art_generations -> missing-job notice must NOT appear
    ctx_delivered = build_dynamic_context_block(
        chat=chat,
        owner_id=1,
        owner_username="embro",
        sender_id=1,
        sender_name="Embro",
        sender_username="embro",
        summary_row={},
        matched_lore=[],
        active_art_jobs=[],
        recent_actions=recent_actions,
        recent_art_generations=[{"job_id": "f9c01358", "msg_id": 829610, "raw_request": "праздники", "created_at": time.time()}],
    )
    assert "ФАКТ СРЕДЫ: ФОНОВЫЕ АРТ-ЗАДАЧИ В ЭТОМ ЧАТЕ" not in ctx_delivered

    # Case 3: if art_failed already logged for job_id -> missing-job notice must NOT appear
    recent_failed = [
        {"trigger_msg_id": 829605, "steps": [{"tool": "art_failed", "args": "job=#f9c01358", "out": "error"}]},
        *recent_actions,
    ]
    ctx_failed = build_dynamic_context_block(
        chat=chat,
        owner_id=1,
        owner_username="embro",
        sender_id=1,
        sender_name="Embro",
        sender_username="embro",
        summary_row={},
        matched_lore=[],
        active_art_jobs=[],
        recent_actions=recent_failed,
        recent_art_generations=[],
    )
    assert "ФАКТ СРЕДЫ: ФОНОВЫЕ АРТ-ЗАДАЧИ В ЭТОМ ЧАТЕ" not in ctx_failed
