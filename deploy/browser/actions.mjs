// This module runs in the dedicated Camofox container, behind its access middleware.
import { lookup } from 'node:dns/promises';
import { readFile } from 'node:fs/promises';
import { BlockList, isIP } from 'node:net';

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

const pages = new WeakMap();
let serial = 0;
const ref = prefix => prefix + (++serial);
const blocked = new BlockList();
for (const subnet of [
  '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16',
  '172.16.0.0/12', '192.0.0.0/24', '192.0.2.0/24', '192.88.99.0/24', '192.168.0.0/16',
  '198.18.0.0/15', '198.51.100.0/24', '203.0.113.0/24', '224.0.0.0/3',
  '2001::/23', '2001:db8::/32', '2002::/16', '3fff::/20',
]) {
  const [address, bits] = subnet.split('/');
  blocked.addSubnet(address, Number(bits), isIP(address) === 6 ? 'ipv6' : 'ipv4');
}

async function publicUrl(value) {
  const u = new URL(value);
  const host = u.hostname.replace(/^\[|\]$|\.$/g, '');
  if (!/^https?:$/.test(u.protocol) || u.username || u.password || !['', '80', '443'].includes(u.port)
      || (!isIP(host) && (!host.includes('.') || /\.(?:local|localhost|internal|lan|home|home\.arpa|corp|intranet|ts\.net|tailscale\.net|docker)$/.test(host))))
    throw Error('non-public URL');
  const ips = isIP(host) ? [{ address: host }] : await lookup(host, { all: true });
  if (!ips.length || ips.some(({ address }) => isIP(address) === 4
    ? blocked.check(address) : !/^[23][\da-f]{3}:/i.test(address) || blocked.check(address, 'ipv6')))
    throw Error('non-public IP');
  u.hash = '';
  return u;
}

function capture(body, meta) {
  if (!body.length || body.length > LIMIT) throw Object.assign(Error('invalid file size'), { statusCode: 413 });
  return { body, meta };
}

async function contextFetch(page, url, source, policy = '') {
  let target = await publicUrl(url);
  const origin = /^https?:/i.test(source) ? await publicUrl(source) : null;
  // Playwright automatic redirects cannot check the next destination before sending cookies.
  for (let hop = 0; hop <= 5; hop++) {
    const cross = origin && target.origin !== origin.origin;
    const downgrade = origin?.protocol === 'https:' && target.protocol === 'http:';
    let referer = origin?.href;
    if (policy === 'no-referrer' || (cross && policy === 'same-origin') ||
        (downgrade && !['unsafe-url', 'origin', 'origin-when-cross-origin'].includes(policy))) referer = null;
    else if (origin && (['origin', 'strict-origin'].includes(policy) ||
        (cross && !['unsafe-url', 'no-referrer-when-downgrade'].includes(policy)))) referer = origin.origin + '/';
    const response = await page.context().request.get(target.href, {
      headers: referer ? { Referer: referer } : {}, maxRedirects: 0, timeout: 20000,
    }).catch(() => { throw Error('context request failed'); });
    try {
      const headers = response.headers(), status = response.status();
      const final = await publicUrl(response.url());
      if ([301, 302, 303, 307, 308].includes(status) && headers.location) {
        target = await publicUrl(new URL(headers.location, final));
        continue;
      }
      if (status !== 200) throw Object.assign(Error('HTTP ' + status), { httpStatus: status });
      const mime = (headers['content-type'] || '').split(';')[0].trim().toLowerCase();
      if (['text/html', 'application/xhtml+xml'].includes(mime)) throw Error('HTML response');
      if (+headers['content-length'] > LIMIT) throw Object.assign(Error('file exceeds 25 MB'), { statusCode: 413 });
      return capture(await response.body(), { method: 'context', capture_kind: 'original_resource',
        status, mime, url: final.href, source_page: source });
    } finally { await response.dispose(); }
  }
  throw Error('too many redirects');
}

function discardBody(s, key) {
  const body = s.bodies.get(key);
  if (body) {
    s.bytes -= body.length;
    s.bodies.delete(key);
    const row = s.resources.get(key);
    if (row) row.has_body = false;
  }
}

function tapResponse(s, response) {
  const url = response.url();
  if (!/^https?:/.test(url)) return;
  const headers = response.headers(), resource_type = response.request().resourceType();
  const mime = (headers['content-type'] || '').split(';')[0].trim().toLowerCase();
  let frame_url = '';
  try { frame_url = response.frame().url(); } catch {} // service workers have no frame
  const key = ref('r');
  const row = { resource_ref: key, url, resource_type, status: response.status(), mime,
    bytes: Number(headers['content-length']) || null, frame_url, has_body: false, ts: Date.now() };
  s.resources.set(key, row);
  if (s.resources.size > 120) {
    const first = s.resources.keys().next().value;
    discardBody(s, first);
    s.resources.delete(first);
  }
  if (row.status !== 200 || row.bytes > 15_000_000 ||
      !(mime.startsWith('image/') || (resource_type === 'image' && !mime.startsWith('text/')))) return;
  const pending = response.body().then(body => {
    row.bytes = body.length;
    if (!s.resources.has(key) || !body.length || body.length > 15_000_000) return;
    while (s.bytes + body.length > 64_000_000) discardBody(s, s.bodies.keys().next().value);
    s.bodies.set(key, body);
    s.bytes += body.length;
    row.has_body = true;
  }).catch(() => {}).finally(() => s.pending.delete(key));
  s.pending.set(key, pending);
}

function attachTap(page) {
  if (pages.has(page)) return pages.get(page);
  const s = { frames: new Map(), resources: new Map(), bodies: new Map(), pending: new Map(), bytes: 0 };
  pages.set(page, s);
  const receive = response => tapResponse(s, response);
  const detach = frame => s.frames.delete(frame);
  s.close = () => {
    page.off?.('response', receive);
    page.off?.('framedetached', detach);
    s.frames.clear();
    s.resources.clear();
    s.bodies.clear();
    s.pending.clear();
    s.bytes = 0;
    pages.delete(page);
  };
  page.on?.('response', receive);
  page.on?.('framedetached', detach);
  page.once?.('close', s.close);
  return s;
}

