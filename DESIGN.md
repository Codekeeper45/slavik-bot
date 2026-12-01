---
name: Slavik Minimalist Control Surface
description: Tactile Light Paper and Dark Graphite operator console with 2-column folder-tab chat cubes, borderless label-left rows, and auto-sizing square numeric steppers.
colors:
  paper-canvas: "#F4F4F1"
  paper-sidebar: "#ECECE8"
  paper-surface: "#FFFFFF"
  paper-tile: "#EFEFE9"
  paper-tile-hover: "#E6E6DF"
  paper-tab-idle: "#E6E6DF"
  paper-ink: "#161614"
  paper-ink-secondary: "#4A4A43"
  paper-ink-muted: "#5C5C54"
  graphite-canvas: "#101113"
  graphite-sidebar: "#141619"
  graphite-surface: "#191B1F"
  graphite-tile: "#22252B"
  graphite-tab-idle: "#131518"
  graphite-switch-track: "#3B4150"
  graphite-switch-thumb: "#D1D6E0"
  graphite-ink: "#F1F2F4"
  graphite-ink-secondary: "#A6ACB8"
  graphite-ink-muted: "#8D94A2"
  cobalt-primary: "#2952FF"
  cobalt-primary-hover: "#1E42E0"
  cobalt-dark: "#6688FF"
  cobalt-dark-text: "#8BA6FF"
  semantic-ok: "#126E46"
  semantic-ok-dark: "#3DD08F"
  semantic-warn: "#8F5506"
  semantic-warn-dark: "#EAB308"
  semantic-danger: "#B32323"
  semantic-danger-dark: "#F26868"
typography:
  headline:
    fontFamily: "Onest, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "21px"
    fontWeight: 600
    lineHeight: 1.25
    letterSpacing: "-0.025em"
  kpi:
    fontFamily: "Onest, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "26px"
    fontWeight: 600
    lineHeight: 1.15
    letterSpacing: "-0.03em"
    fontFeature: "'tnum' 1"
  title:
    fontFamily: "Onest, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "17px"
    fontWeight: 600
    lineHeight: 1.3
    letterSpacing: "-0.015em"
  body:
    fontFamily: "Onest, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: "0em"
  label:
    fontFamily: "Onest, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "13.5px"
    fontWeight: 500
    lineHeight: 1.35
    letterSpacing: "0em"
  mono:
    fontFamily: "'JetBrains Mono', ui-monospace, 'SF Mono', Consolas, monospace"
    fontSize: "13px"
    fontWeight: 500
    lineHeight: 1.4
    letterSpacing: "0em"
rounded:
  card: "18px"
  tile: "12px"
  micro: "8px"
  pill: "999px"
spacing:
  xs: "6px"
  sm: "10px"
  md: "16px"
  lg: "22px"
  xl: "28px"
components:
  button-primary:
    backgroundColor: "{colors.cobalt-primary}"
    textColor: "{colors.paper-surface}"
    typography: "{typography.label}"
    rounded: "{rounded.tile}"
    padding: "0 16px"
    height: "38px"
  button-secondary:
    backgroundColor: "{colors.paper-tile}"
    textColor: "{colors.paper-ink}"
    typography: "{typography.label}"
    rounded: "{rounded.tile}"
    padding: "0 16px"
    height: "38px"
  surface-card:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.paper-ink}"
    rounded: "{rounded.card}"
    padding: "22px 24px"
  folder-tab-active:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.paper-ink}"
    typography: "{typography.label}"
    padding: "10px 18px"
  folder-tab-idle:
    backgroundColor: "{colors.paper-tab-idle}"
    textColor: "{colors.paper-ink-secondary}"
    typography: "{typography.label}"
    padding: "9px 18px 8px"
  num-square:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.paper-ink}"
    rounded: "{rounded.micro}"
    height: "34px"
    padding: "3px 5px 3px 9px"
---

## Overview

**Creative North Star: "Architectural Stationery for an Always-On Operator"**

