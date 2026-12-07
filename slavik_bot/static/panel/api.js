/** Single HTTP client & native UI primitives for Unified Slavik Admin Panel (/api/v2 & /api). */

const activeControllers = new Map();

export function abortAllInFlight(exceptKeys = []) {
  const skip = new Set(exceptKeys);
  for (const [k, ctrl] of activeControllers.entries()) {
    if (skip.has(k)) continue;
    try { ctrl.abort(); } catch {}
    activeControllers.delete(k);
  }
}

export async function apiFetch(path, { method = "GET", body = null, abortKey = "", rawText = false } = {}) {
  let signal;
  if (abortKey) {
    const prev = activeControllers.get(abortKey);
    if (prev) prev.abort();
    const ctrl = new AbortController();
    activeControllers.set(abortKey, ctrl);
    signal = ctrl.signal;
  }
  const opts = {
    method,
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    signal,
  };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401) {
    window.dispatchEvent(new CustomEvent("slavik:auth_required"));
    throw new Error("Требуется вход (401)");
  }
  if (rawText) {
    const txt = await res.text();
    if (!res.ok) {
      const err = new Error(txt || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return txt;
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || data);
    const err = new Error(detail || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = String(v);
    else if (k === "disabled" || k === "checked" || k === "autofocus" || k === "required") node[k] = Boolean(v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, String(v));
  }
  for (const ch of children.flat()) {
    if (ch === null || ch === undefined || ch === false) continue;
    node.appendChild(typeof ch === "string" || typeof ch === "number" ? document.createTextNode(String(ch)) : ch);
  }
  return node;
}

export function toast(msg, kind = "ok") {
  if (typeof window.toast === "function") {
    const tone =
      kind === "danger" || kind === "error"
        ? "error"
        : kind === "warn" || kind === "warning"
          ? "warning"
          : kind === "ok" || kind === "success"
            ? "success"
            : "neutral";
    window.toast(String(msg), tone);
    return;
  }
  const bar = document.getElementById("toastBar");
  if (!bar) return;
  bar.textContent = String(msg);
  bar.className = `toast ${kind}`;
  clearTimeout(bar._t);
  bar._t = setTimeout(() => bar.classList.add("hidden"), 3400);
}

function _attachClosedByFallback(dialog) {
  if ("closedBy" in HTMLDialogElement.prototype) return;
  const outside = (e) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", (e) => { pressedOutside = outside(e); });
  dialog.addEventListener("pointerup", (e) => { if (pressedOutside && outside(e)) dialog.close(); });
}

/** Native modal confirmation dialog (<dialog>.showModal(), autofocus on Cancel for destructive actions). */
export function openModalConfirm({
  title = "Подтверждение действия",
  message = "",
  confirmText = "Подтвердить",
  cancelText = "Отмена",
  danger = true,
} = {}) {
  return new Promise((resolve) => {
    const titleId = `dlg_title_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    const cancelBtn = el("button", {
      value: "cancel",
      class: "ax-btn secondary",
      text: cancelText,
      autofocus: Boolean(danger),
    });
    const okBtn = el("button", {
      value: "confirm",
      class: danger ? "ax-btn destructive" : "ax-btn primary",
      text: confirmText,
      autofocus: !danger,
    });
    const dlg = el(
      "dialog",
      { class: "ax-dialog", closedby: "any", "aria-labelledby": titleId },
      el(
        "div",
        { class: "ax-dialog-body" },
        el("h1", { id: titleId, class: "ax-dialog-title", text: title }),
        el("p", { style: "margin:0; color:var(--ink-2); white-space:pre-wrap", text: message }),
      ),
      el("form", { method: "dialog", class: "ax-dialog-actions" }, cancelBtn, okBtn),
    );
    _attachClosedByFallback(dlg);
    dlg.addEventListener("close", () => {
      const ok = dlg.returnValue === "confirm";
      dlg.returnValue = "";
      dlg.remove();
      resolve(ok);
    });
    document.body.appendChild(dlg);
    dlg.showModal();
  });
}

/** Native modal text prompt dialog (<dialog>.showModal(), replaces window.prompt). */
export function openModalPrompt({
  title = "Ввод значения",
  label = "",
  value = "",
  placeholder = "",
  confirmText = "Сохранить",
  cancelText = "Отмена",
  multiline = false,
} = {}) {
  return new Promise((resolve) => {
    const titleId = `dlg_pr_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    const fieldId = `${titleId}_inp`;
    const inp = multiline
      ? el("textarea", { id: fieldId, class: "ax-textarea", placeholder, autofocus: true }, value)
      : el("input", { id: fieldId, class: "ax-input", value, placeholder, autofocus: true });
    if (multiline) inp.value = value;

    const form = el(
      "form",
      { method: "dialog" },
      el(
        "div",
        { class: "ax-dialog-body" },
        el("h1", { id: titleId, class: "ax-dialog-title", text: title }),
        el(
          "div",
          { class: "ax-field" },
          label ? el("label", { class: "ax-label", for: fieldId, text: label }) : null,
          inp,
        ),
      ),
      el(
        "div",
        { class: "ax-dialog-actions" },
        el("button", { type: "submit", value: "cancel", formnovalidate: "true", class: "ax-btn secondary", text: cancelText }),
        el("button", { type: "submit", value: "confirm", class: "ax-btn primary", text: confirmText }),
      ),
    );
    const dlg = el("dialog", { class: "ax-dialog", closedby: "any", "aria-labelledby": titleId }, form);
    _attachClosedByFallback(dlg);
    dlg.addEventListener("close", () => {
      const res = dlg.returnValue === "confirm" ? inp.value : null;
      dlg.returnValue = "";
      dlg.remove();
      resolve(res);
    });
    document.body.appendChild(dlg);
    dlg.showModal();
    try { inp.focus(); inp.select?.(); } catch {}
  });
}

function _svgArrow(up) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 12 12");
  s.setAttribute("fill", "none");
  s.setAttribute("stroke", "currentColor");
  s.setAttribute("stroke-width", "1.8");
  s.setAttribute("stroke-linecap", "round");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", up ? "M2.5 7.5 6 4l3.5 3.5" : "M2.5 4.5 6 8l3.5-3.5");
  s.appendChild(p);
  return s;
}

