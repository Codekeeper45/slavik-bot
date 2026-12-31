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

# 3) Интерактивное визуальное превью в PNG + нативный осмотр глазами (`observe=True` -> `img#N`):
prev = render_preview(
    "/workspace/app.html",
    viewport=(1280, 800),
    full_page=True,
    actions=[{"type": "click", "selector": "#start-btn"}, {"type": "wait_ms", "ms": 400}],
    observe=True,
)
# Вернёт js_executed, action_results, console_errors, page_errors, overflow_x, interactive_elements, observation (img#N)

# 4) Локальный черновик арта с полным кастом и хирургической правкой области ДО отправки в чат:
draft = generate_art_to_file(
    prompt="...", participant_names=["@user1", "@user2"], pack="auto", size="auto", observe=True
)
# Если на готовом черновике смазалось одно лицо/деталь — точечная правка по edit_box=[x1,y1,x2,y2] (0..1 или px) или mask_path:
fixed = generate_art_to_file(
    prompt="...", refs=[draft["path"], "avatar:@user1"], edit_mode=True, edit_box=[0.1, 0.1, 0.4, 0.5], observe=True
)
```
- `render_preview` для HTML запускает изолированный безсетевой браузер (`js_executed: True`), умеет выполнять структурированные действия `actions` (`click`, `fill`, `press`, `hover`, `select`, `scroll`, `wait_ms`), возвращает `action_results` и факты DOM, а при `observe=True` сразу прикладывает скриншот кадром `img#N`.
- `api.look(path, crop=None, label="", pin=False)` открывает любую картинку или кроп из `/workspace` напрямую в текущий ход.
- Если уже отправил файл в чат и нужно молча заменить его на исправленную версию в том же сообщении — передай `send_file(path, replace_msg_id=prev_sent_msg_id)` (или `send_photo(..., replace_msg_id=...)`).
- Для отправки готового результата/пересылки в ЛС участнику группы доступен `send_dm(user=..., reason=..., text=..., forward_msg_ids=[...], attachments=[{"src": "ws:...|msg:#id|vault:id|img#N|avatar:@nick/N", "kind": "auto", "caption": "..."}])` — весь пакет считается 1 логическим ходом.
