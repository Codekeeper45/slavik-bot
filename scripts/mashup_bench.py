#!/usr/bin/env python3
"""Mashup pipeline bench: word prep (fetch_archive_words path), assembly, and what an STT hears in the result.

No director LLM, no bot database: reads the archive read-only, calls the same STT/TTS/word-time services as the bot,
writes clips to a scratch folder. Light enough for Kubik (network + short ffmpeg cuts), so it can run there next to
the live bot; it never runs local models.

    python scripts/mashup_bench.py [--case ID ...] [--songs] [--out DIR] [--env PATH]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _tok(s: str) -> list[str]:
    s = re.sub(r"ч[ао]т\s*(gpt|гпт|джипити|жпт)", "чатгпт", s.lower().replace("ё", "е"))
    return re.findall(r"[0-9a-zа-яё]+", s)


def recall(expected: str, heard: str) -> float:
    e, h = _tok(expected), _tok(heard)
    sm = SequenceMatcher(None, e, h)
    return round(sum(b.size for b in sm.get_matching_blocks()) / max(1, len(e)), 2)


async def run_case(case: dict, out: Path, llm, fish, arch) -> dict:
    from slavik_bot.archive_clips import fetch_synced_lyrics, make_hooks, prepare_word_clips
    from slavik_bot import sandbox_worker

    ws = out / case["id"]
    shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True)
    hooks = make_hooks(llm, fish)
    lines = case.get("lines")
    chorus = []
    if case.get("song"):
        sg = case["song"]
        ly = await fetch_synced_lyrics(sg["title"], sg.get("artist", ""))
        chorus = [ln for ln in ly.get("lines", []) if sg["from"] <= ln["t"] <= sg["to"]]
        lines = [{"speaker": sg["speaker"], "text": " ".join(ln["text"] for ln in chorus)}]
    text = " ".join(ln["text"] for ln in lines)

    def write(name: str, data: bytes) -> str:
        (ws / name).write_bytes(data)
        return str(ws / name)

    t0 = time.monotonic()
    res = await prepare_word_clips(arch, lines, write=write, stt=hooks["stt"], tts=hooks["tts"], locate=hooks["locate"],
                                   cache_dir=out / "_cache")
    prep = time.monotonic() - t0
    sandbox_worker.WORKSPACE = ws
    api = sandbox_worker.SlavikSandboxAPI()
    clips = [{**c, "src": Path(c["src"]).name} for c in res.get("clips", [])]
    t1 = time.monotonic()
    if case.get("song"):
        sp = ws / "song.m4a"
        subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", "ba", "-x", "--audio-format", "m4a",
                        "-o", str(sp), f"ytsearch1:{case['song'].get('artist', '')} {case['song']['title']}"], timeout=300)
        built = api.build_song_mashup(clips, "song.m4a", "mashup.mp4", lyrics=chorus, melody=True)
    else:
        built = api.build_sentence_mashup(clips=clips, dst="mashup.mp4", word_gap=0.06, phrase_pause=0.30,
                                          crossfade_ms=25, audio_glue=True, show_source_badge=False, show_lyric=True)
    build = time.monotonic() - t1
    heard = ""
    if built.get("ok"):
        ogg = ws / "check.ogg"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(ws / "mashup.mp4"), "-vn", "-ac", "1", "-ar", "24000",
                        "-c:a", "libopus", "-b:a", "48k", str(ogg)], check=False)
        if ogg.is_file():
            heard = await llm._transcribe_gemini_direct(ogg.read_bytes(), mime_type="audio/ogg",
                                                        prompt="Дословно перепиши речь на русском, без пояснений.")
    rc = recall(text, heard)
    arch_clips = [c for c in res.get("clips", []) if c.get("kind") == "archive"]
    row = {
        "id": case["id"], "ok": bool(built.get("ok")), "prep_sec": round(prep, 1), "build_sec": round(build, 1),
        "phases_sec": res.get("phases_sec", {}), "words": res.get("words_total"), "from_archive": len(arch_clips),
        "exact": sum(1 for c in arch_clips if c.get("check") == "exact"), "tts": res.get("voiced_by_tts"),
        "not_made": res.get("not_made"), "recall": rc,
        "per_word": [{k: c.get(k) for k in ("word", "kind", "check", "heard", "video_id", "cut", "aligned")}
                     for c in res.get("clips", [])], "heard": heard, "expected": text,
        "pass": bool(built.get("ok")) and prep <= case.get("max_prep_sec", 1e9) and rc >= case.get("min_recall", 0),
    }
    return row


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", action="append", default=[])
    ap.add_argument("--songs", action="store_true", help="include slow song cases")
    ap.add_argument("--out", default="/tmp/mashup_bench")
    ap.add_argument("--env", default=str(ROOT / ".env"))
    a = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv(a.env)
    from slavik_bot.config import settings
    from slavik_bot.fish_voice import FishVoiceCatalog
    from slavik_bot.llm import LLMClient
    from slavik_bot.tool_domains.toster_archive import TosterArchive

    cases = json.loads((ROOT / "benchmarks" / "mashup_pipeline.json").read_text(encoding="utf-8"))["cases"]
    cases = [c for c in cases if (not a.case or c["id"] in a.case) and (a.songs or a.case or not c.get("slow"))]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    llm = LLMClient(settings)
    fish = FishVoiceCatalog(settings.fish_audio_api_key)
    arch = TosterArchive(settings.toster_archive_db)
    rows = []
    for c in cases:
        try:
            rows.append(await run_case(c, out, llm, fish, arch))
        except Exception as e:  # noqa: BLE001
            rows.append({"id": c["id"], "ok": False, "pass": False, "error": f"{type(e).__name__}: {e}"})
        r = rows[-1]
        print(f"{r['id']:16} {'PASS' if r.get('pass') else 'FAIL'} prep {r.get('prep_sec')}s build {r.get('build_sec')}s "
              f"archive {r.get('from_archive')}/{r.get('words')} exact {r.get('exact')} tts {r.get('tts')} "
              f"recall {r.get('recall')} phases {r.get('phases_sec')} {r.get('error', '')}", flush=True)
    await llm.close()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (out / f"report-{stamp}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"passed {sum(1 for r in rows if r.get('pass'))}/{len(rows)}; report {out / f'report-{stamp}.json'}")


if __name__ == "__main__":
    asyncio.run(main())
