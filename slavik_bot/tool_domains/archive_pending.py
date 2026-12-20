"""Unattributed subtitles while a laptop is still preparing the archive index."""
from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

from .archive_find import _norm, _TOKEN_RE


def pending(arch, *, query="", video="", date_from="", date_to="", offset=0, limit=25):
    from .toster_archive import _link
    path = Path(arch.path).with_name("pending.json")
    try:
        source = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        return {"warning":"Не удалось открыть предварительные субтитры"}
    if not source:
        return {}
    with closing(arch._conn()) as conn:
        for v in arch._videos(conn).values():
            if v["stage"]=="done":
                source.pop(v["video_id"],None)
    selected = arch._filter_videos(source,video,date_from,date_to)
    if not selected:
        return {}
    catalog, rows = [], []
    needles = _TOKEN_RE.findall(_norm(query))
    offset = max(0, offset)
    limit = max(1,min(limit,60))
    for vid in selected:
        item = source[vid]
        words = item["words"]
        catalog.append(dict(video=vid,title=item["title"],words=len(words),stage=item["stage"]))
        if not needles and not video:
            continue
        stream = [(t,word) for t,txt in words for word in _TOKEN_RE.findall(_norm(txt))]
        tokens = [w for t,w in stream]
        for i in range(0,len(tokens),1 if needles else 50):
            if needles and tokens[i:i+len(needles)]!=needles:
                continue
            rows.append(dict(video=vid,t=stream[i][0],link=_link(vid,stream[i][0]-1),
                             text=" ".join(tokens[max(0,i-14):i+len(needles)+14] if needles else tokens[i:i+50])))
    end = offset+limit
    return dict(note="Вне основного индекса. Автосубтитры без проверки говорящего. Совпадения отдельно.",
                catalog=catalog, matches=len(rows), rows=rows[offset:end],
                next_offset=end if end<len(rows) else None)
