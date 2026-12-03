# Скилл: Гонка лидеров чата — плавная Bar Chart Race анимация (HD GIF / silent MP4)
Строит плавную тёмную анимацию «гонки столбиков» (Bar Chart Race) топ-10..12 участников чата с **плавным перетеканием позиций при обгоне** и рендером через `PIL + ffmpeg` в немой H.264 MP4 (`as_gif=True` → Telegram показывает его как нативную HD-гифку в 20 fps, рендер занимает ~2 секунды вместо 30с на matplotlib+PIL GIF!).

## Когда использовать
- Просят сделать гифку/анимацию со статистикой активности участников или «гонку столбиков как у мурки»
- Нужна динамическая визуализация смены лидеров по сообщениям за день / неделю / период

## Ключевые правила скорости и качества
1. **Сбор данных (ультра-быстрый путь `chat_sql`!):** для «всей истории» или многодневного диапазона используй **`chat_sql("SELECT CAST(ts/3600 AS INT)*3600 AS bucket, sender_name, COUNT(*) AS cnt FROM chat_messages GROUP BY bucket, sender_name ORDER BY bucket")`** — возвращает готовые агрегаты за **~15 мс** без скачивания 15 000 сырых сообщений! Если нужны точные сообщения за короткое окно (`today`/`24h`), подойдёт и `chat_history_by_date(period='today', max_messages=15000)`.
2. **Не рендерь 200 кадров через `matplotlib` + `PIL save_all` GIF** — это медленно (20–40с) и весит мегабайты с рывками. Рисуй чистые кадры напрямую в `PIL.ImageDraw` (`rounded_rectangle`) и гони raw RGB-поток в **`ffmpeg` (`libx264`, `-pix_fmt yuv420p`, `-an`, `-movflags +faststart`)** → 240 кадров 960×620 рендерятся за **~2 сек** и весят ~400 КБ!
3. **Плавные обгоны:** интерполируй НЕ только ширину столбиков `val`, но и **вертикальную позицию `rank`** (экспоненциальное сглаживание или сплайн между бакетами), тогда участники плавно проплывают мимо друг друга.
4. **Отправка как GIF:** вызывай `send_file('/workspace/chat_race.mp4', caption='...', as_gif=True)` — Telegram покажет файл как автопроигрываемую зацикленную HD-гифку! (Перед отправкой проверь 1 ключевой кадр через `inspect_image('/workspace/race_preview.png', ...)`.)

