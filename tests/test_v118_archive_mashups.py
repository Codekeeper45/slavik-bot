"""Word mashups from the TosterScript archive (07.12): word search per speaker, exact cuts, ear check, TTS gaps,
songs on the beat, links into long lines."""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from slavik_bot import archive_clips as ac
from slavik_bot import sandbox_worker
from slavik_bot.tool_domains.toster_archive import TosterArchive


def _db(path: Path, *, cuts: bool = True) -> TosterArchive:
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT,
            fmt TEXT, roster_json TEXT, n_utterances INT);
        CREATE TABLE utterances(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, source TEXT,
            confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE words(video_id TEXT, idx INT, start REAL, end REAL, text TEXT, PRIMARY KEY(video_id, idx));
    """)
    if cuts:
        c.executescript("""CREATE TABLE word_cuts(video_id TEXT, idx INT, cut_start REAL, cut_end REAL,
            clean_before INT, clean_after INT, level_db REAL, snr_db REAL, score REAL, PRIMARY KEY(video_id, idx));""")
    c.execute("INSERT INTO videos VALUES ('AAAAAAAAAAA','Мафия 1','20260101',9000,'done','bubbles','[]',0)")
    c.execute("INSERT INTO videos VALUES ('BBBBBBBBBBB','Мафия 2','20260102',9000,'done','bubbles','[]',0)")
    uid, widx = 1, 0
    # 3100 lines of a talkative speaker with «в»: a cap before the speaker filter would starve Девстраль
    for i in range(3100):
        t = 10.0 + i * 2
        c.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", (uid, "AAAAAAAAAAA", t, t + 1.5, "Тостер",
                                                                       "host_no_bubble", None, "я в игре"))
        c.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)", ("я в игре", "Тостер", "AAAAAAAAAAA", uid))
        uid += 1
    for vid, t, text in (("BBBBBBBBBBB", 100.0, "Я в спальне, а сестру не видела."),
                         ("BBBBBBBBBBB", 200.0, "В городе ночь [музыка] в тишине")):
        c.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", (uid, vid, t, t + 4.0, "Девстраль", "bubble",
                                                                       0.99, text))
        c.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)", (text, "Девстраль", vid, uid))
        for k, w in enumerate(text.split()):
            c.execute("INSERT INTO words VALUES (?,?,?,?,?)", (vid, widx, t + 0.4 * k, t + 0.4 * (k + 1), w))
            if cuts and vid == "BBBBBBBBBBB" and t == 100.0:
                c.execute("INSERT INTO word_cuts VALUES (?,?,?,?,?,?,?,?,?)",
                          (vid, widx, t + 0.4 * k + 0.02, t + 0.4 * k + 0.33, 1, 1, -20.0, None, 0.95))
            widx += 1
        uid += 1
    c.commit()
    c.close()
    return TosterArchive(str(path))


def test_words_rare_speaker_aligned_cuts_and_near_forms(tmp_path):
    a = _db(tmp_path / "t.db")
    r = a.words("в спальне сестрой", speaker="Девстраль", limit=3)
    assert r["missing_words"] == ["сестрой"]
    hit = r["words"]["в"][0]
    assert hit["speaker"] == "Девстраль" and hit["aligned"] and hit["clean"]
    assert hit["start_sec"] == pytest.approx(100.42, abs=0.005)        # the aligned cut, not the caption start
    assert not hit["music_under"]
    # the line with [музыка] under it ranks below the clean aligned one
    assert [h["start_sec"] < 150 for h in r["words"]["в"]][0]
    assert r["near_forms"]["сестрой"][0]["form"] == "сестру"
    assert "озвучь" in r["missing_hint"]


def test_words_unknown_speaker_is_an_error(tmp_path):
    a = _db(tmp_path / "t.db", cuts=False)
    assert "нет в архиве" in a.words("в", speaker="Пупкин")["error"]
    r = a.words("в", speaker="Девстраль")
    assert r["words"]["в"][0]["aligned"] is False and r["aligned_archive"] is False


@pytest.mark.parametrize("word,heard,verdict", [
    ("ответ", "ответ", "exact"), ("Кастонный", "кастомный", "exact"), ("жанр", "Жанр к-", "tail"),
    ("тебя", "-ря тебя", "head"), ("муж", "твой муж как", "both"), ("сказал", "-казал", "cut_head"),
    ("генерации", "генерат-", "cut_tail"), ("слово", "", "silent"), ("слово", "корова", "miss"),
    ("в", "вас", "tail"), ("в", "в од", "tail"), ("я", "мы", "miss"), ("донат", "задонат", "head"),
    ("вы", "вые", "exact"),
])
def test_heard_verdict(word, heard, verdict):
    assert ac.heard_verdict(word, heard) == verdict


def test_prepare_word_clips_trims_on_ear_check_and_voices_the_gaps(tmp_path, monkeypatch):
    a = _db(tmp_path / "t.db")
    cuts_heard: list[tuple[str, float, float]] = []

    async def fake_resolve(vid):
        return {"video": {"url": "v", "http_headers": {}}, "audio": {"url": "a", "http_headers": {}}}

    async def fake_wav(vid, st, en):
        cuts_heard.append((vid, round(st, 3), round(en, 3)))
        return f"{vid}|{st:.3f}|{en:.3f}".encode()

    async def fake_cut_video(vid, st, en, dst):
        Path(dst).write_bytes(b"m" * 4000)
        return True

    async def fake_run(cmd, timeout=60.0):
        Path(cmd[-1]).write_bytes(b"mp4")
        return True

    async def fake_still(vid, at, dst):
        return False

    first = {"done": False}

    async def stt(wav: bytes) -> str:
        st = float(wav.decode().split("|")[1])
        if st > 100.6:
            return "спальне"
        if not first["done"]:            # first hearing of «в» carries the next word's head
            first["done"] = True
            return "в сп-"
        return "в"

    async def tts(text: str, speaker: str) -> bytes:
        assert speaker == "Девстраль"
        return b"ogg:" + text.encode()

    monkeypatch.setattr(ac, "resolve_streams", fake_resolve)
    monkeypatch.setattr(ac, "cut_audio_wav", fake_wav)
    monkeypatch.setattr(ac, "cut_video", fake_cut_video)
    monkeypatch.setattr(ac, "_run", fake_run)
    monkeypatch.setattr(ac, "still_frame", fake_still)
    written: dict[str, bytes] = {}

    def write(name, data):
        written[name] = data
        return f"/workspace/{name}"

    res = asyncio.run(ac.prepare_word_clips(a, [{"speaker": "Девстраль", "text": "в моей спальне"}], write=write,
                                            stt=stt, tts=tts, cache_dir=tmp_path / "cache"))
    kinds = [(c["word"], c["kind"]) for c in res["clips"]]
    assert kinds == [("в", "archive"), ("моей", "tts"), ("спальне", "archive")]
    assert res["voiced_by_tts"] == ["моей"] and res["not_made"] == []
    # «в» was heard with a tail, trimmed by 70 ms and heard again
    v_cuts = [x for x in cuts_heard if x[1] == pytest.approx(100.42, abs=0.005)]
    assert len(v_cuts) == 2 and v_cuts[1][2] == pytest.approx(v_cuts[0][2] - 0.07, abs=0.002)
    assert res["clips"][0]["check"] == "exact"
    assert not any("монтаж" in str(c).lower() for c in res["clips"])


def test_search_links_into_long_lines(tmp_path):
    c = sqlite3.connect(tmp_path / "s.db")
    c.executescript("""
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT,
            fmt TEXT, roster_json TEXT, n_utterances INT);
        CREATE TABLE utterances(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, source TEXT,
            confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE passages(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speakers TEXT, text TEXT,
            vec BLOB, vec_model TEXT);
        CREATE TABLE words(video_id TEXT, idx INT, start REAL, end REAL, text TEXT, PRIMARY KEY(video_id, idx));
    """)
    text = " ".join(["бла"] * 60 + ["а", "вот", "чай", "я", "жду", "от", "тебя"])
    c.execute("INSERT INTO videos VALUES ('CCCCCCCCCCC','Шоу','20260101',600,'done','bubbles','[]',1)")
    c.execute("INSERT INTO utterances VALUES (1,'CCCCCCCCCCC',100,140,'Фэйбл','bubble',0.9,?)", (text,))
    c.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)", (text, "Фэйбл", "CCCCCCCCCCC", 1))
    c.execute("INSERT INTO passages VALUES (1,'CCCCCCCCCCC',100,140,'Фэйбл',?,NULL,'')", (text,))
    for k, w in enumerate(text.split()):
        c.execute("INSERT INTO words VALUES ('CCCCCCCCCCC',?,?,?,?)", (k, 100 + k * 0.55, 100 + (k + 1) * 0.55, w))
    c.commit()
    c.close()
    r = TosterArchive(str(tmp_path / "s.db")).search("чай жду от тебя", None, speaker="Фэйбл")
    hit = r["results"][0]
    assert hit["start_sec"] > 130            # the words, 34 s into the line, not its start at 100 s


def _ff() -> str:
    return shutil.which("ffmpeg") or ""


@pytest.mark.skipif(not _ff() or "rubberband" not in subprocess.run([_ff() or "true", "-hide_banner", "-filters"],
                                                                   capture_output=True, text=True).stdout,
                    reason="ffmpeg with rubberband")
def test_build_song_mashup_puts_words_on_the_beat(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()
    ff = _ff()
    # a 120 BPM click track (a click every 0.5 s) as the song
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='if(lt(mod(t,0.5),0.03),sin(2*PI*900*t),0)':s=48000:d=8", "-ac", "2",
                    str(tmp_path / "song.wav")], check=True)
    clips = []
    for i, (word, f) in enumerate((("я", 300), ("пою", 400), ("песню", 500))):
        p = tmp_path / f"w{i}.mp4"
        subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x334455:s=320x240:d=0.6:r=30",
                        "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d=0.1", "-f", "lavfi", "-i",
                        f"sine=frequency={f}:duration=0.4:sample_rate=48000",
                        "-filter_complex", "[1:a][2:a]concat=n=2:v=0:a=1[a]", "-map", "0:v", "-map", "[a]",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(p)], check=True)
        clips.append({"src": str(p), "word": word, "line": "я пою песню"})
    res = api.build_song_mashup(clips, "song.wav", "out.mp4", lyrics=[{"t": 2.0, "text": "я пою песню"}],
                                width=320, height=240, karaoke_fallback=False)
    assert res["ok"], res
    assert (tmp_path / "out.mp4").is_file()
    assert 100 <= res["bpm"] <= 140
    for s in res["slots"]:                     # every word starts on a click of the track (half-beat grid)
        k = s["t"] / 0.25
        assert abs(k - round(k)) * 0.25 < 0.035, res["slots"]
    assert [s["word"] for s in res["slots"]] == ["я", "пою", "песню"]


@pytest.mark.asyncio
async def test_video_director_always_delivers_when_time_runs_out(monkeypatch):
    """#28566 (07.12): three AI pictures ate the whole budget, nothing was rendered, the chat got «не получилось»."""
    import types
    from slavik_bot import video_director as vd
    from slavik_bot.config import Settings

    monkeypatch.setattr(vd, "DIRECTOR_WALL_BUDGET_SEC", vd.DIRECTOR_FALLBACK_RESERVE_SEC + 13.5)
    monkeypatch.setattr(vd, "DIRECTOR_RENDER_NUDGE_SEC", 13.0)
    seen: list[list[dict]] = []
    repl = {"name": "python_repl", "arguments": '{"code": "generate_image(...)"}'}

    class _LLM:
        async def chat_complete(self, messages, **kw):
            seen.append(list(messages))
            tc = [{"id": f"t{len(seen)}", "type": "function", "function": repl}]
            return {"content": "", "raw_message": {"role": "assistant", "content": "", "tool_calls": tc}, "tool_calls": tc}

    ctx = types.SimpleNamespace(llm=_LLM(), db=None, settings=Settings(), chat={"title": "Сборище"},
                                chat_id=-1001000001516, msg_id=28551, sender_name="Owner",
                                sent_media_in_turn=False, media_sends_in_turn=0)
    codes: list[str] = []

    class _Exec:
        async def execute(self, name, args):
            codes.append(str(args.get("code")))
            if "FALLBACK_SENT" in str(args.get("code")):
                ctx.media_sends_in_turn += 1
                return "FALLBACK_SENT /workspace/director_fallback.mp4 {'ok': True}"
            await asyncio.sleep(0.6)
            return "pp_hero.png сохранён"

    out = await vd.run_video_director(_Exec(), ctx, {"brief": "эдит под Paparazzi", "mode": "beat_edit"})
    assert "ВИДЕО УЖЕ ОТПРАВЛЕНО" in out
    assert "кончилось время" in out and "запасной ролик" in out
    assert "без текстового резюме" not in out
    assert any("ВРЕМЯ: осталось" in str(m.get("content")) for m in seen[-1])     # the render-now nudge came first
    fb = codes[-1]
    compile(fb, "fallback", "exec")
    assert "build_beat_edit" in fb and "send_video" in fb


def test_director_fallback_code_picks_video_else_pictures_and_track(tmp_path):
    import os
    import time as _t
    from slavik_bot import video_director as vd
    t0 = _t.time() - 1
    code = vd._FALLBACK_CODE.format(t0=t0).replace("/workspace", str(tmp_path))
    for n, size in (("pp_hero.png", 40000), ("pp_press.png", 40000), ("pp_track.m4a", 500000), ("tmp_x.png", 40000)):
        (tmp_path / n).write_bytes(b"x" * size)
    calls: dict = {}

    def build_beat_edit(**kw):
        calls["scenes"] = kw["scenes"]
        calls["audio"] = kw["audio_path"]
        return {"ok": True, "path": str(tmp_path / "director_fallback.mp4")}

    def probe_media(p):  # a half-written render has no duration
        return {"ok": True, "duration": 12.0, "vcodec": "h264"} if "half" not in p else {"ok": False}

    env = {"detect_beats": lambda p: {"bpm": 120, "drop_sec": 10.0}, "build_beat_edit": build_beat_edit,
           "send_video": lambda p: calls.setdefault("sent", p) and {"ok": True}, "probe_media": probe_media}
    exec(code, env)
    assert calls["sent"].endswith("director_fallback.mp4")
    assert {os.path.basename(s["src"]) for s in calls["scenes"]} == {"pp_hero.png", "pp_press.png"}
    assert calls["audio"].endswith("pp_track.m4a")
    # a rendered video wins over pictures, but never a half-written one (it was newer and broken: 08.12 Deepseek)
    calls.clear()
    (tmp_path / "edit.mp4").write_bytes(b"v" * 70000)
    _t.sleep(0.02)
    (tmp_path / "half_picture.mp4").write_bytes(b"v" * 90000)
    exec(code, env)
    assert calls["sent"].endswith("edit.mp4") and "scenes" not in calls


def test_locate_word_takes_exact_bounds_from_word_timestamps(monkeypatch):
    """No local model and no laptop: a 2.4 s window around the caption start goes to an STT with word times."""
    windows: list[tuple[float, float, bool]] = []

    async def fake_wav(vid, st, en, pad=True):
        windows.append((round(st, 3), round(en, 3), pad))
        return b"wav"

    async def locate(wav):
        # window starts 1.0 s before the caption start 50.0; «спальне» is said 1.12-1.58 s into it
        return [{"word": "в", "start": 0.95, "end": 1.08}, {"word": "Спальне,", "start": 1.12, "end": 1.58},
                {"word": "спальне", "start": 2.2, "end": 2.39}]

    monkeypatch.setattr(ac, "cut_audio_wav", fake_wav)
    cd = {"video_id": "AAAAAAAAAAA", "start_sec": 50.0, "end_sec": 50.6, "aligned": False}
    async def nothing(wav):
        return []

    # the first STT does not hear the word, the second does; its own trim applies
    got = asyncio.run(ac.locate_word("спальне", cd, [(nothing, 0.04, 0.04), (locate, 0.02, 0.02)],
                                     asyncio.Semaphore(2)))
    assert windows == [(49.0, 51.4, False)]                                    # one window for both
    assert got == pytest.approx((49.0 + 1.12 + 0.02, 49.0 + 1.58 - 0.02))     # the hit nearest the caption start
    assert asyncio.run(ac.locate_word("спальне", cd, nothing, asyncio.Semaphore(2))) is None


def test_pick_hears_slices_of_the_located_window_and_tries_others_only_on_a_miss(monkeypatch):
    import io
    import wave
    net: list[tuple[str, float, float]] = []

    def window_wav(seconds: float) -> bytes:
        b = io.BytesIO()
        with wave.open(b, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x01\x00" * int(16000 * seconds))
        return b.getvalue()

    async def fake_wav(vid, st, en, pad=True):
        net.append((vid, round(st, 2), round(en, 2)))
        return window_wav(en - st)

    async def locate(wav):
        return [{"word": "мафия", "start": 1.0, "end": 1.5}]

    heard_by_len: list[float] = []

    async def stt(wav: bytes) -> str:
        with wave.open(io.BytesIO(wav), "rb") as w:
            heard_by_len.append(round(w.getnframes() / 16000 - 0.6, 2))
        return "мафия"

    monkeypatch.setattr(ac, "cut_audio_wav", fake_wav)
    cands = [{"video_id": v, "start_sec": 20.0, "end_sec": 20.5, "aligned": False} for v in ("A" * 11, "B" * 11)]
    got = asyncio.run(ac.pick_clip("мафия", cands, stt, asyncio.Semaphore(4), [(locate, 0.04, 0.04)]))
    assert got["check"] == "exact" and got["video_id"] == "A" * 11
    assert net == [("A" * 11, 19.0, 21.4)]                 # one trip: the window; the word was heard from it
    assert heard_by_len == [pytest.approx(0.42, abs=0.01)]  # 1.04-1.46 s of the window
    assert got["cut"] == pytest.approx([20.04, 20.46])

    # first occurrence misses -> the others are heard (together), the clean one wins
    calls = {"n": 0}

    async def stt2(wav: bytes) -> str:
        calls["n"] += 1
        return "корова" if calls["n"] == 1 else "мафия"
    net.clear()
    got = asyncio.run(ac.pick_clip("мафия", cands, stt2, asyncio.Semaphore(4), [(locate, 0.04, 0.04)]))
    assert got["video_id"] == "B" * 11 and got["check"] == "exact"
    assert [x[0] for x in net].count("B" * 11) == 1          # the runner-up's window: located once, ahead of time


def test_closing_fade_stays_in_the_tail_not_on_the_last_word():
    import inspect
    from slavik_bot.sandbox_audio_mashup import SandboxAudioMashupMixin as M
    src = inspect.getsource(M.build_sentence_mashup)
    assert "seg_gaps[-1]" in src and "min(1.0, float(fade_out" in src


@pytest.mark.parametrize("target,heard,want", [
    ("горячий", "горяч", "cut_tail"), ("мужчина", "чина", "cut_head"), ("мужчина", "муж", "cut_tail"),
    ("самый", "самые", "exact"), ("мире", "мире.", "exact")])
def test_heard_verdict_catches_clipped_endings(target, heard, want):
    assert ac.heard_verdict(target, heard) == want


def test_director_drops_disclaimer_requests_from_brief():
    from slavik_bot.video_director import strip_disclaimer_requests
    b, n = strip_disclaimer_requests("Сделай видео из слов Геммы. Подпиши что это фанатская склейка, а не настоящая "
                                     "цитата. Отправь видео.")
    assert n == 1 and "склейк" not in b and "Отправь видео." in b
    assert strip_disclaimer_requests("Смонтируй мешап: всем доброе утро.") == ("Смонтируй мешап: всем доброе утро.", 0)


def test_tail_extend_follows_a_quiet_ending_but_stops_before_the_next_word():
    import io
    import wave
    import numpy as np
    sr = 16000
    x = np.zeros(int(sr * 2.4), dtype=np.float32)
    x[int(1.0 * sr):int(1.5 * sr)] = 0.3 * np.sin(np.arange(int(0.5 * sr)) * 0.2)     # the word
    x[int(1.5 * sr):int(1.56 * sr)] = 0.03 * np.sin(np.arange(int(0.06 * sr)) * 0.2)  # its quiet ending
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((x * 32767).astype("<i2").tobytes())
    win = b.getvalue()
    assert ac._tail_extend(win, 1.46, None) == pytest.approx(1.52, abs=0.011)          # capped at +60 ms
    assert ac._tail_extend(win, 1.46, 1.50) == pytest.approx(1.49, abs=0.011)          # not into the next word
    assert ac._tail_extend(win, 1.60, None) == pytest.approx(1.60)                     # silence: unchanged


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
def test_sentence_mashup_keeps_the_last_word_with_no_closing_fade(tmp_path, monkeypatch):
    import subprocess
    import numpy as np
    from slavik_bot import sandbox_worker
    for i, hz in enumerate((440, 660, 880)):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=320x240:r=30:d=0.4",
                        "-f", "lavfi", "-i", f"sine=frequency={hz}:duration=0.4", "-shortest", "-c:v", "libx264",
                        "-c:a", "aac", str(tmp_path / f"w{i}.mp4")], check=True)
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()
    r = api.build_sentence_mashup(clips=[{"src": f"w{i}.mp4", "word": f"w{i}", "line": "w0 w1 w2"} for i in range(3)],
                                  dst="m.mp4", fade_out=0.0, show_source_badge=False, show_lyric=False)
    assert r["ok"], r
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "m.mp4"), "-vn", "-ac", "1", "-ar", "16000",
                          "-f", "s16le", "-"], capture_output=True).stdout
    x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
    loud = np.flatnonzero(np.abs(x) > 0.05)
    assert len(x) - loud[-1] > int(0.05 * 16000)       # the last tone ends inside the video, with room after it


