"""Dark-Gothic Pillow Visual Renderer for Blood on the Clocktower («Площадь Башни» & «Раскрытие Гримуара»)."""
from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .roles_snv import ROLES_BY_ID

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_FONT_REG_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    cands = _FONT_CANDIDATES if bold else _FONT_REG_CANDIDATES
    for p in cands:
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _safe_text(dr: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, *, fill: Any, font: Any, anchor: str = "la") -> None:
    """Draw text with anchor when FreeType font is loaded, falling back safely for bitmap default font."""
    try:
        dr.text(xy, text, fill=fill, font=font, anchor=anchor)
    except ValueError:
        dr.text(xy, text, fill=fill, font=font)


def _short(text: str, max_len: int = 15) -> str:
    s = (text or "").strip()
    return (s[: max_len - 1] + "…") if len(s) > max_len else s


def render_town_square(state: dict[str, Any]) -> bytes:
    """Render the spoiler-free circular «Площадь Башни» Town Square card as PNG bytes."""
    W, H = 960, 960
    img = Image.new("RGB", (W, H), (16, 14, 24))
    dr = ImageDraw.Draw(img)

    cx, cy = W // 2, H // 2 + 20
    # Subtle gothic clockface rings
    for r, col in ((360, (34, 30, 52)), (295, (48, 38, 72)), (145, (62, 46, 92))):
        dr.ellipse((cx - r, cy - r, cx + r, cy + r), outline=col, width=3)

    # Top title banner
    f_title = _load_font(32, bold=True)
    f_sub = _load_font(20, bold=False)
    f_seat = _load_font(22, bold=True)
    f_name = _load_font(17, bold=True)
    f_small = _load_font(15, bold=False)

    phase = str(state.get("phase") or "day")
    phase_map = {
        "lobby": "ЛОББИ — СБОР У БАШНИ",
        "first_night": "ПЕРВАЯ НОЧЬ",
        "day": f"ДЕНЬ {state.get('day_num', 1)} — ПЛОЩАДЬ БАШНИ",
        "other_night": f"НОЧЬ {state.get('night_num', 2)} — ГОРОД СПИТ",
        "finished": "ФИНАЛ ПАРТИИ",
    }
    title_s = f"БАШНЯ: СЕКТЫ И ФИАЛКИ"
    sub_s = phase_map.get(phase, phase.upper())
    _safe_text(dr, (cx, 32), title_s, fill=(238, 212, 162), font=f_title, anchor="mm")
    _safe_text(dr, (cx, 66), sub_s, fill=(176, 158, 214), font=f_sub, anchor="mm")

    players = state.get("players") or []
    n = max(1, len(players))
    alive_all = sum(1 for p in players if p.get("alive"))
    thr = max(1, math.ceil(alive_all / 2)) if alive_all else 1
    block = state.get("on_the_block")
    block_uid = int(block.get("uid") or 0) if isinstance(block, dict) else 0

    # Center medallion info
    dr.ellipse((cx - 135, cy - 135, cx + 135, cy + 135), fill=(26, 22, 40), outline=(146, 114, 186), width=3)
    _safe_text(dr, (cx, cy - 52), f"Живых: {alive_all} / {len(players)}", fill=(235, 232, 245), font=f_sub, anchor="mm")
    _safe_text(dr, (cx, cy - 20), f"Порог казни: {thr} гол.", fill=(214, 186, 128), font=f_small, anchor="mm")
    if isinstance(block, dict) and block.get("name"):
        _safe_text(dr, (cx, cy + 18), "НА ПЛАХЕ:", fill=(235, 92, 92), font=f_small, anchor="mm")
        _safe_text(dr, (cx, cy + 44), f"{_short(str(block['name']), 16)} ({block.get('votes', 0)})", fill=(255, 198, 198), font=f_name, anchor="mm")
    elif state.get("executed_today_uid"):
        _safe_text(dr, (cx, cy + 28), "Казнь дня прошла", fill=(180, 120, 130), font=f_small, anchor="mm")
    else:
        nom_s = "Номинации открыты" if state.get("nominations_open") else "Обсуждение и шептания"
        _safe_text(dr, (cx, cy + 28), nom_s, fill=(160, 188, 220), font=f_small, anchor="mm")

    # Circular seat nodes
    radius = 305
    node_r = 46 if n <= 12 else 38
    for idx, p in enumerate(players):
        angle = -math.pi / 2 + (2 * math.pi * idx / n)
        px = int(cx + radius * math.cos(angle))
        py = int(cy + radius * math.sin(angle))
        uid = int(p.get("uid") or 0)
        alive = bool(p.get("alive"))
        is_trav = bool(p.get("is_traveller"))
        on_blk = uid == block_uid

        if on_blk:
            fill_c, out_c = (82, 24, 34), (244, 88, 96)
        elif not alive:
            fill_c, out_c = (32, 32, 42), (96, 98, 118)
        elif is_trav:
            fill_c, out_c = (54, 30, 82), (186, 118, 242)
        else:
            fill_c, out_c = (30, 44, 72), (222, 186, 112)

        dr.ellipse((px - node_r, py - node_r, px + node_r, py + node_r), fill=fill_c, outline=out_c, width=4)
        seat_txt = f"#{p['seat']}" if alive else f"X {p['seat']}"
        _safe_text(dr, (px, py - 10), seat_txt, fill=(246, 236, 206) if alive else (154, 156, 174), font=f_seat, anchor="mm")
        _safe_text(dr, (px, py + 15), _short(str(p.get("name") or ""), 11), fill=(236, 238, 248) if alive else (142, 146, 162), font=f_small, anchor="mm")

        # Ghost vote luminous violet orb for dead players who still hold their 1 ghost vote!
        if not alive:
            gx, gy = px + node_r - 6, py - node_r + 6
            if p.get("ghost_vote"):
                dr.ellipse((gx - 11, gy - 11, gx + 11, gy + 11), fill=(124, 92, 246), outline=(228, 212, 255), width=2)
            else:
                dr.ellipse((gx - 9, gy - 9, gx + 9, gy + 9), fill=(44, 44, 54), outline=(88, 88, 102), width=2)

        # Traveller public role subtitle
        if is_trav and p.get("role_id") in ROLES_BY_ID:
            _safe_text(dr, (px, py + node_r + 14), ROLES_BY_ID[p["role_id"]].name_ru, fill=(208, 164, 248), font=f_small, anchor="mm")

    # Legend at bottom
    _safe_text(
        dr,
        (cx, H - 28),
        "Золотой круг = жив  |  Серый X = мёртв  |  Фиолетовая сфера = есть призрачный жетон голоса",
        fill=(152, 148, 176),
        font=f_small,
        anchor="mm",
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_grimoire_reveal(state: dict[str, Any]) -> bytes:
    """Render the end-of-game «Раскрытие Гримуара» poster showing all true roles, teams, and winners."""
    players = state.get("players") or []
    rows_n = max(1, len(players))
    W = 980
    H = max(560, 210 + rows_n * 54)
    img = Image.new("RGB", (W, H), (16, 14, 24))
    dr = ImageDraw.Draw(img)

    f_title = _load_font(30, bold=True)
    f_sub = _load_font(19, bold=True)
    f_row = _load_font(18, bold=False)
    f_row_b = _load_font(18, bold=True)

    win = state.get("winner") or {}
    win_team = str(win.get("team") or "")
    banner_col = (44, 108, 186) if win_team == "good" else (164, 34, 46)
    banner_txt = "ПОБЕДА ДОБРА!" if win_team == "good" else ("ПОБЕДА ЗЛА!" if win_team == "evil" else "ИТОГИ ГРИМУАРА")
    dr.rectangle((0, 0, W, 118), fill=banner_col)
    _safe_text(dr, (W // 2, 40), f"РАСКРЫТИЕ ГРИМУАРА — {banner_txt}", fill=(252, 244, 224), font=f_title, anchor="mm")
    _safe_text(dr, (W // 2, 82), _short(str(win.get("reason") or "Секты и Фиалки"), 82), fill=(242, 236, 248), font=f_sub, anchor="mm")

    team_colors = {
        "townsfolk": (98, 174, 252),
        "outsider": (118, 222, 228),
        "minion": (244, 152, 74),
        "demon": (244, 78, 88),
        "traveller": (196, 134, 248),
    }

    y = 148
    for p in players:
        rid = str(p.get("role_id") or "")
        s_rid = str(p.get("starting_role_id") or rid)
        spec = ROLES_BY_ID.get(rid)
        s_spec = ROLES_BY_ID.get(s_rid)
        col = team_colors.get(spec.team if spec else "townsfolk", (220, 220, 230))
        align_badge = "ДОБРО" if p.get("alignment") == "good" else "ЗЛО"
        al_col = (94, 176, 250) if p.get("alignment") == "good" else (242, 92, 96)
        st_txt = "ЖИВ" if p.get("alive") else f"МЁРТВ ({p.get('death_cause') or 'погиб'})"

        dr.rounded_rectangle((36, y - 20, W - 36, y + 24), radius=10, fill=(28, 25, 42), outline=(56, 50, 78), width=2)
        _safe_text(dr, (56, y + 2), f"#{p['seat']} {_short(str(p.get('name') or ''), 18)}", fill=(240, 240, 248), font=f_row_b, anchor="lm")
        role_txt = spec.name_ru if spec else rid
        if s_rid != rid and s_spec:
            role_txt += f" (начинал: {s_spec.name_ru})"
        if p.get("philosopher_role_id") in ROLES_BY_ID:
            role_txt += f" [Философ→{ROLES_BY_ID[p['philosopher_role_id']].name_ru}]"
        _safe_text(dr, (310, y + 2), _short(role_txt, 34), fill=col, font=f_row_b, anchor="lm")
        _safe_text(dr, (700, y + 2), align_badge, fill=al_col, font=f_row_b, anchor="lm")
        _safe_text(dr, (800, y + 2), _short(st_txt, 18), fill=(176, 176, 198), font=f_row, anchor="lm")
        y += 54

    bluffs = [ROLES_BY_ID[b].name_ru for b in (state.get("bluffs") or []) if b in ROLES_BY_ID]
    if bluffs:
        _safe_text(dr, (W // 2, H - 24), f"Блефы Демона: {', '.join(bluffs)}", fill=(198, 172, 134), font=f_row, anchor="mm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
