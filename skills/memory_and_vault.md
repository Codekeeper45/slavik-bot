# Скилл: Память, Дворец Памяти, Медиа-сейф, цитаты и уборка своих сообщений
Используй для осознанного запоминания важных событий чата, сохранения/выдачи мемов из сейфа, напоминаний и аккуратного управления своими сообщениями.

## Память и Медиа-сейф
- Запомнить факт о человеке: `remember_user("sender" | "@user" | "replied", "краткий факт")`
- Дворец Памяти (залы: `facts`, `events`, `preferences`, `promises`, `open_loops`, `memes`):
  `save_palace("memes", "В ТостерЧате все шутят про...", keywords="тостер мем", salience=7)`
  `search_palace("ключевое слово")`
- Сохранить мем/фото/гиф из чата или `/workspace` в сейф: `save_media(msg_id_or_path, title="...", tags="...")`
- Достать и скинуть из сейфа: `items = list_media("тег")` → `send_saved_media(items[0]["id"], caption="...")`
- Напомнить позже (Agenda): `schedule_followup("спросить как прошёл релиз", delay_minutes=120, target_user=SENDER_NAME)`

## Цитаты и управление своими сообщениями
- Отправить ответ с нативной частичной цитатой Telegram: `send_quote("твой ответ", reply_to=msg_id, quote_text="точная фраза")`
- Исправить своё сообщение: `edit_my_message(my_msg_id, "исправленный текст")`
- Удалить свои сообщения по просьбе: `delete_my_message(msg_ids=[...])` или `delete_my_message(last_n=1)`
