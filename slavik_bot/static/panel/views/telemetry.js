/** Screen 6: Full-Stack Telemetry, Cost & Trend Charts, Slavik Exam Suite & Antigravity AI Reviewer (v8.8). */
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
  { key: "reviewer", label: "ИИ-Оценщик" },
  { key: "exams", label: "Экзамены" },
  { key: "decisions", label: "Decision-1" },
  { key: "tools", label: "Инструменты" },
  { key: "feedback", label: "Реакции и Отклик" },
  { key: "events", label: "Сырые JSONL" },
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

const SERIES_COLORS = [
  "#0EA5E9",
  "#2952FF",
  "#10B981",
  "#F59E0B",
  "#8B5CF6",
  "#EC4899",
  "#EF4444",
  "#14B8A6",
];

const SUB_TREND_META = [
  { key: "core_llm", label: "Ядро/LLM", color: "#2952FF" },
  { key: "memory_graph", label: "Память/Граф", color: "#10B981" },
  { key: "tools_grounding", label: "Тулы/Ссылки", color: "#F59E0B" },
  { key: "decision_engine", label: "Decision-1", color: "#8B5CF6" },
  { key: "chat_experience", label: "Отклик чата", color: "#EC4899" },
  { key: "visual_search", label: "Визуал/Арт", color: "#14B8A6" },
];

const AI_CRITERIA_LABELS = {
  tool_rationality: "Рациональность тулов",
  memory_quality: "Память и точность фактов",
  decision_precision: "Точность Decision-1",
  persona_antislop: "Живость и анти-слоп",
  token_efficiency: "Экономичность (токены/время)",
};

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
  usageChartType: "bar", // "bar" | "area"
  usageMetric: "rub", // "rub" | "tokens" | "reqs"
  usageGroupBy: "model", // "model" | "sub"
  showPricingEditor: false,
  showReviewerCfg: false,
  trendHiddenSubs: new Set(["core_llm", "memory_graph", "tools_grounding", "decision_engine", "chat_experience", "visual_search"]),
};

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}, children = []) {
  const n = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== undefined && v !== null) n.setAttribute(k, String(v));
  }
  for (const ch of children) {
    if (ch) n.appendChild(ch);
  }
  return n;
}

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

function fmtShortTs(ts) {
  if (!ts) return "—";
  try {
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleString("ru-RU", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  } catch {
    return String(ts);
  }
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString("ru-RU");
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

function scoreStatus(sc) {
  if (sc === null || sc === undefined) return "nodata";
  const v = Number(sc);
  if (v >= 80) return "ok";
  if (v >= 60) return "warn";
  return "danger";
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

async function copyText(txt, label = "Текст") {
  try {
    await navigator.clipboard.writeText(String(txt || ""));
    toast(`${label} скопирован в буфер`, "ok");
  } catch {
    toast("Не удалось скопировать в буфер", "warn");
  }
}

async function copyJson(obj, label = "JSON") {
  await copyText(JSON.stringify(obj, null, 2), label);
}

function buildRadialGauge(score, subLabel, status) {
  const val = score === null || score === undefined ? 0 : Math.max(0, Math.min(100, Number(score)));
  const r = 46;
  const circ = 2 * Math.PI * r;
  const dash = (val / 100) * circ;
  const color = toneColor(status);

  const svg = svgEl("svg", { viewBox: "0 0 112 112", class: "bench-gauge" });
  svg.appendChild(svgEl("circle", { cx: 56, cy: 56, r, fill: "none", stroke: "var(--mem-tile)", "stroke-width": 9 }));
  if (score !== null && score !== undefined) {
    svg.appendChild(
      svgEl("circle", {
        cx: 56, cy: 56, r, fill: "none", stroke: color, "stroke-width": 9,
        "stroke-linecap": "round",
        "stroke-dasharray": `${dash.toFixed(1)} ${circ.toFixed(1)}`,
        transform: "rotate(-90 56 56)",
      }),
    );
  }
  const tVal = svgEl("text", { x: 56, y: 55, "text-anchor": "middle", class: "bench-gauge-val" });
  tVal.textContent = score === null || score === undefined ? "—" : String(Math.round(val));
  svg.appendChild(tVal);
  const tSub = svgEl("text", { x: 56, y: 74, "text-anchor": "middle", class: "bench-gauge-grade", fill: color });
  tSub.textContent = subLabel || "—";
  svg.appendChild(tSub);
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
    const aCnt = Number(b.anomalies || 0);
    const sCnt = Number(b.decisions_skip || 0);
    const hTurn = Math.max(tCnt > 0 ? 6 : 2, Math.round((tCnt / maxVal) * 56));
    const hSkip = Math.round((sCnt / maxVal) * 32);
    const barCls = eCnt > 0 ? "bench-bar-err" : aCnt > 0 ? "bench-bar-anom" : "bench-bar-turn";
    const col = el(
      "div",
      {
        class: "bench-spark-col",
        title: `${b.label} · ходы: ${tCnt} (аномалий: ${aCnt}, ошибок: ${eCnt}), кэш: ${b.cache_pct}%, dec reply/skip: ${b.decisions_reply}/${sCnt}`,
      },
      el(
        "div",
        { class: "bench-spark-bars" },
        sCnt > 0 ? el("span", { class: "bench-bar-skip", style: `height:${Math.max(4, hSkip)}px` }) : null,
        el("span", { class: barCls, style: `height:${hTurn}px` }),
      ),
      el("span", { class: "bench-spark-lbl tabular", text: b.label }),
    );
    wrap.appendChild(col);
  }
  return wrap;
}

function buildUsageSvgChart(usage) {
  const buckets = Array.isArray(usage?.buckets) ? usage.buckets : [];
  if (!buckets.length) return el("div", { class: "muted", text: "Нет данных расхода за выбранный период." });

  const isModel = uiState.usageGroupBy === "model";
  const metric = uiState.usageMetric; // "rub" | "tokens" | "reqs"
  const field = isModel
    ? (metric === "rub" ? "by_model_rub" : metric === "tokens" ? "by_model_tokens" : "by_model_reqs")
    : (metric === "rub" ? "by_sub_rub" : metric === "tokens" ? "by_sub_tokens" : "by_sub_reqs");

  const aggList = isModel ? (usage.by_model || []) : (usage.by_subsystem || []);
  const seriesNames = aggList.slice(0, 7).map((x) => x.name);
  if (!seriesNames.length) {
    return el("div", { class: "muted", text: "Расход за выбранное окно равен 0." });
  }

  const totals = buckets.map((b) => {
    const mp = b[field] || {};
    return seriesNames.reduce((acc, sn) => acc + Number(mp[sn] || 0), 0);
  });
  const maxVal = Math.max(metric === "rub" ? 0.05 : 1, ...totals);

  const W = 760;
  const H = 205;
  const padL = 52;
  const padR = 14;
  const padT = 14;
  const padB = 28;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart-svg" });

  // Horizontal gridlines (4 ticks)
  for (let gi = 0; gi <= 4; gi++) {
    const frac = gi / 4;
    const y = padT + plotH * (1 - frac);
    const v = maxVal * frac;
    svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: W - padR, y2: y, stroke: "var(--mem-border)", "stroke-width": 1 }));
    const lbl = svgEl("text", { x: padL - 7, y: y + 3.5, "text-anchor": "end", fill: "var(--mem-subtle)", "font-size": 10.5 });
    lbl.textContent = metric === "rub"
      ? `${v < 1 ? v.toFixed(2) : v.toFixed(1)}₽`
      : v >= 1_000_000 ? `${(v / 1_000_000).toFixed(1)}M` : v >= 1000 ? `${Math.round(v / 1000)}k` : String(Math.round(v));
    svg.appendChild(lbl);
  }

  const n = buckets.length;
  const stepX = plotW / Math.max(1, n);

  if (uiState.usageChartType === "area") {
    // Stacked area chart
    const prevTop = new Array(n).fill(0);
    seriesNames.forEach((sn, si) => {
      const col = SERIES_COLORS[si % SERIES_COLORS.length];
      const curTop = buckets.map((b, bi) => prevTop[bi] + Number((b[field] || {})[sn] || 0));
      const ptsTop = curTop.map((v, bi) => {
        const x = padL + (bi + 0.5) * stepX;
        const y = padT + plotH - (v / maxVal) * plotH;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      });
      const ptsBot = prevTop.map((v, bi) => {
        const x = padL + (bi + 0.5) * stepX;
        const y = padT + plotH - (v / maxVal) * plotH;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      }).reverse();
      svg.appendChild(svgEl("polygon", { points: [...ptsTop, ...ptsBot].join(" "), fill: col, "fill-opacity": 0.34 }));
      svg.appendChild(svgEl("polyline", { points: ptsTop.join(" "), fill: "none", stroke: col, "stroke-width": 2 }));
      for (let bi = 0; bi < n; bi++) prevTop[bi] = curTop[bi];
    });
    // Interactive hover points
    buckets.forEach((b, bi) => {
      const x = padL + (bi + 0.5) * stepX;
      const y = padT + plotH - (totals[bi] / maxVal) * plotH;
      const dot = svgEl("circle", { cx: x, cy: y, r: totals[bi] > 0 ? 3.5 : 2, fill: SERIES_COLORS[0] });
      const ttl = svgEl("title");
      ttl.textContent = `${b.label} · ${b.cost_rub} ₽ · ${fmtNum(b.tokens)} ток. · ${b.requests} запр.`;
      dot.appendChild(ttl);
      svg.appendChild(dot);
    });
  } else {
    // Stacked bars (Orbitum #745218 style!)
    const barW = Math.max(8, Math.min(34, stepX * 0.68));
    buckets.forEach((b, bi) => {
      const x = padL + bi * stepX + (stepX - barW) / 2;
      let accH = 0;
      const mp = b[field] || {};
      seriesNames.forEach((sn, si) => {
        const v = Number(mp[sn] || 0);
        if (v <= 0) return;
        const hSeg = Math.max(1.5, (v / maxVal) * plotH);
        const y = padT + plotH - accH - hSeg;
        accH += hSeg;
        const rect = svgEl("rect", {
          x: x.toFixed(1),
          y: y.toFixed(1),
          width: barW.toFixed(1),
          height: hSeg.toFixed(1),
          rx: 2,
          fill: SERIES_COLORS[si % SERIES_COLORS.length],
        });
        const ttl = svgEl("title");
        ttl.textContent = `${b.label} · ${sn}: ${metric === "rub" ? `${v} ₽` : fmtNum(v)}\nИтого бакет: ${b.cost_rub} ₽ · ${fmtNum(b.tokens)} ток. · ${b.requests} запр.`;
        rect.appendChild(ttl);
        svg.appendChild(rect);
      });
    });
  }

  // X-axis labels (every 2nd when >14 buckets)
  const stride = n > 16 ? 3 : n > 10 ? 2 : 1;
  buckets.forEach((b, bi) => {
    if (bi % stride !== 0 && bi !== n - 1) return;
    const x = padL + (bi + 0.5) * stepX;
    const tx = svgEl("text", { x, y: H - 7, "text-anchor": "middle", fill: "var(--mem-subtle)", "font-size": 10 });
    tx.textContent = b.label;
    svg.appendChild(tx);
  });

  const legend = el("div", { class: "chart-legend" });
  seriesNames.forEach((sn, si) => {
    const it = aggList.find((x) => x.name === sn);
    const valStr = it
      ? (metric === "rub" ? `${it.cost_rub} ₽` : metric === "tokens" ? fmtNum(it.total_tokens) : `${it.requests}`)
      : "";
    legend.appendChild(
      el(
        "span",
        { class: "chart-legend-item" },
        el("span", { class: "chart-dot", style: `background:${SERIES_COLORS[si % SERIES_COLORS.length]}` }),
        el("span", { class: "mono", text: sn }),
        valStr ? el("span", { class: "tabular muted", text: `(${valStr})` }) : null,
      ),
    );
  });

  return el("div", {}, el("div", { class: "chart-svg-wrap" }, svg), legend);
}

