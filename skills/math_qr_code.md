# Скилл: Точная математика, QR-коды и расчёты (sympy + numpy + qrcode)
Используй, когда нужно точно решить уравнение/систему/интеграл, просчитать финансы/вероятности/симуляцию или сгенерировать красивый QR-код.

## SymPy (точные символьные вычисления)
```python
import sympy as sp
x, y = sp.symbols("x y")
sol = sp.solve([3*x + 2*y - 19, 5*x - y - 14], (x, y))
print(sol)
```

## Красивый QR-код с подписью
```python
import qrcode
from PIL import Image, ImageDraw, ImageFont

qr = qrcode.QRCode(box_size=12, border=3, error_correction=qrcode.constants.ERROR_CORRECT_H)
qr.add_data("https://example.com")
qr.make(fit=True)
img = qr.make_image(fill_color="#111318", back_color="#ffffff").convert("RGB")
p = save_image(img, "qr.png")
send_photo(p, caption="Готово, сканируй")
```