/** DESIGN.md borderless label-left numeric row with auto-sizing .num-sq and ▲/▼ steppers. */
export function makeNumRow(label, {
  value = 0,
  min = null,
  max = null,
  step = 1,
  decimals = 0,
  unit = "",
  hint = "",
  badge = null,
  onChange = null,
} = {}) {
  const id = `nr_${Math.random().toString(36).slice(2, 9)}`;
  const inp = el("input", {
    id,
    class: "num-sq-inp tabular",
    type: "number",
    step: String(step),
    value: String(value ?? ""),
  });
  if (min !== null && min !== undefined) inp.setAttribute("min", String(min));
  if (max !== null && max !== undefined) inp.setAttribute("max", String(max));

  const fit = () => {
    if (typeof window.fitNum === "function") window.fitNum(inp);
  };
  const applyStep = (dir) => {
    let cur = Number(inp.value);
    if (!Number.isFinite(cur)) cur = 0;
    let next = cur + dir * Number(step || 1);
    if (min !== null && min !== undefined && Number.isFinite(Number(min))) next = Math.max(Number(min), next);
    if (max !== null && max !== undefined && Number.isFinite(Number(max))) next = Math.min(Number(max), next);
    inp.value = decimals > 0 ? String(Number(next.toFixed(decimals))) : String(Math.round(next));
    fit();
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
  };

  inp.addEventListener("input", () => {
    fit();
    if (onChange) onChange(Number(inp.value));
  });

  const upBtn = el("button", { type: "button", class: "num-sq-btn", "aria-label": `Увеличить ${label}` }, _svgArrow(true));
  const dnBtn = el("button", { type: "button", class: "num-sq-btn", "aria-label": `Уменьшить ${label}` }, _svgArrow(false));
  upBtn.addEventListener("click", () => applyStep(1));
  dnBtn.addEventListener("click", () => applyStep(-1));

  const lblNode = el(
    "label",
    { class: "num-row-lbl", for: id },
    el("span", { class: "row", style: "gap:6px; align-items:center" }, el("span", { text: label }), badge || null),
    hint ? el("span", { class: "num-row-hint", text: hint }) : null,
  );
  const sq = el(
    "span",
    { class: "num-sq" },
    inp,
    unit ? el("span", { class: "num-sq-unit", text: unit }) : null,
    el("span", { class: "num-sq-arrows" }, upBtn, dnBtn),
  );
  const row = el("div", { class: "num-row" }, lblNode, sq);
  fit();
  return { row, input: inp };
}

/** DESIGN.md tactile switch row using native <input type="checkbox" switch role="switch" class="ax-switch">. */
export function makeSwitchRow(label, checked = false, { hint = "", badge = null, compact = false, onChange = null } = {}) {
  const inp = el("input", { type: "checkbox", role: "switch", class: "ax-switch", checked: Boolean(checked) });
  inp.setAttribute("switch", "");
  if (onChange) inp.addEventListener("change", () => onChange(Boolean(inp.checked)));
  if (compact) {
    const row = el(
      "label",
      { class: "ax-switch-label" },
      inp,
      el("span", { text: label }),
      badge || null,
    );
    return { row, input: inp };
  }
  const left = el(
    "span",
    { style: "display:flex; flex-direction:column; gap:1px; min-width:0" },
    el("span", { class: "row", style: "gap:6px; align-items:center" }, el("span", { text: label }), badge || null),
    hint ? el("span", { class: "num-row-hint", text: hint }) : null,
  );
  const row = el("label", { class: "sw-row" }, left, inp);
  return { row, input: inp };
}

/** Wraps a semantic <table> in a keyboard-scrollable @container-responsive region with automatic data-label injection. */
export function wrapResponsiveTable(tableEl, ariaLabel = "Таблица") {
  const ths = Array.from(tableEl.querySelectorAll("thead th")).map((th) => th.textContent.trim());
  if (ths.length) {
    for (const tr of tableEl.querySelectorAll("tbody tr")) {
      const tds = tr.querySelectorAll("td");
      tds.forEach((td, i) => {
        if (ths[i] && !td.hasAttribute("data-label")) {
          td.setAttribute("data-label", ths[i]);
        }
      });
    }
  }
  return el(
    "div",
    { class: "mem-tbl-wrap table-wrapper", tabindex: "0", role: "region", "aria-label": ariaLabel },
    tableEl,
  );
}