function resources(page, { resource_ref, kind, since, offset = 0, limit = 120 }) {
  const rows = [...attachTap(page).resources.values()];
  const cursor = rows.findIndex(r => r.resource_ref === since);
  const all = rows.slice(cursor + 1).filter(r => (!resource_ref || resource_ref === r.resource_ref) &&
    (!kind || kind === r.resource_type || r.mime.startsWith(kind + '/')));
  const part = all.slice(offset, offset + Math.min(limit, 120));
  return { resources: part, total: all.length, since_expired: !!since && cursor < 0,
    next_offset: offset + part.length < all.length ? offset + part.length : null };
}

async function resourceBytes(page, key) {
  const s = attachTap(page);
  const row = s.resources.get(key);
  if (!row) throw Error('resource_ref unavailable');
  await s.pending.get(key);
  const body = s.bodies.get(key);
  if (!body) return contextFetch(page, row.url, row.frame_url || page.url());
  s.bodies.delete(key);
  s.bodies.set(key, body);
  return capture(body, { method: 'response', capture_kind: 'original_resource', status: row.status,
    mime: row.mime, url: row.url, source_page: row.frame_url });
}

async function cachedResourceByUrl(page, url) {
  if (!url || !/^https?:/.test(url)) return null;
  const s = attachTap(page);
  const clean = url.split('#')[0];
  let matchedKey = null;
  for (const [k, row] of s.resources) {
    if (row.url === url || row.url.split('#')[0] === clean) matchedKey = k;
  }
  if (!matchedKey) return null;
  await s.pending.get(matchedKey);
  const body = s.bodies.get(matchedKey);
  const row = s.resources.get(matchedKey);
  if (!body || !row) return null;
  s.bodies.delete(matchedKey);
  s.bodies.set(matchedKey, body);
  return capture(body, {
    method: 'response',
    capture_kind: 'original_resource',
    status: row.status,
    mime: row.mime,
    url: row.url,
    source_page: row.frame_url || page.url(),
  });
}

