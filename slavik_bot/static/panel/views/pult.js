/** Пульт: что ждёт Embro, жива ли система, сколько потрачено. Работает на двух лёгких ответах: статус и очередь. */
import { el } from "../api.js?v=355";

const nf = (n, digits = 0) => Number(n || 0).toLocaleString("ru-RU", { maximumFractionDigits: digits });
const go = (tab) => () => window.openTab(tab);

const ACTIONS = {
  auth: "Войти", providers: "Проверить", evolution: "Разобрать", skills: "Посмотреть", stickers: "Открыть", dash: "Показать ниже",
};

function kpi(label, value, sub) {
  return el("div", { class: "ax-kpi-cell" },
    el("div", { class: "ax-kpi-label", text: label }),
    el("div", { class: "ax-kpi-value", text: value }),
    el("div", { class: "ax-kpi-sub", text: sub }));
}

function uptime(sec) {
  const m = Math.floor((sec || 0) / 60), h = Math.floor(m / 60);
  return h >= 48 ? `${Math.floor(h / 24)} дн` : h ? `${h} ч ${m % 60} мин` : `${m} мин`;
}

function queue(at) {
  if (!at.items.length) return el("p", { class: "muted-line", text: "Ничего не ждёт: предложения разобраны, медиа описаны." });
  return el("div", { class: "plain-list" }, at.items.map((it) =>
    el("div", { class: "list-row" },
      el("span", { class: `queue-count ${it.level}`, text: nf(it.count) }),
      el("div", { class: "list-main" }, el("strong", { text: it.title }), el("div", { class: "list-sub", text: it.detail })),
      el("button", {
        type: "button", class: `ax-btn ${it.level === "action" || it.level === "danger" ? "primary" : "secondary"} sm`, text: ACTIONS[it.target] || "Открыть",
        onclick: it.target === "dash" ? () => document.getElementById("pultAgenda")?.scrollIntoView({ block: "center" }) : go(it.target),
      }))));
}

function health(st, at) {
  const tts = st.tts_status || {}, bad = at.health.status !== "ok";
  const errs = Number(at.health.llm_errors_1h || 0);
  const row = (ok, name, text) => el("div", { class: "state-row" },
    el("span", { class: `state-dot ${ok}` }), el("span", { class: "state-name", text: name }), el("span", { class: "state-text", text }));
  return el("div", { class: "state-list" },
    row(st.tg_authorized ? "ok" : "bad", "Telegram", st.tg_authorized ? "на связи" : "нет входа"),
    row(bad ? "bad" : errs ? "warn" : "ok", "Модели", errs ? `ошибок за час: ${errs}` : bad ? "сбоят подряд" : "отвечают"),
    row(tts.fish_available ? "ok" : "warn", "Озвучка", tts.fish_available ? "Fish Audio" : "работает запасная"),
    row(st.browser_available ? "ok" : "off", "Браузер", st.browser_available ? "подключён" : "отключён"),
    row("ok", "Песочницы", (st.sandbox_sessions || []).filter((s) => s.alive).length ? `работают: ${st.sandbox_sessions.filter((s) => s.alive).length}` : "спят"));
}

const AGENDA = { pending: "Ждёт", sending: "Отправляется", sent: "Отправлено", cancelled: "Отменено", failed: "Не вышло", expired: "Просрочено" };
function agenda(items) {
  if (!items.length) return el("p", { class: "muted-line", text: "Славик никому ничего не обещал напомнить." });
  return el("div", { class: "plain-list" }, items.slice(0, 8).map((a) => {
    const open = a.status === "pending";
    return el("div", { class: `list-row ${open ? "" : "is-past"}` },
      el("div", { class: "list-main" },
        el("strong", { text: a.target_user || "Чат" }), ` ${a.about || ""}`,
        el("div", { class: "list-sub", text: `${AGENDA[a.status] || a.status} · ${window.fmtTime(a.ping_at)}` })),
      open ? el("button", { type: "button", class: "ax-btn ghost sm", text: "Отменить", onclick: () => window.cancelAgenda(a.id) }) : null);
  }));
}

function alerts(items) {
  if (!items.length) return el("p", { class: "muted-line", text: "За сутки ошибок не было." });
  return el("div", { class: "plain-list" }, items.map((a) =>
    el("div", { class: "list-row top" },
      el("div", { class: "list-main" },
        el("div", { class: "wrap-any", text: a.text }),
        el("div", { class: "list-sub" }, el("span", { class: "mono", text: window.shortModelLabel(a.model) || a.kind }), ` · ${window.fmtTime(a.ts)}${a.count > 1 ? ` · повторов ${nf(a.count)}` : ""}`)))));
}

const card = (title, action, ...body) => el("section", { class: "ax-surface" },
  el("div", { class: "ax-surface-head" }, el("h2", { class: "ax-surface-title", text: title }), action), ...body);
const link = (text, tab) => el("button", { type: "button", class: "ax-btn ghost sm", text, onclick: go(tab) });

export function renderPult(host, { status: st, attention: at }) {
  const s = st.stats || {}, spend = at.spend_24h || {};
  const waiting = card("Ждёт решения", null, queue(at));
  host.replaceChildren(
    el("div", { class: "pult-grid" },
      waiting,
      card("Состояние", link("Провайдеры", "providers"), health(st, at))),
    el("div", { class: "ax-kpi-strip" },
      kpi("Потрачено за сутки", `${nf(spend.rub, 2)} ₽`, `${nf(spend.calls)} вызовов моделей`),
      kpi("Ответов за сутки", nf(s.replies_24h), `в среднем за ${window.fmtMs(s.avg_latency_ms_24h)}`),
      kpi("Взято из кэша", `${nf(s.cache_hit_pct, 1)}%`, `${nf(s.cached_tokens_24h)} из ${nf(s.prompt_tokens_24h)} токенов`),
      kpi("Включённых чатов", nf(s.enabled_chats), `записей памяти: ${nf(s.memory_items_count)}`),
      kpi("Работает без перерыва", uptime(st.uptime_sec), window.shortModelLabel(st.settings?.chat_model || st.default_chat_model)),
      kpi("Готово к отправке", nf(s.stickers_count), `стикеров, карточек лора: ${nf(s.lore_count)}`)),
    el("div", { class: "ax-grid-2 wide" },
      card("Ошибки за сутки", link("Весь журнал", "journal"), alerts(at.alerts)),
      el("div", { id: "pultAgenda" }, card("Напоминания", null, agenda(st.agenda || [])))));
}
