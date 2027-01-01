"""Picture quality pass of 01.01.2027: contracts proved by looking at about a hundred shadow renders.

Cases behind it: #840198 (one wrong letter in a bubble, and the "local" repair redrew 89% of a good picture while Slavik was never
shown the first version), #1bdbd72c (an edit of the wrong picture), 17 of 23 live orders directed by the cheapest model, wide orders
that came back square. Real `Database` and `ArtPipeline` everywhere; only the models and Telegram are played by stand-ins.
"""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from slavik_bot import art_evidence
from slavik_bot.art_base import _build_qa_repair_prompt, _changed_pct
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.image_utils import _aspect_ratio_to_openai_size, build_vision_fallback_chain, canvas_words
from slavik_bot.reference_plan import remap_ref_numbers

CID = -100560
SCENE = "Scene, Medium & Mood: Hero from Image #1 argues with the Baker from Image #2 in a windmill at dusk."


def _png(seed: int, *, patch: int = 0, size=(320, 320)) -> bytes:
    """A picture of its own; `patch` repaints a square of that side, like a repair would."""
    img = Image.new("RGB", size, (40 + 30 * seed % 200, 90, 160))
    draw = ImageDraw.Draw(img)
    for i in range(0, size[0], 20):
        draw.line((i, 0, size[0] - i, size[1]), fill=(seed * 47 % 255, i % 255, 120), width=3)
    if patch:
        draw.rectangle((0, 0, patch, patch), fill=(250, 240, 20))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


FIRST, REPAIRED = _png(1), _png(1, patch=80)
REFS = [_png(5), _png(6), _png(7)]
BAD = {"ok": False, "problems": ["в облаке IDIDT"], "repair_hint": "the bubble reads IDIOT", "transcribed_text": ["IDIDT"]}
GOOD = {"ok": True, "problems": [], "repair_hint": "", "transcribed_text": ["IDIOT"]}


def _texts(content) -> str:
    return content if isinstance(content, str) else "\n".join(c.get("text", "") for c in content if c.get("type") == "text")


def _pictures(content) -> int:
    return 0 if isinstance(content, str) else sum(c.get("type") == "image_url" for c in content)


class _LLM:
    """Plays the director, the checker, Slavik and the painter; remembers what each of them was shown."""

    def __init__(self, settings, *, plan=None, qa=(), slavik=(), renders=(FIRST, REPAIRED)):
        self.settings, self.plan = settings, plan or {"prompt": SCENE, "checklist": ["облако с надписью IDIOT"]}
        self.answers = {"vision_art_qa": list(qa), "art_call_": list(slavik)}
        self.seen: dict[str, list] = {"prompt_master": [], "vision_art_qa": [], "art_call_": []}
        self.renders, self.painted = list(renders), []

    async def chat_complete(self, messages, **kw):
        role = next(k for k in self.seen if str(kw.get("session_key")).startswith(k))
        self.seen[role].append(messages)
        if role == "prompt_master":
            return {"content": json.dumps(self.plan, ensure_ascii=False)}
        return {"content": json.dumps(self.answers[role].pop(0), ensure_ascii=False)}

    async def generate_image(self, prompt, ref_images=None, model=None, edit_mode=False, meta_out=None, **kw):
        refs = [raw for raw, _ in ref_images or []]
        self.painted.append(NS(prompt=prompt, refs=refs, edit=edit_mode, model=model, **{k: kw.get(k) for k in ("aspect_ratio", "size")}))
        if meta_out is not None:
            meta_out.update(logical_refs_submitted=len(refs), physical_inputs=len(refs), actual_model=model)
        return self.renders[len(self.painted) - 1], "image/png"