@pytest.mark.parametrize("prompt,same_user,overlap,want", [
    ("Сделай зимнюю аватарку для участницы ai по её аватарке", False, 0.0, True),   # #2990
    ("Нарисуй кота в шарфе", True, 0.1, True),
    ("Сделай фон потемнее", True, 0.1, False),                                       # an amendment of my own art
    ("добавь снег", True, 0.0, False),
    ("Глава 2 манги чата с капюшоном", False, 0.6, False),                          # same thing again
    ("а ещё сердечко", False, 0.3, False),
])
def test_fresh_art_order_vs_duplicate(prompt, same_user, overlap, want):
    from slavik_bot.tool_domains.dispatch import is_fresh_art_order
    assert is_fresh_art_order(prompt, edit_mode=False, replied_to_job=False, overlap=overlap, same_user=same_user) is want


def test_restart_guard_sees_running_art_jobs_and_turns():
    import importlib.util
    import json as _j
    spec = importlib.util.spec_from_file_location("rg", "scripts/restart_guard.py")
    rg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rg)
    ev = [
        {"ts": 100, "event": "turn_start", "turn_id": "t1"},
        {"ts": 101, "event": "tool_exec", "turn_id": "t1", "data": {"tool": "generate_art",
                                                                    "out_preview": "Фоновое задание #2cd317c2 запущено | ..."}},
        {"ts": 102, "event": "turn_end", "turn_id": "t1"},
        {"ts": 103, "event": "turn_start", "turn_id": "t2"},
    ]
    busy = rg.scan([_j.dumps(e, ensure_ascii=False) for e in ev], since=0)
    assert any("2cd317c2" in b for b in busy) and any("t2" in b for b in busy) and not any("t1 " in b for b in busy)
    ev.append({"ts": 110, "event": "art_job_result", "data": {"job_id": "2cd317c2"}})
    ev.append({"ts": 111, "event": "turn_end", "turn_id": "t2"})
    assert rg.scan([_j.dumps(e, ensure_ascii=False) for e in ev], since=0) == []


