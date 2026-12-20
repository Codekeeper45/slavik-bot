"""Bounded, source-linked intersections of terms, replies and speakers in one topic."""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
import unicodedata
import re


def norm(text):
    return unicodedata.normalize("NFKC", text or "").casefold().replace("ё", "е")


def _stem(word):
    from .ref_engine import _ru_stem
    if word.isascii():
        for suf in ("ies", "ing", "ed", "es", "s"):
            if len(word) >= len(suf) + 3 and word.endswith(suf):
                return word[:-len(suf)] + ("y" if suf == "ies" else "")
        return word
    if len(word) >= 5 and word.endswith(("ая", "яя", "ый", "ий", "ое", "ее", "ые", "ие", "ую", "юю", "ых", "их")):
        return word[:-2]
    return _ru_stem(word)


def _forms(terms):
    """Build short, bounded patterns once for RU/EN/hyphenated words. Leave handles and numbers exact."""
    out = {}
    for term in terms:
        if not re.fullmatch(r"[а-яa-z-]+(?: [а-яa-z-]+){0,5}", term):
            continue
        if term.startswith("@"):
            continue
        roots = [_stem(word) for word in term.split()]
        if min(map(len, roots)) < 3:
            continue
        pattern = r"\b" + r"\s+".join(re.escape(root) + r"[а-яa-z-]{0,4}" for root in roots) + r"\b"
        out[term] = (roots, re.compile(pattern))
    return out


def _variants(fields, forms, literal):
    variants = {}
    for t, (roots, pattern) in forms.items():
        if t in literal:
            continue
        for field in fields:
            if roots[0] not in field:
                continue
            for hit in pattern.finditer(field):
                if [_stem(w) for w in hit[0].split()] == roots:
                    variants[t] = hit[0]
                    break
            if t in variants:
                break
    return variants


def _join(rows, terms):
    matches = {}
    variants = {}
    forms = _forms(terms)
    exact = Counter()
    authors = defaultdict(lambda: defaultdict(list))
    counts = Counter()
    pairs = []
    for r in rows:
        body = r["text"] or ""
        media = r["media_desc"] or ""
        username = "@" + (r["sender_username"] or "")
        who = r["sender_id"]
        fields = [norm(s) for s in (body, media, r["sender_name"], username)]
        keys = [t for t in terms if any(t in f for f in fields)]
        exact.update(keys)
        related = _variants(fields, forms, keys)
        if related:
            variants[r["msg_id"]] = related
            keys.extend(related)
        if not keys:
            continue
        mid = r["msg_id"]
        counts.update(keys)
        matches[mid] = keys
        if who:
            for k in keys:
                authors[who][k].append(mid)

    def show(r):
        mid = r["msg_id"]
        text = r["text"] or ""
        media = r["media_desc"] or ""
        keys = matches.get(mid, [])
        def fragment(s):
            folded = norm(s)
            spans = [variants.get(mid, {}).get(t, t) for t in keys]
            pos = min((folded.find(t) for t in spans if t in folded), default=0)
            start = max(0, pos - 65)
            return ("…" if start else "") + s[start:start+200] + ("…" if len(s) > start+200 else "")
        return dict(id=mid, ts=r["ts"], actor=r["sender_id"], author=r["sender_name"],
                    bot=bool(r["is_bot"]), reply=r["reply_to_msg_id"], terms=keys,
                    similar_forms=variants.get(mid, {}), text=fragment(text), media_description=fragment(media))

    index = {r["msg_id"]: r for r in rows}
    refs = {}
    def take(mid):
        if mid in index and mid not in refs and len(refs) < 20:
            refs[mid] = show(index[mid])

    for t in terms:
        ids = [m for m, keys in matches.items() if t in keys]
        if ids:
            take(ids[0])
            take(ids[-1])
    joint = [mid for mid, keys in matches.items() if len(keys) > 1]
    for mid in sorted(joint, key=lambda m: -len(matches[m]))[:4]:
        take(mid)
    for r in rows:
        mid, parent = r["msg_id"], r["reply_to_msg_id"]
        if parent in index and (mid in matches or parent in matches):
            pairs.append((parent, mid))
    pairs.sort(key=lambda p: -len(set(matches.get(p[0], []) + matches.get(p[1], []))))
    for parent, mid in pairs[:4]:
        take(parent)
        take(mid)
    common = []
    for who, hits in authors.items():
        if len(hits) > 1:
            common.append(dict(actor=who, latest={t: ids[0] for t, ids in hits.items()}))
    common.sort(key=lambda x: -len(x["latest"]))
    for a in common[:3]:
        for mid in a["latest"].values():
            take(mid)
    for mid in matches:
        if len(refs) == 20:
            break
        take(mid)
    return dict(scanned=len(rows), hits=len(matches), by_term={t: counts[t] for t in terms},
                literal_by_term={t: exact[t] for t in terms}, co_mentions=len(joint), shared_authors=len(common), authors=common[:8],
                reply_count=len(pairs), reply_pairs=pairs[:8],
                sample=sorted(refs.values(), key=lambda r: r["id"]))


async def connections(ctx, query, before=0, *, all_topics=False):
    terms = list(dict.fromkeys(norm(s.strip()) for s in str(query or "").split("|") if s.strip()))
    if not 1 <= len(terms) <= 6 or max(map(len, terms)) > 120:
        raise ValueError("Нужны 1–6 фрагментов до 120 знаков через |")
    topic = int(ctx.thread_id or 0)
    # A seek cursor is scoped to the local chat/topic (or whole forum when all_topics=True).
    topic_clause = "" if all_topics else " AND m.thread_id=?"
    params = (ctx.chat_id, int(before or 2**62)) if all_topics else (ctx.chat_id, topic, int(before or 2**62))
    sql = f"""SELECT m.msg_id,m.ts,m.sender_id,m.sender_name,m.sender_username,
                m.is_bot,m.reply_to_msg_id,m.text,m.media_desc
             FROM messages m
             WHERE m.chat_id=?{topic_clause} AND m.msg_id<?
             AND NOT EXISTS (SELECT 1 FROM memory_source_state s WHERE s.chat_id=m.chat_id
                  AND s.msg_id=m.msg_id AND s.availability IN ('expired','erased'))
             AND NOT EXISTS (SELECT 1 FROM analysis_erasure e WHERE e.chat_id IN (0,m.chat_id)
                  AND e.actor=m.sender_id AND m.ts<=e.cutoff)
             AND NOT EXISTS (SELECT 1 FROM ignored_users i WHERE
                  (m.sender_id>0 AND i.user_id=m.sender_id) OR
                  (length(m.sender_username)>0 AND lower(i.username)=lower(m.sender_username)))
             ORDER BY m.msg_id DESC LIMIT 5001"""
    async with ctx.db.ro_conn.execute(sql, params) as cur:
        rows = await cur.fetchall()
    data = await asyncio.to_thread(_join, rows[:5000], terms)
    scope_lbl = "страница всех тем чата" if all_topics else "страница локальной темы"
    return dict(scope=f"{scope_lbl}, выборка. literal_by_term подстроки, by_term также похожие формы. Проверяй оригинал",
                thread_id=(None if all_topics else topic), next_msg_id=rows[4999]["msg_id"] if len(rows)>5000 else None, **data)
