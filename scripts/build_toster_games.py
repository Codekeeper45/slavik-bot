"""Build or refresh the index of Mafia games beside toster.db (new and changed videos only).

    python scripts/build_toster_games.py [--out FILE] [--video ID …] [--parallel 4]

Model API calls only: SubQ Savant reads each game twice apart and settles the differences, free.
--second opencode-go/glm-5.3-flash makes the second reading independent, about one cent of the Go allowance per video. The archive itself is opened read-only.
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from slavik_bot.config import settings  # noqa: E402
from slavik_bot.llm import LLMClient  # noqa: E402
from slavik_bot.tool_domains.archive_games import build, games_path  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(games_path(settings.toster_archive_db)))
    ap.add_argument("--video", nargs="*")
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--second", default="subq-high")
    a = ap.parse_args()
    llm = LLMClient(settings)
    try:
        print(await build(llm, settings.toster_archive_db, a.out, second=a.second, videos=a.video,
                          parallel=a.parallel, log=lambda s: print(s, flush=True)), flush=True)
    finally:
        await llm.close()


asyncio.run(main())
