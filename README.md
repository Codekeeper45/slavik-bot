# Славик

Славик — живой участник групповых чатов Telegram. Это юзербот на Telethon с характером, многослойной памятью, автономными инструментами и веб-панелью управления, а не бот с командами. Он отвечает на обращения и при желании сам вступает в разговор, помнит людей и обсуждения, рисует арты с референсами и Visual QA, ищет в сети без платных ключей, работает с JS-сайтами через изолированный браузер и DeepSeek-субагент, считает и монтирует видео в песочнице Python.

Решения в разговоре принимает модель. Код отвечает за права, лимиты, протокол Telegram, безопасность и целостность данных. Правила разработки описаны в `AGENTS.md`, а живая архитектурная карта — в `openwiki/quickstart.md`.

## Что внутри

- `slavik_bot/tg_client.py`: цикл хода. Сообщение → System 1 Recall + контекст → пре-режиссура GLM → оркестрация тулов GPT → пост-туловая режиссура GLM → доставка, реплай, стикер, реакция или молчание (`[SILENT]`).
- `slavik_bot/persona.py`, `style_coach.py`: характер, речевая ДНК `@HuntYourMind+` и дуэт `GPT ↔ GLM` (`glm-5.3-flash` на входе и после тулов + советник догадок `style_consult` на `glm-5.4`).
- `slavik_bot/memory_engine/`, `vector_memory.py`: Memory 3.0 (факты, граф, профили, ночной «сон», фоновое осмысление), гибридный поиск FTS5 + `gemini-embedding-2` с микро-батчингом и гейтом короткого шума + reranking `gemini-decision-1` / `scaledown/classify-1`.
- `slavik_bot/art_pipeline.py`, `image_utils.py`, `art_evidence.py`, `art_lessons.py`: генерация и правка артов (`gpt-image-2.6`), Prompt Master с сохранением стиля/плана референса и точной геометрией рук, Visual QA с проверкой хиральности кистей и авто-ремонтом.
- `slavik_bot/free_web_search.py`, `tool_domains/browser.py`, `tool_domains/browser_agent.py`, `deploy/browser/`: бесплатный веб-поиск без ключей (Exa / Parallel / Keenable / DDGS), изолированный Camofox-браузер (`slavik-browser`) и автономный многошаговый браузер-субагент на `deepseek-v4.1-flash` (синхронный и фоновый режимы с возвратом в голосе Славика).
- `slavik_bot/tools.py`, `tool_domains/`: ~54 базовых инструмента + динамические `browser` и `browser_agent` (поиск по чату и в сети, арт, видео-режиссёр, песочница Python, опросы, игры, напоминания и др.).
- `slavik_bot/web_panel.py`, `panel/routers/`, `web_ui.html`, `static/panel/`: админ-панель на FastAPI без сборки фронтенда (все 32 глобальные настройки, по-чатовые квоты/тарифы/режимы, телеметрия, память, здоровье провайдеров и браузера).
- `slavik_bot/shadow_bench/`, `scripts/`: теневые прогоны и экзамены на копии базы. В Telegram они ничего не отправляют.
- `tests/`: pytest, 700+ тестов на настоящей SQLite.

## Запуск

Нужны Python 3.12+ (проверено на 3.14) и Linux. Для песочницы, изолированного браузера Camofox (`deploy/browser/`) и монтажа также нужны Docker и ffmpeg.

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # заполни ключи; файл не коммитится
.venv/bin/python -m slavik_bot.main
```

При первом запуске Telethon попросит код входа для аккаунта из `TELEGRAM_PHONE`. Сессия, база и кэш лежат в `data/`, эта папка тоже не коммитится. После запуска панель открывается на `WEB_HOST:WEB_PORT`, вход по токену `WEB_PANEL_TOKEN`.

## Модели

Провайдеры подключаются через `.env` или в панели («Глобальные модели»):

- **любой OpenAI-совместимый провайдер**: URL, ключ и при необходимости список моделей. Его модели появятся в списках как `custom/<имя>`. Подойдут vLLM, Ollama, LM Studio, OpenRouter, DeepSeek и другие;
- OpenCode Go (`opencode-go/...`: `glm-5.3-flash`, `glm-5.4`, `deepseek-v4.1-flash`, `gemini-embedding-2`, `gemini-decision-1`), OpenRouter (`openrouter/...`: `meta/muse-ember-1.1:free`, `scaledown/classify-1`), локальный CLI-прокси (`CLIPROXY_BASE_URL`: `gpt-6.1-terra`, `gpt-6.2-sol`, `gpt-image-2.6`);
- Google Gemini и Fish Audio: решения «вмешаться ли», распознавание речи, озвучка.
- Веб-поиск (`free_web_search.py`) работает без API-ключей через ротацию бесплатных бэкендов (Exa / Parallel / Keenable / DDGS).

Ключ, введённый в панели, хранится в SQLite. Обратно панель его не отдаёт.

## Тесты

```bash
.venv/bin/python -m pytest -q
```

Несколько тестов зависят от внешних ключей, локального Camofox или приватных наборов `benchmarks/cases/` и без них автоматически пропускаются.

## Данные

В публичном репозитории нет ни базы, ни памяти, ни сессий, ни ключей. История коммитов очищена: ID, ники и имена участников чатов заменены вымышленными, а выгрузки реальных переписок удалены.
