# Скилл: Мемы, демотиваторы, коллажи из аватарок и обработка фото (Pillow)
Используй, когда просят сделать мем, демотиватор, надпись на картинке, коллаж из аватарок участников чата, стикер или обработать фото из чата.

## Готовые константы в песочнице
- `FONT_BOLD` — путь к `DejaVuSans-Bold.ttf` (100% поддержка русского и кириллицы!)
- `FONT_REGULAR` — путь к `DejaVuSans.ttf`

## Как получить исходники и все прошлые аватарки (`v40.0`)
- Галерея всех аватарок участника (с пагинацией и стабильными `A-N`/`photo_id`): `chat_info(action="avatars", query="@nick", limit=12, cursor="")`, а в `python_repl` — `list_avatars("@nick")` / `download_avatars("@nick", indices=[0, 1, 2])` / `download_avatar("@nick", index=2)` (статический кадр даже у видео-аватарок!).
- Единые адреса аватаров работают везде (`generate_art`, `generate_art_to_file`, `chat_inspect_image`, `send_dm`): `avatar:@nick` (текущая), `avatar:@nick/2` (конкретная по индексу), `avatar:@nick/all` (контакт-лист всех), `avatar:bot` (своя ава Славика), `A-N` (закреплённая из `avatars`).
- Медиа из сообщения в чате: `p = download_chat_media(msg_id)`
- Несколько участников чата: `members = chat_members(limit=30)` → `download_avatar(m["user_id"])` (ловить `Exception`, если у кого-то скрыта аватарка!).
- **Большие групповые арты на 12–24+ участников (например, «все Сюси»):**
  - GPT Image (`gpt-image-2.6*`) принимает **до 16 физических входов**: `ReferencePlan` (`pack="auto"|"pairs"|"triples"|"exact"`) автоматически собирает чёткие подписанные доски 1×2 (`896×896` = `1840 px`) и 1×3 (`640×640` = `1984 px`) под потолок `2048 px` без даунскейла лиц; вручную доску можно собрать через `api.make_ref_board(paths, labels, ids=...)`.
  - Для больших сцен используй `generate_art_to_file(..., participant_names=[...], pack="auto", size=..., observe=True)`, осмотри лица глазами (`api.look(path, crop=...)`), при смазывании одного персонажа поправь область через `edit_box=[x1,y1,x2,y2]` или `mask_path` (на `gpt-image-2.6` маска мягкая — обязательно явно опиши в промпте именно целевого персонажа и его позицию, а не только «внутри маски»), и отправь проверенный финал через `send_photo(...)`!
- Готовая картинка по описанию: `p = generate_image("описание фона без текста")`

## Рецепт: читаемый русский текст с обводкой (Pillow)
```python
from PIL import Image, ImageDraw, ImageFont, ImageOps
import textwrap

img = Image.open(path).convert("RGB")
img = ImageOps.contain(img, (1024, 1024))
draw = ImageDraw.Draw(img)
font = ImageFont.truetype(FONT_BOLD, max(28, img.width // 16))

def draw_meme_text(text, y_pos):
    lines = textwrap.wrap(text.upper(), width=24)
    y = y_pos
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        x = (img.width - tw) // 2
        draw.text((x, y), line, font=font, fill="white", stroke_width=max(3, font.size // 10), stroke_fill="black")
        y += th + 8

draw_meme_text("ВЕРХНИЙ ТЕКСТ", 20)
draw_meme_text("НИЖНИЙ ТЕКСТ", img.height - 110)
p = save_image(img, "meme.png")
send_photo(p, caption="Держи мем")
```

## Рецепт: круглые аватарки в коллаж
- Создай тёмный холст `Image.new("RGB", (W, H), (18, 20, 26))`, вырезай каждую аватарку через круглую `L`-маску, подписывай имена через `FONT_BOLD`, сохраняй через `p = save_image(canvas, "collage.png")` и отправляй через `send_photo(p, caption=...)` (или `send_album([p1, p2], caption=...)`). `show()` только сохраняет в `/workspace` и ничего не шлёт в чат.

## Несколько картинок одним сообщением (альбом) и коллажи из любых источников
Полная свобода: смешивай свои генерации, отрендеренное кодом и найденное в сети, с файлами или без.
- **Альбом (как у Нявки — 2–10 фото/видео одним сообщением):** внутри `python_repl` собери файлы в `/workspace` (веб-картинки через `fetch_file(url)`) и отправь `send_album([p1, p2, p3], caption="...")`. Для веб-картинок без обработки вне песочницы есть прямой инструмент `send_web_image(urls=[...])`.
- **Источники:**
  - одиночная генерация: `p = generate_image("...")` / `generate_art_to_file(...)` (не шлёт сама);
  - **серия из 2–6 картинок / страниц комикса / грамот за 1 вызов (параллельно на хосте!):** `batch = generate_arts_to_files([{"prompt": "...", "filename": "p1.png", "aspect_ratio": "2:3"}, ...], concurrency=3)` — экономит время в 3 раза и автоматически возвращает квоту за упавший элемент;
  - из сети: `web_image_search("...")` → проверь `web_inspect_image(url)` → `p = fetch_file(url)` (или прямо `send_web_image(url=direct_url)`);
  - из чата: `download_chat_media(msg_id)`, аватарки `download_avatar(...)`;
  - кодом: график matplotlib/seaborn → `save_image(fig)`; HTML/CSS/JS или SVG → `render_preview(path, viewport=(1080, 1080), full_page=False)` (изолированный headless-браузер с реальным JS, фолбэк WeasyPrint/CairoSVG → PNG в `/workspace`);
  - клипы со стримов: `media_clip(...)` (скилл stream_moments).
- **Коллаж в одну картинку:** приведи всё к одной высоте `ImageOps.contain`, склей на холсте `Image.new`, подпиши через `FONT_BOLD`; для «было/стало», «рейтинг», «кто есть кто», серии грамот или страниц — сетка с номерами (`make_contact_sheet(paths, cols=3)`), и при нужде исходники альбомом `send_album(...)` или архивом `package_files(...)`.
- Перед отправкой посмотри результат `inspect_image(path, "Всё читается? нет обрезанных лиц и текста?")`.

