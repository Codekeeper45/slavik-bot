# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Primary operator:** Embro (`@Embir1`), the creator and sole administrator of the Slavik Telegram userbot (`@slavik_sweet`), operating the panel over Tailscale on desktop (1280–1600px) and occasionally mobile/tablet to configure group chats, inspect memory, tune quotas/tiers, and audit bot behavior in real time.

## Product Purpose

Slavik Control Panel is a single, self-hosted operational control surface for a living Telegram userbot (`@slavik_sweet`) running on ARM64 Linux (`Kubik`). Its job is to make high-frequency operational adjustments — toggling chat reply modes (`mentions`, `random %`, `context_ai` via Gemini Decision-1), editing numeric chat budgets and subscription tier multipliers, inspecting Memory 3.0 recall/participants/world/graph/federation, reviewing Skills Forge drafts, and monitoring live KV-cache telemetry — fast, scannable, and effortless without eye strain or scattered forms.

## Positioning

Unlike generic SaaS chatbot dashboards built around multi-tenant billing wizards, Slavik Control Panel exposes direct, zero-friction operator controls for a living multi-chat Telegram agent: 2-column chat configuration cubes with inline folder tabs and auto-sizing numeric squares, canonical Memory 3.0 inspection (System 1 recall preview, 360° participant dossiers, world snapshots, associative graph, cross-chat federation), editable subscription tier math, and live sandbox/skills governance — all in one unified surface.

## Operating Context

- Served directly by FastAPI/Uvicorn (`slavik_bot/web_panel.py`) as a self-contained web UI (`slavik_bot/web_ui.html` + ES modules under `slavik_bot/static/panel/`) with zero Node/bundler build step required on ARM64.
- Accessed privately over Tailscale (`http://100.85.202.124:8790`) via Bearer/cookie session authentication (`POST /api/login`).
- Russian-language primary interface with Cyrillic typography, tabular numeric metrics, and operator-first density.

## Capabilities and Constraints

- **Unified single surface:** All operational tools and all 5 Memory 3.0 screens live on `/` (with `/panel` redirecting `302 -> /#mem_workbench`).
- **Chat reply modes:** Per-chat selector among `mentions` (direct mentions/replies only), `random` (configurable percentage chance), and `context_ai` (Gemini Decision-1 contextual reply evaluation with configurable threshold and cooldown); direct mentions/replies always work.
- **Editable subscription tiers:** Persistent configuration of `free`, `plus`, `pro`, `pro10`, `max` multipliers (`msg_mult`, `min_5h_msg`, `art_mult`, `label`) synced live to `QuotaManager`.
- **No keyword-regex cognitive heuristics:** Semantic decisions (reflection, contextual replies) are handled by AI models from conversation context.
- **Zero bundler constraint:** Plain HTML, modern CSS, and native ES modules served directly by FastAPI.
- **Terminology constraint:** Always refer to the owner as **Embro** (never any alternate personal name).

## Brand Commitments

- **Minimalist spatial discipline (owner-pinned):** Clean modern minimalism; crisp light paper and dark graphite modes toggled in one click (no decorative rainbow theme clutter); zero white text halos/outlines; zero harsh box-in-box borders; generous spacing and legible larger Cyrillic typography; 2-column folder-tab chat cards with compact vertical cube layouts, left-aligned borderless labels, and auto-sizing square numeric inputs with up/down steppers.

## Evidence on Hand

- Live SQLite database and real multi-chat telemetry on Kubik (`data/slavik.db`, 67 tracked dialogs, 9 active chats, real Memory 3.0 records, live turn traces, and Skills Forge drafts).
- Owner's structural wireframe sketch specifying the folder-tab chat card, compact label+value rows, auto-sizing numeric squares with vertical steppers, and vertical toggle columns.

## Product Principles

1. **Direct manipulation over forms:** Numeric limits, reply modes, tier multipliers, and switches should feel like tactile hardware dials packed into a neat cube, never stretched across full-width web forms.
2. **Silence over chrome:** Every color, divider, and pill must encode real operational state; remove decorative borders, badges, and text outlines so real data stands out immediately.
3. **One unified vocabulary:** Classic operational tabs and Memory 3.0 views share one typography scale, surface ramp, and control language.
4. **Honest telemetry:** Show real budgets, live KV-cache hit rates, zero-side-effect recall previews, and exact model statuses with tabular numerals.
