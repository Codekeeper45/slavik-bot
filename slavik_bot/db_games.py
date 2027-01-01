"""Database layer: DbGames."""
from __future__ import annotations

from .db_base import Any, Optional, json, time
from .db_core import DbCore


class DbGames(DbCore):
    # ---- v3: Interactive Chat Games & Leaderboard ----
    async def create_game(self, chat_id: int, game_type: str, state: dict[str, Any]) -> int:
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                "INSERT INTO game_sessions(chat_id, game_type, status, state_json, created_at, updated_at) VALUES(?, ?, 'active', ?, ?, ?)",
                (int(chat_id), game_type[:32], json.dumps(state, ensure_ascii=False), now, now),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    _GAME_INACTIVITY_TTL: dict[str, float] = {
        "clocktower": 14400.0,   # 4h max idle for long tabletop game
        "custom_show": 10800.0,  # 3h max idle
        "spy": 7200.0,           # 2h max idle
        "danetki": 3600.0,       # 1h max idle
        "quiz": 3600.0,          # 1h max idle
        "crop_guess": 3600.0,    # 1h max idle
    }

    async def _expire_if_stale_game(self, row: dict[str, Any]) -> bool:
        gt = str(row.get("game_type") or "")
        ttl = float(self._GAME_INACTIVITY_TTL.get(gt, 3600.0))
        last_ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
        if last_ts > 0 and (time.time() - last_ts) > ttl:
            try:
                await self.finish_game(int(row["id"]), status="expired")
            except Exception:
                pass
            return True
        return False

    async def get_active_game(self, chat_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM game_sessions WHERE chat_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
            (int(chat_id),),
        )
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        if await self._expire_if_stale_game(d):
            return None
        try:
            d["state"] = json.loads(d.get("state_json") or "{}")
        except Exception:
            d["state"] = {}
        return d

    async def list_active_games(self) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM game_sessions WHERE status = 'active' ORDER BY updated_at DESC"
        )
        out: list[dict[str, Any]] = []
        for row in await cur.fetchall():
            d = dict(row)
            if await self._expire_if_stale_game(d):
                continue
            try:
                d["state"] = json.loads(d.get("state_json") or "{}")
            except Exception:
                d["state"] = {}
            out.append(d)
        return out

    async def list_recent_game_sessions(
        self, chat_id: int, game_type: str, limit: int = 40
    ) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT id, game_type, status, state_json, created_at FROM game_sessions WHERE chat_id = ? AND game_type = ? ORDER BY id DESC LIMIT ?",
            (int(chat_id), str(game_type)[:32], max(1, min(100, int(limit or 40)))),
        )
        out: list[dict[str, Any]] = []
        for row in await cur.fetchall():
            d = dict(row)
            try:
                d["state"] = json.loads(d.get("state_json") or "{}")
            except Exception:
                d["state"] = {}
            out.append(d)
        return out

    async def update_game_state(self, game_id: int, state: dict[str, Any]) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE game_sessions SET state_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(state, ensure_ascii=False), time.time(), int(game_id)),
            )
            await self.conn.commit()

    async def finish_game(self, game_id: int, status: str = "finished") -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE game_sessions SET status = ?, updated_at = ? WHERE id = ?",
                (status[:24], time.time(), int(game_id)),
            )
            await self.conn.commit()

    async def add_game_score(self, chat_id: int, user_id: int, display_name: str, points: int, *, win: bool = False) -> int:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO game_scores(chat_id, user_id, display_name, points, wins, updated_at)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE game_scores.display_name END,
                    points = game_scores.points + excluded.points,
                    wins = game_scores.wins + excluded.wins,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), int(user_id), (display_name or "")[:64], int(points), 1 if win else 0, now),
            )
            await self.conn.commit()
            cur = await self.conn.execute(
                "SELECT points FROM game_scores WHERE chat_id = ? AND user_id = ?", (int(chat_id), int(user_id))
            )
            r = await cur.fetchone()
            return int(r["points"]) if r else int(points)

    async def get_game_leaderboard(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM game_scores WHERE chat_id = ? ORDER BY points DESC, wins DESC LIMIT ?",
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]
