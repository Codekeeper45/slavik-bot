/** Состояние провайдеров и лимиты аккаунтов CliProxy (Система → Провайдеры). Обычный скрипт, делит помощники с web_ui.html. */

const PROV_STATES = {
  ok: ['green', 'Работает'], active: ['green', 'Работает'], warn: ['yellow', 'Лимит'], quota: ['yellow', 'Лимит'],
  unconfigured: ['', 'Не настроен'], disabled: ['', 'Выключен'], down: ['red', 'Недоступен'], error: ['red', 'Ошибка'],
};

function provStatusBadge(st) {
  const [tone, label] = PROV_STATES[String(st || '').toLowerCase()] || ['red', st || 'Ошибка'];
  return `<span class="ax-badge ${tone}">${esc(label)}</span>`;
}

function fmtReset(iso) {
  const d = new Date(String(iso || ''));
  if (Number.isNaN(d.getTime())) return String(iso || '').slice(0, 22);
  const min = Math.round((d.getTime() - Date.now()) / 60000);
  if (min > 0 && min < 1440) return `через ${min >= 60 ? Math.floor(min / 60) + ' ч ' : ''}${min % 60} мин`;
  return fmtTime(d.getTime() / 1000);
}

function provCard(title, status, rows) {
  return `<article class="ax-prov-card"><header><h3>${title}</h3>${provStatusBadge(status)}</header><dl>${rows.filter(Boolean).map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl></article>`;
}

function renderProvidersHealth(data) {
  if (!data || !data.providers) return;
  const p = data.providers;
  const cp = p.cliproxy || {}, og = p.opencode_go || {}, orp = p.openrouter || {}, fi = p.fish_audio || {}, gs = p.google_stt || {}, st = p.studio || {};
  const ta = st.toster_archive || {};
  const hour = x => ['За час', `${num(x.calls_1h)} ${plural(x.calls_1h || 0, 'вызов', 'вызова', 'вызовов')}, ошибок ${num(x.errors_1h)}`];
  const pool = Object.entries(cp.by_provider || {}).map(([k, v]) => `${esc(k)} ${v.active ?? 0}/${v.total ?? 0}${v.limited ? `, в лимите ${v.limited}` : ''}`).join('<br>');
  const sttModels = Object.entries(gs.models || {}).map(([m, c]) =>
    `${esc(m.replace(/^gemini-/, ''))}: ${c.active} из ${gs.keys_total || 0}${c.cooling_429 ? `, остывают ${c.cooling_429}` : ''}${c.dead ? `, не работают ${c.dead}` : ''}`).join('<br>');

  byId('providersGrid').innerHTML = [
    provCard('CliProxy', cp.status, [
      ['Модели', cp.reachable ? `${num(cp.models_count)}, отвечает за ${fmtMs(cp.latency_ms)}` : esc(cp.error || 'не отвечает')],
      ['Аккаунты', cp.management_ok ? `работают ${num(cp.accounts_active)} из ${num(cp.accounts_total)}${cp.accounts_limited ? `, в лимите ${cp.accounts_limited}` : ''}` : cp.management_configured ? esc(cp.error || 'нет доступа') : 'пароль не задан'],
      pool && ['Состав', pool],
      hour(cp),
    ]),
    provCard('OpenCode Go', og.status, [
      ['Ключ', og.configured ? 'задан' : 'не задан'],
      ['Пауза Decision-1', Number(og.decision_cooldown_sec || 0) > 0 ? `${Number(og.decision_cooldown_sec)} с` : 'нет'],
      hour(og),
    ]),
    provCard('OpenRouter', orp.status, [
      ['Видео', `<span class="mono">${esc(shortModelLabel(orp.video_model) || 'не выбрана')}</span>`],
      ['Запасных для речи', String((orp.word_time_models || []).length)],
      hour(orp),
    ]),
    provCard('Fish Audio', fi.status, [
      ['Модель', `<span class="mono">${esc(fi.model || 's3-pro-free')}</span>`],
      ['Голоса Тостера', `проверено ${num(fi.verified_cast_count)}, без голоса ${num(fi.unvoiced_guarded_count)}`],
      hour(fi),
    ]),
    provCard('Распознавание речи Google', gs.status, [
      ['Ключей', `${num(gs.keys_total)}${Number(gs.max_429_cooldown_sec || 0) > 0 ? `, остывают до ${Number(gs.max_429_cooldown_sec)} с` : ''}`],
      sttModels && ['Модели', sttModels],
      ['Запасной путь', `${Number(gs.audio_proxy_cooldown_sec || 0) > 0 ? `пауза ${Number(gs.audio_proxy_cooldown_sec)} с` : 'свободен'}${(gs.bad_audio_models || []).length ? `, пропущено моделей ${gs.bad_audio_models.length}` : ''}`],
    ]),
    provCard('Видеостудия', ta.available && st.kimo_mcp_available ? 'ok' : ta.available ? 'warn' : 'down', [
      ['Архив Тостера', ta.available ? `${num(ta.videos_done)} видео, ${num(ta.utterances)} фраз` : 'недоступен'],
      ['Отбраковано голосов', num(st.bad_speakers_cached)],
      ['Поиск Kimo', st.kimo_mcp_available ? 'подключён' : 'отключён'],
      ['Загрузчик видео', `${esc(st.yt_dlp_version || 'нет')}${(st.js_runtimes || []).length ? ` (${esc(st.js_runtimes.join(', '))})` : ''}`],
    ]),
  ].join('');
  renderCliproxyAccounts(cp);
  byId('providersStatusMsg').textContent = data.ts ? `Проверено в ${fmtTime(data.ts)}${data.cached ? ', из кэша' : ''}` : '';
}

