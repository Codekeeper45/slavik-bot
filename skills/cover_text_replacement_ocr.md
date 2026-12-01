# Скилл: Замена слова на обложке/изображении кодом (OCR + Pillow)
Находит слово на изображении через ocr_boxes, закрашивает его цветом фона/плашки и вписывает новое слово тем же шрифтом с подгонкой ширины под оригинал, затем проверяет результат через inspect_image.

## Когда использовать
- Нужно заменить надпись на обложке, постере или баннере без AI-генерации
- Точечная правка текста на изображении с сохранением шрифта, цвета и фона
- Редактирование мема/коллажа с заменой одного слова

## Рецепт
```python
from PIL import Image, ImageDraw, ImageFont
import os

# --- Параметры (замени под свою задачу) ---
src = '/workspace/input.jpg'          # исходное изображение
dst = '/workspace/output.png'         # результат
old_word = 'СТАРОЕ'                   # что заменить
new_word = 'НОВОЕ'                    # на что заменить
font_path = '/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf'
font_size = 62
fill_color = (255, 255, 255)          # цвет текста
bg_color = None                       # None = взять цвет пикселя рядом со словом
pad = 4                               # отступ закрашивания

with Image.open(src) as _im:
    img = _im.convert('RGB')

# 1) Найти координаты слова через OCR
res = ocr_boxes(src, lang='rus+eng', min_conf=20)
words = res.get('words', []) if isinstance(res, dict) else []
target = None
for w in words:
    if w['text'].strip().upper() == old_word.upper():
        target = w
        break
if target is None:
    for w in words:
        if old_word.upper() in w['text'].upper():
            target = w
            break
assert target, f'Слово {old_word} не найдено через OCR'

x, y, w, h = target['x'], target['y'], target['w'], target['h']

# 2) Определить цвет фона (если не задан) — берём пиксель чуть выше слова
if bg_color is None:
    bg_color = img.getpixel((max(0, x - 2), max(0, y - 2)))

# 3) Закрасить старое слово
draw = ImageDraw.Draw(img)
draw.rectangle([x - pad, y - pad, x + w + pad, y + h + pad], fill=bg_color)

# 4) Подобрать размер шрифта так, чтобы ширина нового слова совпала со старой
def text_width(f, s):
    bbox = f.getbbox(s)
    return bbox[2] - bbox[0]

lo, hi = 8, 200
best = ImageFont.truetype(font_path, font_size)
for _ in range(20):
    mid = (lo + hi) // 2
    f = ImageFont.truetype(font_path, mid)
    if text_width(f, new_word) < w:
        lo = mid
    else:
        hi = mid
    best = f
font = best

# 5) Отрисовать новое слово по центру старой области
bbox = font.getbbox(new_word)
tw = bbox[2] - bbox[0]
th = bbox[3] - bbox[1]
tx = x + (w - tw) // 2 - bbox[0]
ty = y + (h - th) // 2 - bbox[1]
draw.text((tx, ty), new_word, font=font, fill=fill_color)

img.save(dst)
print('saved', dst)

# 6) Проверка результата
check = inspect_image(dst, question='Что написано на месте замены? Видны ли артефакты, обрезки букв, следы старого слова?')
print(check.get('text') if isinstance(check, dict) else check)

# 7) Отправка
send_photo(dst, caption=f'{old_word} → {new_word}')
```
