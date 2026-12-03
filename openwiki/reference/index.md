# Файлы

- [Конфигурация, деплой, CLI-утилиты и тестовая база](config-deployment-and-tests.md) - Уровень 4: переменные окружения Settings (без секретов), карта директорий, слои Docker-образов песочницы, CLI-скрипты (включая Полигон Omni AI), тестовая база с жёсткими контрактами и полный словарь терминов Slavik Bot.
- [База данных SQLite, миграции и управление состоянием](database-and-state.md) - Уровень 4: полная модель данных slavik.db (50 таблиц и FTS5-индексов из db.py и memory_engine/schema.py), ER-диаграмма, механизм автомиграций MIGRATIONS, иерархия блокировок _vec_lock/_write_lock, политика очистки prune_old_records и хранение на диске.
- [Веб-панель управления и REST API](web-panel-and-api.md) - Уровень 4: архитектура Slavik Control Panel (FastAPI, безопасность, авторизация и CSRF, zero-bundler фронтенд web_ui.html + static/panel/*, дизайн-система DESIGN.md) и полный справочник эндпоинтов /api/* и /api/v2/* (включая честный Examiner-First скоринг и Полигон Omni AI).