The Slavik Admin Panel (`slavik_bot/web_ui.html` and the unified Memory 3.0 stylesheets in `slavik_bot/static/panel/panel.css`) is a quiet, single-operator daily control console. It eliminates visual noise, rainbow theme clutter, white text halos, and nested 1px wireframe boxes in favor of tonal layering, disciplined spacing, and tactile mechanical precision.

**Key Characteristics:**
- Dual calibrated modes only: **Light Paper** (`#F4F4F1` warm matte paper canvas) and **Dark Graphite** (`#101113` matte slate canvas) via a 1-click toggle.
- Monochromatic calm anchored by a single purposeful cobalt accent (`#2952FF` in Light / `#6688FF` + `#8BA6FF` text in Dark).
- Signature **2-column Folder-Tab Chat Cubes** with sculpted trapezoidal tabs flush against the card body, label-left borderless tonal rows, and auto-sizing dynamic numeric squares (`.num-sq`).
- Shared CSS custom property bridge binding all 5 embedded **Memory 3.0** views seamlessly to the exact same light/dark surface grammar.

## Colors

The palette relies on subtle neutral lightness steps rather than drawn borders. Both modes preserve identical elevation polarity: inactive tabs sit recessed *between* canvas and card surface (`--tab-idle`), while active cards and active tabs step forward (`--surface`).

| Role | Light Paper | Dark Graphite | Usage |
|---|---|---|---|
| Canvas (`--bg`) | `#F4F4F1` | `#101113` | Page backdrop and inset cube containers (`.tier-cube`) |
| Sidebar (`--bg-sidebar`) | `#ECECE8` | `#141619` | Slim 238px persistent left navigation rail |
| Surface (`--surface`) | `#FFFFFF` | `#191B1F` | Elevated cards, active folder tabs, floating `.num-sq` |
| Tile (`--tile`) | `#EFEFE9` | `#22252B` | Borderless input rows, secondary buttons, segmented tracks |
| Idle Tab (`--tab-idle`) | `#E6E6DF` | `#131518` | Inactive folder tabs (strictly recessed behind `--surface`) |
| Primary Ink (`--ink`) | `#161614` | `#F1F2F4` | Headings, values, active labels (18.1:1 / 15.4:1) |
| Secondary Ink (`--ink-2`) | `#4A4A43` | `#A6ACB8` | Descriptions, metadata, inactive tabs (8.9:1 / 7.6:1) |
| Muted Ink (`--ink-3`) | `#5C5C54` | `#8D94A2` | Hints, units, timestamps (5.7:1+ WCAG AA) |
| Primary Accent (`--accent`) | `#2952FF` | `#6688FF` | Primary CTAs, active switches, focus rings |
| Accent Text (`--accent-text`) | `#2952FF` | `#8BA6FF` | Tinted accent chips and tier keys (6.3:1 in Dark) |
| Off-Switch Track / Thumb | `#D2D1C8` / `#FFFFFF` | `#3B4150` / `#D1D6E0` | High-legibility tactile binary toggles in both themes |
| Semantic OK / Warn / Danger | `#126E46` / `#8F5506` / `#B32323` | `#3DD08F` / `#EAB308` / `#F26868` | Cache hit pills, destructive links, skill approval status |

**The Monochromatic Discipline Rule.** Never introduce decorative per-category colors or multi-theme pastel palettes; only the single cobalt accent and the three calibrated semantic status tones carry chromatic saturation.

## Typography

Cyrillic legibility is anchored on **Onest** (`400`, `500`, `600`, `700`) for all prose, labels, and tabular numeric controls, paired with **JetBrains Mono** (`400`, `500`, `600`) for chat IDs, model identifiers, policy mode strings, and code snippets.

