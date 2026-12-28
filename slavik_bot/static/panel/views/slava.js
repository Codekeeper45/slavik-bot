/** Раздел «Слава»: сейчас, арки чатов, эволюция карточек, карта граней. */
import { apiFetch, el, openModalConfirm, toast } from "../api.js?v=355";

const hh = (h) => `${String(((h % 24) + 24) % 24).padStart(2, "0")}:00`;
const surface = (...body) => el("section", { class: "ax-surface" }, ...body);
const head = (title, desc, ...actions) => el("div", { class: "ax-surface-head" },
  el("div", {}, el("h2", { class: "ax-surface-title", text: title }), desc ? el("p", { class: "ax-surface-desc", text: desc }) : null),
  actions.length ? el("div", { class: "ax-row" }, ...actions) : null);
const btn = (text, cls, onclick) => el("button", { type: "button", class: `ax-btn ${cls} sm`, text, onclick });
const line = (text) => el("p", { class: "muted-line", text });
const fmtTime = (ts) => window.fmtTime(ts);

/** Кнопка занята, пока идёт запрос; ошибка показывается один раз и словами сервера. */
async function busy(button, label, fn) {
  const prev = button.textContent;
  button.disabled = true;
  if (label) button.textContent = label;
  try {
    return await fn();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = prev;
  }
}

/* ---------- Сейчас ---------- */

function dayCard(data, refresh) {
  const d = data.day;
  if (!d || !d.blocks.length) return surface(head("День Славика"), line("План на сегодня ещё не собран."));
  const regen = btn("Собрать день заново", "secondary", async () => {
    if (!(await openModalConfirm({ title: "Собрать день заново?", message: "Модель придумает другой план на сегодня. Уже прожитое тоже может поменяться, а в чатах он мог о нём говорить.", confirmText: "Собрать заново", danger: false }))) return;
    await busy(regen, "Собираю…", async () => {
      await apiFetch("/api/v2/living/regenerate", { method: "POST" });
      toast("Новый день собран");
      await refresh();
    });
  });
  const firstFuture = d.blocks.findIndex((b) => b.phase === "future");
  const list = el("ol", { class: "day-line" });
  d.blocks.forEach((b, i) => {
    if (i === firstFuture) list.append(el("li", { class: "day-split" }, el("span", { text: "Дальше по плану. Славик этого ещё не знает" })));
    const inBlock = (h) => h !== null && h >= b.from_hour && h < b.to_hour;
    const events = d.events.filter((e) => inBlock(e.hour)).map((e) => ({ hour: e.hour, phase: e.phase, text: e.detail }));
    if (d.arc?.step && inBlock(Number(d.arc.hour))) events.push({ hour: Number(d.arc.hour), phase: d.arc.phase, text: `Шаг к цели «${d.arc.goal}»: ${d.arc.step}` });
    events.sort((x, y) => x.hour - y.hour);
    list.append(el("li", { class: `day-block ${b.phase}`, "aria-current": b.phase === "current" ? "time" : null },
      el("span", { class: "day-time mono", text: `${hh(b.from_hour)}–${b.to_hour === 24 ? "24:00" : hh(b.to_hour)}` }),
      el("div", { class: "day-body" },
        el("div", { class: "day-act" }, b.activity, b.phase === "current" ? el("span", { class: "ax-badge blue", text: "Сейчас" }) : null),
        el("div", { class: "list-sub", text: [b.mood, b.phase !== "current" ? "" : data.status_label].filter(Boolean).join(" · ") }),
        ...events.map((e) => el("div", { class: `day-event ${e.phase}` }, `${hh(e.hour)} ${e.text}`,
          e.phase === "future" && b.phase === "current" ? el("span", { class: "day-soon", text: "ещё впереди" }) : null)))));
  });
  const loose = d.events.filter((e) => e.hour === null).map((e) => e.detail);
  return surface(
    head("День Славика", [d.weekday, d.vibe && `настрой: ${d.vibe}`].filter(Boolean).join(", "), ...(data.mode === "off" ? [] : [regen])),
    d.is_fallback ? el("p", { class: "note warn", text: "Это запасной план: модель сегодня не собрала настоящий. Можно попробовать ещё раз." }) : null,
    list,
    loose.length ? el("p", { class: "list-sub", text: `Мелочи дня: ${loose.join("; ")}` }) : null,
    d.wants.length ? el("p", { class: "list-sub", text: `Хочет: ${d.wants.join("; ")}` }) : null);
}