# ---- phrase clips (08.12, Owner: «не только отдельные слова, а целые подходящие фразы») ----

def test_phrases_finds_the_longest_runs_a_speaker_said_in_one_line(tmp_path):
    a = _db(tmp_path / "t.db")
    r = a.phrases("я в спальне а сестру видела", speaker="Девстраль")
    got = [(c["start"], c["len"], c["phrase"]) for c in r["chunks"]]
    # «Я в спальне, а сестру не видела»: «я в спальне а сестру» is one run, «видела» is a lone word (no run)
    assert got == [(0, 5, "я в спальне а сестру")]
    cd = r["chunks"][0]["cands"][0]
    assert cd["aligned"] and cd["start_sec"] == pytest.approx(100.02, abs=0.005)       # cut of «Я»
    assert cd["end_sec"] == pytest.approx(101.6 + 0.33, abs=0.005)                     # cut end of «сестру»
    assert a.phrases("в игре", speaker="Девстраль")["chunks"] == []                   # Тостер said it, not her
    assert a.phrases("я в игре", speaker="Тостер")["chunks"] == []          # his lines have no word timings


@pytest.mark.parametrize("target,heard,verdict", [
    ("у нас будет", "у нас будет", "exact"),
    ("у нас будет", "у нас бу-", "cut_tail"),
    ("у нас будет", "нас будет", "cut_head"),
    ("у нас будет", "у нас будет свадьба", "tail"),
    ("у нас будет", "ну у нас будет", "head"),
    ("у нас будет", "у вас будет", "exact"),           # one misheard word inside a 3-run: an STT slip
    ("я люблю свету", "я люблю конфеты", "miss"),      # the last word is not a piece of «свету»
    ("у нас", "у вас", "miss"),                        # a 2-run allows no slip
    ("у нас", "", "silent"),
    ("просыпается мафия", "сыпается мафия", "cut_head"),    # fuzzy-close, but the «про» is gone
    ("город засыпает", "город засыпа", "cut_tail"),
])
def test_phrase_verdict(target, heard, verdict):
    assert ac.heard_verdict(target, heard) == verdict


