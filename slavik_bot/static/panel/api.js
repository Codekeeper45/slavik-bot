/** Single HTTP client for Unified Slavik Admin Panel (/api/v2 & /api) with AbortController. */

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
    else if (k === "disabled" || k === "checked") node[k] = Boolean(v);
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
    const tone = kind === "danger" ? "error" : kind === "ok" ? "success" : "neutral";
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
