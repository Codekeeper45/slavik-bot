/** Screen 6: Full-Stack Telemetry, Cost & Trend Charts, Slavik Exam Suite & Antigravity AI Reviewer (v8.8). */
import { apiFetch, el, makeSwitchRow, toast, wrapResponsiveTable } from "../api.js?v=355";
import {
  SUB_TREND_META,
  buildEvolutionPillarsStrip,
  buildEvolutionSvgChart,
  buildRadialGauge,
  buildTimelineChart,
  buildTrendSvgChart,
  buildUsageSvgChart,
  confLabel,
  copyJson,
  copyText,
  fmtBytes,
  fmtNum,
  fmtShortTs,
  fmtTs,
  formatSubsystemChips,
  scoreStatus,
  statusLabel,
  toneClass,
  toneColor,
} from "./telemetry_charts.js?v=355";
import { renderExamsTab } from "./telemetry_exams.js?v=355";
import { renderReviewerBanner, renderReviewerTab } from "./telemetry_reviewer.js?v=355";

import { inspector } from "./scene.js?v=355";
const HOURS_OPTIONS = [
  { h: 6, label: "6ч" },
  { h: 24, label: "24ч" },
  { h: 72, label: "3д" },
  { h: 168, label: "7д" },
  { h: 720, label: "30д" },
];

const RAW_TABS = [
  { key: "turns", label: "Ходы и Досье" },
  { key: "reviewer", label: "ИИ-Оценщик" },
  { key: "exams", label: "Экзамены" },
  { key: "decisions", label: "Decision-1" },
  { key: "tools", label: "Инструменты" },
  { key: "feedback", label: "Реакции и Отклик" },
  { key: "events", label: "Сырой журнал" },
];

const EVENT_FILTERS = [
  "",
  "turn_end",
  "memory_recall",
  "memory_write",
  "portrait_write",
  "memory_mutate",
  "memory_compress",
  "memory_reflect",
  "memory_system2_consolidate",
  "memory_verified_use",
  "memory_initiative_scheduled",
  "dream_completed",
  "style_coach",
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
  onlyAnomalies: false,
  decFilter: "",
  evTypeFilter: "",
  evTurnFilter: "",
  evSource: "jsonl",
  includeRotated: false,
  selectedTurnId: "",
  selectedExamId: 0,
  shadowSuite: "smoke",
  shadowGroup: "",
  shadowMediaMode: "mock",
  shadowReplayMode: "case",
  usageChartType: "bar", // "bar" | "area"
  usageMetric: "rub", // "rub" | "tokens" | "reqs"
  usageGroupBy: "model", // "model" | "sub"
  showPricingEditor: false,
  showReviewerCfg: false,
  trendMode: "evolution", // "evolution" | "live"
  trendAutoScale: true,
  trendHiddenSubs: new Set(["core_llm", "memory_graph", "tools_grounding", "decision_engine", "chat_experience", "visual_search"]),
};