function emotionRow(row, refresh) {
  const calm = btn("Успокоить", "ghost", async () => {
    await busy(calm, "", async () => {
      await apiFetch(`/api/emotions/${row.chat_id}/${row.user_id}/reset`, { method: "POST" });
      await refresh();
    });
  });
  return el("div", { class: "list-row top" },
    el("div", { class: "list-main" },
      el("strong", { text: row.user_name }), el("div", { class: "list-sub", text: row.chat_title }),
      ...row.cards.map((c) => {
        const pct = Math.round(Math.max(0, Math.min(1, c.energy)) * 100);
        return el("div", { class: "emo" },
          el("span", { class: "emo-name", text: c.label }),
          el("span", { class: "emo-level", text: c.level_label }),
          el("meter", { min: "0", max: "100", value: String(pct), "aria-label": `Энергия: ${c.label}` }),
          el("span", { class: "tabular", text: `${pct}%` }));
      }),
      row.residue >= 0.05 ? el("div", { class: "list-sub", text: `Осадок от прошлого: ${Math.round(row.residue * 100)}%` }) : null),
    calm);
}

function moodCard(data, refresh) {
  const body = data.mode === "off"
    ? line("Эмоции работают в режимах v35. Режим меняется во вкладке «Характер и коуч».")
    : data.emotions.length
      ? el("div", { class: "plain-list" }, data.emotions.map((r) => emotionRow(r, refresh)))
      : line("Сейчас ровно: никто не разозлил и не растрогал.");
  return surface(head("Что чувствует", data.mode_label), body);
}

const IN_STATE = { ready: "ok", waiting: "warn", blocked: "bad", off: "off" };
function initiativeCell(x) {
  const extra = [
    x.ready_at > Date.now() / 1000 && `не раньше ${fmtTime(x.ready_at)}`,
    x.streak && `без ответа ${x.streak} из ${x.max_streak}`,
    x.last_sent_at && `писал сам ${fmtTime(x.last_sent_at)}`,
  ].filter(Boolean).join(" · ");
  return el("td", { "data-label": "Инициатива" }, el("div", { class: "cell-state" },
    el("span", { class: `state-dot ${IN_STATE[x.state]}` }),
    el("div", {}, el("div", { text: x.label }), extra ? el("div", { class: "list-sub", text: extra }) : null)));
}

function nightCell(label, n) {
  const text = !n.enabled ? "выключено" : n.last_run_at ? fmtTime(n.last_run_at) : "ещё не было";
  return el("td", { "data-label": label }, el("div", { class: "cell-state" },
    el("span", { class: `state-dot ${!n.enabled ? "off" : n.done_today ? "ok" : "warn"}` }), el("span", { class: n.enabled ? "" : "list-sub", text })));
}

function chatsCard(data) {
  if (!data.chats.length) return surface(head("Инициатива и ночная работа"), line("Включённых чатов нет."));
  return surface(
    head("Инициатива и ночная работа", "Зелёная точка: за эти сутки уже сделано. Сутки у Славика начинаются в четыре утра."),
    el("div", { class: "ax-table-wrap", tabindex: "0", role: "region", "aria-label": "Инициатива и ночная работа по чатам" },
      el("table", { class: "ax-table stackable" },
        el("thead", {}, el("tr", {}, ["Чат", "Инициатива", "Сон", "Послемыслие", "Арки", "Уборка памяти"].map((t) => el("th", { text: t })))),
        el("tbody", {}, data.chats.map((c) => el("tr", {},
          el("td", { "data-label": "Чат" }, el("strong", { text: c.title })),
          initiativeCell(c.initiative),
          nightCell("Сон", c.night.dream), nightCell("Послемыслие", c.night.afterthought),
          nightCell("Арки", c.night.arcs), nightCell("Уборка памяти", c.night.consolidation)))))),
    el("p", { class: "list-sub", text: data.auditor.last_run_at ? `Аудитор характера смотрел карточки ${fmtTime(data.auditor.last_run_at)}, ждут решения: ${data.auditor.pending}` : "Аудитор характера ещё не запускался." }));
}

export async function renderNow(host) {
  const refresh = () => renderNow(host);
  if (!host.childElementCount) host.replaceChildren(line("Загружаю…"));
  const data = await apiFetch("/api/v2/slavik_now", { abortKey: "slavik_now" });
  host.replaceChildren(
    el("div", { class: "now-grid" }, dayCard(data, refresh), moodCard(data, refresh)),
    chatsCard(data));
}