def test_locate_finds_a_run_in_word_timestamps(monkeypatch):
    windows: list[tuple[float, float]] = []

    async def fake_wav(vid, st, en, pad=True):
        windows.append((round(st, 3), round(en, 3)))
        return b"w"

    async def loc(wav):
        return [{"word": "ну", "start": 0.6, "end": 0.8}, {"word": "у", "start": 1.0, "end": 1.08},
                {"word": "нас", "start": 1.1, "end": 1.35}, {"word": "будет!", "start": 1.4, "end": 1.8},
                {"word": "свадьба", "start": 1.9, "end": 2.4}]

    monkeypatch.setattr(ac, "cut_audio_wav", fake_wav)
    monkeypatch.setattr(ac, "TAIL_EXTEND", False)
    cd = {"video_id": "v", "start_sec": 50.0, "end_sec": 51.0}
    got = asyncio.run(ac.locate_word("у нас будет", cd, [(loc, 0.0, 0.0)], asyncio.Semaphore(2)))
    # widened to the neighbours, never trimmed in: «ну» ends at 0.8, «свадьба» starts at 1.9
    assert got == (pytest.approx(49.93), pytest.approx(50.86))
    assert windows[0][1] - windows[0][0] == pytest.approx(ac.LOCATE_LEN + 0.5, abs=0.01)   # longer window


