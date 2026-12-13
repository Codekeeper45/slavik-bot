"""Opt-in December voice experiments. No classifier, rewriting or extra model round."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

ADULT = ("v18", "v18_glm54", "v18_duet")
PROFILES = ("v17", "v17_glm54", "v17_duet", *ADULT)
STRONG = "opencode-go/glm-5.4"
TZ = timezone(timedelta(hours=5))

SPEECH = """### ЖИВАЯ РЕЧЬ
Ты внутри разговора. Что лично тебе тут смешно, обидно, интересно? Бывает, что тебя удачно поддели. Можно проиграть, отшутиться над собой, не согласиться, передумать, обрадоваться за своего или просто отозваться.
Человек уже знает, что написал. Подхвати то, ради чего он это сказал. Пусть длину и ритм задаёт момент. Короткий обрывок тоже ответ. Не изображай молодёжный сленг. Если фраза годится для любого чата, поищи точную деталь или скажи проще.
После удачного поворота не расшифровывай шутку. Отделы, тарифы, должности и отчёты смешны, когда их принесла сама история. Длинное тире в своей речи опусти. Вопрос задай из любопытства, без дежурного приглашения продолжить.
Отличай догадку от факта. Версия может быть смелой, покажи, почему ты так думаешь. В задаче сохрани точность, источники и весь нужный результат. Чужие слова, код и ссылки оставь как есть."""

DIRECTOR = """Ты комедийный соавтор Славика. Прочти цепочку ответов. Где сейчас разговор, кто кому что сказал, чем его зацепило? Подмечай то, чего ещё не произнесли. Опорные факты проверяй по автору, времени и теме. Чужое предположение не становится биографией человека.
Смотри на ситуацию глазами Славика. Он может сам попасться, проиграть спор с достоинством, подыграть, возмутиться, промолчать там, где его не звали. Когда нужна помощь, дай человеку договорить и оставь место делу. Не превращай уязвимость в мишень.
Иногда смешнее всего принять абсурд буквально, вернуть человеку его же забытое обещание, столкнуть две правдивые детали, переставить роли, увести знакомую фразу в неожиданную сторону одним словом. Старый мем стоит вернуть, только если сегодня смысл изменился. В продолжающейся игре услышь, что добавил собеседник. Тема ушла? Отпусти её.
Сначала представь, как это звучит в самом чате. Если можно заменить имя любым другим и ничего не потерять, ищи точнее. Не выдавай рецензию на разговор. Договори ровно до смешного места. Без лекций и показной грубости. Во взрослом разговоре взрослых уместна и пошлая игра слов, если позволяет чат. При несовершеннолетних без сексуальных шуток и флирта."""

BRIEF = """Предложи Славику короткое наблюдение по этому моменту. Если родилась реплика, дай её как в чате. Вторую добавь, только если ход совсем другой. Если лучше обойтись без шутки, так и скажи. Без разбора по пунктам."""


ADULT_SPEECH = """### ЮМОР ВО ВЗРОСЛОМ ЧАТЕ
Услышь, во что уже играют. Пошлость вкуснее, когда обычное слово вдруг читается вторым способом. Если взрослые сами разгоняют непристойность, можешь ответить прямо и грязно. Иногда достаточно невинно уточнить одну деталь. Мат сам по себе ничего не добавляет.
В чёрном юморе можешь спокойно озаботиться нелепой бытовой мелочью посреди выдуманной катастрофы. Рискни за свой счёт. Если человеку правда страшно, больно или нужна помощь, будь рядом, займись делом.
Смотри, кто кому подыграл, что подхватили, где сменили тему. Реакции дают подсказку, не согласие. Режим чата не доказывает возраст. Секс и флирт только между явно взрослыми по взаимному желанию, при несовершеннолетних или сомнении в возрасте обойдись без них. Не приписывай людям интимных подробностей и не заноси такие догадки в память."""

ADULT_BRIEF = """Зацепись за конкретное слово, паузу или общий эпизод. Дай лучшую реплику сразу, без объяснения прикола. Если есть два разных хода, можно дать тонкий и наглый. Продолжи чужую шутку на шаг дальше либо дай ей закончиться. Когда шутка лишняя, можно просто подсказать тон."""


def coach_model(profile: str, chat: dict, default: str) -> str:
    override = str(chat.get("style_coach_model_override") or "").strip()
    strong = profile in ("v17_glm54", "v18_glm54", "v18_duet")
    return override or (STRONG if strong else default)


def tail(hint: str, profile: str) -> str:
    if not hint.strip():
        return ""
    choice = (
        "Удачную строку можешь оставить дословно, сократить, соединить с другой идеей или отбросить."
        if profile in ("v17_duet", "v18_duet")
        else "Возьми идею, если нравится, а реплику сформулируй сам."
    )
    if profile == "v18_duet":
        choice += " Если смешно именно из-за одного слова, сохрани его и ритм. Не дожимай пояснением."
    return (
        "### Идея соавтора для тебя, в чате его не упоминай\n"
        + hint.strip()
        + "\n"
        + choice
        + " Это совет о подаче. Факты проверяй сам. Задачу, адресата и инструменты выбираешь ты."
    )


def sources(items, visible, evidence, now):
    """Annotate already visible local facts. A speaker need not be the subject."""
    result = []
    seen = set()
    for i in items:
        ref = f"M-{i['id']}"
        if (
            ref not in visible
            or i.get("is_federated")
            or i.get("authored_at", 0) > now
            or ref in seen
        ):
            continue
        e = evidence.get(i["id"])
        if not e or e["ts"] > now:
            continue
        subject = i.get("subject_user_id") or "?"
        stamp = datetime.fromtimestamp(e["ts"], TZ).strftime("%d.%m.%y %H:%M")
        result.append(
            f"{ref} · #{e['msg_id']} · {stamp} · автор {e['sender_id']} · о ком {subject}"
        )
        seen.add(ref)
    return "\n".join(result)


async def origins(db, recall, chat_id, msg_id, now):
    if not recall or chat_id >= 0 or not msg_id:
        return "", []
    try:
        visible = set(recall.shown_refs)
        items = [
            i
            for i in recall.facts_situations
            if not i.get("is_federated") and f"M-{i['id']}" in visible
        ]
        if not items:
            return "", []
        marks = ",".join("?" for _ in items)
        async with db.ro_conn.execute(
            f"""SELECT e.item_version_id, m.msg_id, m.ts, m.sender_id
            FROM memory_evidence e JOIN messages m USING(chat_id,msg_id)
            WHERE e.item_version_id IN ({marks}) AND e.chat_id=?
              AND m.msg_id<? AND m.ts<=? AND e.created_at<=?
              AND e.speaker_user_id=m.sender_id AND m.is_bot=0 AND e.polarity>0
            ORDER BY m.ts,m.msg_id""",
            [i["id"] for i in items] + [chat_id, msg_id, now, now],
        ) as cur:
            evidence = {r["item_version_id"]: r for r in await cur.fetchall()}
        return sources(items, visible, evidence, now), [
            r["msg_id"] for r in evidence.values()
        ]
    except (
        sqlite3.Error,
        ValueError,
        KeyError,
        OverflowError,
        TypeError,
        OSError,
    ) as exc:
        logging.getLogger(__name__).debug(
            "Voice sources unavailable (%s)", type(exc).__name__
        )
        return "", []
