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
show(img, caption="Держи мем")
```

## Рецепт: круглые аватарки в коллаж
- Создай тёмный холст `Image.new("RGB", (W, H), (18, 20, 26))`, вырезай каждую аватарку через круглую `L`-маску, подписывай имена через `FONT_BOLD`, отправляй через `show(canvas)` или `send_album([p1, p2], caption=...)`.