async def _draw(tmp_path, *, refs=3, job_kw=None, settings=None, **llm_kw):
    """One whole background job on a real database. Returns everything a test may want to look at."""
    st = Settings(db_path=tmp_path / "art.db", cliproxy_api_key="k", openrouter_api_key="")
    db = Database(st.db_path)
    await db.connect()
    await db.upsert_chat(CID, "Арты")
    for key, value in {"visual_qa_enabled": "1", "art_concepts_enabled": "0", "image_model": "gpt-image-2.6",
                       "art_repair_model": "", "chat_model": "gpt-6.1-terra", **(settings or {})}.items():
        await db.set_setting(key, value)
    llm = _LLM(st, **llm_kw)
    sender = NS(send_file_safe=AsyncMock(return_value=9001), send_burst=AsyncMock(return_value=[9002]))
    pipe = ArtPipeline(st, db, llm, sender)
    pipe._get_chat_roster = AsyncMock(return_value=[])
    pipe._archive_generated_to_chat_gallery = AsyncMock()
    pipe._download_safe_ref_url = AsyncMock(side_effect=[(raw, "image/png") for raw in REFS[:refs]])
    job = pipe.spawn_background_art(
        client=NS(get_me=AsyncMock(return_value=NS(id=999, username="slavik"))), chat=await db.get_chat(CID), chat_id=CID,
        reply_to_msg_id=40, user_id=7, user_name="Embro", raw_request="герой спорит с пекарем, в облаке IDIOT",
        ref_urls=[f"https://ex.org/{i}.png" for i in range(refs)], **(job_kw or {}),
    )
    job.quota_refund = AsyncMock(return_value=True)
    await asyncio.gather(*list(pipe._tasks))
    return NS(db=db, pipe=pipe, llm=llm, job=job, sender=sender)


def _sent(run) -> bytes:
    """The picture that really left for the chat."""
    return run.sender.send_file_safe.await_args.args[2].getvalue()


# ---- the local repair (#840198) ----

def test_local_repair_prompt_holds_the_fix_and_nothing_of_the_scene():
    prompt = _build_qa_repair_prompt(SCENE, "the bubble reads IDIOT", edit_mode=True, in_place=True)
    assert "Change only this: the bubble reads IDIOT" in prompt and "Preserve: everything else in Image #1" in prompt
    assert "windmill" not in prompt and "REFERENCE INDEX" not in prompt
    with_ref = _build_qa_repair_prompt(SCENE, "her own face", in_place=True, ref_labels=["Reference image #3 (Baker)"])
    assert "Image #2: original reference" in with_ref and "Baker" in with_ref and "Image #3" not in with_ref


async def test_painter_gets_the_finished_picture_and_only_the_references_slavik_named(tmp_path):
    run = await _draw(tmp_path, qa=[BAD, GOOD], slavik=[{"do": "redo", "mode": "in_place", "fix": "the bubble reads IDIOT", "refs": [2]},
                                                        {"do": "send", "say": ""}])
    try:
        first, repair = run.llm.painted
        assert first.refs == REFS and SCENE.split(": ", 1)[1] in first.prompt
        assert repair.edit and repair.refs == [FIRST, REFS[1]], "the draft first, then the one reference he asked for"
        assert "windmill" not in repair.prompt and "the bubble reads IDIOT" in repair.prompt
        assert _pictures(run.llm.seen["vision_art_qa"][1][-1]["content"]) >= 1 + 1 + len(REFS), "the checker still sees every reference"
        assert _sent(run) == REPAIRED and run.job.status == "done"
        plan = (await run.db.get_art_generation(CID, 9001))["plan"]
        assert plan["logical_refs_submitted"] == 3, "the repair's own two inputs do not replace the facts of the picture"
    finally:
        await run.db.close()


async def test_slavik_compares_both_versions_even_when_the_second_check_is_happy(tmp_path):
    run = await _draw(tmp_path, qa=[BAD, GOOD], slavik=[{"do": "redo", "mode": "in_place", "fix": "the bubble reads IDIOT"},
                                                        {"do": "send", "original": True, "say": ""}])
    try:
        question = run.llm.seen["art_call_"][1][-1]["content"]
        changed = _changed_pct(REPAIRED, FIRST)
        assert 0 < changed < 20
        assert "Сравнение переделки с первым вариантом (измерение):" in _texts(question) and "the bubble reads IDIOT" in _texts(question)
        assert "Первый вариант до правки" in _texts(question) and _pictures(question) >= 2
        assert _sent(run) == FIRST, "his choice is what the chat gets"
        assert run.job.qa_verdict.startswith("Выбран первый вариант") and run.job.qa_status == "failed"
    finally:
        await run.db.close()


def test_changed_share_is_a_measurement_or_nothing():
    assert _changed_pct(FIRST, FIRST) == 0
    assert _changed_pct(_png(9), FIRST) > 50
    assert _changed_pct(b"not a picture", FIRST) is None


# ---- an edit of the wrong picture (#1bdbd72c) ----