function buildTrendSvgChart(snapData) {
  const snaps = Array.isArray(snapData?.snapshots) ? snapData.snapshots : [];
  const aiPts = Array.isArray(snapData?.ai_reviews_points) ? snapData.ai_reviews_points : [];
  if (!snaps.length) {
    return el("div", { class: "muted", text: "Снапшотов индекса пока нет — нажми «Снять снапшот», и дальше бот будет писать их автоматически каждый час и при смене коммита." });
  }

  const W = 760;
  const H = 205;
  const padL = 38;
  const padR = 16;
  const padT = 18;
  const padB = 28;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const minTs = Number(snaps[0].ts || 0);
  const maxTs = Math.max(minTs + 60, Number(snaps[snaps.length - 1].ts || minTs + 60));
  const xFor = (ts, idx) => {
    if (snaps.length === 1) return padL + plotW / 2;
    if (maxTs > minTs) return padL + ((Number(ts) - minTs) / (maxTs - minTs)) * plotW;
    return padL + (idx / (snaps.length - 1)) * plotW;
  };
  const yFor = (val) => padT + plotH - (Math.max(0, Math.min(100, Number(val || 0))) / 100) * plotH;

  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart-svg" });

  // Horizontal 0..100 gridlines
  for (const tick of [0, 25, 50, 75, 100]) {
    const y = yFor(tick);
    svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: W - padR, y2: y, stroke: "var(--mem-border)", "stroke-width": 1 }));
    const lbl = svgEl("text", { x: padL - 6, y: y + 3.5, "text-anchor": "end", fill: "var(--mem-subtle)", "font-size": 10 });
    lbl.textContent = String(tick);
    svg.appendChild(lbl);
  }

  // Version change vertical markers
  let prevVer = "";
  snaps.forEach((s, i) => {
    const v = String(s.bot_version || "");
    if (v && v !== prevVer) {
      const x = xFor(s.ts, i);
      if (i > 0) {
        svg.appendChild(svgEl("line", { x1: x, y1: padT, x2: x, y2: padT + plotH, stroke: "var(--mem-border-strong)", "stroke-dasharray": "3 3", "stroke-width": 1 }));
      }
      const vt = svgEl("text", { x: x + 3, y: padT + 9, fill: "var(--mem-subtle)", "font-size": 9.5, class: "mono" });
      vt.textContent = v;
      svg.appendChild(vt);
      prevVer = v;
    }
  });

  // Optional subsystem trend lines
  for (const sm of SUB_TREND_META) {
    if (uiState.trendHiddenSubs.has(sm.key)) continue;
    const pts = [];
    snaps.forEach((s, i) => {
      const sv = (s.subsystems || {})[sm.key];
      if (sv !== null && sv !== undefined) pts.push(`${xFor(s.ts, i).toFixed(1)},${yFor(sv).toFixed(1)}`);
    });
    if (pts.length >= 2) {
      svg.appendChild(svgEl("polyline", { points: pts.join(" "), fill: "none", stroke: sm.color, "stroke-width": 1.6, "stroke-opacity": 0.78 }));
    }
  }

  // Main Overall Slavik Index line + area fill
  const mainPts = [];
  snaps.forEach((s, i) => {
    if (s.overall_index !== null && s.overall_index !== undefined) {
      mainPts.push({ x: xFor(s.ts, i), y: yFor(s.overall_index), s });
    }
  });
  if (mainPts.length >= 2) {
    const polyLine = mainPts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    const areaPts = `${mainPts[0].x.toFixed(1)},${(padT + plotH).toFixed(1)} ${polyLine} ${mainPts[mainPts.length - 1].x.toFixed(1)},${(padT + plotH).toFixed(1)}`;
    svg.appendChild(svgEl("polygon", { points: areaPts, fill: "var(--mem-accent)", "fill-opacity": 0.12 }));
    svg.appendChild(svgEl("polyline", { points: polyLine, fill: "none", stroke: "var(--mem-accent)", "stroke-width": 2.6 }));
  }
  for (const p of mainPts) {
    const dot = svgEl("circle", { cx: p.x, cy: p.y, r: 4, fill: "var(--mem-accent)", stroke: "var(--mem-card)", "stroke-width": 1.5 });
    const ttl = svgEl("title");
    ttl.textContent = `${fmtShortTs(p.s.ts)} (${p.s.bot_version || "—"}) · Индекс: ${p.s.overall_index} (${p.s.grade}) · ходов: ${p.s.turns_count}, аномалий: ${p.s.anomalies_count}, расход: ${p.s.total_cost_rub}₽` + (p.s.note ? ` [${p.s.note}]` : "");
    dot.appendChild(ttl);
    svg.appendChild(dot);
  }

  // Antigravity AI Review score diamonds overlaid on timeline!
  for (const ap of aiPts) {
    if (ap.overall_score === null || ap.overall_score === undefined) continue;
    const tsClamped = Math.max(minTs, Math.min(maxTs, Number(ap.ts || maxTs)));
    const x = snaps.length === 1 ? padL + plotW / 2 + 12 : padL + ((tsClamped - minTs) / (maxTs - minTs)) * plotW;
    const y = yFor(ap.overall_score);
    const diamond = svgEl("polygon", {
      points: `${x},${y - 6} ${x + 6},${y} ${x},${y + 6} ${x - 6},${y}`,
      fill: "#F59E0B",
      stroke: "var(--mem-card)",
      "stroke-width": 1.5,
    });
    const ttl = svgEl("title");
    ttl.textContent = `ИИ-Оценщик (Antigravity) #${ap.id} · ${fmtShortTs(ap.ts)} (${ap.bot_version}): AI-Score ${ap.overall_score}/100 (Авто-Индекс тогда: ${ap.auto_index ?? "—"})`;
    diamond.appendChild(ttl);
    svg.appendChild(diamond);
  }

  // X-axis start/mid/end dates
  const xMarks = snaps.length >= 3 ? [0, Math.floor(snaps.length / 2), snaps.length - 1] : snaps.map((_, i) => i);
  for (const idx of new Set(xMarks)) {
    const s = snaps[idx];
    const tx = svgEl("text", { x: xFor(s.ts, idx), y: H - 6, "text-anchor": "middle", fill: "var(--mem-subtle)", "font-size": 10 });
    tx.textContent = fmtShortTs(s.ts);
    svg.appendChild(tx);
  }

  return el("div", { class: "chart-svg-wrap" }, svg);
}