- **Headline** (`600`, `21px` desktop / `17.5px` mobile, `1.25`, `-0.025em`): Sticky top-bar page title (`<h1>`).
- **KPI Figure** (`600`, `26px` desktop / `21px` mobile, `1.15`, `-0.03em`, `tabular-nums`): Dashboard summary counters.
- **Card Title** (`600`, `17px–17.5px`, `1.3`, `-0.015em`): Section headings and chat cube titles above folder tabs.
- **Body** (`400`, `15px`, `1.5`): Default reading size across tables, schedules, descriptions, and Memory 3.0 views.
- **Label** (`500`, `13.5px–14px`, `1.35`): Borderless row labels, folder tabs, and segmented buttons.
- **Mono** (`500`, `12.5px–13px`, `1.4`): Telegram IDs, skill slugs, KV-cache counters, and policy badges.

**The Zero-Halo Rule.** Never apply `text-shadow`, white glows, or synthetic text outlines anywhere in the interface (`text-shadow: none` enforced across all views).

## Layout

- **App Shell:** 2-column CSS Grid (`238px` sticky sidebar + `minmax(0, 1fr)` workspace, max content width `1460px` centered with `32px` desktop gutters; collapses to slide-out drawer at `<= 900px`).
- **Dashboard KPIs:** Symmetrical `3×2` grid on desktop (`repeat(3, minmax(0, 1fr))`), `2×3` on tablet and mobile down to `360px` so the live daily schedule remains visible above the fold, and `1` column below `360px`.
- **Chats & Limits:** `2`-column side-by-side folder-tab cube grid (`repeat(2, minmax(0, 1fr))`, `28px 22px` gap) at `> 1120px`, collapsing cleanly to `1` column below `1120px`. Inside each cube, `1.15fr / 1fr` split places the vertical numeric stack on the left and a subtle `1px` vertical divider + switch rail on the right.
- **Editable Tiers Shelf:** `5`-column horizontal shelf (`repeat(5, minmax(0, 1fr))`) on desktop (`> 1220px`) locking all 5 tiers (`FREE`, `PLUS`, `PRO`, `PRO10`, `MAX`) to identical horizontal baselines, stepping cleanly to `3` columns (`<= 1220px`), `2` columns (`<= 900px`), and `1` column (`<= 560px`).

## Elevation & Depth

Depth is expressed through **tonal surface contrast** plus whisper-soft tinted ambient shadows rather than 1px wireframe strokes.

### Shadow Vocabulary
- **Card (`--shadow-card`)**: Light `0 1px 2px rgba(22, 22, 20, 0.04), 0 10px 28px -18px rgba(22, 22, 20, 0.10)` / Dark `0 1px 2px rgba(0, 0, 0, 0.30), 0 12px 28px -18px rgba(0, 0, 0, 0.55)` — used on primary white/graphite surfaces and chat folder bodies.
- **Float (`--shadow-float`)**: Light `0 16px 40px -12px rgba(22, 22, 20, 0.18), 0 2px 6px rgba(22, 22, 20, 0.06)` / Dark `0 20px 48px -12px rgba(0, 0, 0, 0.70)` — used on dialogs, toast popovers, and mobile drawer.
- **Micro Square (`--shadow-sq`)**: Light `0 1px 2px rgba(22, 22, 20, 0.06)` / Dark `0 1px 2px rgba(0, 0, 0, 0.35)` — grounds `.num-sq` steppers, active segmented pills, and switch thumbs.

**The No-Cage Rule.** Never wrap cards, form rows, or nested panels in 1px solid borders; separate groups by surface tone (`--bg` -> `--surface` -> `--tile` -> `--surface`) and generous whitespace, reserving 1px hairlines strictly for internal structural dividers (table rows, vertical cube rail, footer bar).

## Shapes

Concentric radius geometry governs all surfaces: outer card `18px` (`--r-card`), inner row/tile `12px` (`--r-tile`), micro square/focus pill `8px` (`--r-micro`), and full pills `999px` (`--r-pill`). Folder tabs use a subtle architectural trapezoid (`clip-path: polygon(6px 0, calc(100% - 6px) 0, 100% 100%, 0 100%)`, tightened to `4px` on mobile `<= 560px`) and overlap the card body by `-2px` (`margin-bottom: -2px`) so the active tab fuses seamlessly into the card.

