/** Antigravity AI Reviewer banner & tab submodule for Screen 6 Telemetry (v9.0). */
import { apiFetch, el, toast } from "../api.js";
import { copyJson, copyText, fmtShortTs, fmtTs, scoreStatus, toneClass, toneColor } from "./telemetry_charts.js";

export const AI_CRITERIA_LABELS = {
  tool_rationality: "Рациональность тулов",
  memory_quality: "Память и точность фактов",
  decision_precision: "Точность Decision-1",
  persona_antislop: "Живость и анти-слоп",
  token_efficiency: "Экономичность (токены/время)",
};

export function renderReviewerBanner(host, rev, chatId, openTabAndTurn, reloadFn, uiState) {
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

export async function renderReviewerTab(container, benchmark, chatId, openTabAndTurn) {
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