function formatSubsystemChips(sub) {
  const m = sub.metrics || {};
  const chips = [];
  if (sub.key === "core_llm") {
    chips.push(`ходов: ${m.turns ?? 0} · аномалий: ${m.anomalies ?? 0} · ошибок: ${m.errors ?? 0}`);
    chips.push(`p50: ${m.p50_ms ?? 0}ms · p95: ${m.p95_ms ?? 0}ms · KV-кэш: ${m.cache_hit_pct ?? 0}%`);
    chips.push(`ср. раундов: ${m.avg_rounds ?? 0} · тулов/ход: ${m.avg_tools ?? 0}` + (m.dup_tools ? ` · дублей: ${m.dup_tools}` : ""));
    if (m.prompt_tokens || m.completion_tokens) {
      chips.push(`токены: in ${fmtNum(m.prompt_tokens)} / out ${fmtNum(m.completion_tokens)}` + (m.reasoning_tokens ? ` / reas ${fmtNum(m.reasoning_tokens)}` : ""));
    }
    if (m.fallbacks) chips.push(`fallback: ${m.fallbacks}`);
  } else if (sub.key === "memory_graph") {
    chips.push(`recall: ${m.recalls ?? 0} (p95: ${m.p95_ms ?? 0}ms)`);
    if (m.hit_rate_pct !== null && m.hit_rate_pct !== undefined) chips.push(`hit-rate: ${m.hit_rate_pct}%`);
    chips.push(`admitted Ø: ${m.avg_admitted ?? 0} · near-miss Ø: ${m.avg_near_miss ?? 0}`);
    chips.push(`записи: ${m.writes ?? 0} · verified: ${m.verified_uses ?? 0}`);
    chips.push(`база: ${m.active_items ?? 0} узл. / ${m.active_edges ?? 0} рёбер`);
  } else if (sub.key === "tools_grounding") {
    chips.push(`вызовов: ${m.tool_calls ?? 0} (ошибок: ${m.tool_errors ?? 0}, дублей: ${m.dup_tool_calls ?? 0})`);
    if (m.tool_ok_pct !== null && m.tool_ok_pct !== undefined) chips.push(`точность: ${m.tool_ok_pct}%`);
    chips.push(`ссылки #id: ${m.link_integrity_pct ?? 100}% (битых: ${m.unlinked_broken ?? 0}/${m.candidate_links ?? 0})`);
    if (m.grounding_retries) chips.push(`grounding retry: ${m.grounding_retries}`);
  } else if (sub.key === "decision_engine") {
    chips.push(`оценок: ${m.evaluated ?? 0} (reply ${m.replies ?? 0} / skip ${m.skips ?? 0} / err ${m.errors ?? 0})`);
    chips.push(`ср. время: ${m.avg_ms ?? 0}ms · [SILENT]: ${m.silent_opt_outs ?? 0}`);
    if (m.autonomous_engaged_pct !== null && m.autonomous_engaged_pct !== undefined) {
      chips.push(`отклик авто-ходов: ${m.autonomous_engaged_pct}%`);
    }
  } else if (sub.key === "chat_experience") {
    chips.push(`сигналов: ${m.total_signals ?? 0}`);
    chips.push(`реакции +/${m.positive_funny ?? 0} · −/${m.negative ?? 0} · ~/${m.neutral ?? 0}`);
    chips.push(`реплаев боту: ${m.replies_to_bot ?? 0} · удал.: ${m.self_deletes ?? 0}`);
  } else if (sub.key === "visual_search") {
    chips.push(`vector: ${m.vector_searches ?? 0}` + (m.vector_hit_pct != null ? ` (${m.vector_hit_pct}% hits)` : ""));
    chips.push(`арты: ${m.art_ok ?? 0}/${m.art_jobs ?? 0} ok`);
    chips.push(`RefEngine: ${m.ref_searches ?? 0} (ловушек: ${m.caption_traps_caught ?? 0})`);
    chips.push(`safety: ${m.image_safety_checks ?? 0} · vec: ${m.vec_indexed_rows ?? 0}`);
  }
  return chips;
}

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
  const exportBtn = el("button", { type: "button", class: "btn sm", text: "Экспорт JSON" });
  exportBtn.addEventListener("click", () => {
    if (latestBenchmark) copyJson({ benchmark: latestBenchmark, usage: latestUsage }, "Бенчмарк+Расход JSON");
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
  const benchHost = el("div", { class: "col", style: "gap:16px" }, el("div", { class: "card muted", text: "Считаю бенчмарк, расход моделей и тренды..." }));
  const chartsHost = el("div", { class: "col", style: "gap:16px" });
  const rawHost = el("div", { class: "col", style: "gap:14px" });
  root.appendChild(reviewerBannerHost);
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

  renderReviewerBanner(reviewerBannerHost, latestBenchmark.reviewer || {}, activeChatId, openTabAndTurn, () => renderTelemetry(root, state));
  renderBenchmarkSection(benchHost, latestBenchmark, latestUsage);
  renderChartsSection(chartsHost, latestUsage, latestSnaps, () => renderTelemetry(root, state));
  await renderRawExplorer(rawHost, latestBenchmark, activeChatId, openTabAndTurn);
}

function renderReviewerBanner(host, rev, chatId, openTabAndTurn, reloadFn) {
  host.innerHTML = "";
  const turns = Number(rev.unreviewed_turns || 0);
  const thrT = Math.max(1, Number(rev.threshold_turns || 25));
  const anom = Number(rev.unreviewed_anomalies || 0);
  const thrA = Math.max(1, Number(rev.threshold_anomalies || 6));
  const pct = Math.min(100, Math.round(Math.max(turns / thrT, anom / thrA) * 100));
  const ready = Boolean(rev.needs_review);

  const copyPromptBtn = el("button", {
    type: "button",
    class: ready ? "btn primary sm" : "btn sm",
    text: "Скопировать команду для Antigravity",
  });
  copyPromptBtn.addEventListener("click", () => copyText(rev.prompt_for_antigravity || "Проведи ИИ-ревью Славика", "Команда для Antigravity"));

  const copyMdBtn = el("button", { type: "button", class: "btn sm", text: "Пакет MD" });
  copyMdBtn.addEventListener("click", async () => {
    const qs = new URLSearchParams({ format: "md" });
    if (chatId !== null) qs.set("chat_id", String(chatId));
    try {
      const resp = await fetch(`/api/v2/telemetry/review-pack?${qs.toString()}`, { credentials: "same-origin" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      await copyText(await resp.text(), "Пакет ревью (Markdown)");
    } catch (e) {
      toast(`Ошибка пакета: ${e.message}`, "danger");
    }
  });

  const openRevTabBtn = el("button", { type: "button", class: "btn sm", text: "Вкладка ИИ-Оценщик" });
  openRevTabBtn.addEventListener("click", () => openTabAndTurn("reviewer"));

  const cfgBtn = el("button", { type: "button", class: "btn sm", text: "Пороги" });
  const cfgHost = el("div");
  cfgBtn.addEventListener("click", () => {
    uiState.showReviewerCfg = !uiState.showReviewerCfg;
    renderCfg();
  });

  function renderCfg() {
    cfgHost.innerHTML = "";
    if (!uiState.showReviewerCfg) return;
    const inT = el("input", { class: "inp tabular", type: "number", min: "5", max: "500", value: String(thrT), style: "width:84px" });
    const inA = el("input", { class: "inp tabular", type: "number", min: "1", max: "100", value: String(thrA), style: "width:76px" });
    const chkDm = el("input", { type: "checkbox" });
    chkDm.checked = Boolean(rev.dm_enabled);
    const saveB = el("button", { type: "button", class: "btn primary sm", text: "Сохранить пороги" });
    saveB.addEventListener("click", async () => {
      try {
        await apiFetch("/api/v2/telemetry/reviews/config", {
          method: "POST",
          body: { threshold_turns: Number(inT.value || 25), threshold_anomalies: Number(inA.value || 6), dm_enabled: chkDm.checked },
        });
        toast("Пороги ИИ-Оценщика обновлены", "ok");
        uiState.showReviewerCfg = false;
        reloadFn();
      } catch (e) {
        toast(`Ошибка: ${e.message}`, "danger");
      }
    });
    cfgHost.appendChild(
      el(
        "div",
        { class: "row", style: "margin-top:6px; padding-top:8px; border-top:1px solid var(--mem-border)" },
        el("span", { class: "muted", style: "font-size:12.5px", text: "Звать каждые" }),
        inT,
        el("span", { class: "muted", style: "font-size:12.5px", text: "ходов или при ≥" }),
        inA,
        el("span", { class: "muted", style: "font-size:12.5px", text: "аномалиях ·" }),
        el("label", { class: "row", style: "gap:5px; font-size:12.5px; cursor:pointer" }, chkDm, el("span", { text: "Тихий DM в Telegram (1/сут)" })),
        saveB,
      ),
    );
  }
  renderCfg();

  const headline = ready
    ? `Пора позвать ИИ-Оценщика (Antigravity): ${(rev.reasons || []).join(" · ")}`
    : `ИИ-Оценщик (Antigravity) · до следующего ревью: ${turns}/${thrT} ходов · аномалий: ${anom}/${thrA}`;

  host.appendChild(
    el(
      "div",
      { class: `reviewer-banner${ready ? " ready" : ""}` },
      el(
        "div",
        { class: "row", style: "justify-content:space-between" },
        el(
          "div",
          { class: "row", style: "gap:8px" },
          el("span", { class: `badge ${ready ? "warn" : "accent"}`, text: ready ? "НУЖНО РЕВЬЮ" : "ОЧЕРЕДЬ РЕВЬЮ" }),
          el("strong", { style: "font-size:14px", text: headline }),
        ),
        el("div", { class: "row" }, copyPromptBtn, copyMdBtn, openRevTabBtn, cfgBtn),
      ),
      el(
        "div",
        { class: "reviewer-progress" },
        el("div", { class: "reviewer-bar" }, el("span", { style: `width:${pct}%` })),
        el("span", {
          class: "muted tabular",
          style: "font-size:12px",
          text: rev.last_review
            ? `Последняя оценка Antigravity: ${rev.last_review.overall_score}/100 (${fmtShortTs(rev.last_review.ts)})`
            : "Ревью Antigravity ещё не проводилось",
        }),
      ),
      cfgHost,
    ),
  );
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
    buildRadialGauge(b.overall_index, `GRADE ${b.grade || "—"}`, b.status),
    el(
      "div",
      { class: "col", style: "gap:4px; align-items:center" },
      el("span", { class: `badge ${toneClass(b.status)}`, text: `Авто · ${statusLabel(b.status)}` }),
      el("span", { class: "muted", style: "font-size:11.5px", text: `${b.active_subsystems || 0}/6 · ${confLabel(b.confidence)}` }),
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
      el("div", { class: "muted tabular", style: "font-size:12px", text: `rec ${eff.avg_recall_ms ?? 0} · llm ${eff.avg_llm_ms ?? 0} · tool ${eff.avg_tools_ms ?? 0}ms` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Decision-1" }),
      el("div", { class: "v", text: `${decM.replies ?? 0} / ${decM.evaluated ?? 0}` }),
      el("div", { class: "muted tabular", style: "font-size:12px", text: `skip: ${decM.skips ?? 0} · [SILENT]: ${decM.silent_opt_outs ?? 0}` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Отклик чата" }),
      el("div", { class: "v", text: `${expM.positive_funny ?? 0} / ${expM.replies_to_bot ?? 0}` }),
      el("div", { class: "muted", style: "font-size:12px", text: `позитив / реплаев боту` }),
    ),
    el(
      "div", { class: "kpi" },
      el("div", { class: "k", text: "Версия и JSONL" }),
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
      el("span", { class: "muted tabular", text: `окно: ${b.hours}ч · скоуп: ${b.chat_id ? `чат ${b.chat_id}` : "все чаты"}` }),
    ),
    el("div", { class: "bench-hero", style: "margin-top:12px" }, autoGauge, aiGauge, kpiGrid),
  );

  heroCard.appendChild(
    el(
      "div",
      { style: "margin-top:16px" },
      el("span", { class: "lbl", style: "margin:0 0 6px; display:block", text: "Активность по интервалам (синий — чистые ходы, жёлтый — есть аномалии, красный — ошибки, серый — skip Decision-1)" }),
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
}

function renderChartsSection(host, usage, snapData, reloadFn) {
  host.innerHTML = "";
  const uSum = usage?.summary || {};

  // --- Card A: Model/Subsystem Usage & Cost Histogram (Orbitum-style) ---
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
        chartSlot.replaceChildren(buildUsageSvgChart(usage));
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
        el("div", { class: "muted", style: "font-size:12px", text: "Цены в USD за 1M токенов (in, cached_in, out) и per_image для арт-моделей:" }),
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
        el("div", { class: "muted", style: "font-size:12px; margin-top:2px", text: `источник: ${usage?.source || "—"} · кэш-экономия: ${uSum.cache_hit_pct ?? 0}% · reasoning: ${fmtNum(uSum.reasoning_tokens ?? 0)} ток.` }),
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
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Всего токенов" }), el("div", { class: "v", text: fmtNum(uSum.total_tokens ?? 0) }), el("div", { class: "muted tabular", style: "font-size:11.5px", text: `in ${fmtNum(uSum.input_tokens ?? 0)} / out ${fmtNum(uSum.output_tokens ?? 0)}` })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Запросов / мин" }), el("div", { class: "v", text: String(uSum.rpm ?? 0) }), el("div", { class: "muted", style: "font-size:11.5px", text: "RPM за окно" })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Токенов / мин" }), el("div", { class: "v", text: fmtNum(uSum.tpm ?? 0) }), el("div", { class: "muted", style: "font-size:11.5px", text: "TPM за окно" })),
      el("div", { class: "kpi" }, el("div", { class: "k", text: "Ср. main-запрос" }), el("div", { class: "v", text: `${uSum.avg_rub_per_main_call ?? 0} ₽` }), el("div", { class: "muted tabular", style: "font-size:11.5px", text: `артов: ${uSum.images_count ?? 0}` })),
    ),
  );

  chartSlot.replaceChildren(buildUsageSvgChart(usage));
  usageCard.appendChild(chartSlot);
  usageCard.appendChild(priceEditorSlot);

  // Compact model breakdown table
  const mRows = usage?.by_model || [];
  if (mRows.length) {
    const tbl = el(
      "table",
      { class: "tbl" },
      el("thead", {}, el("tr", {}, el("th", { text: "Модель" }), el("th", { text: "Запр." }), el("th", { text: "Вход (кэш%)" }), el("th", { text: "Выход / Reas" }), el("th", { text: "Ср. ms" }), el("th", { text: "Расход ₽" }), el("th", { text: "₽ / запр." }))),
      el(
        "tbody",
        {},
        ...mRows.slice(0, 10).map((m) =>
          el(
            "tr", {},
            el("td", { class: "mono", style: "font-weight:600", text: m.name }),
            el("td", { class: "tabular", text: `${m.requests}` + (m.errors ? ` (${m.errors} err)` : "") }),
            el("td", { class: "tabular", text: `${fmtNum(m.input_tokens)} (${m.cache_pct}%)` }),
            el("td", { class: "tabular", text: `${fmtNum(m.output_tokens)}` + (m.reasoning_tokens ? ` / ${fmtNum(m.reasoning_tokens)}` : "") }),
            el("td", { class: "tabular", text: `${m.avg_ms} ms` }),
            el("td", { class: "tabular", style: "font-weight:600; color:var(--mem-ok)", text: `${m.cost_rub} ₽` }),
            el("td", { class: "tabular muted", text: `${m.avg_rub_per_req} ₽` }),
          ),
        ),
      ),
    );
    usageCard.appendChild(el("div", { class: "mem-tbl-wrap" }, tbl));
  }
  host.appendChild(usageCard);

  // --- Card B: Historical Slavik Index Trend + Version Markers + Antigravity Points ---
  const trendCard = el("div", { class: "card col", style: "gap:12px" });
  const trendSlot = el("div");
  const legBar = el("div", { class: "chart-legend" });

  legBar.appendChild(
    el("span", { class: "chart-legend-item" }, el("span", { class: "chart-dot", style: "background:var(--mem-accent)" }), el("strong", { text: "Slavik Index (0–100)" })),
  );
  legBar.appendChild(
    el("span", { class: "chart-legend-item" }, el("span", { class: "chart-dot", style: "background:#F59E0B; transform:rotate(45deg)" }), el("span", { text: "Оценки Antigravity" })),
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
      trendSlot.replaceChildren(buildTrendSvgChart(snapData));
    });
    legBar.appendChild(it);
  }

  trendCard.appendChild(
    el(
      "div",
      { class: "card-head" },
      el(
        "div", {},
        el("h2", { class: "card-title", style: "margin:0", text: "Тренд Slavik Index по времени и версиям" }),
        el("div", { class: "muted", style: "font-size:12px; margin-top:2px", text: `снапшотов: ${snapData?.count ?? 0} · оценок Antigravity: ${(snapData?.ai_reviews_points || []).length} · клик по легенде включает линии подсистем` }),
      ),
    ),
  );
  trendSlot.replaceChildren(buildTrendSvgChart(snapData));
  trendCard.appendChild(trendSlot);
  trendCard.appendChild(legBar);
  host.appendChild(trendCard);
}

async function renderRawExplorer(host, benchmark, chatId, openTabAndTurn) {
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
    await renderExamsTab(container);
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

  const anomChk = el("input", { type: "checkbox" });
  anomChk.checked = uiState.onlyAnomalies;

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
        el("div", { class: "muted", style: "font-size:12px", text: (t.final_text || (t.error ? `ERR: ${t.error}` : "—")).slice(0, 100) }),
      ),
      el(
        "td", { class: "tabular" },
        el("div", { style: "font-size:12px", text: `r:${rounds || "?"} · tools:${tcalls}` + (dups ? ` (dup:${dups})` : "") + ` · mem:${admN}` }),
        steps.length ? el("div", { class: "muted mono", style: "font-size:11px", text: steps.map((s) => s.tool).slice(0, 3).join(", ") }) : null,
      ),
      el(
        "td", { class: "tabular", style: "white-space:nowrap" },
        el("div", { style: "font-size:12.5px", text: `${fmtNum(pt + ct)} (кэш ${cpct})` }),
        el("div", { class: "muted", style: "font-size:11.5px", text: `in ${fmtNum(pt)} / out ${fmtNum(ct)}` + (t.cost_rub ? ` · ${t.cost_rub}₽` : "") }),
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
        el("label", { class: "row", style: "gap:6px; font-size:13px; cursor:pointer" }, anomChk, el("span", { text: "Только подозрительные / нерациональные" })),
      ),
      el("span", { class: "muted", text: `Ходов: ${turns.length}. Клик открывает досье (аргументы тулов, факты памяти, фазы, токены, JSONL)` }),
    ),
    turns.length ? el("div", { class: "mem-tbl-wrap" }, tbl) : el("div", { class: "muted", text: "Ходов по этому фильтру пока нет." }),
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

  const flags = Array.isArray(tr.flags) ? tr.flags : [];
  const box = el(
    "div",
    { class: "dossier-box col", style: "gap:12px" },
    el(
      "div",
      { class: "row", style: "justify-content:space-between" },
      el(
        "div", { class: "row" },
        el("strong", { class: "mono", text: `Turn ${dos.turn_id}` }),
        el("span", { class: "badge accent", text: tr.trigger_kind || "direct" }),
        el("span", { class: "badge", text: tr.model || "—" }),
        tr.bot_version ? el("span", { class: "badge mono", text: tr.bot_version }) : null,
        tr.anomaly_score ? el("span", { class: `badge ${tr.anomaly_score >= 40 ? "danger" : "warn"}`, text: `anomaly ${tr.anomaly_score}/100` }) : el("span", { class: "badge ok", text: "clean" }),
        tr.decision_score != null ? el("span", { class: "badge ok", text: `Decision-1: ${Number(tr.decision_score).toFixed(3)}` }) : null,
      ),
      copyBtn,
    ),
  );

  // Phase timing & resource breakdown bar
  const wall = Math.max(1, Number(tr.total_ms || 0));
  const pRec = Math.round((Number(tr.recall_ms || 0) / wall) * 100);
  const pLlm = Math.round((Number(tr.llm_ms || 0) / wall) * 100);
  const pTools = Math.round((Number(tr.tools_ms || 0) / wall) * 100);
  const pOther = Math.max(0, 100 - pRec - pLlm - pTools);

  box.appendChild(
    el(
      "div", { class: "col", style: "gap:6px" },
      el(
        "div", { class: "row", style: "justify-content:space-between; font-size:12.5px" },
        el("span", { class: "tabular", text: `Токены: in ${fmtNum(tr.prompt_tokens)} (cache ${fmtNum(tr.cached_tokens)}) · out ${fmtNum(tr.completion_tokens)} · reas ${fmtNum(tr.reasoning_tokens)} · ${tr.cost_rub || 0} ₽` }),
        el("span", { class: "tabular muted", text: `Раундов: ${tr.llm_rounds || 0} · Тулов: ${tr.tool_calls_count || 0} (ошибок ${tr.tool_errors_count || 0}, дублей ${tr.duplicate_tool_calls || 0}) · Всего: ${tr.total_ms || 0}ms` }),
      ),
      el(
        "div", { class: "phase-bar", title: `Recall ${tr.recall_ms || 0}ms (${pRec}%) · LLM ${tr.llm_ms || 0}ms (${pLlm}%) · Tools ${tr.tools_ms || 0}ms (${pTools}%) · Остальное ${pOther}%` },
        el("span", { style: `width:${pRec}%; background:#10B981` }),
        el("span", { style: `width:${pLlm}%; background:#2952FF` }),
        el("span", { style: `width:${pTools}%; background:#F59E0B` }),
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
        el("div", {}, el("div", { class: "lbl", text: `Финальный ответ (sent: ${(tr.sent_msg_ids || []).join(", ") || "—"})` }), el("div", { class: "code-box", style: "max-height:140px", text: tr.final_text || (tr.error ? `ERR: ${tr.error}` : tr.suppressed_reason || "—") })),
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
        el("div", { class: "lbl", style: "margin:0", text: `Память System 1 (${rec.elapsed_ms ?? 0}ms · admitted: ${admPrev.length} · отсеяно near-miss: ${rec.rejected_count ?? rejSamp.length} · graph: ${(rec.graph_pointer_ids || []).length})` }),
        admPrev.length
          ? el("div", { class: "code-box", style: "max-height:150px", text: admPrev.map((x) => `[#${x.id} ${x.family}/${x.tier || "?"}${x.score ? ` sc=${x.score}` : ""}] ${x.stmt}`).join("\n") })
          : null,
        rejSamp.length
          ? el("details", { class: "list-item" }, el("summary", { style: "cursor:pointer; font-size:12.5px", text: `Показать отсеянные кандидаты near-miss (${rejSamp.length})` }), el("pre", { class: "code-box", style: "margin-top:6px; max-height:150px", text: JSON.stringify(rejSamp, null, 2) }))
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
          el("div", { class: "code-box mono", style: "margin-top:6px; max-height:110px; font-size:12px", text: `args: ${st.args || "{}"}\n→ ${st.out || "(пусто)"}` }),
        ),
      );
    }
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: `Вызовы инструментов и параметры (${toolSteps.length})` }), tWrap));
  }

  if (tr.reasoning_preview) {
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: "Рассуждения модели (reasoning)" }), el("div", { class: "code-box", style: "max-height:170px", text: tr.reasoning_preview })));
  }

  if (Array.isArray(dos.decisions) && dos.decisions.length) {
    const dList = el("div", { class: "col", style: "gap:8px" });
    for (const d of dos.decisions) {
      dList.appendChild(
        el(
          "div", { class: "item-row" },
          el("div", { class: "row", style: "justify-content:space-between" }, el("span", { text: `${d.subsystem} → ${d.decision} (score=${d.score ?? "—"}, thr=${d.threshold ?? "—"}, ${d.latency_ms || 0}ms)` }), el("span", { class: "muted", text: d.reason || "" })),
          d.input_state ? el("div", { class: "code-box", style: "max-height:150px; margin-top:6px", text: d.input_state }) : null,
        ),
      );
    }
    box.appendChild(el("div", {}, el("div", { class: "lbl", text: `Связанные решения Decision (${dos.decisions.length})` }), dList));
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
    el("div", {}, el("div", { class: "lbl", text: `Хронологическая лента JSONL (${evs.length})` }), evs.length ? evWrap : el("div", { class: "muted", text: "JSONL-событий для этого turn_id не найдено." })),
  );
  host.replaceChildren(box);
}

