/** Unified Memory 3.0 Orchestrator embedded natively inside the single Astryx Admin Panel (`/`). */
import { apiFetch, el, toast } from "./api.js";
import { renderWorkbench } from "./views/workbench.js";
import { renderParticipants } from "./views/participants.js";
import { renderWorld } from "./views/world.js";
import { renderGraph } from "./views/graph.js";
import { renderPolicy } from "./views/policy.js";

const VIEWS = {
  workbench: {
    title: "Recall Workbench (System 1 & KV-кэш)",
    sub: "Живой разбор System 1, Eq. 1–4, 50-сообщенного окна и KV-кэша (0 побочных эффектов)",
    render: renderWorkbench,
  },
  participants: {
    title: "Участники 360° (Портреты и факты)",
    sub: "Единая карточка участника: псевдонимы, живой портрет, факты с #msg_id, версии и forget_me",
    render: renderParticipants,
  },
  world: {
    title: "Мир чата, Ситуации и Visual Entities",
    sub: "Культура чата (L3), ситуации с Eq. 3 heat, снимки кэша и эталоны персонажей Ref Engine",
    render: renderWorld,
  },
  graph: {
    title: "Граф связей памяти (Eq. 2)",
    sub: "Интерактивная окрестность ассоциативных связей с просмотром оснований и подавлением шума",
    render: renderGraph,
  },
  policy: {
    title: "Политика памяти, Федерация и Бэкапы",
    sub: "Режимы lite / pro / ultra, межчатовая федерация Eq. 5, джобы обслуживания, экспорт и WAL-бэкапы",
    render: renderPolicy,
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
    opt.textContent = `${c.enabled ? "● " : "○ "}${c.title || c.chat_id} (${c.chat_id})`;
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
    const res = await apiFetch("/api/chats", { abortKey: "mem_chats" });
    populateChatSelect(res.chats || []);
  } catch (e) {
    if (e.name !== "AbortError") toast(e.message, "danger");
  }
}

async function updatePolicyBadge() {
  const { badge } = _els();
  if (!badge) return;
  if (!state.chatId) {
    badge.textContent = "mode: —";
    return;
  }
  try {
    const p = await apiFetch(`/api/v2/policy/${state.chatId}`, { abortKey: "pol_badge" });
    const eff = p.effective || {};
    badge.textContent = `mode: ${eff.mode || "pro"} · win:${eff.dialogue_window_size || 50} · fed:${eff.federation_mode || "auto_overlap"} · graph:${eff.enable_graph ? "ON" : "off"}`;
  } catch {
    badge.textContent = "mode: —";
  }
}

async function renderActiveView() {
  const { root, sub } = _els();
  if (!root) return;
  const meta = VIEWS[state.view] || VIEWS.workbench;
  if (sub) sub.textContent = meta.sub;
  root.innerHTML = "";
  root.appendChild(el("div", { class: "muted", text: "Загрузка..." }));
  await ensureChatsLoaded();
  updatePolicyBadge();
  try {
    await meta.render(root, state);
  } catch (e) {
    if (e.name === "AbortError") return;
    root.innerHTML = "";
    root.appendChild(el("div", { class: "card err-text", text: `Ошибка загрузки экрана: ${e.message}` }));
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
  window.addEventListener("slavik:auth_required", () => {
    const dlg = document.getElementById("loginDialog");
    if (dlg && !dlg.open) dlg.showModal();
  });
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
    return renderActiveView();
  },
};

window.SlavikMemoryUI = SlavikMemoryUI;
window.dispatchEvent(new CustomEvent("slavik:memory_ui_ready"));
