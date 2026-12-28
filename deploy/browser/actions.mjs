// This module runs in the dedicated Camofox container, behind its access middleware.
import { readFile } from 'node:fs/promises';

const LIMIT = 25_000_000;

export async function play(page, events) {
  if (!Array.isArray(events) || !events.length || events.length > 48) throw Error('invalid events array');
  const { width, height } = page.viewportSize() || await page.evaluate(() => ({ width: innerWidth, height: innerHeight }));
  const valid = (x, y) => Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0 && x < width && y < height;
  let points = 0, delay = 0;
  // Validate the whole batch before touching the page.
  for (const e of events) {
    if (['click', 'move', 'double', 'hover'].includes(e.kind)) {
      if (!valid(e.x, e.y)) throw Error(`coordinate out of viewport ${width}x${height}`);
    } else if (e.kind === 'draw') {
      if (!Array.isArray(e.points) || e.points.length < 2 ||
          !e.points.every(p => Array.isArray(p) && p.length === 2 && valid(...p))) throw Error('invalid draw stroke');
      points += e.points.length;
    } else if (e.kind === 'wheel') {
      if (!Number.isFinite(e.dx ?? 0) || !Number.isFinite(e.dy ?? 0)) throw Error('invalid wheel delta');
    } else if (e.kind === 'key') {
      if (typeof e.key !== 'string' || !/^(?:[a-zA-Z0-9]|Arrow(?:Left|Right|Up|Down)|Enter|Escape|Space|Tab|Backspace|Shift|Delete|PageUp|PageDown|Home|End)$/.test(e.key))
        throw Error(`unsupported key: ${String(e.key || '').slice(0, 24)}`);
    } else if (e.kind === 'text') {
      if (typeof e.text !== 'string' || e.text.length > 1000) throw Error('invalid text length');
    } else if (e.kind !== 'wait' && e.kind !== 'clear') {
      throw Error(`unsupported event kind: ${String(e.kind || '').slice(0, 24)}`);
    }
    if (e.ms !== undefined && (!Number.isInteger(e.ms) || e.ms < 0)) throw Error('invalid wait ms');
    delay += e.ms ?? 0;
  }
  if (points > 600 || delay > 8000) throw Error('batch too long (points>600 or delay>8000ms)');
  let done = 0;
  for (const e of events) {
    if (page.isClosed()) throw Error('page closed');
    switch (e.kind) {
      case 'move':
      case 'hover':
        await page.mouse.move(e.x, e.y); break;
      case 'click': await page.mouse.click(e.x, e.y); break;
      case 'double': await page.mouse.dblclick(e.x, e.y); break;
      case 'wheel': await page.mouse.wheel(e.dx ?? 0, e.dy ?? 400); break;
      case 'clear':
        await page.keyboard.press('Control+a');
        await page.keyboard.press('Backspace');
        break;
      case 'draw':
        await page.mouse.move(...e.points[0]);
        await page.mouse.down();
        try {
          for (const p of e.points.slice(1)) await page.mouse.move(...p);
        } finally { await page.mouse.up(); }
        break;
      case 'key': await page.keyboard.press(e.key, { delay: e.ms || 0 }); break;
      case 'text': await page.keyboard.insertText(e.text); break;
      case 'wait': await new Promise(resolve => setTimeout(resolve, e.ms)); break;
    }
    done++;
  }
  return done;
}

