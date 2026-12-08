# Скилл: Статистика, графики, Excel/Word и аналитика чата
Используй, когда просят статистику чата, топ активных/флудеров, несколько графиков (donut + символы + слова), график по часам/дням или выгрузку в Excel/Word.

> ⚠️ Все хелперы (`chat_recent`, `chat_history_by_date`, `clean_plot_label`, `inspect_image`, `send_photo`, `send_file`, `read_skill`) **УЖЕ доступны глобально** — НЕ пиши `import read_skill` и НЕ переопределяй `clean_plot_label`!
> ⚠️ Библиотеки **`matplotlib`, `PIL`, `numpy`, `pandas`, `openpyxl`, `xlsxwriter`, `docx` (`python-docx`)** уже предустановлены — НЕ запускай `!pip install` (в контейнере нет сети).

## 1. Сбор данных
```python
msgs = chat_recent(limit=2000)  # свежие сообщения прямо из Telegram (UTC+5)
# Или за конкретный день / период:
# msgs = chat_history_by_date(date_from='2026-11-24', date_to='2026-11-30', max_messages=3000)
# Свои сообщения ищи через m['is_self'] (или m['is_bot'] — в Telegram имя аккаунта 'Slavik', не 'Славик'!),
# а сторонних Telegram-ботов (Мурка, Iris и т.п.) — через m['is_tg_bot']!
info = chat_info()
```

## 2. ОБЯЗАТЕЛЬНЫЙ пайплайн для графиков: `savefig` → `inspect_image` → ОДИН `send_photo`
**`show(fig)` сохраняет картинку только локально в `/workspace` и ничего не отправляет в Telegram** — чтобы отправить итоговый проверенный график в чат, всегда вызывай ОДИН раз `send_photo(path, caption=...)` после `inspect_image(path)`!
Если просят **несколько графиков** (напр. donut по сообщениям + символы + слова) — рисуй их **ВСЕ В ОДНОЙ широкой фигуре** (`figsize=(21, 8)`, `subplots(1, 3)` или `GridSpec`), а не 3 отдельными сообщениями!

```python
import matplotlib.pyplot as plt
from collections import Counter

plt.style.use("dark_background")
plt.rcParams["font.family"] = "DejaVu Sans"

counts = Counter(m["sender_name"] for m in msgs if m.get("sender_name"))
top = counts.most_common(20)
tail = counts.most_common()[20:]  # Хвост («Остальные») — сохраняй в переменной для ответов текстом!

# ВСЕГДА прогоняй ники через встроенный clean_plot_label() — он сам конвертит 𝐕𝐮𝐥𝐜𝐚𝐧 -> Vulcan и убирает все неподдерживаемые глифы!
labels = [clean_plot_label(k, 20) for k, _ in top]
vals = [v for _, v in top]

fig, axes = plt.subplots(1, 3, figsize=(21, 8), dpi=140)
fig.patch.set_facecolor("#111318")
# ... рисуй 1-я панель Donut (ax.pie + wedgeprops=dict(width=0.42)), 2-я и 3-я — отсортированные по убыванию barh ...
plt.tight_layout()

# ШАГ А: сначала сохрани локально (в чат НИЧЕГО не улетает!)
fig.savefig("/workspace/dashboard.png", dpi=140, bbox_inches="tight", facecolor=fig.get_facecolor())
plt.close(fig)
```

- **ШАГ Б: обязательно проверь вёрстку глазами ДО отправки:**
  `inspect_image('/workspace/dashboard.png', 'Читаемы ли подписи и легенда? Нет ли наложений, обрезанных краёв или квадратиков?')`
  Если нашёл косяк — поправь код и пересохрани `/workspace/dashboard.png` (в чат всё ещё ничего не улетело!).
- **ШАГ В: когда график идеален — отправь ОДИН раз:**
  `send_photo('/workspace/dashboard.png', caption='Топ-20 за последние 2000 сообщений: сообщения / символы / слова')`

## 3. Экспорт в Excel (`.xlsx`) и Word (`.docx`)
Используй предустановленные `openpyxl` и `docx` (не собирай XML вручную!):
```python
import openpyxl
from docx import Document

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Топ-20"
ws.append(["Участник", "Сообщений", "Символов", "Слов"])
# ... заполни строки ...
wb.save("/workspace/аналитика_чата.xlsx")

doc = Document()
doc.add_heading("Аналитика чата", level=1)
doc.add_paragraph("...")
doc.save("/workspace/аналитика_чата.docx")

# Отправляй каждый файл по одному и печатай результат:
print(send_file("/workspace/аналитика_чата.xlsx", caption="Excel: топ-20 и выгрузка"))
print(send_file("/workspace/аналитика_чата.docx", caption="Word: сводка обсуждений"))
```

## 4. Точность цифр и правки после графика
- **Печатай все итоговые цифры в `stdout`** (`total_msgs`, `total_users`, `total_chars`, `total_words`, число «Остальных») — в текстовом ответе бери суммы только из `stdout`, чтобы текст и заголовок графика сходились 1-в-1.
- **«Запросы к боту» ≠ «сообщения бота»:** если просят посчитать *запросы/обращения* к ботам, считай сообщения **от людей** (реплаи на бота + обращения/команды по `msg_id`, без двойного счёта `ответы + /сл`), и отдельно можешь указать сколько сообщений ответил сам бот (`is_self` / `is_tg_bot`).
- **Правка того же графика (только по реплаю/просьбе поправить прошлый):** его код временно (1.5ч) сохраняется в скрытом `/workspace/.last_chart.py` — правь его и живые переменные, не перевыкачивая историю. Для любых новых графиков пиши свободно с нуля.
- Если спросили «кто такие остальные?» — просто выведи `tail` текстом без перерисовки.