async function renderReviewerTab(container, benchmark, chatId, openTabAndTurn) {
  const qs = new URLSearchParams({ limit: "20" });
  if (chatId !== null) qs.set("chat_id", String(chatId));
  let data;
  try {
    data = await apiFetch(`/api/v2/telemetry/reviews?${qs.toString()}`, { abortKey: "tel_reviews" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const reviews = data.reviews || [];
  const st = data.status || {};
  const out = el("div", { class: "col", style: "gap:14px" });

  // Quick export / call actions
  const copyPackJsonBtn = el("button", { type: "button", class: "btn sm", text: "Скопировать пакет JSON" });
  copyPackJsonBtn.addEventListener("click", async () => {
    const qp = new URLSearchParams({ format: "json" });
    if (chatId !== null) qp.set("chat_id", String(chatId));
    try {
      const pk = await apiFetch(`/api/v2/telemetry/review-pack?${qp.toString()}`);
      await copyJson(pk, "Пакет ревью JSON");
    } catch (e) {
      toast(e.message, "danger");
    }
  });
  const copyCmdBtn = el("button", { type: "button", class: "btn primary sm", text: "Скопировать команду для Antigravity" });
  copyCmdBtn.addEventListener("click", () => copyText(st.prompt_for_antigravity || "Проведи ИИ-ревью Славика", "Команда Antigravity"));

  out.appendChild(
    el(
      "div", { class: "row", style: "justify-content:space-between" },
      el("span", { class: "muted", text: `Неотревьюено: ${st.unreviewed_turns ?? 0} ходов (аномалий: ${st.unreviewed_anomalies ?? 0}, watermark #${st.watermark_trace_id ?? 0})` }),
      el("div", { class: "row" }, copyCmdBtn, copyPackJsonBtn),
    ),
  );

  if (!reviews.length) {
    out.appendChild(
      el(
        "div", { class: "dossier-box col", style: "gap:8px" },
        el("strong", { text: "Качественных ревью от Antigravity пока нет" }),
        el("div", { class: "muted", text: "Когда накопится достаточно ходов (или прямо сейчас), нажми «Скопировать команду для Antigravity» и отправь её в чат — Antigravity заберёт пакет, разберёт скрытую нерациональность (лишние тулы, жор токенов, память, Decision-1) и запишет структурированный вердикт сюда." }),
      ),
    );
    container.replaceChildren(out);
    return;
  }

  const latest = reviews[0];
  const scMap = latest.scores || {};
  const scBars = el("div", { class: "grid-2" });
  for (const [k, label] of Object.entries(AI_CRITERIA_LABELS)) {
    const v = scMap[k];
    const num = v !== undefined && v !== null ? Math.max(0, Math.min(100, Number(v))) : null;
    const tone = scoreStatus(num);
    scBars.appendChild(
      el(
        "div", { class: "kpi", style: "padding:12px 14px" },
        el("div", { class: "row", style: "justify-content:space-between" }, el("span", { style: "font-size:13px; font-weight:500", text: label }), el("strong", { class: "tabular", style: `color:${toneColor(tone)}`, text: num != null ? `${num}/100` : "—" })),
        el("div", { class: "bench-meter", style: "margin-top:8px" }, el("span", { style: `width:${num ?? 0}%; background:${toneColor(tone)}` })),
      ),
    );
  }

  out.appendChild(
    el(
      "div", { class: "dossier-box col", style: "gap:12px" },
      el(
        "div", { class: "row", style: "justify-content:space-between" },
        el(
          "div", { class: "row" },
          el("strong", { text: `Последнее ревью #${latest.id} (${latest.reviewer})` }),
          el("span", { class: "badge mono", text: latest.bot_version || "—" }),
          el("span", { class: `badge ${toneClass(scoreStatus(latest.overall_score))}`, text: `AI-Score: ${latest.overall_score}/100` }),
          latest.auto_index_at_review != null ? el("span", { class: "badge", text: `Авто-Индекс тогда: ${latest.auto_index_at_review}` }) : null,
        ),
        el("span", { class: "muted tabular", style: "font-size:12px", text: `${fmtTs(latest.ts)} · ходов: ${latest.turns_reviewed} (аном: ${latest.anomalies_reviewed})` }),
      ),
      el("div", { style: "white-space:pre-wrap; font-size:14px", text: latest.summary || "—" }),
      scBars,
    ),
  );

  // Per-turn findings (clickable straight to turn dossier!)
  const findings = latest.findings || [];
  if (findings.length) {
    const fList = el("div", { class: "col", style: "gap:8px" });
    for (const f of findings) {
      const sevCls = f.severity === "high" || f.severity === "P0" ? "danger" : f.severity === "medium" || f.severity === "P1" ? "warn" : "accent";
      const jumpBtn = f.turn_id
        ? el("button", { type: "button", class: "btn sm mono", text: `Открыть ${f.turn_id}` })
        : null;
      if (jumpBtn) jumpBtn.addEventListener("click", () => openTabAndTurn("turns", f.turn_id));
      fList.appendChild(
        el(
          "div", { class: "list-item col", style: "gap:6px" },
          el(
            "div", { class: "row", style: "justify-content:space-between" },
            el("div", { class: "row" }, el("span", { class: `badge ${sevCls}`, text: f.severity || "note" }), f.category ? el("span", { class: "badge", text: f.category }) : null, el("strong", { text: f.title || "Находка" })),
            jumpBtn,
          ),
          f.detail ? el("div", { class: "muted", style: "font-size:13px", text: f.detail }) : null,
          f.suggestion ? el("div", { style: "font-size:13px; color:var(--mem-accent-text)", text: `→ Рекомендация: ${f.suggestion}` }) : null,
        ),
      );
    }
    out.appendChild(el("div", {}, el("div", { class: "lbl", text: `Разбор конкретных ходов (${findings.length})` }), fList));
  }

  // Action items checklist with live status toggles
  const actions = latest.action_items || [];
  if (actions.length) {
    const aList = el("div", { class: "col", style: "gap:8px" });
    for (const act of actions) {
      const row = el("div", { class: `action-item-row${act.status === "done" ? " done" : ""}` });
      const priCls = act.priority === "P0" ? "danger" : act.priority === "P1" ? "warn" : "accent";
      const stSel = el(
        "select", { class: "sel", style: "width:auto; min-width:110px; font-size:12.5px" },
        el("option", { value: "open", text: "Открыто" }),
        el("option", { value: "done", text: "Сделано" }),
        el("option", { value: "ignored", text: "Пропустить" }),
      );
      stSel.value = act.status || "open";
      stSel.addEventListener("change", async () => {
        try {
          await apiFetch(`/api/v2/telemetry/reviews/${latest.id}/action/${encodeURIComponent(act.id)}`, {
            method: "PATCH",
            body: { status: stSel.value },
          });
          row.classList.toggle("done", stSel.value === "done");
          toast("Статус задачи обновлён", "ok");
        } catch (e) {
          toast(e.message, "danger");
        }
      });
      row.append(
        el(
          "div", { class: "col", style: "gap:3px" },
          el("div", { class: "row" }, el("span", { class: `badge ${priCls}`, text: act.priority || "P1" }), el("strong", { class: "act-title", text: act.title })),
          act.detail ? el("div", { class: "muted", style: "font-size:12.5px", text: act.detail }) : null,
        ),
        stSel,
      );
      aList.appendChild(row);
    }
    out.appendChild(el("div", {}, el("div", { class: "lbl", text: `План улучшений (${actions.length})` }), aList));
  }

  // History table of past reviews
  if (reviews.length > 1) {
    const hTbl = el(
      "table", { class: "tbl" },
      el("thead", {}, el("tr", {}, el("th", { text: "Дата" }), el("th", { text: "Версия" }), el("th", { text: "AI-Score" }), el("th", { text: "Авто-Индекс" }), el("th", { text: "Ходов" }), el("th", { text: "Вердикт" }))),
      el(
        "tbody", {},
        ...reviews.map((r) =>
          el(
            "tr", {},
            el("td", { class: "mono tabular", text: fmtShortTs(r.ts) }),
            el("td", { class: "mono", text: r.bot_version || "—" }),
            el("td", {}, el("span", { class: `badge ${toneClass(scoreStatus(r.overall_score))}`, text: `${r.overall_score}` })),
            el("td", { class: "tabular", text: r.auto_index_at_review ?? "—" }),
            el("td", { class: "tabular", text: `${r.turns_reviewed} (${r.anomalies_reviewed} ан.)` }),
            el("td", { class: "muted", style: "font-size:12.5px", text: (r.summary || "").slice(0, 120) }),
          ),
        ),
      ),
    );
    out.appendChild(el("div", {}, el("div", { class: "lbl", text: `История ревью (${reviews.length})` }), el("div", { class: "mem-tbl-wrap" }, hTbl)));
  }

  container.replaceChildren(out);
}

async function renderExamsTab(container) {
  let data;
  try {
    data = await apiFetch("/api/v2/telemetry/evals?limit=20", { abortKey: "tel_evals" });
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const runs = data.runs || [];
  const diff = data.latest_diff || null;
  const detailHost = el("div", { class: "col", style: "gap:10px" });

  const runDetBtn = el("button", { type: "button", class: "btn primary sm", text: "Быстрый экзамен (14 кейсов · 0 ток.)" });
  const runLiveBtn = el("button", { type: "button", class: "btn sm", text: "Live-экзамен (LLM + Decision-1)" });

  const launchExam = async (mode, btn) => {
    runDetBtn.disabled = true;
    runLiveBtn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = mode === "live" ? "Прогоняю Live-экзамен..." : "Прогоняю экзамен...";
    try {
      const r = await apiFetch("/api/v2/telemetry/evals/run", { method: "POST", body: { mode } });
      uiState.selectedExamId = r.run?.id || 0;
      toast(r.run?.summary || "Экзамен завершён", "ok");
      await renderExamsTab(container);
    } catch (e) {
      toast(`Ошибка экзамена: ${e.message}`, "danger");
      runDetBtn.disabled = false;
      runLiveBtn.disabled = false;
      btn.textContent = orig;
    }
  };
  runDetBtn.addEventListener("click", () => launchExam("deterministic", runDetBtn));
  runLiveBtn.addEventListener("click", () => launchExam("live", runLiveBtn));

  const out = el(
    "div", { class: "col", style: "gap:12px" },
    el(
      "div", { class: "row", style: "justify-content:space-between" },
      el("div", { class: "row" }, runDetBtn, runLiveBtn),
      diff
        ? el("span", {
            class: `badge ${diff.overall_delta >= 0 ? "ok" : "danger"} tabular`,
            text: `Δ к прошлому (${diff.prev_version} → ${diff.current_version}): ${diff.overall_delta >= 0 ? "+" : ""}${diff.overall_delta}`,
          })
        : el("span", { class: "muted", text: "Сценарный экзамен Славика в изолированной песочнице (Тостер не трогает)" }),
    ),
  );

  if (!runs.length) {
    out.appendChild(el("div", { class: "muted", text: "Прогонов экзамена ещё нет — запусти быстрый экзамен кнопкой выше!" }));
    container.replaceChildren(out);
    return;
  }

  const tbl = el(
    "table", { class: "tbl" },
    el("thead", {}, el("tr", {}, el("th", { text: "ID / Дата" }), el("th", { text: "Версия" }), el("th", { text: "Режим" }), el("th", { text: "Результат" }), el("th", { text: "Балл" }), el("th", { text: "Время / Токены" }))),
  );
  const tbody = el("tbody");
  if (!uiState.selectedExamId && runs.length) uiState.selectedExamId = runs[0].id;

  for (const r of runs) {
    const tr = el(
      "tr", { style: "cursor:pointer", class: uiState.selectedExamId === r.id ? "active" : "" },
      el("td", { class: "mono tabular", text: `#${r.id} · ${fmtShortTs(r.ts)}` }),
      el("td", { class: "mono", text: r.bot_version || "—" }),
      el("td", {}, el("span", { class: `badge ${r.mode === "live" ? "accent" : ""}`, text: r.mode })),
      el("td", { class: "tabular", text: `${r.passed_cases}/${r.total_cases}` }),
      el("td", {}, el("span", { class: `badge ${toneClass(scoreStatus(r.overall_score))} tabular`, text: `${r.overall_score}/100` })),
      el("td", { class: "tabular muted", text: `${r.total_ms}ms` + (r.total_tokens ? ` · ${fmtNum(r.total_tokens)} ток. (${r.total_cost_rub}₽)` : "") }),
    );
    tr.addEventListener("click", () => {
      uiState.selectedExamId = r.id;
      tbody.querySelectorAll("tr").forEach((x) => x.classList.remove("active"));
      tr.classList.add("active");
      loadExamDetail(detailHost, r.id);
    });
    tbody.appendChild(tr);
  }
  tbl.appendChild(tbody);
  out.appendChild(el("div", { class: "mem-tbl-wrap" }, tbl));
  out.appendChild(detailHost);
  container.replaceChildren(out);

  if (uiState.selectedExamId) {
    await loadExamDetail(detailHost, uiState.selectedExamId);
  }
}

async function loadExamDetail(host, runId) {
  host.replaceChildren(el("div", { class: "dossier-box muted", text: `Загружаю кейсы экзамена #${runId}...` }));
  let run;
  try {
    run = await apiFetch(`/api/v2/telemetry/evals/${runId}`, { abortKey: "tel_eval_det" });
  } catch (e) {
    if (e.name !== "AbortError") host.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const cats = Object.entries(run.category_scores || {});
  const catChips = el(
    "div", { class: "row" },
    ...cats.map(([k, v]) => el("span", { class: `badge ${toneClass(scoreStatus(v.score))} tabular`, text: `${k}: ${v.passed}/${v.total} (${v.score})` })),
  );

  const cTbl = el(
    "table", { class: "tbl" },
    el("thead", {}, el("tr", {}, el("th", { text: "Статус" }), el("th", { text: "Категория" }), el("th", { text: "Сценарий" }), el("th", { text: "Балл" }), el("th", { text: "Время / Ток." }), el("th", { text: "Детали / Ответ" }))),
    el(
      "tbody", {},
      ...(run.cases || []).map((c) =>
        el(
          "tr", {},
          el("td", {}, el("span", { class: `badge ${c.passed ? "ok" : "danger"}`, text: c.passed ? "PASS" : "FAIL" })),
          el("td", { class: "mono muted", style: "font-size:12px", text: c.category }),
          el("td", { style: "font-size:13px; font-weight:500", text: c.title }),
          el("td", { class: "tabular", text: `${c.score}` }),
          el("td", { class: "tabular muted", style: "white-space:nowrap", text: `${c.latency_ms}ms` + ((c.prompt_tokens || c.completion_tokens) ? ` · ${fmtNum(c.prompt_tokens + c.completion_tokens)}` : "") }),
          el("td", { class: "muted", style: "font-size:12px; max-width:340px", text: c.error ? `ERR: ${c.error}` : [c.detail, c.output_preview].filter(Boolean).join(" | ").slice(0, 200) }),
        ),
      ),
    ),
  );

  host.replaceChildren(
    el(
      "div", { class: "dossier-box col", style: "gap:10px" },
      el("div", { class: "row", style: "justify-content:space-between" }, el("strong", { text: run.summary || `Экзамен #${run.id}` }), el("button", { type: "button", class: "btn sm", text: "JSON", onclick: () => copyJson(run, `Экзамен #${run.id}`) })),
      catChips,
      el("div", { class: "mem-tbl-wrap" }, cTbl),
    ),
  );
}

async function renderDecisionsTab(container, benchmark, chatId) {
  const decM = (benchmark.subsystems || []).find((s) => s.key === "decision_engine")?.metrics || {};
  const hist = decM.histogram || {};

  const sel = el(
    "select", { class: "sel", style: "width:auto; min-width:170px" },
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

  const histEntries = Object.entries(hist);
  const maxH = Math.max(1, ...histEntries.map(([, v]) => Number(v || 0)));
  const histBox = el("div", { style: "display:grid; grid-template-columns:repeat(5, minmax(0,1fr)); gap:8px" });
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
            el("span", { class: `badge ${cls}`, text: d.decision }),
            el("span", { class: "badge accent tabular", text: `score=${d.score !== null && d.score !== undefined ? Number(d.score).toFixed(3) : "—"} / thr=${d.threshold ?? "—"}` }),
            el("span", { class: "muted tabular", text: `${d.latency_ms || 0}ms` }),
            d.turn_id ? el("span", { class: "mono muted", text: `turn:${d.turn_id}` }) : null,
          ),
          el("span", { class: "muted", style: "font-size:12.5px", text: (d.input_state || "").split("\n").slice(-1)[0]?.slice(0, 95) || d.reason || "" }),
        ),
        el(
          "div", { class: "col", style: "gap:8px; margin-top:8px" },
          el("div", { class: "muted", text: `Модель: ${d.model || "—"} · Причина: ${d.reason || "—"} · msg #${d.msg_id || 0}` }),
          el("div", { class: "lbl", style: "margin:0", text: "Точный контекст Decision-1 (input_state):" }),
          el("pre", { class: "code-box", text: d.input_state || "(пусто)" }),
        ),
      ),
    );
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
    "table", { class: "tbl" },
    el("thead", {}, el("tr", {}, el("th", { text: "Время" }), el("th", { text: "Сигнал" }), el("th", { text: "Тон / Эмодзи" }), el("th", { text: "Триггер / Turn" }), el("th", { text: "Задержка" }), el("th", { text: "Кто / Превью" }))),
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
  container.replaceChildren(el("div", { class: "mem-tbl-wrap" }, tbl));
}

async function renderEventsTab(container, chatId) {
  const evSel = el(
    "select", { class: "sel", style: "width:auto; min-width:210px" },
    ...EVENT_FILTERS.map((ev) => el("option", { value: ev, text: ev || "Все типы событий" })),
  );
  evSel.value = uiState.evTypeFilter;

  const turnIn = el("input", { class: "inp mono", placeholder: "Фильтр по turn_id...", value: uiState.evTurnFilter, style: "width:170px" });
  const srcSel = el(
    "select", { class: "sel", style: "width:auto" },
    el("option", { value: "jsonl", text: "Диск JSONL" }),
    el("option", { value: "ring", text: "RAM Ring-буфер" }),
  );
  srcSel.value = uiState.evSource;

  const rotChk = el("input", { type: "checkbox" });
  rotChk.checked = uiState.includeRotated;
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
  copyAllBtn.addEventListener("click", () => copyJson(events, "Сырые события JSONL"));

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
      el("div", { class: "row" }, evSel, turnIn, srcSel, el("label", { class: "row", style: "gap:5px; font-size:12.5px" }, rotChk, el("span", { text: "+ .gz архивы" })), applyBtn),
      copyAllBtn,
    ),
    list.children.length ? list : el("div", { class: "muted", text: "Событий по фильтру не найдено." }),
  );
}
