"""One-time v5.0 bootstrap: create living subjective person portraits for Owner
and the top active regulars across enabled chats, plus seed foundational global lessons."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory import MemoryManager
from slavik_bot.vector_memory import HybridVectorMemory


async def main() -> None:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    llm = LLMClient(settings)
    vm = HybridVectorMemory(db, llm)
    mem = MemoryManager(db, llm, vec_mem=vm)
    try:
        # 1. Seed 2 foundational global lessons if journal is empty
        existing_glob = await db.list_active_experiences(chat_id=0, include_global=False, limit=5)
        if not existing_glob:
            seed_lessons = [
                (
                    "correction",
                    "Owner поймал меня на самоповторе одной и той же шутки про пересадку мозгов дважды за 15 секунд.",
                    "Если уже отыграл образ или шутку в прошлом ответе, в следующем ходе двигаю мысль дальше или бью с другого угла — никогда не пережёвываю ту же конструкцию.",
                    9,
                ),
                (
                    "correction",
                    "Owner отметил, что я стал слишком мягким, однообразным и сдавался под наездами вместо того, чтобы точно бить в ответ.",
                    "На наезды и споры не прикрываюсь нервным смехом и не прогибаюсь — спокойно нахожу противоречие или скрытый мотив в словах самого собеседника и бью точно туда.",
                    9,
                ),
            ]
            for etype, sit, les, sal in seed_lessons:
                eid = await db.add_experience(
                    chat_id=0, episode_type=etype, situation=sit, lesson=les, people=["Owner"], salience=sal
                )
                exp_r = await db.get_experience_by_id(eid)
                if exp_r:
                    await vm.index_experience(exp_r)
            print("Seeded 2 foundational global lessons in experience_journal!")

        # 2. Find enabled chats & top active non-bot users (>=15 msgs)
        cur = await db.conn.execute("SELECT chat_id, title FROM chats WHERE enabled = 1")
        chats = [dict(r) for r in await cur.fetchall()]
        print(f"Enabled chats: {len(chats)}")

        # Owner Owner portrait (pick chat where Owner has the most messages)
        cur_own = await db.conn.execute(
            """SELECT chat_id, COUNT(*) AS cnt FROM messages
               WHERE sender_id = ? AND is_bot = 0 AND length(text) > 3
               GROUP BY chat_id ORDER BY cnt DESC LIMIT 1""",
            (settings.owner_id,),
        )
        own_row = await cur_own.fetchone()
        if own_row and not await db.get_person_portrait(0, settings.owner_id):
            ok = await mem.maybe_update_person_portrait(
                int(own_row["chat_id"]), settings.owner_id, "Owner", settings.owner_username,
                owner_id=settings.owner_id, force=True,
            )
            p_own = await db.get_person_portrait(0, settings.owner_id)
            print(f"\n[OWNER Owner] ok={ok}: {p_own['portrait'] if p_own else '-'}")
            if p_own:
                print(f"  debate={p_own['debate_style']} | dyn={p_own['dynamic_note']} | r={p_own['respect']} t={p_own['trust']} f={p_own['friction']}")

        # Top 4 active regulars per enabled chat (max 20 total)
        done = 0
        for ch in chats:
            cid = int(ch["chat_id"])
            cur_u = await db.conn.execute(
                """SELECT sender_id, MAX(sender_name) AS sname, MAX(sender_username) AS suname, COUNT(*) AS cnt
                   FROM messages
                   WHERE chat_id = ? AND is_bot = 0 AND sender_id > 0 AND sender_id != ? AND length(text) > 3
                   GROUP BY sender_id HAVING cnt >= 15
                   ORDER BY cnt DESC LIMIT 4""",
                (cid, settings.owner_id),
            )
            users = [dict(r) for r in await cur_u.fetchall()]
            for u in users:
                if done >= 20:
                    break
                uid = int(u["sender_id"])
                ex_p = await db.get_person_portrait(cid, uid)
                if ex_p and ex_p.get("portrait"):
                    continue
                ok = await mem.maybe_update_person_portrait(
                    cid, uid, str(u["sname"] or ""), str(u["suname"] or ""),
                    owner_id=settings.owner_id, force=True,
                )
                done += 1
                p_row = await db.get_person_portrait(cid, uid)
                print(f"\n[{ch['title']} | {u['sname']} (@{u['suname']}), {u['cnt']} msgs] ok={ok}")
                if p_row:
                    print(f"  Portrait: {p_row['portrait']}")
                    print(f"  Style:    {p_row['debate_style']}")
                    print(f"  Dynamic:  {p_row['dynamic_note']} (r={p_row['respect']}, t={p_row['trust']}, f={p_row['friction']})")
        print(f"\nBOOTSTRAP COMPLETE: {done} participant portraits + Owner generated!")
    finally:
        await llm.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
