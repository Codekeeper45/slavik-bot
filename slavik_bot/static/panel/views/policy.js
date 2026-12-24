/** Screen 5: Policy & Engine Controls (Dirty-Only Inheritance Patch, Reset, Dreams, Federation, Jobs, Backups). */
import { apiFetch, el, makeNumRow, makeSwitchRow, openModalConfirm, toast, wrapResponsiveTable } from "../api.js?v=355";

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
  { key: "alpha", label: "Строгость отбора фактов", min: 0.001, max: 0.5, step: 0.005, decimals: 3 },
  { key: "system1_deadline_ms", label: "Время на вспоминание", min: 50, max: 5000, step: 50, unit: "мс" },
  { key: "snapshot_interval_hours", label: "Снимок мира раз в", min: 1, max: 168, step: 1, unit: "ч" },
  { key: "l1_char_budget", label: "Места под факты", min: 200, max: 8000, step: 100, unit: "зн." },
  { key: "l2_char_budget", label: "Места под ситуации", min: 200, max: 6000, step: 100, unit: "зн." },
  { key: "l2_index_char_budget", label: "Места под список ситуаций", min: 100, max: 4000, step: 100, unit: "зн." },
  { key: "open_loops_char_budget", label: "Места под обещания", min: 100, max: 4000, step: 100, unit: "зн." },
  { key: "l3_portrait_char_budget", label: "Места под портреты", min: 200, max: 8000, step: 100, unit: "зн." },
  { key: "l3_culture_char_budget", label: "Места под культуру чата", min: 200, max: 6000, step: 100, unit: "зн." },
  { key: "dialogue_window_size", label: "Сообщений в окне", min: 10, max: 150, step: 5, unit: "сообщ" },
  { key: "dialogue_window_stride", label: "Шаг сдвига окна", min: 1, max: 50, step: 1 },
  { key: "dialogue_window_char_budget", label: "Размер окна", min: 2000, max: 32000, step: 500, unit: "зн." },
  { key: "federation_min_shared", label: "Общих людей от", min: 1, max: 50, step: 1 },
  { key: "federation_min_overlap", label: "Доля общих людей от", min: 0.05, max: 1, step: 0.05, decimals: 2 },
  { key: "federation_min_jaccard", label: "Сходство составов от", min: 0.05, max: 1, step: 0.05, decimals: 2 },
  { key: "federation_window_days", label: "Окно федерации", min: 7, max: 365, step: 5, unit: "д" },
  { key: "federation_min_active_each", label: "Активных в чате от", min: 1, max: 50, step: 1 },
  { key: "federation_max_peers", label: "Связанных чатов до", min: 1, max: 20, step: 1 },
];