async def test_wrong_base_stops_before_painting_and_gives_the_limit_back(tmp_path):
    plan = {"prompt": SCENE, "checklist": [], "base_mismatch": "На картинке торт, а просили открытку с восемью людьми"}
    run = await _draw(tmp_path, refs=1, plan=plan, job_kw={"edit_mode": True})
    try:
        assert not run.llm.painted and run.job.status == "failed"
        assert "исходник не тот: На картинке торт" in run.job.error
        run.job.quota_refund.assert_awaited_once()
    finally:
        await run.db.close()


async def test_a_new_scene_has_no_base_to_mistake(tmp_path):
    run = await _draw(tmp_path, refs=1, plan={"prompt": SCENE, "checklist": [], "base_mismatch": "не та картинка"}, qa=[GOOD])
    try:
        assert run.job.status == "done" and len(run.llm.painted) == 1
    finally:
        await run.db.close()


# ---- the director ----

async def test_an_edit_is_never_told_the_manner_of_other_pictures(tmp_path):
    db = Database(tmp_path / "director.db")
    await db.connect()
    try:
        st = Settings(db_path=tmp_path / "director.db", cliproxy_api_key="k", openrouter_api_key="")
        llm = _LLM(st)
        pipe = ArtPipeline(st, db, llm, None)
        for edit in (True, False):
            await pipe.run_prompt_master("поправь букву", {"chat_id": CID}, "Embro", [], edit_mode=edit, recent_styles=["пир → papercraft"],
                                         ref_images=[(FIRST, "image/png")], ref_image_labels=["Image #1"])
        asked_edit, asked_new = (_texts(m[-1]["content"]) for m in llm.seen["prompt_master"])
        rules_edit, rules_new = (m[0]["content"] for m in llm.seen["prompt_master"])
        assert "papercraft" not in asked_edit
        assert "papercraft" in asked_new and "для нового арта не образец" in asked_new
        assert '"base_mismatch"' in rules_edit and '"base_mismatch"' not in rules_new
        assert '"drop_ref_slots"' in rules_new and '"drop_ref_slots"' not in rules_edit
    finally:
        await db.close()


async def test_recent_manners_come_from_new_scenes_once_each(tmp_path):
    db = Database(tmp_path / "recent.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Арты")
        for mid, (edit, style) in enumerate([(False, "ink"), (True, "papercraft"), (False, "ink"), (False, "gouache")], 1):
            await db.save_art_generation(chat_id=CID, msg_id=mid, job_id=f"j{mid}", kind="photo", model="m", edit_mode=edit,
                                         raw_request="r", scene_prompt="s", plan={"idea": f"идея {mid}", "style": style})
        pipe = ArtPipeline(Settings(db_path=tmp_path / "recent.db"), db, None, None)
        _, recent, _ = await pipe.art_director_context(CID, allow_nsfw=False, order_text="кот")
        manners = [line.rsplit("→", 1)[-1].strip() for line in recent]
        assert sorted(manners) == ["gouache", "ink"]
    finally:
        await db.close()


