/** Простые экраны: журнал, арты, навыки, чёрный список, лор, характеры, песочницы, вход. Делит помощники и STORE с web_ui.html. */

// ---- Журнал ----
const toolBadge = s => `<span class="ax-badge ${s.ok ? '' : 'red'}">${esc(s.tool)} ${fmtMs(s.ms)}</span>`;
function renderJournal() {
  const st = STORE.status;
  byId('byModelBody').innerHTML = (st.stats?.by_model || []).map(m => {
    const pct = m.pt > 0 ? Math.round((m.cat / m.pt) * 100) : 0;
    return `<tr>
      <td data-label="Модель" class="mono">${esc(m.model)}</td>
      <td data-label="Вызовы" class="tabular">${num(m.calls)}</td>
      <td data-label="Ввод" class="tabular">${num(m.pt)}</td>
      <td data-label="Из кэша" class="tabular">${num(m.cat)}</td>
      <td data-label="Доля кэша" class="tabular">${pct}%</td>
      <td data-label="Вывод" class="tabular">${num(m.ct)}</td>
      <td data-label="Среднее время" class="tabular">${fmtMs(m.avg_ms)}</td>
    </tr>`;
  }).join('') || emptyRow(7, 'За сутки модели не вызывались.');
  byId('tracesBody').innerHTML = (STORE.traces?.traces || []).map(t => `<tr>
    <td data-label="Время" class="tabular">${fmtTime(t.ts)}</td>
    <td data-label="Чат">${esc(chatName(t.chat_id))}</td>
    <td data-label="Модель" class="mono">${esc(shortModelLabel(t.model))}</td>
    <td data-label="Инструменты"><div class="badge-wrap">${(t.steps || []).map(toolBadge).join('') || 'без инструментов'}</div>${t.error ? `<div class="err-line">${esc(t.error)}</div>` : ''}</td>
    <td data-label="Токены" class="tabular">${num(t.prompt_tokens)} (${num(t.cached_tokens)}) / ${num(t.completion_tokens)}</td>
    <td data-label="Всего" class="tabular">${fmtMs(t.total_ms)}</td>
  </tr>`).join('') || emptyRow(6, 'Ходы появятся после первых ответов Славика.');
  byId('auditBody').innerHTML = (STORE.audit?.items || []).map(a => `<tr>
    <td data-label="Время" class="tabular">${fmtTime(a.ts)}</td>
    <td data-label="Тип"><span class="ax-badge ${a.error ? 'red' : ''}">${esc(a.kind)}</span></td>
    <td data-label="Модель" class="mono">${esc(shortModelLabel(a.model))}</td>
    <td data-label="Токены" class="tabular">${num(a.prompt_tokens)} / ${num(a.cached_tokens)} / ${num(a.completion_tokens)}</td>
    <td data-label="Задержка" class="tabular">${fmtMs(a.latency_ms)}</td>
    <td data-label="Детали" class="wrap-any">${esc(a.error || a.summary)}</td>
  </tr>`).join('') || emptyRow(6, 'Журнал пуст.');
}

async function cancelAgenda(id) {
  return runAction(async () => {
    await api(`/api/agenda/${Number(id)}`, { method: 'DELETE' });
    toast('Напоминание отменено', 'success');
    await reload('status', 'attention');
  }, 'Не удалось отменить');
}

// ---- Арты и навыки ----
const JOB_STATES = { done: ['green', 'Готово'], failed: ['red', 'Ошибка'], running: ['blue', 'Рисует'], queued: ['', 'В очереди'], cancelled: ['', 'Отменён'] };
function renderJobs() {
  byId('jobsBody').innerHTML = (STORE.status.art_jobs || []).map(j => {
    const [tone, label] = JOB_STATES[j.status] || ['blue', j.status];
    return `<tr>
      <td data-label="Запрос" class="wrap-any">${esc(j.raw_request)}</td>
      <td data-label="Автор и чат">${esc(j.user_name)}<div class="list-sub">${esc(chatName(j.chat_id))}</div></td>
      <td data-label="Модель" class="mono">${esc(shortModelLabel(j.model))}</td>
      <td data-label="Рефов" class="tabular">${j.refs_count}</td>
      <td data-label="Проверка">${esc(j.qa_verdict || 'не было')}</td>
      <td data-label="Статус"><span class="ax-badge ${tone}">${esc(label)}</span>${j.error ? `<div class="err-line">${esc(j.error)}</div>` : ''}</td>
    </tr>`;
  }).join('') || emptyRow(6, 'После последнего запуска артов ещё не было.');
}

