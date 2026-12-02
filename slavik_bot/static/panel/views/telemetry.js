/** Screen 6: Full-Stack Telemetry, Subsystem Benchmarks, Composite Slavik Index & Raw Data Explorer (v8.7). */
import { apiFetch, el, toast } from "../api.js";

const HOURS_OPTIONS = [
  { h: 6, label: "6ч" },
  { h: 24, label: "24ч" },
  { h: 72, label: "3д" },
  { h: 168, label: "7д" },
  { h: 720, label: "30д" },
];

const RAW_TABS = [
  { key: "turns", label: "Ходы и Досье" },
  { key: "decisions", label: "Decision-1" },
  { key: "tools", label: "Инструменты" },
  { key: "feedback", label: "Реакции и Отклик" },
  { key: "events", label: "Сырые JSONL" },
];

const EVENT_FILTERS = [
  "",
  "memory_recall",
  "memory_write",
  "portrait_write",
  "memory_mutate",
  "memory_compress",
  "memory_reflect",
  "memory_system2_consolidate",
  "memory_verified_use",
  "turn_context_snapshot",
  "context_decision",
  "context_decision_skip",
  "decision_api_call",
  "decision_chunk_scout",
  "decision_image_safety",
  "llm_call",
  "llm_fallback",
  "tool_exec",
  "link_verify",
  "vector_search",
  "ref_deep_search",
  "art_job_result",
  "chat_feedback_reaction",
  "chat_feedback_followup",
  "outbound_suppressed",
];

const uiState = {
  scope: "chat", // "chat" | "all"
  hours: 24,
  rawTab: "turns",
  triggerFilter: "",
  decFilter: "",
  evTypeFilter: "",
  evTurnFilter: "",
  evSource: "jsonl",
  includeRotated: false,
  selectedTurnId: "",
};

