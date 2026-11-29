# Скилл: Поиск в интернете, разбор ссылок, PDF, CSV и таблиц
Используй, когда нужно проверить свежие факты/новости/цены/релизы, разобрать присланную ссылку, прочитать PDF-статью, CSV или JSON и сделать выжимку/график.

## Инструменты
- Поиск в вебе: `res = web_search("запрос", topic="general"|"news", time_range="day"|"week"|"month", max_results=5)`
- Извлечь текст со страницы: `web_extract(["https://..."])` или `fetch_url("https://...")`
- Скачать файл (PDF/CSV/JSON/картинку до 15 МБ) прямо в `/workspace`: `path = fetch_file("https://...", filename="doc.pdf")`

## Разбор PDF (pypdf) и HTML (BeautifulSoup4)
```python
from pypdf import PdfReader
reader = PdfReader(path)
text = "\n".join((page.extract_text() or "") for page in reader.pages[:15])
summary = llm(f"Сделай структурированную выжимку этого документа на русском:\n{text[:18000]}")
print(summary)
```
- Всегда проверяй факты и давай короткую живую выжимку со ссылкой, не вываливай простыни сырого HTML.