// Executed inside each frame. Weak element identities survive DOM reordering without
// inserting attributes into the site. A new Document always gets a new registry.
function scanDocument({ token, locate, links }) {
  const key = Symbol.for('slavik.browser.document');
  const state = document[key] ||= { token, ids: new WeakMap(), nodes: new Map(), seq: 0 };
  const id = el => {
    if (!state.ids.has(el)) {
      state.ids.set(el, ++state.seq);
      state.nodes.set(state.seq, new WeakRef(el));
    }
    return state.ids.get(el);
  };
  const legacy = new Map(Array.from(document.querySelectorAll('video,audio,img,canvas'), (el, i) => [el, i]));
  const rows = [], matches = [], overlays = [], anchors = [];
  const abs = value => {
    if (!value) return '';
    try {
      const u = new URL(value, document.baseURI);
      return /^(https?|blob|data):$/.test(u.protocol) ? u.href : '';
    } catch { return ''; }
  };
  const lower = s => String(s || '').trim().toLowerCase();
  const mediaTags = new Set(['img', 'video', 'audio', 'canvas', 'image', 'svg']);
  const skipStyleTags = new Set(['script', 'style', 'noscript', 'meta', 'link', 'title', 'head', 'br', 'hr', 'wbr', 'option', 'path', 'g', 'defs', 'clippath', 'lineargradient', 'stop', 'use', 'circle', 'rect', 'line', 'polygon', 'polyline', 'p', 'strong', 'em', 'b', 'i', 'small', 'code', 'pre']);

  // Collect candidate elements fast: avoid calling getComputedStyle() on 5000+ irrelevant text/SVG nodes!
  const elements = [];
  const seenEl = new Set();
  const pushEl = el => { if (el && !seenEl.has(el)) { seenEl.add(el); elements.push(el); } };
  if (locate) {
    const walkLocate = root => {
      for (const el of root.querySelectorAll('*')) {
        pushEl(el);
        if (el.shadowRoot) walkLocate(el.shadowRoot);
      }
    };
    walkLocate(document);
  } else {
    const walkMedia = root => {
      // 1. Direct media, metadata, inline-style background images, and optional links
      const sel = 'img,video,audio,canvas,image,svg,meta[property*="image" i],meta[name*="image" i],script[type="application/ld+json"],[style*="url("]' + (links ? ',a[href]' : '');
      for (const el of root.querySelectorAll(sel)) pushEl(el);
      // 2. Bounded scan of layout containers for CSS class-based background-image (e.g. hero banners/readers)
      let bgChecked = 0;
      for (const el of root.querySelectorAll('div,section,figure,article,header,a,span')) {
        if (el.shadowRoot) walkMedia(el.shadowRoot);
        if (seenEl.has(el)) continue;
        if (bgChecked < 350) {
          bgChecked++;
          pushEl(el);
        }
      }
    };
    walkMedia(document);
  }

  for (const el of elements) {
    const tag = el.localName;
    const attr = k => el.getAttribute(k);
    if (links && tag === 'a' && abs(el.href).startsWith('http'))
      anchors.push({ url: abs(el.href), text: String(el.innerText || attr('aria-label') || '').trim().slice(0, 160) });
    if (locate) {
      if (skipStyleTags.has(tag)) continue;
      const role = attr('role') || ({ button: 'button', a: el.href && 'link', img: 'img',
        select: el.multiple ? 'listbox' : 'combobox', textarea: 'textbox', dialog: 'dialog',
        input: ({ checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button',
          reset: 'button', search: 'searchbox', range: 'slider', number: 'spinbutton' })[el.type] || 'textbox',
      })[tag] || (el.isContentEditable ? 'textbox' : '');
      const style = globalThis.getComputedStyle?.(el);
      const r = el.getBoundingClientRect();
      const rect = [r.x, r.y, r.width, r.height].map(Math.round);
      const visible = r.width > 0 && r.height > 0 && style?.visibility !== 'hidden' &&
        style?.display !== 'none' && style?.opacity !== '0';
      const dialog = ['dialog', 'alertdialog'].includes(role) || attr('aria-modal') === 'true';
      const overlay = visible && (dialog || ['fixed', 'sticky'].includes(style?.position) ||
        (style?.position === 'absolute' && Number(style.zIndex) > 0));
      const scrollable = el.scrollHeight > el.clientHeight && /auto|scroll/.test(style?.overflowY);
      if (!overlay && !role && !scrollable && !locate.tag && !locate.query && !locate.name &&
          !locate.placeholder && !el.hasAttribute?.('tabindex')) continue;
      const labelled = (attr('aria-labelledby') || '').split(/\s+/).filter(Boolean)
        .map(k => el.getRootNode().getElementById?.(k)?.textContent).join(' ');
      const labels = Array.from(el.labels || [], l => l.innerText).join(' ');
      const text = String(el.innerText || '').trim().replace(/\s+/g, ' ');
      const placeholder = el.placeholder || '';
      const name = labelled || attr('aria-label') || labels || el.alt ||
        (tag === 'input' && role === 'button' ? el.value : '') || text || attr('title') || placeholder;
      const hit = (!locate.role || lower(role) === lower(locate.role)) &&
        (!locate.tag || tag === lower(locate.tag)) && lower(name).includes(lower(locate.name)) &&
        lower(placeholder).includes(lower(locate.placeholder)) &&
        lower([name, text, placeholder, el.href].join(' ')).includes(lower(locate.query));
      if (!hit && !overlay) continue;
      const inView = visible && r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight;
      const center = [Math.round(r.x + r.width/2), Math.round(r.y + r.height/2)];
      let top = inView && document.elementFromPoint(
        (Math.max(0, r.left) + Math.min(innerWidth, r.right))/2,
        (Math.max(0, r.top) + Math.min(innerHeight, r.bottom))/2);
      while (top?.shadowRoot && !el.contains(top)) {
        const deeper = top.shadowRoot.elementFromPoint?.(...center);
        if (!deeper || deeper === top) break;
        top = deeper;
      }
      const entry = { node: id(el), tag, role, name: name.slice(0, 180), text: text.slice(0, 180),
        placeholder, rect, center, visible, inView, occluded: inView && !el.contains(top),
        enabled: !el.matches?.(':disabled') && !el.closest?.('[aria-disabled="true"],[inert]'),
        editable: el.isContentEditable, active: el === el.getRootNode().activeElement,
        selected: el.selected ?? el.checked ?? attr('aria-selected'), scrollable, dialog, position: style?.position };
      if (hit) matches.push(entry);
      if (overlay) overlays.push(entry);
      continue;
    }
    const isMediaTag = mediaTags.has(tag);
    const isMetaOrJsonLd = (tag === 'meta' && /^og:image(?::url|:secure_url)?$/i.test(attr('property') || attr('name'))) ||
      (tag === 'script' && el.type === 'application/ld+json');
    if (!isMediaTag && !isMetaOrJsonLd && skipStyleTags.has(tag)) continue;

    const variants = [];
    function add(via, value, props = {}) {
      const url = abs(value);
      if (url) variants.push({ ref: 'v' + (variants.length + 1), via, url, ...props });
    }
    function candidates(via, list, props) {
      // URL tokens may contain commas (notably data: URLs).
      const pattern = /(?:^|[,\s]+)([^,\s]\S*?)(?:,+\s+|\s+([\d.]+)(w|x)\s*(?:,|$)|\s*(?:$))/g;
      for (const [, url, n, unit] of (list || '').matchAll(pattern))
        add(via, url, { ...props, ...(unit === 'w' ? { width: +n, w: +n } : unit ? { x: +n } : {}) });
    }
    if (isMediaTag) {
      add('currentSrc', el.currentSrc);
      add('src', attr('src') || (typeof el.src === 'string' ? el.src : ''));
      if (tag === 'image') add('href', el.href?.baseVal);
      if (tag === 'video') add('poster', el.poster);
      for (const via of ['data-original', 'data-lazy-src', 'data-src']) add(via, attr(via));
      for (const via of ['srcset', 'data-srcset']) candidates(via, attr(via));
      const parent = tag === 'img' ? el.closest?.('picture') : el;
      for (const src of parent?.querySelectorAll?.('source') || []) {
        const props = { type: src.type, media: src.media };
        candidates('source', src.srcset, props);
        add('source', src.src, props);
      }
    }
    const backgrounds = (css, via) => {
      if (!css || css === 'none' || !css.includes('url(') && !css.includes('image-set(')) return;
      for (const m of css.matchAll(/url\(\s*(?:"([^"]*)"|'([^']*)'|([^)]*))\s*\)|(?:image-set\(|,)\s*["']([^"']+)["']/gi)) {
        const descriptor = css.slice(m.index + m[0].length).match(/^\s*([\d.]+)(?:x|dppx)/);
        add(via, m[1] || m[2] || m[3] || m[4], descriptor ? { x: +descriptor[1] } : {});
      }
    };
    let style = null;
    if (!isMetaOrJsonLd) {
      style = globalThis.getComputedStyle?.(el);
      backgrounds(style?.backgroundImage, 'background-image');
      if (!variants.length && !isMediaTag && el.style?.backgroundImage) {
        backgrounds(el.style.backgroundImage, 'background-image');
      }
    }
    let kind = isMediaTag ? tag : 'background';
    if (tag === 'meta' && /^og:image(?::url|:secure_url)?$/i.test(attr('property') || attr('name'))) {
      kind = 'og:image';
      add(kind, el.content);
    }
    if (tag === 'script' && el.type === 'application/ld+json') {
      kind = 'ImageObject';
      try {
        const visit = obj => {
          if (!obj || typeof obj !== 'object') return;
          if ([obj['@type']].flat().some(t => /(?:^|\/)ImageObject$/.test(t))) {
            for (const k of ['contentUrl', 'url', 'thumbnailUrl'])
              for (const v of [obj[k]].flat()) if (typeof v === 'string')
                add(k, v, { width: obj.width, height: obj.height, caption: String(obj.caption || obj.name || '').slice(0, 160) });
          }
          Object.values(obj).forEach(visit);
        };
        visit(JSON.parse(el.textContent));
      } catch {}
    }
    if (!variants.length && !isMediaTag) continue;
    const r = isMetaOrJsonLd ? { x: 0, y: 0, width: 0, height: 0 } : el.getBoundingClientRect();
    const rect = [r.x, r.y, r.width, r.height].map(Math.round);
    const visible = !isMetaOrJsonLd && r.width > 0 && r.height > 0 && style?.visibility !== 'hidden' &&
      style?.display !== 'none' && style?.opacity !== '0';
    add('parent_href', el.closest?.('a[href]')?.href);
    const nw = Number(el.naturalWidth ?? el.videoWidth ?? el.width?.baseVal?.value ?? el.width) || 0;
    const nh = Number(el.naturalHeight ?? el.videoHeight ?? el.height?.baseVal?.value ?? el.height) || 0;
    rows.push({ node: id(el), legacy: legacy.get(el), kind, variants, rect, rendered: rect.slice(2),
      natural: [nw, nh], visible, loaded: tag === 'img' ? !!el.complete && nw > 0 :
        tag === 'canvas' ? nw > 0 && nh > 0 : el.readyState == null ? null : el.readyState >= 2,
      alt: String(el.alt || attr('aria-label') || '').trim().slice(0, 100) || undefined,
      policy: el.referrerPolicy || document.referrerPolicy || document.querySelector?.('meta[name="referrer"]')?.content || '' });
  }
  return { token: state.token, rows, matches, overlays, anchors, screen: [innerWidth, innerHeight], legacy: legacy.size };
}

