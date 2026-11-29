# Скилл: Кружки/видео с субтитрами, GIF-мемы и Telegram-стикеры (ffmpeg + Pillow)
Используй, когда просят:
- сделать из Telegram-кружка (`video_note`) или видео **гифку или видео-стикер с субтитрами** («сделай из этого кружка гифку с тем, что он сказал», «нарежь кружок в видео-стикер и залей в пак»);
- сделать статичный Telegram-стикер (512×512 WebP, с белой обводкой или вырезанным фоном) из фотки, мема или аватарки участника;
- собрать нестандартную покадровую GIF-анимацию через `imageio`.

## 1. Кружок / видео → GIF или видео-стикер с авто-субтитрами (1 шаг!)
**ВСЕГДА сначала используй прямой инструмент `video_to_meme`** — он САМ берёт расшифровку кружка/видео, рендерит жирные читаемые кириллические субтитры с подложкой и обводкой, для кружков делает круглую маску в видео-стикере (`.webm` VP9 ≤512px ≤2.95с ≤256КБ) и заливает в официальный видео-стикерпак Славика!
- Гифка из кружка с тем, что там сказали:
  `video_to_meme(output_format="gif", subtitle_text="auto")`
- Круглый видео-стикер из кружка #412 с 2-й секунды в официальный пак:
  `video_to_meme(message_id=412, output_format="video_sticker", start_sec=2.0, subtitle_text="auto", add_to_pack=True, emoji="😂")`
- Видео в GIF со своей подписью:
  `video_to_meme(output_format="gif", top_text="КОГДА ЗАДЕПЛОИЛ", subtitle_text="В ПЯТНИЦУ ВЕЧЕРОМ")`

## 2. Сделать статичный Telegram-стикер (512×512 WebP) в python_repl
- Из аватарки/фото (круглый):
```python
av = download_avatar("Ареле")  # или download_chat_media(msg_id)
st_path = make_sticker_webp(av, "/workspace/sticker.webp", caption="ПОДОЗРИТЕЛЬНЫЙ", circle=True, outline=True)
send_sticker_file(st_path)
```
- Вырезать фигурный стикер на прозрачном фоне (`remove_bg=True`):
```python
raw = generate_image("die-cut Telegram sticker of a cute round kolobok character in mafia hat, solid pure #FFFFFF white background, clean outline")
st_path = make_sticker_webp(raw, "/workspace/sticker.webp", circle=False, outline=True, remove_bg=True)
send_sticker_file(st_path)
```
*(Для стикеров по текстовому запросу с аватарками и референсами ещё быстрее вызвать напрямую `generate_art(..., as_sticker=true)` или `generate_sticker_set(...)`!)*

## 3. Ручная нарезка видео в GIF / WEBM или покадровый GIF в python_repl
```python
vid = download_chat_media(msg_id)
gif_path = video_to_gif(vid, "/workspace/meme.gif", start_sec=0, duration_sec=4.0, fps=12, width=420, top_text="ВЕРХ", bottom_text="НИЗ")
send_file(gif_path, caption="Лови гифку")
# Или WEBM видео-стикер (<=512px, <=2.95s, <=256KB):
webm_path = video_to_webm_sticker(vid, "/workspace/sticker.webm", start_sec=0, duration_sec=2.9)
send_file(webm_path)
```
