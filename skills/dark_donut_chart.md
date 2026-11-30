# Скилл: Тёмный donut-график с процентами в центре и легендой
Строит красивую кольцевую диаграмму (donut) в тёмной теме matplotlib с суммарным числом в центре, процентами в легенде и сохранением в PNG с проверкой размера файла. Готовый паттерн для любой категориальной статистики.

## Когда использовать
- Просят красивый donut/кольцевой график по категориям
- Нужна визуализация долей (боты vs люди, топ источников, распределение) в тёмной теме
- Нужен график с процентами в легенде и числом в центре кольца

## Рецепт
```python
import matplotlib.pyplot as plt
import os

# --- Входные данные: замени на свои категории и значения ---
labels = ["Категория A", "Категория B", "Категория C"]
vals = [20, 9, 1]
colors = ["#6c8cff", "#ffb454", "#ff6c8c"]
title = "Распределение по категориям"
center_unit = "всего"
out_path = "/workspace/donut.png"

total = sum(vals)
assert total > 0, "Сумма значений должна быть > 0"

plt.style.use("dark_background")
plt.rcParams["font.family"] = "DejaVu Sans"

fig, ax = plt.subplots(figsize=(8, 6), dpi=150)
fig.patch.set_facecolor("#111318")

wedges, _ = ax.pie(
    vals, colors=colors, startangle=90, counterclock=False,
    wedgeprops=dict(width=0.42, edgecolor="#111318", linewidth=2),
)

# Число в центре кольца
ax.text(0, 0.10, f"{total}", ha="center", va="center",
        color="#ffffff", fontsize=32, fontweight="bold")
ax.text(0, -0.14, center_unit, ha="center", va="center",
        color="#9aa3b5", fontsize=12)

# Легенда с процентами
legend_labels = [f"{clean_plot_label(l, 22)} — {v} ({v/total:.0%})" for l, v in zip(labels, vals)]
ax.legend(wedges, legend_labels, loc="lower center", bbox_to_anchor=(0.5, -0.10),
          frameon=False, fontsize=11, labelcolor="#e8ecf5")

ax.set_title(title, color="#ffffff", fontsize=14, pad=14)
plt.tight_layout()
plt.savefig(out_path, facecolor=fig.get_facecolor())
plt.close(fig)

size = os.path.getsize(out_path)
print("saved:", out_path, "| size:", size, "bytes | vals:", vals)
assert size > 5000, "Файл слишком маленький, проверь данные"

# Отправка в чат (раскомментируй при необходимости):
# print(inspect_image(out_path))
# send_photo(out_path, caption=title)
```
