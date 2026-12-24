/** Экраны-модули панели. Каждый модуль скачивается, когда его экран открыли впервые. */
import { abortAllInFlight, apiFetch, el, toast } from "./api.js?v=355";

const V = "?v=355";
const VIEWS = {
  telemetry: {
    sub: "Качество ответов, решения Decision-1, инструменты и расход",
    load: async () => (await import(`./views/telemetry.js${V}`)).renderTelemetry,
  },
  workbench: {
    sub: "Что Славик вспомнит в ответ на вопрос и почему. Проверка ничего не меняет.",
    load: async () => (await import(`./views/workbench.js${V}`)).renderWorkbench,
  },
  participants: {
    sub: "Портреты, факты и отношения. Здесь же человека можно забыть.",
    load: async () => (await import(`./views/participants.js${V}`)).renderParticipants,
  },
  world: {
    sub: "Что Славик знает о самом чате: паспорт, традиции, текущие ситуации и облик персонажей",
    load: async () => (await import(`./views/world.js${V}`)).renderWorld,
  },
  graph: {
    sub: "Как связаны записи памяти. Лишнюю связь можно подавить.",
    load: async () => (await import(`./views/graph.js${V}`)).renderGraph,
  },
  policy: {
    sub: "Режим памяти, ночной сон, общие чаты и резервные копии",
    load: async () => (await import(`./views/policy.js${V}`)).renderPolicy,
  },
  games: {
    sub: "Партии во всех чатах, таймеры и таблица очков",
    load: async () => (await import(`./views/games.js${V}`)).renderGames,
  },
};

/** Экраны разделов «Пульт» и «Слава»: их открывает оболочка в web_ui.html. */
const SHELL_VIEWS = {
  pult: async () => (await import(`./views/pult.js${V}`)).renderPult,
  now: async () => (await import(`./views/slava.js${V}`)).renderNow,
  arcs: async () => (await import(`./views/slava.js${V}`)).renderArcs,
  chat_memory: async () => (await import(`./views/slava.js${V}`)).renderChatMemory,
  evolution: async () => (await import(`./views/slava.js${V}`)).renderEvolution,
  facet_map: async () => (await import(`./views/slava.js${V}`)).renderFacetMap,
};
window.SlavikViews = {
  async render(name, host, opts = {}) {
    return (await SHELL_VIEWS[name]())(host, opts);
  },
};

const state = {
  view: "workbench",
  chatId: 0,
  chats: [],
  mounted: false,
};

function _els() {
  return {
    root: document.getElementById("memViewRoot"),
    chatSel: document.getElementById("memChatSelect"),
    badge: document.getElementById("memPolicyBadge"),
    sub: document.getElementById("memViewSub"),
    refreshBtn: document.getElementById("memRefreshBtn"),
  };
}

function populateChatSelect(chats) {
  const { chatSel } = _els();
  if (!chatSel) return;
  const list = Array.isArray(chats) ? chats : [];
  state.chats = list;
  const sorted = [...list].sort((a, b) => Number(b.enabled || 0) - Number(a.enabled || 0));
  const prevId = Number(state.chatId || 0);
  chatSel.innerHTML = "";
  for (const c of sorted) {
    const opt = document.createElement("option");
    opt.value = String(c.chat_id);
    opt.textContent = `${c.title || (c.chat_id > 0 ? "Личный чат" : "Чат без названия")}${c.enabled ? "" : " (на паузе)"}`;
    chatSel.appendChild(opt);
  }
  if (prevId && sorted.some((c) => Number(c.chat_id) === prevId)) {
    state.chatId = prevId;
  } else if (sorted.length) {
    state.chatId = Number(sorted[0].chat_id);
  } else {
    state.chatId = 0;
  }
  if (state.chatId) chatSel.value = String(state.chatId);
}

async function ensureChatsLoaded() {
  if (state.chats.length) return;
  try {
    const res = await apiFetch("/api/chats?lite=1", { abortKey: "mem_chats" });
    populateChatSelect(res.chats || []);
  } catch (e) {
    if (e.name !== "AbortError") toast(e.message, "danger");
  }
}

async function updatePolicyBadge() {
  const { badge } = _els();
  if (!badge) return;
  if (!state.chatId) {
    badge.textContent = "";
    return;
  }
  try {
    const p = await apiFetch(`/api/v2/policy/${state.chatId}`, { abortKey: "pol_badge" });
    const eff = p.effective || {};
    const mode = { lite: "лёгкая", pro: "полная", ultra: "полная со связями" }[eff.mode || "pro"] || eff.mode;
    badge.textContent = `Память ${mode}, окно ${eff.dialogue_window_size || 50} сообщений`;
  } catch {
    badge.textContent = "";
  }
}

let renderGen = 0;

async function renderActiveView() {
  const { root, sub } = _els();
  if (!root) return;
  const gen = ++renderGen;
  abortAllInFlight(["mem_chats"]);
  const meta = VIEWS[state.view] || VIEWS.workbench;
  if (sub) sub.textContent = meta.sub;
  const stage = el("div", { class: "col", style: "gap:14px" });
  stage.appendChild(el("div", { class: "muted", text: "Загружаю…" }));
  root.replaceChildren(stage);
  await ensureChatsLoaded();
  if (gen !== renderGen) return;
  updatePolicyBadge();
  try {
    const render = await meta.load();
    if (gen !== renderGen) return;
    await render(stage, state);
  } catch (e) {
    if (e.name === "AbortError" || gen !== renderGen) return;
    stage.replaceChildren(el("div", { class: "card err-text", text: `Экран не загрузился: ${e.message}` }));
  }
}

function bindOnce() {
  if (state.mounted) return;
  const { chatSel, refreshBtn } = _els();
  if (chatSel) {
    chatSel.addEventListener("change", () => {
      state.chatId = Number(chatSel.value || 0);
      renderActiveView();
    });
  }
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => renderActiveView());
  }
  state.mounted = true;
}

export const SlavikMemoryUI = {
  views: VIEWS,
  async open(viewKey) {
    bindOnce();
    state.view = VIEWS[viewKey] ? viewKey : "workbench";
    await renderActiveView();
  },
  syncChats(chats) {
    bindOnce();
    populateChatSelect(chats);
    const memTab = document.getElementById("tab-memory");
    if (memTab && memTab.classList.contains("active")) {
      renderActiveView();
    }
  },
  refresh() {
    bindOnce();
    state.chats = [];
    return renderActiveView();
  },
};

window.SlavikMemoryUI = SlavikMemoryUI;
window.dispatchEvent(new CustomEvent("slavik:memory_ui_ready"));
