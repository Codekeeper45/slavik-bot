# Скилл: Статистика, графики и аналитика текущего чата (matplotlib + chat_recent)
Используй, когда просят статистику чата, топ активных/флудеров, график сообщений по часам, топ реакций, анализ темы или облако/частотность слов.

## Сбор данных
```python
msgs = chat_recent(limit=200)  # свежие сообщения прямо из Telegram (UTC+5) с sender_name, date_local, text, reactions
# Или за конкретный день (вчера / сегодня / 'YYYY-MM-DD', даже если Славик зашёл в чат позже!):
# msgs = chat_history_by_date(period='yesterday', max_messages=600)
info = chat_info()
```

## Оформление графика (чистый dark-mode + кириллица)
```python
import matplotlib.pyplot as plt
from collections import Counter

plt.style.use("dark_background")
plt.rcParams["font.family"] = "DejaVu Sans"

counts = Counter(m["sender_name"] for m in msgs if m["sender_name"])
top = counts.most_common(8)
names = [k for k, _ in reversed(top)]
vals = [v for _, v in reversed(top)]

fig, ax = plt.subplots(figsize=(9, 5), dpi=150)
fig.patch.set_facecolor("#111318")
ax.set_facecolor("#161922")
bars = ax.barh(names, vals, color="#6c8cff", height=0.6)
ax.bar_label(bars, padding=6, color="#e8ecf5", fontsize=10, fontweight="bold")
ax.set_title(f"Топ активности в «{info['title']}» (последние {len(msgs)} сообщ.)", color="#ffffff", fontsize=13, pad=12)
ax.spines[["top", "right"]].set_visible(False)
plt.tight_layout()
show(fig, caption="Срез активности чата")
plt.close(fig)
```