/* ---------- Арки ---------- */

const dayLabel = (key) => new Date(`${key}T12:00:00`).toLocaleDateString("ru-RU", { day: "numeric", month: "long", weekday: "short" });
function weekLabel(key) {
  const from = new Date(`${key}T12:00:00`), to = new Date(from);
  to.setDate(to.getDate() + 6);
  const f = (d) => d.toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
  return `${f(from)} – ${f(to)}`;
}

function arcEntry(chatId, level, entry, repaint) {
  const label = level === "week" ? weekLabel(entry.key) : dayLabel(entry.key);
  const box = el("div", { class: "arc" });
  const show = () => box.replaceChildren(
    el("div", { class: "arc-head" }, el("strong", { text: label }),
      entry.folded ? el("span", { class: "ax-badge", text: "вошёл в неделю" }) : null,
      el("span", { class: "ax-spacer" }),
      btn("Изменить", "ghost", edit), btn("Удалить", "ghost danger-text", remove)),
    el("p", { class: "list-text", text: entry.summary || "Без пересказа" }),
    entry.key_details?.length ? el("ul", { class: "arc-details" }, entry.key_details.map((t) => el("li", { text: t }))) : null);
  const edit = () => {
    const id = `arc_${level}_${entry.key}_${chatId}`;
    const sum = el("textarea", { class: "ax-textarea", id, rows: "3" }, entry.summary || "");
    const det = el("textarea", { class: "ax-textarea", id: `${id}_d`, rows: "4" }, (entry.key_details || []).join("\n"));
    const save = btn("Сохранить", "primary", () => busy(save, "", async () => {
      repaint(await apiFetch(`/api/v2/chats/${chatId}/arcs`, {
        method: "PATCH", body: { level, key: entry.key, summary: sum.value, key_details: det.value.split("\n").map((s) => s.trim()).filter(Boolean) },
      }));
      toast("Сохранено");
    }));
    box.replaceChildren(
      el("strong", { text: label }),
      el("div", { class: "ax-field" }, el("label", { class: "ax-label", for: id, text: "Пересказ" }), sum),
      el("div", { class: "ax-field" }, el("label", { class: "ax-label", for: `${id}_d`, text: "Важные детали, каждая с новой строки" }), det),
      el("div", { class: "ax-row" }, save, btn("Отменить", "ghost", show)));
    sum.focus();
  };
  const remove = async (e) => {
    const target = e.currentTarget;
    if (!(await openModalConfirm({ title: "Удалить запись?", message: `${label}. Славик перестанет её вспоминать, ночью она не появится снова.`, confirmText: "Удалить" }))) return;
    await busy(target, "", async () => repaint(await apiFetch(`/api/v2/chats/${chatId}/arcs?level=${level}&key=${encodeURIComponent(entry.key)}`, { method: "DELETE" })));
  };
  show();
  return box;
}

async function mountArcs(host, chatId) {
  const paint = (data) => {
    const group = (title, level, items, empty) => el("div", { class: "arc-group" }, el("h3", { class: "grp", text: title }),
      items.length ? items.map((it) => arcEntry(chatId, level, it, paint)) : line(empty));
    const total = data.days.length + data.weeks.length;
    const wipe = btn("Удалить все арки чата", "ghost danger-text", async () => {
      if (!(await openModalConfirm({ title: "Удалить все арки?", message: `Записей: ${total}. Славик забудет пересказы дней и недель этого чата. Факты о людях останутся.`, confirmText: "Удалить все" }))) return;
      await busy(wipe, "", async () => paint(await apiFetch(`/api/v2/chats/${chatId}/arcs`, { method: "DELETE" })));
    });
    host.replaceChildren(
      group("Недели", "week", data.weeks, "Недели сложатся из дней после понедельника."),
      group("Дни", "day", data.days, "Дней пока нет. Славик пересказывает прошедший день ночью, после четырёх утра."),
      data.in_context ? el("details", {}, el("summary", { text: "Что из этого он читает перед ответом" }), el("pre", { class: "code-pre", text: data.in_context })) : null,
      total ? el("div", { class: "ax-row" }, wipe) : null);
  };
  host.replaceChildren(line("Загружаю арки…"));
  try {
    paint(await apiFetch(`/api/v2/chats/${chatId}/arcs`));
  } catch (e) {
    host.replaceChildren(line(`Арки не загрузились: ${e.message}`));
  }
}

