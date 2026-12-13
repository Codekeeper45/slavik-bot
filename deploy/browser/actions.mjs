// This module runs in the dedicated Camofox container, behind its access middleware.
import { readFile } from 'node:fs/promises';

const LIMIT = 25_000_000;

export async function play(page, events) {
  if (!Array.isArray(events) || !events.length || events.length > 48) throw Error('events');
  const { width, height } = page.viewportSize() || await page.evaluate(() => ({ width: innerWidth, height: innerHeight }));
  const valid = (x, y) => Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0 && x < width && y < height;
  let points = 0, delay = 0;
  // Validate the whole batch before touching the page.
  for (const e of events) {
    if (['click', 'move', 'double'].includes(e.kind)) {
      if (!valid(e.x, e.y)) throw Error('coordinate');
    } else if (e.kind === 'draw') {
      if (!Array.isArray(e.points) || e.points.length < 2 ||
          !e.points.every(p => Array.isArray(p) && p.length === 2 && valid(...p))) throw Error('stroke');
      points += e.points.length;
    } else if (e.kind === 'key') {
      if (typeof e.key !== 'string' || !/^(?:[a-zA-Z0-9]|Arrow(?:Left|Right|Up|Down)|Enter|Escape|Space|Tab|Backspace|Shift|Delete)$/.test(e.key))
        throw Error('key');
    } else if (e.kind === 'text') {
      if (typeof e.text !== 'string' || e.text.length > 1000) throw Error('text');
    } else if (e.kind !== 'wait') throw Error('kind');
    if (e.ms !== undefined && (!Number.isInteger(e.ms) || e.ms < 0)) throw Error('ms');
    delay += e.ms ?? 0;
  }
  if (points > 600 || delay > 8000) throw Error('batch too long');
  let done = 0;
  for (const e of events) {
    if (page.isClosed()) throw Error('closed');
    switch (e.kind) {
      case 'move': await page.mouse.move(e.x, e.y); break;
      case 'click': await page.mouse.click(e.x, e.y); break;
      case 'double': await page.mouse.dblclick(e.x, e.y); break;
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

async function scene(page, offset) {
  return page.evaluate(start => {
    const rect = el => {
      const r = el.getBoundingClientRect();
      return [r.x, r.y, r.width, r.height].map(Math.round);
    };
    const all = Array.from(document.querySelectorAll('video,audio,img,canvas'));
    return {
      screen: [innerWidth, innerHeight],
      canvases: Array.from(document.querySelectorAll('canvas')).slice(0, 12).map(rect),
      media: all.slice(start, start + 24).map((el, i) => {
        const url = el.currentSrc || el.src || '';
        return { index: start + i, kind: el.localName, rect: rect(el), alt: el.alt?.slice(0, 100),
          url: /^https?:/.test(url) && url.length < 2048 ? url : undefined };
      }),
      total: all.length,
    };
  }, offset);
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

export function install(app, { sessions, normalizeUserId, findTab, withTabLock, withUserLimit }) {
  app.post('/tabs/:tabId/slavik', async (req, res) => {
    const { userId, op, events, index, offset, downloadId, fullPage } = req.body;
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
        if (op === 'media') return scene(page, Number.isInteger(offset) ? offset : 0);
        if (op === 'element' && Number.isInteger(index)) return elementBytes(page, index);
        if (op === 'file') {
          const entry = tabState.downloads.find(d => d.id === downloadId);
          if (!entry?.filePath || entry.failure || !(entry.bytes > 0 && entry.bytes <= LIMIT)) throw Error('download');
          return readFile(entry.filePath);
        }
        if (op === 'screen') {
          if (fullPage && await page.evaluate(() =>
            document.documentElement.scrollWidth * document.documentElement.scrollHeight > 16_000_000))
            throw Error('oversize');
          return page.screenshot({ type: 'png', scale: 'css', fullPage: !!fullPage, timeout: 15000 });
        }
        throw Error('op');
      }));
      if (!Buffer.isBuffer(data)) return res.json(data);
      if (!data.length || data.length > LIMIT) return res.sendStatus(413);
      return res.type('application/octet-stream').send(data);
    } catch {
      return res.status(422).json({ error: 'browser action not confirmed' });
    }
  });
}