## Components

### Folder-Tab Chat Cube (Signature Component)
A self-contained per-chat unit: title, chat ID, live budget/mode metadata, and master on/off switch sit cleanly *above* the card; 4 sculpted trapezoidal tabs (`Лимиты`, `Ответы и права`, `Модели`, `Активность`) fuse flush onto the top edge of `.chat-folder-body`; a quiet single-row footer hosts ghost utility actions on the left and a single primary `Сохранить` CTA on the right.

### Dynamic Numeric Square Stepper (`.num-row` + `.num-sq`) (Signature Component)
Replaces stretched HTML number inputs. Each `.num-row` is a borderless tonal tile (`--tile`, `12px` radius) with the label flush left and a floating compact `.num-sq` (`--surface`, `8px` radius, `height: 34px`) on the right. Inside `.num-sq`, the `<input type="number">` uses CSS `field-sizing: content` (with a `fitNum()` JS width fallback) bounded to `1.5ch..7.5ch`, hugging digits tightly (`~56px` for 1 digit, expanding smoothly to `~80–90px` for 4–5 digits) alongside compact vertical `▲/▼` stepper arrows.

### 3-Way Reply Mode Selector (`.reply-mode-panel`)
Inside `Ответы и права`, a tonal container presents a 3-button segmented control (`Упоминания` / `Случайный %` / `Decision-1 (контекст)`) that swaps live parameters inline (0–100% range slider synced to a `.num-sq`, or Gemini Decision-1 confidence threshold `40–95%` + cooldown `5–3600s` in flush borderless rows).

### Tactile Binary Switch (`.ax-switch`)
Native `<input type="checkbox" role="switch">` styled with `appearance: none` (`38×22px` track, `16px` animated knob), preserving keyboard & screen-reader semantics while maintaining high off-state contrast in both Light Paper and Dark Graphite.

### Buttons & Segmented Controls
- **Primary (`.ax-btn.primary`)**: Cobalt fill (`--accent`), `12px` radius, `38px` min-height, max one primary CTA per card or toolbar.
- **Secondary (`.ax-btn.secondary`)**: Borderless `--tile` fill with `--tile-hover` transition.
- **Ghost / Destructive**: Transparent background with muted ink or `--danger` text, gaining soft fill on hover.
- **Segmented Control (`.ax-segmented` / `.seg-group`)**: `--tile` track (`4px` inset padding) with floating `--surface` active pill (`--shadow-sq`).

## Do's and Don'ts

### Do:
- **Do** use `.num-row` + `.num-sq` for every compact numeric setting so labels sit directly left of tightly hugged auto-sizing digits.
- **Do** keep Dark Graphite inactive folder tabs (`--tab-idle: #131518`) strictly darker than active cards (`--surface: #191B1F`) to preserve elevation polarity.
- **Do** keep `tabular-nums` (`font-variant-numeric: tabular-nums`) on all counters, steppers, percentages, and table figures.
- **Do** maintain WCAG AA (`>= 4.5:1`) contrast across both Light Paper and Dark Graphite, including tinted accent chips (`--accent-text: #8BA6FF` in dark).
- **Do** keep Memory 3.0 views bound strictly to the CSS custom property bridge (`--bg`, `--surface`, `--tile`, `--ink`, `--accent`, `--accent-text`).

### Don't:
- **Don't** add `text-shadow`, white text glow/outlines, neon accents, or multi-theme rainbow dropdowns.
- **Don't** wrap cards or rows in 1px solid wireframe boxes ("box-in-box" nesting).
- **Don't** stretch short numeric inputs across full form widths or stack two competing primary cobalt buttons in the same card header.
- **Don't** hardcode raw color hexes inside view JS modules or copy development contracts into browser-delivered HTML comments.