const DRAFT_STATES = { pending: 'Ждёт решения', approved: 'Одобрен', rejected: 'Отклонён' };
function renderSkills() {
  const { drafts = [], published = [] } = STORE.skills;
  byId('publishedSkillsBadge').textContent = String(published.length);
  byId('publishedSkillsList').innerHTML = published.map(s => `<div class="list-row"><div class="list-main"><strong>${esc(s.title || s.slug)}</strong><div class="list-sub mono">${esc(s.slug)}.md</div></div></div>`).join('') || '<p class="muted-line">Пока ни одного.</p>';
  byId('skillDraftsList').innerHTML = drafts.map(d => `
    <div class="list-row top">
      <div class="list-main">
        <strong>${esc(d.title)}</strong> <span class="ax-badge ${d.status === 'approved' ? 'green' : d.status === 'pending' ? 'blue' : ''}">${esc(DRAFT_STATES[d.status] || d.status)}</span>
        <div class="list-sub">${esc(d.description || '')}</div>
        <details><summary>Показать рецепт</summary><pre class="code-pre">${esc(d.markdown)}</pre></details>
      </div>
      ${d.status === 'pending' ? `<div class="ax-row"><button type="button" class="ax-btn primary sm" onclick="decideSkill(${Number(d.id)},'approve')">Одобрить</button><button type="button" class="ax-btn ghost sm" onclick="decideSkill(${Number(d.id)},'reject')">Отклонить</button></div>` : ''}
    </div>`).join('') || '<p class="muted-line">Черновиков нет.</p>';
}

async function decideSkill(id, action) {
  return runAction(async () => {
    await api(`/api/skills/drafts/${Number(id)}/${action}`, { method: 'POST', body: '{}' });
    toast(action === 'approve' ? 'Навык опубликован' : 'Черновик отклонён', 'success');
    await reload('skills', 'attention');
  }, 'Не получилось');
}

// ---- Чёрный список ----
function renderIgnored() {
  byId('ignoreList').innerHTML = (STORE.ignored.ignored || []).map(x => `
    <div class="list-row">
      <div class="list-main"><strong>${x.username ? '@' + esc(x.username) : 'Без имени'}</strong>
        ${x.user_id ? `<span class="mono list-sub">${Number(x.user_id)}</span>` : ''}
        ${x.reason ? `<div class="list-sub">${esc(x.reason)}</div>` : ''}</div>
      <button type="button" class="ax-btn ghost sm" onclick="delIgnore(${Number(x.id)})">Убрать</button>
    </div>`).join('') || '<p class="muted-line">Список пуст, Славик отвечает всем.</p>';
}

async function addIgnore() {
  return runAction(async () => {
    const raw = document.getElementById('ignTarget').value.trim();
    const reason = document.getElementById('ignReason').value.trim();
    if (!raw) return toast('Укажи @username или ID', 'warning');
    const body = /^\d+$/.test(raw) ? { user_id: Number(raw), username: '', reason } : { user_id: 0, username: raw.replace(/^@/, ''), reason };
    await api('/api/ignore', { method: 'POST', body: JSON.stringify(body) });
    document.getElementById('ignTarget').value = '';
    document.getElementById('ignReason').value = '';
    toast('Добавлено в чёрный список', 'success');
    await reload('ignored');
  }, 'Не получилось');
}

async function delIgnore(id) {
  return runAction(async () => {
    await api('/api/ignore/' + Number(id), { method: 'DELETE' });
    toast('Убрано из чёрного списка', 'success');
    await reload('ignored');
  }, 'Не получилось');
}

