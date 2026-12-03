<!-- OPENWIKI:START -->

## OpenWiki

This repository has a generated `openwiki/` evidence index. It is optional just-in-time context, not required startup reading.

- Do not enumerate, preload, or search wikis at task start. Use retrieval when the user asks for it, when unfamiliar architecture or dependency behavior materially affects the task, or when source inspection leaves an important uncertainty. Stop once the question is grounded.
- When those conditions apply and OpenWiki retrieval tools are available, use `openwiki_search` for just-in-time context and `openwiki_read` for the relevant complete sections. If search returns `workspace_required`, ask which listed workspace to use and retry with its ID.
- Use `openwiki_list_workspaces` or `openwiki_list_wikis` when workspace membership itself needs to be discovered.
- If the retrieval tools are unavailable, read `openwiki/quickstart.md` and follow its links to the relevant pages.
- Treat source code and tests as authoritative. A brief's unknowns and review items are verification gaps, not automatic requirements.
- Prefer the narrowest quiet validation that proves the changed behavior. Preserve complete failure output.

Use the repository's documented maintenance process to refresh generated pages after source changes. Check its configuration and completed runs before relying on automatic updates. Do not hand-edit generated OpenWiki pages unless explicitly asked; prefer updating source code/docs and letting OpenWiki regenerate.

<!-- OPENWIKI:END -->

## Конституция разработки Slavik Bot (обязательна для всех ИИ-агентов)

Владелец проекта — **Owner** (всегда обращаться к владельцу именно как **Owner**).

1. **Запрет туннельных костылей (Anti-Band-Aid Law).** Запрещено лечить симптомы точечными `regex`-заглушками под отдельную фразу из логов, хардкод-чёрными списками слов или искусственными запретами на действия агента. Если Славик ошибся в конкретном диалоге — ищи и исправляй корневую причину в данных, инструментах, среде, памяти или промпт-контракте.
2. **Расширение возможностей вместо урезания (Capability-First Resolution).** Если агент делает слишком много шагов, ошибается на фактах или упирается в лимиты — усиливай его архитектуру: давай более точный и быстрый инструмент, локальный SQL/векторный индекс, доступ к первоисточнику, навык в `skills/` или расширение Docker-песочницы, а не отбирай функциональность и агентность.
3. **Неприкосновенность характера и настроек владельца.** Живой характер Славика и явно заданные **Owner** режимы автономности (включая вероятностный `spontaneous` и `context_ai`) — это осознанная часть продукта, а не баг. Телеметрия оценивает отклик чата честно, но никогда не накладывает самовольные ограничения на право Славика ответить.
4. **Закон не-регрессии и непрерывной прогрессии.** Ни одно изменение не должно ухудшать уже освоенные навыки Славика (код, аналитика, арт с канон-рефами, голос, память, игры, веб-рисёрч). Каждая заметная правка проверяется статическим AST-стражем (`tests/test_audit_fixes.py::test_h1_static_ast_signatures`), профильными автотестами и «Экзаменом Славика» (`slavik_bot/benchmark_suite.py`), пополняя регрессионную базу.
5. **Субъектность и саморегуляция агента.** Славик — активный агент, а не пассивный чат-бот: он сам управляет своей памятью (`recall`, `memory_open`, `remember`, `memory_change`), закрывает выполненные обещания, исправляет опровергнутые факты, опирается на журнал своих шагов (`TurnLedger`) и сохраняет удачные инженерные решения в `SkillsForge`.
6. **Честная наблюдаемость без самообмана.** Телеметрия, биллинг, тренды и детекторы аномалий обязаны отражать реальность в чатах, а не рисовать завышенные индексы при реальных сбоях и не зашумлять дашборд ложными срабатываниями.

## Правила поддержки живой документации OpenWiki (slavik_bot)

Живая документация в `openwiki/` ведётся на русском языке (с сохранением оригинальных имён файлов, классов, функций и технологий) и является единой архитектурной картой проекта.

1. **Изучение контекста перед значимыми изменениями.** Перед изменением архитектуры, логики подсистем, API, схемы БД, промптов или инструментов изучи релевантные разделы Wiki через `openwiki_search` и `openwiki_read` (или начни с `openwiki/quickstart.md` и `openwiki/index.md`, если MCP-инструменты недоступны).
2. **Объяснение архитектурных последствий до начала кода.** Перед реализацией значимых правок кратко и понятно объясни **Owner**, какие подсистемы, контракты (включая статические AST- и source-тесты), таблицы БД/миграции и потоки данных будут затронуты, а также какие есть риски.
3. **Обновление документации только штатным циклом OpenWiki.** После реализации и проверки изменений обнови затронутые страницы Wiki через штатный workflow OpenWiki (`openwiki_begin(mode="update", language="ru")` → `openwiki_submit_plan` → `openwiki_next_page` → `openwiki_submit_page` с актуальными `repo://` Claims → `openwiki_finish`). Запрещено вручную редактировать `openwiki/.claims/`, `openwiki/index.md`, `openwiki/.last-update.json`, `openwiki/.run.json` и управляемый блок OpenWiki в начале этого файла.
4. **Синхронизация связей и диаграмм.** При изменении архитектуры, API, схемы БД или потоков данных обязательно проверяй и обновляй связанные страницы, перекрёстные ссылки и Mermaid-диаграммы. Внутри подписей Mermaid-диаграмм не используй неэкранированные `<` и `>` (заменяй `->`, `<=`, `>=` на `→`, `≤`, `≥` или слова), чтобы валидатор OpenWiki не деградировал диаграммы в `text`.
5. **Точность, честность и безопасность.** Документация не должна расходиться с реальным кодом: чётко разделяй подтверждённые факты, гипотезы и рекомендации, не описывай планируемую функциональность как уже реализованную и никогда не включай в Wiki секреты, API-ключи, токены, пароли или личные данные.

