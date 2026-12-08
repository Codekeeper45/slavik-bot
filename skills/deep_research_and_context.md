# Скилл: Глубокий сбор контекста, фактов и исследование (Чат + Форум + Веб + Pinterest)
Используй, когда нужно реально разобраться в теме, собрать полную картину по чату/форуму/фандому, посчитать статистику за всё время или подготовить богатые факты и референсы перед созданием стикеров, артов или подробного разбора.

## Золотое правило
Никогда не гадай по последним 10 сообщениям и не додумывай внешние фандомы/персонажей из головы! Комбинируй 2–3 read-only инструмента параллельно (в одном шаге) и при необходимости копай на 2–3 шага вглубь.

## 1. Глубокий сбор фактов по чату (включая все разделы/топики форума)
- Первые сообщения и история с `#1`:
  `chat_read_history(mode="oldest", limit=30)` или в `python_repl`: `chat_oldest(limit=50)`
- Точный поиск с синонимами за ВСЁ время + точный подсчёт уникальных авторов:
  `chat_search(queries=["слово1", "слово2", "слово3"], deep=True, limit=500)`
- Срез всех активных тем, персонажей и мемов чата (работает быстро параллельно):
  `get_chat_digest(limit=1200, focus="персонажи, мемы, локальные шутки")`
- Смысловой разведчик (находит эпизоды даже без точных ключевых слов):
  `chat_ant_search(query="описание ситуации")` + `hybrid_search(query="...")`
- Увидеть контекст вокруг найденного `#msg_id` и рассмотреть фото:
  `chat_read_context(message_id=12345, before=10, after=10)` и `chat_inspect_image(message_id=12345)`
- В `python_repl` для кастомного анализа по всему чату (частоты, топы, сбор по разделам):
```python
msgs = chat_recent(limit=1500)
# Группировка по авторам, темам, медиа, поиск главных локальных мемов
from collections import Counter
top_authors = Counter(m["sender_name"] for m in msgs if m.get("sender_name")).most_common(12)
photo_msgs = [m for m in msgs if m.get("media_type") in ("photo", "фото", "sticker", "стикер")][:15]
print("Топ:", top_authors)
print("Свежие медиа:", [(m["msg_id"], m["sender_name"], (m.get("text") or "")[:60]) for m in photo_msgs])
```

## 2. Подготовка к стикерам/артам по фандомам (аниме, игры, сериалы, персонажи)
1. Сначала ПАРАЛЛЕЛЬНО проверь канон и внешность персонажей:
   - `web_search(query="<тайтл> главные персонажи внешность мемы")`
   - `pinterest(action="search", query="<тайтл> characters chibi sticker art", max_results=8)`
2. Если нужны локальные визуальные референсы чата — добавь `find_chat_references(query="...")`.
3. Передай реальные `ref_urls` (из Pinterest), `ref_msg_ids`/`ref_media_ids` (из чата) и конкретные имена/черты персонажей в `generate_sticker_set` или `generate_art`.
4. По умолчанию в `generate_sticker_set` оставляй `custom_pack_title=""` (зальёт в основной официальный пак Славика); отдельное название задавай только если прямо попросили новый отдельный стикерпак.

## 3. Проверка фактов и честность
- Если пользователь говорит «не добавилось / ссылка не работает / не удалилось» — не придумывай оправданий: сразу вызови `sticker_pack(action="info")` или `chat_read_history(mode="latest", limit=15)` и скажи ровно то, что реально подтверждено API.


## Работа со сверхгруппами-форумами (мульти-разделы / топики) и админами
- **Список разделов:** `topics = chat_topics()` — возвращает `[{"topic_id": ..., "title": ...}]`.
- **Выборочный поиск сразу по нескольким разделам:** передавай `topic_ids=["Арты", "Новости"]` (названия или ID) или `topic_ids=["all"]` в `chat_read_history`, `chat_search`, `get_chat_digest`, `find_chat_references`, `hybrid_search`, `chat_recent`, `chat_history_by_date`!
- **Список админов (включая анонимных и создателя):** напрямую без Docker `chat_info(action="admins")` / `chat_info(action="members")` (или в `python_repl`: `chat_admins()` / `chat_members(admins_only=True)`) — возвращает `is_admin`, `role` (`creator`/`admin`), `custom_title`, `anonymous`. Для реплая админу можно сразу передавать `reply_to_message(target_user="админ", text=...)`.
