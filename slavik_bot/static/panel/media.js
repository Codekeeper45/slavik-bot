/** Стикеры, GIF и галерея (раздел «Студия»). Обычный скрипт: делит с web_ui.html esc, api, STORE, reload, chatName. */

const approvedSwitch = (label, on, handler) =>
  `<input type="checkbox" role="switch" class="ax-switch" aria-label="${label}" ${on ? 'checked' : ''} onchange="${handler}">`;

function renderStickers() {
  const all = STORE.stickers.stickers || [];
  const q = byId('stickerFilterInput').value.trim().toLowerCase();
  const blind = byId('stickerOnlyBlind').checked;
  const packs = new Set(all.filter(s => !s.chat_scope).map(s => s.pack_short || 'default')).size;
  const seen = all.filter(s => Number(s.vision_done || 0) === 1).length;
  byId('stickersStatsLine').textContent = `${num(all.length)} ${plural(all.length, 'стикер', 'стикера', 'стикеров')} из ${packs} ${plural(packs, 'пака', 'паков', 'паков')}, с описанием ${num(seen)}`;
  const list = all.filter(s => (!blind || !Number(s.vision_done || 0)) && (!q || `${s.pack_short} ${s.pack_title} ${s.description} ${s.mood_tags} ${s.ocr_text || ''}`.toLowerCase().includes(q)));
  const shown = list.slice(0, 150);
  byId('stickersBody').innerHTML = shown.map(s => `<tr>
    <td data-label="Эмодзи" style="font-size:20px">${esc(s.alt_emoji || '·')}</td>
    <td data-label="Пак">${esc(s.pack_title || s.pack_short)}${s.ocr_text ? `<div class="list-sub">Текст: «${esc(s.ocr_text)}»</div>` : ''}</td>
    <td data-label="Описание"><div class="two-inputs">
      <input id="sd_${esc(s.doc_id)}" class="ax-input sm" value="${esc(s.description)}" aria-label="Описание стикера" placeholder="Что на стикере">
      <input id="sm_${esc(s.doc_id)}" class="ax-input sm" value="${esc(s.mood_tags)}" aria-label="Настроение стикера" placeholder="Настроение">
    </div></td>
    <td data-label="Отправлен" class="tabular">${s.use_count}</td>
    <td data-label="Использовать">${approvedSwitch('Славик может отправлять этот стикер', s.approved, `saveSticker(${jsArg(s.doc_id)},this.checked?1:0)`)}</td>
    <td><button type="button" class="ax-btn secondary sm" onclick="saveSticker(${jsArg(s.doc_id)},${s.approved ? 1 : 0})">Сохранить</button></td>
  </tr>`).join('') + (list.length > shown.length ? emptyRow(6, `Показаны первые ${shown.length} из ${num(list.length)}. Уточни поиск, чтобы увидеть остальные.`) : '')
    || emptyRow(6, all.length ? 'По этому запросу стикеров нет.' : 'Стикеров ещё нет. Загрузи паки Славика кнопкой выше.');
}

function renderGifs() {
  const all = STORE.gifs?.gifs || [];
  const q = byId('gifFilterInput').value.trim().toLowerCase();
  const list = all.filter(g => !q || `${g.source} ${g.query_hint || ''} ${g.description} ${g.mood_tags}`.toLowerCase().includes(q));
  const shown = list.slice(0, 150);
  const from = { account: 'Аккаунт', chat: 'Чат', search: 'Поиск', inline: 'Поиск' };
  byId('gifsBody').innerHTML = shown.map(g => `<tr>
    <td data-label="Откуда">${esc(from[g.source] || g.source || 'Аккаунт')}${g.query_hint ? `<div class="list-sub">${esc(g.query_hint)}</div>` : ''}</td>
    <td data-label="Описание"><div class="two-inputs">
      <input id="gd_${esc(g.doc_id)}" class="ax-input sm" value="${esc(g.description || '')}" aria-label="Описание GIF" placeholder="Что происходит">
      <input id="gm_${esc(g.doc_id)}" class="ax-input sm" value="${esc(g.mood_tags || '')}" aria-label="Настроение GIF" placeholder="Настроение">
    </div></td>
    <td data-label="Отправлена" class="tabular">${g.use_count || 0}</td>
    <td data-label="Использовать">${approvedSwitch('Славик может отправлять эту GIF', g.approved, `saveGif(${jsArg(g.doc_id)},this.checked?1:0)`)}</td>
    <td><button type="button" class="ax-btn secondary sm" onclick="saveGif(${jsArg(g.doc_id)},${g.approved ? 1 : 0})">Сохранить</button></td>
  </tr>`).join('') + (list.length > shown.length ? emptyRow(5, `Показаны первые ${shown.length} из ${num(list.length)}.`) : '')
    || emptyRow(5, all.length ? 'По этому запросу GIF нет.' : 'GIF ещё нет. Они появятся после «Описать новые».');
}

