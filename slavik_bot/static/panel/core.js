/** Общие помощники панели: тема, числовые поля, уведомления, запросы, форматы. Обычный скрипт, грузится первым. */

const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
const jsArg = v => esc(JSON.stringify(String(v ?? '')));
const byId = id => document.getElementById(id);
const num = v => Number(v || 0).toLocaleString('ru-RU');
const emptyRow = (cols, text) => `<tr><td colspan="${cols}" class="empty-cell">${esc(text)}</td></tr>`;

function plural(n, one, few, many) {
  const a = Math.abs(n) % 100, b = a % 10;
  return a > 10 && a < 20 ? many : b === 1 ? one : b > 1 && b < 5 ? few : many;
}

function fmtMs(ms) {
  const n = Number(ms || 0);
  return n >= 1000 ? `${(n / 1000).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} с` : `${Math.round(n)} мс`;
}

function fmtTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const hm = d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
  return d.toDateString() === new Date().toDateString() ? hm : `${d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' })}, ${hm}`;
}

function chatName(cid) {
  const id = Number(cid);
  if (!id) return 'Без чата';
  const c = CHATS.find(x => Number(x.chat_id) === id);
  return (c && c.title) || (id > 0 ? 'Личный чат' : 'Неизвестный чат');
}

const chatsByName = () => CHATS.slice().sort((a, b) => (b.enabled - a.enabled) || String(a.title || '').localeCompare(String(b.title || ''), 'ru'));

