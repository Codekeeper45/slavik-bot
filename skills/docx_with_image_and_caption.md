# Скилл: Word-документ с изображением, подписью и текстом
Создаёт .docx через python-docx: заголовок, центрированное изображение с заданной шириной, курсивная подпись под ним и маркированный список тезисов. Готовый файл отправляется в чат через send_file.

## Когда использовать
- Нужно оформить картинку/арт в Word-документ с подписью и текстом
- Запрос «сделай ворд файл с этим изображением»
- Нужно собрать отчёт/заметку с изображением и списком пунктов в .docx

## Рецепт
```python
import os
from docx import Document
from docx.shared import Cm, Pt
from docx.enum.text import WD_ALIGN_PARAGRAPH
from PIL import Image

# --- параметры (замени на свои) ---
IMAGE_PATH = 'input.jpg'          # путь к изображению в /workspace
OUT_PATH = '/workspace/output.docx'
TITLE = 'Заголовок документа'
CAPTION = 'Подпись под изображением'
BULLETS = ['Первый тезис', 'Второй тезис', 'Третий тезис']
IMAGE_WIDTH_CM = 16

with Image.open(IMAGE_PATH) as im:
    print('image size:', im.size)

doc = Document()

h = doc.add_heading(TITLE, level=1)
h.alignment = WD_ALIGN_PARAGRAPH.CENTER

p = doc.add_paragraph()
p.alignment = WD_ALIGN_PARAGRAPH.CENTER
p.add_run().add_picture(IMAGE_PATH, width=Cm(IMAGE_WIDTH_CM))

cap = doc.add_paragraph(CAPTION)
cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
for r in cap.runs:
    r.italic = True
    r.font.size = Pt(10)

doc.add_paragraph()
doc.add_heading('Суть', level=2)
for line in BULLETS:
    doc.add_paragraph(line, style='List Bullet')

doc.save(OUT_PATH)
print('saved:', OUT_PATH, os.path.getsize(OUT_PATH))

res = send_file(OUT_PATH, caption='Готовый Word-документ с изображением и подписью')
print(res)
```
