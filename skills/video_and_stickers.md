# Скилл: Видео-мемы, GIF-конструктор и Telegram-стикеры (ffmpeg + Pillow + imageio)
Используй, когда просят:
- сделать Telegram-стикер (512×512 WebP, с белой обводкой или вырезанным кругом/фоном) из фотки, мема или аватарки участника;
- нарезать кусок видео/гифки из чата, ускорить/замедлить или наложить сверху/снизу мем-подпись;
- собрать анимированный GIF-мем из кадров.

## 1. Сделать Telegram-стикер (512×512 WebP с белой обводкой и подписью) и отправить стикером
```python
av = download_avatar("Ареле")  # или download_chat_media(msg_id)
st_path = make_sticker_webp(av, "/workspace/sticker.webp", caption="ПОДОЗРИТЕЛЬНЫЙ", circle=True, outline=True)
send_sticker_file(st_path)
```

## 2. Нарезать видео из чата в GIF-мем с подписью через ffmpeg
```python
vid = download_chat_media(msg_id)
gif_path = video_to_gif(vid, "/workspace/meme.gif", start_sec=0, duration_sec=4.0, fps=12, width=420, top_text="КОГДА ЗАДЕПЛОИЛ В ПЯТНИЦУ")
send_file(gif_path, caption="Лови гифку")
```

## 3. Собрать анимированный GIF из нескольких кадров Pillow (imageio)
```python
import imageio.v2 as imageio
from PIL import Image, ImageDraw, ImageFont

frames = []
font = ImageFont.truetype(FONT_BOLD, 36)
for i in range(8):
    im = Image.new("RGB", (480, 220), (18, 22, 34))
    dr = ImageDraw.Draw(im)
    dr.text((30, 80), f"Думаю{'.' * ((i % 3) + 1)}", font=font, fill=(130, 190, 255))
    frames.append(im)
imageio.mimsave("/workspace/anim.gif", frames, duration=0.25, loop=0)
send_file("/workspace/anim.gif", caption="Анимация готова")
```