export async function renderArcs(host, { chats }) {
  if (!chats.length) return host.replaceChildren(surface(line("Чатов пока нет.")));
  let saved = "";
  try { saved = sessionStorage.getItem("slavik_arcs_chat") || ""; } catch { /* приватный режим */ }
  const body = el("div", { class: "arcs" });
  const sel = el("select", { class: "ax-select", id: "arcsChat" },
    chats.map((c) => el("option", { value: String(c.chat_id), text: c.title || "Без названия" })));
  if (chats.some((c) => String(c.chat_id) === saved)) sel.value = saved;
  const open = () => {
    try { sessionStorage.setItem("slavik_arcs_chat", sel.value); } catch { /* приватный режим */ }
    return mountArcs(body, Number(sel.value));
  };
  sel.addEventListener("change", open);
  host.replaceChildren(surface(
    head("Арки чата", "Пересказы дней и недель. Из них Славик помнит, что тянется в чате."),
    el("div", { class: "ax-field narrow" }, el("label", { class: "ax-label", for: "arcsChat", text: "Чат" }), sel),
    body));
  await open();
}

export const renderChatMemory = (host, { chatId }) => mountArcs(host, chatId);

/* ---------- Эволюция ---------- */

function proposalCard(p, reload) {
  const isNew = !p.current;
  const box = el("article", { class: "proposal" });
  const side = (title, c, cls) => el("div", { class: `diff-side ${cls}` }, el("h4", { class: "grp", text: title }),
    c ? [el("strong", { text: c.title }), el("p", { class: "list-text", text: c.content }), c.aliases ? el("p", { class: "list-sub", text: `Вспоминает по словам: ${c.aliases}` }) : null]
      : line("Такой карточки не было."));
  const decide = (button, action, done) => busy(button, "", async () => {
    await apiFetch(`/api/v2/evolution_proposals/${p.id}/${action}`, { method: "POST" });
    toast(done);
    await reload();
  });
  const show = () => {
    const ok = btn("Принять", "primary", () => decide(ok, "approve", "Карточка принята"));
    const no = btn("Отклонить", "ghost", () => decide(no, "reject", "Предложение отклонено"));
    box.replaceChildren(
      el("div", { class: "arc-head" }, el("strong", { text: p.title }), el("span", { class: "ax-badge", text: isNew ? "Новая карточка" : "Правка карточки" })),
      p.reason ? el("p", { class: "list-sub", text: `Почему: ${p.reason}` }) : null,
      el("div", { class: "diff" }, side("Было", p.current, "old"), side("Станет", p, "new")),
      el("div", { class: "ax-row" }, ok, btn("Изменить", "secondary", edit), no));
  };
  const edit = () => {
    const field = (key, label, tag, attrs) => {
      const inp = el(tag, { class: tag === "textarea" ? "ax-textarea" : "ax-input", id: `p_${p.id}_${key}`, ...attrs });
      inp.value = p[key] || "";
      return [inp, el("div", { class: "ax-field" }, el("label", { class: "ax-label", for: inp.id, text: label }), inp)];
    };
    const [title, fTitle] = field("title", "Название", "input", { maxlength: "64" });
    const [content, fContent] = field("content", "Текст карточки", "textarea", { rows: "5", maxlength: "480" });
    const [aliases, fAliases] = field("aliases", "По каким словам вспоминать", "input", { maxlength: "160" });
    const save = btn("Сохранить правку", "primary", () => busy(save, "", async () => {
      const r = await apiFetch(`/api/v2/evolution_proposals/${p.id}`, { method: "PATCH", body: { title: title.value, content: content.value, aliases: aliases.value } });
      Object.assign(p, r.proposal);
      toast("Правка сохранена. Осталось принять");
      show();
    }));
    box.replaceChildren(fTitle, fContent, fAliases, el("div", { class: "ax-row" }, save, btn("Отменить", "ghost", show)));
    title.focus();
  };
  show();
  return box;
}

const EVO_KINDS = { view: "Взгляд", habit: "Привычка", community_note: "О сообществе", lesson: "Урок", taste: "Вкус", pet_peeve: "Что бесит", curiosity: "Интерес" };
const SCAN_SKIPS = { no_evolution_rows: "Новых сдвигов в опыте пока нет", llm_unavailable: "Модель сейчас недоступна" };