async function scene(page, offset, includeTiny = false, index = null) {
  return page.evaluate(({ start, tiny, target }) => {
    const rect = el => {
      const r = el.getBoundingClientRect();
      return [r.x, r.y, r.width, r.height].map(Math.round);
    };
    const all = Array.from(document.querySelectorAll('video,audio,img,canvas'));
    const mapped = all.map((el, domIdx) => {
      const r = rect(el);
      const url = el.currentSrc || el.src || '';
      const nw = Number(el.naturalWidth || el.videoWidth || el.width || 0);
      const nh = Number(el.naturalHeight || el.videoHeight || el.height || 0);
      const area = Math.max(r[2] * r[3], nw * nh);
      return {
        index: domIdx,
        kind: el.localName,
        rect: r,
        natural: [nw, nh],
        area,
        alt: (el.alt || el.getAttribute('aria-label') || '').trim().slice(0, 100) || undefined,
        url: /^https?:/.test(url) && url.length < 2048 ? url : undefined,
      };
    });
    const filtered = tiny ? mapped : mapped.filter(m => {
      if (m.kind !== 'img') return true;
      if (m.url && /(?:fonts\.gstatic\.com|\/favicon\.|1x1|pixel\.gif|spacer\.gif)/i.test(m.url)) return false;
      const maxDim = Math.max(m.rect[2], m.rect[3], m.natural[0], m.natural[1]);
      return maxDim >= 48;
    });
    // Sort every page identically. The public index remains the original DOM index.
    const ordered = Number.isInteger(target)
      ? (target >= 0 && target < mapped.length ? [mapped[target]] : [])
      : filtered.sort((a, b) => (b.area - a.area) || (a.index - b.index));
    const from = Number.isInteger(target) ? 0 : Math.max(0, start);
    const slice = ordered.slice(from, from + 24).map(({ area, ...rest }) => rest);
    return {
      screen: [innerWidth, innerHeight],
      canvases: Array.from(document.querySelectorAll('canvas')).slice(0, 12).map(rect),
      media: slice,
      total: ordered.length,
      totalRaw: all.length,
    };
  }, { start: offset, tiny: !!includeTiny, target: index });
}

async function readPage(page, offset = 0, limit = 7500) {
  const safeOff = Math.max(0, Number.isInteger(offset) ? offset : 0);
  const safeLim = Math.max(500, Math.min(12000, Number.isInteger(limit) ? limit : 7500));
  return page.evaluate(({ off, lim }) => {
    const raw = String(document.body?.innerText || '').replace(/\n{3,}/g, '\n\n').trim();
    const chunk = raw.slice(off, off + lim);
    const hasMore = off + lim < raw.length;
    return {
      url: location.href,
      title: String(document.title || '').slice(0, 200),
      text: chunk,
      totalChars: raw.length,
      hasMore,
      nextOffset: hasMore ? off + lim : null,
      scrollY: Math.round(scrollY),
      scrollHeight: Math.round(document.documentElement?.scrollHeight || 0),
      innerHeight: Math.round(innerHeight),
      linksCount: document.querySelectorAll('a[href]').length,
      imagesCount: document.querySelectorAll('img').length,
    };
  }, { off: safeOff, lim: safeLim });
}

async function findElements(page, query = '', limit = 20) {
  const q = String(query || '').trim().toLowerCase().slice(0, 200);
  const lim = Math.max(1, Math.min(40, Number.isInteger(limit) ? limit : 20));
  return page.evaluate(({ q, lim }) => {
    const sel = 'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],h1,h2,h3,label';
    const els = Array.from(document.querySelectorAll(sel));
    const out = [];
    for (const el of els) {
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      const st = getComputedStyle(el);
      if (st.visibility === 'hidden' || st.display === 'none' || Number(st.opacity) === 0) continue;
      const txt = String(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.placeholder || el.value || '').replace(/\s+/g, ' ').trim();
      const href = el.tagName === 'A' ? String(el.href || '') : '';
      const hay = `${txt} ${el.placeholder || ''} ${href}`.toLowerCase();
      if (q && !hay.includes(q)) continue;
      if (!q && !txt && !el.placeholder && el.tagName !== 'INPUT' && el.tagName !== 'SELECT') continue;
      const rect = [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
      const inView = r.bottom >= 0 && r.top <= innerHeight && r.right >= 0 && r.left <= innerWidth;
      out.push({
        tag: el.localName,
        role: el.getAttribute('role') || undefined,
        text: txt.slice(0, 120),
        href: /^https?:/.test(href) ? href.slice(0, 300) : undefined,
        placeholder: el.placeholder ? String(el.placeholder).slice(0, 80) : undefined,
        type: el.type && el.localName === 'input' ? String(el.type) : undefined,
        rect,
        center: [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)],
        inView,
      });
      if (out.length >= lim) break;
    }
    return {
      url: location.href,
      title: String(document.title || '').slice(0, 200),
      screen: [innerWidth, innerHeight],
      matches: out,
    };
  }, { q, lim });
}

