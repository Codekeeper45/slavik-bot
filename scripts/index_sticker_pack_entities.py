#!/usr/bin/env python3
"""Index printed character labels from a local Telegram sticker pack."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiosqlite

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient, resolve_vision_model
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.pack_entity_indexer import index_sticker_pack_entities


async def run(args):
    settings = Settings(db_path=args.db)
    db = Database(args.db)
    llm = LLMClient(settings)
    try:
        if args.dry_run:
            # Database.connect runs migrations. A preview only needs existing model preferences.
            if args.db.is_file():
                db.conn = await aiosqlite.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)
                db.conn.row_factory = aiosqlite.Row
        else:
            await db.connect()
        if db.conn is not None:
            llm.configure_custom_provider(
                await db.get_setting("custom_llm_base_url", ""),
                await db.get_setting("custom_llm_api_key", ""),
                await db.get_setting("custom_llm_models", ""),
            )
        engine = MemoryEngine(db)
        model = args.vision_model or await resolve_vision_model(
            db if db.conn else None, await db.get_chat(args.chat_id) if db.conn else None, settings,
            fallback=getattr(settings, "default_vision_model", "") or settings.default_chat_model,
        )
        return await index_sticker_pack_entities(
            db, llm, memory_engine=engine, chat_id=args.chat_id, pack_short=args.pack,
            pack_dir=args.pack_dir, media_vault_dir=args.media_vault_dir, namespace=args.namespace,
            vision_model=model, batch_size=args.batch_size, concurrency=args.concurrency,
            dry_run=args.dry_run, save_roster_sheet=not args.no_roster_sheet,
        )
    finally:
        await llm.close()
        await db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/slavik.db"))
    parser.add_argument("--chat-id", type=int, required=True)
    parser.add_argument("--pack", required=True, help="Telegram short_name")
    parser.add_argument("--pack-dir", type=Path, help="Defaults to <db.parent>/sticker_packs/<pack>")
    parser.add_argument("--media-vault-dir", type=Path, help="Defaults to <db.parent>/media_vault")
    parser.add_argument("--namespace", default="community_oc", choices=("community_oc", "public_canon", "real_person"))
    parser.add_argument("--vision-model")
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--dry-run", action="store_true", help="Run Vision without writing cards or gallery files")
    parser.add_argument("--no-roster-sheet", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args))
    except Exception as exc:
        error = str(exc) if isinstance(exc, (OSError, ValueError)) else type(exc).__name__
        if args.json:
            print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
        else:
            print(error, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        mode = "Предпросмотр" if args.dry_run else "Индексация"
        print(f"{mode} «{result['pack_title']}» ({args.pack}), чат {args.chat_id}. "
              f"Стикеров {result['tiles_scanned']}, персонажей {result['entities_indexed']}, "
              f"ID справочника {result['roster_vault_id'] or '—'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
