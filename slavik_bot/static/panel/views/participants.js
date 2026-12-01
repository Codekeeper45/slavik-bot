/** Screen 2: Participants 360° (Aliases, Portrait, Eq. 4 Facts, Optimistic Concurrency, forget_me). */
import { apiFetch, el, toast } from "../api.js";

const TIER_LABELS = {
  0: "T0 Inferred/Joke",
  1: "T1 Peer Assertion",
  2: "T2 Auth Self",
  3: "T3 Explicit Self",
  4: "T4 Admin Policy",
};

export async function renderParticipants(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  if (!cid) {
    root.appendChild(el("div", { class: "card muted", text: "Сначала выбери чат слева." }));
    return;
  }

  let selectedUid = state.selectedUid || 0;
  const searchInp = el("input", { class: "inp", placeholder: "Поиск по имени, @username, user_id..." });
  const directUidInp = el("input", { class: "inp tabular", placeholder: "Открыть user_id..." });
  const openUidBtn = el("button", { class: "btn sm", text: "Открыть" });
  const listHost = el("div", { class: "item-list", style: "max-height:620px; overflow:auto" });
  const detailHost = el("div", { class: "col", style: "gap:14px" });

  async function loadPeopleList(q = "") {
    listHost.innerHTML = "";
    listHost.appendChild(el("div", { class: "muted", text: "Загрузка списка..." }));
    try {
      const res = await apiFetch(`/api/v2/chats/${cid}/people?q=${encodeURIComponent(q)}`, { abortKey: "ppl_list" });
      const people = res.people || [];
      listHost.innerHTML = "";
      if (!people.length) {
        listHost.appendChild(el("div", { class: "muted", text: "Участников в памяти этого чата пока нет — они появляются автоматически по ходу общения (или введи user_id вручную)." }));
        return;
      }
      if (!selectedUid && people.length) {
        selectedUid = people[0].user_id;
        state.selectedUid = selectedUid;
        loadPerson360(selectedUid);
      }
      for (const p of people) {
        const isSel = Number(p.user_id) === Number(selectedUid);
        const item = el("div", {
          class: "item-row",
          style: `cursor:pointer; ${isSel ? "border-color: var(--accent);" : ""}`,
          onclick: () => {
            selectedUid = Number(p.user_id);
            state.selectedUid = selectedUid;
            loadPeopleList(searchInp.value.trim());
            loadPerson360(selectedUid);
          },
        },
          el("div", { class: "row", style: "justify-content:space-between" },
            el("strong", { text: p.display_name || (p.username ? `@${p.username}` : `user_${p.user_id}`) }),
            el("span", { class: "badge mono", text: `${p.fact_count || 0} facts` }),
          ),
          el("div", { class: "muted mono", text: `id:${p.user_id}${p.username ? ` · @${p.username}` : ""} · R:${p.respect} T:${p.trust} F:${p.friction}` }),
          p.portrait ? el("div", { class: "muted", style: "margin-top:4px", text: String(p.portrait).slice(0, 96) }) : null,
        );
        listHost.appendChild(item);
      }
    } catch (e) {
      if (e.name !== "AbortError") listHost.appendChild(el("div", { class: "err-text", text: e.message }));
    }
  }

  async function loadPerson360(uid) {
    detailHost.innerHTML = "";
    if (!uid) {
      detailHost.appendChild(el("div", { class: "card muted", text: "Выбери участника слева." }));
      return;
    }
    detailHost.appendChild(el("div", { class: "card muted", text: `Загрузка карточки user_id=${uid}...` }));
    try {
      const data = await apiFetch(`/api/v2/chats/${cid}/people/${uid}`, { abortKey: "ppl_360" });
      renderPersonCard(detailHost, cid, data, () => loadPerson360(uid), () => loadPeopleList(searchInp.value.trim()));
    } catch (e) {
      if (e.name !== "AbortError") {
        detailHost.innerHTML = "";
        detailHost.appendChild(el("div", { class: "card err-text", text: e.message }));
      }
    }
  }

  let searchTimer = null;
  searchInp.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadPeopleList(searchInp.value.trim()), 180);
  });
  openUidBtn.addEventListener("click", () => {
    const uid = Number(directUidInp.value.trim());
    if (!uid) return toast("Укажи числовой user_id", "warn");
    selectedUid = uid;
    state.selectedUid = uid;
    loadPerson360(uid);
  });

  const layout = el("div", { style: "display:grid; grid-template-columns: 320px minmax(0,1fr); gap:16px" },
    el("div", { class: "card col", style: "gap:10px; align-self:start" },
      el("h2", { class: "card-title", text: "Участники чата" }),
      searchInp,
      el("div", { class: "row" },
        el("div", { style: "flex:1" }, directUidInp),
        openUidBtn,
      ),
      listHost,
    ),
    detailHost,
  );
  root.appendChild(layout);

  await loadPeopleList("");
  if (selectedUid) await loadPerson360(selectedUid);
}