// ---- Лор ----
function setLoreFilter(mode, btn) {
  LORE_FILTER = mode;
  if (btn && btn.parentElement) {
    btn.parentElement.querySelectorAll('.ax-seg-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderLore();
}

function clearLoreForm() {
  document.getElementById('lSlug').value = '';
  document.getElementById('lTitle').value = '';
  document.getElementById('lAlias').value = '';
  document.getElementById('lImgUrl').value = '';
  document.getElementById('lContent').value = '';
  const sc = document.getElementById('lScope');
  if (sc) sc.value = 'global';
}

function editLore(slug) {
  const l = (STORE.lore.lore || []).find(x => String(x.slug) === String(slug));
  if (!l) return;
  document.getElementById('lSlug').value = l.slug || '';
  document.getElementById('lTitle').value = l.title || '';
  document.getElementById('lAlias').value = l.aliases || '';
  document.getElementById('lImgUrl').value = '';
  document.getElementById('lContent').value = l.content || '';
  const sc = document.getElementById('lScope');
  if (sc) {
    const val = l.scope || 'global';
    if (!Array.from(sc.options).some(o => o.value === val)) {
      sc.insertAdjacentHTML('beforeend', `<option value="${esc(val)}">${esc(val)}</option>`);
    }
    sc.value = val;
  }
  byId('loreFormBox').open = true;
  document.getElementById('lTitle').focus();
  byId('loreFormBox').scrollIntoView({ block: 'center' });
}

const scopeName = sc => !sc || sc === 'global' ? 'Все чаты' : /^chat_-?\d+$/.test(sc) ? chatName(sc.slice(5)) : sc;

function fillLoreScopes() {
  const sel = byId('lScope'), prev = sel.value;
  sel.innerHTML = '<option value="global">Во всех чатах</option>' + chatsByName().map(c => `<option value="chat_${Number(c.chat_id)}">${esc(c.title || 'Без названия')}</option>`).join('');
  sel.value = prev;
  if (!sel.value) sel.value = 'global';
}

function renderLore() {
  const q = byId('loreFilterInput').value.trim().toLowerCase();
  const list = (STORE.lore.lore || []).filter(l => {
    const self = String(l.slug || '').startsWith('self_'), local = String(l.scope || '').startsWith('chat_');
    if (LORE_FILTER === 'self' && !self) return false;
    if (LORE_FILTER === 'chat' && !local) return false;
    if (LORE_FILTER === 'global' && (self || local)) return false;
    return !q || `${l.title} ${l.slug} ${l.aliases} ${l.content}`.toLowerCase().includes(q);
  });
  byId('loreList').innerHTML = list.map(l => `
    <div class="list-row top">
      ${l.image_path ? `<img src="/api/lore/${encodeURIComponent(l.slug)}/image" alt="" class="thumb" loading="lazy">` : ''}
      <div class="list-main">
        <strong>${esc(l.title)}</strong> <span class="ax-badge">${String(l.slug || '').startsWith('self_') ? 'О себе' : esc(scopeName(l.scope))}</span>
        <p class="list-text">${esc(l.content)}</p>
        <div class="list-sub"><span class="mono">${esc(l.slug)}</span>${l.aliases ? ` · вспоминает по словам: ${esc(l.aliases)}` : ''}</div>
      </div>
      <div class="ax-row"><button type="button" class="ax-btn secondary sm" onclick="editLore(${jsArg(l.slug)})">Изменить</button><button type="button" class="ax-btn ghost sm danger-text" onclick="delLore(${jsArg(l.slug)})">Удалить</button></div>
    </div>`).join('') || '<p class="muted-line">Таких карточек нет.</p>';
}

async function saveLore() {
  return runAction(async () => {
    await api('/api/lore', {
      method: 'POST',
      body: JSON.stringify({
        slug: document.getElementById('lSlug').value.trim(),
        title: document.getElementById('lTitle').value.trim(),
        aliases: document.getElementById('lAlias').value.trim(),
        content: document.getElementById('lContent').value.trim(),
        image_url: document.getElementById('lImgUrl').value.trim(),
        scope: document.getElementById('lScope')?.value || 'global',
      }),
    });
    toast('Карточка сохранена', 'success');
    clearLoreForm();
    await reload('lore');
  }, 'Карточка не сохранилась');
}

async function delLore(slug) {
  const ok = await confirmAction('Удалить карточку?', 'Славик перестанет её вспоминать. Картинка тоже удалится.', 'Удалить');
  if (!ok) return;
  return runAction(async () => {
    await api('/api/lore/' + encodeURIComponent(slug), { method: 'DELETE' });
    toast('Карточка удалена', 'success');
    await reload('lore');
  }, 'Не удалилось');
}

// ---- Персоны ----
function renderPersonas() {
  byId('personasList').innerHTML = PERSONAS.map(p => `
    <div class="list-row">
      <div class="list-main"><strong>${esc(p.name)}</strong><div class="list-sub">${esc(p.description)}</div></div>
      <button type="button" class="ax-btn secondary sm" onclick="loadPersonaById(${jsArg(p.id)})">Изменить</button>
    </div>`).join('') || '<p class="muted-line">Характеров пока нет.</p>';
  refreshPersonaVoiceSelect();
}

function loadPersonaById(id) {
  const p = PERSONAS.find(x => x.id === id);
  if (p) loadPersonaForm(p);
}

function loadPersonaForm(p) {
  document.getElementById('pId').value = p.id;
  document.getElementById('pName').value = p.name;
  document.getElementById('pDesc').value = p.description;
  document.getElementById('pTemp').value = p.temperature;
  document.getElementById('pBurst').value = p.max_burst;
  document.getElementById('pTtsProv').value = p.tts_provider || '';
  refreshPersonaVoiceSelect(p.voice_id || '');
  document.getElementById('pPrompt').value = p.system_prompt;
  fitAllNums(document.getElementById('tab-personas'));
  document.getElementById('pPrompt').scrollIntoView({ block: 'center' });
}

async function savePersona() {
  return runAction(async () => {
    const pProv = document.getElementById('pTtsProv').value;
    const pSel = document.getElementById('pVoice');
    const pVoiceVal = (pSel && pSel.style.display === 'none')
      ? (document.getElementById('pVoiceFish')?.value || '').trim()
      : (pSel?.value || '');
    await api('/api/personas', {
      method: 'POST',
      body: JSON.stringify({
        id: document.getElementById('pId').value.trim(),
        name: document.getElementById('pName').value.trim(),
        description: document.getElementById('pDesc').value.trim(),
        temperature: +document.getElementById('pTemp').value,
        max_burst: +document.getElementById('pBurst').value,
        tts_provider: pProv,
        voice_id: pVoiceVal,
        system_prompt: document.getElementById('pPrompt').value,
      }),
    });
    toast('Характер сохранён', 'success');
    await reload('personas');
  }, 'Характер не сохранился');
}

// ---- Песочницы ----
function renderSandbox() {
  byId('sbPersona').innerHTML = PERSONAS.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
  byId('sbModel').innerHTML = modelOptionsHtml('', { kind: 'chat', emptyLabel: 'Как в общих настройках' });
  if (!SB_HIST.length) clearSandbox();
  byId('replBody').innerHTML = (STORE.status.sandbox_sessions || []).map(s => `<tr>
    <td data-label="Чат">${esc(chatName(s.chat_id))}</td>
    <td data-label="Состояние"><span class="ax-badge ${s.alive ? 'green' : ''}">${s.alive ? 'Работает' : 'Остановлена'}</span></td>
    <td data-label="Запусков" class="tabular">${s.exec_count}</td>
    <td data-label="Простаивает" class="tabular">${s.idle_sec >= 120 ? Math.round(s.idle_sec / 60) + ' мин' : s.idle_sec + ' с'}</td>
    <td data-label="Переменные" class="mono wrap-any">${(s.vars || []).slice(0, 6).map(esc).join(', ') || 'нет'}</td>
    <td data-label="Файлы" class="mono wrap-any">${(s.files || []).slice(0, 5).map(esc).join(', ') || 'нет'}</td>
    <td><div class="ax-row" style="flex-wrap:nowrap"><button type="button" class="ax-btn secondary sm" onclick="resetRepl(${Number(s.chat_id)},0)">Перезапустить</button><button type="button" class="ax-btn ghost sm danger-text" onclick="resetRepl(${Number(s.chat_id)},1)">Стереть</button></div></td>
  </tr>`).join('') || emptyRow(7, 'Сейчас ни одна песочница не запущена.');
}

async function resetRepl(chatId, wipe) {
  const ok = await confirmAction(
    wipe ? 'Стереть песочницу?' : 'Перезапустить песочницу?',
    wipe ? 'Контейнер и все файлы этого чата удалятся.' : 'Переменные сбросятся, файлы останутся.',
    wipe ? 'Стереть' : 'Перезапустить'
  );
  if (!ok) return;
  return runAction(async () => {
    await api(`/api/sandbox/reset/${Number(chatId)}?wipe=${Number(wipe)}`, { method: 'POST' });
    toast('Песочница перезапущена', 'success');
    await reload('status');
  }, 'Не получилось');
}

function clearSandbox() {
  SB_HIST = [];
  byId('sbBox').innerHTML = '<div class="ax-empty"><span>Напиши первое сообщение, и Славик ответит здесь.</span></div>';
}

async function sendSandbox() {
  const inp = document.getElementById('sbInput');
  const btn = document.getElementById('sbSendBtn');
  const msg = inp.value.trim();
  if (!msg) return;
  inp.value = '';
  btn.disabled = true;
  const box = document.getElementById('sbBox');
  if (box.querySelector('.ax-empty')) box.innerHTML = '';
  box.insertAdjacentHTML('beforeend', `<div class="ax-msg user">${esc(msg)}</div>`);
  box.scrollTop = box.scrollHeight;
  try {
    const r = await api('/api/sandbox', {
      method: 'POST',
      body: JSON.stringify({
        message: msg,
        as_owner: document.getElementById('sbRole').value === '1',
        persona_id: document.getElementById('sbPersona').value,
        model: document.getElementById('sbModel').value,
        history: SB_HIST,
      }),
    });
    SB_HIST.push({ role: 'user', content: msg }, { role: 'assistant', content: r.raw || '' });
    const chunks = (Array.isArray(r.chunks) && r.chunks.length) ? r.chunks : [r.raw || ''];
    chunks.forEach((ch, i) => {
      const meta = i === (chunks.length - 1)
        ? `<div class="ax-msg-meta">${esc(r.model)} · ${esc(r.latency_ms)} мс · ${esc(r.tokens)} токенов (из кэша ${esc(r.cached_tokens || 0)})</div>`
        : '';
      box.insertAdjacentHTML('beforeend', `<div class="ax-msg bot">${esc(ch)}${meta}</div>`);
    });
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    toast('Славик не ответил: ' + e.message, 'error');
  } finally {
    btn.disabled = false;
    inp.focus();
  }
}

// ---- Среда и вход ----
function renderRuntime() {
  const h = STORE.health || {}, sq = h.sqlite || {}, ta = h.toster_archive || {}, tts = h.tts_status || {}, br = h.browser || {};
  const tile = (k, v, s) => `<div class="ax-runtime-tile"><span class="ax-runtime-tile-k">${k}</span><span class="ax-runtime-tile-v">${esc(v)}</span><span class="ax-runtime-tile-s">${esc(s)}</span></div>`;
  byId('dashRuntimeStrip').innerHTML = [
    tile('База данных', `${num(sq.db_mb)} МБ`, `журнал записи ${num(sq.wal_mb)} МБ · ${sq.write_lock_locked ? 'идёт запись' : 'свободна'}`),
    tile('Браузер', br.available ? 'Подключён' : 'Отключён', `${shortModelLabel(br.agent_model)} · заданий: ${br.active_jobs || 0}`),
    tile('Озвучка', tts.fish_available ? 'Fish Audio' : 'Запасная', `ключей Gemini: ${tts.gemini_keys ?? 0}`),
    tile('Архив Тостера', !ta.configured ? 'Не настроен' : ta.available ? 'Подключён' : 'Файл не найден', ta.db_extra_chats || ta.allowed_chats ? 'доступ открыт выбранным чатам' : 'доступ никому не открыт'),
  ].join('');
}

function renderAuth() {
  const st = STORE.status;
  byId('authStatusBox').innerHTML = st.tg_authorized && st.me
    ? `<span class="ax-badge green">Подключён</span> <strong>${esc(st.me.first_name)}</strong> ${st.me.username ? `<span class="list-sub">@${esc(st.me.username)}</span>` : ''}`
    : '<span class="ax-badge red">Нет входа</span> <span class="list-sub">Введи телефон и запроси код</span>';
}

async function sendCode() {
  return runAction(async () => {
    const r = await api('/api/auth/send_code', { method: 'POST', body: JSON.stringify({ phone: byId('authPhone').value }) });
    toast('Код отправлен на ' + r.phone, 'success');
  }, 'Код не отправлен');
}

async function finishAuth(url, body) {
  return runAction(async () => {
    const r = await api(url, { method: 'POST', body: JSON.stringify(body) });
    toast(r.status === 'password_needed' ? 'Нужен облачный пароль' : 'Telegram подключён', r.status === 'password_needed' ? 'warning' : 'success');
    await reload('status', 'attention');
  }, 'Вход не удался');
}

const verifyCode = () => finishAuth('/api/auth/verify_code', { code: byId('authCode').value, password: byId('authPass').value });
const verifyPassword = () => byId('authPass').value ? finishAuth('/api/auth/verify_password', { password: byId('authPass').value }) : toast('Введи облачный пароль', 'warning');