async function evalWithTimeout(frame, fn, arg, ms) {
  let timer;
  try {
    return await Promise.race([
      frame.evaluate(fn, arg),
      new Promise((_, reject) => { timer = setTimeout(() => reject(Error('frame eval timeout')), ms); }),
    ]);
  } finally { clearTimeout(timer); }
}

export async function scan(page, options = {}) {
  const tStart = Date.now();
  const s = attachTap(page);
  const result = {
    media: [], matches: [], overlays: [], links: [], frames: [], errors: [],
    frames_total: 0, frames_scanned: 0, frames_pending: 0, frames_failed: 0,
    partial: false, elapsed_ms: 0,
  };
  let nextIndex = 0;
  const allFrames = page.frames?.() || [page];
  const mainFrame = page.mainFrame?.() || page;
  result.frames_total = allFrames.length;

  const ingestFrame = (frame, data) => {
    if (frame.isDetached?.()) return null;
    let f = s.frames.get(frame);
    if (f?.token !== data.token) {
      f = { token: data.token, frame_ref: ref('f'), elements: new Map(), media: new Map(), identities: new Map() };
      s.frames.set(frame, f);
    }
    const info = { frame_ref: f.frame_ref, frame_url: frame.url?.() || '', revision: data.token };
    result.frames.push(info);
    if (!result.screen) {
      result.screen = data.screen;
      result.revision = data.token;
      nextIndex = data.legacy;
    }
    const element = node => {
      if (!f.elements.has(node)) f.elements.set(node, ref('el'));
      return f.elements.get(node);
    };
    for (const list of ['matches', 'overlays']) {
      for (const { node, ...row } of data[list])
        result[list].push({ ...row, ...info, element_ref: element(node) });
    }
    result.links.push(...data.anchors);
    for (const { node, legacy, policy, variants, ...row } of data.rows) {
      const index = result.frames.length === 1 && legacy !== undefined ? legacy : nextIndex++;
      const identity = node + ':' + JSON.stringify(variants);
      if (!f.identities.has(identity)) f.identities.set(identity, ref('m'));
      const media_ref = f.identities.get(identity);
      const exposed = variants.map(({ url, ...v }) => url.startsWith('data:') ? { ...v, scheme: 'data' } : { ...v, url });
      const item = { ...row, index, ...info, media_ref, element_ref: element(node),
        variants: exposed, url: exposed[0]?.url };
      f.media.set(media_ref, { node, item, variants, policy, frame, token: data.token });
      result.media.push(item);
    }
    return f;
  };

  // Targeted frame_ref path: evaluate ONLY the requested frame without scanning sibling frames.
  if (options.frame_ref) {
    let targetFrame = null;
    let targetState = null;
    for (const [fr, st] of s.frames) {
      if (st.frame_ref === options.frame_ref) {
        targetFrame = fr;
        targetState = st;
        break;
      }
    }
    if (!targetFrame || targetFrame.isDetached?.() || !allFrames.includes(targetFrame)) {
      throw Error('stale frame_ref');
    }
    const isMainTarget = targetFrame === mainFrame || targetFrame === page;
    const data = await evalWithTimeout(
      targetFrame,
      scanDocument,
      { token: ref('d'), ...options },
      isMainTarget ? 12000 : 4000,
    );
    if (data.token !== targetState.token) throw Error('stale frame_ref');
    ingestFrame(targetFrame, data);
    result.frames_scanned = result.frames.length;
    result.elapsed_ms = Date.now() - tStart;
    return result;
  }

  // 1. Always evaluate main document first.
  const mainData = await evalWithTimeout(mainFrame, scanDocument, { token: ref('d'), ...options }, 12000);
  ingestFrame(mainFrame, mainData);

  // 2. Scan child frames concurrently (pool=4) under ONE shared bounded deadline (no domain regex).
  const childFrames = allFrames.filter(fr => fr !== mainFrame && fr !== page);
  const contentChildren = childFrames.filter(fr => {
    const u = fr.url?.() || '';
    return Boolean(u && u !== 'about:blank' && !u.startsWith('javascript:'));
  });
  const childBudgetMs = Math.max(150, Math.min(8000, Number(options.childBudgetMs) || 1800));
  const childDeadline = Date.now() + childBudgetMs;
  const queue = [...contentChildren];
  const childOutcomes = new Map();
  let framesFailed = 0;

  const worker = async () => {
    while (queue.length) {
      const remaining = childDeadline - Date.now();
      if (remaining <= 35) break;
      const frame = queue.shift();
      if (frame.isDetached?.()) continue;
      const fUrl = frame.url?.() || '';
      const perFrameMs = Math.min(remaining, 1500);
      try {
        const data = await evalWithTimeout(frame, scanDocument, { token: ref('d'), ...options }, perFrameMs);
        childOutcomes.set(frame, { ok: true, data, fUrl });
      } catch {
        framesFailed++;
        childOutcomes.set(frame, { ok: false, fUrl });
      }
    }
  };

  if (contentChildren.length) {
    const poolSize = Math.min(4, contentChildren.length);
    await Promise.all(Array.from({ length: poolSize }, () => worker()));
  }

  const framesPending = queue.length;
  for (const frame of contentChildren) {
    const out = childOutcomes.get(frame);
    if (!out) continue;
    if (out.ok) {
      ingestFrame(frame, out.data);
    } else {
      result.errors.push({ frame_url: out.fUrl, error: 'frame unavailable' });
    }
  }

  result.frames_scanned = result.frames.length;
  result.frames_pending = framesPending;
  result.frames_failed = framesFailed;
  result.partial = framesPending > 0 || framesFailed > 0;
  result.elapsed_ms = Date.now() - tStart;
  return result;
}

