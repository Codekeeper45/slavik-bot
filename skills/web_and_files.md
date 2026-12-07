# Скилл: Глубокий веб-поиск (Tavily API), чтение сайтов, PDF, CSV и таблиц
Используй, когда нужно проверить свежие факты/новости/цены/релизы/бенчмарки, сравнить несколько альтернатив, прочитать документацию целиком, разобрать ссылку, PDF-статью, CSV или JSON и сделать выжимку/таблицу/график.

## 1. Полный доступ к Tavily Web Search API внутри `python_repl`
В песочнице доступны как удобные функции, так и **прямой клиент `tavily` / `tavily_api`** (ключ хранится безопасно на хосте, возвращает полный JSON Tavily):
- **Поиск:** `res = tavily.search("запрос", topic="general"|"news"|"finance", time_range="day"|"week"|"month"|"year", max_results=8, search_depth="advanced", include_domains=["github.com", "reddit.com"])`
  *(или упрощённо `web_search(...)`, или сырой вызов `tavily_api("search", {...})`)*
- **Глубокое чтение 1–5 страниц целиком в markdown (обходит JS/Cloudflare):**
  `pages = tavily.extract(["https://..."], extract_depth="advanced", format="markdown")` *(или `web_extract(...)`)*
- **Карта ссылок сайта (до 40 URL — быстро и дёшево перед точечным extract):**
  `urls = tavily.map("https://docs.example.com", instructions="pricing and api limits", max_depth=2)` *(или `web_map(...)`)*
- **Обход раздела сайта целиком (до 8 страниц с текстом):**
  `docs = tavily.crawl("https://docs.example.com/guide", instructions="auth and rate limits", max_depth=2, limit=6)` *(или `web_crawl(...)`)*
- **Скачать файл (PDF/CSV/JSON/картинку до 15 МБ) прямо в `/workspace`:**
  `path = fetch_file("https://...", filename="doc.pdf")`

## 2. Рецепт: массовый фактчекинг / сравнение альтернатив из 2–3 запросов + глубокое чтение
```python
q1 = tavily.search("best self-hosted LLM routers 2026 benchmarks", search_depth="advanced", max_results=6)
q2 = tavily.search("LiteLLM vs Bifrost vs OpenRouter latency", include_domains=["github.com", "reddit.com"], max_results=5)
top_urls = []
for r in (q1.get("results") or [])[:3] + (q2.get("results") or [])[:2]:
    if r.get("url") and r["url"] not in top_urls:
        top_urls.append(r["url"])
extracted = tavily.extract(top_urls[:4], format="markdown")
for item in extracted.get("results") or []:
    print("===", item.get("url"), "len:", len(item.get("raw_content") or ""))
    print((item.get("raw_content") or "")[:1500])
```

## 3. Рецепт: изучение документации (`web_map -> web_extract`)
```python
site = tavily.map("https://docs.example.com", instructions="API reference and webhooks", max_depth=2)
picked = [u for u in (site.get("results") or []) if "webhook" in str(u).lower() or "api" in str(u).lower()][:4]
pages = tavily.extract(picked, format="markdown")
```

## 4. Разбор PDF (pypdf) и HTML (BeautifulSoup4)
```python
from pypdf import PdfReader
reader = PdfReader(path)
text = "\n".join((page.extract_text() or "") for page in reader.pages[:15])
summary = llm(f"Сделай структурированную выжимку этого документа на русском:\n{text[:18000]}")
print(summary)
```
- Всегда проверяй факты по пруфам, не ограничивайся сниппетами когда нужны детали/код, и прикладывай кликабельные ссылки `[Название источника](URL)`.

## 5. Упорный многоугольный поиск и соцсети (X / Instagram / TikTok)
- **Не сдавайся после первого захода!** Если 1-й запрос вернул мало или нет официального анонса:
  1. Попробуй батч из 2–4 разных углов: английский/оригинал, синонимы (`release`, `leak`, `rumor`, `roadmap`, `changelog`), `topic="news"`, `search_depth="advanced"`.
  2. Проверь первоисточники и обсуждения в соцсетях:
     - `web_search(queries=["...", "..."], platform="x")` — ищет посты в X/Twitter и **автоматически раскрывает** полный текст твитов, статистику, цитаты и прямые фото (`pbs.twimg.com`).
     - `web_search(query="...", platform="instagram")` — ищет публичные посты/карусели Instagram и **автоматически раскрывает** подпись и прямые фото.
     - `platform="reddit"` / `platform="github"` / `platform="tiktok"` — ветки, коммиты, релизы, ролики.
  3. Для поиска фото/артов/постов с картинками именно в соцсетях используй:
     - `web_image_search(query="...", source="x")` или `web_image_search(query="...", source="instagram")` — извлекает прямые high-res URL картинок и слайдов каруселей, готовые для `web_inspect_image` и `send_web_image`!
  4. Получил ссылку на пост X (`x.com/.../status/...`), Instagram (`instagram.com/p/...` / `/reel/...`) или TikTok — сразу открывай её через `fetch_url` или `web_extract` (достаёт полный текст/подпись + все картинки карусели без логина!).