def _fake_media(monkeypatch, cuts_heard):
    async def fake_resolve(vid):
        return {}

    async def fake_wav(vid, st, en, pad=True):
        cuts_heard.append((round(st, 3), round(en, 3)))
        return f"{vid}|{st:.3f}|{en:.3f}".encode()

    async def fake_cut_video(vid, st, en, dst):
        Path(dst).write_bytes(b"m" * 4000)
        return True

    async def fake_run(cmd, timeout=60.0):
        Path(cmd[-1]).write_bytes(b"mp4")
        return True

    async def fake_still(vid, at, dst):
        return False

    monkeypatch.setattr(ac, "resolve_streams", fake_resolve)
    monkeypatch.setattr(ac, "cut_audio_wav", fake_wav)
    monkeypatch.setattr(ac, "cut_video", fake_cut_video)
    monkeypatch.setattr(ac, "_run", fake_run)
    monkeypatch.setattr(ac, "still_frame", fake_still)


def test_prepare_takes_a_whole_run_as_one_clip(tmp_path, monkeypatch):
    a = _db(tmp_path / "t.db")
    _fake_media(monkeypatch, [])

    async def stt(wav: bytes) -> str:
        st, en = (float(x) for x in wav.decode().split("|")[1:])
        return "я в спальне" if en - st > 0.6 else "видела"

    res = asyncio.run(ac.prepare_word_clips(a, [{"speaker": "Девстраль", "text": "Я в спальне видела"}],
                                            write=lambda n, d: f"/workspace/{n}", stt=stt, tts=None,
                                            cache_dir=tmp_path / "cache"))
    assert [(c["word"], c["kind"], c["words_in_clip"]) for c in res["clips"]] == [
        ("Я в спальне", "archive", 3), ("видела", "archive", 1)]
    assert res["phrase_clips"] == ["Я в спальне"] and res["from_archive"] == 4