// ---- Диалоги: закрытие кликом мимо там, где браузер не умеет closedby ----
if (!('closedBy' in HTMLDialogElement.prototype)) {
  const isOutside = (e, d) => {
    const r = d.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  document.querySelectorAll('dialog[closedby="any"]').forEach(d => {
    let downOut = false;
    d.addEventListener('pointerdown', e => { downOut = isOutside(e, d); });
    d.addEventListener('pointerup', e => { if (downOut && isOutside(e, d)) d.close(); });
  });
}

// ---- Тема ----
function getTheme() {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
}

function syncThemeBtn() {
  const dark = getTheme() === 'dark';
  document.getElementById('themeBtnLabel').textContent = dark ? 'Светлая' : 'Тёмная';
  document.getElementById('themeToggleIcon').innerHTML = dark
    ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>'
    : '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>';
}

function setColorScheme(mode) {
  const m = mode === 'dark' ? 'dark' : 'light';
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.content = m;
  document.documentElement.setAttribute('data-theme', m);
  try { localStorage.setItem('slavik_color_scheme', m); } catch (e) {}
  syncThemeBtn();
}

function toggleTheme() {
  setColorScheme(getTheme() === 'dark' ? 'light' : 'dark');
}

window.addEventListener('storage', (e) => {
  if (e.key === 'slavik_color_scheme' && (e.newValue === 'dark' || e.newValue === 'light')) setColorScheme(e.newValue);
});

// ---- Числовые поля ----
const SUPPORTS_FIELD_SIZING = typeof CSS !== 'undefined' && CSS.supports && CSS.supports('field-sizing', 'content');

function fitNum(el) {
  if (!el || SUPPORTS_FIELD_SIZING) return;
  const len = String(el.value ?? '').length;
  el.style.width = Math.max(2, Math.min(7.5, len + 0.6)) + 'ch';
}

function fitAllNums(root = document) {
  if (SUPPORTS_FIELD_SIZING) return;
  root.querySelectorAll('.num-sq-inp').forEach(fitNum);
}

function stepNum(id, delta, minVal = 0, maxVal = 999999, decimals = 0) {
  const el = document.getElementById(id);
  if (!el) return;
  let cur = Number(el.value);
  if (!Number.isFinite(cur)) cur = 0;
  let next = cur + Number(delta);
  if (Number.isFinite(minVal)) next = Math.max(minVal, next);
  if (Number.isFinite(maxVal)) next = Math.min(maxVal, next);
  el.value = decimals > 0 ? Number(next.toFixed(decimals)) : Math.round(next);
  fitNum(el);
  el.dispatchEvent(new Event('input', { bubbles: true }));
}

function numRowHtml(id, label, value, { min = 0, max = 999999, step = 1, unit = '', hint = '', onInput = '', key = '' } = {}) {
  const arrow = d => `<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="${d}"/></svg>`;
  const decimals = (String(step).split('.')[1] || '').length;
  const stepBtn = (word, delta, d) =>
    `<button type="button" class="num-sq-btn" aria-label="${word} ${esc(label)}" onclick="stepNum(${jsArg(id)},${delta},${min},${max},${decimals})">${arrow(d)}</button>`;
  return `
    <div class="num-row">
      <label class="num-row-lbl" for="${esc(id)}">${esc(label)}${hint ? `<span class="num-row-hint">${esc(hint)}</span>` : ''}</label>
      <span class="num-sq">
        <input id="${esc(id)}" class="num-sq-inp tabular" type="number" min="${min}" max="${max}" step="${step}" value="${esc(value)}"${key ? ` data-key="${esc(key)}" data-fallback="${esc(value)}"` : ''} oninput="fitNum(this)${onInput ? ';' + onInput : ''}">
        ${unit ? `<span class="num-sq-unit">${esc(unit)}</span>` : ''}
        <span class="num-sq-arrows">${stepBtn('Увеличить', step, 'M2.5 7.5 6 4l3.5 3.5')}${stepBtn('Уменьшить', -step, 'M2.5 4.5 6 8l3.5-3.5')}</span>
      </span>
    </div>`;
}

function switchHtml(id, label, on, { hint = '', attrs = '' } = {}) {
  return `<label class="sw-row"><span>${esc(label)}${hint ? `<span class="num-row-hint">${esc(hint)}</span>` : ''}</span><input type="checkbox" role="switch" class="ax-switch" id="${id}" ${on ? 'checked' : ''} ${attrs}></label>`;
}

// ---- Уведомления и подтверждения ----
function toast(msg, tone = 'neutral') {
  if (document.querySelector('dialog[open]')) {
    document.getElementById('srAnnounce').textContent = msg;
    return;
  }
  const region = document.getElementById('toastRegion');
  const el = document.createElement('div');
  const tid = 'toast_' + Date.now() + '_' + Math.random().toString(36).slice(2, 6);
  el.id = tid;
  el.className = 'ax-toast';
  el.setAttribute('popover', 'manual');
  const dotColor =
    tone === 'error' || tone === 'danger'
      ? 'var(--danger)'
      : tone === 'warning' || tone === 'warn'
        ? 'var(--warn)'
        : tone === 'success' || tone === 'ok'
          ? 'var(--ok)'
          : 'var(--accent)';
  el.innerHTML = `<span style="width:8px;height:8px;border-radius:99px;background:${dotColor};flex-shrink:0"></span><span style="flex:1">${esc(msg)}</span><button type="button" class="ax-btn ghost sm" style="min-height:24px;padding:0 6px" popovertarget="${tid}" popovertargetaction="hide" aria-label="Закрыть уведомление">×</button>`;
  region.appendChild(el);
  try { el.showPopover(); } catch (e) { el.classList.add(':popover-open'); }
  if (typeof document.ariaNotify === 'function') {
    try { document.ariaNotify(msg); } catch (e) {}
  } else {
    document.getElementById('srAnnounce').textContent = msg;
  }

  let timer = null;
  const dismiss = () => {
    if (el.contains(document.activeElement)) return;
    try { el.hidePopover(); } catch (e) {}
    setTimeout(() => el.remove(), 220);
  };
  const arm = () => { clearTimeout(timer); timer = setTimeout(dismiss, 3600); };
  el.addEventListener('focusin', () => clearTimeout(timer));
  el.addEventListener('focusout', arm);
  el.addEventListener('toggle', (ev) => { if (ev.newState === 'closed') setTimeout(() => el.remove(), 200); });
  arm();
}

function confirmAction(title, msg, okLabel = 'Подтвердить') {
  return new Promise((resolve) => {
    const dlg = document.getElementById('confirmDialog');
    document.getElementById('confirmTitle').textContent = title;
    document.getElementById('confirmMsg').textContent = msg;
    document.getElementById('confirmOkBtn').textContent = okLabel;
    dlg.returnValue = '';
    const onClose = () => {
      const ok = dlg.returnValue === 'confirm';
      dlg.returnValue = '';
      dlg.removeEventListener('close', onClose);
      resolve(ok);
    };
    dlg.addEventListener('close', onClose);
    dlg.showModal();
  });
}

// ---- Запросы ----
async function api(url, opts = {}) {
  const res = await fetch(url, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401 && url !== '/api/login') {
    const dlg = document.getElementById('loginDialog');
    if (!dlg.open) dlg.showModal();
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

async function runAction(fn, errPrefix = 'Ошибка') {
  try {
    return await fn();
  } catch (e) {
    if (e && e.message === 'Unauthorized') return;
    toast(`${errPrefix}: ${(e && e.message) || e}`, 'error');
  }
}

window.addEventListener('unhandledrejection', (ev) => {
  const msg = ev?.reason?.message || String(ev?.reason || '');
  if (!msg || msg === 'Unauthorized' || ev?.reason?.name === 'AbortError') return;
  toast(`Не получилось: ${msg}`, 'error');
});