export async function renderTelemetry(root, state) {
  root.innerHTML = "";
  const activeChatId = uiState.scope === "all" ? null : (state.chatId || null);
  const qsBase = (extraHours = null) => {
    const p = new URLSearchParams();
    if (activeChatId !== null) p.set("chat_id", String(activeChatId));
    p.set("hours", String(extraHours ?? uiState.hours));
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
  let latestUsage = null;
  let latestSnaps = null;

  const snapBtn = el("button", { type: "button", class: "btn sm", text: "Снять снапшот" });
  const exportBtn = el("button", { type: "button", class: "btn sm", text: "Скачать JSON" });
  exportBtn.addEventListener("click", () => {
    if (latestBenchmark) copyJson({ benchmark: latestBenchmark, usage: latestUsage }, "Качество и расход");
  });

  const ctrlBar = el(
    "div",
    { class: "card", style: "padding:14px 18px" },
    el(
      "div",
      { class: "row", style: "justify-content:space-between" },
      el("div", { class: "row" }, scopeSeg, hoursSeg),
      el("div", { class: "row" }, snapBtn, exportBtn),
    ),
  );
  root.appendChild(ctrlBar);

  const reviewerBannerHost = el("div");
  const trendHeroHost = el("div");
  const benchHost = el("div", { class: "col", style: "gap:16px" }, el("div", { class: "card muted", text: "Считаю бенчмарк, расход моделей и тренды..." }));
  const chartsHost = el("div", { class: "col", style: "gap:16px" });
  const rawHost = el("div", { class: "col", style: "gap:14px" });
  root.appendChild(reviewerBannerHost);
  root.appendChild(trendHeroHost);
  root.appendChild(benchHost);
  root.appendChild(chartsHost);
  root.appendChild(rawHost);

  snapBtn.addEventListener("click", async () => {
    snapBtn.disabled = true;
    try {
      await apiFetch("/api/v2/telemetry/snapshots", {
        method: "POST",
        body: { chat_id: activeChatId ?? 0, hours: uiState.hours, note: "manual" },
      });
      toast("Снапшот индекса сохранён", "ok");
      renderTelemetry(root, state);
    } catch (e) {
      toast(`Ошибка снапшота: ${e.message}`, "danger");
    } finally {
      snapBtn.disabled = false;
    }
  });

  try {
    const snapHours = Math.max(168, uiState.hours);
    [latestBenchmark, latestUsage, latestSnaps] = await Promise.all([
      apiFetch(`/api/v2/telemetry/benchmark?${qsBase()}`, { abortKey: "tel_bench" }),
      apiFetch(`/api/v2/telemetry/usage?${qsBase()}`, { abortKey: "tel_usage" }),
      apiFetch(`/api/v2/telemetry/snapshots?${qsBase(snapHours)}`, { abortKey: "tel_snaps" }),
    ]);
  } catch (e) {
    if (e.name === "AbortError") return;
    benchHost.replaceChildren(el("div", { class: "card err-text", text: `Ошибка загрузки телеметрии: ${e.message}` }));
    return;
  }

  const openTabAndTurn = (tabKey, turnId = "") => {
    uiState.rawTab = tabKey;
    if (turnId) uiState.selectedTurnId = turnId;
    renderRawExplorer(rawHost, latestBenchmark, activeChatId, openTabAndTurn);
    rawHost.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  renderReviewerBanner(reviewerBannerHost, latestBenchmark.reviewer || {}, activeChatId, openTabAndTurn, () => renderTelemetry(root, state), uiState);
  renderTrendHeroSection(trendHeroHost, latestSnaps);
  renderBenchmarkSection(benchHost, latestBenchmark, latestUsage);
  renderChartsSection(chartsHost, latestUsage, () => renderTelemetry(root, state));
  await renderRawExplorer(rawHost, latestBenchmark, activeChatId, openTabAndTurn);
}

function renderTrendHeroSection(host, snapData) {
  host.innerHTML = "";
  const evo = snapData?.evolution || null;
  const cur = evo?.current || null;
  const card = el("div", { class: "card col evo-card", style: "gap:14px" });
  const bodySlot = el("div", { class: "col", style: "gap:14px" });

  const modeSeg = el("div", { class: "seg-group" });
  for (const opt of [
    { k: "evolution", l: "Эволюция версий" },
    { k: "live", l: "Живые замеры" },
  ]) {
    const b = el("button", { type: "button", class: `seg-btn${uiState.trendMode === opt.k ? " active" : ""}`, text: opt.l });
    b.addEventListener("click", () => {
      uiState.trendMode = opt.k;
      modeSeg.querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      drawBody();
    });
    modeSeg.appendChild(b);
  }

  function drawBody() {
    bodySlot.innerHTML = "";
    if (uiState.trendMode === "evolution" && evo && cur) {
      const rankLbl = cur.rank?.label || "S · Автономный";
      const deltaNum = Number(evo.delta_from_start || 0);
      const deltaStr = `${deltaNum >= 0 ? "+" : ""}${deltaNum.toFixed(1)} от ${evo.first_version || "v2.1"}`;
      const adj = Array.isArray(cur.live_adjustments) && cur.live_adjustments.length
        ? ` · поправка по живым данным: ${cur.live_adjustments.join(", ")}`
        : "";

      const topRow = el(
        "div",
        { class: "evo-head" },
        el(
          "div",
          { class: "evo-head-left" },
          el("span", { class: "evo-ver mono", text: cur.version || "v9.0" }),
          el("span", { class: "muted mono tabular", style: "font-size:12.5px", text: cur.date || "" }),
          el("span", { class: "evo-rank-pill", text: rankLbl }),
          cur.commit ? el("span", { class: "badge mono", text: cur.commit }) : null,
        ),
        el(
          "div",
          { class: "evo-head-right" },
          el(
            "div",
            { class: "evo-score-wrap" },
            el("span", { class: "evo-score-val tabular", text: Number(cur.score || 0).toFixed(1) }),
            el("span", { class: "evo-score-max muted tabular", text: "/ 100" }),
            el("span", { class: "evo-delta tabular", text: deltaStr }),
          ),
          modeSeg,
        ),
      );

      const subRow = el("div", { class: "evo-summary muted", text: `${cur.summary || ""}${adj}` });
      const chart = buildEvolutionSvgChart(evo);
      const pillars = buildEvolutionPillarsStrip(evo);
      bodySlot.append(topRow, subRow, chart, pillars);
    } else {
      const scaleBtn = el("button", {
        type: "button",
        class: "btn sm",
        text: uiState.trendAutoScale ? "Масштаб: авто" : "Масштаб: 0–100",
        title: "Переключить масштаб подобран (чтобы график не лип к потолку)",
      });
      const chartHolder = el("div");
      scaleBtn.addEventListener("click", () => {
        uiState.trendAutoScale = !uiState.trendAutoScale;
        scaleBtn.textContent = uiState.trendAutoScale ? "Масштаб: авто" : "Масштаб: 0–100";
        chartHolder.replaceChildren(buildTrendSvgChart(snapData, uiState));
      });

      const legBar = el("div", { class: "chart-legend" });
      legBar.appendChild(
        el("span", { class: "chart-legend-item" }, el("span", { class: "chart-dot", style: "background:var(--mem-accent)" }), el("strong", { text: "Индекс вживую" })),
      );
      legBar.appendChild(
        el("span", { class: "chart-legend-item" }, el("span", { class: "chart-dot", style: "background:var(--series-4); transform:rotate(45deg)" }), el("span", { text: "Оценки Antigravity" })),
      );
      for (const sm of SUB_TREND_META) {
        const it = el(
          "span",
          { class: `chart-legend-item${uiState.trendHiddenSubs.has(sm.key) ? " dim" : ""}`, title: "Кликни, чтобы показать/скрыть линию подсистемы" },
          el("span", { class: "chart-dot", style: `background:${sm.color}` }),
          el("span", { text: sm.label }),
        );
        it.addEventListener("click", () => {
          if (uiState.trendHiddenSubs.has(sm.key)) uiState.trendHiddenSubs.delete(sm.key);
          else uiState.trendHiddenSubs.add(sm.key);
          it.classList.toggle("dim", uiState.trendHiddenSubs.has(sm.key));
          chartHolder.replaceChildren(buildTrendSvgChart(snapData, uiState));
        });
        legBar.appendChild(it);
      }

      const headRow = el(
        "div",
        { class: "card-head" },
        el(
          "div", {},
          el("h2", { class: "card-title", style: "margin:0", text: "Живые замеры индекса" }),
          el("div", { class: "muted", style: "font-size:12px; margin-top:2px", text: `снапшотов с трафиком: ${snapData?.count ?? 0} · оценок Antigravity: ${(snapData?.ai_reviews_points || []).length} · масштаб подобран` }),
        ),
        el("div", { class: "row" }, scaleBtn, modeSeg),
      );
      chartHolder.replaceChildren(buildTrendSvgChart(snapData, uiState));
      bodySlot.append(headRow, chartHolder, legBar);
    }
  }

  drawBody();
  card.appendChild(bodySlot);
  host.appendChild(card);
}

function renderBenchmarkSection(host, b, usage) {
  host.innerHTML = "";
  const coreM = (b.subsystems || []).find((s) => s.key === "core_llm")?.metrics || {};
  const decM = (b.subsystems || []).find((s) => s.key === "decision_engine")?.metrics || {};
  const expM = (b.subsystems || []).find((s) => s.key === "chat_experience")?.metrics || {};
  const uSum = usage?.summary || {};
  const eff = b.efficiency || {};
  const lastRev = b.reviewer?.last_review || null;
  const aiScore = lastRev ? lastRev.overall_score : null;

  const autoGauge = el(
    "div",
    { class: "bench-gauge-wrap" },
    buildRadialGauge(b.overall_index, `Оценка ${b.grade || "—"}`, b.status),
    el(
      "div",
      { class: "col", style: "gap:4px; align-items:center" },
      el("span", { class: `badge ${toneClass(b.status)}`, text: b.examiner_score != null ? `Сводный · ${statusLabel(b.status)}` : `Авто · ${statusLabel(b.status)}` }),
      el("span", {
        class: "muted tabular",
        style: "font-size:11.5px",
        text: b.runtime_index != null && b.examiner_score != null
          ? `В работе: ${b.runtime_index} · подсистем ${b.active_subsystems || 0} из 6`
          : `${b.active_subsystems || 0}/6 · ${confLabel(b.confidence)}`,
      }),
    ),
  );

  const aiDelta =
    aiScore != null && b.overall_index != null
      ? Number((Number(aiScore) - Number(b.overall_index)).toFixed(1))
      : null;
  const aiGauge = el(
    "div",
    { class: "bench-gauge-wrap" },
    buildRadialGauge(aiScore, "ANTIGRAVITY", scoreStatus(aiScore)),
    el(
      "div",
      { class: "col", style: "gap:4px; align-items:center" },
      el("span", { class: `badge ${aiScore != null ? toneClass(scoreStatus(aiScore)) : ""}`, text: aiScore != null ? "AI-Оценка" : "Ждёт ревью" }),
      el("span", {
        class: "muted tabular",
        style: "font-size:11.5px",
        text: aiDelta != null ? `Δ к авто: ${aiDelta >= 0 ? "+" : ""}${aiDelta}` : "качественный скор",
      }),
    ),
  );

  const kpiGrid = el(
    "div",
    { class: "grid-3", style: "flex:1" },
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Ходы / Аномалии" }),
      el("div", { class: "v", text: `${coreM.turns ?? 0} / ${b.anomalies_count ?? 0}` }),
      el("div", { class: "muted tabular", style: "font-size:12px", text: `ошибок: ${coreM.errors ?? 0} · раундов Ø ${eff.avg_rounds ?? 0}` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Расход за окно" }),
      el("div", { class: "v", style: "color:var(--mem-ok)", text: `${uSum.total_cost_rub ?? 0} ₽` }),
      el("div", { class: "muted tabular", style: "font-size:12px", text: `$${uSum.total_cost_usd ?? 0} · ${fmtNum(uSum.total_tokens ?? 0)} ток.` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "KV-кэш / Фазы" }),
      el("div", { class: "v", text: `${coreM.cache_hit_pct ?? 0}%` }),
      el("div", { class: "muted tabular", style: "font-size:12px", text: `память ${eff.avg_recall_ms ?? 0} · модель ${eff.avg_llm_ms ?? 0} · инструменты ${eff.avg_tools_ms ?? 0} мс` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Decision-1" }),
      el("div", { class: "v", text: `${decM.replies ?? 0} / ${decM.evaluated ?? 0}` }),
      el("div", { class: "muted tabular", style: "font-size:12px", text: `пропустил ${decM.skips ?? 0} · передумал ${decM.silent_opt_outs ?? 0}` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Отклик чата" }),
      el("div", { class: "v", text: `${expM.positive_funny ?? 0} / ${expM.replies_to_bot ?? 0}` }),
      el("div", { class: "muted", style: "font-size:12px", text: `позитив / реплаев боту` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Версия и журнал" }),
      el("div", { class: "v mono", style: "font-size:18px", text: b.bot_version || "v8.8" }),
      el("div", { class: "muted tabular", style: "font-size:12px", text: `${fmtBytes(b.storage?.total_bytes || 0)} · узлов: ${b.corpus?.active_memory_items ?? 0}` }),
    ),
  );

  const heroCard = el(
    "div",
    { class: "card" },
    el(
      "div",
      { class: "card-head" },
      el("h2", { class: "card-title", style: "margin:0", text: "Общий индекс работы Славика" }),
      el("span", { class: "muted tabular", text: `окно: ${b.hours}ч · охват: ${b.chat_id ? `чат ${b.chat_id}` : "все чаты"}` }),
    ),
    el("div", { class: "bench-hero", style: "margin-top:12px" }, autoGauge, aiGauge, kpiGrid),
  );

  heroCard.appendChild(
    el(
      "div",
      { style: "margin-top:16px" },
      el("span", { class: "lbl", style: "margin:0 0 6px; display:block", text: "Активность по интервалам (синий — чистые ходы, жёлтый — есть аномалии, красный — ошибки, серый — промолчал)" }),
      buildTimelineChart(b.timeline),
    ),
  );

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
    subGrid.appendChild(
      el(
        "div",
        { class: "card bench-sub-card" },
        el(
          "div",
          { class: "row", style: "justify-content:space-between; align-items:flex-start" },
          el(
            "div", {},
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
        el("div", { class: "bench-meter", style: "margin:10px 0 8px" }, el("span", { style: `width:${pct}%; background:${toneColor(sub.status)}` })),
        el("div", { class: "col", style: "gap:4px; margin-top:4px" }, ...chips.map((c) => el("div", { class: "muted tabular", style: "font-size:12.5px", text: `• ${c}` }))),
      ),
    );
  }
  host.appendChild(subGrid);

  // --- v9.6 Speed, Waterfall, SLA Tiers, KV-Cache by Model, Runtime Health & Chat Vibe ---
  const v96Grid = el("div", { class: "grid-2", style: "margin-top:12px" });

  // Card 1: SLA Latency Tiers & Batching Efficiency
  const slaCard = el("div", { class: "card col", style: "gap:8px" });
  const batchPct = eff.batching_efficiency_pct != null ? `${eff.batching_efficiency_pct}%` : "100%";
  slaCard.appendChild(
    el(
      "div", { class: "row", style: "justify-content:space-between" },
      el("strong", { text: "Скорость ответов (p50 / p90 / p95)" }),
      el("span", { class: "badge ok tabular", text: `Пачками ${batchPct}` }),
    ),
  );
  const wf = b.waterfall_avg_ms || {};
  slaCard.appendChild(
    el("div", {
      class: "muted tabular",
      style: "font-size:12px",
      text: `Средний ход, мс: база ${wf.pre_turn_db_ms || 0} · память ${wf.recall_ms || 0} · коуч ${wf.style_coach_ms || 0} · модель ${wf.llm_ms || 0} · инструменты ${wf.tools_ms || 0} · запуск песочницы ${wf.sandbox_boot_ms || 0}ms · Sender ${wf.sender_pacing_ms || 0}ms`,
    }),
  );
  for (const tier of b.sla_tiers || []) {
    const tone = tier.status === "ok" ? "ok" : tier.status === "warn" ? "warn" : tier.status === "breach" ? "danger" : "";
    slaCard.appendChild(
      el(
        "div", { class: "row", style: "justify-content:space-between; font-size:12.5px" },
        el("span", { text: `${tier.label} (n=${tier.samples}, цель ≤${(tier.target_ms / 1000).toFixed(1)}s)` }),
        el("span", { class: `badge ${tone} tabular`, text: tier.samples ? `${tier.p50_ms} / ${tier.p90_ms} / ${tier.p95_ms}ms · ${tier.avg_cost_rub}₽` : "нет данных" }),
      ),
    );
  }
  v96Grid.appendChild(slaCard);

  // Card 2: KV-Cache Hit Rate by Model + Live SandboxWarmPool / Disk Health
  const cacheCard = el("div", { class: "card col", style: "gap:8px" });
  const healthBadge = el("span", { class: "badge mono", text: "Песочницы: загрузка…" });
  cacheCard.appendChild(
    el(
      "div", { class: "row", style: "justify-content:space-between" },
      el("strong", { text: "Кэш по моделям и сервер" }),
      healthBadge,
    ),
  );
  const cModels = b.cache_by_model || [];
  if (cModels.length) {
    for (const cm of cModels.slice(0, 5)) {
      cacheCard.appendChild(
        el(
          "div", { class: "row", style: "justify-content:space-between; font-size:12.5px" },
          el("span", { class: "mono", text: `${cm.model} (${cm.turns})` }),
          el("span", { class: "tabular muted", text: `кэш ${cm.cache_hit_pct}% · ${cm.avg_llm_ms} мс · ${cm.cost_rub}₽` }),
        ),
      );
    }
  } else {
    cacheCard.appendChild(el("div", { class: "muted", style: "font-size:12.5px", text: "Нет вызовов моделей за период." }));
  }
  const vibeList = b.chat_vibe || [];
  if (vibeList.length) {
    const vSum = vibeList.slice(0, 3).map((v) => `${v.chat_id}: ${v.vibe_score}% (+${v.pos}/💬${v.replies}/-${v.neg})`).join(" · ");
    cacheCard.appendChild(el("div", { class: "muted tabular", style: "font-size:11.5px; margin-top:4px", text: `Настроение чатов: ${vSum}` }));
  }
  const runtimeHealthBox = el("div", { class: "col", style: "gap:5px; margin-top:4px" });
  cacheCard.appendChild(runtimeHealthBox);
  apiFetch("/api/v2/telemetry/runtime-health")
    .then((rh) => {
      const sb = rh.sandbox || {};
      const dk = rh.disk || {};
      const sq = rh.sqlite || {};
      const rt = rh.runtime || {};
      const ta = rh.toster_archive || {};
      healthBadge.textContent = `Песочниц готово ${sb.warm_ready ?? 0} из ${sb.warm_target ?? 0} (запуск ${sb.avg_boot_ms ?? 0} мс) · на диске свободно ${dk.free_gb ?? "?"} ГБ`;
      healthBadge.className = `badge ${Number(dk.used_pct || 0) >= 88 || sq.write_lock_locked ? "warn" : "ok"} mono`;
      const taTxt = !ta.configured
        ? "не настроен"
        : ta.available
          ? `OK · видео ${ta.videos_in_archive ?? 0}/${ta.videos_known ?? 0} · вект. ${ta.vectors_loaded ?? 0}`
          : `недоступен${ta.error ? ` (${ta.error})` : ""}`;
      runtimeHealthBox.replaceChildren(
        el(
          "div",
          { class: "row", style: "gap:6px; flex-wrap:wrap" },
          el("span", {
            class: `badge ${Number(sq.wal_mb || 0) >= 64 || sq.write_lock_locked ? "warn" : "ok"} mono tabular`,
            text: `База ${sq.db_mb ?? 0} МБ · журнал ${sq.wal_mb ?? 0} МБ${sq.write_lock_locked ? " · идёт запись" : ""}`,
          }),
          el("span", {
            class: "badge mono tabular",
            text: `Сейчас: ответов ${rt.active_turns_count ?? 0} · фоновых задач ${rt.bg_tasks_count ?? 0} · игр ${rt.active_games_count ?? 0}`,
          }),
          el("span", {
            class: `badge ${ta.available ? "ok" : ta.configured ? "warn" : ""} mono`,
            text: `Архив Тостера: ${taTxt}`,
          }),
        ),
      );
    })
    .catch(() => { healthBadge.textContent = "Песочницы: нет данных"; });
  v96Grid.appendChild(cacheCard);
  host.appendChild(v96Grid);
}

function renderChartsSection(host, usage, reloadFn) {
  host.innerHTML = "";
  const uSum = usage?.summary || {};

  // --- Card A: Model/Subsystem Usage & Cost Histogram (Psikom-style) ---
  const usageCard = el("div", { class: "card col", style: "gap:14px" });
  const chartSlot = el("div");
  const priceEditorSlot = el("div");

  const makeSeg = (opts, curVal, onPick) => {
    const g = el("div", { class: "seg-group" });
    for (const o of opts) {
      const b = el("button", { type: "button", class: `seg-btn${curVal === o.k ? " active" : ""}`, text: o.l });
      b.addEventListener("click", () => {
        onPick(o.k);
        g.querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        chartSlot.replaceChildren(buildUsageSvgChart(usage, uiState));
      });
      g.appendChild(b);
    }
    return g;
  };

  const priceBtn = el("button", { type: "button", class: "btn sm", text: `Тарифы (${uSum.usd_to_rub || 95} ₽/$)` });
  priceBtn.addEventListener("click", () => {
    uiState.showPricingEditor = !uiState.showPricingEditor;
    renderPriceEditor();
  });

  function renderPriceEditor() {
    priceEditorSlot.innerHTML = "";
    if (!uiState.showPricingEditor) return;
    const pcfg = usage?.pricing || { usd_to_rub: 95, models: {} };
    const rateIn = el("input", { class: "inp tabular", type: "number", step: "0.5", value: String(pcfg.usd_to_rub || 95), style: "width:90px" });
    const ta = el("textarea", {
      class: "ta mono",
      style: "min-height:140px; font-size:12px",
      text: JSON.stringify(pcfg.models || {}, null, 2),
    });
    const saveP = el("button", { type: "button", class: "btn primary sm", text: "Сохранить тарифы" });
    saveP.addEventListener("click", async () => {
      try {
        const parsedModels = JSON.parse(ta.value);
        await apiFetch("/api/v2/telemetry/pricing", {
          method: "POST",
          body: { usd_to_rub: Number(rateIn.value || 95), models: parsedModels },
        });
        toast("Тарифы обновлены", "ok");
        uiState.showPricingEditor = false;
        reloadFn();
      } catch (e) {
        toast(`Ошибка JSON/тарифов: ${e.message}`, "danger");
      }
    });
    priceEditorSlot.appendChild(
      el(
        "div",
        { class: "dossier-box col", style: "gap:8px" },
        el("div", { class: "row", style: "justify-content:space-between" }, el("div", { class: "row" }, el("span", { class: "lbl", style: "margin:0", text: "Курс USD → RUB:" }), rateIn), saveP),
        el("div", { class: "muted", style: "font-size:12px", text: "Цены в USD за 1 млн токенов (in, cached_in, out) и за картинку (per_image):" }),
        ta,
      ),
    );
  }

  usageCard.appendChild(
    el(
      "div",
      { class: "card-head" },
      el(
        "div", {},
        el("h2", { class: "card-title", style: "margin:0", text: "Расход токенов, запросов и стоимости по моделям" }),
        el("div", { class: "muted", style: "font-size:12px; margin-top:2px", text: `источник: ${usage?.source || "—"} · кэш-экономия: ${uSum.cache_hit_pct ?? 0}% · рассуждения: ${fmtNum(uSum.reasoning_tokens ?? 0)} ток.` }),
      ),
      el(
        "div",
        { class: "row" },
        makeSeg([{ k: "rub", l: "₽" }, { k: "tokens", l: "Токены" }, { k: "reqs", l: "Запросы" }], uiState.usageMetric, (k) => { uiState.usageMetric = k; }),
        makeSeg([{ k: "model", l: "Модели" }, { k: "sub", l: "Подсистемы" }], uiState.usageGroupBy, (k) => { uiState.usageGroupBy = k; }),
        makeSeg([{ k: "bar", l: "Столбцы" }, { k: "area", l: "Области" }], uiState.usageChartType, (k) => { uiState.usageChartType = k; }),
        priceBtn,
      ),
    ),
  );

  usageCard.appendChild(
    el(
      "div",
      { class: "kpi-strip-6" },
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Всего запросов" }), el("div", { class: "v", text: fmtNum(uSum.total_requests ?? 0) }), el("div", { class: "muted tabular", style: "font-size:11.5px", text: `ошибок: ${uSum.total_errors ?? 0}` })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Общий расход" }), el("div", { class: "v", style: "color:var(--mem-ok)", text: `${uSum.total_cost_rub ?? 0} ₽` }), el("div", { class: "muted tabular", style: "font-size:11.5px", text: `$${uSum.total_cost_usd ?? 0}` })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Всего токенов" }), el("div", { class: "v", text: fmtNum(uSum.total_tokens ?? 0) }), el("div", { class: "muted tabular", style: "font-size:11.5px", text: `вход ${fmtNum(uSum.input_tokens ?? 0)} / выход ${fmtNum(uSum.output_tokens ?? 0)}` })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Запросов / мин" }), el("div", { class: "v", text: String(uSum.rpm ?? 0) }), el("div", { class: "muted", style: "font-size:11.5px", text: "Запросов в минуту" })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Токенов / мин" }), el("div", { class: "v", text: fmtNum(uSum.tpm ?? 0) }), el("div", { class: "muted", style: "font-size:11.5px", text: "Токенов в минуту" })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Средний запрос" }), el("div", { class: "v", text: `${uSum.avg_rub_per_main_call ?? 0} ₽` }), el("div", { class: "muted tabular", style: "font-size:11.5px", text: `артов: ${uSum.images_count ?? 0}` })),
    ),
  );

  chartSlot.replaceChildren(buildUsageSvgChart(usage, uiState));
  usageCard.appendChild(chartSlot);
  usageCard.appendChild(priceEditorSlot);

  // Compact model breakdown table
  const mRows = usage?.by_model || [];
  if (mRows.length) {
    const tbl = el(
      "table",
      { class: "tbl" },
      el("thead", {}, el("tr", {}, el("th", { text: "Модель" }), el("th", { text: "Запр." }), el("th", { text: "Вход (кэш%)" }), el("th", { text: "Выход / рассуждения" }), el("th", { text: "Ср. ms" }), el("th", { text: "Расход ₽" }), el("th", { text: "₽ / запр." }))),
      el(
        "tbody",
        {},
        ...mRows.slice(0, 10).map((m) =>
          el(
            "tr", {},
            el("td", { class: "mono", style: "font-weight:600", text: m.name }),
            el("td", { class: "tabular", text: `${m.requests}` + (m.errors ? ` (ошибок: ${m.errors})` : "") }),
            el("td", { class: "tabular", text: `${fmtNum(m.input_tokens)} (${m.cache_pct}%)` }),
            el("td", { class: "tabular", text: `${fmtNum(m.output_tokens)}` + (m.reasoning_tokens ? ` / ${fmtNum(m.reasoning_tokens)}` : "") }),
            el("td", { class: "tabular", text: `${m.avg_ms} ms` }),
            el("td", { class: "tabular", style: "font-weight:600; color:var(--mem-ok)", text: `${m.cost_rub} ₽` }),
            el("td", { class: "tabular muted", text: `${m.avg_rub_per_req} ₽` }),
          ),
        ),
      ),
    );
    usageCard.appendChild(wrapResponsiveTable(tbl, "Расход по моделям"));
  }
  host.appendChild(usageCard);
}

async function renderRawExplorer(host, benchmark, chatId, openTabAndTurn) {
  host.innerHTML = "";
  inspector(host,chatId);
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
      loadRawTab(bodyHost, benchmark, chatId, openTabAndTurn);
    });
    tabsSeg.appendChild(b);
  }

  host.appendChild(
    el(
      "div",
      { class: "card" },
      el(
        "div",
        { class: "card-head", style: "margin-bottom:14px" },
        el("h2", { class: "card-title", style: "margin:0", text: "Инспектор ходов, Экзамены и ИИ-Оценщик" }),
        tabsSeg,
      ),
      bodyHost,
    ),
  );
  await loadRawTab(bodyHost, benchmark, chatId, openTabAndTurn);
}