## Готовый быстрый рецепт (PIL + ffmpeg, ~2 сек рендер)
```python
import os, math, pickle, subprocess
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from PIL import Image, ImageDraw, ImageFont

TZ_LOCAL = timezone(timedelta(hours=5))

# --- 1. Сбор данных (подставь нужный period / date_from..date_to) ---
PERIOD = "today"   # или "yesterday", "24h", "week", либо date_from/date_to
TOP_N = 12
W, H, FPS = 960, 620, 20
N_BUCKETS = 40     # опорных точек времени
SUB_FRAMES = 5     # плавных кадров между точками (итого ~200 + 40 пауза в конце = 12 сек)
HOLD_END = 40
OUT_MP4 = "/workspace/chat_race.mp4"

info = chat_info()
chat_title = clean_plot_label(info.get("title") or "Чат", 34)
msgs = chat_history_by_date(period=PERIOD, max_messages=15000)
# Для многодневных диапазонов можно сохранять на диск:
# with open("/workspace/_race_msgs.pkl", "wb") as f: pickle.dump(msgs, f)

# Исключаем сторонних ботов (если просили только людей — оставь фильтр; для всех убери условие)
rows = []
for m in msgs:
    if m.get("is_tg_bot"):
        continue
    ts = float(m.get("ts") or 0)
    if ts <= 0:
        continue
    name = clean_plot_label(m.get("sender_name") or "??", max_len=20)
    rows.append((ts, name))

if len(rows) < 5:
    raise RuntimeError("Слишком мало сообщений за выбранный период")
rows.sort(key=lambda x: x[0])

# --- 2. Накопительные бакеты ---
t0, t1 = rows[0][0], rows[-1][0]
span = max(1.0, t1 - t0)
edges = [t0 + span * (i / N_BUCKETS) for i in range(1, N_BUCKETS + 1)]
cum = defaultdict(int)
snaps = []
idx = 0
for te in edges:
    while idx < len(rows) and rows[idx][0] <= te:
        cum[rows[idx][1]] += 1
        idx += 1
    snaps.append((te, dict(cum)))

# Цвета закреплены за каждым участником
PALETTE = [
    (56, 189, 248), (52, 211, 153), (251, 191, 36), (167, 139, 250),
    (244, 114, 182), (248, 113, 113), (251, 146, 60), (45, 212, 191),
    (96, 165, 250), (250, 204, 21), (192, 132, 252), (74, 222, 128),
]
all_names = sorted({n for _, s in snaps for n in s})
colors = {n: PALETTE[i % len(PALETTE)] for i, n in enumerate(all_names)}

def _load_font(bold=False, size=18):
    cands = (
        ["/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
        if bold else
        ["/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    )
    for p in cands:
        if os.path.isfile(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()

F_TITLE = _load_font(True, 22)
F_SUB = _load_font(False, 14)
F_TIME = _load_font(True, 24)
F_NAME = _load_font(True, 15)
F_VAL = _load_font(True, 15)

# --- 3. Плавная интерполяция значений и рангов + прямой pipe в ffmpeg ---
cmd = [
    "ffmpeg", "-y", "-v", "error",
    "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
    "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "23",
    "-an", "-movflags", "+faststart", OUT_MP4,
]
proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

smooth_rank = {}
smooth_val = {}
smooth_max = 10.0

def draw_frame(ts_cur, snap_vals):
    global smooth_max
    ranked = sorted(snap_vals.items(), key=lambda x: (-x[1], x[0]))
    target_rank = {n: i for i, (n, _) in enumerate(ranked[:TOP_N + 3])}
    for n, v in ranked[:TOP_N + 3]:
        tr = float(target_rank[n])
        smooth_rank[n] = smooth_rank.get(n, float(TOP_N + 1)) * 0.65 + tr * 0.35
        smooth_val[n] = smooth_val.get(n, float(v)) * 0.55 + float(v) * 0.45
    top_max = max((v for _, v in ranked[:TOP_N]), default=1)
    smooth_max = max(5.0, smooth_max * 0.8 + float(top_max) * 0.2)

    img = Image.new("RGB", (W, H), (11, 18, 30))
    dr = ImageDraw.Draw(img)
    # Карточка
    dr.rounded_rectangle([18, 16, W - 18, H - 16], radius=16, fill=(16, 25, 41), outline=(35, 52, 79), width=1)
    # Шапка
    dr.text((42, 34), f"Гонка лидеров «{chat_title}» (сообщения)", fill=(241, 245, 249), font=F_TITLE)
    d_from_s = datetime.fromtimestamp(t0, TZ_LOCAL).strftime("%d.%m %H:%M")
    d_cur_s = datetime.fromtimestamp(ts_cur, TZ_LOCAL).strftime("%d.%m %H:%M")
    dr.text((42, 66), f"Накопительный рейтинг с {d_from_s}", fill=(148, 163, 184), font=F_SUB)
    total_top = sum(int(v) for _, v in ranked[:TOP_N])
    dr.text((W - 42, 34), d_cur_s, fill=(56, 189, 248), font=F_TIME, anchor="ra")
    dr.text((W - 42, 66), f"Сумма топ-{TOP_N}: {total_top:,}".replace(",", " "), fill=(148, 163, 184), font=F_SUB, anchor="ra")

    # Область столбиков
    x0, x1, y0, row_h, bar_h = 230, W - 105, 108, 40, 28
    # Фоновые рельсы и вертикальная сетка
    for g in range(1, 5):
        gx = int(x0 + (x1 - x0) * (g / 4.0))
        dr.line([(gx, y0 - 4), (gx, y0 + TOP_N * row_h - 6)], fill=(26, 39, 60), width=1)
    for r in range(TOP_N):
        ry = int(y0 + r * row_h)
        dr.rounded_rectangle([x0, ry, x1, ry + bar_h], radius=6, fill=(22, 33, 52))

    # Рисуем видимые бары (сначала нижние, потом лидеры)
    visible = [(smooth_rank[n], n, snap_vals.get(n, 0)) for n in target_rank if smooth_rank.get(n, 99) < TOP_N - 0.15]
    visible.sort(reverse=True)
    for r_pos, n, raw_v in visible:
        val = smooth_val.get(n, raw_v)
        ry = int(y0 + r_pos * row_h)
        bw = max(10, int((x1 - x0) * min(1.0, val / smooth_max)))
        col = colors[n]
        dr.rounded_rectangle([x0, ry, x0 + bw, ry + bar_h], radius=7, fill=col)
        rank_num = target_rank.get(n, TOP_N) + 1
        dr.text((x0 - 12, ry + bar_h // 2), f"{rank_num}. {n}", fill=(226, 232, 240), font=F_NAME, anchor="rm")
        dr.text((x0 + bw + 10, ry + bar_h // 2), str(int(round(val))), fill=(241, 245, 249), font=F_VAL, anchor="lm")
    return img

last_img = None
for bi in range(len(snaps)):
    ts_b, s_b = snaps[bi]
    ts_a, s_a = snaps[bi - 1] if bi > 0 else (t0, {})
    for sf in range(1, SUB_FRAMES + 1):
        alpha = sf / SUB_FRAMES
        ts_cur = ts_a + (ts_b - ts_a) * alpha
        interp = {n: s_a.get(n, 0) + (s_b.get(n, 0) - s_a.get(n, 0)) * alpha for n in s_b}
        last_img = draw_frame(ts_cur, interp)
        proc.stdin.write(last_img.tobytes())

# Финальная пауза 2 сек, чтобы зритель успел прочитать итог
if last_img is not None:
    raw_last = last_img.tobytes()
    for _ in range(HOLD_END):
        proc.stdin.write(raw_last)
    last_img.save("/workspace/race_preview.png")

proc.stdin.close()
rc = proc.wait()
if rc != 0:
    raise RuntimeError(f"ffmpeg exited with code {rc}")
print("MP4 race saved:", OUT_MP4, "bytes:", os.path.getsize(OUT_MP4), "msgs:", len(rows))
```
Перед отправкой проверь финальный кадр:
```python
print(inspect_image("/workspace/race_preview.png", "Проверь вёрстку, шрифты и наложения текста на графике"))
```
Если кадр чистый — отправляй ОДИН раз как нативную Telegram-гифку:
```python
send_file("/workspace/chat_race.mp4", caption=f"Гонка лидеров ({len(rows)} сообщений)", as_gif=True)
```