export async function renderPolicy(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  let editGlobal = Boolean(state.policyEditGlobal);
  const scopeId = editGlobal ? 0 : (cid || 0);
  const chatTitle = (id) => (state.chats || []).find((c) => String(c.chat_id) === String(id))?.title || (Number(id) > 0 ? "Личный чат" : "Чат без названия");

  const scopeToggle = el("div", { class: "seg-group", role: "tablist", "aria-label": "Область политики" },
    el("button", {
      type: "button",
      class: `seg-btn ${!editGlobal ? "active" : ""}`,
      "aria-selected": String(!editGlobal),
      text: cid ? chatTitle(cid) : "Чат не выбран",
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
      text: "Для всех чатов",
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
    return el("span", { class: `badge ${sCls}`, style: "font-size:11px", text: { default: "по умолчанию", global: "общее", chat: "свой" }[s] || s });
  }

  const origMode = (eff.mode && eff.mode !== "legacy") ? eff.mode : "pro";
  const modeSel = el("select", { class: "sel" },
    el("option", { value: "lite", text: "Простая: поиск по словам и портреты" }),
    el("option", { value: "pro", text: "Полная: факты, ситуации и культура (рекомендуется)" }),
    el("option", { value: "ultra", text: "Максимум: ещё связи и поиск по смыслу" }),
  );
  modeSel.value = origMode;

  const origFedMode = eff.federation_mode || "auto_overlap";
  const fedModeSel = el("select", { class: "sel" },
    el("option", { value: "auto_overlap", text: "Автоматически, если много общих людей" }),
    el("option", { value: "manual_only", text: "Только связи, заданные вручную" }),
    el("option", { value: "isolated", text: "Чат живёт отдельно" }),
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
  const { row: graphRow, input: graphChk } = makeSwitchRow("Вспоминать по связям", origGraph, {
    badge: srcBadge("enable_graph"),
    hint: "От одного факта к соседним",
  });
  const { row: denseRow, input: denseChk } = makeSwitchRow("Поиск по смыслу", origDense, {
    badge: srcBadge("enable_local_dense"),
    hint: "Находит факты, даже если слова другие",
  });

  const savePolBtn = el("button", { class: "btn primary sm", text: "Сохранить" });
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
      toast("Ничего не изменилось", "warn");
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
      toast(`Сохранено, изменений: ${Object.keys(patch).length + (modeChanged ? 1 : 0)}`, "ok");
      renderPolicy(root, state);
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const resetPolBtn = hasChatOverrides
    ? el("button", {
        type: "button",
        class: "btn danger sm",
        text: "Вернуть общие",
        onclick: async () => {
          const ok = await openModalConfirm({
            title: "Вернуть общие правила?",
            message: `У чата «${chatTitle(scopeId)}» пропадут свои правила памяти, будут действовать общие.`,
            confirmText: "Сбросить",
            danger: true,
          });
          if (!ok) return;
          try {
            await apiFetch(`/api/v2/policy/${scopeId}`, { method: "DELETE" });
            toast("Теперь действуют общие правила", "ok");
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
      el("div", { class: "muted", style: "font-size:12.5px", text: "Сохраняются только изменённые поля. Остальные берутся из общих правил." }),
      el("div", { class: "grid-2" },
        selWrap("Режим памяти", "mode", modeSel),
        selWrap("Память из соседних чатов", "federation_mode", fedModeSel),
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
    text: "Пробный сон",
    onclick: async () => {
      if (!cid) return toast("Выбери чат вверху", "warn");
      dryDreamBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/v2/dreams/${cid}/run?dry_run=1`, { method: "POST" });
        dreamOut.classList.remove("hidden");
        dreamOut.textContent = JSON.stringify(res, null, 2);
        toast("Пробный сон прошёл, в память ничего не записано", "ok");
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
    text: "Запустить сон",
    onclick: async () => {
      if (!cid) return toast("Выбери чат вверху", "warn");
      const ok = await openModalConfirm({
        title: "Запустить сон сейчас?",
        message: `Славик разберёт день в чате «${chatTitle(cid)}» и обновит портреты и связи.`,
        confirmText: "Запустить",
        danger: false,
      });
      if (!ok) return;
      realDreamBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/v2/dreams/${cid}/run?dry_run=0`, { method: "POST" });
        dreamOut.classList.remove("hidden");
        dreamOut.textContent = JSON.stringify(res, null, 2);
        toast("Сон завершён", "ok");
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
        el("h3", { class: "card-title", style: "margin:0", text: "Ночной сон" }),
        el("div", { class: "muted", text: "Что Славик понял и изменил в памяти за ночь" }),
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
        dreamListHost.appendChild(el("div", { class: "muted", text: "Снов пока не было." }));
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
                el("span", { class: "badge accent", text: chatTitle(d.chat_id) }),
                el("span", { class: "badge ok tabular", text: `выводов: ${insights.length} · изменений: ${mutations.length}` }),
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
        el("h3", { class: "card-title", text: "Память из соседних чатов" }),
        el("div", { class: "muted", text: "Личные и отдельные чаты не объединяются никогда. Память чата видна только прямым соседям." }),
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
        fedBody.appendChild(el("div", { class: "badge warn", text: "Личная переписка в другие чаты не попадает." }));
        return;
      }
      const cands = fd.candidates || [];
      fedBody.appendChild(
        el("div", { class: "muted mono", style: "margin-bottom:8px", text: `Активных людей: ${fd.active_humans_self} · связанных чатов: ${(fd.active_peers || []).length}` }),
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
            toast(`«${c.title}»: ${{ linked: "связан", auto: "решается автоматически", blocked: "связь запрещена" }[status]}`);
            loadFederationMatrix();
          } catch (e) {
            toast(e.message, "danger");
          }
        };
        const stBadge = c.effective_federated
          ? el("span", { class: "badge ok", text: "Связан" })
          : c.link_status === "blocked"
            ? el("span", { class: "badge danger", text: "Запрещён" })
            : el("span", { class: "badge", text: c.auto_reason || "Не связан" });
        tbody.appendChild(
          el("tr", {},
            el("td", {}, el("strong", { text: c.title }), el("div", { class: "muted", text: { lite: "простая память", pro: "полная память", ultra: "максимум памяти" }[c.peer_mode] || "" })),
            el("td", { class: "tabular mono", text: `${c.shared_users} из ${Math.min(c.active_humans_self, c.active_humans_peer)}` }),
            el("td", { class: "tabular mono", text: `${Math.round((c.overlap_ratio || 0) * 100)}% · ${Math.round((c.jaccard || 0) * 100)}%` }),
            el("td", {}, stBadge),
            el("td", {},
              el("div", { class: "row" },
                el("button", { class: "btn sm", text: "Связать", onclick: () => setLink("linked") }),
                el("button", { class: "btn sm", text: "Авто", onclick: () => setLink("auto") }),
                el("button", { class: "btn danger sm", text: "Запретить", onclick: () => setLink("blocked") }),
              ),
            ),
          ),
        );
      }
      const fedTbl = el("table", { class: "tbl" },
        el("thead", {}, el("tr", {},
          el("th", { text: "Соседний чат" }),
          el("th", { text: "Общие люди" }),
          el("th", { text: "Пересечение · сходство" }),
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
          el("th", { text: "Задача" }),
          el("th", { text: "Тип" }),
          el("th", { text: "Чат" }),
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
      el("h3", { class: "card-title", text: "Фоновые задачи памяти" }),
      el("div", { class: "row" }, ...jobBtns),
      jobsOut,
      jobsTblHost,
    ),
  );

  // --- Exports & Online WAL Backup ---
  const utilOut = el("div", { class: "code-box hidden" });
  const expJsonBtn = el("button", {
    class: "btn sm",
    text: "Скачать JSON",
    onclick: async () => {
      if (!cid) return toast("Выбери чат", "warn");
      try {
        const res = await apiFetch("/api/v2/exports", { method: "POST", body: { chat_id: cid, format: "json" } });
        const txt = JSON.stringify(res, null, 2);
        utilOut.classList.remove("hidden");
        utilOut.textContent = txt.slice(0, 4000);
        downloadText(`slavik_memory_${cid}.json`, txt, "application/json");
        toast("Файл JSON готов");
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });
  const expMdBtn = el("button", {
    class: "btn sm",
    text: "Скачать Markdown",
    onclick: async () => {
      if (!cid) return toast("Выбери чат", "warn");
      try {
        const res = await apiFetch("/api/v2/exports", { method: "POST", body: { chat_id: cid, format: "markdown" } });
        const txt = res.content || "";
        utilOut.classList.remove("hidden");
        utilOut.textContent = txt.slice(0, 4000);
        downloadText(`slavik_memory_${cid}.md`, txt, "text/markdown");
        toast("Файл Markdown готов");
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });
  const bakBtn = el("button", {
    class: "btn primary sm",
    text: "Сделать резервную копию",
    onclick: async () => {
      try {
        const res = await apiFetch("/api/v2/backups", { method: "POST" });
        utilOut.classList.remove("hidden");
        utilOut.textContent = JSON.stringify(res, null, 2);
        toast(`Копия готова, проверка целостности: ${res.integrity_check}`);
      } catch (e) {
        toast(e.message, "danger");
      }
    },
  });

  root.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("h3", { class: "card-title", text: "Выгрузка и резервная копия" }),
      el("div", { class: "row" }, expJsonBtn, expMdBtn, bakBtn),
      utilOut,
    ),
  );

  // --- Chat Artifacts (artifact_versions) ---
  const artCard = el("div", { class: "card col", style: "gap:8px" },
    el("h3", { class: "card-title", text: "Сохранённые файлы чата" }),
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
            el("th", { text: "Имя" }),
            el("th", { text: "Сообщение" }),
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