/** Правка строки не перерисовывает таблицу: соседние несохранённые поля и прокрутка остаются на месте. */
async function saveMedia(kind, id, approved) {
  const [url, d, m] = kind === 'sticker' ? ['/api/stickers/', 'sd_', 'sm_'] : ['/api/gifs/', 'gd_', 'gm_'];
  return runAction(async () => {
    const patch = { description: byId(d + id).value, mood_tags: byId(m + id).value, approved };
    await api(url + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(patch) });
    const row = (kind === 'sticker' ? STORE.stickers.stickers : STORE.gifs.gifs).find(x => String(x.doc_id) === String(id));
    if (row) Object.assign(row, patch);
    byId(d + id).closest('tr').querySelector('button').setAttribute('onclick', `save${kind === 'sticker' ? 'Sticker' : 'Gif'}(${JSON.stringify(String(id))},${approved})`);
    toast('Сохранено', 'success');
  }, 'Не сохранилось');
}
const saveSticker = (id, approved) => saveMedia('sticker', id, approved);
const saveGif = (id, approved) => saveMedia('gif', id, approved);

async function syncStickersVision() {
  return runAction(async () => {
    const r = await api('/api/stickers/sync-vision', { method: 'POST' });
    toast(r.started ? 'Описываю в фоне. Загляни через пару минут и нажми «Обновить»' : `Готово: описано стикеров ${r.described_stickers || 0}`, 'success');
    if (!r.started) await reload('stickers', 'gifs', 'attention');
  }, 'Не запустилось');
}

async function seedStickers() {
  return runAction(async () => {
    const r = await api('/api/stickers/seed', { method: 'POST' });
    toast(`Загружено стикеров: ${r.added}`, 'success');
    await reload('stickers', 'attention');
  }, 'Паки не загрузились');
}

const MEDIA_KINDS = { photo: 'Фото', image: 'Картинка', art: 'Арт', sticker: 'Стикер', gif: 'GIF', video: 'Видео', voice: 'Голосовое', audio: 'Аудио', document: 'Файл', reference: 'Образец', ref: 'Образец' };
function renderVault() {
  const all = STORE.vault.items || [];
  const sel = byId('vaultChatFilter'), prev = sel.value || 'all';
  const nameOf = cid => String(cid) === '0' ? 'Общие' : chatName(cid);
  const counts = new Map();
  all.forEach(v => counts.set(String(v.chat_id || 0), (counts.get(String(v.chat_id || 0)) || 0) + 1));
  sel.innerHTML = `<option value="all">Все чаты (${all.length})</option>` + [...counts].map(([cid, n]) => `<option value="${esc(cid)}">${esc(nameOf(cid))} (${n})</option>`).join('');
  sel.value = counts.has(prev) ? prev : 'all';
  const q = byId('vaultFilterInput').value.trim().toLowerCase();
  const list = all.filter(v => (sel.value === 'all' || String(v.chat_id || 0) === sel.value)
    && (!q || `${v.title} ${v.tags} ${v.note} ${v.vision_desc} ${v.media_kind} ${v.sender_name || ''}`.toLowerCase().includes(q)));
  byId('vaultBody').innerHTML = list.map(v => `<tr>
    <td data-label="Превью">${(v.mime_type || '').startsWith('image/') ? `<img src="/api/media_vault/${v.id}/file" alt="" class="thumb" loading="lazy">` : esc(MEDIA_KINDS[v.media_kind] || v.media_kind)}</td>
    <td data-label="Название"><div class="two-inputs">
      <input id="vt_${v.id}" class="ax-input sm" value="${esc(v.title)}" aria-label="Название" placeholder="Название">
      <input id="vg_${v.id}" class="ax-input sm" value="${esc(v.tags)}" aria-label="Метки" placeholder="Метки">
      <div class="list-sub">${esc(nameOf(v.chat_id || 0))}${v.sender_name ? `, от ${esc(v.sender_name)}` : ''}${v.vision_desc || v.note ? `. ${esc(v.vision_desc || v.note)}` : ''}</div>
    </div></td>
    <td data-label="Тип">${esc(MEDIA_KINDS[v.media_kind] || v.media_kind)}</td>
    <td data-label="Использован" class="tabular">${v.use_count}</td>
    <td><div class="ax-row" style="flex-wrap:nowrap"><button type="button" class="ax-btn secondary sm" onclick="saveVault(${Number(v.id)})">Сохранить</button><button type="button" class="ax-btn ghost sm danger-text" onclick="delVault(${Number(v.id)})">Удалить</button></div></td>
  </tr>`).join('') || emptyRow(5, 'Здесь пока пусто.');
}

async function saveVault(id) {
  return runAction(async () => {
    const row = STORE.vault.items.find(x => Number(x.id) === Number(id)) || {};
    const patch = { title: byId('vt_' + id).value, tags: byId('vg_' + id).value, note: row.note || '' };
    await api('/api/media_vault/' + Number(id), { method: 'PATCH', body: JSON.stringify(patch) });
    Object.assign(row, patch);
    toast('Сохранено', 'success');
  }, 'Не сохранилось');
}

async function delVault(id) {
  if (!await confirmAction('Удалить из галереи?', 'Файл удалится с диска, вернуть его не получится.', 'Удалить')) return;
  return runAction(async () => {
    await api('/api/media_vault/' + Number(id), { method: 'DELETE' });
    toast('Удалено', 'success');
    await reload('vault');
  }, 'Не удалилось');
}
