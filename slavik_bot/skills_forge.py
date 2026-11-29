"""Self-Growing Skills Forge (Claude #9):
Captures reusable Python sandbox recipes as drafts in SQLite (`skill_drafts`).
Owner approves or rejects them in Meta Astryx UI -> approved drafts are written to
/home/slavik/projects/slavik_bot/skills/<slug>.md (mounted read-only into Docker sandbox).
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional

from .db import Database

log = logging.getLogger("slavik.skills_forge")

_SLUG_RE = re.compile(r"^[a-z0-9_]{3,48}$")


def sanitize_skill_slug(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", (raw or "").strip().lower()).strip("_")[:48]
    if len(s) < 3:
        s = f"skill_{s or 'recipe'}"
    return s


class SkillsForge:
    def __init__(self, db: Database, skills_dir: Path):
        self.db = db
        self.skills_dir = Path(skills_dir)
        self.skills_dir.mkdir(parents=True, exist_ok=True)

    async def create_draft(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        code_recipe: str,
        source_chat_id: int = 0,
        proposed_by: int = 0,
    ) -> dict[str, Any]:
        clean_slug = sanitize_skill_slug(slug or title)
        clean_title = (title or clean_slug).strip()[:120]
        clean_desc = (description or "").strip()[:300]
        clean_code = (code_recipe or "").strip()[:8000]
        if not clean_code:
            raise ValueError("Нужен непустой код-рецепт для черновика скилла")

        md = (
            f"# Скилл: {clean_title}\n"
            f"{clean_desc or 'Проверенный рецепт для python_repl песочницы.'}\n\n"
            "## Рецепт\n"
            "```python\n"
            f"{clean_code}\n"
            "```\n"
        )
        draft_id = await self.db.create_skill_draft(
            slug=clean_slug,
            title=clean_title,
            description=clean_desc,
            markdown=md,
            source_chat_id=source_chat_id,
            proposed_by=proposed_by,
        )
        return {"ok": True, "draft_id": draft_id, "slug": clean_slug, "status": "pending"}

    async def approve_draft(self, draft_id: int, edited_markdown: Optional[str] = None) -> dict[str, Any]:
        draft = await self.db.get_skill_draft(int(draft_id))
        if not draft:
            raise ValueError(f"Черновик #{draft_id} не найден")
        slug = sanitize_skill_slug(draft["slug"])
        if not _SLUG_RE.match(slug):
            raise ValueError("Недопустимый slug скилла")
        md = (edited_markdown if edited_markdown is not None else draft["markdown"]).strip()
        if not md:
            raise ValueError("Пустой текст скилла")
        dest = (self.skills_dir / f"{slug}.md").resolve()
        if self.skills_dir.resolve() not in dest.parents:
            raise ValueError("Path escape blocked")
        dest.write_text(md + "\n", encoding="utf-8")
        dest.chmod(0o644)
        await self.db.set_skill_draft_status(int(draft_id), "approved", markdown=md)
        log.info("Approved skill draft #%s -> %s", draft_id, dest)
        return {"ok": True, "draft_id": draft_id, "slug": slug, "path": str(dest)}

    async def reject_draft(self, draft_id: int) -> dict[str, Any]:
        await self.db.set_skill_draft_status(int(draft_id), "rejected")
        return {"ok": True, "draft_id": draft_id, "status": "rejected"}

    def list_published_skills(self) -> list[dict[str, str]]:
        out = []
        for fp in sorted(self.skills_dir.glob("*.md")):
            first = (fp.read_text(encoding="utf-8").splitlines() or [""])[0].lstrip("# ").strip()
            out.append({"slug": fp.stem, "title": first, "size": str(fp.stat().st_size)})
        return out