async function extractLinks(page, { query = '', offset = 0, limit = 25 } = {}) {
  const q = String(query || '').trim().toLowerCase().slice(0, 200);
  const off = Math.max(0, Number.isInteger(offset) ? offset : 0);
  const lim = Math.max(1, Math.min(40, Number.isInteger(limit) ? limit : 25));
  return page.evaluate(({ q, off, lim }) => {
    const unwrapUrl = raw => {
      try {
        const u = new URL(raw, location.href);
        if (!/^https?:$/.test(u.protocol)) return '';
        const host = u.hostname.toLowerCase();
        // Unwrap Google /url?q=... or /url?url=... redirects into real target URLs
        if ((host === 'www.google.com' || host === 'google.com') && u.pathname === '/url') {
          const target = u.searchParams.get('q') || u.searchParams.get('url') || '';
          if (/^https?:\/\//.test(target)) return target;
        }
        // Filter search-engine chrome, opaque /goto redirects, account/support links
        if (/(?:^|\.)(?:support|accounts|policies|maps|translate)\.google\.com$/i.test(host)) return '';
        if ((host === 'www.google.com' || host === 'google.com') &&
            /^\/(?:webhp|preferences|advanced_search|history|intl|goto|setprefs|services|about)/i.test(u.pathname)) return '';
        if ((host === 'www.google.com' || host === 'google.com') && u.pathname === '/search' &&
            (u.searchParams.has('udm') || u.searchParams.has('sca_esv') || u.searchParams.has('tbm'))) return '';
        return u.href;
      } catch {
        return '';
      }
    };
    const seen = new Set();
    const cleaned = [];
    for (const a of Array.from(document.querySelectorAll('a[href]'))) {
      const url = unwrapUrl(a.getAttribute('href') || a.href || '');
      if (!url || seen.has(url)) continue;
      const r = a.getBoundingClientRect();
      if (r.width < 1 && r.height < 1) continue;
      const rawTxt = String(a.innerText || a.getAttribute('aria-label') || a.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
      const card = a.closest('article,li,[data-hveid],div');
      const heading = card ? String(card.querySelector('h1,h2,h3')?.innerText || '').replace(/\s+/g, ' ').trim() : '';
      const txt = rawTxt || heading;
      if (q) {
        const hay = `${txt} ${heading} ${url}`.toLowerCase();
        if (!hay.includes(q)) continue;
      }
      seen.add(url);
      cleaned.push({ url: url.slice(0, 1200), text: txt.slice(0, 160) });
    }
    const slice = cleaned.slice(off, off + lim);
    return {
      url: location.href,
      links: slice,
      total: cleaned.length,
      hasMore: off + lim < cleaned.length,
      nextOffset: off + lim < cleaned.length ? off + lim : null,
    };
  }, { q, off, lim });
}

async function clickMatch(page, { query = '', x, y } = {}) {
  if (Number.isFinite(x) && Number.isFinite(y)) {
    await page.mouse.click(x, y);
    return { ok: true, method: 'xy', x: Math.round(x), y: Math.round(y) };
  }
  const q = String(query || '').trim().toLowerCase().slice(0, 200);
  if (!q) throw Error('click_match requires query or x,y');
  const hit = await page.evaluate(needle => {
    const sel = 'a[href],button,[role="button"],[role="link"],h3,input[type="submit"]';
    const els = Array.from(document.querySelectorAll(sel));
    let best = null;
    for (const el of els) {
      const txt = String(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.value || '').replace(/\s+/g, ' ').trim();
      if (!txt.toLowerCase().includes(needle)) continue;
      const st = getComputedStyle(el);
      if (st.visibility === 'hidden' || st.display === 'none') continue;
      best = el;
      break;
    }
    if (!best) return null;
    const anchor = best.closest('a[href]');
    const targetEl = anchor || best;
    targetEl.scrollIntoView({ block: 'center', inline: 'center' });
    const r = targetEl.getBoundingClientRect();
    let href = anchor ? String(anchor.href || '') : '';
    try {
      if (href) {
        const u = new URL(href);
        if ((u.hostname === 'www.google.com' || u.hostname === 'google.com') && u.pathname === '/url') {
          href = u.searchParams.get('q') || u.searchParams.get('url') || href;
        }
      }
    } catch {}
    return {
      cx: Math.round(r.x + Math.max(2, r.width) / 2),
      cy: Math.round(r.y + Math.max(2, r.height) / 2),
      w: Math.round(r.width),
      h: Math.round(r.height),
      href: /^https?:\/\//.test(href) ? href : '',
      text: String(targetEl.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120),
    };
  }, q);
  if (!hit) throw Error(`no visible clickable match for "${q.slice(0, 48)}"`);
  if (hit.w > 0 && hit.h > 0 && hit.cx >= 0 && hit.cy >= 0) {
    await page.mouse.click(hit.cx, hit.cy);
    await new Promise(r => setTimeout(r, 350));
    return { ok: true, method: 'scroll_click', x: hit.cx, y: hit.cy, text: hit.text, href: hit.href || undefined };
  }
  if (hit.href) {
    return { ok: true, method: 'href_only', href: hit.href, text: hit.text };
  }
  throw Error('matched element has zero size');
}

async function scrollToPos(page, { y, position }) {
  return page.evaluate(({ yVal, pos }) => {
    const maxY = Math.max(0, (document.documentElement?.scrollHeight || 0) - innerHeight);
    let target = scrollY;
    if (pos === 'top') target = 0;
    else if (pos === 'bottom') target = maxY;
    else if (pos === 'middle') target = Math.round(maxY / 2);
    else if (Number.isFinite(yVal)) target = Math.max(0, Math.min(maxY, Math.round(yVal)));
    window.scrollTo(0, target);
    return {
      scrollY: Math.round(scrollY),
      scrollHeight: Math.round(document.documentElement?.scrollHeight || 0),
      innerHeight: Math.round(innerHeight),
    };
  }, { yVal: typeof y === 'number' ? y : NaN, pos: String(position || '') });
}

async function selectOption(page, { x, y, value, label }) {
  const valStr = typeof value === 'string' ? value : undefined;
  const lblStr = typeof label === 'string' ? label : undefined;
  if (!valStr && !lblStr) throw Error('value or label required');
  return page.evaluate(({ xPos, yPos, val, lbl }) => {
    let sel = (Number.isFinite(xPos) && Number.isFinite(yPos))
      ? document.elementFromPoint(xPos, yPos)?.closest('select')
      : document.activeElement?.closest?.('select');
    if (!sel) sel = document.querySelector('select');
    if (!sel) throw Error('no select element found');
    const opts = Array.from(sel.options || []);
    const chosen = opts.find(o =>
      (val !== undefined && o.value === val) ||
      (lbl !== undefined && o.text.trim().toLowerCase().includes(lbl.trim().toLowerCase()))
    );
    if (!chosen) throw Error(`option not found among ${opts.slice(0, 8).map(o => o.text.trim()).join(', ')}`);
    sel.value = chosen.value;
    sel.dispatchEvent(new Event('input', { bubbles: true }));
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return { selectedValue: chosen.value, selectedLabel: chosen.text.trim().slice(0, 120) };
  }, { xPos: typeof x === 'number' ? x : NaN, yPos: typeof y === 'number' ? y : NaN, val: valStr, lbl: lblStr });
}

async function waitForText(page, text, timeoutMs = 6000) {
  const needle = String(text || '').trim().toLowerCase();
  if (!needle) throw Error('text required');
  const limitMs = Math.max(500, Math.min(8000, Number(timeoutMs) || 6000));
  const deadline = Date.now() + limitMs;
  while (Date.now() < deadline) {
    if (page.isClosed()) throw Error('page closed');
    const hit = await page.evaluate(n => {
      const body = String(document.body?.innerText || '');
      const idx = body.toLowerCase().indexOf(n);
      if (idx < 0) return null;
      return body.slice(Math.max(0, idx - 80), Math.min(body.length, idx + n.length + 180)).replace(/\s+/g, ' ').trim();
    }, needle);
    if (hit !== null) {
      return { found: true, url: page.url(), title: (await page.title()).slice(0, 200), snippet: hit };
    }
    await new Promise(r => setTimeout(r, 200));
  }
  return { found: false, url: page.url(), title: (await page.title()).slice(0, 200), snippet: '' };
}

// Work on rendered elements only. No caller-provided script, file path or headers.
async function elementBytes(page, index) {
  const item = await page.evaluate(async ({ index, limit }) => {
    const el = document.querySelectorAll('video,audio,img,canvas')[index];
    if (!el) return null;
    let blob;
    if (el.localName === 'canvas') {
      blob = await new Promise(resolve => el.toBlob(resolve, 'image/png'));
    } else {
      const url = el.currentSrc || el.src;
      if (!url || !/^(https?:|blob:|data:)/.test(url)) return null;
      const res = await fetch(url, { signal: AbortSignal.timeout(18000) });
      if (!res.ok || !res.body || Number(res.headers.get('content-length')) > limit) return null;
      const reader = res.body.getReader();
      let size = 0;
      const chunks = [];
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if ((size += value.length) > limit) { await reader.cancel(); return null; }
        chunks.push(value);
      }
      blob = new Blob(chunks, { type: res.headers.get('content-type') || '' });
    }
    if (!blob || !blob.size || blob.size > limit) return null;
    return new Promise((resolve, reject) => {
      const f = new FileReader();
      f.onload = () => resolve(f.result.split(',')[1]);
      f.onerror = reject;
      f.readAsDataURL(blob);
    });
  }, { index, limit: LIMIT });
  if (typeof item !== 'string' || item.length > LIMIT * 1.35) throw Error('media unavailable');
  return Buffer.from(item, 'base64');
}

async function readRawBody(req, limitBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let done = false;
    req.on('data', chunk => {
      if (done) return;
      total += chunk.length;
      if (total > limitBytes) {
        done = true;
        reject(Object.assign(Error('upload exceeds size limit'), { statusCode: 413 }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (!done) {
        done = true;
        resolve(Buffer.concat(chunks, total));
      }
    });
    req.on('error', err => {
      if (!done) {
        done = true;
        reject(err);
      }
    });
  });
}

async function safePageTitle(page) {
  try {
    return String((await page.title()) || '').slice(0, 200);
  } catch {
    return '';
  }
}

function urlOriginPath(rawUrl) {
  try {
    const u = new URL(String(rawUrl || ''));
    return `${u.origin}${u.pathname}`;
  } catch {
    return String(rawUrl || '');
  }
}

async function uploadBufferToPage(page, buffer, { fileName = 'upload.png', mimeType = 'image/png', selector = '', query = '', x, y } = {}) {
  const safeName = String(fileName || 'upload.png').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 120) || 'upload.png';
  const safeMime = String(mimeType || 'application/octet-stream').slice(0, 80);
  const payload = { name: safeName, mimeType: safeMime, buffer };

  // 1. If explicit selector was passed, set files directly on that input
  if (selector && typeof selector === 'string' && selector.length <= 200) {
    const loc = page.locator(selector).first();
    await loc.setInputFiles(payload, { timeout: 6000 });
    await new Promise(r => setTimeout(r, 450));
    return { ok: true, method: 'selector', fileName: safeName, bytes: buffer.length, url: page.url(), title: await safePageTitle(page) };
  }

  // 2. If query or x,y was given, try clicking to trigger a native filechooser (or reveal a hidden input)
  const beforeUrl = page.url();
  let clicked = false;
  if ((query && String(query).trim()) || (Number.isFinite(x) && Number.isFinite(y))) {
    clicked = true;
    let attached = false;
    try {
      const [chooser] = await Promise.all([
        page.waitForEvent('filechooser', { timeout: 4500 }),
        clickMatch(page, { query, x, y }),
      ]);
      await chooser.setFiles(payload);
      attached = true;
    } catch {
      if (attached) {
        await new Promise(r => setTimeout(r, 500));
        return { ok: true, method: 'filechooser', fileName: safeName, bytes: buffer.length, url: page.url(), title: await safePageTitle(page) };
      }
      // Fall through ONLY if chooser was not attached: click may have mounted <input type="file"> on same page
    }
    if (attached) {
      await new Promise(r => setTimeout(r, 500));
      return { ok: true, method: 'filechooser', fileName: safeName, bytes: buffer.length, url: page.url(), title: await safePageTitle(page) };
    }
    // Never attach a file to an unrelated <input type="file"> if the click navigated to a different page!
    if (urlOriginPath(page.url()) !== urlOriginPath(beforeUrl)) {
      throw Error(`click navigated to ${page.url()} without opening filechooser`);
    }
  }

  // 3. Direct <input type="file"> attachment (works on hidden file inputs too)
  const inputLoc = page.locator('input[type="file"]').first();
  const cnt = await inputLoc.count();
  if (!cnt) throw Error(clicked ? 'no file input found after click' : 'no file input found on page');
  await inputLoc.setInputFiles(payload, { timeout: 6000 });
  await new Promise(r => setTimeout(r, 500));
  return { ok: true, method: 'input_file', fileName: safeName, bytes: buffer.length, url: page.url(), title: await safePageTitle(page) };
}

export function install(app, { sessions, normalizeUserId, findTab, withTabLock, withUserLimit }) {
  app.post('/tabs/:tabId/slavik-upload', async (req, res) => {
    const userId = String(req.query.userId || '').trim();
    const { tabId } = req.params;
    if (!userId) return res.sendStatus(400);
    const session = sessions.get(normalizeUserId(userId));
    const found = session && findTab(session, tabId);
    if (!found) return res.sendStatus(404);
    session.lastAccess = Date.now();
    const { page } = found.tabState;
    try {
      const buf = await readRawBody(req, 15_000_000);
      if (!buf.length) return res.status(400).json({ error: 'empty upload body' });
      const fileName = String(req.query.fileName || 'upload.png');
      const mimeType = String(req.query.mimeType || 'image/png');
      const selector = String(req.query.selector || '');
      const query = String(req.query.query || '');
      const xRaw = req.query.x !== undefined ? Number(req.query.x) : NaN;
      const yRaw = req.query.y !== undefined ? Number(req.query.y) : NaN;
      const data = await withUserLimit(userId, () => withTabLock(tabId, () =>
        uploadBufferToPage(page, buf, { fileName, mimeType, selector, query, x: xRaw, y: yRaw })
      ));
      return res.json(data);
    } catch (err) {
      if (err?.statusCode === 413) return res.sendStatus(413);
      const reason = String(err?.message || 'upload failed').replace(/[\r\n]+/g, ' ').slice(0, 180);
      return res.status(422).json({ error: reason || 'upload failed' });
    }
  });

  app.post('/tabs/:tabId/slavik', async (req, res) => {
    const {
      userId, op, events, index, offset, limit, downloadId, fullPage,
      query, text, timeout, x, y, position, value, label, clip, includeTiny,
    } = req.body;
    const { tabId } = req.params;
    if (!userId) return res.sendStatus(400);
    const session = sessions.get(normalizeUserId(userId));
    const found = session && findTab(session, tabId);
    if (!found) return res.sendStatus(404);
    session.lastAccess = Date.now();
    const { tabState } = found;
    const { page } = tabState;
    try {
      const data = await withUserLimit(userId, () => withTabLock(tabId, async () => {
        if (op === 'play') return { performed: await play(page, events), ...await scene(page, 0) };
        if (op === 'media') return scene(page, Number.isInteger(offset) ? offset : 0, !!includeTiny, index);
        if (op === 'read') return readPage(page, offset, limit);
        if (op === 'find') return findElements(page, query, limit);
        if (op === 'links') return extractLinks(page, { query, offset, limit });
        if (op === 'click_match') return clickMatch(page, { query, x, y });
        if (op === 'hover') {
          if (!Number.isFinite(x) || !Number.isFinite(y)) throw Error('hover requires x,y');
          await page.mouse.move(x, y);
          return { ok: true, x: Math.round(x), y: Math.round(y) };
        }
        if (op === 'scroll_to') return scrollToPos(page, { y, position });
        if (op === 'select') return selectOption(page, { x, y, value, label });
        if (op === 'wait_text') return waitForText(page, text, timeout);
        if (op === 'element' && Number.isInteger(index)) return elementBytes(page, index);
        if (op === 'file') {
          const entry = tabState.downloads.find(d => d.id === downloadId);
          if (!entry?.filePath || entry.failure || !(entry.bytes > 0 && entry.bytes <= LIMIT)) throw Error('download unavailable');
          return readFile(entry.filePath);
        }
        if (op === 'screen') {
          if (Array.isArray(clip) && clip.length === 4 && clip.every(Number.isFinite)) {
            const [cx, cy, cw, ch] = clip.map(Math.round);
            if (cx < 0 || cy < 0 || cw < 32 || ch < 32 || cw > 4000 || ch > 4000) throw Error('invalid clip rect');
            return page.screenshot({ type: 'png', scale: 'css', clip: { x: cx, y: cy, width: cw, height: ch }, timeout: 15000 });
          }
          if (fullPage && await page.evaluate(() =>
            document.documentElement.scrollWidth * document.documentElement.scrollHeight > 16_000_000))
            throw Error('full_page exceeds 16MP limit');
          return page.screenshot({ type: 'png', scale: 'css', fullPage: !!fullPage, timeout: 15000 });
        }
        throw Error(`unknown op: ${String(op || '').slice(0, 24)}`);
      }));
      if (!Buffer.isBuffer(data)) return res.json(data);
      if (!data.length || data.length > LIMIT) return res.sendStatus(413);
      return res.type('application/octet-stream').send(data);
    } catch (err) {
      const reason = String(err?.message || 'browser action not confirmed').replace(/[\r\n]+/g, ' ').slice(0, 180);
      return res.status(422).json({ error: reason || 'browser action not confirmed' });
    }
  });
}
