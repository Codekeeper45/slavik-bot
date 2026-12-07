"""Complete 30-character ruleset for Blood on the Clocktower: Sects & Violets («Секты и Фиалки»).

Matches the official character sheet 1-for-1:
  - 13 Townsfolk (Горожане)
  - 4 Outsiders (Изгои)
  - 4 Minions (Приспешники)
  - 4 Demons (Демоны)
  - 5 Travellers (Странники)
  - Exact player distribution table for 5..15+ players + Fang Gu [+1 Outsider] / Vigormortis [-1 Outsider].
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class RoleSpec:
    id: str
    name_ru: str
    name_en: str
    team: str  # "townsfolk" | "outsider" | "minion" | "demon" | "traveller"
    default_alignment: str  # "good" | "evil" | "either"
    first_night: int  # 0 if doesn't act on First Night
    other_night: int  # 0 if doesn't act on Other Nights
    not_first_night: bool
    once_per_game: bool
    needs_night_choice: bool
    choice_kind: str  # "none"|"player"|"living_player"|"two_players"|"good_role"|"player_good_role"|"player_any_role"
    ability_ru: str
    storyteller_note_ru: str
    aliases: tuple[str, ...] = ()


# Exact table from the back of the «Секты и Фиалки» sheet: players -> (townsfolk, outsiders, minions, demons)
PLAYER_DISTRIBUTION: dict[int, tuple[int, int, int, int]] = {
    5: (3, 0, 1, 1),
    6: (3, 1, 1, 1),
    7: (5, 0, 1, 1),
    8: (5, 1, 1, 1),
    9: (5, 2, 1, 1),
    10: (7, 0, 2, 1),
    11: (7, 1, 2, 1),
    12: (7, 2, 2, 1),
    13: (9, 0, 3, 1),
    14: (9, 1, 3, 1),
    15: (9, 2, 3, 1),
}

TEAM_LABELS_RU: dict[str, str] = {
    "townsfolk": "Горожанин",
    "outsider": "Изгой",
    "minion": "Приспешник",
    "demon": "Демон",
    "traveller": "Странник",
}


def compute_bag_counts(base_players: int, demon_id: str) -> tuple[int, int, int, int]:
    """Compute (townsfolk, outsiders, minions, demons) applying Fang Gu [+1] / Vigormortis [-1] modifiers."""
    n = max(3, int(base_players))
    if n < 5:
        # Compact demo/practice fallback (3-4 players) so Owner can test with a small chat
        t, o, m, d = (1, 0, 1, 1) if n == 3 else (2, 0, 1, 1)
    else:
        t, o, m, d = PLAYER_DISTRIBUTION[min(15, n)]
        if n > 15:
            t += n - 15
    if demon_id == "fang_gu" and t > 1:
        # [+1 Изгой] за счёт -1 Горожанин (макс. 4 Изгоя в сценарии)
        if o < 4:
            o += 1
            t -= 1
    elif demon_id == "vigormortis":
        # [-1 Изгой] за счёт +1 Горожанин (если Изгоев > 0)
        if o > 0:
            o -= 1
            t += 1
    return (t, o, m, d)


ROLES_LIST: tuple[RoleSpec, ...] = (
    # ================= ГОРОЖАНЕ (13) =================
    RoleSpec(
        id="clockmaker",
        name_ru="Часовщик",
        name_en="Clockmaker",
        team="townsfolk",
        default_alignment="good",
        first_night=41,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="В первую ночь узнаёт число шагов по кругу сидящих от Демона до ближайшего к нему Приспешника.",
        storyteller_note_ru="Минимальное расстояние по часовой или против часовой (считая мёртвых и Странников). При яде/пьянстве/Вихре — ложное число.",
        aliases=("часовщик", "clockmaker", "часы"),
    ),
    RoleSpec(
        id="dreamer",
        name_ru="Сновидец",
        name_en="Dreamer",
        team="townsfolk",
        default_alignment="good",
        first_night=42,
        other_night=56,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь выбирает игрока (не себя, не Странника), узнаёт 2 его роли: добрую и злую — одна из них верна.",
        storyteller_note_ru="Дай 1 добрую и 1 злую роль со сценария. Вторую (ложную) подбирай так, чтобы поддерживать интригу и блефы стола; при Вихре обе роли ложные.",
        aliases=("сновидец", "dreamer", "сонник"),
    ),
    RoleSpec(
        id="snake_charmer",
        name_ru="Заклинатель Змей",
        name_en="Snake Charmer",
        team="townsfolk",
        default_alignment="good",
        first_night=20,
        other_night=11,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="living_player",
        ability_ru="Каждую ночь выбирает живого игрока: если это Демон — меняется с ним ролями и командами, а бывший Демон навсегда отравлен.",
        storyteller_note_ru="Если попал в живого Демона (будучи трезвым): мгновенно меняй роли и команды, сообщи обоим в ЛС, повесь вечный яд на бывшего Демона.",
        aliases=("заклинатель змей", "заклинатель", "змей", "snake charmer", "snakecharmer", "snake_charmer"),
    ),
    RoleSpec(
        id="mathematician",
        name_ru="Математик",
        name_en="Mathematician",
        team="townsfolk",
        default_alignment="good",
        first_night=52,
        other_night=71,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Каждую ночь узнаёт, сколько способностей других игроков сработали ненормально с прошлого рассвета из-за чужих способностей.",
        storyteller_note_ru="Собственная поломка Математика не считается. При Вихре обязан получить неверное число (!= истинному).",
        aliases=("математик", "mathematician", "матан"),
    ),
    RoleSpec(
        id="flowergirl",
        name_ru="Цветочница",
        name_en="Flowergirl",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=57,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Каждую ночь* узнаёт, голосовал ли сегодня Демон (хотя бы раз).",
        storyteller_note_ru="Да/Нет по факту голосования текущего Демона минувшим днём. При Вихре — противоположный ответ.",
        aliases=("цветочница", "flowergirl", "цветы"),
    ),
    RoleSpec(
        id="town_crier",
        name_ru="Глашатай",
        name_en="Town Crier",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=58,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Каждую ночь* узнаёт, номинировал ли сегодня хотя бы один Приспешник.",
        storyteller_note_ru="Да/Нет по факту выдвижения номинации Приспешником минувшим днём. При Вихре — противоположный ответ.",
        aliases=("глашатай", "town crier", "towncrier", "town_crier"),
    ),
    RoleSpec(
        id="oracle",
        name_ru="Оракул",
        name_en="Oracle",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=59,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Каждую ночь* узнаёт, сколько мёртвых игроков сейчас принадлежат злой команде.",
        storyteller_note_ru="Считай всех мёртвых с текущим alignment='evil' (включая мёртвых злых Странников). При Вихре — ложное число.",
        aliases=("оракул", "oracle"),
    ),
    RoleSpec(
        id="savant",
        name_ru="Савант",
        name_en="Savant",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Каждый день приватно узнаёт у Рассказчика (в ЛС) 2 факта по партии: ровно 1 правда и 1 ложь.",
        storyteller_note_ru="Когда Савант приходит в ЛС днём: придумай 2 конкретных проверяемых утверждения по реальному Гримуару (1 истинное + 1 ложное; при живом Вихре ОБА обязаны быть ложными!).",
        aliases=("савант", "savant"),
    ),
    RoleSpec(
        id="seamstress",
        name_ru="Швея",
        name_en="Seamstress",
        team="townsfolk",
        default_alignment="good",
        first_night=43,
        other_night=60,
        not_first_night=False,
        once_per_game=True,
        needs_night_choice=True,
        choice_kind="two_players",
        ability_ru="Раз за игру ночью выбирает 2 игроков (не себя): узнаёт, в одной ли они команде.",
        storyteller_note_ru="Может ответить «пас», чтобы приберечь способность. Если выбрала 2 других игроков — ответь Да/Нет (инвертируй при Вихре).",
        aliases=("швея", "seamstress"),
    ),
    RoleSpec(
        id="philosopher",
        name_ru="Философ",
        name_en="Philosopher",
        team="townsfolk",
        default_alignment="good",
        first_night=2,
        other_night=2,
        not_first_night=False,
        once_per_game=True,
        needs_night_choice=True,
        choice_kind="good_role",
        ability_ru="Раз за игру ночью выбирает добрую роль со сценария: получает её способность. Если эта роль уже в игре, её владелец становится пьян.",
        storyteller_note_ru="Может ответить «пас». Выбрав добрую роль (Горожанина или Изгоя), Философ ходит по её ночному порядку, а оригинал пьян, пока Философ жив и трезв.",
        aliases=("философ", "philosopher"),
    ),
    RoleSpec(
        id="artist",
        name_ru="Художник",
        name_en="Artist",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=True,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Раз за игру днём приватно задаёт Рассказчику (в ЛС) любой вопрос с ответом «да» или «нет».",
        storyteller_note_ru="Сверься с Гримуаром и ответь честно «Да» или «Нет» (или «Не знаю», если вопрос не имеет факта). При живом Вихре — строго противоположный ложный ответ!",
        aliases=("художник", "artist"),
    ),
    RoleSpec(
        id="juggler",
        name_ru="Жонглёр",
        name_en="Juggler",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=61,
        not_first_night=True,
        once_per_game=True,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="В свой первый день публично в чате называет до 5 пар «Игрок = Роль». Этой ночью узнаёт, скольких угадал.",
        storyteller_note_ru="Совпадения проверяются на момент ночного хода Жонглёра (учитывая ночные смены Карги/Цирюльника/Фан Гу!). При Вихре — ложное число.",
        aliases=("жонглёр", "жонглер", "juggler"),
    ),
    RoleSpec(
        id="sage",
        name_ru="Мудрец",
        name_en="Sage",
        team="townsfolk",
        default_alignment="good",
        first_night=0,
        other_night=42,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Если ночью убит Демоном: просыпается и узнаёт 2 игроков, один из которых — Демон.",
        storyteller_note_ru="Срабатывает только при смерти от Демона. Если пьян/отравлен или при Вихре — назови 2 игроков, среди которых НЕТ Демона.",
        aliases=("мудрец", "sage"),
    ),
    # ================= ИЗГОИ (4) =================
    RoleSpec(
        id="mutant",
        name_ru="Уродец",
        name_en="Mutant",
        team="outsider",
        default_alignment="good",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Если «помешан» (убеждает стол), что он Изгой — Рассказчик вправе казнить его в любой момент дня.",
        storyteller_note_ru="Следи за репликами Уродца в чате: если прямо и убедительно заявляет, что он Изгой/Уродец — можешь казнить через madness_execute (засчитывается как казнь дня).",
        aliases=("уродец", "мутант", "mutant"),
    ),
    RoleSpec(
        id="sweetheart",
        name_ru="Милашка",
        name_en="Sweetheart",
        team="outsider",
        default_alignment="good",
        first_night=0,
        other_night=41,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Когда умирает, 1 игрок (по выбору Рассказчика) становится пьян до конца игры.",
        storyteller_note_ru="При смерти Милашки выбери игрока (обычно информативного Горожанина), который станет пьян, и запиши через storyteller_decide.",
        aliases=("милашка", "душка", "sweetheart"),
    ),
    RoleSpec(
        id="barber",
        name_ru="Цирюльник",
        name_en="Barber",
        team="outsider",
        default_alignment="good",
        first_night=0,
        other_night=40,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="two_players",
        ability_ru="Если умер сегодня днём или этой ночью: Демон этой ночью может поменять ролями 2 любых игроков (кроме другого Демона).",
        storyteller_note_ru="Если Цирюльник умер трезвым — разбуди Демона в ЛС: он может назвать 2 игроков для обмена ролями (команды сохраняются!) или отказаться («пас»).",
        aliases=("цирюльник", "парикмахер", "barber"),
    ),
    RoleSpec(
        id="klutz",
        name_ru="Растяпа",
        name_en="Klutz",
        team="outsider",
        default_alignment="good",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Когда узнаёт о своей смерти, обязан публично в чате выбрать живого игрока: если тот злой — команда Растяпы проигрывает.",
        storyteller_note_ru="При смерти Растяпы сразу запроси у него в общем чате выбор одного живого игрока. Если трезв и выбрал злого — мгновенная победа Зла!",
        aliases=("растяпа", "неуклюжий", "klutz"),
    ),
    # ================= ПРИСПЕШНИКИ (4) =================
    RoleSpec(
        id="witch",
        name_ru="Ведьма",
        name_en="Witch",
        team="minion",
        default_alignment="evil",
        first_night=24,
        other_night=14,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь выбирает игрока: если завтра он номинирует кого-либо, он мгновенно умирает. При 3 живых игроках теряет способность.",
        storyteller_note_ru="Если проклятый игрок выдвигает номинацию при >=4 живых — он сразу умирает (но выдвинутая им номинация продолжается).",
        aliases=("ведьма", "witch"),
    ),
    RoleSpec(
        id="cerenovus",
        name_ru="Цереновус",
        name_en="Cerenovus",
        team="minion",
        default_alignment="evil",
        first_night=25,
        other_night=15,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player_good_role",
        ability_ru="Каждую ночь выбирает игрока и добрую роль: завтра тот должен быть «помешан» (отыгрывать), что он эта роль, иначе Рассказчик может его казнить.",
        storyteller_note_ru="Жертва сразу получает в ЛС требование отыгрывать выбранную роль. Если днём нарушит помешательство — вправе казнить через madness_execute.",
        aliases=("цереновус", "церенобус", "cerenovus"),
    ),
    RoleSpec(
        id="pit_hag",
        name_ru="Карга",
        name_en="Pit-Hag",
        team="minion",
        default_alignment="evil",
        first_night=0,
        other_night=16,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player_any_role",
        ability_ru="Каждую ночь* выбирает игрока и роль: если этой роли нет в игре, игрок становится ею (сохраняя команду). Если создала Демона — смерти этой ночью на усмотрение Рассказчика.",
        storyteller_note_ru="Нельзя превратить в роль, которая уже есть в игре (ход проходит вхолостую). При создании нового Демона ты сам решаешь, кто умрёт этой ночью (обычно старый Демон или никто).",
        aliases=("карга", "ведьма ямы", "pit-hag", "pithag", "pit_hag"),
    ),
    RoleSpec(
        id="evil_twin",
        name_ru="Злой Близнец",
        name_en="Evil Twin",
        team="minion",
        default_alignment="evil",
        first_night=23,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Он и парный добрый игрок знают друг друга (и Злой Близнец знает роль доброго). Если казнят доброго близнеца — зло побеждает. Добро не может победить, пока оба живы.",
        storyteller_note_ru="В 1-ю ночь познакомь близнецов в ЛС. Следи за замком победы: даже если Демон мёртв, игра идёт, пока оба близнеца живы!",
        aliases=("злой близнец", "близнец", "evil twin", "eviltwin", "evil_twin"),
    ),
    # ================= ДЕМОНЫ (4) =================
    RoleSpec(
        id="fang_gu",
        name_ru="Фан Гу",
        name_en="Fang Gu",
        team="demon",
        default_alignment="evil",
        first_night=0,
        other_night=29,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь* выбирает игрока — тот умирает. Первый убитый так Изгой вместо смерти становится злым Фан Гу, а старый Фан Гу умирает. [+1 Изгой]",
        storyteller_note_ru="Прыжок в Изгоя происходит ровно 1 раз за партию! Новый Фан Гу немедленно узнаёт в ЛС, что стал злым Демоном.",
        aliases=("фан гу", "фангу", "fang gu", "fanggu", "fang_gu"),
    ),
    RoleSpec(
        id="no_dashii",
        name_ru="Но Даши",
        name_en="No Dashii",
        team="demon",
        default_alignment="evil",
        first_night=0,
        other_night=30,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь* выбирает игрока — тот умирает. Травит 2 ближайших соседних Горожан (по часовой и против), даже если те мертвы.",
        storyteller_note_ru="Пропускает Изгоев, Приспешников и Странников, но НЕ перескакивает через мёртвых Горожан!",
        aliases=("но даши", "нодаши", "no dashii", "nodashii", "no_dashii"),
    ),
    RoleSpec(
        id="vortox",
        name_ru="Вихрь",
        name_en="Vortox",
        team="demon",
        default_alignment="evil",
        first_night=0,
        other_night=31,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь* выбирает игрока — тот умирает. Все способности Горожан выдают ложную информацию. Если днём не было казни — зло побеждает.",
        storyteller_note_ru="Даже пьяный/отравленный Горожанин при Вихре обязан получить ЛОЖНУЮ инфу! Изгнание Странника казнью не считается.",
        aliases=("вихрь", "вортокс", "vortox"),
    ),
    RoleSpec(
        id="vigormortis",
        name_ru="Вигормортис",
        name_en="Vigormortis",
        team="demon",
        default_alignment="evil",
        first_night=0,
        other_night=32,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь* выбирает игрока — тот умирает. Убитые им Приспешники сохраняют способность и травят 1 соседнего Горожанина. [-1 Изгой]",
        storyteller_note_ru="Только Приспешники, убитые лично Вигормортисом, сохраняют способность мёртвыми и травят одного из 2 ближайших к ним Горожан.",
        aliases=("вигормортис", "вигор", "vigormortis"),
    ),
    # ================= СТРАННИКИ (5) =================
    RoleSpec(
        id="thief",
        name_ru="Вор",
        name_en="Thief",
        team="traveller",
        default_alignment="either",
        first_night=1,
        other_night=1,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="player",
        ability_ru="Каждую ночь выбирает игрока (не себя): завтра голос этого игрока считается за -1.",
        storyteller_note_ru="Странник: выбирает кого-то кроме себя; движок автоматически вычитает 1 голос при его голосовании ЗА.",
        aliases=("вор", "thief"),
    ),
    RoleSpec(
        id="harlot",
        name_ru="Куртизанка",
        name_en="Harlot",
        team="traveller",
        default_alignment="either",
        first_night=0,
        other_night=2,
        not_first_night=True,
        once_per_game=False,
        needs_night_choice=True,
        choice_kind="living_player",
        ability_ru="Каждую ночь* выбирает живого игрока: если тот согласен, Куртизанка узнаёт его роль, но оба могут умереть.",
        storyteller_note_ru="Спроси выбранного игрока в ЛС, согласен ли он открыть роль. Если да — покажи роль Куртизанке и реши, умирают ли оба этой ночью.",
        aliases=("куртизанка", "харлот", "harlot"),
    ),
    RoleSpec(
        id="judge",
        name_ru="Судья",
        name_en="Judge",
        team="traveller",
        default_alignment="either",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=True,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Раз за игру, когда номинирован другой игрок: может принудительно казнить или помиловать его.",
        storyteller_note_ru="Используется днём в чате во время голосования по чужой номинации.",
        aliases=("судья", "judge"),
    ),
    RoleSpec(
        id="beggar",
        name_ru="Попрошайка",
        name_en="Beggar",
        team="traveller",
        default_alignment="either",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Может голосовать, только потратив жетон голоса. Когда мёртвый игрок отдаёт ему свой жетон, Попрошайка узнаёт, злой тот или добрый.",
        storyteller_note_ru="Мёртвый может отдать жетон Попрошайке («отдаю жетон @попрошайка») — Попрошайка в ЛС узнаёт его команду.",
        aliases=("попрошайка", "нищий", "beggar"),
    ),
    RoleSpec(
        id="scapegoat",
        name_ru="Козёл отпущения",
        name_en="Scapegoat",
        team="traveller",
        default_alignment="either",
        first_night=0,
        other_night=0,
        not_first_night=False,
        once_per_game=False,
        needs_night_choice=False,
        choice_kind="none",
        ability_ru="Если игрока его команды казнили: Рассказчик может решить, что Козёл отпущения умирает вместо него.",
        storyteller_note_ru="При казни игрока той же команды, что и Козёл отпущения, можешь перевести казнь на Козла отпущения.",
        aliases=("козёл отпущения", "козел отпущения", "козёл", "козел", "scapegoat"),
    ),
)

ROLES_BY_ID: dict[str, RoleSpec] = {r.id: r for r in ROLES_LIST}
ROLES_BY_TEAM: dict[str, tuple[RoleSpec, ...]] = {
    team: tuple(r for r in ROLES_LIST if r.team == team)
    for team in ("townsfolk", "outsider", "minion", "demon", "traveller")
}
GOOD_ROLES_IDS: tuple[str, ...] = tuple(r.id for r in ROLES_LIST if r.team in ("townsfolk", "outsider"))
EVIL_ROLES_IDS: tuple[str, ...] = tuple(r.id for r in ROLES_LIST if r.team in ("minion", "demon"))
ALL_NON_TRAVELLER_IDS: tuple[str, ...] = GOOD_ROLES_IDS + EVIL_ROLES_IDS

_ALIAS_MAP: dict[str, str] = {}
for _r in ROLES_LIST:
    _ALIAS_MAP[_r.id.lower()] = _r.id
    _ALIAS_MAP[_r.name_ru.lower().replace("ё", "е")] = _r.id
    _ALIAS_MAP[_r.name_en.lower()] = _r.id
    for _al in _r.aliases:
        _ALIAS_MAP[_al.lower().replace("ё", "е")] = _r.id


def resolve_role_id(query: str) -> Optional[str]:
    """Match a Russian/English role name, stem, or ID to a canonical S&V role_id."""
    q = re.sub(r"[^a-zа-яё0-9_\-\s]", "", (query or "").strip().lower()).replace("ё", "е")
    q = re.sub(r"\s+", " ", q).strip()
    if not q:
        return None
    if q in _ALIAS_MAP:
        return _ALIAS_MAP[q]
    # Prefix / stem match for Russian declensions ("часовщиком", "фан гу", "цереновусом", "каргой")
    if len(q) >= 4:
        for k, rid in _ALIAS_MAP.items():
            if len(k) >= 4 and (q.startswith(k[: max(4, len(k) - 2)]) or k.startswith(q[: max(4, len(q) - 2)])):
                return rid
    return None


def format_script_reference_ru() -> str:
    """Compact Russian cheat-sheet of all 30 Sects & Violets roles for players (/мояроль / /слигра лист)."""
    lines = ["📜 **Лист сценария «Секты и Фиалки»** (* — не в 1-ю ночь)"]
    order = [
        ("townsfolk", "🔵 ГОРОЖАНЕ (13)"),
        ("outsider", "🩵 ИЗГОИ (4)"),
        ("minion", "🟠 ПРИСПЕШНИКИ (4)"),
        ("demon", "🔴 ДЕМОНЫ (4)"),
        ("traveller", "🟣 СТРАННИКИ (5)"),
    ]
    for team, hdr in order:
        lines.append(f"\n**{hdr}**")
        for r in ROLES_BY_TEAM[team]:
            star = "*" if r.not_first_night else ""
            lines.append(f"• **{r.name_ru}{star}** — {r.ability_ru}")
    return "\n".join(lines)
