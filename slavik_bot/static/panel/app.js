/** Slavik Control Panel 2.0 — ES Module Router & State Orchestrator. */
import { apiFetch, el, toast } from "./api.js";
import { renderWorkbench } from "./views/workbench.js";
import { renderParticipants } from "./views/participants.js";
import { renderWorld } from "./views/world.js";
import { renderGraph } from "./views/graph.js";
import { renderPolicy } from "./views/policy.js";

const VIEWS = {
  workbench: {
    title: "1. Recall Workbench",
    sub: "Живой разбор System 1, Eq. 1/2/3/4, KV-кэша и отрендеренного промпта (0 побочных эффектов)",
    render: renderWorkbench,
  },
  participants: {
    title: "2. Participants 360°",
    sub: "Единая карточка каждого участника: псевдонимы, портрет, факты с #msg_id, версии и forget_me",
    render: renderParticipants,
  },
  world: {
    title: "3. Chat World, L2 Situations & Visual Entities",
    sub: "Культура чата (L3), развивающиеся ситуации с Eq. 3 heat, снимки кэша и эталоны персонажей (community_oc / public_canon)",
    render: renderWorld,
  },
  graph: {
    title: "4. Associative Graph Explorer",
    sub: "Интерактивная окрестность связей Eq. 2 с просмотром оснований и постоянным подавлением ложных рёбер",
    render: renderGraph,
  },
  policy: {
    title: "5. Policy & Engine Controls",
    sub: "Режимы lite / pro / ultra, наследование политик, бюджеты слоёв, джобы Reflect/Defrag/Migrate, экспорт и бэкап",
    render: renderPolicy,
  },
};

const state = {
  view: "workbench",
  chatId: 0,
  chats: [],
};

const viewRoot = document.getElementById("viewRoot");
const chatSel = document.getElementById("globalChatSelect");
const policyBadge = document.getElementById("policyBadge");
const loginOverlay = document.getElementById("loginOverlay");

window.addEventListener("slavik:auth_required", () => {
  loginOverlay.classList.remove("hidden");
});

document.getElementById("loginBtn").addEventListener("click", async () => {
  const tok = document.getElementById("loginToken").value.trim();
  const errEl = document.getElementById("loginErr");
  errEl.textContent = "";
  try {
    await apiFetch("/api/login", { method: "POST", body: { token: tok } });
    loginOverlay.classList.add("hidden");
    await bootstrap();
  } catch (e) {
    errEl.textContent = e.message;
  }
});

document.getElementById("navMenu").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-view]");
  if (!btn) return;
  state.view = btn.dataset.view;
  for (const b of document.querySelectorAll(".nav-btn")) {
    b.classList.toggle("active", b.dataset.view === state.view);
  }
  renderActiveView();
});

chatSel.addEventListener("change", () => {
  state.chatId = Number(chatSel.value || 0);
  renderActiveView();
});

document.getElementById("refreshViewBtn").addEventListener("click", () => renderActiveView());

async function updatePolicyBadge() {
  if (!state.chatId) {
    policyBadge.textContent = "mode: —";
    return;
  }
  try {
    const p = await apiFetch(`/api/v2/policy/${state.chatId}`, { abortKey: "pol_badge" });
    const eff = p.effective || {};
    policyBadge.textContent = `mode: ${eff.mode || "pro"} · win:${eff.dialogue_window_size || 50} · fed:${eff.federation_mode || "auto_overlap"} · graph:${eff.enable_graph ? "ON" : "off"}`;
  } catch {
    policyBadge.textContent = "mode: —";
  }
}

async function renderActiveView() {
  const meta = VIEWS[state.view] || VIEWS.workbench;
  document.getElementById("viewTitle").textContent = meta.title;
  document.getElementById("viewSub").textContent = meta.sub;
  viewRoot.innerHTML = "";
  viewRoot.appendChild(el("div", { class: "muted", text: "Загрузка..." }));
  updatePolicyBadge();
  try {
    await meta.render(viewRoot, state);
  } catch (e) {
    if (e.name === "AbortError") return;
    viewRoot.innerHTML = "";
    viewRoot.appendChild(el("div", { class: "card err-text", text: `Ошибка загрузки экрана: ${e.message}` }));
  }
}

async function bootstrap() {
  try {
    const res = await apiFetch("/api/chats");
    state.chats = res.chats || [];
    chatSel.innerHTML = "";
    const sorted = [...state.chats].sort((a, b) => Number(b.enabled || 0) - Number(a.enabled || 0));
    for (const c of sorted) {
      const opt = document.createElement("option");
      opt.value = String(c.chat_id);
      opt.textContent = `${c.enabled ? "● " : "○ "}${c.title || c.chat_id} (${c.chat_id})`;
      chatSel.appendChild(opt);
    }
    if (sorted.length) {
      state.chatId = Number(sorted[0].chat_id);
      chatSel.value = String(state.chatId);
    }
    await renderActiveView();
  } catch (e) {
    toast(e.message, "danger");
  }
}

bootstrap();