def test_strong_eyes_stand_before_the_cheap_ones():
    st = Settings(cliproxy_api_key="k", openrouter_api_key="o", google_genai_api_keys=("g",), opencode_go_api_key="go")
    chain = build_vision_fallback_chain("opencode-go/muse-ember-1.1", aux_model="gemini-3.5-flash-lite", settings=st)
    assert chain[:4] == ["opencode-go/muse-ember-1.1", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna"]
    assert chain.count("gemini-3.5-flash-lite") == 1 and chain.index("gemini-3.5-flash-lite") > 3
    # Embro's own Antigravity account is never borrowed: without official Google keys no Gemini is picked by itself.
    no_google = Settings(cliproxy_api_key="k", openrouter_api_key="o", google_genai_api_keys=())
    assert not any("gemini" in m for m in build_vision_fallback_chain("gpt-6.1-terra", settings=no_google))


# ---- the canvas ----

def test_canvas_is_named_in_words_and_sent_as_a_real_ratio():
    assert canvas_words("16:9") == "Canvas: wide 16:9 landscape." and canvas_words("9:16") == "Canvas: tall 9:16 portrait."
    assert canvas_words("auto") == canvas_words("") == ""
    assert canvas_words("", "2048x1360") == "Canvas: 3:2 landscape.", "proportions only: the server that refused these pixels must not read them"
    assert _aspect_ratio_to_openai_size("16:9", real_ratio=True) == "1536x864"
    assert _aspect_ratio_to_openai_size("16:9") == "1536x1024", "the older family knows three canvases"
    # #839680: `size="auto"` cancelled the 2:3 that was asked for.
    assert _aspect_ratio_to_openai_size("2:3", size="auto") == "1024x1536"
    assert _aspect_ratio_to_openai_size("2:3", size="1024x1024") == "1024x1024", "exact pixels still win"


# ---- references ----

@pytest.mark.parametrize("text, expected", [
    ("Use Image #4 and Image 5.", "Use [4] and [5]."),
    ("People from Images 1, 2 and 5 sit.", "People from [1], [2], [5] sit."),
    ("Reference images 6 through 8 are guests.", "[6], [7], [8] are guests."),
    ("Images 3-5 at the back.", "[3], [4], [5] at the back."),
    ("A 16:9 canvas, message #840198, 3 images of cats.", "A 16:9 canvas, message #840198, 3 images of cats."),
])
def test_every_way_of_naming_references_is_renamed(text, expected):
    named = remap_ref_numbers(text, lambda numbers: ", ".join(f"[{n}]" for n in numbers))
    assert named == expected


async def test_every_missing_avatar_has_its_reason(tmp_path):
    from slavik_bot.avatar_catalog import AvatarUnavailable

    st = Settings(db_path=tmp_path / "av.db")
    db = Database(st.db_path)
    await db.connect()
    try:
        pipe = ArtPipeline(st, db, None, None)
        people = {"Ася": (1, "Ася", "asya"), "Лур": (2, "Лур", "lur"), "Нявка": (3, "Нявка", "n")}
        pipe.resolve_participant_in_chat = AsyncMock(side_effect=lambda _c, _cid, name: people.get(name))

        class Catalog:
            async def resolve(self, ref):
                uid = int(ref.removeprefix("avatar:"))
                if uid == 1:
                    return uid, 77, FIRST, "image/png", {"index": 0}
                raise AvatarUnavailable("flood_wait", retry_after=9) if uid == 3 else AvatarUnavailable(index=0, subject_user_id=uid)

            scope_chat_id = CID

        pipe._avatar_catalog = lambda *_a: Catalog()
        refs = await pipe._assemble_references(
            None, CID, 9, "Embro", ref_msg_ids=[], ref_media_ids=[], ref_urls=[], extra_ref_paths=[],
            participant_names=["Ася", "Лур", "Нявка", "Призрак"], include_sender_avatar=False, edit_mode=False, ref_notes_clean="", allow_nsfw=False)
        assert refs.loaded == ["Ася"] and refs.unresolved == ["Лур", "Нявка", "Призрак"]
        assert refs.reasons == {"Лур": "no_profile_photo", "Нявка": "flood_wait", "Призрак": "not_found_in_chat"}
        assert "Аватар недоступен: Лур (no_profile_photo)" in refs.context
    finally:
        await db.close()


async def test_a_checked_photo_is_not_downloaded_again_but_a_video_preview_is_never_shared(tmp_path, monkeypatch):
    from slavik_bot import art_pipeline, media_cache

    monkeypatch.setattr(media_cache, "_CACHE", type(media_cache._CACHE)())
    monkeypatch.setattr(media_cache, "_TOTAL_BYTES", 0)
    loads = []

    async def download(_client, msg, **_kw):
        loads.append(msg.id)
        return FIRST, "image/png"

    monkeypatch.setattr(art_pipeline, "download_best_visual", download)
    pipe = ArtPipeline(Settings(db_path=tmp_path / "x.db"), None, None, None)
    photo, video = NS(id=5, media=1, photo=object()), NS(id=6, media=1, photo=None)
    assert (await pipe._fetch_ref_bytes_dedup(None, CID, 5, tg_msg=photo))[0] == FIRST
    await pipe._fetch_ref_bytes_dedup(None, CID, 6, tg_msg=video)
    assert media_cache.get_cached_media(CID, 5) == FIRST, "the contact sheet reads this cache"
    assert media_cache.get_cached_media(CID, 6) is None, "a preview must not pass for the video itself"
    other = ArtPipeline(Settings(db_path=tmp_path / "y.db"), None, None, None)
    assert (await other._fetch_ref_bytes_dedup(None, CID, 5, tg_msg=photo))[0] == FIRST
    assert loads == [5, 6]


# ---- the check ----

async def _check(tmp_path, answer, **kw):
    st = Settings(db_path=tmp_path / "qa.db", cliproxy_api_key="k", openrouter_api_key="")
    llm = _LLM(st, qa=[answer])
    pipe = ArtPipeline(st, None, llm, None)
    ok, hint = await pipe.visual_qa_check(FIRST, "image/png", "scene", "gpt-6.1-terra", False, **kw)
    return ok, hint, llm.seen["vision_art_qa"][0]


async def test_a_missed_order_fails_the_picture_even_when_the_checker_forgets_to_say_so(tmp_path):
    row = {"want": "двадцать гостей", "seen": "двенадцать гостей", "ok": False, "severity": "critical"}
    ok, hint, _ = await _check(tmp_path, {**GOOD, "order_check": [row]})
    assert not ok and "двадцать гостей" in hint and "двенадцать гостей" in hint
    ok, _, _ = await _check(tmp_path, {**GOOD, "order_check": [{**row, "severity": "minor"}]})
    assert ok


async def test_checker_knows_whose_words_are_whose(tmp_path):
    _, _, (system, user) = await _check(tmp_path, GOOD, raw_request="тостер, один акцентный цвет",
                                        order_context="rodlaw: нарисуй тостера детективом   ← ЗАКАЗ")
    asked = _texts(user["content"])
    assert "Что хотел человек (его слова" in asked and "нарисуй тостера детективом" in asked
    assert "Заказ Славика художнику (слова человека вместе с тем, что он добавил от себя): тостер, один акцентный цвет" in asked
    rules = system["content"]
    assert rules.index("СНАЧАЛА СМЫСЛ") < rules.index("анатомия, лица") and rules.index('"order_check"') < rules.index('"defects": [{')


# ---- the adviser ----

async def test_an_adviser_that_hung_is_left_alone(tmp_path, monkeypatch):
    db = Database(tmp_path / "advice.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_model", "opencode-go/slow-one")
        await db.set_setting("style_coach_model", "opencode-go/quick-one")
        asked = []

        class LLM:
            settings = Settings(opencode_go_api_key="go")

            async def chat_complete(self, _messages, *, model, **_kw):
                asked.append(model)
                if "slow" in model:
                    raise asyncio.TimeoutError
                return {"content": "Кот сидит спиной к пустому залу. Он ждёт аплодисментов."}

        llm = LLM()
        for _ in range(2):
            idea = await art_evidence.concepts(db, llm, {"chat_id": CID}, "кот на сцене")
            assert "ждёт аплодисментов" in idea
        assert asked == ["opencode-go/slow-one", "opencode-go/quick-one", "opencode-go/quick-one"]
    finally:
        await db.close()


# ---- the caption strip ----

def _strip(colour, caption, size=(900, 600)):
    base = Image.new("RGB", size, colour)
    buf = io.BytesIO()
    base.save(buf, "PNG")
    out = Image.open(io.BytesIO(art_evidence.caption_strip(buf.getvalue(), caption)))
    assert out.crop((0, 0, *size)).tobytes() == base.tobytes(), "the picture itself stays untouched"
    return out


def test_caption_strip_continues_the_lower_edge():
    white, blue = _strip("white", "Топ"), _strip((20, 40, 160), "Топ")
    assert min(white.getpixel((2, white.height - 2))) > 220, "a white page goes on white, not into a black bar"
    r, g, b = blue.getpixel((2, blue.height - 2))
    assert b > r and max(r, g, b) < 60


def test_caption_breaks_at_the_end_of_a_phrase_and_keeps_every_word():
    from PIL import ImageFont

    caption = "Дело о пропавшем хлебе. Третий час ночи, а крошек всё ещё нет."
    font = ImageFont.truetype("DejaVuSans.ttf", 30)
    lines = art_evidence._caption_lines(caption, font, font.getlength(caption) * .7)
    assert lines == ["Дело о пропавшем хлебе.", "Третий час ночи, а крошек всё ещё нет."]
    assert " ".join(art_evidence._caption_lines(caption, font, 120)) == caption


def test_rare_signs_go_to_the_wider_font_and_emoji_are_named(monkeypatch):
    monkeypatch.setattr(art_evidence, "_CAPTION_FONTS", ("not-installed.ttf", "DejaVuSans.ttf"))
    assert art_evidence._caption_font("Топ ☺ → 10") == ("DejaVuSans.ttf", [])
    assert art_evidence.unsupported_signs("Ну ты и клоун 🤡") == ["🤡"]


# ---- dedicated Visual QA slot & adaptive heavy-scene Art Director timeout ----

@pytest.mark.asyncio
async def test_resolve_art_qa_model_decouples_qa_from_director_with_fallback(tmp_path):
    from slavik_bot.image_utils import resolve_art_director_model, resolve_art_qa_model

    db = Database(tmp_path / "qa_slot.db")
    await db.connect()
    try:
        st = Settings()
        st.cliproxy_api_key = "k"
        await db.set_setting("art_director_model", "gpt-6.3-astra")
        # Empty art_qa_model -> cleanly falls back to global art_director_model (ignoring per-chat director override)
        chat_ovr = {"chat_id": -1001, "allow_nsfw": 0, "supervisor_model_override": "gpt-6-luna"}
        assert await resolve_art_director_model(db, chat_ovr, st, include_chat_override=True) == "gpt-6-luna"
        assert await resolve_art_qa_model(db, chat_ovr, st) == "gpt-6.3-astra"

        # Explicit art_qa_model -> decouples Visual QA from Art Director
        await db.set_setting("art_qa_model", "gpt-6.1-terra")
        assert await resolve_art_qa_model(db, chat_ovr, st) == "gpt-6.1-terra"
        assert await resolve_art_director_model(db, {"chat_id": -1001}, st, include_chat_override=True) == "gpt-6.3-astra"

        # NSFW safety substitution still applies to strict IHKDEV QA models
        await db.set_setting("art_qa_model", "custom/gemini-4-helium")
        nsfw_qa = await resolve_art_qa_model(db, {"chat_id": -1002, "allow_nsfw": 1}, st)
        assert nsfw_qa != "custom/gemini-4-helium"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_art_director_uses_longer_timeout_for_heavy_multi_ref_scenes(tmp_path):
    db = Database(tmp_path / "dir_to.db")
    await db.connect()
    try:
        st = Settings()
        st.cliproxy_api_key = "k"
        await db.set_setting("art_director_model", "gpt-6.3-astra")
        seen_calls: list[tuple[float, str]] = []

        class FakeLLM:
            async def chat_complete(self, messages, *, model=None, timeout=None, reasoning_effort=None, **kwargs):
                seen_calls.append((float(timeout), str(reasoning_effort)))
                return {"content": '{"prompt":"Clean full-bleed anime scene.","cast":[],"staging":[],"checklist":[]}'}

        pipe = ArtPipeline(settings=st, db=db, llm=FakeLLM(), sender=None)
        tiny_img = (_png(1), "image/png")
        # Normal scene (1 ref) -> medium effort, 75s timeout
        await pipe.run_prompt_master(
            "Кот на окне", {"chat_id": CID}, "Embro", [],
            ref_images=[tiny_img], ref_image_labels=["Cat"],
        )
        # Medium-heavy scene (4 refs, short prompt) -> medium effort, 75s timeout
        await pipe.run_prompt_master(
            "Четверо друзей за столом", {"chat_id": CID}, "Embro", [],
            ref_images=[tiny_img] * 4, ref_image_labels=["A", "B", "C", "D"],
        )
        # Mega-crowd scene (5+ refs, e.g. 25-hero feast) -> low effort, crisp 65s primary failover cap
        await pipe.run_prompt_master(
            "Огромное новогоднее застолье 25 друзей", {"chat_id": CID}, "Embro", [],
            ref_images=[tiny_img] * 5, ref_image_labels=["A", "B", "C", "D", "E"],
        )
        assert seen_calls[0] == (115.0, "medium")
        assert seen_calls[1] == (115.0, "medium")
        assert seen_calls[2] == (115.0, "medium")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stage_review_uses_art_qa_model_independently_of_director(tmp_path):
    from slavik_bot import art_run_stages
    from slavik_bot.art_base import ArtJob

    seen_vis: list[str] = []

    async def fake_qa(self, img, mime, prompt, vis_model, allow_nsfw, **kw):
        seen_vis.append(vis_model)
        return True, ""

    db = Database(tmp_path / "stage_qa.db")
    await db.connect()
    try:
        st = Settings()
        st.cliproxy_api_key = "k"
        await db.set_setting("art_director_model", "gpt-6.3-astra")
        await db.set_setting("art_qa_model", "gpt-6.1-terra")
        await db.set_setting("visual_qa_enabled", "1")
        pipe = ArtPipeline(settings=st, db=db, llm=NS(), sender=None)
        pipe.visual_qa_check = fake_qa.__get__(pipe, ArtPipeline)
        job = ArtJob(job_id="qa1", chat_id=CID, user_id=1, user_name="Embro", raw_request="кот")
        run = NS(
            job=job, chat={"chat_id": CID, "allow_nsfw": 0},
            img_bytes=_png(1), mime="image/png", scene_prompt="A cat",
            allow_nsfw=False, reply_to_msg_id=0, img_model="gpt-image-2.6",
            plan_checklist=[], ref_images=[], ref_labels=[], slots=[],
            ref_notes_clean="", edit_mode=False, expected_people_all=[],
            unresolved_people=[], order_ctx="", plan={}, as_sticker=False,
        )
        await art_run_stages.stage_review_and_repair(pipe, run)
        assert seen_vis == ["gpt-6.1-terra"]
    finally:
        await db.close()


# ---- original character fidelity & multi-cast isolation crop guard ----

@pytest.mark.asyncio
async def test_art_director_locks_original_character_fidelity_when_refs_present(tmp_path):
    db = Database(tmp_path / "orig_fid.db")
    await db.connect()
    try:
        st = Settings()
        st.cliproxy_api_key = "k"
        seen_sys: list[str] = []

        class FakeLLM:
            async def chat_complete(self, messages, **kwargs):
                seen_sys.append(messages[0]["content"])
                return {"content": '{"prompt":"Clean scene.","cast":[],"staging":[],"checklist":[]}'}

        pipe = ArtPipeline(settings=st, db=db, llm=FakeLLM(), sender=None)
        await pipe.run_prompt_master(
            "Рия дарит подарок Шпиону", {"chat_id": CID}, "Embro", [],
            ref_images=[(_png(1), "image/png")], ref_image_labels=["Image 1: Рия"],
        )
        sys_txt = seen_sys[0]
        assert "СОХРАННОСТЬ ОРИГИНАЛА" in sys_txt
        assert "НЕ переделывай их самовольно в chibi, sticker-like" in sys_txt
        assert "если из Image N нужны и другие герои — НЕ добавляй слот N в `crops`" in sys_txt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_apply_direction_skips_isolation_crop_when_multiple_cast_entries_share_slot():
    from slavik_bot.art_base import _ArtRefs

    def _make_refs():
        return _ArtRefs(
            slots=[1, 2],
            images=[(_png(1, size=(400, 400)), "image/png"), (_png(2, size=(600, 400)), "image/png")],
            labels=["Image #1: Nyawka", "Image #2: Group photo"],
            gen_labels=["Image #1: Nyawka", "Image #2: Group photo"],
            entries=[{"kind": "chat_msg", "msg_id": 1}, {"kind": "chat_msg", "msg_id": 2}],
            sources=["chat#1", "chat#2"],
            context=[],
            gaps="",
            gaps_en="",
            loaded=[],
            unresolved=[],
            uids=[],
            names=[],
        )

    # Case 1 (#841034 regression): 2+ cast entries rely on Image 2 -> MUST NOT crop away the other characters!
    refs_multi = _make_refs()
    orig_bytes = refs_multi.images[1][0]
    plan_multi = {
        "crops": [{"slot": 2, "operation": "isolate_subject", "subject": "Riya", "reason": "multiple characters", "box": [550, 200, 780, 750]}],
        "cast": [
            "Riya: blonde woman right of center in Image 2",
            "Moustached Spy: man on the right in Image 2",
        ],
    }
    cropped_multi = await refs_multi.apply_direction(plan_multi, edit_mode=False)
    assert cropped_multi == []
    assert refs_multi.images[1][0] == orig_bytes
    assert "crop" not in refs_multi.entries[1]

    # Case 2: Only 1 cast entry uses Image 2 -> valid single-subject isolation crop still runs cleanly!
    refs_single = _make_refs()
    plan_single = {
        "crops": [{"slot": 2, "operation": "isolate_subject", "subject": "Riya", "reason": "multiple characters", "box": [550, 200, 780, 750]}],
        "cast": [
            "Nyawka: catgirl from Image 1",
            "Riya: blonde woman right of center in Image 2",
        ],
    }
    cropped_single = await refs_single.apply_direction(plan_single, edit_mode=False)
    assert cropped_single == [2]
    assert refs_single.entries[1]["crop"] == [550, 200, 780, 750]
