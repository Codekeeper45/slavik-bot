/** Screen 1: Recall Workbench (Live System 1 + Eq. 1-4 + KV-cache Turn Traces, 0 side-effects). */
import { apiFetch, el, toast } from "../api.js";

function fmtNum(v, digits = 3) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  return Number(v).toFixed(digits);
}

function tierBadge(tier) {
  const t = String(tier || "COLD").toUpperCase();
  const cls = t === "HOT" ? "ok" : t === "WARM" ? "accent" : "";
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
    placeholder: "Например: кто такой Пётр, что решили по серверу или бессмыслица для проверки honest-zero...",
    value: "",
  });
  const senderInp = el("input", {
    class: "inp tabular",
    id: "wbSenderId",
    placeholder: "0 (по умолч. owner)",
    value: "0",
  });
  const modeSel = el("select", { class: "sel", id: "wbMode" },
    el("option", { value: "", text: "Политикой чата" }),
    el("option", { value: "lite", text: "lite (только FTS + портреты)" }),
    el("option", { value: "pro", text: "pro (Eq.1 + L0-L3)" }),
    el("option", { value: "ultra", text: "ultra (Eq.1 + Eq.2 Graph + Local Dense)" }),
  );
  const runBtn = el("button", { class: "btn primary", id: "wbRunBtn", text: "Запустить Recall Preview (0 side-effects)" });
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
      runBtn.textContent = "Запустить Recall Preview (0 side-effects)";
    }
  }

  runBtn.addEventListener("click", runPreview);
  queryInp.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") runPreview();
  });

  const formCard = el("div", { class: "card" },
    el("div", { class: "card-head" },
      el("h2", { class: "card-title", text: "Dry-Run System 1 & Prompt Assembly" }),
      el("span", { class: "badge ok", text: "side_effects = 0" }),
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
  root.appendChild(resultHost);

  // --- Recent Turn Traces Card ---
  const tracesCard = el("div", { class: "card" },
    el("div", { class: "card-head" },
      el("h2", { class: "card-title", text: "Последние ходы чата & KV-Cache Telemetry" }),
      el("span", { class: "muted", text: "Клик по строке открывает детали шагов" }),
    ),
  );
  const traceDetailBox = el("div", { class: "hidden", style: "margin-top:12px" });
  try {
    const tr = await apiFetch(`/api/v2/turns?chat_id=${cid}&limit=20`, { abortKey: "wb_turns" });
    const turns = tr.turns || [];
    if (!turns.length) {
      tracesCard.appendChild(el("div", { class: "muted", text: "Пока нет записанных turn_traces для этого чата." }));
    } else {
      const tbody = el("tbody");
      for (const t of turns) {
        const row = el("tr", { style: "cursor:pointer" },
          el("td", { class: "mono tabular", text: `#${t.id}` }),
          el("td", { text: t.sender_name || "—" }),
          el("td", { class: "mono", text: (t.model || "").split("/").pop() || "—" }),
          el("td", { class: "tabular", style: "white-space:nowrap", text: `${t.cached_tokens || 0} / ${t.prompt_tokens || 0}` }),
          el("td", {}, cacheBadge(t.cache_hit_pct)),
          el("td", { class: "tabular", style: "white-space:nowrap", text: `${t.latency_ms || 0} ms` }),
          el("td", { class: "muted", text: t.trigger_preview || "—" }),
        );
        row.addEventListener("click", async () => {
          traceDetailBox.classList.remove("hidden");
          traceDetailBox.innerHTML = "";
          traceDetailBox.appendChild(el("div", { class: "muted", text: `Загрузка trace #${t.id}...` }));
          try {
            const det = await apiFetch(`/api/v2/turns/${t.id}/recall`, { abortKey: "wb_trace_det" });
            traceDetailBox.innerHTML = "";
            traceDetailBox.appendChild(
              el("div", { class: "item-row col" },
                el("div", { class: "row", style: "justify-content:space-between" },
                  el("strong", { text: `Trace #${det.id} · msg #${det.trigger_msg_id} · ${det.sender_name}` }),
                  el("button", { class: "btn ghost sm", text: "Закрыть", onclick: () => traceDetailBox.classList.add("hidden") }),
                ),
                el("div", { class: "muted", text: det.note || "" }),
                el("div", { class: "mono", text: `Trigger: ${det.trigger_text || "—"}` }),
                el("div", { class: "code-box", text: `Steps (${(det.steps || []).length}):\n${JSON.stringify(det.steps || [], null, 2)}\n\nFinal preview:\n${det.final_preview || ""}` }),
              ),
            );
          } catch (e) {
            if (e.name !== "AbortError") toast(e.message, "danger");
          }
        });
        tbody.appendChild(row);
      }
      tracesCard.appendChild(
        el("div", { class: "mem-tbl-wrap", tabindex: "0", role: "region", "aria-label": "Последние ходы чата" },
          el("table", { class: "tbl" },
            el("thead", {},
              el("tr", {},
                el("th", { text: "ID" }),
                el("th", { text: "Кто" }),
                el("th", { text: "Модель" }),
                el("th", { text: "Cached / Prompt" }),
                el("th", { text: "Hit %" }),
                el("th", { text: "Latency" }),
                el("th", { text: "Триггер" }),
              ),
            ),
            tbody,
          ),
        ),
      );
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
        el("div", { class: "kpi-val", text: `${data.elapsed_ms ?? rec.elapsed_ms ?? 0} ms` }),
        el("div", { class: "kpi-lbl", text: `System 1 Latency (${rec.mode || "pro"}) · peers:${fedPeers.length}` }),
      ),
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val", text: `${facts.length} / ${pointers.length}` }),
        el("div", { class: "kpi-lbl", text: "Admitted Facts / Graph Pointers" }),
      ),
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val", text: win ? `${win.window_count ?? win.count ?? 0} (+${win.earlier_count ?? 0} архив)` : `${portraits.length} / ${loops.length}` }),
        el("div", { class: "kpi-lbl", text: win ? `Dialogue Window #${win.first_msg_id || 0}..#${win.last_msg_id || 0} (anchor:#${win.anchor_msg_id || 0})` : "Portraits / Open Loops" }),
      ),
      el("div", { class: "kpi" },
        el("div", { class: "kpi-val mono", style: "font-size:13px", text: `${ps.prefix_hash || "—"}` }),
        el("div", { class: "kpi-lbl", text: `Prefix Hash · dyn:${ps.dynamic_hash || "—"} · ~${ps.est_total_tokens || ps.total_est_tokens || 0} tok` }),
      ),
    ),
  );

  if (fedPeers.length) {
    host.appendChild(
      el("div", { class: "card row", style: "gap:8px" },
        el("span", { class: "muted", text: "Активная межчатовая федерация (1-hop):" }),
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
      el("h3", { class: "card-title", text: `Прошедшие Eq. 1 Admission (${facts.length})` }),
      facts.length === 0 ? el("span", { class: "badge ok", text: "Honest-Zero []" }) : null,
    ),
  );
  if (!facts.length) {
    admCard.appendChild(el("div", { class: "muted", text: "Ни один кандидат не прошёл порог Eq. 1 (p <= alpha) — честный пустой отбор без галлюцинаций." }));
  } else {
    const tbody = el("tbody");
    for (const f of facts) {
      tbody.appendChild(
        el("tr", {},
          el("td", { class: "mono", text: `#${f.id}` }),
          el("td", {}, tierBadge(f.tier)),
          el("td", { class: "mono", text: `${f.family}/${f.kind}` }),
          el("td", { class: "mono tabular", text: `pL=${fmtNum(f.p_lex, 4)} · pD=${fmtNum(f.p_dense, 4)}${f.exact_hit ? " · EXACT" : ""}` }),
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
    admCard.appendChild(
      el("div", { class: "mem-tbl-wrap", tabindex: "0", role: "region", "aria-label": "Прошедшие Eq. 1 Admission" },
        el("table", { class: "tbl" },
          el("thead", {},
            el("tr", {},
              el("th", { text: "ID" }),
              el("th", { text: "Tier" }),
              el("th", { text: "Тип" }),
              el("th", { text: "Eq. 1 p-values" }),
              el("th", { text: "Auth" }),
              el("th", { text: "Утверждение" }),
            ),
          ),
          tbody,
        ),
      ),
    );
  }
  host.appendChild(admCard);

  // Graph Pointers + Rejected Trace
  if (pointers.length || rejected.length) {
    const row2 = el("div", { class: "grid-2" });
    const gCard = el("div", { class: "card" },
      el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Eq. 2 Graph Pointers (${pointers.length})` }),
    );
    if (!pointers.length) {
      gCard.appendChild(el("div", { class: "muted", text: "Нет графовых переходов (включи режим ultra или добавь связи)." }));
    } else {
      const list = el("div", { class: "item-list" });
      for (const p of pointers) {
        list.appendChild(
          el("div", { class: "item-row" },
            el("div", { class: "row" },
              el("span", { class: "badge accent mono", text: `#${p.id} · ${p.role}` }),
              el("span", { class: "mono muted", text: `act=${fmtNum(p.activation, 3)} · path=${(p.path || []).join("→")} (${(p.edge_types || []).join(",")})` }),
            ),
            el("div", { style: "margin-top:4px", text: p.preview || p.statement || "" }),
          ),
        );
      }
      gCard.appendChild(list);
    }
    const rCard = el("div", { class: "card" },
      el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Отсеяно конформным гейтом Eq. 1 (${rejected.length})` }),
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
          el("h3", { class: "card-title", text: "Cache-Stable World Block (идёт в prefix)" }),
          el("span", { class: "badge ok mono", text: `${(rb.stable_world || "").length} chars` }),
        ),
        el("div", { class: "code-box", text: rb.stable_world || "(пусто — опубликуй снапшот во вкладке «Мир и Рефы»)" }),
      ),
      el("div", { class: "card" },
        el("div", { class: "card-head" },
          el("h3", { class: "card-title", text: "Dynamic Tail Context (конец промпта, НЕ ломает KV-кэш)" }),
          el("span", { class: "badge accent mono", text: `${(rb.dynamic_ctx || "").length} chars` }),
        ),
        el("div", { class: "code-box", text: rb.dynamic_ctx || "(пусто)" }),
      ),
    ),
  );
}
