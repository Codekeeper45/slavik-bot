/** Exams & Shadow Branch Benchmark Tab (extracted modular view for Telemetry v9.3). */
import { apiFetch, el, toast, wrapResponsiveTable } from "../api.js?v=109";
import {
  copyJson,
  copyText,
  fmtBytes,
  fmtNum,
  fmtShortTs,
  scoreStatus,
  toneClass,
} from "./telemetry_charts.js?v=109";

let _pollTimer = null;

function clearShadowPoll() {
  if (_pollTimer) {
    clearTimeout(_pollTimer);
    _pollTimer = null;
  }
}

function fmtTtl(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  if (s <= 0) return "истёк";
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h > 0 ? `${h}ч ${m}м` : `${m}м`;
}

function fmtDelta(val, suffix = "", invert = false) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return null;
  const n = Number(val);
  if (n === 0) return { text: `0${suffix}`, cls: "" };
  const sign = n > 0 ? "+" : "";
  const good = invert ? n < 0 : n > 0;
  return { text: `${sign}${n}${suffix}`, cls: good ? "ok" : "danger" };
}

export async function renderExamsTab(container, uiState) {
  clearShadowPoll();

  let data, catalog, jobsRes, branchesRes;
  try {
    [data, catalog, jobsRes, branchesRes] = await Promise.all([
      apiFetch("/api/v2/telemetry/evals?limit=25", { abortKey: "tel_evals" }),
      apiFetch("/api/v2/telemetry/shadow/catalog", { abortKey: "tel_shadow_cat" }).catch(() => null),
      apiFetch("/api/v2/telemetry/shadow/jobs", { abortKey: "tel_shadow_jobs" }).catch(() => ({ jobs: [] })),
      apiFetch("/api/v2/telemetry/shadow/branches", { abortKey: "tel_shadow_br" }).catch(() => ({ branches: [] })),
    ]);
  } catch (e) {
    if (e.name !== "AbortError") container.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const runs = data.runs || [];
  const diff = data.latest_diff || null;
  const jobs = jobsRes?.jobs || [];
  const activeJob = jobs.find((j) => j.status === "running" || j.status === "starting") || null;
  const branches = branchesRes?.branches || [];

  const detailHost = el("div", { class: "col", style: "gap:10px" });

  // --- 1. Shadow Branch Multi-Chat Benchmark Launcher ---
  const suiteSel = el("select", { class: "sel", style: "width:auto; min-width:230px" });
  const suiteCounts = catalog?.suite_counts || {};
  const suiteLabels = catalog?.suite_profiles || {
    smoke: "Smoke · Быстрый срез",
    regressions: "Исторические регрессии (Tier A)",
    field: "Полевые испытания (Tier F)",
    gauntlet: "Omni-Gauntlet v2 (Tier G)",
    implicit: "Косвенные тулы (11 групп)",
    frontier: "Аналоги + Сложные (B+C)",
    full: "Полный прогон",
  };
  for (const [k, lbl] of Object.entries(suiteLabels)) {
    const cnt = suiteCounts[k];
    suiteSel.appendChild(el("option", { value: k, text: cnt !== undefined ? `${lbl} (${cnt})` : lbl }));
  }
  suiteSel.value = uiState.shadowSuite || "smoke";
  suiteSel.addEventListener("change", () => { uiState.shadowSuite = suiteSel.value; });

  const groupSel = el("select", { class: "sel", style: "width:auto; min-width:190px" }, el("option", { value: "", text: "Все 11 групп тулов" }));
  for (const g of catalog?.tool_groups || []) {
    groupSel.appendChild(el("option", { value: g.key, text: `${g.label} (${g.count})` }));
  }
  groupSel.value = uiState.shadowGroup || "";
  groupSel.addEventListener("change", () => { uiState.shadowGroup = groupSel.value; });

  const mediaSel = el(
    "select", { class: "sel", style: "width:auto" },
    el("option", { value: "mock", text: "Арт/TTS: Mock (быстро · 0₽)" }),
    el("option", { value: "real", text: "Арт/TTS: Real (перед релизом)" }),
  );
  mediaSel.value = uiState.shadowMediaMode || "mock";
  mediaSel.addEventListener("change", () => { uiState.shadowMediaMode = mediaSel.value; });

  const replaySel = el(
    "select", { class: "sel", style: "width:auto" },
    el("option", { value: "case", text: "Контекст: по кейсу (hist / tip)" }),
    el("option", { value: "both", text: "Оба среза (История + Хвост)" }),
    el("option", { value: "at_tip", text: "Только живой хвост (at_tip)" }),
    el("option", { value: "at_msg_id", text: "Только исторический (at_msg_id)" }),
  );
  replaySel.value = uiState.shadowReplayMode || "case";
  replaySel.addEventListener("change", () => { uiState.shadowReplayMode = replaySel.value; });

  const runShadowBtn = el("button", {
    type: "button",
    class: "btn primary sm",
    text: activeJob ? "Идёт Shadow-прогон..." : "Запустить Shadow-бенчмарк",
    disabled: Boolean(activeJob),
  });
  runShadowBtn.addEventListener("click", async () => {
    runShadowBtn.disabled = true;
    runShadowBtn.textContent = "Создаю ветку...";
    try {
      const r = await apiFetch("/api/v2/telemetry/shadow/run", {
        method: "POST",
        body: {
          suite: suiteSel.value,
          tool_group: groupSel.value,
          media_mode: mediaSel.value,
          replay_mode: replaySel.value,
        },
      });
      toast(`Shadow-ветка ${r.job?.run_id || ""} запущена в тихом режиме`, "ok");
      await renderExamsTab(container, uiState);
    } catch (e) {
      toast(`Ошибка запуска: ${e.message}`, "danger");
      runShadowBtn.disabled = false;
      runShadowBtn.textContent = "Запустить Shadow-бенчмарк";
    }
  });

  const shadowHeader = el(
    "div", { class: "dossier-box col", style: "gap:10px" },
    el(
      "div", { class: "row", style: "justify-content:space-between; flex-wrap:wrap" },
      el(
        "div", { class: "col", style: "gap:2px" },
        el("strong", { text: `Shadow Branch Бенчмарк · Тихий прогон в реальных чатах (${catalog?.total_cases || 60} кейсов)` }),
        el("span", {
          class: "muted",
          style: "font-size:12px",
          text: "Клонирует БД и песочницу в изолированную ветку (0 сообщений в Telegram, 0 следов в памяти, автоудаление через 24ч).",
        }),
      ),
      el(
        "div", { class: "row", style: "gap:6px" },
        el("span", { class: "badge", text: `Tier A:${catalog?.tier_counts?.A || 0} · B:${catalog?.tier_counts?.B || 0} · C:${catalog?.tier_counts?.C || 0} · D:${catalog?.tier_counts?.D || 0}` }),
      ),
    ),
    el("div", { class: "row", style: "gap:8px; flex-wrap:wrap" }, suiteSel, groupSel, mediaSel, replaySel, runShadowBtn),
  );

  // Live running job progress banner + auto-poll
  if (activeJob) {
    const p = activeJob.progress || {};
    const doneN = Number(p.completed || 0);
    const totN = Number(p.total || 0);
    const pct = totN > 0 ? Math.min(100, Math.round((100 * doneN) / totN)) : 8;
    const cancelBtn = el("button", { type: "button", class: "btn sm", text: "Отменить" });
    cancelBtn.addEventListener("click", async () => {
      try {
        await apiFetch(`/api/v2/telemetry/shadow/jobs/${encodeURIComponent(activeJob.job_id)}/cancel`, { method: "POST" });
        toast("Shadow-прогон отменён", "ok");
        await renderExamsTab(container, uiState);
      } catch (e) {
        toast(`Ошибка отмены: ${e.message}`, "danger");
      }
    });
    shadowHeader.appendChild(
      el(
        "div", { class: "list-item col", style: "gap:6px; border-color:var(--mem-accent)" },
        el(
          "div", { class: "row", style: "justify-content:space-between" },
          el("span", {
            class: "mono",
            style: "font-size:12.5px",
            text: `Ветка ${activeJob.run_id} · ${doneN}/${totN || "?"} · ${p.current_case || "подготовка снапшота БД..."} ${p.current_chat ? "(" + p.current_chat + ")" : ""}`,
          }),
          cancelBtn,
        ),
        el(
          "div", { class: "evo-pillar-bar", style: "height:6px" },
          el("span", { style: `width:${pct}%; background:var(--mem-accent)` }),
        ),
      ),
    );
    _pollTimer = setTimeout(() => {
      if (container.isConnected) renderExamsTab(container, uiState);
    }, 2500);
  } else {
    const lastErr = jobs.find((j) => j.status === "error");
    if (lastErr && Date.now() / 1000 - Number(lastErr.finished_at || 0) < 300) {
      shadowHeader.appendChild(el("div", { class: "err-text", style: "font-size:12px", text: `Последний прогон ${lastErr.run_id} завершился ошибкой: ${lastErr.error}` }));
    }
  }

  // --- 2. Quick Classic Exams row ---
  const runDetBtn = el("button", { type: "button", class: "btn sm", text: "Быстрый экзамен (16 кейсов · 0 ток.)" });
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
      await renderExamsTab(container, uiState);
    } catch (e) {
      toast(`Ошибка экзамена: ${e.message}`, "danger");
      runDetBtn.disabled = false;
      runLiveBtn.disabled = false;
      btn.textContent = orig;
    }
  };
  runDetBtn.addEventListener("click", () => launchExam("deterministic", runDetBtn));
  runLiveBtn.addEventListener("click", () => launchExam("live", runLiveBtn));

  const quickRow = el(
    "div", { class: "row", style: "justify-content:space-between; flex-wrap:wrap" },
    el("div", { class: "row", style: "gap:8px" }, runDetBtn, runLiveBtn),
    diff
      ? el("span", {
          class: `badge ${diff.overall_delta >= 0 ? "ok" : "danger"} tabular`,
          text: `Δ к прошлому (${diff.prev_version} → ${diff.current_version}): ${diff.overall_delta >= 0 ? "+" : ""}${diff.overall_delta}`,
        })
      : el("span", { class: "muted", text: "Быстрый офлайн-экзамен + живая история всех прогонов" }),
  );

  // --- 3. Active 24h Shadow Branches Strip ---
  let branchesBox = null;
  if (branches.length) {
    const gcBtn = el("button", { type: "button", class: "btn sm", text: "Очистить >24ч" });
    gcBtn.addEventListener("click", async () => {
      try {
        const r = await apiFetch("/api/v2/telemetry/shadow/branches/gc", { method: "POST" });
        toast(`Удалено веток: ${r.deleted_count} (${fmtBytes(r.freed_bytes || 0)})`, "ok");
        await renderExamsTab(container, uiState);
      } catch (e) {
        toast(`Ошибка GC: ${e.message}`, "danger");
      }
    });
    const listWrap = el("div", { class: "col", style: "gap:6px" });
    for (const b of branches.slice(0, 8)) {
      const delBtn = el("button", { type: "button", class: "btn sm", text: "Удалить" });
      delBtn.addEventListener("click", async () => {
        try {
          await apiFetch(`/api/v2/telemetry/shadow/branches/${encodeURIComponent(b.run_id)}`, { method: "DELETE" });
          toast(`Ветка ${b.run_id} удалена`, "ok");
          await renderExamsTab(container, uiState);
        } catch (e) {
          toast(`Ошибка удаления: ${e.message}`, "danger");
        }
      });
      const packBtn = b.has_report
        ? el("button", {
            type: "button",
            class: "btn sm",
            text: "Пакет для Antigravity",
            onclick: async () => {
              try {
                const md = await apiFetch(`/api/v2/telemetry/shadow/branches/${encodeURIComponent(b.run_id)}/examiner-pack`, { rawText: true });
                copyText(md, `Examiner Pack ${b.run_id}`);
              } catch (e) {
                toast(`Не удалось загрузить пакет: ${e.message}`, "danger");
              }
            },
          })
        : null;
      listWrap.appendChild(
        el(
          "div", { class: "list-item row", style: "justify-content:space-between; flex-wrap:wrap" },
          el(
            "div", { class: "row", style: "gap:8px; flex-wrap:wrap" },
            el("span", { class: "mono", style: "font-size:12.5px", text: b.run_id }),
            el("span", { class: `badge ${b.status === "done" ? "ok" : b.status === "running" ? "accent" : ""}`, text: `${b.suite || "shadow"} · ${b.media_mode || "mock"}` }),
            el("span", { class: "muted tabular", style: "font-size:12px", text: `${fmtBytes(b.size_bytes)} · артефактов: ${b.artifacts_count} · автоудаление через ${fmtTtl(b.remaining_sec)}` }),
          ),
          el("div", { class: "row", style: "gap:6px" }, packBtn, delBtn),
        ),
      );
    }
    branchesBox = el(
      "details", { class: "dossier-box" },
      el(
        "summary", { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px" },
        el("strong", { text: `Изолированные 24ч Shadow-ветки на диске (${branches.length})` }),
        gcBtn,
      ),
      el("div", { style: "margin-top:8px" }, listWrap),
    );
  }

  const out = el("div", { class: "col", style: "gap:12px" }, shadowHeader, quickRow, branchesBox);

  if (!runs.length) {
    out.appendChild(el("div", { class: "muted", text: "Прогонов экзамена ещё нет — запусти Shadow-бенчмарк или быстрый экзамен выше!" }));
    container.replaceChildren(out);
    return;
  }

  // --- 4. History Table of All Eval Runs ---
  const tbl = el(
    "table", { class: "tbl" },
    el("thead", {}, el("tr", {}, el("th", { text: "ID / Дата" }), el("th", { text: "Версия" }), el("th", { text: "Режим" }), el("th", { text: "Результат" }), el("th", { text: "Балл" }), el("th", { text: "Время / Токены / ₽" }))),
  );
  const tbody = el("tbody");
  if (!uiState.selectedExamId && runs.length) uiState.selectedExamId = runs[0].id;

  for (const r of runs) {
    const modeCls = r.mode === "shadow_bench" || r.mode === "polygon" ? "accent" : r.mode === "live" ? "ok" : "";
    const suiteTag = r.meta?.suite ? `:${r.meta.suite}` : "";
    const regCnt = Number(r.meta?.matrix_counts?.regressions || 0);
    const tr = el(
      "tr", { style: "cursor:pointer", class: uiState.selectedExamId === r.id ? "active" : "" },
      el("td", { class: "mono tabular", text: `#${r.id} · ${fmtShortTs(r.ts)}` }),
      el("td", { class: "mono", text: r.bot_version || "—" }),
      el("td", {}, el("span", { class: `badge ${modeCls}`, text: `${r.mode}${suiteTag}` })),
      el(
        "td", { class: "tabular" },
        el("span", { text: `${r.passed_cases}/${r.total_cases}` }),
        regCnt > 0 ? el("span", { class: "badge danger", style: "margin-left:6px", text: `-${regCnt} регр.` }) : null,
      ),
      el("td", {}, el("span", { class: `badge ${toneClass(scoreStatus(r.overall_score))} tabular`, text: `${r.overall_score}/100` })),
      el("td", { class: "tabular muted", text: `${r.total_ms}ms` + (r.total_tokens ? ` · ${fmtNum(r.total_tokens)} ток. (${r.total_cost_rub}₽)` : "") }),
    );
    tr.addEventListener("click", () => {
      uiState.selectedExamId = r.id;
      tbody.querySelectorAll("tr").forEach((x) => x.classList.remove("active"));
      tr.classList.add("active");
      loadExamDetail(detailHost, r.id, runs);
    });
    tbody.appendChild(tr);
  }
  tbl.appendChild(tbody);
  out.appendChild(wrapResponsiveTable(tbl, "История прогонов экзаменов"));
  out.appendChild(detailHost);
  container.replaceChildren(out);

  if (uiState.selectedExamId) {
    await loadExamDetail(detailHost, uiState.selectedExamId, runs);
  }
}

