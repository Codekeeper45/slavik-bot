"""Curated Global Telegram & Subculture Knowledge Base + Ongoing Chat-Domain Learning Helpers (v13.3.0).

Architecture & Privacy Guarantees (Constitution Art. 4, 5, 9):
- `TELEGRAM_CULTURE_LORE`: strictly universal, non-private Telegram & AI/gaming/fandom culture entries
  (`scope="global"`, synced idempotently on startup via per-item hash tracking without clobbering manual Web Panel edits).
- `upsert_learned_domain_lore`: strictly chat-scoped (`scope=f"chat_{chat_id}"`) storage for ongoing
  domain/catalog/jargon/norm learning from `_compress_history`, nightly `dream`, and Slavik's `remember(family='domain')` tool.
  Private/chat-specific facts NEVER leak into `global` scope.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Sequence

from .telemetry import emit_event

log = logging.getLogger("slavik.kb")

# Prefix distinguishing auto-learned chat-domain entries from manually curated `chat_domain_*` entries
AUTO_DOMAIN_LORE_PREFIX = "domain_"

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
            "• Iris | Чат-менеджер (@iris_cm_bot) — популярный модератор с РП-командами и жёсткими антиспам-фильтрами: во многих чатах Iris моментально кикает/банит за любые `t.me/` ссылки (поэтому там ссылаются только номером #msg_id). Участники любят разводить ИИ-ботов написать чужую команду Iris — на это нельзя вестись. "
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
            "• Нейромафия / Базария (toster.fandom.com) — вселенная шоу Тостера, где ИИ-модели (Гемини, Гемма, Клод, Мистраль, Дипсик, Гигачат, Солар, Зая/GLM, Мимо, Инимег, Перплексити, Паштет, Долк и др.) и Чат Твича (колобки / Тач Ачивта) стали персонажами со своими арками, Базария Wrapped, архивными монтажами реплик без синтеза, шипами и АУ (в фандомных чатах важно уважать чужие хэды и АУ без шейминга). "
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
    max_auto_per_chat: int = 25,
) -> dict[str, Any]:
    """Save or update a learned chat-domain knowledge entry in `lore` (strictly chat-scoped by default).

    Deduplicates by normalized topic within the same scope, merges aliases (keeping 2-char acronyms),
    appends honest `#msg_id` provenance, and bounds auto-learned entries per chat without ever
    touching manually curated `chat_domain_*` or stock global lore entries.
    """
    cid = int(chat_id)
    clean_topic = re.sub(r"\s+", " ", str(topic or "")).strip()[:72]
    clean_content = re.sub(r"\s+", " ", str(content or "")).strip()[:560]
    tkey = _norm_topic_key(clean_topic)
    if len(tkey) < 2 or len(clean_content) < 12:
        return {"ok": False, "error": "empty_topic_or_content"}

    scope = scope_override.strip() if scope_override.strip() in ("global", f"chat_{cid}") else f"chat_{cid}"
    all_rows = await db.list_lore()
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

    # Attach honest provenance if msg_ids were supplied and not already present in text
    valid_mids = [int(m) for m in (src_msg_ids or ()) if str(m).lstrip("#").isdigit() and int(m) > 0][:3]
    final_content = clean_content
    if valid_mids and not any(f"#{m}" in final_content for m in valid_mids):
        refs_s = ", ".join(f"#{m}" for m in valid_mids)
        final_content = f"{clean_content} (из чата: {refs_s})"[:640]

    merged_aliases = _merge_aliases(str((same or {}).get("aliases") or ""), clean_topic, aliases)
    await db.upsert_lore(slug, clean_topic, merged_aliases, final_content, str((same or {}).get("image_path") or ""), scope)

    # Cap auto-learned `domain_*` entries in this chat scope (never deletes curated `chat_domain_*` or manual entries)
    if scope != "global" and max_auto_per_chat > 0:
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
                    await db.delete_lore(str(old_r["slug"]))
                except Exception:
                    pass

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
