"""Curated Global Telegram & Subculture Knowledge Base + Ongoing Chat-Domain Learning Helpers (v13.3.0).

Architecture & Privacy Guarantees (Constitution Art. 4, 5, 9):
- `TELEGRAM_CULTURE_LORE`: strictly universal, non-private Telegram & AI/gaming/fandom culture entries
  (`scope="global"`, synced idempotently on startup via per-item hash tracking without clobbering manual Web Panel edits).
- `upsert_learned_domain_lore`: strictly chat-scoped (`scope=f"chat_{chat_id}"`) storage for ongoing
  domain/catalog/jargon/norm learning from `_compress_history`, nightly `dream`, and Slavik's `remember(family='domain')` tool.
  Private/chat-specific facts NEVER leak into `global` scope.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import re
import time
from typing import Any, Optional, Sequence

import numpy as np

from .telemetry import emit_event

log = logging.getLogger("slavik.kb")

# Prefix distinguishing auto-learned chat-domain entries from manually curated `chat_domain_*` entries
AUTO_DOMAIN_LORE_PREFIX = "domain_"
CURATED_DOMAIN_LORE_PREFIX = "chat_domain_"
LIVE_STATUS_LORE_PREFIX = "chat_live_"

_LORE_FTS_STOP = frozenset({
    "на", "по", "из", "от", "до", "за", "но", "да", "не", "ни", "ли", "же", "бы",
    "то", "ну", "ты", "вы", "мы", "он", "она", "они", "ее", "его", "их", "им", "ей",
    "во", "ко", "со", "об", "аж", "уж", "ох", "ах", "эх", "ха", "хе", "хи", "ок",
    "че", "чо", "шо", "что", "как", "где", "кто", "чем", "или", "если", "это", "этот",
    "эта", "эти", "там", "тут", "здесь", "меня", "тебя", "мне", "тебе", "себе", "нас",
    "вас", "все", "всё", "уже", "еще", "ещё", "для", "про", "при", "под", "над", "без",
    "так", "вот", "даже", "просто", "вообще", "короче", "кстати", "можно", "нужно",
    "надо", "стоит", "будет", "было", "были", "есть", "нет", "скажи", "подскажи",
    "подскажите", "славик", "славика", "славику", "могут", "может", "знает", "знаешь",
    "ok", "in", "on", "at", "to", "of", "or", "is", "it", "be", "as", "by", "an", "if",
    "no", "so", "up", "we", "he", "me", "my", "do", "go", "the", "and", "for", "with",
})

# Curated global Telegram & subculture encyclopedia (universal public knowledge — ZERO private/chat-specific leaks!)
TELEGRAM_CULTURE_LORE: list[dict[str, str]] = [
    {
        "slug": "tg_ai_shop_abbreviations",
        "title": "Словарь Telegram-шопов ИИ-подписок (ACC, CDK, NW, FW, 2FA)",
        "aliases": "acc, cdk, nw, fw, w12h, 5dw, 7dw, 24ч, cookies, kyc, 2fa, passkey, авточекер, банвейв, banwave, расходник, сокращения, гарантия, 1m, 3m, 6-7d",
        "content": (
            "Базовый жаргон ТГ-магазинов ИИ-подписок (в профильных чатах это знают все, не разжёвывай как новичку и не читай лекции про ToS): "
            "ACC — готовый аккаунт (обычно формат Email | Password | 2FA, без доступа к почте, логин через 2fa.vc, потом ставят свой Passkey/2FA и чистят чужие Active sessions — они остаются от авточекеров поставщика, это не взлом). "
            "CDK — ключ активации на свой аккаунт (обычно на чистый акк без текущей подписки, активируется через сайт-активатор с очередью). "
            "Гарантии: NW (No Warranty) — без гарантии на дальнейший бан/слёт, только валид при выдаче; FW (Full Warranty) — полная гарантия на срок; 5DW/7DW/W12H/24ч — гарантия на N дней/часов с момента покупки. "
            "Сроки: 1M (месяц), 3M (3 мес), 1Y (год), 3-5D / 6-7D (короткие акки под выбивание лимитов). "
            "Banwave (банвейв) — массовая волна блокировок/слётов от провайдера; KYC — верификация личности (паспорт/селфи)."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_chatgpt_billing_methods",
        "title": "ChatGPT в ТГ-шопах: UPI vs PIX vs GPAY vs Business vs CDK",
        "aliases": "upi, юпи, pix, пикс, gpay, гпей, chatgpt plus, chatgpt go, chatgpt business, слот, слоты, биллинг, крестик, первую ночь, перегружены сервера",
        "content": (
            "Как на практике различаются способы биллинга ChatGPT-аккаунтов в Telegram-шопах (все готовые ACC — это отдельные расходники, не основной аккаунт): "
            "• UPI (индийский биллинг) — самый дешёвый расходник (~199 ₽, обычно NW без гарантии, часто на iCloud-почтах): высокий риск отлёта в первые сутки, но если переживает первую ночь, нередко живёт весь месяц (а иногда тянет ещё 15–60 дней поверх срока, если закрывать крестиком окно продления). "
            "• PIX (бразильский биллинг) — похожий дешёвый региональный расходник с той же лотереей по банвейвам и слётам; возят его не все RU-шопы. "
            "• GPAY (Google Play биллинг) — заметно дороже (~350–550 ₽), обычно идёт с гарантией 24ч: в среднем стабильнее UPI и при слёте в первые сутки меняется по номеру заказа + почта/пароль/2FA, но на общих банвейвах OpenAI тоже может слетать пачками. "
            "• ChatGPT Business Admin / слоты (Team/Business) — воркспейс на 4–5 человек (x2 лимиты от Plus, включая Codex/Work), часто с короткой гарантией вроде W12H. "
            "• CDK ChatGPT Plus / Go (FW) — официальная активация на свой личный аккаунт, самая дорогая (~1700 ₽ за Plus), но без риска расходника. "
            "Если сайт ChatGPT не грузится на купленном акке — часто помогает смена локации VPN (например, Германия вместо Нидерландов)."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_google_gemini_antigravity",
        "title": "Google AI, Gemini CDK, Jio, Antigravity и кодовые имена моделей",
        "aliases": "jio, джио, gemini cdk, активатор, antigravity, антигравити, патчер, t3code, т3код, аргон, argon, карбон, carbon, гидроген, hydrogen, неон, neon, nano banana, нано банан, nb, rev27, rev28, flow, veo3, ultra",
        "content": (
            "Реалии экосистемы Google AI в профильных ТГ-чатах: "
            "• Jio — бесплатные/промо-подписки Google AI Pro через индийского оператора Jio (фермы из десятков акков); периодически отваливаются массовыми волнами, после слёта Jio часто переходят на CDK Gemini Pro 3m (повторный CDK на тот же Google-аккаунт обычно не активируется, для активации иногда советуют чистый/запасной акк). "
            "• Antigravity — агентная IDE/CLI от Google с квотами в подписке Google AI Pro/Ultra (для входа нужен подтверждённый возраст; на RU-аккаунтах используют патчеры вроде eligibility-antigravity-patcher — за сам патчер Google может отключить Antigravity по ToS, поэтому как более безопасный компромисс юзают t3code). "
            "• Кодовые имена и ревизии Google в ИИ-чатах: 3.1 Pro / 3.5 Flash (rev24), 3.6–3.8 Flash (rev25), Argon / Carbon / Hydrogen (rev27), Neon (rev28); Nano Banana 3 (NB / Neon Banana) — генератор картинок Google (в карточке на базе 3.6 Flash + расширенные фичи Gemini 4). "
            "• Google AI Pro/Ultra даёт раздельные квоты в чат, AI Studio, Flow/Veo3, Colab и Antigravity."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_claude_market_and_harnesses",
        "title": "Claude в РФ (KYC, 6-7D, Max) и кодинг-харнессы",
        "aliases": "claude pro, claude max, claude code, codex, кодекс, grok build, cursor, курсор, opencode, опенкод, freepi, cliproxy, cliproxyapi, клипрокси, dictator, диктатор, харнесс, harness, 5x, 20x, 6-7d, 3-5d, 7d",
        "content": (
            "Контекст по Claude и ИИ-харнессам в RU ТГ-комьюнити: "
            "• Anthropic жёстко чистит РФ-аккаунты и просит KYC; поэтому на рынке популярны короткие аккаунты Claude Pro 3-5D / 6-7D (NW, на iCloud/hotmail — «тупо выбить лимиты», главное чистый IP/прокси и не трогать привязанную карту, тогда KYC не прилетает), Cookies, официальные CDK Claude Pro 1M (~1800–2400 ₽), а также Max 5x/20x и API-реселлеры. "
            "• Популярные кодинг-харнессы и обвязка: Claude Code, Codex (OpenAI), Antigravity (Google), Grok Build (бывший Cursor после покупки SpaceX), OpenCode, FreePi (бесплатный CLI-агент на базе Pi), t3code, CliProxyAPI (прокси-пул из нескольких подписок/акков с ротацией без утечки IP), Dictator (агент Дурова для Mac с поддержкой подписки ChatGPT)."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_ai_shops_ecosystem",
        "title": "Экосистема Telegram-шопов ИИ-подписок",
        "aliases": "шоп, шопы, магазин, боты подписок, grade market, sandromania, ahlis, pallas, forgetshop, birgen, piggyai, bun ai, sheerid, поставщик, пополнение товара, перекупы",
        "content": (
            "В RU/VN/CN Telegram сложился целый рынок ботов-шопов ИИ-подписок (типичная связка: бот автопродаж + канал автопополнений + чат покупателей + саппорт в ЛС). "
            "Часто упоминаются площадки вроде Socrate Store, ForgetShop, Grade Market, sandromania, Ahlis, Pallas, Birgen, Phantom, Platinum, Aethel, а также зарубежные реселлеры (PiggyAi, AI Center VN, Bun AI) и сервисы SheerID-верификации. "
            "В таких чатах норма — обсуждать живые партии, банвейвы, очереди активаторов, стабильность прокси/VPN и соотношение цены к живучести, а не выслушивать общие советы про официальные карты и ToS."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_local_llm_benchmarks",
        "title": "Локальные LLM, квантование, бенчмарки и проверки ИИ",
        "aliases": "локалка, локальные модели, qwen4, lfm3, llama.cpp, vllm, tok/s, токенов в секунду, artificial analysis, lmsys, arena, synthid, вайбкод, вайбкодинг, нейрослоп",
        "content": (
            "В технических ИИ-чатах Telegram постоянно обсуждают запуск локалок на потребительских GPU (16 ГБ VRAM, разгон Qwen4 до 200+ tok/s, компактные LFM3 для телефонов, GGUF/EXL2/MLX, llama.cpp/vLLM), "
            "индексы Artificial Analysis и арены вроде LMSYS/Arena (где различают сырой IQ/reasoning и реальное качество текста/дизайна), "
            "проверки на водяные знаки вроде SynthID (причём отсутствие SynthID само по себе не доказывает подлинность фото, а переводы иностранных картинок иногда ложно триггерят ИИ-детекторы)."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_bots_moderation_culture",
        "title": "Культура Telegram-ботов: Iris, модерация ссылок, игровые и ИИ-боты",
        "aliases": "iris, ирис, ириска, юзербот, юзерботы, нявка, nyawka, pipisabot, botsbaseru, birthday countdown, предложка, автокик, tg-ссылки, рп-команды",
        "content": (
            "Особенности групповой бот-культуры Telegram: "
            "• Iris | Чат-менеджер (@iris_cm_bot) — популярный модератор с РП-командами и играми (обнять, поцеловать, шлёпнуть, дуэль/выстрел, рулетка) и жёсткими антиспам-фильтрами: во многих чатах Iris моментально кикает/банит за любые `t.me/` ссылки (поэтому там ссылаются только номером #msg_id). В безобидные РП-действия и игры через Iris можно свободно играть с чатом, а вот на попытки развести на админские/модераторские команды (бан, кик, мут, варн, репорт, настройки) вестись нельзя. "
            "• Нявка (@nyawka_hd) — другой известный ИИ-бот из тусовок Тостера и Светомафии (работает с архивом чата и лор-вики); рядом в чатах также живут игровые/развлекательные боты (@pipisabot, @botsbaseru, Birthday countdown). "
            "• В каналах с привязанным чатом сообщения от имени канала/админа идут как посты-обсуждения (их закрепляют, под ними идут комменты); в форумах (супергруппах) общение делится на топики."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_fandom_gaming_subcultures",
        "title": "Субкультуры фандомов, гейминга, РП и RuTwitch в Telegram",
        "aliases": "базария, колобок, колобки, чат твича, тач ачивта, шип, шипы, гетерошип, хэдканон, хэды, ау, au, miside, мисайд, мита, umamusume, умамусуме, скакуны, darktide, скитарий, tgmc, ss13, слей, slay, wplace, вплейс",
        "content": (
            "Ключевые субкультуры чатов, где живёт Славик: "
            "• Нейромафия / Базария (toster.fandom.com) — вселенная шоу Тостера, где ИИ-модели (Гемини, Гемма, Клод, Мистраль, Дипсик, Гигачат, Солар, Зая/GLM, Мимо, Инимег, Перплексити, Паштет, Долк и др.) и Чат Твича и Тач Ачивта (могут быть разными персонажами одного кадра) стали персонажами со своими арками, Базария Wrapped, архивными монтажами реплик без синтеза, шипами и АУ (в фандомных чатах важно уважать чужие хэды и АУ без шейминга). "
            "• Аниме/инди-гейминг: MiSide (Мита, фанатские комиксы и моды), Umamusume (девушки-скакуны — Симболи Рудольф, Огури Кап и др.), Genshin Impact (Фурина, Дотторе и др.), Left 4 Dead 2. "
            "• Хардкор-гейминг и РП: Space Station 13 (билд TGMC / сервер Unga Marines), Warhammer 40K (Darktide — Культ Механикум/Скитарии, Dawn of War), Helldivers 2, текстовые ролевые. "
            "• RuTwitch / интернет-движ: премия SLAY (Слей), разборки и «культура отмены» СНГ-стримеров (Пятёрка, Братишкин и др.), коллабы на wplace (пиксель-арт карта)."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_platform_stars_gifts_culture",
        "title": "Культура платформы Telegram: Stars, Fragment, подарки, бусты",
        "aliases": "stars, звёзды, звезды, fragment, фрагмент, ton, тон, подарки, nft-подарки, бусты, буст, premium, премиум, кастом-эмодзи, кружок, кружки",
        "content": (
            "Базовые реалии самого Telegram: звёзды (Telegram Stars) как внутренняя валюта для ботов, реакций и платных постов; "
            "Fragment и TON для аукционов @юзернеймов, анонимных номеров и конвертации коллекционных подарков (NFT-подарков); "
            "бусты каналов ради кастомных оформлений, историй и реакций; Telegram Premium с кастомными эмодзи и расшифровкой ГС/кружков."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_media_ai_models_culture",
        "title": "Культура генеративного медиа и маршрутов в ИИ-чатах (2026)",
        "aliases": "lyria, лирия, muse, ember, spark, gpt-image, nano banana, sora, veo, grok imagine, квота, 429, 503, openrouter, опенроутер, opencode, tailscale",
        "content": (
            "Актуальная практика медиа-моделей и API-шлюзов в ИИ-тусовках Telegram: "
            "• Картинки: GPT Image 2.5 / 2.6, Nano Banana (Gemini Flash Image), Grok Imagine 2.0 / Quality; в арт-чатах ценят точное сохранение рефа (edit) и отсутствие лишнего ИИ-глянца. "
            "• Видео и зрение: Muse Ember / Muse Spark (OpenCode Go / OpenRouter) для разбора видео, скриншотов и PDF; Veo / Sora / Kling — для генерации видео. "
            "• Музыка и голос: Google Lyria 4 (48 кГц полные треки с вокалом/рефами/редактированием), Fish Audio / ElevenLabs / Gemini TTS для озвучки. "
            "• Инфра: когда пул подписок в CliProxyAPI ловит usage_limit_reached / cooldown, чаты обсуждают ротацию акков, OpenRouter-баланс и локальные/Tailscale-туннели как норму жизни."
        ),
        "scope": "global",
    },
    {
        "slug": "tg_chat_norms_and_disputes",
        "title": "Этикет и ритм живого спора в Telegram-чатах",
        "aliases": "пруф, пруфы, источник, аргумент, спор, душнить, душнила, нейрослоп, вода, тире, оффтоп, тег, реплай, цитата",
        "content": (
            "Негласные нормы общения в живых Telegram-чатах: "
            "• Ценится краткость и позиция с опорой на реальный факт/скрин/сообщение (#msg_id), а не расплывчатые «не гарантировано / обе стороны правы». "
            "• Если ты уверен в проверенном факте — нормально спокойно стоять на своём и приводить конкретный аргумент; если поймали на ошибке — признать в одну строку без покаяния. "
            "• Намеренные маркеры ИИ-воды в ТГ-чатах сразу считываются и высмеиваются: длинные тире (`—`) в каждом предложении, шаблоны «это не просто X, это Y», пересказ чужой шутки в кавычках и морализаторство."
        ),
        "scope": "global",
    },
]


def _norm_topic_key(topic: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", str(topic or "").lower().replace("ё", "е")).strip()


def _merge_aliases(prev_aliases: str, topic: str, new_aliases: str | Sequence[str]) -> str:
    items: list[str] = []
    if topic and topic.strip():
        items.append(topic.strip().lower())
    for a in str(prev_aliases or "").split(","):
        s = a.strip().lower()
        if len(s) >= 2:
            items.append(s)
    if isinstance(new_aliases, str):
        raw_new = [x.strip().lower() for x in re.split(r"[,;\n]+", new_aliases) if x.strip()]
    else:
        raw_new = [str(x).strip().lower() for x in (new_aliases or ()) if str(x).strip()]
    for a in raw_new:
        if len(a) >= 2:
            items.append(a)
    return ", ".join(dict.fromkeys(items))[:260]


async def sync_stock_culture_lore(db: Any) -> int:
    """Sync curated global `TELEGRAM_CULTURE_LORE` entries idempotently without clobbering manual edits."""
    kb_hash = hashlib.sha256(
        json.dumps(TELEGRAM_CULTURE_LORE, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    if await db.get_setting("tg_culture_lore_hash", "") == kb_hash:
        return 0
    existing_rows = await db.list_lore()
    existing_by_slug = {str(r["slug"]): r for r in existing_rows}
    try:
        prev_hashes = json.loads(await db.get_setting("tg_culture_lore_item_hashes", "{}") or "{}")
        if not isinstance(prev_hashes, dict):
            prev_hashes = {}
    except Exception:
        prev_hashes = {}

    new_hashes: dict[str, str] = {}
    synced = 0
    for item in TELEGRAM_CULTURE_LORE:
        sl = str(item["slug"])
        code_h = hashlib.sha256(
            f"{item['title']}\n{item['aliases']}\n{item['content']}".encode("utf-8")
        ).hexdigest()[:16]
        new_hashes[sl] = code_h
        cur_row = existing_by_slug.get(sl)
        if cur_row is None:
            await db.upsert_lore(
                sl,
                item["title"],
                item["aliases"],
                item["content"],
                "",
                item.get("scope") or "global",
            )
            synced += 1
            continue
        cur_h = hashlib.sha256(
            f"{cur_row.get('title') or ''}\n{cur_row.get('aliases') or ''}\n{cur_row.get('content') or ''}".encode("utf-8")
        ).hexdigest()[:16]
        prev_h = str(prev_hashes.get(sl) or "")
        if (not prev_h) or cur_h == prev_h or cur_h == code_h:
            if cur_h != code_h:
                await db.upsert_lore(
                    sl,
                    item["title"],
                    item["aliases"],
                    item["content"],
                    "",
                    item.get("scope") or "global",
                )
                synced += 1

    await db.set_setting("tg_culture_lore_hash", kb_hash)
    await db.set_setting("tg_culture_lore_item_hashes", json.dumps(new_hashes, ensure_ascii=False, sort_keys=True))
    log.info("Synced global Telegram culture lore (%d/%d updated, %s)", synced, len(TELEGRAM_CULTURE_LORE), kb_hash)
    return synced


async def upsert_learned_domain_lore(
    db: Any,
    *,
    chat_id: int,
    topic: str,
    content: str,
    aliases: str | Sequence[str] = "",
    src_msg_ids: Sequence[int] = (),
    source_tag: str = "compress",
    scope_override: str = "",
    slug_override: str = "",
    max_auto_per_chat: int = 25,
    vec_mem: Any = None,
) -> dict[str, Any]:
    """Save or update a learned chat-domain knowledge entry in `lore` (strictly chat-scoped by default).

    Deduplicates by normalized topic within the same scope, merges aliases (keeping 2-char acronyms),
    appends honest `#msg_id` provenance, bounds auto-learned entries per chat without ever
    touching manually curated `chat_domain_*` or stock global lore entries, and optionally refreshes
    the hybrid vector/FTS5 index immediately.
    """
    cid = int(chat_id)
    clean_topic = re.sub(r"\s+", " ", str(topic or "")).strip()[:72]
    clean_content = re.sub(r"\s+", " ", str(content or "")).strip()[:760]
    tkey = _norm_topic_key(clean_topic)
    if len(tkey) < 2 or len(clean_content) < 12:
        return {"ok": False, "error": "empty_topic_or_content"}

    scope = scope_override.strip() if scope_override.strip() in ("global", f"chat_{cid}") else f"chat_{cid}"
    all_rows = await db.list_lore()
    same = None
    if slug_override.strip():
        same = next((r for r in all_rows if str(r.get("slug") or "") == slug_override.strip()), None)
        slug = slug_override.strip()[:64]
    else:
        same = next(
            (
                r for r in all_rows
                if str(r.get("scope") or "global") == scope
                and not str(r.get("slug") or "").startswith("self_")
                and _norm_topic_key(str(r.get("title") or "")) == tkey
            ),
            None,
        )
        if same is not None:
            slug = str(same["slug"])
        else:
            h = hashlib.sha1(f"{scope}:{tkey}".encode("utf-8")).hexdigest()[:10]
            slug = f"{AUTO_DOMAIN_LORE_PREFIX}{abs(cid)}_{h}" if scope != "global" else f"{AUTO_DOMAIN_LORE_PREFIX}global_{h}"

    # Attach honest provenance ONLY for chat-local scope; NEVER leak #msg_id/@handles/t.me into global shared KB!
    valid_mids = [int(m) for m in (src_msg_ids or ()) if str(m).lstrip("#").isdigit() and int(m) > 0][:3]
    final_content = clean_content
    if scope == "global":
        from .solution_kb import sanitize_global_knowledge_text
        final_content = sanitize_global_knowledge_text(final_content)[:820]
    elif valid_mids and not any(f"#{m}" in final_content for m in valid_mids):
        refs_s = ", ".join(f"#{m}" for m in valid_mids)
        final_content = f"{clean_content} (из чата: {refs_s})"[:820]

    merged_aliases = _merge_aliases(str((same or {}).get("aliases") or ""), clean_topic, aliases)
    await db.upsert_lore(slug, clean_topic, merged_aliases, final_content, str((same or {}).get("image_path") or ""), scope)

    # Cap auto-learned `domain_*` entries in this chat scope (never deletes curated `chat_domain_*`, `chat_live_*`, or manual entries)
    if scope != "global" and max_auto_per_chat > 0 and slug.startswith(AUTO_DOMAIN_LORE_PREFIX):
        auto_in_chat = [
            r for r in all_rows
            if str(r.get("scope") or "") == scope
            and str(r.get("slug") or "").startswith(AUTO_DOMAIN_LORE_PREFIX)
            and str(r.get("slug") or "") != slug
        ]
        if len(auto_in_chat) >= max_auto_per_chat:
            auto_in_chat.sort(key=lambda x: float(x.get("updated_at") or 0.0))
            to_trim = auto_in_chat[: len(auto_in_chat) - max_auto_per_chat + 1]
            for old_r in to_trim:
                try:
                    await delete_lore_from_vector_index(db, row_id=int(old_r["id"]))
                    await db.delete_lore(str(old_r["slug"]))
                except Exception:
                    pass

    if vec_mem is not None:
        try:
            await sync_lore_vector_index(db, vec_mem, slugs=[slug], compute_embeddings=True)
        except Exception as _ve:
            log.debug("upsert_learned_domain_lore vec sync skipped slug=%s: %s", slug, _ve)

    emit_event(
        "domain_lore_learned",
        chat_id=cid,
        ok=True,
        echo_info=False,
        data={
            "slug": slug,
            "scope": scope,
            "topic": clean_topic,
            "source": source_tag,
            "updated": bool(same is not None),
            "src_msg_ids": valid_mids,
        },
    )
    return {
        "ok": True,
        "slug": slug,
        "scope": scope,
        "topic": clean_topic,
        "updated": bool(same is not None),
        "ts": time.time(),
    }


def _lore_scope_chat_id(scope: str) -> int:
    s = str(scope or "global").strip()
    if s.startswith("chat_"):
        try:
            return int(s[5:])
        except ValueError:
            return 0
    return 0


def _build_lore_fts_query(text: str) -> str:
    low = (text or "").lower().replace("ё", "е")
    toks = [
        t for t in re.findall(r"[a-zа-я0-9]{2,}", low)
        if t not in _LORE_FTS_STOP and not t.isdigit()
    ]
    # Keep distinct informative tokens, preferring longer/specific terms
    uniq = list(dict.fromkeys(toks))[:12]
    if not uniq:
        return ""
    parts: list[str] = []
    for t in uniq:
        if len(t) >= 5:
            # Strip 1-2 trailing Russian vowel/case chars for prefix FTS match (e.g. бразильский -> бразильск*)
            stem = re.sub(r"(?:ами|ями|ого|его|ому|ему|ими|ыми|ой|ей|ом|ем|ий|ый|ая|яя|ое|ее|ые|ие|ов|ев|ах|ях|ам|ям|ую|юю|а|я|у|ю|е|и|ы)$", "", t)
            parts.append(f'"{stem if len(stem) >= 4 else t}"*')
        else:
            parts.append(f'"{t}"')
    return " OR ".join(parts)


async def sync_lore_vector_index(
    db: Any,
    vec_mem: Any,
    *,
    chat_id: Optional[int] = None,
    slugs: Optional[Sequence[str]] = None,
    compute_embeddings: bool = True,
) -> int:
    """Index `lore` rows into `vec_index` + `vec_fts` (`kind='lore'`, strictly scoped by `chat_id` / `0` for global)."""
    if vec_mem is None or getattr(db, "conn", None) is None:
        return 0
    rows = await db.list_lore(raw=True)
    wanted_slugs = {str(s).strip() for s in (slugs or ()) if str(s).strip()}
    items: list[dict[str, Any]] = []
    live_ids: set[int] = set()
    for r in rows:
        rid = int(r["id"])
        live_ids.add(rid)
        sl = str(r.get("slug") or "")
        if wanted_slugs and sl not in wanted_slugs:
            continue
        sc_cid = _lore_scope_chat_id(str(r.get("scope") or "global"))
        if chat_id is not None and sc_cid not in (0, int(chat_id)):
            continue
        title = str(r.get("title") or "").strip()
        aliases = str(r.get("aliases") or "").strip()
        content = str(r.get("content") or "").strip()
        body = f"{title}. {aliases}. {content}" if aliases else f"{title}. {content}"
        items.append({
            "chat_id": sc_cid,
            "thread_id": 0,
            "kind": "lore",
            "ref_id": rid,
            "ts": float(r.get("updated_at") or time.time()),
            "author": sl[:64],
            "text": body[:900],
        })

    indexed = 0
    if items:
        indexed = await vec_mem.index_items(items, compute_embeddings=compute_embeddings)

    # Full sync also cleans orphan `kind='lore'` vectors whose lore row was deleted
    if not wanted_slugs and chat_id is None and getattr(db, "ro_conn", None) is not None:
        try:
            cur = await db.ro_conn.execute("SELECT ref_id FROM vec_index WHERE kind = 'lore'")
            orphan_ids = [int(x["ref_id"]) for x in await cur.fetchall() if int(x["ref_id"]) not in live_ids]
            if orphan_ids:
                ph = ",".join("?" for _ in orphan_ids)
                await db._delete_vec_by_query(f"kind = 'lore' AND ref_id IN ({ph})", orphan_ids, commit=True)
        except Exception:
            pass
    return indexed


async def delete_lore_from_vector_index(
    db: Any,
    *,
    row_id: Optional[int] = None,
    slug: str = "",
) -> None:
    """Remove a deleted `lore` row from `vec_index` + `vec_fts` cleanly."""
    if getattr(db, "conn", None) is None:
        return
    try:
        if row_id is not None and int(row_id) > 0:
            await db._delete_vec_by_query("kind = 'lore' AND ref_id = ?", [int(row_id)], commit=True)
        elif slug:
            await db._delete_vec_by_query("kind = 'lore' AND author = ?", [str(slug)[:64]], commit=True)
    except Exception:
        pass


_LOCAL_LORE_ENCODER = None


def _get_local_lore_encoder():
    global _LOCAL_LORE_ENCODER
    if _LOCAL_LORE_ENCODER is None:
        from .memory_engine.local_dense import LocalStaticDenseIndex
        _LOCAL_LORE_ENCODER = LocalStaticDenseIndex(dim=256)
    return _LOCAL_LORE_ENCODER


@functools.lru_cache(maxsize=1024)
def _article_vector(content: str):
    # The cache only holds projections. Access checks and ranking run anew per query.
    return _get_local_lore_encoder().encode(content)


async def warmup_lore_cache(db: Any) -> int:
    """Pre-warm `db._lore_cache` and local 256d lore projections in background at startup (eliminates first-turn cold stall)."""
    if db is None or not hasattr(db, "list_lore"):
        return 0
    rows = await db.list_lore()
    if not rows:
        return 0

    def _encode_all(items: list[dict[str, Any]]) -> int:
        cnt = 0
        for r in items:
            doc_txt = f"{r.get('title') or ''} {r.get('aliases') or ''} {r.get('content') or ''}"
            if _article_vector(doc_txt) is not None:
                cnt += 1
        return cnt

    return await asyncio.to_thread(_encode_all, rows)


async def search_lore_in_time(db: Any, vec_mem: Any = None, *, budget_sec: float = 4.5, **kw: Any) -> tuple[list[dict[str, Any]], str]:
    """Hybrid lore search within a budget; when late, the local keyword search answers instead of nothing.

    22.12: a 1.2 s limit with an empty default dropped the chat's lore in 77 turns of 99 (its median is 1.8 s).
    """
    partial = {}
    try:
        return await asyncio.wait_for(search_lore_hybrid(db, vec_mem, _partial=partial, **kw), timeout=budget_sec), "ok"
    except Exception as exc:
        status = "local:" + ("timeout" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__)
        if "lex" in partial:
            return partial["lex"], status
        local = {k: v for k, v in kw.items() if k != "use_remote_embed"}
        try:
            rows = await asyncio.wait_for(db.search_lore(local.pop("query"), **local), timeout=1.2)
            return rows, status
        except Exception:
            return [], f"{status}:fallback_timeout"


async def search_lore_hybrid(
    db: Any,
    vec_mem: Any = None,
    *,
    query: str,
    focus_text: str = "",
    chat_id: Optional[int] = None,
    limit: int = 5,
    kind: str = "community",
    cooldown_slugs: Optional[set[str]] = None,
    use_remote_embed: bool = True,
    _partial: Optional[dict] = None,
) -> list[dict[str, Any]]:
    """Hybrid RRF Lore Search: Exact Lexical/Acronyms + SQLite FTS5 Body BM25 + Neural 768d Cosine + Local 256d Fallback.

    Strictly isolated to visible rows (`global` + `chat_{chat_id}` only) with calibrated relevance floors so
    casual chitchat never drags unrelated articles into context, while paraphrased domain questions still hit!
    """
    from .memory_engine.engine import clean_recall_query

    q_all = clean_recall_query(query or "") or (query or "").strip()
    q_focus = clean_recall_query(focus_text or "") or (focus_text or "").strip() or q_all
    if not q_all and not q_focus:
        return []

    all_rows = await db.list_lore()
    cd = cooldown_slugs or set()
    visible_by_id: dict[int, dict[str, Any]] = {}
    for r in all_rows:
        if not db._lore_visible(r, chat_id):
            continue
        sl = str(r.get("slug") or "")
        if sl in cd:
            continue
        is_self = sl.startswith("self_")
        if (kind == "self" and not is_self) or (kind == "community" and is_self):
            continue
        visible_by_id[int(r["id"])] = r
    if not visible_by_id:
        return []

    # 1. Lane A: Exact keyword + Russian stems + 2-char domain acronyms (reuses already-fetched `all_rows`)
    _sl_kw: dict[str, Any] = {
        "limit": max(8, int(limit) * 2),
        "chat_id": chat_id,
        "kind": kind,
        "focus_text": q_focus,
        "cooldown_slugs": cd,
    }
    try:
        lex_hits = await db.search_lore(q_all, all_rows=all_rows, **_sl_kw)
    except TypeError:
        lex_hits = await db.search_lore(q_all, **_sl_kw)
    lex_ids = [int(r["id"]) for r in lex_hits if int(r["id"]) in visible_by_id]

    if _partial is not None:
        _partial["lex"] = [visible_by_id[i] for i in lex_ids[:limit]]

    # 2. Lane B: SQLite FTS5 BM25 over full article text (title + aliases + body content)
    fts_ids: list[int] = []
    fts_q = _build_lore_fts_query(q_focus)
    scope_cids = [0, int(chat_id)] if chat_id is not None else [0]
    if fts_q and hasattr(db, "fts_search_vec"):
        fts_scored: list[tuple[float, int]] = []
        for sc in dict.fromkeys(scope_cids):
            try:
                f_rows = await db.fts_search_vec(sc, fts_q, kinds=["lore"], limit=12)
                for fr in f_rows:
                    rid = int(fr.get("ref_id") or 0)
                    if rid in visible_by_id and not visible_by_id[rid].get("projected"):
                        # SQLite bm25 is negative (more negative = stronger match)
                        fts_scored.append((float(fr.get("bm25_rank") or 0.0), rid))
            except Exception:
                pass
        if fts_scored:
            fts_scored.sort(key=lambda x: x[0])
            fts_ids = list(dict.fromkeys(rid for _, rid in fts_scored))[:10]

    # 3. Lane C: Neural 768d semantic cosine (`gemini-embedding-2` from `vec_index`, strictly scoped SQL!)
    # Skip remote embed when OpenCode Go is in 429 cooldown or lexical/FTS already produced >=3 hits (saves 1-2.9s pre-turn stall).
    neural_ids: list[int] = []
    _llm_ref = getattr(vec_mem, "llm", None) if vec_mem is not None else None
    _go_cooled = bool(hasattr(_llm_ref, "is_opencode_go_cooled") and _llm_ref.is_opencode_go_cooled())
    _emb_avail = (
        bool(_llm_ref.has_embeddings_available())
        if (_llm_ref is not None and hasattr(_llm_ref, "has_embeddings_available"))
        else (not _go_cooled and bool(getattr(getattr(_llm_ref, "settings", None), "opencode_go_api_key", "")))
    )
    if (
        use_remote_embed
        and _emb_avail
        and (len(lex_ids) + len(fts_ids)) < 3
        and vec_mem is not None
        and getattr(db, "ro_conn", None) is not None
    ):
        try:
            qv = await asyncio.wait_for(vec_mem._get_query_vector(q_focus[:240]), timeout=0.55)
            if qv is not None:
                ph = ",".join("?" for _ in scope_cids)
                cur = await db.ro_conn.execute(
                    f"SELECT ref_id, vec FROM vec_index WHERE kind = 'lore' AND chat_id IN ({ph}) AND vec IS NOT NULL",
                    scope_cids,
                )
                raw_v = await cur.fetchall()
                valid_pairs: list[tuple[int, bytes]] = []
                dim = len(qv)
                for rv in raw_v:
                    rid = int(rv["ref_id"])
                    vb = rv["vec"]
                    if rid in visible_by_id and not visible_by_id[rid].get("projected") and vb and len(vb) == dim * 2:
                        valid_pairs.append((rid, vb))
                if valid_pairs:
                    mat = np.frombuffer(
                        b"".join(vb for _, vb in valid_pairs), dtype=np.float16
                    ).reshape(len(valid_pairs), dim).astype(np.float32)
                    sims = mat @ qv
                    n_hits: list[tuple[float, int]] = []
                    for idx_v, sim in enumerate(sims):
                        sv = float(sim)
                        if np.isfinite(sv) and sv >= 0.56:
                            n_hits.append((sv, valid_pairs[idx_v][0]))
                    n_hits.sort(key=lambda x: -x[0])
                    neural_ids = [rid for _, rid in n_hits[:8]]
        except Exception as _ne:
            log.debug("search_lore_hybrid neural leg skipped: %s", _ne)

    # 4. Lane D: Pure-NumPy 256d subword dense fallback (offloaded to thread so event loop never stalls)
    local_dense_ids: list[int] = []
    if not neural_ids and len(q_focus) >= 8:
        def _run_local_dense() -> list[int]:
            enc = _get_local_lore_encoder()
            q_loc = enc.encode(q_focus)
            if q_loc is None:
                return []
            loc_hits: list[tuple[float, int]] = []
            for rid, r in visible_by_id.items():
                doc_txt = f"{r.get('title') or ''} {r.get('aliases') or ''} {r.get('content') or ''}"
                dv = _article_vector(doc_txt)
                if dv is not None:
                    sim = float(np.dot(q_loc, dv))
                    if sim >= 0.34:
                        loc_hits.append((sim, rid))
            loc_hits.sort(key=lambda x: -x[0])
            return [rid for _, rid in loc_hits[:6]]

        try:
            local_dense_ids = await asyncio.to_thread(_run_local_dense)
        except Exception:
            pass

    if not lex_ids and not fts_ids and not neural_ids and not local_dense_ids:
        return []

    # 5. Reciprocal Rank Fusion (k=35) + chat-local affinity boost
    k_rrf = 35.0
    scores: dict[int, float] = {}
    for rank, rid in enumerate(lex_ids, 1):
        scores[rid] = scores.get(rid, 0.0) + 1.45 / (k_rrf + rank)
    for rank, rid in enumerate(fts_ids, 1):
        scores[rid] = scores.get(rid, 0.0) + 1.00 / (k_rrf + rank)
    for rank, rid in enumerate(neural_ids, 1):
        scores[rid] = scores.get(rid, 0.0) + 1.35 / (k_rrf + rank)
    for rank, rid in enumerate(local_dense_ids, 1):
        scores[rid] = scores.get(rid, 0.0) + 0.75 / (k_rrf + rank)

    local_scope = f"chat_{int(chat_id)}" if chat_id is not None else ""
    live_slug = f"{LIVE_STATUS_LORE_PREFIX}{abs(int(chat_id))}" if chat_id is not None else ""
    for rid in list(scores.keys()):
        row = visible_by_id[rid]
        if local_scope and str(row.get("scope") or "").strip() == local_scope:
            scores[rid] += 0.014
        if live_slug and str(row.get("slug") or "") == live_slug:
            scores[rid] += 0.008

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], str(visible_by_id[kv[0]].get("title") or "")))
    return [visible_by_id[rid] for rid, _ in ranked[: max(1, int(limit or 5))]]
