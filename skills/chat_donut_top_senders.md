# Скилл: Donut-диаграмма активности участников чата с топ-N и легендой
Строит кольцевую (donut) диаграмму распределения сообщений по участникам за последние N сообщений: выделяет топ-N отправителей, остальных объединяет в «Остальные», выводит проценты, общую сумму в центре и отсортированную легенду с числами.

## Когда использовать
- Просят круговую/кольцевую диаграмму активности участников чата
- Нужен топ-N самых активных авторов за последние N сообщений с картинкой
- Требуется визуализация распределения сообщений по людям с легендой и процентами

## Рецепт
```python
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from collections import Counter

# --- Параметры ---
LIMIT = 2000          # сколько последних сообщений брать
TOP_N = 15            # сколько участников выделить в топ
TITLE = 'Активность чата'
OUT_PATH = 'donut.png'

# msgs — список словарей сообщений из chat_recent (поля: sender_name и т.п.)
# Если msgs ещё не загружен, получи его через инструмент chat_recent с нужным лимитом.

c = Counter(m.get('sender_name') or 'Неизвестный' for m in msgs)
top = c.most_common(TOP_N)

names = [n for n, _ in top]
vals = [v for _, v in top]
total = sum(c.values())
others = total - sum(vals)

labels = names + (['Остальные'] if others > 0 else [])
sizes = vals + ([others] if others > 0 else [])

cmap = plt.get_cmap('tab20')
colors = [cmap(i / max(len(sizes), 1)) for i in range(len(sizes))]

fig, ax = plt.subplots(figsize=(9, 9), dpi=110)
wedges, _, autot = ax.pie(
    sizes, colors=colors, startangle=120, counterclock=False,
    autopct=lambda p: f'{p:.1f}%' if p > 2 else '', pctdistance=0.82,
    wedgeprops=dict(width=0.42, edgecolor='white', linewidth=1.5),
)
for t in autot:
    t.set_fontsize(9)
    t.set_color('black')

ax.text(0, 0.06, f'{total}', ha='center', fontsize=30, fontweight='bold')
ax.text(0, -0.12, 'сообщений', ha='center', fontsize=13, color='#555')

legend_labels = [f'{i+1}. {clean_plot_label(n, 22)} — {v}' for i, (n, v) in enumerate(top)]
if others > 0:
    legend_labels.append(f'Остальные — {others}')
ax.legend(wedges, legend_labels, loc='center left', bbox_to_anchor=(1.02, 0.5),
          fontsize=11, frameon=False, title=f'Топ-{TOP_N} по сообщениям', title_fontsize=13)
ax.set_title(f'{TITLE}: последние {total} сообщений', fontsize=16, fontweight='bold', pad=15)
plt.tight_layout()
plt.savefig(OUT_PATH, bbox_inches='tight', facecolor='white')
plt.close(fig)
print('saved', OUT_PATH)

# Отправка в чат:
# print(inspect_image(OUT_PATH))
# send_photo(OUT_PATH, caption=f'Топ-{TOP_N} по сообщениям за последние {total} сообщений')
```