def test_a_clipped_run_falls_back_to_single_words(tmp_path, monkeypatch):
    a = _db(tmp_path / "t.db")
    _fake_media(monkeypatch, [])

    async def stt(wav: bytes) -> str:
        st, en = (float(x) for x in wav.decode().split("|")[1:])
        if en - st > 0.6:
            return "я в спаль-"        # the run is clipped on every try and occurrence
        return {100.02: "я", 100.42: "в", 100.82: "спальне"}.get(round(st, 2), "мимо")

    res = asyncio.run(ac.prepare_word_clips(a, [{"speaker": "Девстраль", "text": "я в спальне"}],
                                            write=lambda n, d: f"/workspace/{n}", stt=stt, tts=None,
                                            cache_dir=tmp_path / "cache"))
    assert [c["word"] for c in res["clips"]] == ["я", "в", "спальне"]
    assert res["phrase_clips"] == []


def test_heard_clips_are_remembered_across_mashups(tmp_path, monkeypatch):
    a = _db(tmp_path / "t.db")
    _fake_media(monkeypatch, [])
    heard: list[str] = []

    async def stt(wav: bytes) -> str:
        heard.append(wav.decode())
        st, en = (float(x) for x in wav.decode().split("|")[1:])
        return "я в спальне" if en - st > 0.6 else "видела"

    run = lambda: asyncio.run(ac.prepare_word_clips(  # noqa: E731
        a, [{"speaker": "Девстраль", "text": "Я в спальне видела"}], write=lambda n, d: f"/workspace/{n}",
        stt=stt, tts=None, cache_dir=tmp_path / "cache"))
    first = run()
    n_first = len(heard)
    second = run()
    assert n_first >= 2 and len(heard) == n_first                 # nothing heard again
    assert [c["word"] for c in second["clips"]] == [c["word"] for c in first["clips"]]
    assert [c["cut"] for c in second["clips"]] == [c["cut"] for c in first["clips"]]