async function loadRawTab(container, benchmark, chatId, openTabAndTurn) {
  container.replaceChildren(el("div", { class: "muted", text: "Загружаю данные..." }));
  const tab = uiState.rawTab;
  if (tab === "turns") {
    await renderTurnsTab(container, chatId);
  } else if (tab === "reviewer") {
    await renderReviewerTab(container, benchmark, chatId, openTabAndTurn);
  } else if (tab === "exams") {
    await renderExamsTab(container, uiState);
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
    el("option", { value: "direct", text: "Позвали или написали лично" }),
    el("option", { value: "context_ai", text: "Решил влезть сам" }),
    el("option", { value: "spontaneous", text: "Случайные (раньше)" }),
  );
  filterSel.value = uiState.triggerFilter;

  const { row: anomRow, input: anomChk } = makeSwitchRow("Только подозрительные / нерациональные", uiState.onlyAnomalies, { compact: true });

  const p = new URLSearchParams({ limit: "50" });
  if (chatId !== null) p.set("chat_id", String(chatId));
  if (uiState.triggerFilter) p.set("trigger_kind", uiState.triggerFilter);
  if (uiState.onlyAnomalies) p.set("only_anomalies", "true");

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
  anomChk.addEventListener("change", () => {
    uiState.onlyAnomalies = anomChk.checked;
    renderTurnsTab(container, chatId);
  });

  const tbl = el(
    "table",
    { class: "tbl" },
    el(
      "thead",
      {},
      el(
        "tr", {},
        el("th", { text: "Время" }),
        el("th", { text: "Триггер / Флаги" }),
        el("th", { text: "Вход → Ответ" }),
        el("th", { text: "Шаги / Тулы / Память" }),
        el("th", { text: "Токены / ₽" }),
        el("th", { text: "Время (фазы)" }),
        el("th", { text: "Отклик" }),
      ),
    ),
  );
  const tbody = el("tbody");
  for (const t of turns) {
    const tid = t.turn_id || String(t.id);
    const kind = t.trigger_kind || "direct";
    const kindCls = kind === "context_ai" ? "accent" : kind === "spontaneous" ? "warn" : "";
    const pt = Number(t.prompt_tokens || 0);
    const cat = Number(t.cached_tokens || 0);
    const ct = Number(t.completion_tokens || 0);
    const cpct = pt > 0 ? `${Math.round((100 * cat) / pt)}%` : "—";
    const steps = Array.isArray(t.steps) ? t.steps.filter((s) => s.tool && s.tool !== "final_answer") : [];
    const tcalls = Number(t.tool_calls_count || steps.length || 0);
    const rounds = Number(t.llm_rounds || 0);
    const dups = Number(t.duplicate_tool_calls || 0);
    const rec = t.recall || {};
    const admN = Array.isArray(rec.admitted_ids) ? rec.admitted_ids.length : 0;
    const fbs = Array.isArray(t.feedback) ? t.feedback : [];
    const fbTxt = fbs.map((f) => (f.emoji ? f.emoji : f.feedback_kind === "reply_to_bot" ? "↩" : f.feedback_kind)).join(" ") || "—";
    const flags = Array.isArray(t.flags) ? t.flags : [];

    const tr = el(
      "tr",
      { style: "cursor:pointer", class: uiState.selectedTurnId === tid ? "active" : "" },
      el(
        "td", { class: "mono tabular", style: "white-space:nowrap" },
        el("div", { text: fmtTs(t.ts) }),
        t.bot_version ? el("div", { class: "muted", style: "font-size:11px", text: t.bot_version }) : null,
      ),
      el(
        "td", {},
        el("span", { class: `badge ${kindCls}`, text: kind }),
        t.decision_score != null ? el("div", { class: "muted tabular", style: "font-size:11px; margin-top:2px", text: `p=${Number(t.decision_score).toFixed(2)}` }) : null,
        flags.length
          ? el("div", { style: "margin-top:4px" }, ...flags.slice(0, 3).map((fl) => el("span", { class: `flag-pill${fl === "error" || fl === "duplicate_tool_call" ? " danger" : ""}`, text: fl })))
          : null,
      ),
      el(
        "td", { style: "max-width:300px" },
        el("div", { style: "font-size:13px; font-weight:500", text: (t.trigger_text || `#${t.trigger_msg_id}`).slice(0, 88) }),
        el("div", { class: "muted", style: "font-size:12px", text: (t.final_text || (t.error ? `Ошибка: ${t.error}` : "—")).slice(0, 100) }),
      ),
      el(
        "td", { class: "tabular" },
        el("div", { style: "font-size:12px", text: `шагов ${rounds || "?"} · инструментов ${tcalls}` + (dups ? ` (повторов ${dups})` : "") + ` · фактов ${admN}` }),
        steps.length ? el("div", { class: "muted mono", style: "font-size:11px", text: steps.map((s) => s.tool).slice(0, 3).join(", ") }) : null,
      ),
      el(
        "td", { class: "tabular", style: "white-space:nowrap" },
        el("div", { style: "font-size:12.5px", text: `${fmtNum(pt + ct)} (кэш ${cpct})` }),
        el("div", { class: "muted", style: "font-size:11.5px", text: `вход ${fmtNum(pt)} / выход ${fmtNum(ct)}` + (t.cost_rub ? ` · ${t.cost_rub}₽` : "") }),
      ),
      el(
        "td", { class: "tabular", style: "white-space:nowrap" },
        el("div", { text: `${t.total_ms || 0} ms` }),
        (t.llm_ms || t.tools_ms || t.recall_ms)
          ? el("div", { class: "muted", style: "font-size:11px", text: `m:${t.recall_ms || 0} l:${t.llm_ms || 0} t:${t.tools_ms || 0}` })
          : null,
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
      el(
        "div", { class: "row" },
        filterSel,
        anomRow,
      ),
      el("span", { class: "muted", text: `Ходов: ${turns.length}. Нажми, чтобы увидеть ход целиком` }),
    ),
    turns.length ? wrapResponsiveTable(tbl, "Ходы и досье") : el("div", { class: "muted", text: "Ходов по этому фильтру пока нет." }),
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
  const copyBtn = el("button", { type: "button", class: "btn sm", text: "Копировать JSON" });
  copyBtn.addEventListener("click", () => copyJson(dos, `Досье ${dos.turn_id}`));
  const promoteBtn = el("button", { type: "button", class: "btn sm", text: "В кейс бенчмарка" });
  promoteBtn.addEventListener("click", async () => {
    try {
      const res = await apiFetch(`/api/v2/telemetry/traces/${encodeURIComponent(dos.turn_id)}/promote-case`, { method: "POST" });
      await copyJson(res.case_draft || res, `Черновик кейса ${dos.turn_id}`);
      toast("Черновик проверки скопирован", "ok");
    } catch (e) {
      toast(`Ошибка экспорта кейса: ${e.message}`, "danger");
    }
  });

  const flags = Array.isArray(tr.flags) ? tr.flags : [];
  const box = el(
    "div",
    { class: "dossier-box col", style: "gap:12px" },
    el(
      "div",
      { class: "row", style: "justify-content:space-between" },
      el(
        "div", { class: "row" },
        el("strong", { class: "mono", text: `Ход ${dos.turn_id}` }),
        el("span", { class: "badge accent", text: tr.trigger_kind || "direct" }),
        el("span", { class: "badge", text: tr.model || "—" }),
        tr.bot_version ? el("span", { class: "badge mono", text: tr.bot_version }) : null,
        (tr.phases && tr.phases.effort) ? el("span", { class: "badge mono", text: `глубина: ${tr.phases.effort}` }) : null,
        tr.anomaly_score ? el("span", { class: `badge ${tr.anomaly_score >= 40 ? "danger" : "warn"}`, text: `странность ${tr.anomaly_score}/100` }) : el("span", { class: "badge ok", text: "без проблем" }),
        tr.decision_score != null ? el("span", { class: "badge ok", text: `Decision-1: ${Number(tr.decision_score).toFixed(3)}` }) : null,
      ),
      el("div", { class: "row", style: "gap:6px" }, promoteBtn, copyBtn),
    ),
  );

  inspector(box,tr.chat_id,dos.turn_id);
  // v10.9 Full 7-Phase Waterfall bar (including StyleCoach, using theme-adaptive --series-* tokens)
  const ph = tr.phases && typeof tr.phases === "object" ? tr.phases : {};
  const wall = Math.max(1, Number(tr.total_ms || 0));
  const msPre = Number(ph.pre_turn_db_ms || 0);
  const msRec = Number(ph.recall_ms ?? tr.recall_ms ?? 0);
  const msCoach = Number(ph.style_coach_ms || 0);
  const msLlm = Number(ph.llm_ms ?? tr.llm_ms ?? 0);
  const msBoot = Number(ph.sandbox_boot_ms || 0);
  const msTools = Math.max(0, Number(ph.tools_ms ?? tr.tools_ms ?? 0) - msBoot);
  const msSend = Number(ph.sender_pacing_ms || 0);
  const pPre = Math.round((msPre / wall) * 100);
  const pRec = Math.round((msRec / wall) * 100);
  const pCoach = Math.round((msCoach / wall) * 100);
  const pLlm = Math.round((msLlm / wall) * 100);
  const pBoot = Math.round((msBoot / wall) * 100);
  const pTools = Math.round((msTools / wall) * 100);
  const pSend = Math.round((msSend / wall) * 100);
  const pOther = Math.max(0, 100 - pPre - pRec - pCoach - pLlm - pBoot - pTools - pSend);

  box.appendChild(
    el(
      "div", { class: "col", style: "gap:6px" },
      el(
        "div", { class: "row", style: "justify-content:space-between; font-size:12.5px" },
        el("span", { class: "tabular", text: `Токены: вход ${fmtNum(tr.prompt_tokens)} (из кэша ${fmtNum(tr.cached_tokens)}) · выход ${fmtNum(tr.completion_tokens)} · рассуждения ${fmtNum(tr.reasoning_tokens)} · ${tr.cost_rub || 0} ₽` }),
        el("span", { class: "tabular muted", text: `Раундов: ${tr.llm_rounds || 0} · Тулов: ${tr.tool_calls_count || 0} (ошибок ${tr.tool_errors_count || 0}, дублей ${tr.duplicate_tool_calls || 0}) · Всего: ${tr.total_ms || 0}ms` }),
      ),
      el(
        "div", { class: "phase-bar", title: `база ${msPre} мс · память ${msRec} мс · коуч ${msCoach} мс · модель ${msLlm} мс · песочница ${msBoot} мс · инструменты ${msTools} мс · отправка ${msSend} мс · Прочее ${pOther}%` },
        el("span", { style: `width:${pPre}%; background:var(--series-5)` }),
        el("span", { style: `width:${pRec}%; background:var(--series-8)` }),
        el("span", { style: `width:${pCoach}%; background:var(--series-1)` }),
        el("span", { style: `width:${pLlm}%; background:var(--series-2)` }),
        el("span", { style: `width:${pBoot}%; background:var(--series-6)` }),
        el("span", { style: `width:${pTools}%; background:var(--series-4)` }),
        el("span", { style: `width:${pSend}%; background:var(--series-3)` }),
        el("span", { style: `width:${pOther}%; background:var(--mem-border-strong)` }),
      ),
      flags.length ? el("div", {}, ...flags.map((f) => el("span", { class: "flag-pill", text: f }))) : null,
    ),
  );

  if (tr.trigger_text || tr.final_text) {
    box.appendChild(
      el(
        "div", { class: "grid-2" },
        el("div", {}, el("div", { class: "lbl", text: `Входящий триггер (#${tr.trigger_msg_id || 0})` }), el("div", { class: "code-box", style: "max-height:140px", text: tr.trigger_text || "—" })),
        el("div", {}, el("div", { class: "lbl", text: `Ответ (сообщения: ${(tr.sent_msg_ids || []).join(", ") || "—"})` }), el("div", { class: "code-box", style: "max-height:140px", text: tr.final_text || (tr.error ? `Ошибка: ${tr.error}` : tr.suppressed_reason || "—") })),
      ),
    );
  }

  // Memory Recall facts + near-miss rejected candidates
  const rec = tr.recall || {};
  const admPrev = Array.isArray(rec.admitted_previews) ? rec.admitted_previews : [];
  const rejSamp = Array.isArray(rec.rejected_sample) ? rec.rejected_sample : [];
  if (admPrev.length || rejSamp.length) {
    box.appendChild(
      el(
        "div", { class: "col", style: "gap:6px" },
        el("div", { class: "lbl", style: "margin:0", text: `Память (${rec.elapsed_ms ?? 0} мс · взято: ${admPrev.length} · отсеяно: ${rec.rejected_count ?? rejSamp.length} · по связям: ${(rec.graph_pointer_ids || []).length})` }),
        admPrev.length
          ? el("div", { class: "code-box", style: "max-height:150px", text: admPrev.map((x) => `[#${x.id} ${x.family}/${x.tier || "?"}${x.score ? ` sc=${x.score}` : ""}] ${x.stmt}`).join("\n") })
          : null,
        rejSamp.length
          ? el("details", { class: "list-item" }, el("summary", { style: "cursor:pointer; font-size:12.5px", text: `Показать отсеянное (${rejSamp.length})` }), el("pre", { class: "code-box", style: "margin-top:6px; max-height:150px", text: JSON.stringify(rejSamp, null, 2) }))
          : null,
      ),
    );
  }

  // Tool Calls with FULL args + output preview
  const toolSteps = (tr.steps || []).filter((s) => s.tool && s.tool !== "final_answer");
  if (toolSteps.length) {
    const tWrap = el("div", { class: "col", style: "gap:6px" });
    for (const st of toolSteps) {
      tWrap.appendChild(
        el(
          "div", { class: "list-item" },
          el(
            "div", { class: "row", style: "justify-content:space-between" },
            el(
              "span", { class: "row" },
              el("span", { class: "badge", text: `s${st.step}` }),
              el("strong", { class: "mono", text: st.tool }),
              el("span", { class: `badge ${st.ok === false ? "danger" : "ok"}`, text: st.ok === false ? "ERR" : "OK" }),
              st.dup ? el("span", { class: "badge danger", text: "ДУБЛЬ!" }) : null,
              el("span", { class: "muted tabular", text: `${st.ms || 0}ms · ${st.out_len || 0}ch` }),
            ),
          ),
          el("div", { class: "code-box mono", style: "margin-top:6px; max-height:110px; font-size:12px", text: `Запрос: ${st.args || "{}"}\n→ ${st.out || "(пусто)"}` }),
        ),
      );
    }
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: `Вызовы инструментов и параметры (${toolSteps.length})` }), tWrap));
  }

  if (tr.reasoning_preview) {
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: "Рассуждения модели" }), el("div", { class: "code-box", style: "max-height:170px", text: tr.reasoning_preview })));
  }

  if (Array.isArray(dos.decisions) && dos.decisions.length) {
    const dList = el("div", { class: "col", style: "gap:8px" });
    for (const d of dos.decisions) {
      dList.appendChild(
        el(
          "div", { class: "item-row" },
          el("div", { class: "row", style: "justify-content:space-between" }, el("span", { text: `${d.subsystem} → ${d.decision} (оценка ${d.score ?? "—"}, порог ${d.threshold ?? "—"}, ${d.latency_ms || 0} мс)` }), el("span", { class: "muted", text: d.reason || "" })),
          d.input_state ? el("div", { class: "code-box", style: "max-height:150px; margin-top:6px", text: d.input_state }) : null,
        ),
      );
    }
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: `Решения по этому ходу (${dos.decisions.length})` }), dList));
  }

  if (Array.isArray(dos.feedback) && dos.feedback.length) {
    box.appendChild(
      el(
        "div", {},
        el("div", { class: "lbl", text: `Отклик чата (${dos.feedback.length})` }),
        el(
          "div", { class: "row" },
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
    evWrap.appendChild(
      el(
        "details", { class: "list-item" },
        el(
          "summary", { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px" },
          el("span", { class: "row" }, el("span", { class: "mono muted", text: fmtTs(e.ts) }), el("span", { class: `badge ${e.ok === false ? "danger" : "accent"}`, text: e.event }), e.ms ? el("span", { class: "muted tabular", text: `${e.ms}ms` }) : null),
          el("span", { class: "muted mono", style: "font-size:11.5px; overflow:hidden; text-overflow:ellipsis; max-width:420px; white-space:nowrap", text: JSON.stringify(e.data || {}).slice(0, 120) }),
        ),
        el("pre", { class: "code-box", style: "margin-top:8px; max-height:240px", text: JSON.stringify(e, null, 2) }),
      ),
    );
  }
  box.appendChild(
    el("div", {}, el("div", { class: "lbl", text: `События по порядку (${evs.length})` }), evs.length ? evWrap : el("div", { class: "muted", text: "Событий для этого хода нет." })),
  );
  host.replaceChildren(box);
}

const pct100 = (v) => (v === null || v === undefined ? "—" : `${Math.round(Number(v) * 100)}%`);
const DECISION_LABEL = { reply: "Ответил", skip: "Промолчал", error: "Ошибка" };
const VETO_LABEL = { other_1on1: "Вето: говорят между собой", reply_to_other: "Вето: ответ не ему" };

/** Три оценки Decision-1 и то, что его остановило. null — оценки нет (личка или старая запись), это не ноль. */
function decisionScores(d) {
  const parts = [["ко мне", d.addressed], ["другому", d.other_1on1], ["влезть", d.reply_score]];
  if (parts.every(([, v]) => v === null || v === undefined)) return null;
  return el("div", { class: "dec-scores" }, parts.map(([label, v]) => {
    const has = v !== null && v !== undefined;
    return el("div", { class: "dec-score" },
      el("span", { class: "muted", text: label }),
      el("span", { class: "bench-meter" }, el("span", { style: `width:${has ? Math.round(Number(v) * 100) : 0}%` })),
      el("span", { class: "tabular", text: has ? `${Math.round(Number(v) * 100)}%` : "нет" }));
  }));
}

function brakeText(brake) {
  if (!brake?.active) return "";
  const mins = Math.max(1, Math.round(Number(brake.cooldown_sec || 0) / 60));
  return `Пауза ${mins} мин${brake.ignored_in_row ? `, без ответа подряд: ${brake.ignored_in_row}` : ""}`;
}

async function renderDecisionsTab(container, benchmark, chatId) {
  const decM = (benchmark.subsystems || []).find((s) => s.key === "decision_engine")?.metrics || {};
  const hist = decM.histogram || {};

  const sel = el(
    "select", { class: "sel", style: "width:auto; min-width:170px" },
    el("option", { value: "", text: "Все решения" }),
    el("option", { value: "reply", text: "Ответил" }),
    el("option", { value: "skip", text: "Промолчал" }),
    el("option", { value: "error", text: "Ошибка" }),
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

  const histEntries = Object.entries(hist);
  const maxH = Math.max(1, ...histEntries.map(([, v]) => Number(v || 0)));
  const histBox = el("div", { class: "hist-grid-5" });
  for (const [bucket, cnt] of histEntries) {
    const pct = Math.round((Number(cnt || 0) / maxH) * 100);
    histBox.appendChild(
      el(
        "div", { class: "kpi", style: "padding:10px 12px" },
        el("div", { class: "k mono", text: bucket }),
        el("div", { class: "v", style: "font-size:17px", text: String(cnt) }),
        el("div", { class: "bench-meter", style: "margin-top:6px" }, el("span", { style: `width:${pct}%; background:var(--mem-accent)` })),
      ),
    );
  }

  const list = el("div", { class: "col", style: "gap:8px" });
  for (const d of data.decisions || []) {
    const cls = d.decision === "reply" ? "ok" : d.decision === "error" ? "danger" : "";
    list.appendChild(
      el(
        "details", { class: "list-item" },
        el(
          "summary", { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap" },
          el(
            "span", { class: "row" },
            el("span", { class: "mono muted", text: fmtTs(d.ts) }),
            el("span", { class: `badge ${cls}`, text: DECISION_LABEL[d.decision] || d.decision }),
            chatId === null && d.chat_title ? el("span", { text: d.chat_title }) : null,
            VETO_LABEL[d.veto] ? el("span", { class: "badge warn", text: VETO_LABEL[d.veto] }) : null,
            brakeText(d.brake) ? el("span", { class: "badge", text: brakeText(d.brake) }) : null,
          ),
          decisionScores(d) || el("span", { class: "muted tabular", text: `оценка ${pct100(d.score)}, порог ${pct100(d.threshold)}` }),
          el("span", { class: "muted", style: "font-size:12.5px", text: (d.input_state || "").split("\n").slice(-1)[0]?.slice(0, 95) || d.reason || "" }),
        ),
        el(
          "div", { class: "col", style: "gap:8px; margin-top:8px" },
          el("div", { class: "muted", text: `Сообщение №${d.msg_id || 0} · оценка ${pct100(d.score)}, порог ${pct100(d.threshold)} · ${d.latency_ms || 0} мс · ${d.model || "модель неизвестна"} · ${d.reason || "без пояснения"}` }),
          el("div", { class: "lbl", style: "margin:0", text: "Что видел Decision-1" }),
          el("pre", { class: "code-box", text: d.input_state || "(пусто)" }),
        ),
      ),
    );
  }

  container.replaceChildren(
    histBox,
    el("div", { class: "row", style: "justify-content:space-between" }, sel, el("span", { class: "muted", text: `Записей: ${(data.decisions || []).length}. Нажми на строку, чтобы увидеть, что видел Decision-1` })),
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
    "table", { class: "tbl" },
    el("thead", {}, el("tr", {}, el("th", { text: "Инструмент" }), el("th", { text: "Вызовы" }), el("th", { text: "Ошибки" }), el("th", { text: "Ошибка %" }), el("th", { text: "Ср. ms" }), el("th", { text: "p95 ms" }))),
    el(
      "tbody", {},
      ...tools.map((t) => {
        const errCls = t.error_pct >= 25 ? "danger" : t.error_pct > 0 ? "warn" : "ok";
        return el(
          "tr", {},
          el("td", { class: "mono", style: "font-weight:600", text: t.tool }),
          el("td", { class: "tabular", text: String(t.calls) }),
          el("td", { class: "tabular", text: String(t.errors) }),
          el("td", {}, el("span", { class: `badge ${errCls} tabular`, text: `${t.error_pct}%` })),
          el("td", { class: "tabular", text: `${t.avg_ms} ms` }),
          el("td", { class: "tabular", text: `${t.p95_ms} ms` }),
        );
      }),
    ),
  );
  const evPairs = Object.entries(benchmark.event_counts || {});
  const chipsWrap = el("div", { class: "row", style: "margin-top:10px" }, ...evPairs.map(([k, v]) => el("span", { class: "badge tabular", text: `${k}: ${v}` })));
  container.replaceChildren(
    wrapResponsiveTable(tbl, "Статистика инструментов"),
    evPairs.length ? el("div", {}, el("div", { class: "lbl", style: "margin-top:8px", text: "Какие события бывают чаще" }), chipsWrap) : null,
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
    "table", { class: "tbl" },
    el("thead", {}, el("tr", {}, el("th", { text: "Время" }), el("th", { text: "Сигнал" }), el("th", { text: "Тон / Эмодзи" }), el("th", { text: "Ход" }), el("th", { text: "Задержка" }), el("th", { text: "Кто / Превью" }))),
    el(
      "tbody", {},
      ...rows.map((f) => {
        const sCls = f.sentiment === "negative" ? "danger" : f.sentiment === "positive" || f.sentiment === "funny" || f.sentiment === "engaged" ? "ok" : "";
        return el(
          "tr", {},
          el("td", { class: "mono tabular", style: "white-space:nowrap", text: fmtTs(f.ts) }),
          el("td", { class: "mono", text: f.feedback_kind }),
          el("td", {}, el("span", { class: `badge ${sCls}`, text: `${f.sentiment || "—"} ${f.emoji || ""}`.trim() })),
          el("td", { class: "mono muted", style: "font-size:12px", text: `${f.trigger_kind || "—"} · ${f.turn_id || "—"}` }),
          el("td", { class: "tabular", text: `+${f.delay_sec || 0}s` }),
          el("td", { style: "max-width:300px", text: `${f.actor_name || f.actor_user_id || ""}${f.preview ? `: ${f.preview.slice(0, 90)}` : ""}` }),
        );
      }),
    ),
  );
  container.replaceChildren(wrapResponsiveTable(tbl, "Реакции и отклик чата"));
}

async function renderEventsTab(container, chatId) {
  const evSel = el(
    "select", { class: "sel", style: "width:auto; min-width:210px" },
    ...EVENT_FILTERS.map((ev) => el("option", { value: ev, text: ev || "Все типы событий" })),
  );
  evSel.value = uiState.evTypeFilter;

  const turnIn = el("input", { class: "inp mono", placeholder: "Номер хода", value: uiState.evTurnFilter, style: "width:170px" });
  const srcSel = el(
    "select", { class: "sel", style: "width:auto" },
    el("option", { value: "jsonl", text: "На диске" }),
    el("option", { value: "ring", text: "В памяти" }),
  );
  srcSel.value = uiState.evSource;

  const { row: rotRow, input: rotChk } = makeSwitchRow("+ .gz архивы", uiState.includeRotated, { compact: true });
  const applyBtn = el("button", { type: "button", class: "btn primary sm", text: "Показать" });
  const reload = () => {
    uiState.evTypeFilter = evSel.value;
    uiState.evTurnFilter = turnIn.value.trim();
    uiState.evSource = srcSel.value;
    uiState.includeRotated = rotChk.checked;
    renderEventsTab(container, chatId);
  };
  applyBtn.addEventListener("click", reload);
  evSel.addEventListener("change", reload);
  srcSel.addEventListener("change", reload);

  const p = new URLSearchParams({ limit: "150", source: uiState.evSource, hours: String(uiState.hours) });
  if (chatId !== null) p.set("chat_id", String(chatId));
  if (uiState.evTypeFilter) p.set("event", uiState.evTypeFilter);
  if (uiState.evTurnFilter) p.set("turn_id", uiState.evTurnFilter);
  if (uiState.includeRotated) p.set("include_rotated", "true");

  let data;
  try {
    data = await apiFetch(`/api/v2/telemetry/events?${p.toString()}`, { abortKey: "tel_events" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const events = data.events || [];
  const copyAllBtn = el("button", { type: "button", class: "btn sm", text: `Копировать (${events.length})` });
  copyAllBtn.addEventListener("click", () => copyJson(events, "Сырой журнал"));

  const list = el("div", { class: "col", style: "gap:6px" });
  for (const e of events) {
    list.appendChild(
      el(
        "details", { class: "list-item" },
        el(
          "summary", { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap" },
          el(
            "span", { class: "row" },
            el("span", { class: "mono muted", text: fmtTs(e.ts) }),
            el("span", { class: `badge ${e.ok === false ? "danger" : "accent"}`, text: e.event }),
            e.turn_id ? el("span", { class: "mono muted", style: "font-size:11.5px", text: e.turn_id }) : null,
            e.ms ? el("span", { class: "muted tabular", text: `${e.ms}ms` }) : null,
          ),
          el("span", { class: "muted mono", style: "font-size:11.5px; overflow:hidden; text-overflow:ellipsis; max-width:440px; white-space:nowrap", text: JSON.stringify(e.data || {}).slice(0, 120) }),
        ),
        el("pre", { class: "code-box", style: "margin-top:8px; max-height:260px", text: JSON.stringify(e, null, 2) }),
      ),
    );
  }

  container.replaceChildren(
    el(
      "div", { class: "row", style: "justify-content:space-between" },
      el("div", { class: "row" }, evSel, turnIn, srcSel, rotRow, applyBtn),
      copyAllBtn,
    ),
    list.children.length ? list : el("div", { class: "muted", text: "Событий по фильтру не найдено." }),
  );
}
