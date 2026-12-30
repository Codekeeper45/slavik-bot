# Скилл: Упаковка и выдача готовых проектов, сайтов, серий и файлов
Используй, когда нужно отдать человеку результат так, чтобы он сразу мог им пользоваться: проект из нескольких файлов (Rust/Python/JS/HTML), архив с кодом, документ, статичную верстку или серию картинок.

## 1. Выбор формы выдачи (намерение важнее шаблона)
- **Многофайловый проект / утилита / мини-приложение:** собери дерево в `/workspace/<project_dir>`, добавь короткий `README.md` (что внутри + точная команда запуска/сборки), проверь через `inspect_artifact` / `check_project`, упакуй в корень через `package_files`, отправь архив через `send_file(res["path"], caption="...")`. В чат — 1 короткое пояснение (или `[SILENT]`, если всё сказано в подписи).
- **Короткий фрагмент кода, правка одной функции или явная просьба «скинь текстом в чат»:** отправляй кодом в чат (длинный фрагмент в `[expand]`), не заставляй качать архив без надобности.
- **Один самодостаточный HTML (мини-игра / интерактивная страница):** проверь `inspect_artifact` (нет ли битых внешних URL) и отправь файлом `send_file("/workspace/app.html")`. Для статичной HTML/SVG-карточки дополнительно отрендери PNG через `render_preview` и отправь как картинку (`send_photo`).
- **Серия из нескольких картинок / комикс / грамоты:** генерируй локально параллельно через `generate_arts_to_files(items=[...], concurrency=3)`, осмотри на одном обзорном листе (`make_contact_sheet` → `inspect_image`), отправь либо альбомом (`send_album`), либо обзорным листом + при необходимости исходники (`send_album` / ZIP).
- **Явная просьба пользователя о формате всегда главнее** (просил поштучно — шли поштучно; просил голый код — шли текстом). Если удалось сделать только часть заказа — честно укажи, что готово, а что нет.

## 2. Примитивы Sandbox SDK (`python_repl`)
```python
# 1) Проверка структуры, синтаксиса, ZIP, HTML, SVG, PDF, картинок и видео:
info = inspect_artifact("/workspace/my_app")
# Для Python-проекта можно прогнать тесты явно:
chk = check_project("my_app", commands=[["python3", "-m", "pytest", "-q"]])

# 2) Упаковка в проверенный ZIP в корне /workspace (CRC testzip + sha256):
pkg = package_files(["my_app"], output="my_app.zip")
# -> {"ok": True, "path": "/workspace/my_app.zip", "files": [...], "bytes": ..., "sha256": "...", "archive_verified": True}
send_file(pkg["path"], caption="Готовый проект с README и командой запуска")

# 3) Визуальное превью в PNG (SVG, PDF, видео-листы, GIF, HTML — в изолированном браузере без сети с живым JS):
prev = render_preview("/workspace/app.html", viewport=(1280, 800), full_page=True)
if prev.get("ok"):
    # Вернёт js_executed, console_errors, page_errors, overflow_x, dom_text_chars, interactive_elements, missing_local_assets
    print(inspect_image(prev["path"], "Нет ли наезжающего текста, обрезок, 404 или пустых блоков?"))
```
- `render_preview` для HTML запускает изолированный безсетевой браузер (`js_executed: True`) и возвращает факты DOM (`console_errors`, `page_errors`, `overflow_x`, `scroll_width`, `scroll_height`, `interactive_elements`, `missing_local_assets`), а если браузерный образ/слот недоступен — честно откатывается на WeasyPrint (`js_executed: False`, `browser_fallback_reason`).
- Если уже отправил файл в чат и нужно молча заменить его на исправленную версию в том же сообщении — передай `send_file(path, replace_msg_id=prev_sent_msg_id)` (или `send_photo(..., replace_msg_id=...)`).
