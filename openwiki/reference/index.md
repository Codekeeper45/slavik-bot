# Файлы

- [Конфигурация, деплой, CLI-утилиты и тестовая база](config-deployment-and-tests.md) - Уровень 4: переменные окружения Settings (без секретов), карта директорий v10.3 (52 тула, 229 кейсов Shadow Bench, 51 тестовый файл), Конституция 10 статей в AGENTS.md, Docker-слои, CLI-скрипты и словарь терминов.
- [База данных SQLite, миграции, бэкапы и синхронизация истории](database-and-state.md) - Уровень 4: модель данных slavik.db v10.3 (db.py, memory_engine/schema.py и таблицы StreamMoments), 70 миграций MIGRATIONS, иерархия _vec_lock/_write_lock, атомарные бэкапы export_chat_context (0600, to_thread) и history_sync.py.
- [Веб-панель управления и REST API](web-panel-and-api.md) - Уровень 4: архитектура Slavik Control Panel v10.3 (FastAPI, авторизация и CSRF, zero-bundler фронтенд web_ui.html + static/panel/*, DESIGN.md) и справочник эндпоинтов /api/* (вкл. автобэкап reset и /sync_history) и /api/v2/* (Shadow Bench 229 кейсов).
