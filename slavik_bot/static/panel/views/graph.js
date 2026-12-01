/** Screen 4: Associative Graph Explorer (Eq. 2 Neighborhood SVG + Edge Inspector & Admin Suppression). */
import { apiFetch, el, toast } from "../api.js";

const EDGE_TYPES = [
  "explicit_reference",
  "verified_relation",
  "elaborates",
  "same_series",
  "causes",
  "contrasts",
  "shared_specific_entity",
  "temporal_next",
  "mentions",
  "cooccurrence",
];

const FAMILY_COLORS = {
  atomic: "#5b8cff",
  situation: "#2dd4bf",
  portrait: "#f59e0b",
  culture: "#a78bfa",
  experience: "#f472b6",
};

function svgEl(tag, attrs = {}) {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
}

export async function renderGraph(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  if (!cid) {
    root.appendChild(el("div", { class: "card muted", text: "Сначала выбери чат слева." }));
    return;
  }

  let refId = Number(state.graphRef || 0);
  let depth = Number(state.graphDepth || 1);
  let includeSup = Boolean(state.graphIncludeSup);

  const refInp = el("input", { class: "inp tabular", value: String(refId), placeholder: "0 (все свежие рёбра)" });
  const depthSel = el("select", { class: "sel" },
    el("option", { value: "1", text: "depth = 1" }),
    el("option", { value: "2", text: "depth = 2" }),
  );
  depthSel.value = String(depth);
  const supChk = el("input", { type: "checkbox" });
  supChk.checked = includeSup;
  const loadBtn = el("button", { class: "btn primary sm", text: "Загрузить окрестность" });

  const svgHost = el("div");
  const inspectorHost = el("div", { class: "card col", style: "gap:8px" });
  const tableHost = el("div", { class: "card hidden" });

  async function refresh() {
    refId = Number(refInp.value || 0);
    depth = Number(depthSel.value || 1);
    includeSup = Boolean(supChk.checked);
    state.graphRef = refId;
    state.graphDepth = depth;
    state.graphIncludeSup = includeSup;

    try {
      const data = await apiFetch(
        `/api/v2/chats/${cid}/neighborhood?ref=${refId}&depth=${depth}&include_suppressed=${includeSup ? "true" : "false"}`,
        { abortKey: "graph_nb" },
      );
      drawGraph(data);
    } catch (e) {
      if (e.name !== "AbortError") toast(e.message, "danger");
    }
  }

  function showEdgeInspector(edge) {
    inspectorHost.innerHTML = "";
    if (!edge) {
      inspectorHost.appendChild(el("div", { class: "muted", text: "Кликни на любое ребро графа (или строку таблицы), чтобы увидеть его вес Eq. 2, основание и подавить/восстановить связь." }));
      return;
    }
    const reasonInp = el("input", { class: "inp", value: edge.suppress_reason || "noisy_link", placeholder: "Причина подавления..." });
    const supBtn = el("button", {
      class: "btn danger sm",
      text: "Suppress Edge (навсегда)",
      onclick: async () => {
        try {
          await apiFetch(`/api/v2/edges/${edge.id}/suppress`, { method: "POST", body: { reason: reasonInp.value.trim() || "noisy_link" } });
          toast(`Ребро #${edge.id} подавлено — переиндексация не вернёт его`);
          refresh();
        } catch (e) {
          toast(e.message, "danger");
        }
      },
    });
    const resBtn = el("button", {
      class: "btn primary sm",
      text: "Restore Edge",
      onclick: async () => {
        try {
          await apiFetch(`/api/v2/edges/${edge.id}/restore`, { method: "POST" });
          toast(`Ребро #${edge.id} восстановлено`);
          refresh();
        } catch (e) {
          toast(e.message, "danger");
        }
      },
    });
    inspectorHost.appendChild(
      el("div", { class: "col", style: "gap:8px" },
        el("div", { class: "row", style: "justify-content:space-between" },
          el("strong", { class: "mono", text: `Edge #${edge.id}: #${edge.src_version} → #${edge.dst_version}` }),
          edge.suppressed_by_admin
            ? el("span", { class: "badge danger", text: "SUPPRESSED" })
            : el("span", { class: "badge ok", text: "ACTIVE" }),
        ),
        el("div", { class: "mono muted", text: `type=${edge.edge_type} · weight=${edge.weight} · dir=${edge.direction} · basis=${edge.basis || "—"}` }),
        edge.suppressed_by_admin
          ? el("div", { class: "row" }, el("span", { class: "muted", text: `reason: ${edge.suppress_reason || "—"}` }), resBtn)
          : el("div", { class: "row" }, el("div", { style: "flex:1" }, reasonInp), supBtn),
      ),
    );
  }

  function drawGraph(data) {
    svgHost.innerHTML = "";
    tableHost.innerHTML = "";
    const nodes = data.nodes || [];
    const edges = data.edges || [];
    showEdgeInspector(edges[0] || null);

    if (!nodes.length) {
      tableHost.classList.add("hidden");
      svgHost.appendChild(el("div", { class: "card muted", text: "Связей в графе пока нет — создай верифицированное ребро ниже или включи режим ultra." }));
      return;
    }
    tableHost.classList.remove("hidden");

    const W = 900;
    const H = 420;
    const cx = W / 2;
    const cy = H / 2;
    const pos = new Map();
    const centerNode = nodes.find((n) => Number(n.id) === Number(data.center));
    const others = nodes.filter((n) => !centerNode || Number(n.id) !== Number(centerNode.id));
    if (centerNode) pos.set(Number(centerNode.id), { x: cx, y: cy });
    const R = Math.min(W, H) * 0.37;
    others.forEach((n, idx) => {
      const ang = (2 * Math.PI * idx) / Math.max(1, others.length) - Math.PI / 2;
      pos.set(Number(n.id), { x: cx + R * Math.cos(ang), y: cy + R * Math.sin(ang) });
    });

    const svg = svgEl("svg", { class: "graph-svg", viewBox: `0 0 ${W} ${H}` });
    for (const e of edges) {
      const p1 = pos.get(Number(e.src_version));
      const p2 = pos.get(Number(e.dst_version));
      if (!p1 || !p2) continue;
      const line = svgEl("line", {
        x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
        stroke: e.suppressed_by_admin ? "var(--mem-danger)" : "var(--mem-edge)",
        "stroke-width": Math.max(1.5, Number(e.weight || 0.5) * 3.2),
        "stroke-dasharray": e.suppressed_by_admin ? "6,4" : "none",
        style: "cursor:pointer",
      });
      line.addEventListener("click", () => showEdgeInspector(e));
      svg.appendChild(line);

      const mx = (p1.x + p2.x) / 2;
      const my = (p1.y + p2.y) / 2;
      const lbl = svgEl("text", {
        x: mx, y: my - 4,
        fill: e.suppressed_by_admin ? "var(--mem-danger)" : "var(--mem-muted)",
        "font-size": "10", "text-anchor": "middle",
        style: "cursor:pointer; user-select:none",
      });
      lbl.textContent = `${e.edge_type} (${Number(e.weight || 0).toFixed(2)})`;
      lbl.addEventListener("click", () => showEdgeInspector(e));
      svg.appendChild(lbl);
    }

    for (const n of nodes) {
      const p = pos.get(Number(n.id));
      if (!p) continue;
      const isCenter = Number(n.id) === Number(data.center);
      const col = FAMILY_COLORS[n.family] || "#5b8cff";
      const g = svgEl("g", { style: "cursor:pointer" });
      g.addEventListener("click", () => {
        refInp.value = String(n.id);
        refresh();
      });
      g.appendChild(svgEl("circle", {
        cx: p.x, cy: p.y, r: isCenter ? 22 : 16,
        fill: col, "fill-opacity": "0.22",
        stroke: col, "stroke-width": isCenter ? 2.8 : 1.8,
      }));
      const idTxt = svgEl("text", {
        x: p.x, y: p.y + 4, fill: "var(--mem-text)", "font-size": "11", "font-weight": "700", "text-anchor": "middle",
      });
      idTxt.textContent = `#${n.id}`;
      g.appendChild(idTxt);

      const cap = svgEl("text", {
        x: p.x, y: p.y + 32, fill: "var(--mem-muted)", "font-size": "10.5", "text-anchor": "middle",
      });
      cap.textContent = String(n.label || "").slice(0, 28);
      g.appendChild(cap);
      svg.appendChild(g);
    }
    svgHost.appendChild(svg);

    // Table of edges
    const tbody = el("tbody");
    for (const e of edges) {
      const tr = el("tr", { style: "cursor:pointer", onclick: () => showEdgeInspector(e) },
        el("td", { class: "mono", text: `#${e.id}` }),
        el("td", { class: "mono", text: `#${e.src_version} → #${e.dst_version}` }),
        el("td", { class: "mono", text: e.edge_type }),
        el("td", { class: "tabular", text: Number(e.weight || 0).toFixed(2) }),
        el("td", { text: e.basis || "—" }),
        el("td", {}, e.suppressed_by_admin ? el("span", { class: "badge danger", text: "suppressed" }) : el("span", { class: "badge ok", text: "active" })),
      );
      tbody.appendChild(tr);
    }
    tableHost.appendChild(el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Рёбра окрестности (${edges.length})` }));
    tableHost.appendChild(
      el("div", { class: "mem-tbl-wrap", tabindex: "0", role: "region", "aria-label": "Рёбра окрестности" },
        el("table", { class: "tbl" },
          el("thead", {}, el("tr", {},
            el("th", { text: "ID" }),
            el("th", { text: "Связь" }),
            el("th", { text: "Тип" }),
            el("th", { text: "Вес" }),
            el("th", { text: "Основание" }),
            el("th", { text: "Статус" }),
          )),
          tbody,
        ),
      ),
    );
  }

  loadBtn.addEventListener("click", refresh);

  // Create Edge form
  const srcInp = el("input", { class: "inp tabular", placeholder: "src_version ID" });
  const dstInp = el("input", { class: "inp tabular", placeholder: "dst_version ID" });
  const typeSel = el("select", { class: "sel" }, ...EDGE_TYPES.map((t) => el("option", { value: t, text: t })));
  const basisInp = el("input", { class: "inp", value: "admin_manual", placeholder: "Основание (basis)" });
  const createBtn = el("button", { class: "btn primary sm", text: "Создать ребро" });
  createBtn.addEventListener("click", async () => {
    const s = Number(srcInp.value || 0);
    const d = Number(dstInp.value || 0);
    if (!s || !d || s === d) return toast("Укажи разные ID src и dst", "warn");
    try {
      await apiFetch("/api/v2/edges", {
        method: "POST",
        body: { chat_id: cid, src_version: s, dst_version: d, edge_type: typeSel.value, basis: basisInp.value.trim() || "admin_manual" },
      });
      toast("Ребро добавлено");
      refresh();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  root.appendChild(
    el("div", { class: "card row", style: "justify-content:space-between" },
      el("div", { class: "row" },
        el("label", { class: "lbl", style: "margin:0", text: "Центр #id:" }),
        el("div", { style: "width:110px" }, refInp),
        el("div", { style: "width:120px" }, depthSel),
        el("label", { class: "row muted", style: "cursor:pointer" }, supChk, "Показывать подавленные"),
      ),
      loadBtn,
    ),
  );
  root.appendChild(svgHost);
  root.appendChild(inspectorHost);
  root.appendChild(
    el("div", { class: "card col", style: "gap:8px" },
      el("h3", { class: "card-title", text: "Добавить верифицированное ребро" }),
      el("div", { class: "grid-4" }, srcInp, dstInp, typeSel, basisInp),
      el("div", { class: "row", style: "justify-content:flex-end" }, createBtn),
    ),
  );
  root.appendChild(tableHost);

  await refresh();
}