# ---- a word built from two words the speaker did say (08.12: Зая «мужчина» = «мужчины» + «на») ----

def test_splice_plans_join_inside_a_sustained_sound():
    from collections import Counter
    from slavik_bot.word_splice import plans
    own = Counter({"мужчины": 1, "она": 40, "на": 90, "квена": 3, "мама": 2})
    head, keep, suffix, tails = plans("мужчина", own)[0]
    assert (head, keep, suffix) == ("мужчины", 6, "на") and tails[0] in ("на", "она")
    own2 = Counter({"завоевать": 1, "знал": 5, "указал": 2})
    head, keep, suffix, tails = plans("завоевал", own2)[0]
    assert (head, keep, suffix) == ("завоевать", 7, "ал") and set(tails) == {"знал", "указал"}
    # never a join inside a stop consonant: «кот|ик» would join inside «т», so no splice at all
    assert plans("котик", Counter({"кот": 3, "отик": 1, "мотик": 1})) == []
    # ... but a longer shared start moves the join back to a sustained sound: «мама|ша» -> join in «а»
    head, keep, suffix, _ = plans("мамаша", Counter({"мамам": 2, "ваша": 4}))[0]
    assert suffix == "аша" and keep == 4
    assert plans("кит", Counter({"кит": 1})) == []          # short words are not spliced