function cliproxyAccountRow(a, probed) {
  const pct = a.remaining_pct === undefined || a.remaining_pct === null || Number.isNaN(Number(a.remaining_pct)) ? null : Math.max(0, Math.min(100, Number(a.remaining_pct)));
  const fill = pct === null ? 'var(--accent)' : pct >= 40 ? 'var(--ok)' : pct >= 15 ? 'var(--warn)' : 'var(--danger)';
  const bad = a.quota_exceeded || a.unavailable || String(a.status).startsWith('auth_');
  const details = [
    a.plan_type,
    a.secondary_used_pct !== undefined && `за неделю осталось ${Math.round(100 - Number(a.secondary_used_pct))}%`,
    (a.top_limits || []).slice(0, 2).map(t => `${t.model}: ${t.remaining_pct}%`).join(', '),
    a.reset_at ? `сброс ${fmtReset(a.reset_at)}` : a.next_retry_after && `повтор ${fmtReset(a.next_retry_after)}`,
    a.status_message,
  ].filter(Boolean).join(' · ');
  return `<tr>
    <th scope="row" class="mono">${esc(a.account)}</th>
    <td>${esc(a.provider)}</td>
    <td><span class="ax-badge ${a.disabled ? '' : bad ? 'red' : pct !== null && pct < 20 ? 'yellow' : 'green'}">${esc(a.status)}</span></td>
    <td>${pct === null ? `<span class="list-sub">${probed ? 'не сообщает' : 'не проверялся'}</span>` : `<div class="ax-quota-cell"><progress class="ax-quota-bar" max="100" value="${pct}" style="--quota-fill:${fill}" aria-label="Осталось у ${esc(a.account)}"></progress><span class="ax-quota-pct">${pct}%</span></div>`}</td>
    <td class="list-sub">${esc(details || 'нет')}</td>
  </tr>`;
}

function renderCliproxyAccounts(cp) {
  const box = byId('cliproxyAccountsBlock');
  const accounts = cp.accounts || [];
  box.hidden = !(cp.management_ok && accounts.length);
  box.innerHTML = box.hidden ? '' : `
    <div class="ax-prov-accounts-head"><h3 id="cliproxyTableCaption">Аккаунты CliProxy</h3></div>
    <div class="ax-table-wrap ax-prov-table-wrap" tabindex="0" role="region" aria-labelledby="cliproxyTableCaption">
      <table class="ax-table ax-prov-table">
        <thead><tr><th>Аккаунт</th><th>Провайдер</th><th>Статус</th><th>Осталось</th><th>Подробности</th></tr></thead>
        <tbody>${accounts.map(a => cliproxyAccountRow(a, cp.probed_limits)).join('')}</tbody>
      </table>
    </div>`;
}

async function loadProvidersHealth(probeLimits = false, force = true) {
  const btn = byId('btnProbeCliproxy'), status = byId('providersStatusMsg');
  btn.disabled = true;
  status.textContent = 'Проверяю…';
  try {
    STORE.providers = await api(`/api/v2/providers/health?probe_limits=${probeLimits ? 1 : 0}&force=${force ? 1 : 0}`);
    renderProvidersHealth(STORE.providers);
  } catch (e) {
    status.textContent = e.message === 'Unauthorized' ? '' : `Не проверилось: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function saveCliproxyMgmtPassword(clear = false) {
  const inp = byId('cliproxyMgmtPw'), password = clear ? '' : inp.value.trim();
  if (!clear && !password) return toast('Введи пароль', 'warning');
  return runAction(async () => {
    const r = await api('/api/v2/providers/cliproxy-password', { method: 'POST', body: JSON.stringify({ password }) });
    inp.value = '';
    toast(clear ? 'Пароль забыт' : 'Пароль сохранён, проверяю лимиты', 'success');
    await loadProvidersHealth(Boolean(r.configured), true);
  }, 'Пароль не сохранился');
}