async function loadExamDetail(host, runId, allRuns = [], baselineId = null) {
  host.replaceChildren(el("div", { class: "dossier-box muted", text: `Загружаю результаты прогона #${runId}...` }));
  let run, matrix, branchReport = null;
  try {
    const matUrl = baselineId
      ? `/api/v2/telemetry/shadow/matrix/${runId}?baseline_id=${encodeURIComponent(baselineId)}`
      : `/api/v2/telemetry/shadow/matrix/${runId}`;
    [run, matrix] = await Promise.all([
      apiFetch(`/api/v2/telemetry/evals/${runId}`, { abortKey: "tel_eval_det" }),
      apiFetch(matUrl, { abortKey: "tel_eval_mat" }).catch(() => null),
    ]);
    const bid = run?.meta?.branch_id;
    if (bid) {
      branchReport = await apiFetch(`/api/v2/telemetry/shadow/branches/${encodeURIComponent(bid)}/report`, { abortKey: "tel_eval_br" }).catch(() => null);
    }
  } catch (e) {
    if (e.name !== "AbortError") host.replaceChildren(el("div", { class: "err-text", text: e.message }));
    return;
  }

  const richMap = {};
  for (const rc of branchReport?.cases || []) {
    richMap[rc.case_id] = rc;
  }

  // Regression Matrix Card
  let matrixEl = null;
  if (matrix && matrix.has_baseline) {
    const cnt = matrix.counts || {};
    const dlt = matrix.deltas || {};
    const dSc = fmtDelta(dlt.score, " балл");
    const dMs = fmtDelta(dlt.ms, "ms", true);
    const dTl = fmtDelta(dlt.tools, " тул.", true);
    const dRb = fmtDelta(dlt.cost_rub, "₽", true);

    const pills = [
      el("span", { class: `badge ${cnt.regressions > 0 ? "danger" : "ok"}`, text: `Регрессии: ${cnt.regressions || 0}` }),
      el("span", { class: `badge ${cnt.fixed > 0 ? "ok" : ""}`, text: `Исправлено: ${cnt.fixed || 0}` }),
      el("span", { class: `badge ${cnt.still_broken > 0 ? "warn" : ""}`, text: `Сломано: ${cnt.still_broken || 0}` }),
      el("span", { class: "badge", text: `Стабильно: ${cnt.stable || 0}` }),
    ];
    for (const d of [dSc, dMs, dTl, dRb]) {
      if (d) pills.push(el("span", { class: `badge ${d.cls} tabular`, text: `Δ ${d.text}` }));
    }

    const regRows = (matrix.regressions || []).map((x) =>
      el("div", { class: "err-text mono", style: "font-size:12px", text: `РЕГРЕССИЯ ${x.case_id}: ${x.prev_score} → ${x.score} · ${x.error || x.title}` }),
    );
    const fixRows = (matrix.fixed || []).map((x) =>
      el("div", { class: "mono", style: "font-size:12px; color:var(--mem-ok)", text: `ИСПРАВЛЕНО ${x.case_id}: ${x.prev_score} → ${x.score} · ${x.title}` }),
    );

    matrixEl = el(
      "div", { class: "list-item col", style: "gap:8px" },
      el("div", { class: "lbl", text: `Матрица регрессий vs #${matrix.baseline_id} (${matrix.baseline_version || "—"} → ${matrix.current_version || "—"})` }),
      el("div", { class: "row", style: "gap:6px; flex-wrap:wrap" }, ...pills),
      ...regRows,
      ...fixRows,
    );
  }

  const cats = Object.entries(run.category_scores || {});
  const catChips = el(
    "div", { class: "row", style: "gap:6px; flex-wrap:wrap" },
    ...cats.map(([k, v]) => el("span", { class: `badge ${toneClass(scoreStatus(v.score))} tabular`, text: `${k}: ${v.passed}/${v.total} (${v.score})` })),
  );

  const casesWrap = el("div", { class: "col", style: "gap:6px" });
  const branchId = run?.meta?.branch_id || "";
  for (const c of run.cases || []) {
    const rich = richMap[c.case_id] || null;
    const toolsStr = Array.isArray(c.tools) && c.tools.length ? c.tools.join(", ") : "0 тулов";
    const bodyBits = [];
    if (rich) {
      bodyBits.push(el("div", { class: "muted mono", style: "font-size:12px", text: `Чат: ${rich.chat_title} (${rich.chat_id}) · Контекст: ${rich.context_mode} · Media: ${rich.media_mode} · Раунды: ${rich.llm_rounds} · Recall: ${rich.recall_ms}ms / LLM: ${rich.llm_ms}ms / Tools: ${rich.tools_ms}ms` }));
      if (rich.prompts?.length) {
        bodyBits.push(el("div", { style: "font-size:12.5px", text: `Запрос(ы): ${rich.prompts.join(" → ")}` }));
      }
      if (rich.pass_rubric) {
        bodyBits.push(el("div", { class: "muted", style: "font-size:12px", text: `Рубрика: ${rich.pass_rubric}` }));
      }
      const files = rich.outbox?.files || [];
      if (files.length && branchId) {
        const previewRow = el("div", { class: "row", style: "gap:10px; flex-wrap:wrap; align-items:flex-start" });
        for (const f of files) {
          const url = `/api/v2/telemetry/shadow/branches/${encodeURIComponent(branchId)}/artifact/${encodeURIComponent(f.artifact)}`;
          const fnLow = String(f.filename || f.artifact || "").toLowerCase();
          const itemBox = el("div", { class: "col", style: "gap:4px; max-width:260px" });
          if (/\.(png|jpe?g|webp|gif)$/.test(fnLow)) {
            itemBox.appendChild(el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, el("img", { src: url, alt: f.filename, style: "max-width:240px; max-height:170px; border-radius:8px; box-shadow:var(--mem-shadow)" })));
          } else if (/\.(ogg|mp3|wav|m4a)$/.test(fnLow)) {
            itemBox.appendChild(el("audio", { src: url, controls: true, style: "max-width:240px; height:32px" }));
          }
          itemBox.appendChild(
            el("a", {
              href: url,
              target: "_blank",
              rel: "noopener noreferrer",
              class: "badge accent",
              text: `Артефакт: ${f.filename} (${fmtBytes(f.size_bytes)})`,
            }),
          );
          previewRow.appendChild(itemBox);
        }
        bodyBits.push(previewRow);
      }
      if (rich.outbox?.art_jobs?.length) {
        bodyBits.push(el("pre", { class: "code-box", style: "max-height:140px", text: "Art Jobs:\n" + JSON.stringify(rich.outbox.art_jobs, null, 2) }));
      }
      if (rich.state_diff?.total_mutations > 0) {
        bodyBits.push(el("pre", { class: "code-box", style: "max-height:180px", text: `DB State Diff (${rich.state_diff.total_mutations} мутаций):\n` + JSON.stringify(rich.state_diff, null, 2) }));
      }
    }
    bodyBits.push(
      el("pre", {
        class: "code-box",
        style: "max-height:200px",
        text: [
          c.error ? `ERROR: ${c.error}` : "",
          c.detail ? `DETAIL: ${c.detail}` : "",
          c.output_preview ? `OUTBOX:\n${c.output_preview}` : "",
        ].filter(Boolean).join("\n\n") || "(нет деталей)",
      }),
    );

    casesWrap.appendChild(
      el(
        "details", { class: "list-item" },
        el(
          "summary", { style: "cursor:pointer; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap" },
          el(
            "span", { class: "row", style: "gap:8px" },
            el("span", { class: `badge ${c.passed ? "ok" : "danger"}`, text: c.passed ? "PASS" : "FAIL" }),
            el("span", { class: "mono muted", style: "font-size:11.5px", text: c.category }),
            el("strong", { style: "font-size:13px", text: c.title }),
          ),
          el(
            "span", { class: "row muted tabular", style: "gap:8px; font-size:12px" },
            el("span", { text: `${c.score}/100` }),
            el("span", { class: "mono", text: toolsStr.slice(0, 48) }),
            el("span", { text: `${c.latency_ms}ms` + ((c.prompt_tokens || c.completion_tokens) ? ` · ${fmtNum(c.prompt_tokens + c.completion_tokens)} ток.` : "") }),
          ),
        ),
        el("div", { class: "col", style: "gap:6px; margin-top:8px" }, ...bodyBits),
      ),
    );
  }

  const headBtns = [el("button", { type: "button", class: "btn sm", text: "JSON", onclick: () => copyJson(branchReport || run, `Прогон #${run.id}`) })];
  const otherRuns = (allRuns || []).filter((x) => x.id !== run.id && (x.mode === run.mode || x.mode === "shadow_bench"));
  if (otherRuns.length) {
    const cmpSel = el(
      "select", { class: "inp mono", style: "font-size:12px; padding:3px 6px" },
      el("option", { value: "", text: "Сравнить с: авто-база" }),
      ...otherRuns.slice(0, 15).map((or) => el("option", { value: String(or.id), text: `vs #${or.id} (${or.bot_version || "?"} · ${or.overall_score})`, selected: baselineId && String(or.id) === String(baselineId) })),
    );
    cmpSel.addEventListener("change", () => loadExamDetail(host, runId, allRuns, cmpSel.value ? Number(cmpSel.value) : null));
    headBtns.unshift(cmpSel);
  }
  if (branchId && branchReport) {
    headBtns.unshift(
      el("button", {
        type: "button",
        class: "btn sm",
        text: "Пакет для Antigravity",
        onclick: async () => {
          try {
            const md = await apiFetch(`/api/v2/telemetry/shadow/branches/${encodeURIComponent(branchId)}/examiner-pack`, { rawText: true });
            copyText(md, `Examiner Pack #${run.id}`);
          } catch (e) {
            toast(`Ошибка: ${e.message}`, "danger");
          }
        },
      }),
    );
  }

  host.replaceChildren(
    el(
      "div", { class: "dossier-box col", style: "gap:10px" },
      el("div", { class: "row", style: "justify-content:space-between; flex-wrap:wrap" }, el("strong", { text: run.summary || `Экзамен #${run.id}` }), el("div", { class: "row", style: "gap:6px" }, ...headBtns)),
      matrixEl,
      catChips,
      casesWrap,
    ),
  );
}