export async function renderEvolution(host) {
  const reload = () => window.reload("attention"); // очередь решений изменилась: обновит и значки, и этот экран
  const [all, evo] = await Promise.all([apiFetch("/api/v2/evolution_proposals?status="), apiFetch("/api/v2/self_evolution")]);
  const pending = all.items.filter((p) => p.status === "pending").reverse();
  const decided = all.items.filter((p) => p.status !== "pending").reverse();
  const scan = btn("Сканировать", "secondary", () => busy(scan, "Смотрю опыт…", async () => {
    const r = await apiFetch("/api/v2/evolution_proposals/scan", { method: "POST" });
    toast(r.added ? `Новых предложений: ${r.added}` : SCAN_SKIPS[r.skipped] || "Нового для карточек не нашлось", r.added ? "ok" : "neutral");
    if (r.added) await reload();
  }));
  host.replaceChildren(
    surface(
      head("Что изменить в характере", "Ночью аудитор сверяет опыт Славика с его карточками. Без решения Embro ничего не меняется.", scan),
      pending.length ? pending.map((p) => proposalCard(p, reload)) : line("Предложений нет.")),
    surface(
      head("Что Славик заметил в себе", "Сдвиги взглядов, привычек и вкусов из общения и снов"),
      evo.items.length
        ? el("div", { class: "plain-list" }, evo.items.map((r) => el("div", { class: "list-row top" }, el("div", { class: "list-main" },
          el("strong", { text: r.topic || EVO_KINDS[r.category] || "Наблюдение" }),
          el("p", { class: "list-text", text: r.statement }),
          r.prev_statement ? el("p", { class: "list-sub", text: `Раньше: ${r.prev_statement}` }) : null,
          el("div", { class: "list-sub", text: [EVO_KINDS[r.category], r.chat_title, fmtTime(r.updated_at || r.created_at)].filter(Boolean).join(" · ") })))))
        : line("Пока ничего. Записи появляются после ночного сна.")),
    decided.length ? el("details", { class: "ax-surface fold" }, el("summary", {}, el("span", { class: "ax-surface-title", text: "Прошлые решения" })),
      el("div", { class: "plain-list" }, decided.map((p) => el("div", { class: "list-row top" },
        el("div", { class: "list-main" }, el("strong", { text: p.title }), el("p", { class: "list-text", text: p.content })),
        el("span", { class: `ax-badge ${p.status === "approved" ? "green" : ""}`, text: p.status === "approved" ? "Принято" : "Отклонено" }))))) : null);
}

/* ---------- Карта граней ---------- */

export function renderFacetMap(host, { meta }) {
  const info = el("p", { class: "list-sub", role: "status" });
  const chips = meta.facets.map((f) => el("button", { type: "button", class: "chip", "data-fid": f.id, "aria-pressed": "false", title: f.short, text: f.label }));
  let picked = "";
  const paint = () => {
    const ok = meta.pairs[picked] || [];
    chips.forEach((c) => {
      c.setAttribute("aria-pressed", String(c.dataset.fid === picked));
      c.classList.toggle("is-dim", Boolean(picked) && c.dataset.fid !== picked && !ok.includes(c.dataset.fid));
    });
    const f = meta.facets.find((x) => x.id === picked);
    const nsfwTag = f?.nsfw_only ? " (открывается тумблером «Темы 18+»)" : "";
    info.textContent = !f ? "Нажми на грань, чтобы увидеть, с чем она сочетается."
      : `${f.short}${nsfwTag} ${!meta.pairs_enforced ? "В обычном режиме сочетается с любой." : ok.length ? `Сочетается: ${ok.map((id) => meta.facets.find((x) => x.id === id).label).join(", ")}.` : "Работает только одна."}`;
  };
  chips.forEach((c) => c.addEventListener("click", () => { picked = picked === c.dataset.fid ? "" : c.dataset.fid; paint(); }));
  const group = (title, kind) => el("div", { class: "facet-box" }, el("h3", { class: "grp", text: title }),
    el("div", { class: "chip-row" }, chips.filter((_, i) => meta.facets[i].kind === kind)));
  host.replaceChildren(
    head("Грани и сочетания", `В чате можно закрепить до ${meta.limit}. Закрепляются они в карточке чата, в разделе «Живость».`),
    group("Эмоции", "emotion"), group("Характер", "facet"), info);
  paint();
}