async function resolveRef(page, key, media = false) {
  for (const [frame, f] of attachTap(page).frames) {
    const found = media ? f.media.get(key) : [...f.elements].find(([, value]) => value === key);
    if (!found) continue;
    const token = await frame.evaluate(() => document[Symbol.for('slavik.browser.document')]?.token);
    if (token !== f.token) break;
    return media ? found : { frame, token, node: found[0] };
  }
  throw Error('stale or unknown reference');
}

async function withElement(target, action) {
  const { frame, token, node } = target;
  const handle = await frame.evaluateHandle(({ token, node }) => {
    const state = document[Symbol.for('slavik.browser.document')];
    const el = state?.token === token && state.nodes.get(node)?.deref();
    return el?.isConnected ? el : null;
  }, { token, node });
  try {
    const el = handle.asElement();
    if (!el) throw Error('element detached');
    return await action(el);
  } finally { await handle.dispose(); }
}

export async function scene(page, { offset = 0, includeTiny, index, order = 'area', media_ref, frame_ref, childBudgetMs } = {}) {
  if (!['dom', 'area'].includes(order)) throw Error('invalid order');
  if (media_ref) {
    const { item } = await resolveRef(page, media_ref, true);
    return { media: [item], total: 1, revision: item.revision };
  }
  const {
    media, screen, frames, revision, errors,
    frames_total, frames_scanned, frames_pending, frames_failed, partial, elapsed_ms,
  } = await scan(page, { ...(frame_ref ? { frame_ref } : {}), ...(childBudgetMs ? { childBudgetMs } : {}) });
  const area = m => Math.max(m.rect[2] * m.rect[3], m.natural[0] * m.natural[1]);
  const ordered = media.filter(m => Number.isInteger(index) ? m.index === index :
    includeTiny || m.kind !== 'img' || Math.max(...m.rendered, ...m.natural) >= 48 || !Math.max(...m.natural));
  if (order === 'area') ordered.sort((a, b) => area(b) - area(a) || a.index - b.index);
  const start = Number.isInteger(index) ? 0 : Math.max(0, offset);
  return {
    screen, frames, revision, errors, order,
    frames_total, frames_scanned, frames_pending, frames_failed, partial, elapsed_ms,
    canvases: media.filter(m => m.kind === 'canvas').slice(0, 12).map(m => m.rect),
    media: ordered.slice(start, start + 24), total: ordered.length, totalRaw: media.length,
    next_offset: start + 24 < ordered.length ? start + 24 : null,
  };
}

