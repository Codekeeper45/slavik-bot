/** Screen 1: Recall Workbench (Live System 1 + Eq. 1-4 + KV-cache Turn Traces, 0 side-effects). */
import { apiFetch, el, toast, wrapResponsiveTable } from "../api.js?v=355";

function fmtNum(v, digits = 3) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  return Number(v).toFixed(digits);
}

function tierBadge(tier) {
  const t = String(tier || "COLD").toUpperCase();
  const cls = t === "HOT" ? "ok" : t === "Тёплая" ? "accent" : "";
  return el("span", { class: `badge ${cls}`, text: t });
}

function cacheBadge(pct) {
  if (pct === null || pct === undefined) return el("span", { class: "badge", text: "n/a" });
  const n = Number(pct);
  const cls = n >= 50 ? "ok" : n >= 15 ? "warn" : "danger";
  return el("span", { class: `badge ${cls} tabular`, text: `${n.toFixed(1)}%` });
}

export async function renderWorkbench(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  if (!cid) {
    root.appendChild(el("div", { class: "card muted", text: "Сначала выбери чат слева." }));
    return;
  }

  // --- Form card ---
  const queryInp = el("input", {
    class: "inp",
    id: "wbQuery",
    placeholder: "Например: что решили по серверу",
    value: "",
  });
  const senderInp = el("input", {
    class: "inp tabular",
    id: "wbSenderId",
    placeholder: "от имени Embro",
    value: "0",
  });
  const modeSel = el("select", { class: "sel", id: "wbMode" },
    el("option", { value: "", text: "Политикой чата" }),
    el("option", { value: "lite", text: "Простая" }),
    el("option", { value: "pro", text: "Полная" }),
    el("option", { value: "ultra", text: "Максимум" }),
  );
  const runBtn = el("button", { class: "btn primary", id: "wbRunBtn", text: "Проверить" });
  const resultHost = el("div", { class: "col", style: "gap:14px" });

  async function runPreview() {
    const q = queryInp.value.trim();
    if (!q) {
      toast("Введи тестовый запрос", "warn");
      return;
    }
    runBtn.disabled = true;
    runBtn.textContent = "Считаю...";
    try {
      const payload = {
        chat_id: cid,
        query: q,
        sender_id: Number(senderInp.value || 0),
        mode_override: modeSel.value || null,
      };
      const data = await apiFetch("/api/v2/recall/preview", { method: "POST", body: payload, abortKey: "wb_preview" });
      renderPreviewResult(resultHost, data);
    } catch (e) {
      if (e.name !== "AbortError") toast(e.message, "danger");
    } finally {
      runBtn.disabled = false;
      runBtn.textContent = "Проверить";
    }
  }

  runBtn.addEventListener("click", runPreview);
  queryInp.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") runPreview();
  });

  const formCard = el("div", { class: "card" },
    el("div", { class: "card-head" },
      el("h2", { class: "card-title", text: "Что Славик вспомнит" }),
      el("span", { class: "badge ok", text: "ничего не записывает" }),
    ),
    el("div", { class: "grid-3" },
      el("div", { style: "grid-column: span 2" },
        el("label", { class: "lbl", for: "wbQuery", text: "Запрос пользователя" }),
        queryInp,
      ),
      el("div", {},
        el("label", { class: "lbl", for: "wbMode", text: "Режим памяти" }),
        modeSel,
      ),
    ),
    el("div", { class: "row", style: "margin-top:10px; justify-content:space-between" },
      el("div", { class: "row" },
        el("label", { class: "lbl", for: "wbSenderId", style: "margin:0", text: "ID отправителя" }),
        el("div", { style: "width:160px" }, senderInp),
      ),
      runBtn,
    ),
  );

  root.appendChild(formCard);
  const skillList = el("div", { class: "col" });
  const skills = el("section", { class: "card" },
    el("h2", { class: "card-title", text: "Рабочие форматы" }), skillList);
  async function loadSkills() {
    const uid = Number(senderInp.value || 0);
    try {
      const data = await apiFetch(`/api/v2/recall/skills?chat_id=${cid}&user_id=${uid}`, { abortKey: "wbSkills" });
      skillList.replaceChildren();
      for (const item of data.skills) {
        const btn = el("button", { class: "btn", text: "Отозвать" });
        const scope = !item.scope_chat_id ? "Глобальный" : !item.subject_user_id ? "Чат" :
          `Участник ${item.subject_user_id} · чат ${item.scope_chat_id}`;
        btn.addEventListener("click", async () => {
          if (!confirm(`Отозвать формат «${item.task_family}»? ${scope}`)) return;
          try {
            await apiFetch(`/api/v2/recall/skills/${item.id}?chat_id=${item.scope_chat_id}`, { method: "DELETE" });
            await loadSkills();
          } catch (e) { toast(e.message, "danger"); }
        });
        skillList.appendChild(el("div", { class: "row" },
          el("div", { style: "flex:1;min-width:0;overflow-wrap:anywhere" },
            el("strong", { text: `${item.task_family} · ${item.capability}` }),
            el("div", { class: "muted", text: `${scope} · v${item.version}` }),
            el("div", { text: Object.entries(item.execution).map(([k,v]) =>
              `${k} — ${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · ") })), btn));
      }
      if (!data.skills.length) skillList.textContent = "Сохранённых форматов нет";
    } catch (e) { if (e.name !== "AbortError") toast(e.message, "danger"); }
  }
  senderInp.addEventListener("change", loadSkills);
  root.appendChild(skills);
  void loadSkills();
  root.appendChild(resultHost);

  // --- Recent Turn Traces Card ---
  const tracesCard = el("div", { class: "card" },
    el("div", { class: "card-head" },
      el("h2", { class: "card-title", text: "Последние ответы в чате" }),
      el("span", { class: "muted", text: "Клик по строке открывает детали шагов" }),
    ),
  );
  const traceDetailBox = el("div", { class: "hidden", style: "margin-top:12px" });
  try {
    const tr = await apiFetch(`/api/v2/turns?chat_id=${cid}&limit=20`, { abortKey: "wb_turns" });
    const turns = tr.turns || [];
    if (!turns.length) {
      tracesCard.appendChild(el("div", { class: "muted", text: "Ответов в этом чате пока не было." }));
    } else {
      const tbody = el("tbody");
      for (const t of turns) {
        const row = el("tr", { style: "cursor:pointer" },
          el("td", { class: "mono tabular", text: `#${t.id}` }),
          el("td", { text: t.sender_name || "—" }),
          el("td", { class: "mono", text: (t.model || "").split("/").pop() || "—" }),
          el("td", { class: "tabular", style: "white-space:nowrap", text: `${t.cached_tokens || 0} / ${t.prompt_tokens || 0}` }),
          el("td", {}, cacheBadge(t.cache_hit_pct)),
          el("td", { class: "tabular", style: "white-space:nowrap", text: `${t.latency_ms || 0} мс` }),
          el("td", { class: "muted", text: t.trigger_preview || "—" }),
        );
        row.addEventListener("click", async () => {
          traceDetailBox.classList.remove("hidden");
          traceDetailBox.innerHTML = "";
          traceDetailBox.appendChild(el("div", { class: "muted", text: `Загружаю ответ…` }));
          try {
            const det = await apiFetch(`/api/v2/turns/${t.id}/recall`, { abortKey: "wb_trace_det" });
            traceDetailBox.innerHTML = "";
            traceDetailBox.appendChild(
              el("div", { class: "item-row col" },
                el("div", { class: "row", style: "justify-content:space-between" },
                  el("strong", { text: `Ответ №${det.id} на сообщение №${det.trigger_msg_id}${det.sender_name ? ` · ${det.sender_name}` : ""}` }),
                  el("button", { class: "btn ghost sm", text: "Закрыть", onclick: () => traceDetailBox.classList.add("hidden") }),
                ),
                el("div", { class: "muted", text: det.note || "" }),
                el("div", { class: "mono", text: `Запрос: ${det.trigger_text || "—"}` }),
                el("div", { class: "code-box", text: `Шаги (${(det.steps || []).length}):\n${JSON.stringify(det.steps || [], null, 2)}\n\nОтвет:\n${det.final_preview || ""}` }),
              ),
            );
          } catch (e) {
            if (e.name !== "AbortError") toast(e.message, "danger");
          }
        });
        tbody.appendChild(row);
      }
      const trTbl = el("table", { class: "tbl" },
        el("thead", {},
          el("tr", {},
            el("th", { text: "ID" }),
            el("th", { text: "Кто" }),
            el("th", { text: "Модель" }),
            el("th", { text: "Из кэша / всего" }),
            el("th", { text: "Кэш" }),
            el("th", { text: "Время" }),
            el("th", { text: "Триггер" }),
          ),
        ),
        tbody,
      );
      tracesCard.appendChild(wrapResponsiveTable(trTbl, "Последние ходы чата"));
      tracesCard.appendChild(traceDetailBox);
    }
  } catch (e) {
    if (e.name !== "AbortError") tracesCard.appendChild(el("div", { class: "err-text", text: e.message }));
  }
  root.appendChild(tracesCard);
}

function renderPreviewResult(host, data) {
  host.innerHTML = "";
  const rec = data.recall || {};
  const ps = data.prompt_stats || {};
  const rb = data.rendered_blocks || {};
  const facts = rec.facts_situations || [];
  const pointers = rec.graph_pointers || [];
  const portraits = rec.portraits || [];
  const loops = rec.open_loops || [];
  const rejected = (rec.trace && (rec.trace.rejected_sample || rec.trace.rejected_preview)) || [];
  const fedPeers = (rec.trace && rec.trace.federated_peers) || [];
  const win = data.window || (ps.blocks && ps.blocks.window) || null;

  // KPIs
  host.appendChild(
    el("div", { class: "grid-4" },
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val", text: `${data.elapsed_ms ?? rec.elapsed_ms ?? 0} мс` }),
        el("div", { class: "kpi-lbl", text: `Время вспоминания · соседних чатов: ${fedPeers.length}` }),
      ),
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val", text: `${facts.length} / ${pointers.length}` }),
        el("div", { class: "kpi-lbl", text: "Факты / связи" }),
      ),
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val", text: win ? `${win.window_count ?? win.count ?? 0} (+${win.earlier_count ?? 0} архив)` : `${portraits.length} / ${loops.length}` }),
        el("div", { class: "kpi-lbl", text: win ? `Сообщения №${win.first_msg_id || 0}–${win.last_msg_id || 0}` : "Портреты / обещания" }),
      ),
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val mono", style: "font-size:13px", text: `${ps.prefix_hash || "—"}` }),
        el("div", { class: "kpi-lbl", text: `Отпечаток начала запроса · около ${ps.est_total_tokens || ps.total_est_tokens || 0} токенов` }),
      ),
    ),
  );

  if (fedPeers.length) {
    host.appendChild(
      el("div", { class: "card row", style: "gap:8px" },
        el("span", { class: "muted", text: "Память взята и из чатов:" }),
        ...fedPeers.map((p) =>
          el("span", {
            class: "badge accent",
            text: `${p.title} (${p.status} · ${p.shared_users} общ., ${Math.round((p.overlap_ratio || 0) * 100)}%)`,
          }),
        ),
      ),
    );
  }

  // Admitted table
  const admCard = el("div", { class: "card" },
    el("div", { class: "card-head" },
      el("h3", { class: "card-title", text: `Взял в ответ (${facts.length})` }),
      facts.length === 0 ? el("span", { class: "badge ok", text: "Ничего не вспомнил" }) : null,
    ),
  );
  if (!facts.length) {
    admCard.appendChild(el("div", { class: "muted", text: "Подходящих фактов нет, и Славик не станет их выдумывать." }));
  } else {
    const tbody = el("tbody");
    for (const f of facts) {
      tbody.appendChild(
        el("tr", {},
          el("td", { class: "mono", text: `#${f.id}` }),
          el("td", {}, tierBadge(f.tier)),
          el("td", { class: "mono", text: `${f.family}/${f.kind}` }),
          el("td", { class: "mono tabular", text: `pL=${fmtNum(f.p_lex, 4)} · pD=${fmtNum(f.p_dense, 4)}${f.exact_hit ? " · точное совпадение" : ""}` }),
          el("td", { class: "mono", text: `T${f.authority_tier}` }),
          el("td", {},
            f.is_federated
              ? el("span", { class: "badge accent", style: "margin-right:6px", text: `из: ${f.source_chat_title || f.source_chat_id}` })
              : null,
            f.statement,
          ),
        ),
      );
    }
    const admTbl = el("table", { class: "tbl" },
      el("thead", {},
        el("tr", {},
          el("th", { text: "ID" }),
          el("th", { text: "Источник" }),
          el("th", { text: "Тип" }),
          el("th", { text: "Вероятность случайности" }),
          el("th", { text: "Доверие" }),
          el("th", { text: "Утверждение" }),
        ),
      ),
      tbody,
    );
    admCard.appendChild(wrapResponsiveTable(admTbl, "Взятые факты"));
  }
  host.appendChild(admCard);

  // Graph Pointers + Rejected Trace
  if (pointers.length || rejected.length) {
    const row2 = el("div", { class: "grid-2" });
    const gCard = el("div", { class: "card" },
      el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Вспомнил по связям (${pointers.length})` }),
    );
    if (!pointers.length) {
      gCard.appendChild(el("div", { class: "muted", text: "По связям ничего не нашлось. Включается в «Правила и сон»." }));
    } else {
      const list = el("div", { class: "item-list" });
      for (const p of pointers) {
        list.appendChild(
          el("div", { class: "item-row" },
            el("div", { class: "row" },
              el("span", { class: "badge accent mono", text: `#${p.id} · ${p.role}` }),
              el("span", { class: "mono muted", text: `сила ${fmtNum(p.activation, 3)} · путь ${(p.path || []).join("→")} (${(p.edge_types || []).join(",")})` }),
            ),
            el("div", { style: "margin-top:4px", text: p.preview || p.statement || "" }),
          ),
        );
      }
      gCard.appendChild(list);
    }
    const rCard = el("div", { class: "card" },
      el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Отсеял как неподходящее (${rejected.length})` }),
    );
    if (!rejected.length) {
      rCard.appendChild(el("div", { class: "muted", text: "Отклонённых кандидатов не было." }));
    } else {
      const list = el("div", { class: "item-list" });
      for (const r of rejected) {
        list.appendChild(
          el("div", { class: "item-row mono", text: `#${r.id} [${r.family}] p_lex=${r.p_lex} p_dense=${r.p_dense} → ${r.reason}` }),
        );
      }
      rCard.appendChild(list);
    }
    row2.appendChild(gCard);
    row2.appendChild(rCard);
    host.appendChild(row2);
  }

  // Rendered blocks (Stable World vs Dynamic Tail)
  host.appendChild(
    el("div", { class: "grid-2" },
      el("div", { class: "card" },
        el("div", { class: "card-head" },
          el("h3", { class: "card-title", text: "Постоянная часть: мир чата" }),
          el("span", { class: "badge ok mono", text: `${(rb.stable_world || "").length} зн.` }),
        ),
        el("div", { class: "code-box", text: rb.stable_world || "(пусто — опубликуй снапшот во вкладке «Мир и Рефы»)" }),
      ),
      el("div", { class: "card" },
        el("div", { class: "card-head" },
          el("h3", { class: "card-title", text: "Меняется каждый ход" }),
          el("span", { class: "badge accent mono", text: `${(rb.dynamic_ctx || "").length} зн.` }),
        ),
        el("div", { class: "code-box", text: rb.dynamic_ctx || "(пусто)" }),
      ),
    ),
  );
}
