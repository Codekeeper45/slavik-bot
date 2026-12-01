/** Screen 5: Policy & Engine Controls (Inheritance, Modes, Budgets, Jobs, Exports, Online Backups, Artifacts). */
import { apiFetch, el, toast } from "../api.js";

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

  const modeSel = el("select", { class: "sel" },
    el("option", { value: "lite", text: "lite (минимальная, FTS + портреты)" }),
    el("option", { value: "pro", text: "pro (полная L0-L3 + Eq.1/3/4, рекомендуемый)" }),
    el("option", { value: "ultra", text: "ultra (Eq.2 граф + Pure-NumPy local dense)" }),
  );
  modeSel.value = (eff.mode && eff.mode !== "legacy") ? eff.mode : "pro";

  const fedModeSel = el("select", { class: "sel" },
    el("option", { value: "auto_overlap", text: "auto_overlap (автообъединение по общим участникам)" }),
    el("option", { value: "manual_only", text: "manual_only (только ручные связи админа)" }),
    el("option", { value: "isolated", text: "isolated (полная изоляция чата)" }),
  );
  fedModeSel.value = eff.federation_mode || "auto_overlap";

  const numField = (key, step = "1") => el("input", {
    class: "inp tabular",
    type: "number",
    step,
    value: String(eff[key] ?? ""),
  });
  const inputs = {
    l1_char_budget: numField("l1_char_budget"),
    l2_char_budget: numField("l2_char_budget"),
    l3_portrait_char_budget: numField("l3_portrait_char_budget"),
    l3_culture_char_budget: numField("l3_culture_char_budget"),
    alpha: numField("alpha", "0.001"),
    system1_deadline_ms: numField("system1_deadline_ms"),
    snapshot_interval_hours: numField("snapshot_interval_hours"),
    dialogue_window_size: numField("dialogue_window_size"),
    dialogue_window_stride: numField("dialogue_window_stride"),
    dialogue_window_char_budget: numField("dialogue_window_char_budget"),
    federation_min_shared: numField("federation_min_shared"),
    federation_min_overlap: numField("federation_min_overlap", "0.05"),
    federation_min_jaccard: numField("federation_min_jaccard", "0.05"),
    federation_window_days: numField("federation_window_days"),
  };
  const graphChk = el("input", { type: "checkbox" });
  graphChk.checked = Boolean(eff.enable_graph);
  const denseChk = el("input", { type: "checkbox" });
  denseChk.checked = Boolean(eff.enable_local_dense);

  const savePolBtn = el("button", { class: "btn primary sm", text: `Сохранить политику (scope=${scopeId})` });
  savePolBtn.addEventListener("click", async () => {
    try {
      await apiFetch(`/api/v2/policy/${scopeId}`, {
        method: "PATCH",
        body: {
          mode: modeSel.value,
          patch: {
            l1_char_budget: Number(inputs.l1_char_budget.value),
            l2_char_budget: Number(inputs.l2_char_budget.value),
            l3_portrait_char_budget: Number(inputs.l3_portrait_char_budget.value),
            l3_culture_char_budget: Number(inputs.l3_culture_char_budget.value),
            alpha: Number(inputs.alpha.value),
            system1_deadline_ms: Number(inputs.system1_deadline_ms.value),
            snapshot_interval_hours: Number(inputs.snapshot_interval_hours.value),
            dialogue_window_size: Number(inputs.dialogue_window_size.value),
            dialogue_window_stride: Number(inputs.dialogue_window_stride.value),
            dialogue_window_char_budget: Number(inputs.dialogue_window_char_budget.value),
            federation_mode: fedModeSel.value,
            federation_min_shared: Number(inputs.federation_min_shared.value),
            federation_min_overlap: Number(inputs.federation_min_overlap.value),
            federation_min_jaccard: Number(inputs.federation_min_jaccard.value),
            federation_window_days: Number(inputs.federation_window_days.value),
            enable_graph: Boolean(graphChk.checked),
            enable_local_dense: Boolean(denseChk.checked),
          },
        },
      });
      toast(`Политика scope=${scopeId} обновлена`);
      renderPolicy(root, state);
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  function fieldWrap(label, key, ctrl) {
    const s = src[key] || "default";
    const sCls = s === "default" ? "" : s === "global" ? "accent" : "ok";
    return el("div", {},
      el("div", { class: "row", style: "justify-content:space-between; margin-bottom:3px" },
        el("span", { class: "lbl", style: "margin:0", text: label }),
        el("span", { class: `badge ${sCls} mono`, style: "font-size:10px", text: s }),
      ),
      ctrl,
    );
  }

  root.appendChild(
    el("div", { class: "card col", style: "gap:12px" },
      el("div", { class: "card-head" },
        scopeToggle,
        savePolBtn,
      ),
      el("div", { class: "grid-4" },
        fieldWrap("Режим памяти (mode)", "mode", modeSel),
        fieldWrap("Eq. 1 alpha (FDR)", "alpha", inputs.alpha),
        fieldWrap("System 1 deadline (ms)", "system1_deadline_ms", inputs.system1_deadline_ms),
        fieldWrap("Snapshot interval (h)", "snapshot_interval_hours", inputs.snapshot_interval_hours),
      ),
      el("div", { class: "grid-4" },
        fieldWrap("L1 Facts budget (chars)", "l1_char_budget", inputs.l1_char_budget),
        fieldWrap("L2 Situations budget", "l2_char_budget", inputs.l2_char_budget),
        fieldWrap("L3 Portraits budget", "l3_portrait_char_budget", inputs.l3_portrait_char_budget),
        fieldWrap("L3 Culture budget", "l3_culture_char_budget", inputs.l3_culture_char_budget),
      ),
      el("div", { class: "grid-4" },
        fieldWrap("Dialogue Window (сообщений)", "dialogue_window_size", inputs.dialogue_window_size),
        fieldWrap("Window Stride (KV-кэш шаг)", "dialogue_window_stride", inputs.dialogue_window_stride),
        fieldWrap("Window Char Budget", "dialogue_window_char_budget", inputs.dialogue_window_char_budget),
        fieldWrap("Межчатовая федерация", "federation_mode", fedModeSel),
      ),
      el("div", { class: "grid-4" },
        fieldWrap("Min общих участников", "federation_min_shared", inputs.federation_min_shared),
        fieldWrap("Min Overlap (0..1)", "federation_min_overlap", inputs.federation_min_overlap),
        fieldWrap("Min Jaccard (0..1)", "federation_min_jaccard", inputs.federation_min_jaccard),
        fieldWrap("Окно активности (дней)", "federation_window_days", inputs.federation_window_days),
      ),
      el("div", { class: "row", style: "gap:18px" },
        el("label", { class: "row", style: "cursor:pointer" }, graphChk, "Eq. 2 Associative Graph (", el("span", { class: "mono muted", text: src.enable_graph || "default" }), ")"),
        el("label", { class: "row", style: "cursor:pointer" }, denseChk, "Pure-NumPy Local Dense (", el("span", { class: "mono muted", text: src.enable_local_dense || "default" }), ")"),
      ),
    ),
  );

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
      fedBody.appendChild(
        el("div", { class: "mem-tbl-wrap", tabindex: "0", role: "region", "aria-label": "Межчатовая федерация" },
          el("table", { class: "tbl" },
            el("thead", {}, el("tr", {},
              el("th", { text: "Соседний чат" }),
              el("th", { text: "Общие люди" }),
              el("th", { text: "Overlap / Jaccard" }),
              el("th", { text: "Статус" }),
              el("th", { text: "Управление" }),
            )),
            tbody,
          ),
        ),
      );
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
      jobsTblHost.appendChild(
        el("div", { class: "mem-tbl-wrap", tabindex: "0", role: "region", "aria-label": "Задачи обслуживания" },
          el("table", { class: "tbl" },
            el("thead", {}, el("tr", {},
              el("th", { text: "Job ID" }),
              el("th", { text: "Тип" }),
              el("th", { text: "Chat" }),
              el("th", { text: "Статус" }),
              el("th", { text: "Результат" }),
            )),
            tbody,
          ),
        ),
      );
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
        artCard.appendChild(
          el("div", { class: "mem-tbl-wrap", tabindex: "0", role: "region", "aria-label": "Сохранённые артефакты чата" },
            el("table", { class: "tbl" },
              el("thead", {}, el("tr", {},
                el("th", { text: "Key" }),
                el("th", { text: "Msg" }),
                el("th", { text: "Файл" }),
                el("th", { text: "Код (превью)" }),
              )),
              tbody,
            ),
          ),
        );
      }
    } catch (e) {
      if (e.name !== "AbortError") artCard.appendChild(el("div", { class: "err-text", text: e.message }));
    }
  }
  root.appendChild(artCard);

  await loadFederationMatrix();
  await loadJobsTable();
}
