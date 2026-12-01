---
version: 1
slug: "slavik-bot-web-ui-html"
primary_target: "slavik_bot/web_ui.html"
related_targets: ["slavik_bot/static/panel/panel.css"]
---

# Slavik Admin Panel — Surface Brief (v7.0)

- **Scope:** Full Admin Panel replacement (`slavik_bot/web_ui.html` + unified Memory 3.0 stylesheets `slavik_bot/static/panel/panel.css`).
- **Visitor mode:** Operate (daily single-operator control console for Embro on Kubik).
- **Audience & job:** Manage active Telegram chats, quotas, reply modes (`mentions` / `random %` / `context_ai` via Gemini Decision-1), editable subscription tiers, Skills Forge drafts, and Memory 3.0 inspection without visual noise or nested boxes.
- **Constraints:** Light Paper + Dark Graphite 1-click toggle only; zero white text glow/halo/outline; generous spacing; legible Cyrillic (`Onest` + `JetBrains Mono`, `15px` base); 2-column folder-tab chat cubes matching Embro's wireframe sketch; borderless label-left rows + auto-sizing dynamic square numeric steppers (`.num-sq`).

## Direction contract

- **THESIS:** Tactile minimalist operator surface replacing noisy multi-color boxes and stretched web forms with 2-column folder-tab chat cubes, borderless label-left rows, and auto-sizing square numeric steppers.
- **OWN-WORLD:** Warm Light Paper (`#F4F4F1` canvas, `#FFFFFF` surface, `#EFEFE9` tiles, `#161614` ink) and Dark Graphite (`#101113` canvas, `#191B1F` surface, `#22252B` tiles, `#F1F2F4` ink), single cobalt accent (`#2952FF` / `#6688FF`), `Onest` + `JetBrains Mono`, zero text halos, zero wireframe borders.
- **STORY:** Embro scans chats two abreast, switches sculpted folder tabs directly on each card (`Лимиты`, `Ответы и права`, `Модели`, `Активность`), dials numeric limits inside dynamic squares, configures Gemini Decision-1 contextual reply mode and subscription tier math, and inspects Memory 3.0 in one continuous visual grammar.
- **FIRST VIEWPORT:** Slim tonal sidebar (`238px`) + quiet top bar (title, 1-click Light/Dark toggle, Refresh) opening onto spacious tabular KPIs and live telemetry, with Chats rendered as a 2-column grid of sculpted folder-tab cubes.
- **FORM:** Brief-pinned Tactile Minimalist Operator Surface — seed: none (pinned) "современный минимализм стиль, куб, поля для чисел динамическими квадратиками, подписи слева прямо от числа без границ, чаты по 2 в ряду, папка с вкладками сверху" (prior concept-seed run `9330bf44`).
- **FINISH:** unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
