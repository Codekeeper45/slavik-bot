/** Screen 3: Chat World, Knowledge Base 2.0 (L3 Passport, Live Status, Local/Auto/Global Lore), L2 Situations & Visual Entities. */
import { apiFetch, el, makeSwitchRow, toast } from "../api.js?v=109";

function stageBadge(stage) {
  const s = String(stage || "active");
  const cls = s === "active" ? "ok" : s === "cooling" ? "warn" : "";
  return el("span", { class: `badge ${cls}`, text: s });
}

function fmtAge(ts) {
  const n = Number(ts || 0);
  if (!n) return "ещё не изучался";
  const hrs = Math.max(0, (Date.now() / 1000 - n) / 3600);
  const dt = new Date(n * 1000).toLocaleString("ru-RU");
  if (hrs < 1) return `${dt} (<1ч назад)`;
  if (hrs < 48) return `${dt} (${Math.round(hrs)}ч назад)`;
  return `${dt} (${Math.round(hrs / 24)}д назад)`;
}

function buildKnowledgeBaseCard(cid, kb, reload) {
  const meta = kb.study_meta || {};
  const cmeta = kb.curiosity_meta || {};
  const src = meta.sources || {};
  const srcLine = meta.last_live_refresh_at
    ? `Изучен: ${fmtAge(meta.last_studied_at || meta.last_live_refresh_at)} · Live-сводка: ${fmtAge(meta.last_live_refresh_at)} · Источники: канал(${src.linked_channel_posts || 0}+${src.db_channel_posts || 0}), закрепы(${src.pins || 0}), сообщ.(${src.recent_msgs || 0}), Telegra.ph(${src.telegraph_docs || 0})`
    : "Авто-изучение этого чата ещё не запускалось (используется ручной/сид-лор).";
  const curLine = cmeta.last_run_at
    ? `Curiosity: ${fmtAge(cmeta.last_run_at)} · изучено извне: ${cmeta.learned_count || 0}`
    : "Curiosity (внешнее доучивание): ещё не запускалось";

  const btnStudyFull = el("button", { class: "btn primary sm", text: kb.study_inflight ? "Изучаю..." : "Изучить чат полностью" });
  const btnStudyLive = el("button", { class: "btn sm", text: "Обновить живой статус" });
  const btnCuriosity = el("button", { class: "btn sm", text: kb.curiosity_inflight ? "Ищу извне..." : "Доучить извне (Curiosity)" });
  if (kb.study_inflight) {
    btnStudyFull.disabled = true;
    btnStudyLive.disabled = true;
  }
  if (kb.curiosity_inflight) btnCuriosity.disabled = true;

  async function runStudy(mode) {
    btnStudyFull.disabled = true;
    btnStudyLive.disabled = true;
    const orig = mode === "full" ? btnStudyFull.textContent : btnStudyLive.textContent;
    if (mode === "full") btnStudyFull.textContent = "Изучаю канал, закрепы и чат...";
    else btnStudyLive.textContent = "Обновляю статус...";
    try {
      const r = await apiFetch(`/api/v2/chats/${cid}/knowledge/study`, {
        method: "POST",
        body: { mode, run_curiosity: false },
      });
      const ap = (r.study && r.study.applied) || {};
      if (r.study && r.study.skipped) {
        toast(`Пропущено: ${r.study.skipped}`, "warn");
      } else {
        toast(`Готово (${mode}): паспорт=${ap.passport || "—"}, статей=${ap.articles_saved || 0}, live=${ap.live_status || "—"}`);
      }
      reload();
    } catch (e) {
      toast(e.message, "danger");
      btnStudyFull.disabled = false;
      btnStudyLive.disabled = false;
      if (mode === "full") btnStudyFull.textContent = orig;
      else btnStudyLive.textContent = orig;
    }
  }
  btnStudyFull.addEventListener("click", () => runStudy("full"));
  btnStudyLive.addEventListener("click", () => runStudy("refresh_live"));
  btnCuriosity.addEventListener("click", async () => {
    btnCuriosity.disabled = true;
    btnCuriosity.textContent = "Анализирую и ищу в сети...";
    try {
      const r = await apiFetch(`/api/v2/chats/${cid}/knowledge/curiosity`, { method: "POST" });
      if (r.skipped) toast(`Curiosity: ${r.skipped}`, "warn");
      else toast(`Curiosity: изучено новых тем — ${(r.learned || []).length}`);
      reload();
    } catch (e) {
      toast(e.message, "danger");
      btnCuriosity.disabled = false;
      btnCuriosity.textContent = "Доучить извне (Curiosity)";
    }
  });

  // Editable L3 Domain Passport
  const passInp = el("textarea", {
    class: "inp",
    rows: 2,
    placeholder: "L3-паспорт чата (до 280 симв): кто это, чем занимается чат, ключевые термины, правила модерации...",
    value: (kb.passport && kb.passport.statement) || "",
  });
  passInp.value = (kb.passport && kb.passport.statement) || "";
  const passSaveBtn = el("button", { class: "btn primary sm", text: "Сохранить L3-паспорт" });
  passSaveBtn.addEventListener("click", async () => {
    if (!passInp.value.trim()) return toast("Укажи текст паспорта чата", "warn");
    try {
      const r = await apiFetch(`/api/v2/chats/${cid}/knowledge/passport`, {
        method: "POST",
        body: { statement: passInp.value.trim() },
      });
      toast(`L3-паспорт сохранён (${r.action || "ok"}) и снапшот обновлён`);
      reload();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  // Live Status banner (if present)
  const liveBox = kb.live_status
    ? el("div", { class: "item-row col", style: "border-left:3px solid var(--ok, #4ade80);padding-left:10px" },
        el("div", { class: "row", style: "justify-content:space-between" },
          el("div", { class: "row" },
            el("span", { class: "badge ok", text: "LIVE STATUS" }),
            el("strong", { text: kb.live_status.title || "Живой статус" }),
            el("span", { class: "muted mono", text: fmtAge(kb.live_status.updated_at) }),
          ),
          el("button", {
            class: "btn danger sm",
            text: "Удалить",
            onclick: async () => {
              await apiFetch(`/api/v2/chats/${cid}/knowledge/lore/${encodeURIComponent(kb.live_status.slug)}`, { method: "DELETE" });
              toast("Живой статус удалён");
              reload();
            },
          }),
        ),
        el("div", { style: "margin-top:4px", text: kb.live_status.content }),
      )
    : el("div", { class: "muted", text: "Живая сводка (цены/техработы/свежие события) пока не создана — нажми «Обновить живой статус»." });

  // Inline Lore Editor + Tabbed Lists (Curated Chat / Auto-Learned / Global Culture)
  const lSlug = el("input", { class: "inp mono", placeholder: "slug (пусто = авто)" });
  const lTitle = el("input", { class: "inp", placeholder: "Заголовок статьи лора..." });
  const lAliases = el("input", { class: "inp", placeholder: "Алиасы / термины через запятую (включая 2-букв: NW, FW, 7D)..." });
  const lScope = el("select", { class: "sel" },
    el("option", { value: "chat", text: `Только этот чат (chat_${cid})` }),
    el("option", { value: "global", text: "Глобальная ТГ-культура (global)" }),
  );
  const lContent = el("textarea", { class: "inp", rows: 3, placeholder: "Плотная инсайдерская выжимка (без воды и морализаторства)..." });
  const lSaveBtn = el("button", { class: "btn primary sm", text: "Сохранить статью в KB" });
  lSaveBtn.addEventListener("click", async () => {
    if (!lTitle.value.trim() || !lContent.value.trim()) return toast("Нужны заголовок и содержание", "warn");
    try {
      const r = await apiFetch(`/api/v2/chats/${cid}/knowledge/lore`, {
        method: "POST",
        body: {
          slug: lSlug.value.trim(),
          title: lTitle.value.trim(),
          aliases: lAliases.value.trim(),
          content: lContent.value.trim(),
          scope: lScope.value,
        },
      });
      toast(`Сохранено в KB и проиндексировано (${r.slug})`);
      reload();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  let activeTab = "curated";
  const tabBar = el("div", { class: "row", style: "gap:6px;flex-wrap:wrap" });
  const listWrap = el("div", { class: "item-list" });
  const tabs = [
    { key: "curated", label: `Локальный лор (${(kb.chat_curated_lore || []).length})`, badge: "CURATED", cls: "accent", items: kb.chat_curated_lore || [] },
    { key: "auto", label: `Авто-выученное (${(kb.chat_auto_lore || []).length})`, badge: "AUTO", cls: "warn", items: kb.chat_auto_lore || [] },
    { key: "global", label: `Глобальная ТГ-культура (${(kb.global_culture_lore || []).length})`, badge: "GLOBAL", cls: "ok", items: kb.global_culture_lore || [] },
  ];

  function renderKbTab() {
    tabBar.innerHTML = "";
    listWrap.innerHTML = "";
    for (const t of tabs) {
      const b = el("button", {
        class: `btn sm${activeTab === t.key ? " primary" : ""}`,
        text: t.label,
        onclick: () => { activeTab = t.key; renderKbTab(); },
      });
      tabBar.appendChild(b);
    }
    const cur = tabs.find((x) => x.key === activeTab) || tabs[0];
    if (!cur.items.length) {
      listWrap.appendChild(el("div", { class: "muted", text: "В этом разделе пока нет записей." }));
      return;
    }
    for (const r of cur.items) {
      listWrap.appendChild(
        el("div", { class: "item-row col" },
          el("div", { class: "row", style: "justify-content:space-between;gap:8px" },
            el("div", { class: "row", style: "flex-wrap:wrap;gap:6px" },
              el("span", { class: `badge ${cur.cls}`, text: cur.badge }),
              el("strong", { text: r.title || r.slug }),
              el("span", { class: "muted mono", text: r.slug }),
            ),
            el("div", { class: "row", style: "gap:6px" },
              el("button", {
                class: "btn sm",
                text: "Править",
                onclick: () => {
                  lSlug.value = r.slug || "";
                  lTitle.value = r.title || "";
                  lAliases.value = r.aliases || "";
                  lScope.value = (r.scope === "global" || !r.scope) ? "global" : "chat";
                  lContent.value = r.content || "";
                  lTitle.focus();
                },
              }),
              el("button", {
                class: "btn danger sm",
                text: "Удалить",
                onclick: async () => {
                  try {
                    await apiFetch(`/api/v2/chats/${cid}/knowledge/lore/${encodeURIComponent(r.slug)}`, { method: "DELETE" });
                    toast(`Удалено: ${r.slug}`);
                    reload();
                  } catch (e) {
                    toast(e.message, "danger");
                  }
                },
              }),
            ),
          ),
          r.aliases ? el("div", { class: "muted mono", style: "font-size:11px;margin-top:2px", text: `ключи: ${r.aliases}` }) : null,
          el("div", { style: "margin-top:4px", text: r.content }),
        ),
      );
    }
  }
  renderKbTab();

  return el("div", { class: "card col", style: "gap:10px" },
    el("div", { class: "card-head", style: "flex-wrap:wrap;gap:8px" },
      el("div", {},
        el("h2", { class: "card-title", text: "База знаний чата (KB 2.0 · Гибридный поиск + Авто-изучение)" }),
        el("div", { class: "muted mono", style: "font-size:12px", text: srcLine }),
        el("div", { class: "muted mono", style: "font-size:11px", text: curLine }),
      ),
      el("div", { class: "row", style: "gap:6px;flex-wrap:wrap" }, btnStudyFull, btnStudyLive, btnCuriosity),
    ),
    el("div", { class: "col", style: "gap:6px" },
      el("div", { class: "row", style: "justify-content:space-between" },
        el("strong", { text: "L3-паспорт чата (всегда в KV-кэше с 1-го сообщения)" }),
        passSaveBtn,
      ),
      passInp,
    ),
    liveBox,
    tabBar,
    listWrap,
    el("details", {},
      el("summary", { class: "muted", style: "cursor:pointer;font-weight:600", text: "+ Добавить / отредактировать статью в Базе знаний (сразу индексируется в FTS5 + вектора)" }),
      el("div", { class: "col", style: "gap:8px;margin-top:8px" },
        el("div", { class: "grid-2" }, lTitle, lScope),
        el("div", { class: "grid-2" }, lAliases, lSlug),
        lContent,
        el("div", { class: "row" }, lSaveBtn),
      ),
    ),
  );
}

export async function renderWorld(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  if (!cid) {
    root.appendChild(el("div", { class: "card muted", text: "Сначала выбери чат слева." }));
    return;
  }

  const [data, kb] = await Promise.all([
    apiFetch(`/api/v2/chats/${cid}/world`, { abortKey: "world_load" }),
    apiFetch(`/api/v2/chats/${cid}/knowledge`, { abortKey: "world_kb_load" }),
  ]);
  const reload = () => renderWorld(root, state);

  // --- 0. Chat Knowledge Base 2.0 Cockpit ---
  root.appendChild(buildKnowledgeBaseCard(cid, kb, reload));

  // --- 1. Cache-Stable Snapshot Banner ---
  const snap = data.snapshot;
  const pubBtn = el("button", { class: "btn primary sm", text: "Опубликовать снапшот кэша" });
  pubBtn.addEventListener("click", async () => {
    try {
      const r = await apiFetch(`/api/v2/chats/${cid}/culture/publish`, { method: "POST" });
      toast(`Снапшот опубликован · hash=${r.content_hash || "—"}`);
      reload();
    } catch (e) {
      toast(e.message, "danger");
    }
  });
  const snapCard = el("div", { class: "card col", style: "gap:8px" },
    el("div", { class: "card-head" },
      el("div", {},
        el("h2", { class: "card-title", text: "Cache-Stable World Snapshot (идёт в KV-prefix)" }),
        el("div", {
          class: "muted mono",
          text: snap
            ? `hash=${snap.content_hash} · items=${(snap.included_ids || []).length} · published=${new Date(((snap.published_at || snap.updated_at || 0)) * 1000).toLocaleString("ru-RU")}`
            : "Снапшот ещё не публиковался",
        }),
      ),
      pubBtn,
    ),
    el("div", { class: "code-box", text: (snap && (snap.world_text || snap.rendered_block)) || "(пусто)" }),
  );
  root.appendChild(snapCard);

  // --- 2. L3 Culture + L2 Situations ---
  const cultStmt = el("input", { class: "inp", placeholder: "Новая традиция / локальный мем / правило чата..." });
  const cultCues = el("input", { class: "inp", placeholder: "Ключевые слова через запятую..." });
  const { row: cultPinRow, input: cultPin } = makeSwitchRow("Pin", false, { compact: true });
  const cultBtn = el("button", { class: "btn primary sm", text: "Добавить в L3" });
  cultBtn.addEventListener("click", async () => {
    if (!cultStmt.value.trim()) return toast("Укажи текст нормы/традиции", "warn");
    try {
      await apiFetch(`/api/v2/chats/${cid}/culture`, {
        method: "POST",
        body: {
          statement: cultStmt.value.trim(),
          cues: cultCues.value.split(",").map((s) => s.trim()).filter(Boolean),
          pinned: Boolean(cultPin.checked),
        },
      });
      toast("Добавлено в L3 Culture & снапшот обновлён");
      reload();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const cultList = el("div", { class: "item-list" });
  for (const c of data.culture || []) {
    cultList.appendChild(
      el("div", { class: "item-row row", style: "justify-content:space-between" },
        el("div", { class: "col", style: "flex:1" },
          el("div", { class: "row" },
            el("span", { class: "badge mono", text: `#${c.id}` }),
            c.pinned ? el("span", { class: "badge warn", text: "PINNED" }) : null,
          ),
          el("div", { text: c.statement }),
        ),
        el("button", {
          class: "btn danger sm",
          text: "Archive",
          onclick: async () => {
            try {
              await apiFetch(`/api/v2/memory/${c.id}/changes`, {
                method: "POST",
                body: { op: "archive", expected_version: Number(c.version_num || 1), reason: "world_ui" },
              });
              toast("Архивировано");
              reload();
            } catch (e) {
              toast(e.message, "danger");
            }
          },
        }),
      ),
    );
  }
  if (!(data.culture || []).length) cultList.appendChild(el("div", { class: "muted", text: "Пока нет записей L3 Culture." }));

  const sitTitle = el("input", { class: "inp", placeholder: "Заголовок ситуации..." });
  const sitStmt = el("input", { class: "inp", placeholder: "Суть развивающейся ситуации..." });
  const sitCues = el("input", { class: "inp", placeholder: "Ключевые слова через запятую..." });
  const sitBtn = el("button", { class: "btn primary sm", text: "Создать ситуацию L2" });
  sitBtn.addEventListener("click", async () => {
    if (!sitTitle.value.trim() || !sitStmt.value.trim()) return toast("Укажи заголовок и описание", "warn");
    try {
      await apiFetch(`/api/v2/chats/${cid}/situations`, {
        method: "POST",
        body: {
          title: sitTitle.value.trim(),
          statement: sitStmt.value.trim(),
          cues: sitCues.value.split(",").map((s) => s.trim()).filter(Boolean),
        },
      });
      toast("Ситуация создана");
      reload();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const sitList = el("div", { class: "item-list" });
  for (const s of data.situations || []) {
    const heat = Math.max(0, Math.min(1, Number(s.heat ?? 0)));
    sitList.appendChild(
      el("div", { class: "item-row col" },
        el("div", { class: "row", style: "justify-content:space-between" },
          el("div", { class: "row" },
            el("strong", { text: s.title || `#${s.id}` }),
            stageBadge(s.stage),
            el("span", { class: "mono muted", text: `heat=${heat.toFixed(2)}` }),
          ),
          el("button", {
            class: "btn danger sm",
            text: "Archive",
            onclick: async () => {
              try {
                await apiFetch(`/api/v2/memory/${s.id}/changes`, {
                  method: "POST",
                  body: { op: "archive", expected_version: Number(s.version_num || 1), reason: "world_ui" },
                });
                toast("Ситуация архивирована");
                reload();
              } catch (e) {
                toast(e.message, "danger");
              }
            },
          }),
        ),
        el("div", { class: "heat-bar" }, el("div", { class: "heat-fill", style: `width:${Math.round(heat * 100)}%` })),
        el("div", { text: s.statement }),
      ),
    );
  }
  if (!(data.situations || []).length) sitList.appendChild(el("div", { class: "muted", text: "Активных ситуаций L2 пока нет." }));

  root.appendChild(
    el("div", { class: "grid-2" },
      el("div", { class: "card col", style: "gap:10px" },
        el("h3", { class: "card-title", text: `L3 Культура чата (${(data.culture || []).length})` }),
        cultStmt,
        el("div", { class: "row" },
          el("div", { style: "flex:1" }, cultCues),
          cultPinRow,
          cultBtn,
        ),
        cultList,
      ),
      el("div", { class: "card col", style: "gap:10px" },
        el("h3", { class: "card-title", text: `L2 Ситуации (Eq. 3 Heat) (${(data.situations || []).length})` }),
        el("div", { class: "grid-2" }, sitTitle, sitCues),
        el("div", { class: "row" }, el("div", { style: "flex:1" }, sitStmt), sitBtn),
        sitList,
      ),
    ),
  );

  // --- 3. Visual Entities Registry (Ref Engine 2.0) ---
  const veSlug = el("input", { class: "inp", placeholder: "slug (напр. zaya, gemma, mistral)" });
  const veName = el("input", { class: "inp", placeholder: "Имя персонажа / сущности" });
  const veAliases = el("input", { class: "inp", placeholder: "Алиасы (через запятую)" });
  const veNs = el("select", { class: "sel" },
    el("option", { value: "community_oc", text: "community_oc (OC чата / сообщества)" }),
    el("option", { value: "public_canon", text: "public_canon (канон фандома — сверка с вебом)" }),
    el("option", { value: "real_person", text: "real_person (реальный человек / участник)" }),
  );
  const veAnchors = el("input", { class: "inp mono", placeholder: "anchor_media_ids (напр. 101, 205)" });
  const veMust = el("input", { class: "inp", placeholder: "must_have (обязательные визуальные признаки)" });
  const veNot = el("input", { class: "inp", placeholder: "not_to_confuse_with (с кем НЕ путать)" });
  const veUrl = el("input", { class: "inp", placeholder: "canon_source_url (опционально)" });
  const veBtn = el("button", { class: "btn primary sm", text: "Сохранить Visual Entity" });
  veBtn.addEventListener("click", async () => {
    if (!veSlug.value.trim() || !veName.value.trim()) return toast("Нужны slug и имя", "warn");
    const ids = veAnchors.value.split(",").map((x) => Number(x.trim())).filter((n) => Number.isFinite(n) && n > 0);
    try {
      await apiFetch(`/api/v2/chats/${cid}/visual-entities`, {
        method: "POST",
        body: {
          slug: veSlug.value.trim(),
          name: veName.value.trim(),
          aliases: veAliases.value.trim(),
          namespace: veNs.value,
          anchor_media_ids: ids,
          must_have: veMust.value.trim(),
          not_to_confuse_with: veNot.value.trim(),
          canon_source_url: veUrl.value.trim(),
        },
      });
      toast("Visual Entity сохранена");
      reload();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const veList = el("div", { class: "item-list" });
  for (const v of data.visual_entities || []) {
    const nsCls = v.namespace === "public_canon" ? "accent" : v.namespace === "real_person" ? "warn" : "ok";
    veList.appendChild(
      el("div", { class: "item-row" },
        el("div", { class: "row", style: "justify-content:space-between" },
          el("div", { class: "row" },
            el("strong", { text: `${v.name} (${v.slug})` }),
            el("span", { class: `badge ${nsCls}`, text: v.namespace }),
            v.aliases ? el("span", { class: "muted", text: `aliases: ${v.aliases}` }) : null,
          ),
          el("div", { class: "row" },
            el("button", {
              class: "btn sm",
              text: "В форму",
              onclick: () => {
                veSlug.value = v.slug || "";
                veName.value = v.name || "";
                veAliases.value = v.aliases || "";
                veNs.value = v.namespace || "community_oc";
                veAnchors.value = (v.anchor_media_ids || []).join(", ");
                veMust.value = v.must_have || "";
                veNot.value = v.not_to_confuse_with || "";
                veUrl.value = v.canon_source_url || "";
              },
            }),
            el("button", {
              class: "btn danger sm",
              text: "Удалить",
              onclick: async () => {
                try {
                  await apiFetch(`/api/v2/chats/${cid}/visual-entities/${encodeURIComponent(v.slug)}`, { method: "DELETE" });
                  toast("Удалено");
                  reload();
                } catch (e) {
                  toast(e.message, "danger");
                }
              },
            }),
          ),
        ),
        el("div", { class: "muted", style: "margin-top:4px", text: `anchors: [${(v.anchor_media_ids || []).join(", ")}] · must_have: ${v.must_have || "—"} · NOT: ${v.not_to_confuse_with || "—"}` }),
      ),
    );
  }
  if (!(data.visual_entities || []).length) {
    veList.appendChild(el("div", { class: "muted", text: "Карточек Visual Entities пока нет — добавь эталоны OC или канона для Ref Engine 2.0." }));
  }

  root.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("div", { class: "card-head" },
        el("h3", { class: "card-title", text: `Visual Entities Registry — Ref Engine 2.0 (${(data.visual_entities || []).length})` }),
        veBtn,
      ),
      el("div", { class: "grid-4" }, veSlug, veName, veAliases, veNs),
      el("div", { class: "grid-4" }, veAnchors, veMust, veNot, veUrl),
      veList,
    ),
  );
}
