# Скилл: Гонка лидеров чата — анимированный GIF с накоплением сообщений
Строит GIF-анимацию «гонки» топ-10 участников чата: на каждом кадре горизонтальные бары показывают накопленное число сообщений к определённому моменту времени, что даёт наглядный ролик о том, как менялись лидеры.

## Когда использовать
- Пользователь просит сделать гифку/анимацию со статистикой активности участников
- Нужна динамическая визуализация гонки лидеров по сообщениям за период
- Запрос на «стату в виде гифки» или анимированный дашборд чата

## Рецепт
```python
import io, os
from datetime import datetime
from collections import Counter, defaultdict
from PIL import Image
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

# --- параметры ---
LIMIT = 2000          # сколько последних сообщений брать
TOP_N = 10            # сколько лидеров показывать
N_FRAMES = 45         # число кадров GIF
FRAME_MS = 100        # длительность кадра, мс
OUT_PATH = '/workspace/chat_race.gif'

msgs = chat_recent(limit=LIMIT)

def parse_dt(d):
    if not d:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(d[:len(fmt) + 2 if '%S' in fmt else len(fmt)], fmt)
        except Exception:
            pass
    return None

times, senders = [], []
for m in msgs:
    t = parse_dt(m.get('date_local') or m.get('date'))
    if t is None:
        continue
    times.append(t)
    senders.append(clean_plot_label(m.get('sender_name') or '??', max_len=24))

if not times:
    raise RuntimeError('Нет валидных сообщений для построения GIF')

order = sorted(range(len(times)), key=lambda i: times[i])
cnt = Counter(senders)

cum = defaultdict(int)
frame_data = []
for i in order:
    cum[senders[i]] += 1
    frame_data.append((times[i], dict(cum)))

all_show = set()
for _, snap in frame_data:
    for name, _ in sorted(snap.items(), key=lambda x: x[1], reverse=True)[:TOP_N]:
        all_show.add(name)
cmap = plt.get_cmap('tab20')
color_map = {n: cmap(i % 20) for i, n in enumerate(sorted(all_show))}
maxv = cnt.most_common(1)[0][1]

idxs = np.linspace(0, len(frame_data) - 1, N_FRAMES).astype(int)
sel = [frame_data[i] for i in idxs]

frames = []
for t, snap in sel:
    items = sorted(snap.items(), key=lambda x: x[1], reverse=True)[:TOP_N]
    names = [k for k, _ in items][::-1]
    vals = [v for _, v in items][::-1]
    fig, ax = plt.subplots(figsize=(8, 4.5), dpi=80)
    ax.barh(names, vals, color=[color_map[n] for n in names])
    ax.set_xlim(0, maxv * 1.12)
    ax.set_title(f"Гонка лидеров чата — {t.strftime('%d.%m %H:%M')}", fontsize=11)
    for b, v in zip(ax.containers[0], vals):
        ax.text(b.get_width() + 1, b.get_y() + b.get_height() / 2, str(v),
                va='center', ha='left', fontsize=7)
    ax.tick_params(axis='y', labelsize=8)
    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format='png')
    plt.close(fig)
    buf.seek(0)
    with Image.open(buf) as fr_im:
        frames.append(fr_im.convert('RGB').resize((640, 360)))

frames[0].save(OUT_PATH, save_all=True, append_images=frames[1:],
               duration=FRAME_MS, loop=0, optimize=True)
print('gif saved:', OUT_PATH, 'frames:', len(frames), 'bytes:', os.path.getsize(OUT_PATH))
send_file(OUT_PATH, caption='Гонка лидеров чата')
```
