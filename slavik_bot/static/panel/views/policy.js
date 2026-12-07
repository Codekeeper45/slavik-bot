/** Screen 5: Policy & Engine Controls (Dirty-Only Inheritance Patch, Reset, Dreams, Federation, Jobs, Backups). */
import { apiFetch, el, makeNumRow, makeSwitchRow, openModalConfirm, toast, wrapResponsiveTable } from "../api.js?v=109";

function downloadText(filename, content, mime = "application/json") {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const NUM_SPECS = [
  { key: "alpha", label: "Eq. 1 alpha (FDR)", min: 0.001, max: 0.5, step: 0.005, decimals: 3 },
  { key: "system1_deadline_ms", label: "System 1 deadline", min: 50, max: 5000, step: 50, unit: "ms" },
  { key: "snapshot_interval_hours", label: "Snapshot interval", min: 1, max: 168, step: 1, unit: "ч" },
  { key: "l1_char_budget", label: "L1 Facts budget", min: 200, max: 8000, step: 100, unit: "ch" },
  { key: "l2_char_budget", label: "L2 Situations budget", min: 200, max: 6000, step: 100, unit: "ch" },
  { key: "l2_index_char_budget", label: "L2 Index budget", min: 100, max: 4000, step: 100, unit: "ch" },
  { key: "open_loops_char_budget", label: "Open Loops budget", min: 100, max: 4000, step: 100, unit: "ch" },
  { key: "l3_portrait_char_budget", label: "L3 Portraits budget", min: 200, max: 8000, step: 100, unit: "ch" },
  { key: "l3_culture_char_budget", label: "L3 Culture budget", min: 200, max: 6000, step: 100, unit: "ch" },
  { key: "dialogue_window_size", label: "Dialogue Window", min: 10, max: 150, step: 5, unit: "сообщ" },
  { key: "dialogue_window_stride", label: "Window Stride", min: 1, max: 50, step: 1 },
  { key: "dialogue_window_char_budget", label: "Window Char Budget", min: 2000, max: 32000, step: 500, unit: "ch" },
  { key: "federation_min_shared", label: "Min общих людей", min: 1, max: 50, step: 1 },
  { key: "federation_min_overlap", label: "Min Overlap", min: 0.05, max: 1, step: 0.05, decimals: 2 },
  { key: "federation_min_jaccard", label: "Min Jaccard", min: 0.05, max: 1, step: 0.05, decimals: 2 },
  { key: "federation_window_days", label: "Окно федерации", min: 7, max: 365, step: 5, unit: "д" },
  { key: "federation_min_active_each", label: "Min активных/чат", min: 1, max: 50, step: 1 },
  { key: "federation_max_peers", label: "Max пиров чата", min: 1, max: 20, step: 1 },
];

export async function renderPolicy(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  let editGlobal = Boolean(state.policyEditGlobal);
  const scopeId = editGlobal ? 0 : (cid || 0);

  const scopeToggle = el("div", { class: "seg-group", role: "tablist", "aria-label": "Область политики" },
    el("button", {
      type: "button",
      class: `seg-btn ${!editGlobal ? "active" : ""}`,
      "aria-selected": String(!editGlobal),
      text: cid ? `Политика чата (${cid})` : "Чат не выбран",
      onclick: () => {
        if (!cid) return;
        state.policyEditGlobal = false;
        renderPolicy(root, state);
      },
    }),
    el("button", {
      type: "button",
      class: `seg-btn ${editGlobal ? "active" : ""}`,
      "aria-selected": String(editGlobal),
      text: "Глобальные дефолты (scope=0)",
      onclick: () => {
        state.policyEditGlobal = true;
        renderPolicy(root, state);
      },
    }),
  );

  const polData = await apiFetch(`/api/v2/policy/${scopeId}`, { abortKey: "pol_load" });
  const eff = polData.effective || {};
  const src = polData.sources || {};
  const hasChatOverrides = scopeId !== 0 && Object.values(src).some((s) => s === "chat");

  function srcBadge(key) {
    const s = src[key] || "default";
    const sCls = s === "default" ? "" : s === "global" ? "accent" : "ok";
    return el("span", { class: `badge ${sCls} mono`, style: "font-size:10px", text: s });
  }

  const origMode = (eff.mode && eff.mode !== "legacy") ? eff.mode : "pro";
  const modeSel = el("select", { class: "sel" },
    el("option", { value: "lite", text: "lite (минимальная: FTS + портреты)" }),
    el("option", { value: "pro", text: "pro (L0–L3 + Eq.1/3/4, рекомендуемый)" }),
    el("option", { value: "ultra", text: "ultra (Eq.2 граф + Pure-NumPy dense по умолч.)" }),
  );
  modeSel.value = origMode;

  const origFedMode = eff.federation_mode || "auto_overlap";
  const fedModeSel = el("select", { class: "sel" },
    el("option", { value: "auto_overlap", text: "auto_overlap (автообъединение по общим участникам)" }),
    el("option", { value: "manual_only", text: "manual_only (только ручные связи админа)" }),
    el("option", { value: "isolated", text: "isolated (полная изоляция чата)" }),
  );
  fedModeSel.value = origFedMode;

  const numRows = {};
  const numInputs = {};
  const origNums = {};
  for (const sp of NUM_SPECS) {
    const val = eff[sp.key];
    origNums[sp.key] = Number(val);
    const { row, input } = makeNumRow(sp.label, {
      value: val ?? "",
      min: sp.min,
      max: sp.max,
      step: sp.step,
      decimals: sp.decimals || 0,
      unit: sp.unit || "",
      badge: srcBadge(sp.key),
    });
    numRows[sp.key] = row;
    numInputs[sp.key] = input;
  }

  const origGraph = Boolean(eff.enable_graph);
  const origDense = Boolean(eff.enable_local_dense);
  const { row: graphRow, input: graphChk } = makeSwitchRow("Eq. 2 Associative Graph", origGraph, {
    badge: srcBadge("enable_graph"),
    hint: "Ассоциативные переходы (можно переопределить даже в ultra)",
  });
  const { row: denseRow, input: denseChk } = makeSwitchRow("Pure-NumPy Local Dense", origDense, {
    badge: srcBadge("enable_local_dense"),
    hint: "Локальный dense-поиск поверх токенов",
  });

  const savePolBtn = el("button", { class: "btn primary sm", text: `Сохранить изменения (scope=${scopeId})` });
  savePolBtn.addEventListener("click", async () => {
    const patch = {};
    const modeChanged = modeSel.value !== origMode;
    if (fedModeSel.value !== origFedMode) patch.federation_mode = fedModeSel.value;
    if (Boolean(graphChk.checked) !== origGraph) patch.enable_graph = Boolean(graphChk.checked);
    if (Boolean(denseChk.checked) !== origDense) patch.enable_local_dense = Boolean(denseChk.checked);
    for (const sp of NUM_SPECS) {
      const nv = Number(numInputs[sp.key].value);
      if (Number.isFinite(nv) && nv !== origNums[sp.key]) {
        patch[sp.key] = nv;
      }
    }
    if (!modeChanged && !Object.keys(patch).length) {
      toast("Нет изменённых полей — наследование сохранено", "warn");
      return;
    }
    try {
      await apiFetch(`/api/v2/policy/${scopeId}`, {
        method: "PATCH",
        body: {
          mode: modeChanged ? modeSel.value : null,
          patch: Object.keys(patch).length ? patch : null,
        },
      });
      toast(`Политика scope=${scopeId} обновлена (${Object.keys(patch).length + (modeChanged ? 1 : 0)} изм.)`, "ok");
      renderPolicy(root, state);
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const resetPolBtn = hasChatOverrides
    ? el("button", {
        type: "button",
        class: "btn danger sm",
        text: "Сбросить к глобальным",
        onclick: async () => {
          const ok = await openModalConfirm({
            title: "Сбросить политику чата?",
            message: `Удалить локальные переопределения для чата ${scopeId} и наследовать глобальные настройки (scope=0)?`,
            confirmText: "Сбросить",
            danger: true,
          });
          if (!ok) return;
          try {
            await apiFetch(`/api/v2/policy/${scopeId}`, { method: "DELETE" });
            toast(`Политика чата ${scopeId} сброшена к глобальной`, "ok");
            renderPolicy(root, state);
          } catch (e) {
            toast(e.message, "danger");
          }
        },
      })
    : null;

  function selWrap(label, key, ctrl) {
    return el("div", {},
      el("div", { class: "row", style: "justify-content:space-between; margin-bottom:5px" },
        el("span", { class: "lbl", style: "margin:0", text: label }),
        srcBadge(key),
      ),
      ctrl,
    );
  }

  root.appendChild(
    el("div", { class: "card col", style: "gap:14px" },
      el("div", { class: "card-head" },
        scopeToggle,
        el("div", { class: "row" }, resetPolBtn, savePolBtn),
      ),
      el("div", { class: "muted", style: "font-size:12.5px", text: "Сохраняются только изменённые вами поля — нетронутые продолжают автоматически наследовать глобальную политику." }),
      el("div", { class: "grid-2" },
        selWrap("Режим памяти (mode)", "mode", modeSel),
        selWrap("Межчатовая федерация", "federation_mode", fedModeSel),
      ),
      el("div", { class: "grid-3" },
        numRows.alpha,
        numRows.system1_deadline_ms,
        numRows.snapshot_interval_hours,
        numRows.l1_char_budget,
        numRows.l2_char_budget,
        numRows.l2_index_char_budget,
        numRows.open_loops_char_budget,
        numRows.l3_portrait_char_budget,
        numRows.l3_culture_char_budget,
        numRows.dialogue_window_size,
        numRows.dialogue_window_stride,
        numRows.dialogue_window_char_budget,
        numRows.federation_min_shared,
        numRows.federation_min_overlap,
        numRows.federation_min_jaccard,
        numRows.federation_window_days,
        numRows.federation_min_active_each,
        numRows.federation_max_peers,
      ),
      el("div", { class: "grid-2" }, graphRow, denseRow),
    ),
  );

  // --- Nightly Dream Logs & Trigger (v10.7) ---
  const dreamCard = el("div", { class: "card col", style: "gap:10px" });
  const dreamOut = el("div", { class: "code-box hidden" });
  const dreamListHost = el("div");
  const dryDreamBtn = el("button", {
    type: "button",
    class: "btn sm",
    text: "Dry-run Сна",
    onclick: async () => {
      if (!cid) return toast("Выбери чат вверху", "warn");
      dryDreamBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/v2/dreams/${cid}/run?dry_run=1`, { method: "POST" });
        dreamOut.classList.remove("hidden");
        dreamOut.textContent = JSON.stringify(res, null, 2);
        toast("Dry-run Ночного Сна выполнен (без записи)", "ok");
      } catch (e) {
        toast(e.message, "danger");
      } finally {
        dryDreamBtn.disabled = false;
      }
    },
  });
  const realDreamBtn = el("button", {
    type: "button",
    class: "btn primary sm",
    text: "Запустить Сон",
    onclick: async () => {
      if (!cid) return toast("Выбери чат вверху", "warn");
      const ok = await openModalConfirm({
        title: "Запустить Ночной Сон сейчас?",
        message: `Запустить реальный цикл консолидации (Dream) для чата ${cid}? Обновит портреты/связи и запишет dream_log.`,
        confirmText: "Запустить",
        danger: false,
      });
      if (!ok) return;
      realDreamBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/v2/dreams/${cid}/run?dry_run=0`, { method: "POST" });
        dreamOut.classList.remove("hidden");
        dreamOut.textContent = JSON.stringify(res, null, 2);
        toast("Ночной Сон завершён", "ok");
        loadDreamLogs();
      } catch (e) {
        toast(e.message, "danger");
      } finally {
        realDreamBtn.disabled = false;
      }
    },
  });
  dreamCard.append(
    el("div", { class: "card-head" },
      el("div", {},
        el("h3", { class: "card-title", style: "margin:0", text: "Ночной Сон памяти (Dream logs)" }),
        el("div", { class: "muted", text: "История ночной консолидации, инсайтов и ручной dry-run для выбранного чата" }),
      ),
      el("div", { class: "row" }, dryDreamBtn, realDreamBtn),
    ),
    dreamOut,
    dreamListHost,
  );
  root.appendChild(dreamCard);

  async function loadDreamLogs() {
    dreamListHost.innerHTML = "";
    try {
      const qs = cid ? `?chat_id=${cid}&limit=12` : "?limit=12";
      const res = await apiFetch(`/api/v2/dreams${qs}`, { abortKey: "pol_dreams" });
      const dreams = res.dreams || [];
      if (!dreams.length) {
        dreamListHost.appendChild(el("div", { class: "muted", text: "Записей Ночного Сна пока нет." }));
        return;
      }
      const list = el("div", { class: "item-list" });
      for (const d of dreams) {
        const dt = d.created_at ? new Date(Number(d.created_at) * 1000).toLocaleString("ru-RU") : "—";
        const insights = Array.isArray(d.insights) ? d.insights : [];
        const mutations = Array.isArray(d.mutations) ? d.mutations : [];
        list.appendChild(
          el("details", { class: "list-item" },
            el("summary", { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap" },
              el("span", { class: "row" },
                el("span", { class: "mono muted", text: dt }),
                el("span", { class: "badge accent mono", text: `chat:${d.chat_id}` }),
                el("span", { class: "badge ok tabular", text: `инсайтов: ${insights.length} · мутаций: ${mutations.length}` }),
              ),
              el("span", { class: "muted", style: "font-size:12.5px", text: String(d.summary || insights[0] || "—").slice(0, 96) }),
            ),
            el("pre", { class: "code-box", style: "margin-top:8px; max-height:240px", text: JSON.stringify(d, null, 2) }),
          ),
        );
      }
      dreamListHost.appendChild(list);
    } catch (e) {
      if (e.name !== "AbortError") dreamListHost.appendChild(el("div", { class: "err-text", text: e.message }));
    }
  }

  // --- Cross-Chat Federation Matrix ---
  const fedCard = el("div", { class: "card col", style: "gap:10px" });
  const fedBody = el("div");
  const recompBtn = el("button", {
    class: "btn primary sm",
    text: "Пересчитать пересечения участников",
    onclick: async () => {
      try {
        const r = await apiFetch("/api/v2/federation/recompute", { method: "POST" });
        toast(`Федерация пересчитана: чатов ${r.chats_scanned}, авто-связей ${r.auto_qualified}`);
        loadFederationMatrix();
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });
  fedCard.appendChild(
    el("div", { class: "card-head" },
      el("div", {},
        el("h3", { class: "card-title", text: "Межчатовая федерация памяти (Eq. 5 Overlap Gate)" }),
        el("div", { class: "muted", text: "ЛС (DM) и isolated-чаты никогда не объединяются. 1-hop без транзитивных утечек." }),
      ),
      recompBtn,
    ),
  );
  fedCard.appendChild(fedBody);
  root.appendChild(fedCard);

  async function loadFederationMatrix() {
    fedBody.innerHTML = "";
    if (!cid) {
      fedBody.appendChild(el("div", { class: "muted", text: "Выбери групповой чат слева." }));
      return;
    }
    try {
      const fd = await apiFetch(`/api/v2/chats/${cid}/federation`, { abortKey: "pol_fed" });
      if (fd.is_dm) {
        fedBody.appendChild(el("div", { class: "badge warn", text: "Личные сообщения (DM) всегда строго изолированы от межчатовой памяти." }));
        return;
      }
      const cands = fd.candidates || [];
      fedBody.appendChild(
        el("div", { class: "muted mono", style: "margin-bottom:8px", text: `Режим чата: ${fd.federation_mode} · активных участников (60д): ${fd.active_humans_self} · активных пиров: ${(fd.active_peers || []).length}` }),
      );
      if (!cands.length) {
        fedBody.appendChild(el("div", { class: "muted", text: "Других групповых чатов пока нет." }));
        return;
      }
      const tbody = el("tbody");
      for (const c of cands) {
        const setLink = async (status) => {
          try {
            await apiFetch("/api/v2/federation/links", {
              method: "POST",
              body: { chat_a: cid, chat_b: c.chat_id, status },
            });
            toast(`Связь с «${c.title}» → ${status}`);
            loadFederationMatrix();
          } catch (e) {
            toast(e.message, "danger");
          }
        };
        const stBadge = c.effective_federated
          ? el("span", { class: "badge ok", text: `FEDERATED (${c.link_status})` })
          : c.link_status === "blocked"
            ? el("span", { class: "badge danger", text: "BLOCKED" })
            : el("span", { class: "badge", text: c.auto_reason || "isolated" });
        tbody.appendChild(
          el("tr", {},
            el("td", {}, el("strong", { text: c.title }), el("div", { class: "mono muted", text: `${c.chat_id} · ${c.peer_mode}` })),
            el("td", { class: "tabular mono", text: `${c.shared_users} / min(${c.active_humans_self},${c.active_humans_peer})` }),
            el("td", { class: "tabular mono", text: `${Math.round((c.overlap_ratio || 0) * 100)}% / J=${Number(c.jaccard || 0).toFixed(2)}` }),
            el("td", {}, stBadge),
            el("td", {},
              el("div", { class: "row" },
                el("button", { class: "btn sm", text: "Связать", onclick: () => setLink("linked") }),
                el("button", { class: "btn sm", text: "Авто", onclick: () => setLink("auto") }),
                el("button", { class: "btn danger sm", text: "Блок", onclick: () => setLink("blocked") }),
              ),
            ),
          ),
        );
      }
      const fedTbl = el("table", { class: "tbl" },
        el("thead", {}, el("tr", {},
          el("th", { text: "Соседний чат" }),
          el("th", { text: "Общие люди" }),
          el("th", { text: "Overlap / Jaccard" }),
          el("th", { text: "Статус" }),
          el("th", { text: "Управление" }),
        )),
        tbody,
      );
      fedBody.appendChild(wrapResponsiveTable(fedTbl, "Межчатовая федерация"));
    } catch (e) {
      if (e.name !== "AbortError") fedBody.appendChild(el("div", { class: "err-text", text: e.message }));
    }
  }

  // --- Jobs & Maintenance ---
  const jobsOut = el("div", { class: "code-box hidden" });
  const jobBtns = [
    ["consolidate_system2", "System 2 Consolidate & Dedup"],
    ["publish_snapshot", "Publish World Snapshot"],
    ["recompute_federation", "Recompute Cross-Chat Federation"],
    ["defrag_plan", "Defrag Plan (Dry-Run)"],
    ["reindex_fts", "Reindex FTS5 v3"],
  ].map(([jtype, lbl]) =>
    el("button", {
      class: "btn sm",
      text: lbl,
      onclick: async () => {
        if (!cid) return toast("Выбери чат слева", "warn");
        try {
          const r = await apiFetch("/api/v2/jobs", { method: "POST", body: { chat_id: cid, job_type: jtype } });
          toast(`Job ${jtype}: ${r.status}`);
          jobsOut.classList.remove("hidden");
          jobsOut.textContent = JSON.stringify(r, null, 2);
          loadJobsTable();
        } catch (e) {
          toast(e.message, "danger");
        }
      },
    }),
  );

  const jobsTblHost = el("div");
  async function loadJobsTable() {
    jobsTblHost.innerHTML = "";
    try {
      const jr = await apiFetch("/api/v2/jobs?limit=15", { abortKey: "pol_jobs" });
      const jobs = jr.jobs || [];
      if (!jobs.length) {
        jobsTblHost.appendChild(el("div", { class: "muted", text: "История джобов пока пуста." }));
        return;
      }
      const tbody = el("tbody");
      for (const j of jobs) {
        const stCls = j.status === "completed" ? "ok" : j.status === "failed" ? "danger" : "warn";
        tbody.appendChild(
          el("tr", {},
            el("td", { class: "mono", text: j.id }),
            el("td", { class: "mono", text: j.job_type }),
            el("td", { class: "mono tabular", text: String(j.chat_id) }),
            el("td", {}, el("span", { class: `badge ${stCls}`, text: j.status })),
            el("td", { class: "mono muted", text: JSON.stringify(j.result || {}).slice(0, 120) }),
          ),
        );
      }
      const jTbl = el("table", { class: "tbl" },
        el("thead", {}, el("tr", {},
          el("th", { text: "Job ID" }),
          el("th", { text: "Тип" }),
          el("th", { text: "Chat" }),
          el("th", { text: "Статус" }),
          el("th", { text: "Результат" }),
        )),
        tbody,
      );
      jobsTblHost.appendChild(wrapResponsiveTable(jTbl, "Задачи обслуживания"));
    } catch (e) {
      if (e.name !== "AbortError") jobsTblHost.appendChild(el("div", { class: "err-text", text: e.message }));
    }
  }

  root.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("h3", { class: "card-title", text: "Движок обслуживания (Jobs)" }),
      el("div", { class: "row" }, ...jobBtns),
      jobsOut,
      jobsTblHost,
    ),
  );

  // --- Exports & Online WAL Backup ---
  const utilOut = el("div", { class: "code-box hidden" });
  const expJsonBtn = el("button", {
    class: "btn sm",
    text: "Экспорт чата (JSON)",
    onclick: async () => {
      if (!cid) return toast("Выбери чат", "warn");
      try {
        const res = await apiFetch("/api/v2/exports", { method: "POST", body: { chat_id: cid, format: "json" } });
        const txt = JSON.stringify(res, null, 2);
        utilOut.classList.remove("hidden");
        utilOut.textContent = txt.slice(0, 4000);
        downloadText(`slavik_memory_${cid}.json`, txt, "application/json");
        toast("JSON-экспорт готов");
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });
  const expMdBtn = el("button", {
    class: "btn sm",
    text: "Экспорт чата (Markdown)",
    onclick: async () => {
      if (!cid) return toast("Выбери чат", "warn");
      try {
        const res = await apiFetch("/api/v2/exports", { method: "POST", body: { chat_id: cid, format: "markdown" } });
        const txt = res.content || "";
        utilOut.classList.remove("hidden");
        utilOut.textContent = txt.slice(0, 4000);
        downloadText(`slavik_memory_${cid}.md`, txt, "text/markdown");
        toast("Markdown-экспорт готов");
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });
  const bakBtn = el("button", {
    class: "btn primary sm",
    text: "Создать WAL-бэкап + PRAGMA integrity_check",
    onclick: async () => {
      try {
        const res = await apiFetch("/api/v2/backups", { method: "POST" });
        utilOut.classList.remove("hidden");
        utilOut.textContent = JSON.stringify(res, null, 2);
        toast(`Бэкап создан: integrity=${res.integrity_check}`);
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });

  root.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("h3", { class: "card-title", text: "Экспорт памяти & Верифицированный Online WAL Backup" }),
      el("div", { class: "row" }, expJsonBtn, expMdBtn, bakBtn),
      utilOut,
    ),
  );

  // --- Chat Artifacts (artifact_versions) ---
  const artCard = el("div", { class: "card col", style: "gap:8px" },
    el("h3", { class: "card-title", text: "Сохранённые артефакты чата (artifact_versions)" }),
  );
  if (cid) {
    try {
      const ar = await apiFetch(`/api/v2/chats/${cid}/artifacts?limit=20`, { abortKey: "pol_arts" });
      const arts = ar.artifacts || [];
      if (!arts.length) {
        artCard.appendChild(el("div", { class: "muted", text: "Сохранённых артефактов песочницы для этого чата пока нет." }));
      } else {
        const tbody = el("tbody");
        for (const a of arts) {
          tbody.appendChild(
            el("tr", {},
              el("td", { class: "mono", text: a.artifact_key }),
              el("td", { class: "mono", text: `#${a.msg_id || 0}` }),
              el("td", { class: "mono muted", text: a.file_path || "—" }),
              el("td", { class: "muted", text: String(a.recipe_code || "").slice(0, 90) }),
            ),
          );
        }
        const aTbl = el("table", { class: "tbl" },
          el("thead", {}, el("tr", {},
            el("th", { text: "Key" }),
            el("th", { text: "Msg" }),
            el("th", { text: "Файл" }),
            el("th", { text: "Код (превью)" }),
          )),
          tbody,
        );
        artCard.appendChild(wrapResponsiveTable(aTbl, "Сохранённые артефакты чата"));
      }
    } catch (e) {
      if (e.name !== "AbortError") artCard.appendChild(el("div", { class: "err-text", text: e.message }));
    }
  }
  root.appendChild(artCard);

  await Promise.all([loadDreamLogs(), loadFederationMatrix(), loadJobsTable()]);
}