async function readPage(page, offset = 0, limit = 7500) {
  const safeOff = Math.max(0, Number.isInteger(offset) ? offset : 0);
  const safeLim = Math.max(500, Math.min(12000, Number.isInteger(limit) ? limit : 7500));
  return page.evaluate(({ off, lim }) => {
    const bodyText = String(document.body?.innerText || '').replace(/\n{3,}/g, '\n\n').trim();
    const mainEl = document.querySelector('main, article, [role="main"], #mw-content-text, .entry-body, .post-content');
    const mainText = mainEl ? String(mainEl.innerText || '').replace(/\n{3,}/g, '\n\n').trim() : '';
    const useMain = mainText.length >= 200 && (bodyText.length === 0 || mainText.length >= bodyText.length * 0.25);
    const raw = useMain ? mainText : bodyText;
    const chunk = raw.slice(off, off + lim);
    const hasMore = off + lim < raw.length;
    const canonical = document.querySelector('link[rel="canonical"]')?.href || '';
    return {
      url: location.href,
      canonicalUrl: /^https?:/.test(canonical) ? canonical : undefined,
      title: String(document.title || '').slice(0, 200),
      scope: useMain ? 'article' : 'body',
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

export async function annotatedScreenshot(page, { fullPage = false, clip = null } = {}) {
  // Set-of-Mark: paint numbered badges over visible, unoccluded, semantically meaningful images & controls,
  // skipping empty transparent wrappers (e.g. ad overlays) while preserving icon buttons, SVG controls, and inputs.
  const clipBounds = (Array.isArray(clip) && clip.length === 4 && clip.every(Number.isFinite))
    ? clip.map(Math.round)
    : null;
  const marks = await page.evaluate((clipArg) => {
    const idAttr = 'data-slavik-som-overlay';
    document.getElementById(idAttr)?.remove();
    const layer = document.createElement('div');
    layer.id = idAttr;
    layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;font-family:monospace;';
    const bounds = clipArg
      ? [clipArg[0], clipArg[1], clipArg[0] + clipArg[2], clipArg[1] + clipArg[3]]
      : [0, 0, innerWidth, innerHeight];
    const picked = [];
    const seenRects = [];
    const isVisibleStyle = (node) => {
      for (let cur = node; cur && cur.nodeType === 1; cur = cur.parentElement) {
        const st = getComputedStyle(cur);
        if (st.visibility === 'hidden' || st.display === 'none' || Number(st.opacity) === 0) return false;
      }
      return true;
    };
    const isDuplicateRect = (r) => seenRects.some(o => {
      if (Math.abs(o[0] - r[0]) < 14 && Math.abs(o[1] - r[1]) < 14) return true;
      const ix = Math.max(0, Math.min(o[0] + o[2], r[0] + r[2]) - Math.max(o[0], r[0]));
      const iy = Math.max(0, Math.min(o[1] + o[3], r[1] + r[3]) - Math.max(o[1], r[1]));
      const inter = ix * iy;
      const minArea = Math.min(o[2] * o[3], r[2] * r[3]);
      return minArea > 0 && (inter / minArea) >= 0.82;
    });
    const hasVisibleGraphicChild = (el) => {
      for (const child of el.querySelectorAll('img,svg,canvas,picture')) {
        const cr = child.getBoundingClientRect();
        if (cr.width >= 8 && cr.height >= 8 && isVisibleStyle(child)) return true;
      }
      return false;
    };
    const accessibleName = (el) => {
      const labelled = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
        .map(k => document.getElementById(k)?.textContent || '').join(' ');
      const txt = String(el.innerText || '').replace(/\s+/g, ' ').trim();
      const raw = labelled || el.getAttribute('aria-label') || el.getAttribute('title')
        || el.placeholder || (el.localName === 'input' ? el.value : '') || txt || '';
      return String(raw).replace(/\s+/g, ' ').trim();
    };
    const isOccluded = (el, rect) => {
      if (typeof document.elementFromPoint !== 'function') return false;
      const pts = [
        [rect[0] + rect[2] / 2, rect[1] + rect[3] / 2],
        [rect[0] + Math.min(8, rect[2] / 4), rect[1] + Math.min(8, rect[3] / 4)],
      ];
      for (const [px, py] of pts) {
        if (px < 0 || py < 0 || px >= innerWidth || py >= innerHeight) continue;
        const top = document.elementFromPoint(px, py);
        if (!top || el.contains(top) || top.contains(el)) return false;
      }
      return true;
    };
    const addMark = (el, kind, color, label) => {
      if (picked.length >= 36) return;
      const r = el.getBoundingClientRect();
      if (r.width < 12 || r.height < 12) return;
      const x0 = Math.max(bounds[0], r.left);
      const y0 = Math.max(bounds[1], r.top);
      const x1 = Math.min(bounds[2], r.right);
      const y1 = Math.min(bounds[3], r.bottom);
      const w = x1 - x0;
      const h = y1 - y0;
      if (w < 12 || h < 12) return;
      if (!isVisibleStyle(el)) return;
      const st = getComputedStyle(el);
      if (kind === 'control' && st.pointerEvents === 'none') return;
      const rect = [Math.round(x0), Math.round(y0), Math.round(w), Math.round(h)];
      if (isOccluded(el, rect)) return;
      if (isDuplicateRect(rect)) return;
      seenRects.push(rect);
      const n = picked.length + 1;
      const box = document.createElement('div');
      box.style.cssText = `position:fixed;left:${rect[0]}px;top:${rect[1]}px;width:${rect[2]}px;height:${rect[3]}px;border:2px solid ${color};box-sizing:border-box;`;
      const tag = document.createElement('span');
      tag.textContent = String(n);
      tag.style.cssText = `position:absolute;left:0;top:0;background:${color};color:#fff;font-size:11px;font-weight:700;padding:0 4px;line-height:14px;`;
      box.appendChild(tag);
      layer.appendChild(box);
      picked.push({
        mark: n,
        kind,
        tag: el.localName,
        text: String(label || '').replace(/\s+/g, ' ').trim().slice(0, 90),
        rect,
        center: [Math.round(rect[0] + rect[2] / 2), Math.round(rect[1] + rect[3] / 2)],
        ...(kind === 'image' && el.currentSrc ? { url: String(el.currentSrc).slice(0, 260) } : {}),
      });
    };
    for (const img of document.querySelectorAll('img,canvas')) {
      const r = img.getBoundingClientRect();
      if (r.width >= 64 && r.height >= 64) addMark(img, 'image', '#d946ef', img.alt || img.title || 'image');
    }
    const nativeInputs = new Set(['input', 'textarea', 'select']);
    for (const el of document.querySelectorAll('a[href],button,input,textarea,select,[role="button"],[role="link"]')) {
      const lbl = accessibleName(el);
      const isNative = nativeInputs.has(el.localName);
      if (!lbl && !isNative && !hasVisibleGraphicChild(el)) continue;
      addMark(el, 'control', '#0284c7', lbl || el.localName);
    }
    document.documentElement.appendChild(layer);
    return picked;
  }, clipBounds);
  try {
    let png;
    if (clipBounds) {
      const [cx, cy, cw, ch] = clipBounds;
      if (cx < 0 || cy < 0 || cw < 32 || ch < 32 || cw > 4000 || ch > 4000) throw Error('invalid clip rect');
      png = await page.screenshot({ type: 'png', scale: 'css', clip: { x: cx, y: cy, width: cw, height: ch }, timeout: 15000 });
    } else {
      png = await page.screenshot({ type: 'png', scale: 'css', fullPage: !!fullPage, timeout: 15000 });
    }
    return capture(png, { method: 'screenshot', capture_kind: 'rendered_screenshot', mime: 'image/png', marks });
  } finally {
    await page.evaluate(() => document.getElementById('data-slavik-som-overlay')?.remove()).catch(() => {});
  }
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

async function locateElements(page, opts) {
  const {
    matches, overlays, frames, errors, screen,
    frames_total, frames_scanned, frames_pending, frames_failed, partial, elapsed_ms,
  } = await scan(page, { locate: opts, frame_ref: opts.frame_ref });
  const start = opts.offset || 0, end = start + (opts.limit || 20);
  return {
    matches: matches.slice(start, end), total: matches.length, next_offset: end < matches.length ? end : null,
    overlays, dialogs: overlays.filter(o => o.dialog), frames, screen, errors,
    frames_total, frames_scanned, frames_pending, frames_failed, partial, elapsed_ms,
    url: page.url(),
  };
}

async function interact(page, opts) {
  const target = await resolveRef(page, opts.element_ref);
  const observe = async () => ({
    url: page.url(), title: await safePageTitle(page), frames: page.frames().map(f => f.url()),
    state: await target.frame.evaluate(node => {
      const el = document[Symbol.for('slavik.browser.document')]?.nodes.get(node)?.deref();
      return [document.body?.innerText, document.activeElement?.localName, scrollX, scrollY,
        el?.value, el?.checked, el?.outerHTML, el?.matches(':hover'), el?.getBoundingClientRect().y];
    }, target.node).catch(() => null),
  });
  const before = await observe();
  const tabs = new Set(page.context().pages());
  await withElement(target, async el => {
    const config = { timeout: 8000 };
    switch (opts.operation) {
      case 'click': return el.click(config);
      case 'fill': return el.fill(opts.text ?? opts.value, config);
      case 'select': return el.selectOption(opts.label !== undefined ? { label: opts.label } : opts.value, config);
      case 'hover': return el.hover(config);
      case 'scroll_into_view': return el.scrollIntoViewIfNeeded(config);
      default: throw Error('invalid interaction');
    }
  });
  const after = await observe();
  const new_tabs = page.context().pages().filter(p => !tabs.has(p)).map(p => p.url());
  const { overlays, dialogs } = await locateElements(page, {});
  return { operation: opts.operation, element_ref: opts.element_ref, url_before: before.url,
    url_after: after.url, title_after: after.title, new_tabs, overlays, dialogs,
    changed: new_tabs.length > 0 || JSON.stringify(before) !== JSON.stringify(after) };
}

async function scrollCollect(page, { steps = 1, container_ref, direction = 'down', collect = ['media', 'resources', 'links'] }) {
  if (!Number.isInteger(steps) || steps < 1 || steps > 12 || !['up', 'down', 'left', 'right'].includes(direction))
    throw Error('invalid steps or direction');
  const target = container_ref && await resolveRef(page, container_ref);
  const media = new Map(), network = new Map(), links = new Map(), errors = [];
  let progress;
  for (let i = 0; i <= steps; i++) {
    const advance = async (el, args) => {
      if (!args) { args = el; el = null; }
      const { direction, move } = args;
      const root = el || document.scrollingElement || document.documentElement || document.body;
      const vertical = ['up', 'down'].includes(direction);
      const sign = ['up', 'left'].includes(direction) ? -1 : 1;
      const size = vertical ? root.clientHeight : root.clientWidth;
      if (move) {
        await new Promise(resolve => {
          let timer;
          const quiet = () => { clearTimeout(timer); timer = setTimeout(done, 150); };
          const observer = new MutationObserver(quiet);
          const deadline = setTimeout(done, 1400);
          function done() {
            clearTimeout(timer);
            clearTimeout(deadline);
            observer.disconnect();
            document.removeEventListener('load', quiet, true);
            resolve();
          }
          observer.observe(root, { childList: true, attributes: true, subtree: true });
          document.addEventListener('load', quiet, true);
          root.scrollBy({ [vertical ? 'top' : 'left']: sign * size * 0.9, behavior: 'instant' });
          timer = setTimeout(done, 500);
        });
      }
      const position = vertical ? root.scrollTop : root.scrollLeft;
      const extent = vertical ? root.scrollHeight : root.scrollWidth;
      return { scroll_position: position, scroll_height: extent, can_scroll: sign > 0 ? position + size < extent : position > 0,
        pending_images: [...document.images].filter(img => !img.complete).length };
    };
    const args = { direction, move: i > 0 };
    progress = target ? await withElement(target, el => el.evaluate(advance, args)) :
      await page.evaluate(advance, args);
    const snap = await scan(page, { links: collect.includes('links') });
    errors.push(...snap.errors);
    if (collect.includes('media')) for (const item of snap.media) {
      const key = item.url || item.media_ref;
      if (!media.has(key)) media.set(key, item);
    }
    for (const link of snap.links) if (!links.has(link.url)) links.set(link.url, link);
    if (collect.includes('resources')) for (const r of resources(page, {}).resources) network.set(r.resource_ref, r);
  }
  return { ...progress, steps_completed: steps, media: [...media.values()], resources: [...network.values()],
    links: [...links.values()], errors, new_media: media.size, new_resources: network.size };
}

async function mediaTarget(page, opts) {
  if (opts.element_ref) return resolveRef(page, opts.element_ref);
  let key = opts.media_ref;
  if (!key && Number.isInteger(opts.index)) key = (await scene(page, opts)).media[0]?.media_ref;
  if (!key) throw Error('media unavailable');
  const target = await resolveRef(page, key, true);
  const variant = opts.variant ? target.variants.find(v => v.ref === opts.variant) : target.variants[0];
  if (!variant && opts.variant) throw Error('unknown variant');
  return { ...target, url: variant?.url };
}

async function downloadMedia(page, opts) {
  if (opts.op === 'context_fetch' && opts.resource_ref) {
    const row = attachTap(page).resources.get(opts.resource_ref);
    if (!row) throw Error('resource_ref unavailable');
    const cached = await cachedResourceByUrl(page, row.url);
    if (cached) return cached;
    return contextFetch(page, row.url, row.frame_url || page.url());
  }
  if (opts.op === 'context_fetch' && opts.url) {
    const cached = await cachedResourceByUrl(page, opts.url);
    if (cached) return cached;
    return contextFetch(page, opts.url, page.url());
  }
  const target = await mediaTarget(page, opts);
  const { item, frame, url, policy } = target;
  const source_page = item?.frame_url || frame.url();
  if (opts.op === 'context_fetch') {
    // Prefer real Camoufox network response bytes already captured in RAM (avoids Node TLS 403 on Cloudflare CDNs like Danbooru!)
    const cached = await cachedResourceByUrl(page, url);
    if (cached) return cached;
    return contextFetch(page, url, source_page, policy);
  }
  const screenshot = async el => capture(await el.screenshot({ type: 'png', timeout: 15000 }),
    { method: 'screenshot', capture_kind: 'rendered_screenshot', mime: 'image/png', source_page });
  if (opts.op === 'element_screenshot') return withElement(target, screenshot);
  const canvas = item?.kind === 'canvas' && !opts.variant;
  if (!canvas && /^https?:/.test(url)) {
    await publicUrl(url);
    const cached = await cachedResourceByUrl(page, url);
    if (cached) return cached;
  }
  const read = async (el, args) => {
    const { canvas, url, limit } = args || el;
    let blob;
    if (canvas) {
      try { blob = await new Promise(resolve => el.toBlob(resolve, 'image/png')); }
      catch (e) { if (e.name === 'SecurityError') return { tainted: true }; throw e; }
    } else {
      if (!/^(https?:|blob:|data:)/.test(url)) throw Error('missing resource URL');
      const res = await fetch(url, { signal: AbortSignal.timeout(18000), redirect: 'error' });
      if (res.status !== 200 || !res.body || Number(res.headers.get('content-length')) > limit) throw Error('HTTP ' + res.status);
      const reader = res.body.getReader();
      let size = 0;
      const chunks = [];
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if ((size += value.length) > limit) { await reader.cancel(); throw Error('file exceeds 25 MB'); }
        chunks.push(value);
      }
      blob = new Blob(chunks, { type: res.headers.get('content-type') || '' });
    }
    if (!blob?.size || blob.size > limit || /^text\/html/i.test(blob.type)) throw Error('invalid media');
    return new Promise((resolve, reject) => {
      const f = new FileReader();
      f.onload = () => resolve({ data: f.result.split(',')[1], mime: blob.type });
      f.onerror = reject;
      f.readAsDataURL(blob);
    });
  };
  const args = { canvas, url, limit: LIMIT };
  const result = canvas ? await withElement(target, el => el.evaluate(read, args)) :
    await frame.evaluate(read, args);
  if (result.tainted && opts.auto) return withElement(target, screenshot);
  if (result.tainted) throw Error('canvas SecurityError');
  return capture(Buffer.from(result.data, 'base64'), { method: 'element', source_page, mime: result.mime,
    capture_kind: canvas ? 'canvas_bitmap' : 'original_resource' });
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

export function install(app, { sessions, normalizeUserId, findTab, withTabLock, withUserLimit, pluginEvents }) {
  const tabs = new Map();
  pluginEvents?.on('session:created', ({ context }) => context.on('page', attachTap));
  pluginEvents?.on('tab:created', ({ tabId, page }) => {
    attachTap(page);
    tabs.set(tabId, page);
    page.once('close', () => tabs.delete(tabId));
  });
  pluginEvents?.on('tab:destroyed', ({ tabId }) => {
    pages.get(tabs.get(tabId))?.close();
    tabs.delete(tabId);
  });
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
        if (op === 'play') return { performed: await play(page, events), ...await scene(page) };
        if (op === 'media') return scene(page, req.body);
        if (op === 'resources') return resources(page, req.body);
        if (op === 'resource_bytes') return resourceBytes(page, req.body.resource_ref);
        if (op === 'locate') return locateElements(page, req.body);
        if (op === 'interact') return interact(page, req.body);
        if (op === 'scroll_collect') return scrollCollect(page, req.body);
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
        if (['element', 'element_screenshot', 'context_fetch'].includes(op)) return downloadMedia(page, req.body);
        if (op === 'file') {
          const entry = tabState.downloads.find(d => d.id === downloadId);
          if (!entry?.filePath || entry.failure || !(entry.bytes > 0 && entry.bytes <= LIMIT)) throw Error('download unavailable');
          return readFile(entry.filePath);
        }
        if (op === 'screen') {
          if (req.body.annotate) {
            return annotatedScreenshot(page, { fullPage: !!fullPage && !clip, clip });
          }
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
      if (Buffer.isBuffer(data?.body)) {
        const { url, source_page, ...fields } = data.meta;
        const meta = { ...fields, url: url?.length <= 2048 ? url : undefined,
          source_page: source_page?.length <= 2048 ? source_page : undefined };
        res.set('X-Slavik-Meta', Buffer.from(JSON.stringify(meta)).toString('base64'));
        return res.type('application/octet-stream').send(data.body);
      }
      if (!Buffer.isBuffer(data)) return res.json(data);
      if (!data.length || data.length > LIMIT) return res.sendStatus(413);
      return res.type('application/octet-stream').send(data);
    } catch (err) {
      const reason = String(err?.message || 'browser action not confirmed').replace(/[\r\n]+/g, ' ').slice(0, 180);
      return res.status(err.statusCode || 422).json({ error: reason || 'browser action not confirmed', status: err.httpStatus });
    }
  });
}
