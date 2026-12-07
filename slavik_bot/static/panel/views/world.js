/** Screen 3: Chat World (L3 Culture, L2 Situations with Eq. 3 Heat, Snapshot Publish & Visual Entities Ref Engine 2.0). */
import { apiFetch, el, makeSwitchRow, toast } from "../api.js?v=109";

function stageBadge(stage) {
  const s = String(stage || "active");
  const cls = s === "active" ? "ok" : s === "cooling" ? "warn" : "";
  return el("span", { class: `badge ${cls}`, text: s });
}

export async function renderWorld(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  if (!cid) {
    root.appendChild(el("div", { class: "card muted", text: "Сначала выбери чат слева." }));
    return;
  }

  const data = await apiFetch(`/api/v2/chats/${cid}/world`, { abortKey: "world_load" });
  const reload = () => renderWorld(root, state);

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
