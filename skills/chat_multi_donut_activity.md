# Скилл: Мульти-донут графики активности чата (сообщения/символы/слова)
Строит три рядом стоящих donut-диаграммы топ-N участников чата по количеству сообщений, символов и слов за последние N сообщений, с читаемой легендой и очисткой эмодзи/юникода из ников.

## Когда использовать
- Запрос на график активности участников чата по сообщениям/символам/словам
- Нужна визуализация топ-N активных участников за последние N сообщений
- Сравнение метрик вовлечённости участников (msgs vs chars vs words)

## Рецепт
```python
import re
from collections import Counter
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# --- Параметры ---
TOP_N = 20
OUT_PATH = "/workspace/chat_activity_donuts.png"
TITLE = "Активность чата · последние сообщения"

# msgs — список словарей вида {"sender_name": str, "text": str}
# (получается через chat_recent / chat_history в вашем пайплайне)

def clean_nick(name: str, max_len: int = 22) -> str:
    """Используй встроенный clean_plot_label() (с настоящей проверкой глифов DejaVuSans и NFKC!)."""
    return clean_plot_label(name, max_len=max_len)

msgs_by = Counter()
chars_by = Counter()
words_by = Counter()

for m in msgs:
    name = m.get("sender_name")
    if not name:
        continue
    txt = m.get("text") or ""
    msgs_by[name] += 1
    chars_by[name] += len(txt)
    words_by[name] += len(re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", txt))

if not msgs_by:
    raise RuntimeError("Нет данных для построения графиков")

# Единый порядок участников: по сообщениям (топ-N), чтобы легенды были сопоставимы
ordered = [n for n, _ in msgs_by.most_common(TOP_N)]

def series(counter):
    return [counter.get(n, 0) for n in ordered]

datasets = [
    ("Сообщения", series(msgs_by)),
    ("Символы", series(chars_by)),
    ("Слова", series(words_by)),
]

plt.rcParams["font.family"] = "DejaVu Sans"
fig, axes = plt.subplots(1, 3, figsize=(21, 7.5), dpi=110)
cmap = plt.cm.tab20.colors

for ax, (title, vals) in zip(axes, datasets):
    total = sum(vals)
    if total == 0:
        ax.set_title(f"{title}\nнет данных")
        ax.axis("off")
        continue
    wedges, _ = ax.pie(
        vals,
        startangle=90,
        counterclock=False,
        colors=cmap,
        wedgeprops=dict(width=0.42, edgecolor="white", linewidth=1),
    )
    legend_labels = [
        f"{i+1}. {clean_nick(n)} · {v:,}"
        for i, (n, v) in enumerate(zip(ordered, vals))
    ]
    ax.legend(
        wedges, legend_labels,
        loc="center left", bbox_to_anchor=(1.02, 0.5),
        fontsize=8.5, labelspacing=0.6,
    )
    ax.set_title(f"{title}\nвсего: {total:,}", fontsize=13, fontweight="bold")

fig.suptitle(TITLE, fontsize=15, fontweight="bold")
fig.tight_layout()
fig.savefig(OUT_PATH, bbox_inches="tight")
print(f"saved: {OUT_PATH}")

# Проверка и отправка в чат (1 раз!):
# print(inspect_image(OUT_PATH))
# send_photo(OUT_PATH, caption=f"Топ {TOP_N}: сообщения / символы / слова")
```