function fmtTs(ts) {
  if (!ts) return "—";
  try {
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleString("ru-RU", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return String(ts);
  }
}

function fmtBytes(b) {
  const n = Number(b || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function toneClass(status) {
  if (status === "ok") return "ok";
  if (status === "warn") return "warn";
  if (status === "danger") return "danger";
  return "";
}

function toneColor(status) {
  if (status === "ok") return "var(--mem-ok)";
  if (status === "warn") return "var(--mem-warn)";
  if (status === "danger") return "var(--mem-danger)";
  return "var(--mem-subtle)";
}

function statusLabel(status) {
  if (status === "ok") return "Отлично";
  if (status === "warn") return "Внимание";
  if (status === "danger") return "Проблема";
  return "Нет данных";
}

function confLabel(conf) {
  if (conf === "high") return "Высокая выборка";
  if (conf === "medium") return "Средняя выборка";
  return "Малая выборка";
}

function buildRadialGauge(score, grade, status) {
  const val = score === null || score === undefined ? 0 : Math.max(0, Math.min(100, Number(score)));
  const r = 46;
  const circ = 2 * Math.PI * r;
  const dash = (val / 100) * circ;
  const color = toneColor(status);
  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", "0 0 112 112");
  svg.setAttribute("class", "bench-gauge");

  const bg = document.createElementNS(svgNS, "circle");
  bg.setAttribute("cx", "56");
  bg.setAttribute("cy", "56");
  bg.setAttribute("r", String(r));
  bg.setAttribute("fill", "none");
  bg.setAttribute("stroke", "var(--mem-tile)");
  bg.setAttribute("stroke-width", "9");
  svg.appendChild(bg);

  if (score !== null && score !== undefined) {
    const fg = document.createElementNS(svgNS, "circle");
    fg.setAttribute("cx", "56");
    fg.setAttribute("cy", "56");
    fg.setAttribute("r", String(r));
    fg.setAttribute("fill", "none");
    fg.setAttribute("stroke", color);
    fg.setAttribute("stroke-width", "9");
    fg.setAttribute("stroke-linecap", "round");
    fg.setAttribute("stroke-dasharray", `${dash.toFixed(1)} ${circ.toFixed(1)}`);
    fg.setAttribute("transform", "rotate(-90 56 56)");
    svg.appendChild(fg);
  }

  const txtScore = document.createElementNS(svgNS, "text");
  txtScore.setAttribute("x", "56");
  txtScore.setAttribute("y", "55");
  txtScore.setAttribute("text-anchor", "middle");
  txtScore.setAttribute("class", "bench-gauge-val");
  txtScore.textContent = score === null || score === undefined ? "—" : String(Math.round(val));
  svg.appendChild(txtScore);

  const txtGrade = document.createElementNS(svgNS, "text");
  txtGrade.setAttribute("x", "56");
  txtGrade.setAttribute("y", "74");
  txtGrade.setAttribute("text-anchor", "middle");
  txtGrade.setAttribute("class", "bench-gauge-grade");
  txtGrade.setAttribute("fill", color);
  txtGrade.textContent = `GRADE ${grade || "—"}`;
  svg.appendChild(txtGrade);

  return svg;
}

function buildTimelineChart(timeline) {
  const list = Array.isArray(timeline) ? timeline : [];
  if (!list.length) return el("div", { class: "muted", text: "Нет точек активности." });
  const maxVal = Math.max(1, ...list.map((b) => Number(b.turns || 0) + Number(b.decisions_skip || 0)));
  const wrap = el("div", { class: "bench-spark-wrap" });
  for (const b of list) {
    const tCnt = Number(b.turns || 0);
    const eCnt = Number(b.errors || 0);
    const sCnt = Number(b.decisions_skip || 0);
    const hTurn = Math.max(tCnt > 0 ? 6 : 2, Math.round((tCnt / maxVal) * 56));
    const hSkip = Math.round((sCnt / maxVal) * 32);
    const col = el(
      "div",
      {
        class: "bench-spark-col",
        title: `${b.label} · ходы: ${tCnt} (ошибок: ${eCnt}), кэш: ${b.cache_pct}%, dec reply/skip: ${b.decisions_reply}/${sCnt}`,
      },
      el(
        "div",
        { class: "bench-spark-bars" },
        sCnt > 0 ? el("span", { class: "bench-bar-skip", style: `height:${Math.max(4, hSkip)}px` }) : null,
        el("span", {
          class: eCnt > 0 ? "bench-bar-err" : "bench-bar-turn",
          style: `height:${hTurn}px`,
        }),
      ),
      el("span", { class: "bench-spark-lbl tabular", text: b.label }),
    );
    wrap.appendChild(col);
  }
  return wrap;
}

function formatSubsystemChips(sub) {
  const m = sub.metrics || {};
  const chips = [];
  if (sub.key === "core_llm") {
    chips.push(`ходов: ${m.turns ?? 0}`);
    chips.push(`ошибок: ${m.errors ?? 0}`);
    chips.push(`p50: ${m.p50_ms ?? 0}ms · p95: ${m.p95_ms ?? 0}ms`);
    chips.push(`KV-кэш: ${m.cache_hit_pct ?? 0}%`);
    if (m.fallbacks) chips.push(`fallback: ${m.fallbacks}`);
  } else if (sub.key === "memory_graph") {
    chips.push(`recall: ${m.recalls ?? 0} (p95: ${m.p95_ms ?? 0}ms)`);
    if (m.hit_rate_pct !== null && m.hit_rate_pct !== undefined) chips.push(`hit-rate: ${m.hit_rate_pct}%`);
    chips.push(`admitted Ø: ${m.avg_admitted ?? 0} · near-miss Ø: ${m.avg_near_miss ?? 0}`);
    chips.push(`записи: ${m.writes ?? 0} · verified: ${m.verified_uses ?? 0}`);
    chips.push(`база: ${m.active_items ?? 0} узл. / ${m.active_edges ?? 0} рёбер`);
  } else if (sub.key === "tools_grounding") {
    chips.push(`вызовов: ${m.tool_calls ?? 0} (ошибок: ${m.tool_errors ?? 0})`);
    if (m.tool_ok_pct !== null && m.tool_ok_pct !== undefined) chips.push(`точность: ${m.tool_ok_pct}%`);
    chips.push(`ссылки #id: ${m.link_integrity_pct ?? 100}% (битых: ${m.unlinked_broken ?? 0}/${m.candidate_links ?? 0})`);
    if (m.grounding_retries) chips.push(`grounding retry: ${m.grounding_retries}`);
  } else if (sub.key === "decision_engine") {
    chips.push(`оценок: ${m.evaluated ?? 0} (reply ${m.replies ?? 0} / skip ${m.skips ?? 0} / err ${m.errors ?? 0})`);
    chips.push(`ср. время: ${m.avg_ms ?? 0}ms`);
    chips.push(`[SILENT]: ${m.silent_opt_outs ?? 0}`);
    if (m.autonomous_engaged_pct !== null && m.autonomous_engaged_pct !== undefined) {
      chips.push(`отклик авто-ходов: ${m.autonomous_engaged_pct}%`);
    }
  } else if (sub.key === "chat_experience") {
    chips.push(`сигналов: ${m.total_signals ?? 0}`);
    chips.push(`реакции +/${m.positive_funny ?? 0} · −/${m.negative ?? 0} · ~/${m.neutral ?? 0}`);
    chips.push(`реплаев боту: ${m.replies_to_bot ?? 0}`);
    chips.push(`пост-авто: ${m.post_auto_followups ?? 0} · удал.: ${m.self_deletes ?? 0}`);
  } else if (sub.key === "visual_search") {
    chips.push(`vector: ${m.vector_searches ?? 0}` + (m.vector_hit_pct != null ? ` (${m.vector_hit_pct}% hits)` : ""));
    chips.push(`арты: ${m.art_ok ?? 0}/${m.art_jobs ?? 0} ok`);
    chips.push(`RefEngine: ${m.ref_searches ?? 0} (ловушек: ${m.caption_traps_caught ?? 0})`);
    chips.push(`safety: ${m.image_safety_checks ?? 0} · vec-индекс: ${m.vec_indexed_rows ?? 0}`);
  }
  return chips;
}

async function copyJson(obj, label = "JSON") {
  try {
    await navigator.clipboard.writeText(JSON.stringify(obj, null, 2));
    toast(`${label} скопирован в буфер`, "ok");
  } catch {
    toast("Не удалось скопировать в буфер", "warn");
  }
}

export async function renderTelemetry(root, state) {
  root.innerHTML = "";
  const activeChatId = uiState.scope === "all" ? null : (state.chatId || null);
  const qsBase = () => {
    const p = new URLSearchParams();
    if (activeChatId !== null) p.set("chat_id", String(activeChatId));
    p.set("hours", String(uiState.hours));
    return p.toString();
  };

  // --- Controls Header ---
  const scopeSeg = el("div", { class: "seg-group" });
  for (const opt of [
    { key: "chat", label: state.chatId ? "Текущий чат" : "Чат не выбран" },
    { key: "all", label: "Все чаты" },
  ]) {
    const b = el("button", {
      type: "button",
      class: `seg-btn${uiState.scope === opt.key ? " active" : ""}`,
      text: opt.label,
    });
    b.addEventListener("click", () => {
      uiState.scope = opt.key;
      uiState.selectedTurnId = "";
      renderTelemetry(root, state);
    });
    scopeSeg.appendChild(b);
  }

  const hoursSeg = el("div", { class: "seg-group" });
  for (const opt of HOURS_OPTIONS) {
    const b = el("button", {
      type: "button",
      class: `seg-btn tabular${uiState.hours === opt.h ? " active" : ""}`,
      text: opt.label,
    });
    b.addEventListener("click", () => {
      uiState.hours = opt.h;
      renderTelemetry(root, state);
    });
    hoursSeg.appendChild(b);
  }

  let latestBenchmark = null;
  const exportBtn = el("button", { type: "button", class: "btn sm", text: "Копировать JSON" });
  exportBtn.addEventListener("click", () => {
    if (latestBenchmark) copyJson(latestBenchmark, "Бенчмарк JSON");
  });

  const ctrlBar = el(
    "div",
    { class: "card", style: "padding:14px 18px" },
    el(
      "div",
      { class: "row", style: "justify-content:space-between" },
      el("div", { class: "row" }, scopeSeg, hoursSeg),
      exportBtn,
    ),
  );
  root.appendChild(ctrlBar);

  const benchHost = el("div", { class: "col", style: "gap:16px" }, el("div", { class: "card muted", text: "Считаю бенчмарк подсистем..." }));
  const rawHost = el("div", { class: "col", style: "gap:14px" });
  root.appendChild(benchHost);
  root.appendChild(rawHost);

  try {
    latestBenchmark = await apiFetch(`/api/v2/telemetry/benchmark?${qsBase()}`, { abortKey: "tel_bench" });
  } catch (e) {
    if (e.name === "AbortError") return;
    benchHost.replaceChildren(el("div", { class: "card err-text", text: `Ошибка загрузки бенчмарка: ${e.message}` }));
    return;
  }

  renderBenchmarkSection(benchHost, latestBenchmark);
  await renderRawExplorer(rawHost, latestBenchmark, activeChatId);
}

function renderBenchmarkSection(host, b) {
  host.innerHTML = "";
  const coreM = (b.subsystems || []).find((s) => s.key === "core_llm")?.metrics || {};
  const decM = (b.subsystems || []).find((s) => s.key === "decision_engine")?.metrics || {};
  const expM = (b.subsystems || []).find((s) => s.key === "chat_experience")?.metrics || {};
  const st = b.storage || {};

  // --- Hero Composite Index Card ---
  const gaugeWrap = el(
    "div",
    { class: "bench-gauge-wrap" },
    buildRadialGauge(b.overall_index, b.grade, b.status),
    el(
      "div",
      { class: "col", style: "gap:6px; align-items:center" },
      el("span", { class: `badge ${toneClass(b.status)}`, text: statusLabel(b.status) }),
      el("span", { class: "muted", style: "font-size:12px", text: `${b.active_subsystems || 0}/6 подсистем · ${confLabel(b.confidence)}` }),
    ),
  );

  const kpiGrid = el(
    "div",
    { class: "grid-3", style: "flex:1" },
    el("div", { class: "kpi" }, el("div", { class: "k", text: "Ходы за период" }), el("div", { class: "v", text: String(coreM.turns ?? 0) }), el("div", { class: "muted", style: "font-size:12px", text: `ошибок: ${coreM.errors ?? 0}` })),
    el("div", { class: "kpi" }, el("div", { class: "k", text: "KV-Cache Hit" }), el("div", { class: "v", text: `${coreM.cache_hit_pct ?? 0}%` }), el("div", { class: "muted", style: "font-size:12px", text: `p50: ${coreM.p50_ms ?? 0}ms` })),
    el("div", { class: "kpi" }, el("div", { class: "k", text: "Decision-1" }), el("div", { class: "v", text: `${decM.replies ?? 0} / ${decM.evaluated ?? 0}` }), el("div", { class: "muted", style: "font-size:12px", text: `skip: ${decM.skips ?? 0} · [SILENT]: ${decM.silent_opt_outs ?? 0}` })),
    el("div", { class: "kpi" }, el("div", { class: "k", text: "Отклик чата" }), el("div", { class: "v", text: `${expM.positive_funny ?? 0} / ${expM.replies_to_bot ?? 0}` }), el("div", { class: "muted", style: "font-size:12px", text: `позит. реакц. / реплаев` })),
    el("div", { class: "kpi" }, el("div", { class: "k", text: "Память и Векторы" }), el("div", { class: "v", text: `${b.corpus?.active_memory_items ?? 0}` }), el("div", { class: "muted", style: "font-size:12px", text: `рёбер: ${b.corpus?.active_edges ?? 0} · vec: ${b.corpus?.vec_items ?? 0}` })),
    el("div", { class: "kpi" }, el("div", { class: "k", text: "Телеметрия JSONL" }), el("div", { class: "v", text: fmtBytes(st.total_bytes || 0) }), el("div", { class: "muted", style: "font-size:12px", text: `архивов .gz: ${st.rotated_count ?? 0} · ring: ${st.ring_buffered ?? 0}` })),
  );

  const heroCard = el(
    "div",
    { class: "card" },
    el(
      "div",
      { class: "card-head" },
      el("h2", { class: "card-title", style: "margin:0", text: "Общий индекс работы Славика" }),
      el("span", { class: "muted tabular", text: `окно: ${b.hours}ч · скоуп: ${b.chat_id ? `чат ${b.chat_id}` : "все чаты"}` }),
    ),
    el("div", { class: "bench-hero", style: "margin-top:12px" }, gaugeWrap, kpiGrid),
  );

  // Timeline sparkline
  heroCard.appendChild(
    el(
      "div",
      { style: "margin-top:16px" },
      el(
        "div",
        { class: "row", style: "justify-content:space-between; margin-bottom:6px" },
        el("span", { class: "lbl", style: "margin:0", text: "Динамика активности по интервалам (синий — ходы, серый — skip Decision-1, красный — ошибки)" }),
      ),
      buildTimelineChart(b.timeline),
    ),
  );

  // Actionable Bottlenecks / Alerts
  if (Array.isArray(b.alerts) && b.alerts.length) {
    const alBox = el("div", { class: "col", style: "gap:6px; margin-top:14px" });
    for (const al of b.alerts) {
      alBox.appendChild(
        el(
          "div",
          { class: `bench-alert ${al.level === "danger" ? "danger" : "warn"}` },
          el("span", { class: `badge ${al.level === "danger" ? "danger" : "warn"}`, text: al.subsystem }),
          el("span", { text: al.msg }),
        ),
      );
    }
    heroCard.appendChild(alBox);
  }
  host.appendChild(heroCard);

  // --- 6 Subsystem Cards Grid ---
  const subGrid = el("div", { class: "grid-3" });
  for (const sub of b.subsystems || []) {
    const pct = sub.score === null || sub.score === undefined ? 0 : Math.max(0, Math.min(100, Number(sub.score)));
    const chips = formatSubsystemChips(sub);
    const card = el(
      "div",
      { class: "card bench-sub-card" },
      el(
        "div",
        { class: "row", style: "justify-content:space-between; align-items:flex-start" },
        el(
          "div",
          {},
          el("div", { style: "font-weight:600; font-size:15px", text: sub.title }),
          el("div", { class: "muted", style: "font-size:12px; margin-top:2px", text: sub.subtitle }),
        ),
        el(
          "div",
          { class: "col", style: "align-items:flex-end; gap:2px" },
          el("span", {
            class: "tabular",
            style: `font-size:21px; font-weight:700; color:${toneColor(sub.status)}`,
            text: sub.score === null || sub.score === undefined ? "—" : `${sub.score}`,
          }),
          el("span", { class: `badge ${toneClass(sub.status)}`, text: `вес ${Math.round((sub.weight || 0) * 100)}%` }),
        ),
      ),
      el(
        "div",
        { class: "bench-meter", style: "margin:10px 0 8px" },
        el("span", { style: `width:${pct}%; background:${toneColor(sub.status)}` }),
      ),
      el(
        "div",
        { class: "col", style: "gap:4px; margin-top:4px" },
        ...chips.map((c) => el("div", { class: "muted tabular", style: "font-size:12.5px", text: `• ${c}` })),
      ),
    );
    subGrid.appendChild(card);
  }
  host.appendChild(subGrid);
}

async function renderRawExplorer(host, benchmark, chatId) {
  host.innerHTML = "";
  const tabsSeg = el("div", { class: "seg-group" });
  const bodyHost = el("div", { class: "col", style: "gap:12px" });

  for (const t of RAW_TABS) {
    const b = el("button", {
      type: "button",
      class: `seg-btn${uiState.rawTab === t.key ? " active" : ""}`,
      text: t.label,
    });
    b.addEventListener("click", () => {
      uiState.rawTab = t.key;
      tabsSeg.querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      loadRawTab(bodyHost, benchmark, chatId);
    });
    tabsSeg.appendChild(b);
  }

  const card = el(
    "div",
    { class: "card" },
    el(
      "div",
      { class: "card-head", style: "margin-bottom:14px" },
      el("h2", { class: "card-title", style: "margin:0", text: "Сырые данные и Инспектор подсистем" }),
      tabsSeg,
    ),
    bodyHost,
  );
  host.appendChild(card);
  await loadRawTab(bodyHost, benchmark, chatId);
}

async function loadRawTab(container, benchmark, chatId) {
  container.replaceChildren(el("div", { class: "muted", text: "Загружаю сырые данные..." }));
  const tab = uiState.rawTab;
  if (tab === "turns") {
    await renderTurnsTab(container, chatId);
  } else if (tab === "decisions") {
    await renderDecisionsTab(container, benchmark, chatId);
  } else if (tab === "tools") {
    renderToolsTab(container, benchmark);
  } else if (tab === "feedback") {
    await renderFeedbackTab(container, chatId);
  } else if (tab === "events") {
    await renderEventsTab(container, chatId);
  }
}

async function renderTurnsTab(container, chatId) {
  const filterSel = el(
    "select",
    { class: "sel", style: "width:auto; min-width:190px" },
    el("option", { value: "", text: "Все триггеры" }),
    el("option", { value: "direct", text: "direct (упоминания/ЛС)" }),
    el("option", { value: "context_ai", text: "context_ai (Decision-1)" }),
    el("option", { value: "spontaneous", text: "spontaneous (случайные)" }),
  );
  filterSel.value = uiState.triggerFilter;

  const p = new URLSearchParams({ limit: "40" });
  if (chatId !== null) p.set("chat_id", String(chatId));
  if (uiState.triggerFilter) p.set("trigger_kind", uiState.triggerFilter);

  let data;
  try {
    data = await apiFetch(`/api/v2/telemetry/turns?${p.toString()}`, { abortKey: "tel_turns" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const turns = data.turns || [];
  const dossierHost = el("div", { class: "col", style: "gap:10px" });

  filterSel.addEventListener("change", () => {
    uiState.triggerFilter = filterSel.value;
    renderTurnsTab(container, chatId);
  });

  const tbl = el(
    "table",
    { class: "tbl" },
    el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", { text: "Время" }),
        el("th", { text: "Триггер" }),
        el("th", { text: "Вход → Ответ" }),
        el("th", { text: "Память / Тулы" }),
        el("th", { text: "Кэш / Время" }),
        el("th", { text: "Реакции" }),
      ),
    ),
  );
  const tbody = el("tbody");
  for (const t of turns) {
    const tid = t.turn_id || String(t.id);
    const kind = t.trigger_kind || "direct";
    const kindCls = kind === "context_ai" ? "accent" : kind === "spontaneous" ? "warn" : "";
    const pt = Number(t.prompt_tokens || 0);
    const ct = Number(t.cached_tokens || 0);
    const cpct = pt > 0 ? `${Math.round((100 * ct) / pt)}%` : "—";
    const steps = Array.isArray(t.steps) ? t.steps.filter((s) => s.tool && s.tool !== "final_answer") : [];
    const rec = t.recall || {};
    const admN = Array.isArray(rec.admitted_ids) ? rec.admitted_ids.length : 0;
    const fbs = Array.isArray(t.feedback) ? t.feedback : [];
    const fbTxt = fbs.map((f) => (f.emoji ? f.emoji : f.feedback_kind === "reply_to_bot" ? "↩" : f.feedback_kind)).join(" ") || "—";

    const tr = el(
      "tr",
      { style: "cursor:pointer", class: uiState.selectedTurnId === tid ? "active" : "" },
      el("td", { class: "mono tabular", style: "white-space:nowrap", text: fmtTs(t.ts) }),
      el(
        "td",
        {},
        el("span", { class: `badge ${kindCls}`, text: kind }),
        t.decision_score != null ? el("div", { class: "muted tabular", style: "font-size:11.5px; margin-top:2px", text: `p=${Number(t.decision_score).toFixed(2)}` }) : null,
        t.suppressed_reason ? el("div", { class: "badge warn", style: "margin-top:3px", text: t.suppressed_reason }) : null,
      ),
      el(
        "td",
        { style: "max-width:340px" },
        el("div", { style: "font-size:13px; font-weight:500", text: (t.trigger_text || `#${t.trigger_msg_id}`).slice(0, 95) }),
        el("div", { class: "muted", style: "font-size:12.5px", text: (t.final_text || (t.error ? `ERR: ${t.error}` : "—")).slice(0, 110) }),
      ),
      el(
        "td",
        { class: "tabular" },
        el("div", { style: "font-size:12.5px", text: `recall: ${admN} · tools: ${steps.length}` }),
        steps.length ? el("div", { class: "muted mono", style: "font-size:11.5px", text: steps.map((s) => s.tool).slice(0, 3).join(", ") }) : null,
      ),
      el(
        "td",
        { class: "tabular", style: "white-space:nowrap" },
        el("div", { text: `${t.total_ms || 0} ms` }),
        el("div", { class: "muted", style: "font-size:12px", text: `cache ${cpct}` }),
      ),
      el("td", { text: fbTxt }),
    );
    tr.addEventListener("click", () => {
      uiState.selectedTurnId = tid;
      tbody.querySelectorAll("tr").forEach((r) => r.classList.remove("active"));
      tr.classList.add("active");
      loadTurnDossier(dossierHost, tid);
    });
    tbody.appendChild(tr);
  }
  tbl.appendChild(tbody);

  container.replaceChildren(
    el(
      "div",
      { class: "row", style: "justify-content:space-between" },
      filterSel,
      el("span", { class: "muted", text: `Показано ходов: ${turns.length}. Клик по строке открывает полное досье (память, reasoning, Decision-1, тулы, JSONL)` }),
    ),
    turns.length ? el("div", { class: "mem-tbl-wrap" }, tbl) : el("div", { class: "muted", text: "Ходов за этот фильтр пока нет." }),
    dossierHost,
  );

  if (uiState.selectedTurnId) {
    loadTurnDossier(dossierHost, uiState.selectedTurnId);
  }
}

async function loadTurnDossier(host, turnRef) {
  host.replaceChildren(el("div", { class: "dossier-box muted", text: `Загружаю полное досье хода ${turnRef}...` }));
  let dos;
  try {
    dos = await apiFetch(`/api/v2/telemetry/turn/${encodeURIComponent(turnRef)}`, { abortKey: "tel_dossier" });
  } catch (e) {
    if (e.name !== "AbortError") host.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const tr = dos.trace || {};
  const copyBtn = el("button", { type: "button", class: "btn sm", text: "Копировать досье JSON" });
  copyBtn.addEventListener("click", () => copyJson(dos, `Досье ${dos.turn_id}`));

  const box = el(
    "div",
    { class: "dossier-box col", style: "gap:12px" },
    el(
      "div",
      { class: "row", style: "justify-content:space-between" },
      el(
        "div",
        { class: "row" },
        el("strong", { class: "mono", text: `Turn ${dos.turn_id}` }),
        el("span", { class: "badge accent", text: tr.trigger_kind || "direct" }),
        el("span", { class: "badge", text: tr.model || "—" }),
        tr.decision_score != null ? el("span", { class: "badge ok", text: `Decision-1: ${Number(tr.decision_score).toFixed(3)}` }) : null,
      ),
      copyBtn,
    ),
  );

  if (tr.trigger_text || tr.final_text) {
    box.appendChild(
      el(
        "div",
        { class: "grid-2" },
        el("div", {}, el("div", { class: "lbl", text: `Входящий триггер (#${tr.trigger_msg_id || 0})` }), el("div", { class: "code-box", style: "max-height:140px", text: tr.trigger_text || "—" })),
        el("div", {}, el("div", { class: "lbl", text: `Финальный ответ (sent: ${(tr.sent_msg_ids || []).join(", ") || "—"})` }), el("div", { class: "code-box", style: "max-height:140px", text: tr.final_text || (tr.error ? `ERR: ${tr.error}` : tr.suppressed_reason || "—") })),
      ),
    );
  }

  if (tr.reasoning_preview) {
    box.appendChild(
      el(
        "div",
        {},
        el("div", { class: "lbl", text: "Внутренние рассуждения модели (reasoning)" }),
        el("div", { class: "code-box", style: "max-height:180px", text: tr.reasoning_preview }),
      ),
    );
  }

  if (Array.isArray(dos.decisions) && dos.decisions.length) {
    const dList = el("div", { class: "col", style: "gap:8px" });
    for (const d of dos.decisions) {
      dList.appendChild(
        el(
          "div",
          { class: "item-row" },
          el(
            "div",
            { class: "row", style: "justify-content:space-between" },
            el("span", { text: `${d.subsystem} → ${d.decision} (score=${d.score ?? "—"}, thr=${d.threshold ?? "—"}, ${d.latency_ms || 0}ms)` }),
            el("span", { class: "muted", text: d.reason || "" }),
          ),
          d.input_state ? el("div", { class: "code-box", style: "max-height:160px; margin-top:6px", text: d.input_state }) : null,
        ),
      );
    }
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: `Связанные решения Decision (${dos.decisions.length})` }), dList));
  }

  if (Array.isArray(dos.feedback) && dos.feedback.length) {
    box.appendChild(
      el(
        "div",
        {},
        el("div", { class: "lbl", text: `Отклик чата (${dos.feedback.length})` }),
        el(
          "div",
          { class: "row" },
          ...dos.feedback.map((f) =>
            el("span", {
              class: `badge ${f.sentiment === "negative" ? "danger" : f.sentiment === "positive" || f.sentiment === "funny" || f.sentiment === "engaged" ? "ok" : ""}`,
              text: `${f.feedback_kind} ${f.emoji || ""} (+${f.delay_sec || 0}s) ${f.preview ? "«" + f.preview.slice(0, 60) + "»" : ""}`.trim(),
            }),
          ),
        ),
      ),
    );
  }

  const evs = dos.events || [];
  const evWrap = el("div", { class: "col", style: "gap:6px" });
  for (const e of evs) {
    const det = el(
      "details",
      { class: "list-item" },
      el(
        "summary",
        { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px" },
        el(
          "span",
          { class: "row" },
          el("span", { class: "mono muted", text: fmtTs(e.ts) }),
          el("span", { class: `badge ${e.ok === false ? "danger" : "accent"}`, text: e.event }),
          e.ms ? el("span", { class: "muted tabular", text: `${e.ms}ms` }) : null,
        ),
        el("span", { class: "muted mono", style: "font-size:11.5px; overflow:hidden; text-overflow:ellipsis; max-width:420px; white-space:nowrap", text: JSON.stringify(e.data || {}).slice(0, 120) }),
      ),
      el("pre", { class: "code-box", style: "margin-top:8px; max-height:260px", text: JSON.stringify(e, null, 2) }),
    );
    evWrap.appendChild(det);
  }
  box.appendChild(
    el(
      "div",
      {},
      el("div", { class: "lbl", text: `Хронологическая лента событий JSONL (${evs.length})` }),
      evs.length ? evWrap : el("div", { class: "muted", text: "JSONL-событий для этого turn_id не найдено." }),
    ),
  );
  host.replaceChildren(box);
}

async function renderDecisionsTab(container, benchmark, chatId) {
  const decM = (benchmark.subsystems || []).find((s) => s.key === "decision_engine")?.metrics || {};
  const hist = decM.histogram || {};

  const sel = el(
    "select",
    { class: "sel", style: "width:auto; min-width:170px" },
    el("option", { value: "", text: "Все решения" }),
    el("option", { value: "reply", text: "reply (ответил)" }),
    el("option", { value: "skip", text: "skip (промолчал)" }),
    el("option", { value: "error", text: "error (ошибка API)" }),
  );
  sel.value = uiState.decFilter;
  sel.addEventListener("change", () => {
    uiState.decFilter = sel.value;
    renderDecisionsTab(container, benchmark, chatId);
  });

  const p = new URLSearchParams({ hours: String(uiState.hours), limit: "60" });
  if (chatId !== null) p.set("chat_id", String(chatId));
  if (uiState.decFilter) p.set("decision", uiState.decFilter);

  let data;
  try {
    data = await apiFetch(`/api/v2/telemetry/decisions?${p.toString()}`, { abortKey: "tel_decs" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  // Score histogram strip
  const histEntries = Object.entries(hist);
  const maxH = Math.max(1, ...histEntries.map(([, v]) => Number(v || 0)));
  const histBox = el("div", { class: "grid-5", style: "display:grid; grid-template-columns:repeat(5, minmax(0,1fr)); gap:8px" });
  for (const [bucket, cnt] of histEntries) {
    const pct = Math.round((Number(cnt || 0) / maxH) * 100);
    histBox.appendChild(
      el(
        "div",
        { class: "kpi", style: "padding:10px 12px" },
        el("div", { class: "k mono", text: bucket }),
        el("div", { class: "v", style: "font-size:17px", text: String(cnt) }),
        el("div", { class: "bench-meter", style: "margin-top:6px" }, el("span", { style: `width:${pct}%; background:var(--mem-accent)` })),
      ),
    );
  }

  const list = el("div", { class: "col", style: "gap:8px" });
  for (const d of data.decisions || []) {
    const cls = d.decision === "reply" ? "ok" : d.decision === "error" ? "danger" : "";
    const det = el(
      "details",
      { class: "list-item" },
      el(
        "summary",
        { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap" },
        el(
          "span",
          { class: "row" },
          el("span", { class: "mono muted", text: fmtTs(d.ts) }),
          el("span", { class: `badge ${cls}`, text: d.decision }),
          el("span", { class: "badge accent tabular", text: `score=${d.score !== null && d.score !== undefined ? Number(d.score).toFixed(3) : "—"} / thr=${d.threshold ?? "—"}` }),
          el("span", { class: "muted tabular", text: `${d.latency_ms || 0}ms` }),
          d.turn_id ? el("span", { class: "mono muted", text: `turn:${d.turn_id}` }) : null,
        ),
        el("span", { class: "muted", style: "font-size:12.5px", text: (d.input_state || "").split("\n").slice(-1)[0]?.slice(0, 95) || d.reason || "" }),
      ),
      el(
        "div",
        { class: "col", style: "gap:8px; margin-top:8px" },
        el("div", { class: "muted", text: `Модель: ${d.model || "—"} · Причина: ${d.reason || "—"} · msg #${d.msg_id || 0}` }),
        el("div", { class: "lbl", style: "margin:0", text: "Точный контекст, переданный в Gemini Decision-1 (input_state):" }),
        el("pre", { class: "code-box", text: d.input_state || "(пусто)" }),
      ),
    );
    list.appendChild(det);
  }

  container.replaceChildren(
    histBox,
    el("div", { class: "row", style: "justify-content:space-between" }, sel, el("span", { class: "muted", text: `Записей: ${(data.decisions || []).length}. Раскрой строку, чтобы увидеть точный input_state` })),
    list.children.length ? list : el("div", { class: "muted", text: "Решений Decision-1 за этот период нет." }),
  );
}

function renderToolsTab(container, benchmark) {
  const tools = benchmark.top_tools || [];
  if (!tools.length) {
    container.replaceChildren(el("div", { class: "muted", text: "Вызовов инструментов за выбранный период не зафиксировано." }));
    return;
  }
  const tbl = el(
    "table",
    { class: "tbl" },
    el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", { text: "Инструмент" }),
        el("th", { text: "Вызовы" }),
        el("th", { text: "Ошибки" }),
        el("th", { text: "Ошибка %" }),
        el("th", { text: "Ср. ms" }),
        el("th", { text: "p95 ms" }),
      ),
    ),
  );
  const tbody = el("tbody");
  for (const t of tools) {
    const errCls = t.error_pct >= 25 ? "danger" : t.error_pct > 0 ? "warn" : "ok";
    tbody.appendChild(
      el(
        "tr",
        {},
        el("td", { class: "mono", style: "font-weight:600", text: t.tool }),
        el("td", { class: "tabular", text: String(t.calls) }),
        el("td", { class: "tabular", text: String(t.errors) }),
        el("td", {}, el("span", { class: `badge ${errCls} tabular`, text: `${t.error_pct}%` })),
        el("td", { class: "tabular", text: `${t.avg_ms} ms` }),
        el("td", { class: "tabular", text: `${t.p95_ms} ms` }),
      ),
    );
  }
  tbl.appendChild(tbody);

  // Also show top event counters
  const evPairs = Object.entries(benchmark.event_counts || {});
  const chipsWrap = el(
    "div",
    { class: "row", style: "margin-top:10px" },
    ...evPairs.map(([k, v]) => el("span", { class: "badge tabular", text: `${k}: ${v}` })),
  );
  container.replaceChildren(
    el("div", { class: "mem-tbl-wrap" }, tbl),
    evPairs.length ? el("div", {}, el("div", { class: "lbl", style: "margin-top:8px", text: "Частота всех типов событий JSONL" }), chipsWrap) : null,
  );
}

async function renderFeedbackTab(container, chatId) {
  const p = new URLSearchParams({ hours: String(uiState.hours), limit: "100" });
  if (chatId !== null) p.set("chat_id", String(chatId));
  let data;
  try {
    data = await apiFetch(`/api/v2/telemetry/feedback?${p.toString()}`, { abortKey: "tel_fb" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }
  const rows = data.feedback || [];
  if (!rows.length) {
    container.replaceChildren(el("div", { class: "muted", text: "Реакций, реплаев и поведенческих сигналов за выбранный период пока нет." }));
    return;
  }
  const tbl = el(
    "table",
    { class: "tbl" },
    el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", { text: "Время" }),
        el("th", { text: "Тип сигнала" }),
        el("th", { text: "Тональность" }),
        el("th", { text: "Триггер / Turn" }),
        el("th", { text: "Задержка" }),
        el("th", { text: "Превью / Эмодзи" }),
      ),
    ),
  );
  const tbody = el("tbody");
  for (const r of rows) {
    const sCls = r.sentiment === "negative" ? "danger" : (r.sentiment === "positive" || r.sentiment === "funny" || r.sentiment === "engaged") ? "ok" : "";
    tbody.appendChild(
      el(
        "tr",
        {},
        el("td", { class: "mono tabular", style: "white-space:nowrap", text: fmtTs(r.ts) }),
        el("td", {}, el("span", { class: "badge", text: r.feedback_kind })),
        el("td", {}, el("span", { class: `badge ${sCls}`, text: r.sentiment || "neutral" })),
        el("td", { class: "mono", style: "font-size:12px", text: `${r.trigger_kind || "—"} ${r.turn_id ? "· " + r.turn_id : ""}` }),
        el("td", { class: "tabular", text: `${r.delay_sec || 0}s` }),
        el("td", { text: `${r.emoji ? r.emoji + " " : ""}${r.actor_name ? r.actor_name + ": " : ""}${r.preview || ""}`.trim() || "—" }),
      ),
    );
  }
  tbl.appendChild(tbody);
  container.replaceChildren(el("div", { class: "mem-tbl-wrap" }, tbl));
}

async function renderEventsTab(container, chatId) {
  const evSel = el("select", { class: "sel", style: "width:auto; min-width:210px" });
  for (const ev of EVENT_FILTERS) {
    evSel.appendChild(el("option", { value: ev, text: ev || "Все типы событий" }));
  }
  evSel.value = uiState.evTypeFilter;

  const tidInp = el("input", {
    class: "inp mono",
    style: "width:170px",
    placeholder: "Фильтр turn_id...",
    value: uiState.evTurnFilter,
  });
  const srcSel = el(
    "select",
    { class: "sel", style: "width:auto" },
    el("option", { value: "jsonl", text: "Файл JSONL" }),
    el("option", { value: "ring", text: "RAM Ring (1500)" }),
  );
  srcSel.value = uiState.evSource;

  const rotChk = el("input", { type: "checkbox" });
  rotChk.checked = uiState.includeRotated;
  const rotLbl = el("label", { class: "row", style: "font-size:13px; cursor:pointer" }, rotChk, el("span", { text: "+ архивы .gz" }));

  const applyBtn = el("button", { type: "button", class: "btn primary sm", text: "Показать" });
  const reload = () => {
    uiState.evTypeFilter = evSel.value;
    uiState.evTurnFilter = tidInp.value.trim();
    uiState.evSource = srcSel.value;
    uiState.includeRotated = rotChk.checked;
    renderEventsTab(container, chatId);
  };
  applyBtn.addEventListener("click", reload);
  evSel.addEventListener("change", reload);
  srcSel.addEventListener("change", reload);
  tidInp.addEventListener("keydown", (e) => {
    if (e.key === "Enter") reload();
  });

  const p = new URLSearchParams({
    limit: "150",
    source: uiState.evSource,
    hours: String(uiState.hours),
    include_rotated: uiState.includeRotated ? "true" : "false",
  });
  if (chatId !== null) p.set("chat_id", String(chatId));
  if (uiState.evTypeFilter) p.set("event", uiState.evTypeFilter);
  if (uiState.evTurnFilter) p.set("turn_id", uiState.evTurnFilter);

  let data;
  try {
    data = await apiFetch(`/api/v2/telemetry/events?${p.toString()}`, { abortKey: "tel_events" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const events = data.events || [];
  const copyAllBtn = el("button", { type: "button", class: "btn sm", text: `Копировать (${events.length})` });
  copyAllBtn.addEventListener("click", () => copyJson(events, "События JSONL"));

  const list = el("div", { class: "col", style: "gap:6px; max-height:540px; overflow:auto" });
  for (const e of events) {
    list.appendChild(
      el(
        "details",
        { class: "list-item" },
        el(
          "summary",
          { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap" },
          el(
            "span",
            { class: "row" },
            el("span", { class: "mono muted", text: fmtTs(e.ts) }),
            el("span", { class: `badge ${e.ok === false ? "danger" : "accent"}`, text: e.event }),
            e.turn_id ? el("span", { class: "mono muted", style: "font-size:12px", text: `t:${e.turn_id}` }) : null,
            e.ms ? el("span", { class: "muted tabular", style: "font-size:12px", text: `${e.ms}ms` }) : null,
          ),
          el("span", { class: "mono muted", style: "font-size:11.5px; max-width:460px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap", text: JSON.stringify(e.data || e.state || {}).slice(0, 140) }),
        ),
        el("pre", { class: "code-box", style: "margin-top:8px; max-height:260px", text: JSON.stringify(e, null, 2) }),
      ),
    );
  }

  container.replaceChildren(
    el("div", { class: "row", style: "justify-content:space-between" }, el("div", { class: "row" }, evSel, tidInp, srcSel, rotLbl, applyBtn), copyAllBtn),
    events.length ? list : el("div", { class: "muted", text: "Сырых событий по этому фильтру не найдено." }),
  );
}
