/** Shared SVG charts, formatters & theme-adaptive series tokens for Screen 6 Telemetry (v9.0). */
import { el, toast } from "../api.js";

export const SERIES_COLORS = [
  "var(--series-1)",
  "var(--series-2)",
  "var(--series-3)",
  "var(--series-4)",
  "var(--series-5)",
  "var(--series-6)",
  "var(--series-7)",
  "var(--series-8)",
];

export const SUB_TREND_META = [
  { key: "core_llm", label: "Ядро/LLM", color: "var(--series-2)" },
  { key: "memory_graph", label: "Память/Граф", color: "var(--series-8)" },
  { key: "tools_grounding", label: "Тулы/Ссылки", color: "var(--series-4)" },
  { key: "decision_engine", label: "Decision-1", color: "var(--series-5)" },
  { key: "chat_experience", label: "Отклик чата", color: "var(--series-6)" },
  { key: "visual_search", label: "Визуал/Арт", color: "var(--series-3)" },
];

const SVG_NS = "http://www.w3.org/2000/svg";

export function svgEl(tag, attrs = {}, children = []) {
  const n = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== undefined && v !== null) n.setAttribute(k, String(v));
  }
  for (const ch of children) {
    if (ch) n.appendChild(ch);
  }
  return n;
}

export function fmtTs(ts) {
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

export function fmtShortTs(ts) {
  if (!ts) return "—";
  try {
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleString("ru-RU", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  } catch {
    return String(ts);
  }
}

export function fmtNum(n) {
  return Number(n || 0).toLocaleString("ru-RU");
}

export function fmtBytes(b) {
  const n = Number(b || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function toneClass(status) {
  if (status === "ok") return "ok";
  if (status === "warn") return "warn";
  if (status === "danger") return "danger";
  return "";
}

export function toneColor(status) {
  if (status === "ok") return "var(--mem-ok)";
  if (status === "warn") return "var(--mem-warn)";
  if (status === "danger") return "var(--mem-danger)";
  return "var(--mem-subtle)";
}

export function scoreStatus(sc) {
  if (sc === null || sc === undefined) return "nodata";
  const v = Number(sc);
  if (v >= 80) return "ok";
  if (v >= 60) return "warn";
  return "danger";
}

export function statusLabel(status) {
  if (status === "ok") return "Отлично";
  if (status === "warn") return "Внимание";
  if (status === "danger") return "Проблема";
  return "Нет данных";
}

export function confLabel(conf) {
  if (conf === "high") return "Высокая выборка";
  if (conf === "medium") return "Средняя выборка";
  return "Малая выборка";
}

export async function copyText(txt, label = "Текст") {
  try {
    await navigator.clipboard.writeText(String(txt || ""));
    toast(`${label} скопирован в буфер`, "ok");
  } catch {
    toast("Не удалось скопировать в буфер", "warn");
  }
}

export async function copyJson(obj, label = "JSON") {
  await copyText(JSON.stringify(obj, null, 2), label);
}

export function buildRadialGauge(score, subLabel, status) {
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

export function buildTimelineChart(timeline) {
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

export function buildUsageSvgChart(usage, uiState) {
  const buckets = Array.isArray(usage?.buckets) ? usage.buckets : [];
  if (!buckets.length) return el("div", { class: "muted", text: "Нет данных расхода за выбранный период." });

  const isModel = uiState.usageGroupBy === "model";
  const metric = uiState.usageMetric;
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

export function buildTrendSvgChart(snapData, uiState) {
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

  for (const tick of [0, 25, 50, 75, 100]) {
    const y = yFor(tick);
    svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: W - padR, y2: y, stroke: "var(--mem-border)", "stroke-width": 1 }));
    const lbl = svgEl("text", { x: padL - 6, y: y + 3.5, "text-anchor": "end", fill: "var(--mem-subtle)", "font-size": 10 });
    lbl.textContent = String(tick);
    svg.appendChild(lbl);
  }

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

  for (const ap of aiPts) {
    if (ap.overall_score === null || ap.overall_score === undefined) continue;
    const tsClamped = Math.max(minTs, Math.min(maxTs, Number(ap.ts || maxTs)));
    const x = snaps.length === 1 ? padL + plotW / 2 + 12 : padL + ((tsClamped - minTs) / (maxTs - minTs)) * plotW;
    const y = yFor(ap.overall_score);
    const diamond = svgEl("polygon", {
      points: `${x},${y - 6} ${x + 6},${y} ${x},${y + 6} ${x - 6},${y}`,
      fill: "var(--series-4)",
      stroke: "var(--mem-card)",
      "stroke-width": 1.5,
    });
    const ttl = svgEl("title");
    ttl.textContent = `ИИ-Оценщик (Antigravity) #${ap.id} · ${fmtShortTs(ap.ts)} (${ap.bot_version}): AI-Score ${ap.overall_score}/100 (Авто-Индекс тогда: ${ap.auto_index ?? "—"})`;
    diamond.appendChild(ttl);
    svg.appendChild(diamond);
  }

  const xMarks = snaps.length >= 3 ? [0, Math.floor(snaps.length / 2), snaps.length - 1] : snaps.map((_, i) => i);
  for (const idx of new Set(xMarks)) {
    const s = snaps[idx];
    const tx = svgEl("text", { x: xFor(s.ts, idx), y: H - 6, "text-anchor": "middle", fill: "var(--mem-subtle)", "font-size": 10 });
    tx.textContent = fmtShortTs(s.ts);
    svg.appendChild(tx);
  }

  return el("div", { class: "chart-svg-wrap" }, svg);
}

export function formatSubsystemChips(sub) {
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
