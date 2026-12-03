"""Interactive Chat Games Engine with Persistent SQLite State & Leaderboard (Our #4):
Supports:
- 'danetki' (Данетки — загадка с да/нет вопросами и подсказками)
- 'spy' (Шпион — роли с локацией, голосованием и разоблачением)
- 'quiz' (Викторина / Своя игра — вопросы на скорость с баллами)
- 'crop_guess' (Угадай картинку по кропу — Pillow постепенно расширяет окно 35% -> 60% -> 85% -> 100%)
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image

from .db import Database
from .llm import LLMClient

log = logging.getLogger("slavik.games")

SPY_LOCATIONS = [
    "Космическая станция", "Подводная лодка", "Казино «Рояль»", "Киностудия",
    "Серверная дата-центра", "Мафиозный совет в подвале", "Аэропорт в метель",
    "Ночной поезд", "Киберпанк-бар", "Средневековый замок", "Антарктическая база",
    "Секретная лаборатория ИИ", "Пиратский корабль", "Театр на премьере",
]

DEFAULT_DANETKI = [
    {
        "riddle": "Человек заходит в бар, просит стакан воды. Бармен молча достаёт дробовик и целится в него. Человек говорит «спасибо» и спокойно уходит. Почему?",
        "answer": "У человека была сильная икота, и бармен резко напугал его, чтобы она прошла.",
        "hints": ["Проблема человека была физиологической.", "Бармен не хотел ему навредить — он помог.", "Это связано с рефлексом от испуга."],
    },
    {
        "riddle": "Программист живёт на 20-м этаже. Утром он всегда едет на лифте с 20-го до 1-го. Вечером доезжает только до 12-го и дальше идёт пешком, но в дождь едет прямо до 20-го. Почему?",
        "answer": "Он очень низкого роста и достаёт только до кнопки 12-го этажа, а в дождь нажимает кнопку 20-го зонтом.",
        "hints": ["Лифт полностью исправен.", "Секрет связан с тем, что он носит с собой в дождь.", "Дело в его росте."],
    },
    {
        "riddle": "Мужчина толкает свою машину к отелю и в ту же секунду понимает, что стал банкротом. Что случилось?",
        "answer": "Он играет в «Монополию» фишкой-машинкой и попал на чужую клетку с отелем.",
        "hints": ["Машина на самом деле крошечная.", "Никто не пострадал и реальной аварии не было.", "Это настольная игра."],
    },
]


def make_progressive_crop(image_bytes: bytes, stage: int) -> bytes:
    """Crop an image progressively by stage: 1=35%, 2=60%, 3=85%, 4+=100% (reveal)."""
    with Image.open(io.BytesIO(image_bytes)) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        frac = {1: 0.36, 2: 0.60, 3: 0.84}.get(int(stage), 1.0)
        if frac >= 0.99:
            out_im = rgb
        else:
            cw, ch = max(48, int(w * frac)), max(48, int(h * frac))
            # Center-weighted crop so main subject is partly visible
            x0 = max(0, (w - cw) // 2)
            y0 = max(0, (h - ch) // 2)
            out_im = rgb.crop((x0, y0, x0 + cw, y0 + ch))
        out_im.thumbnail((1024, 1024))
        buf = io.BytesIO()
        out_im.save(buf, format="JPEG", quality=88)
        return buf.getvalue()


class ChatGameManager:
    def __init__(self, db: Database, llm: LLMClient):
        self.db = db
        self.llm = llm
        self._locks: dict[int, asyncio.Lock] = {}

    def _lock(self, chat_id: int) -> asyncio.Lock:
        if chat_id not in self._locks:
            self._locks[chat_id] = asyncio.Lock()
        return self._locks[chat_id]

    @staticmethod
    def _clamp_points(raw: Any, default: int = 100) -> int:
        try:
            v = int(raw)
        except (TypeError, ValueError):
            v = default
        return max(10, min(1000, v))

    async def get_active(self, chat_id: int) -> Optional[dict[str, Any]]:
        return await self.db.get_active_game(chat_id)

    async def stop_game(self, chat_id: int) -> dict[str, Any]:
        g = await self.db.get_active_game(chat_id)
        if not g:
            return {"ok": False, "message": "Сейчас в этом чате нет активной игры."}
        await self.db.finish_game(int(g["id"]), status="stopped")
        state = g.get("state") or {}
        reveal = state.get("answer") or state.get("location") or state.get("secret") or ""
        return {
            "ok": True,
            "game_type": g["game_type"],
            "reveal": reveal,
            "message": f"Игра «{g['game_type']}» остановлена." + (f" Ответ был: {reveal}" if reveal else ""),
        }

    async def start_game(
        self,
        chat_id: int,
        game_type: str,
        *,
        starter_id: int,
        starter_name: str,
        topic: str = "",
        players: Optional[list[str]] = None,
        image_path: str = "",
        secret_label: str = "",
        aux_model: str = "",
    ) -> dict[str, Any]:
        gt = (game_type or "quiz").strip().lower()
        aliases = {
            "данетки": "danetki", "данетка": "danetki",
            "шпион": "spy",
            "викторина": "quiz", "своя игра": "quiz", "квиз": "quiz",
            "кроп": "crop_guess", "угадай": "crop_guess", "угадайка": "crop_guess",
            "шоу": "custom_show", "show": "custom_show", "кастом": "custom_show", "custom": "custom_show",
        }
        gt = aliases.get(gt, gt)
        if gt not in ("danetki", "spy", "quiz", "crop_guess", "custom_show"):
            return {"ok": False, "message": "Доступные игры: danetki (Данетки), spy (Шпион), quiz (Викторина), crop_guess (Угадай по кропу), custom_show (Авторское шоу)."}

        async with self._lock(chat_id):
            mdl = aux_model or self.llm.settings.default_aux_model

            async def _replace_prev() -> None:
                prev = await self.db.get_active_game(chat_id)
                if prev:
                    await self.db.finish_game(int(prev["id"]), status="replaced")

            if gt == "danetki":
                item = random.choice(DEFAULT_DANETKI)
                if topic.strip():
                    try:
                        res = await self.llm.chat_complete(
                            [{"role": "user", "content": (
                                f"Придумай оригинальную детективную данетку на русском (тема: {topic.strip()}). "
                                'Верни СТРОГО JSON: {"riddle": "загадка 2-3 предложения", "answer": "логичная разгадка", "hints": ["подсказка 1", "подсказка 2", "подсказка 3"]}'
                            )}],
                            model=mdl, temperature=0.75, reasoning_effort="none", max_tokens=1200, session_key="game_gen",
                        )
                        raw_c = res.get("content") or ""
                        s_i, e_i = raw_c.find("{"), raw_c.rfind("}")
                        if s_i >= 0 and e_i > s_i:
                            m = json.loads(raw_c[s_i : e_i + 1])
                            if isinstance(m, dict) and isinstance(m.get("riddle"), str) and isinstance(m.get("answer"), str) and m["riddle"].strip() and m["answer"].strip():
                                raw_h = m.get("hints")
                                clean_h = [str(x).strip() for x in raw_h if str(x).strip()][:5] if isinstance(raw_h, list) else []
                                item = {"riddle": m["riddle"].strip(), "answer": m["answer"].strip(), "hints": clean_h}
                    except Exception:
                        pass
                state = {
                    "riddle": str(item["riddle"]),
                    "answer": str(item["answer"]),
                    "hints": [str(h) for h in (item.get("hints") or []) if str(h).strip()] if isinstance(item.get("hints"), list) else [],
                    "hint_idx": 0,
                    "attempts": 0,
                    "starter": starter_name,
                }
                await _replace_prev()
                gid = await self.db.create_game(chat_id, gt, state)
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "public_prompt": f"Загадка (Данетка #{gid}): {state['riddle']}\nЗадавайте вопросы, на которые можно ответить «да/нет», или пробуйте разгадать!",
                    "state_summary": "Секретный ответ сохранён в state; НЕ спойлери его, пока не угадают или не сдадутся.",
                }

            if gt == "spy":
                loc = topic.strip() or random.choice(SPY_LOCATIONS)
                plist = [p.strip() for p in (players or []) if p.strip()][:12]
                if starter_name and starter_name not in plist:
                    plist.insert(0, starter_name)
                spy_name = random.choice(plist) if len(plist) >= 2 else "тайный шпион"
                state = {
                    "location": loc,
                    "players": plist,
                    "spy": spy_name,
                    "round": 1,
                    "votes": {},
                    "hints_given": 0,
                }
                await _replace_prev()
                gid = await self.db.create_game(chat_id, gt, state)
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "public_prompt": (
                        f"Запускаем «Шпиона» (#{gid})! Участники: {', '.join(plist) or starter_name}. "
                        "Локация загадана, один из вас — шпион (он не знает локацию и должен вычислить её по вашим вопросам). "
                        "Задавайте друг другу аккуратные наводящие вопросы, а потом голосуйте кого подозреваете!"
                    ),
                    "secret_for_host": f"Локация={loc}, Шпион={spy_name} (держи в секрете до разоблачения!)",
                }

            if gt == "quiz":
                q_topic = topic.strip() or "игры, кино, технологии, мемы и неожиданные факты"
                questions: list[dict[str, Any]] = []
                try:
                    res = await self.llm.chat_complete(
                        [{"role": "user", "content": (
                            f"Сгенерируй 5 интересных коротких вопросов для чат-викторины «Своя игра» на русском по теме: {q_topic}. "
                            'Верни СТРОГО JSON-массив: [{"q": "вопрос", "a": "короткий точный ответ", "points": 100, "hint": "подсказка"}] '
                            "с возрастающей сложностью (100, 200, 300, 400, 500)."
                        )}],
                        model=mdl, temperature=0.65, reasoning_effort="none", max_tokens=1600, session_key="game_gen",
                    )
                    txt = res.get("content") or ""
                    s_i, e_i = txt.find("["), txt.rfind("]")
                    if s_i >= 0 and e_i > s_i:
                        arr = json.loads(txt[s_i : e_i + 1])
                        if isinstance(arr, list):
                            for idx_q, raw_q in enumerate(arr[:5]):
                                if not isinstance(raw_q, dict):
                                    continue
                                q_str = str(raw_q.get("q") or "").strip()
                                a_str = str(raw_q.get("a") or "").strip()
                                if q_str and a_str:
                                    questions.append({
                                        "q": q_str[:320],
                                        "a": a_str[:160],
                                        "points": self._clamp_points(raw_q.get("points"), default=(idx_q + 1) * 100),
                                        "hint": str(raw_q.get("hint") or "").strip()[:180],
                                    })
                except Exception as e:
                    log.debug("Quiz gen fallback: %s", e)
                if not questions:
                    questions = [
                        {"q": "Какой язык программирования назван в честь комедийного шоу Монти Пайтон?", "a": "Python", "points": 100, "hint": "Змеиное название"},
                        {"q": "Сколько байт в одном килобайте в двоичной системе (KiB)?", "a": "1024", "points": 200, "hint": "2 в 10 степени"},
                        {"q": "В какой стране придумали игру Тетрис?", "a": "СССР", "points": 300, "hint": "Алексей Пажитнов, 1984"},
                    ]
                state = {"topic": q_topic, "questions": questions, "q_idx": 0, "round_scores": {}}
                await _replace_prev()
                gid = await self.db.create_game(chat_id, gt, state)
                q0 = questions[0]
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "public_prompt": f"Викторина #{gid} (тема: {q_topic})!\nВопрос 1/{len(questions)} на {q0.get('points', 100)} очков:\n{q0['q']}",
                    "current_answer": q0["a"],
                }

            if gt == "custom_show":
                show_topic = (topic or "Авторское чат-шоу").strip()
                roster = [str(p).strip() for p in (players or []) if str(p).strip()][:16]
                state = {
                    "topic": show_topic,
                    "players": roster,
                    "round": 1,
                    "round_scores": {},
                    "starter": starter_name,
                }
                await _replace_prev()
                gid = await self.db.create_game(chat_id, gt, state)
                roster_line = f"\nУчастники: {', '.join(roster)}" if roster else ""
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "public_prompt": (
                        f"Запущено авторское шоу #{gid}: «{show_topic}»!{roster_line}\n"
                        "Раунд 1 открыт — начисляй баллы через chat_game(action='action', move='award', user=..., points=...)."
                    ),
                }

            # crop_guess: validate file & generate crop BEFORE replacing any active game!
            chosen_path = image_path.strip()
            chosen_label = secret_label.strip()
            if not chosen_path:
                v_items = await self.db.list_media_vault(limit=30, chat_id=chat_id)
                img_items = [
                    v for v in v_items
                    if (v.get("mime_type") or "").startswith("image/") and Path(str(v.get("file_path") or "")).is_file()
                ]
                if not img_items:
                    return {"ok": False, "message": "Для игры «Угадай по кропу» нужна хотя бы 1 картинка в медиа-сейфе этого чата (или передай путь к файлу)."}
                pick = random.choice(img_items)
                chosen_path = str(pick["file_path"])
                chosen_label = chosen_label or str(pick.get("title") or pick.get("vision_desc") or "картинка из сейфа")

            if not Path(chosen_path).is_file():
                return {"ok": False, "message": "Выбранная картинка не найдена на диске."}
            try:
                raw_img_b = Path(chosen_path).read_bytes()
                crop_bytes = await asyncio.to_thread(make_progressive_crop, raw_img_b, 1)
            except Exception as e:
                return {"ok": False, "message": f"Не удалось подготовить кроп картинки: {e}"}

            state = {
                "image_path": chosen_path,
                "answer": chosen_label,
                "stage": 1,
                "points": 300,
            }
            await _replace_prev()
            gid = await self.db.create_game(chat_id, gt, state)
            return {
                "ok": True,
                "game_id": gid,
                "game_type": gt,
                "crop_bytes": crop_bytes,
                "public_prompt": f"Игра «Угадай картинку по кропу» (#{gid}, этап 1/4 — 300 очков)! Кто первый угадает, что/кто на картинке?",
                "secret_answer": chosen_label,
            }

    async def advance_action(
        self,
        chat_id: int,
        action: str,
        *,
        user_id: int = 0,
        user_name: str = "",
        points: int = 0,
        note: str = "",
    ) -> dict[str, Any]:
        """Actions: 'hint', 'next_crop', 'award', 'next_question', 'finish'."""
        async with self._lock(chat_id):
            g = await self.db.get_active_game(chat_id)
            if not g:
                return {"ok": False, "message": "Нет активной игры в этом чате."}
            gid = int(g["id"])
            gt = g["game_type"]
            state = dict(g.get("state") or {})
            act = (action or "").strip().lower()

            if act == "hint":
                if gt == "danetki":
                    raw_h = state.get("hints")
                    hints = list(raw_h) if isinstance(raw_h, list) else []
                    idx = int(state.get("hint_idx") or 0)
                    if idx < len(hints):
                        state["hint_idx"] = idx + 1
                        await self.db.update_game_state(gid, state)
                        return {"ok": True, "hint": hints[idx], "remaining": len(hints) - idx - 1}
                    return {"ok": True, "hint": "Все заготовленные подсказки уже выданы."}
                if gt == "quiz":
                    qs = state.get("questions") or []
                    qi = int(state.get("q_idx") or 0)
                    if qi < len(qs) and isinstance(qs[qi], dict):
                        return {"ok": True, "hint": qs[qi].get("hint") or "Подумай шире!"}
                return {"ok": True, "hint": "Подсказка: задай уточняющий вопрос!"}

            if act == "next_crop" and gt == "crop_guess":
                ip = Path(str(state.get("image_path") or ""))
                if not ip.is_file():
                    return {"ok": False, "message": "Исходная картинка не найдена."}
                stage = int(state.get("stage") or 1) + 1
                # Build crop BEFORE persisting state transition
                crop_bytes = await asyncio.to_thread(make_progressive_crop, ip.read_bytes(), stage)
                state["stage"] = stage
                state["points"] = max(50, 300 - (stage - 1) * 80)
                await self.db.update_game_state(gid, state)
                if stage >= 4:
                    await self.db.finish_game(gid, status="finished")
                return {
                    "ok": True,
                    "stage": stage,
                    "points": state["points"],
                    "crop_bytes": crop_bytes,
                    "revealed": stage >= 4,
                    "answer": state.get("answer") if stage >= 4 else None,
                }

            if act == "award":
                default_pts = self._clamp_points(state.get("points"), default=100)
                if gt == "quiz":
                    qs = state.get("questions") or []
                    qi = int(state.get("q_idx") or 0)
                    if qi < len(qs) and isinstance(qs[qi], dict) and not points:
                        default_pts = self._clamp_points(qs[qi].get("points"), default=100)
                pts = self._clamp_points(points, default=default_pts) if points else default_pts
                if user_id > 0:
                    total = await self.db.add_game_score(chat_id, user_id, user_name or str(user_id), pts, win=(gt != "quiz"))
                else:
                    total = pts
                if gt in ("danetki", "crop_guess", "spy"):
                    await self.db.finish_game(gid, status="won")
                    return {"ok": True, "awarded": pts, "total_score": total, "finished": True, "answer": state.get("answer") or state.get("location")}
                qs = state.get("questions") or []
                qi = int(state.get("q_idx") or 0) + 1
                state["q_idx"] = qi
                if qi >= len(qs) or not isinstance(qs[qi], dict):
                    await self.db.finish_game(gid, status="finished")
                    return {"ok": True, "awarded": pts, "total_score": total, "finished": True, "message": "Викторина завершена!"}
                await self.db.update_game_state(gid, state)
                nq = qs[qi]
                return {
                    "ok": True,
                    "awarded": pts,
                    "total_score": total,
                    "finished": False,
                    "next_question": f"Вопрос {qi + 1}/{len(qs)} на {nq.get('points', 100)} очков:\n{nq['q']}",
                    "next_answer": nq["a"],
                }

            if act == "next_question" and gt == "quiz":
                qs = state.get("questions") or []
                qi = int(state.get("q_idx") or 0)
                prev_ans = qs[qi]["a"] if (qi < len(qs) and isinstance(qs[qi], dict)) else ""
                qi += 1
                state["q_idx"] = qi
                if qi >= len(qs) or not isinstance(qs[qi], dict):
                    await self.db.finish_game(gid, status="finished")
                    return {"ok": True, "prev_answer": prev_ans, "finished": True}
                await self.db.update_game_state(gid, state)
                nq = qs[qi]
                return {
                    "ok": True,
                    "prev_answer": prev_ans,
                    "finished": False,
                    "next_question": f"Вопрос {qi + 1}/{len(qs)} на {nq.get('points', 100)} очков:\n{nq['q']}",
                    "next_answer": nq["a"],
                }

            if act in ("finish", "stop"):
                return await self.stop_game(chat_id)

            return {"ok": False, "message": f"Неизвестное действие игры: {act}"}

    async def leaderboard(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return await self.db.get_game_leaderboard(chat_id, limit=limit)