function renderPersonCard(host, cid, data, reloadSelf, reloadList) {
  host.innerHTML = "";
  const uid = data.user_id;
  const port = data.portrait || {};
  const aliases = data.aliases || [];
  const facts = data.facts || [];
  const sits = data.situations || [];
  const ep = data.epochs || { global: 0, chat: 0 };

  // Header + forget_me
  const forgetChatBtn = el("button", { class: "btn danger sm", text: "Forget в этом чате" });
  const forgetAllBtn = el("button", { class: "btn danger sm", text: "Forget везде" });
  const receiptBox = el("div", { class: "code-box hidden", style: "margin-top:8px" });

  async function doForget(allChats) {
    const label = allChats ? `ВО ВСЕХ ЧАТАХ` : `в чате ${cid}`;
    if (!window.confirm(`Точно стереть и поставить erasure fence для user_id=${uid} ${label}?`)) return;
    try {
      const res = await apiFetch(`/api/v2/chats/${cid}/people/${uid}/forget`, {
        method: "POST",
        body: { all_chats: allChats },
      });
      toast(`forget_me выполнен (all_chats=${allChats})`, "ok");
      receiptBox.classList.remove("hidden");
      receiptBox.textContent = JSON.stringify(res.receipt || res, null, 2);
      reloadList();
    } catch (e) {
      toast(e.message, "danger");
    }
  }
  forgetChatBtn.addEventListener("click", () => doForget(false));
  forgetAllBtn.addEventListener("click", () => doForget(true));

  host.appendChild(
    el("div", { class: "card" },
      el("div", { class: "card-head" },
        el("div", {},
          el("h2", { class: "card-title", text: `${port.display_name || `user_${uid}`} ${port.username ? `(@${port.username})` : ""}` }),
          el("div", { class: "muted mono", text: `user_id=${uid} · global_epoch=${ep.global} · chat_epoch=${ep.chat}` }),
        ),
        el("div", { class: "row" }, forgetChatBtn, forgetAllBtn),
      ),
      receiptBox,
    ),
  );

  // Aliases
  const aliasInp = el("input", { class: "inp", placeholder: "Новый псевдоним / никнейм..." });
  const aliasBtn = el("button", { class: "btn sm", text: "Добавить алиас" });
  aliasBtn.addEventListener("click", async () => {
    const val = aliasInp.value.trim();
    if (!val) return;
    try {
      await apiFetch(`/api/v2/chats/${cid}/people/${uid}/aliases`, { method: "POST", body: { alias: val } });
      toast("Алиас добавлен");
      reloadSelf();
    } catch (e) {
      toast(e.message, "danger");
    }
  });
  host.appendChild(
    el("div", { class: "card" },
      el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Алиасы и резолв имён (${aliases.length})` }),
      el("div", { class: "row", style: "margin-bottom:10px" },
        aliases.length
          ? aliases.map((a) => el("span", { class: "badge accent", text: `${a.display || a.alias_norm}` }))
          : el("span", { class: "muted", text: "Алиасов пока нет" }),
      ),
      el("div", { class: "row" },
        el("div", { style: "flex:1" }, aliasInp),
        aliasBtn,
      ),
    ),
  );

  // Portrait Editor
  const dnInp = el("input", { class: "inp", value: port.display_name || "" });
  const unInp = el("input", { class: "inp", value: port.username || "" });
  const ptTa = el("textarea", { class: "ta" }, port.statement || "");
  ptTa.value = port.statement || "";
  const dsInp = el("input", { class: "inp", value: port.debate_style || "" });
  const dynInp = el("input", { class: "inp", value: port.dynamic_note || "" });
  const rInp = el("input", { class: "inp tabular", type: "number", min: "-10", max: "10", value: String(port.respect ?? 0) });
  const tInp = el("input", { class: "inp tabular", type: "number", min: "-10", max: "10", value: String(port.trust ?? 0) });
  const fInp = el("input", { class: "inp tabular", type: "number", min: "0", max: "10", value: String(port.friction ?? 0) });
  const savePortBtn = el("button", { class: "btn primary sm", text: "Сохранить портрет (Admin Policy T4)" });
  savePortBtn.addEventListener("click", async () => {
    try {
      await apiFetch(`/api/v2/chats/${cid}/people/${uid}/portrait`, {
        method: "PATCH",
        body: {
          display_name: dnInp.value.trim(),
          username: unInp.value.trim().replace(/^@/, ""),
          portrait: ptTa.value.trim(),
          debate_style: dsInp.value.trim(),
          dynamic_note: dynInp.value.trim(),
          respect: Number(rInp.value || 0),
          trust: Number(tInp.value || 0),
          friction: Number(fInp.value || 0),
        },
      });
      toast("Портрет сохранён");
      reloadSelf();
      reloadList();
    } catch (e) {
      toast(e.message, "danger");
    }
  });
  host.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("div", { class: "card-head" },
        el("h3", { class: "card-title", text: "Портрет и отношения (L3)" }),
        savePortBtn,
      ),
      el("div", { class: "grid-2" },
        el("div", {}, el("label", { class: "lbl", text: "Display Name" }), dnInp),
        el("div", {}, el("label", { class: "lbl", text: "Username (без @)" }), unInp),
      ),
      el("div", {}, el("label", { class: "lbl", text: "Портрет участника" }), ptTa),
      el("div", { class: "grid-2" },
        el("div", {}, el("label", { class: "lbl", text: "Стиль спора" }), dsInp),
        el("div", {}, el("label", { class: "lbl", text: "Динамика со Славиком" }), dynInp),
      ),
      el("div", { class: "grid-3" },
        el("div", {}, el("label", { class: "lbl", text: "Respect (-10..10)" }), rInp),
        el("div", {}, el("label", { class: "lbl", text: "Trust (-10..10)" }), tInp),
        el("div", {}, el("label", { class: "lbl", text: "Friction (0..10)" }), fInp),
      ),
    ),
  );

  // Add Fact + Facts List
  const fStmt = el("input", { class: "inp", placeholder: "Новый факт об участнике..." });
  const fSlot = el("input", { class: "inp", placeholder: "slot_key (напр. city, job, pet — опционально)" });
  const fCues = el("input", { class: "inp", placeholder: "cues через запятую..." });
  const fTier = el("select", { class: "sel" },
    ...Object.entries(TIER_LABELS).map(([k, lbl]) => {
      const o = el("option", { value: k, text: lbl });
      if (k === "4") o.selected = true;
      return o;
    }),
  );
  const fPin = el("input", { type: "checkbox" });
  const fLocal = el("input", { type: "checkbox" });
  const addFactBtn = el("button", { class: "btn primary sm", text: "Добавить факт" });
  addFactBtn.addEventListener("click", async () => {
    if (!fStmt.value.trim()) return toast("Укажи текст факта", "warn");
    try {
      await apiFetch(`/api/v2/chats/${cid}/people/${uid}/facts`, {
        method: "POST",
        body: {
          statement: fStmt.value.trim(),
          slot_key: fSlot.value.trim(),
          cues: fCues.value.split(",").map((s) => s.trim()).filter(Boolean),
          authority_tier: Number(fTier.value),
          pinned: Boolean(fPin.checked),
          share_scope: fLocal.checked ? "local" : "federated",
        },
      });
      toast("Факт сохранён");
      reloadSelf();
      reloadList();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const factsList = el("div", { class: "item-list" });
  if (!facts.length) {
    factsList.appendChild(el("div", { class: "muted", text: "Атомарных фактов (L1) пока нет." }));
  } else {
    for (const f of facts) {
      const statusCls = f.status === "active" ? "ok" : f.status === "shadow" ? "warn" : "";
      const evChips = (f.evidence || []).map((ev) =>
        el("span", { class: "badge mono", text: `#msg:${ev.msg_id || 0} (${ev.polarity || "+"})` }),
      );
      async function mutate(op, extra = {}) {
        try {
          await apiFetch(`/api/v2/memory/${f.id}/changes`, {
            method: "POST",
            body: { op, expected_version: Number(f.version_num || 1), ...extra },
          });
          toast(`Операция ${op} выполнена (#${f.id})`);
          reloadSelf();
        } catch (e) {
          if (e.status === 409) {
            toast("409 Conflict (stale_ref): запись изменилась — обновляю карточку", "warn");
            reloadSelf();
          } else {
            toast(e.message, "danger");
          }
        }
      }
      const pinBtn = el("button", {
        class: "btn sm",
        text: f.pinned ? "Unpin" : "Pin",
        onclick: () => mutate(f.pinned ? "unpin" : "pin"),
      });
      const supBtn = el("button", {
        class: "btn sm",
        text: "Supersede",
        onclick: () => {
          const next = window.prompt("Новая формулировка факта:", f.statement || "");
          if (next && next.trim()) mutate("supersede", { statement: next.trim(), reason: "panel_edit" });
        },
      });
      const arcBtn = el("button", {
        class: "btn danger sm",
        text: "Archive",
        onclick: () => mutate("archive", { reason: "panel_archive" }),
      });

      factsList.appendChild(
        el("div", { class: "item-row col" },
          el("div", { class: "row", style: "justify-content:space-between" },
            el("div", { class: "row" },
              el("span", { class: `badge ${statusCls}`, text: f.status }),
              el("span", { class: "badge accent mono", text: `v${f.version_num || 1} · ${TIER_LABELS[f.authority_tier] || `T${f.authority_tier}`}` }),
              f.slot_key ? el("span", { class: "badge mono", text: `slot:${f.slot_key}` }) : null,
              f.share_scope === "local" ? el("span", { class: "badge danger", text: "LOCAL ONLY" }) : null,
              f.pinned ? el("span", { class: "badge warn", text: "PINNED" }) : null,
            ),
            el("div", { class: "row" }, pinBtn, supBtn, arcBtn),
          ),
          el("div", { text: f.statement }),
          evChips.length ? el("div", { class: "row" }, ...evChips) : null,
        ),
      );
    }
  }

  host.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("h3", { class: "card-title", text: `Атомарные факты L1 (${facts.length})` }),
      el("div", { class: "grid-2" }, fStmt, fSlot),
      el("div", { class: "row" },
        el("div", { style: "flex:1" }, fCues),
        el("div", { style: "width:180px" }, fTier),
        el("label", { class: "row muted", style: "cursor:pointer" }, fPin, "Pin"),
        el("label", { class: "row muted", style: "cursor:pointer" }, fLocal, "Только локально"),
        addFactBtn,
      ),
      factsList,
    ),
  );

  // Situations
  if (sits.length) {
    host.appendChild(
      el("div", { class: "card" },
        el("h3", { class: "card-title", style: "margin-bottom:8px", text: `Связанные ситуации L2 (${sits.length})` }),
        el("div", { class: "item-list" },
          sits.map((s) =>
            el("div", { class: "item-row" },
              el("div", { class: "row" },
                el("strong", { text: s.title || `#${s.id}` }),
                el("span", { class: "badge accent", text: `${s.stage} · heat=${Number(s.heat || 0).toFixed(2)}` }),
              ),
              el("div", { class: "muted", text: s.statement || "" }),
            ),
          ),
        ),
      ),
    );
  }
}