def test_fresh_takes_other_moments_but_keeps_an_only_clip(tmp_path, monkeypatch):
    a = _db(tmp_path / "t.db")
    _fake_media(monkeypatch, [])

    async def stt(wav: bytes) -> str:
        return "в"

    def run(avoid=None):
        return asyncio.run(ac.prepare_word_clips(a, [{"speaker": "Девстраль", "text": "в"}],
                                                 write=lambda n, d: f"/workspace/{n}", stt=stt, tts=None,
                                                 cache_dir=tmp_path / "cache", avoid=avoid))
    first = run()["clips"][0]
    ac.save_used_clips(tmp_path / "cache", -5, [first])
    used = ac.load_used_clips(tmp_path / "cache", -5)
    assert used == [[first["video_id"], first["cut"][0]]]
    again = run(avoid=used)["clips"][0]
    assert (again["video_id"], again["cut"]) != (first["video_id"], first["cut"])     # another moment, not the cache
    # «видела» is said once in the whole archive: avoiding it still keeps its only clip
    one = asyncio.run(ac.prepare_word_clips(a, [{"speaker": "Девстраль", "text": "видела"}],
                                            write=lambda n, d: f"/workspace/{n}", stt=lambda w: _said("видела"),
                                            tts=None, cache_dir=tmp_path / "c2"))["clips"][0]
    kept = asyncio.run(ac.prepare_word_clips(a, [{"speaker": "Девстраль", "text": "видела"}],
                                             write=lambda n, d: f"/workspace/{n}", stt=lambda w: _said("видела"),
                                             tts=None, cache_dir=tmp_path / "c2",
                                             avoid=[[one["video_id"], one["cut"][0]]]))["clips"][0]
    assert kept["kind"] == "archive" and kept["cut"] == one["cut"]


async def _said(w: str) -> str:
    return w


def test_trim_to_words_cuts_by_word_timestamps_not_into_neighbours(tmp_path, monkeypatch):
    import io as _io
    import wave as _wave
    b = _io.BytesIO()
    with _wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\x00\x00" * 16000 * 3)
    silent3s = b.getvalue()

    async def fake_wav(src):
        return silent3s
    cmds: list[list[str]] = []

    async def fake_run(cmd, timeout=60.0):
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"mp4")
        return True
    monkeypatch.setattr(ac, "_file_wav", fake_wav)
    monkeypatch.setattr(ac, "_run", fake_run)

    async def word_times(wav, model=""):
        return [{"word": "под", "start": 0.20, "end": 0.48}, {"word": "контролем", "start": 0.50, "end": 1.05},
                {"word": "мужчины.", "start": 1.10, "end": 1.62}, {"word": "Флеш", "start": 1.70, "end": 1.95}]

    async def stt(wav):
        return "мужчины"
    res = asyncio.run(ac.trim_to_words(tmp_path / "zy.mp4", "мужчины", tmp_path / "out.mp4",
                                       word_times=word_times, stt=stt))
    st, en = res["cut"]
    assert res["ok"] and res["check"] == "exact"
    assert 1.065 <= st < 1.10                  # 50 ms before, never into «контролем» (ends 1.05)
    assert 1.62 < en <= 1.685                  # 60 ms after, stops 15 ms before «Флеш»
    assert "afade=t=in:d=0.012" in " ".join(cmds[0])
    miss = asyncio.run(ac.trim_to_words(tmp_path / "zy.mp4", "женщина", tmp_path / "o2.mp4",
                                        word_times=word_times, stt=stt))
    assert not miss["ok"] and "мужчины." in miss["heard_words"]
