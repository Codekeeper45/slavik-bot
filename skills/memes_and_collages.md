# Скилл: Мемы, демотиваторы, коллажи из аватарок и обработка фото (Pillow)
Используй, когда просят сделать мем, демотиватор, надпись на картинке, коллаж из аватарок участников чата, стикер или обработать фото из чата.

## Готовые константы в песочнице
- `FONT_BOLD` — путь к `DejaVuSans-Bold.ttf` (100% поддержка русского и кириллицы!)
- `FONT_REGULAR` — путь к `DejaVuSans.ttf`

## Как получить исходники
- Аватарка автора / реплая / участника: `p = download_avatar("sender")` / `download_avatar("replied")` / `download_avatar("@username")`
- Медиа из сообщения в чате: `p = download_chat_media(msg_id)`
- Несколько участников чата: `members = chat_members(limit=20)` → цикл `download_avatar(m["user_id"])` (ловить `Exception`, если у кого-то скрыта аватарка!)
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
- **Альбом (как у Мурки — 2–10 фото/видео одним сообщением):** внутри `python_repl` собери файлы в `/workspace` (веб-картинки через `fetch_file(url)`) и отправь `send_album([p1, p2, p3], caption="...")`. Для веб-картинок без обработки вне песочницы есть прямой инструмент `send_web_image(urls=[...])`.
- **Источники:**
  - генерация: `p = generate_image("...")` (не шлёт сама);
  - из сети: `web_image_search("...")` → проверь `web_inspect_image(url)` → `p = fetch_file(url)`;
  - из чата: `download_chat_media(msg_id)`, аватарки `download_avatar(...)`;
  - кодом: график matplotlib/seaborn → `save_image(fig)`; HTML/CSS-карточка → `weasyprint.HTML(string=html).write_pdf("/workspace/c.pdf")`, затем `fitz` (PyMuPDF) рендерит страницу в PNG (`page.get_pixmap(dpi=144).save(...)`); SVG → `cairosvg.svg2png`;
  - клипы со стримов: `media_clip(...)` (скилл stream_moments).
- **Коллаж в одну картинку:** приведи всё к одной высоте `ImageOps.contain`, склей на холсте `Image.new`, подпиши через `FONT_BOLD`; для «было/стало», «рейтинг», «кто есть кто» — сетка с номерами (`make_contact_sheet(paths, cols=3)`).
- Перед отправкой посмотри результат `inspect_image(path, "Всё читается? нет обрезанных лиц и текста?")`.

