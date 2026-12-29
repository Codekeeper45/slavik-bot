/** Screen 2: Participants 360° (Aliases, Portrait, Eq. 4 Facts, Optimistic Concurrency, forget_me). */
import { apiFetch, el, makeNumRow, makeSwitchRow, openModalConfirm, openModalPrompt, toast } from "../api.js?v=355";

const REL_KIND_LABELS = {
  moment: "Момент",
  joke: "Шутка / мем",
  debate: "Спор",
  help: "Помощь",
  conflict: "Конфликт",
  milestone: "Веха",
};

const TIER_LABELS = {
  0: "Догадка или шутка",
  1: "Со слов других",
  2: "Сказал о себе",
  3: "Просил запомнить",
  4: "Записал Embro",
};

export async function renderParticipants(root, state) {
  root.innerHTML = "";
  const cid = state.chatId;
  if (!cid) {
    root.appendChild(el("div", { class: "card muted", text: "Сначала выбери чат слева." }));
    return;
  }

  let selectedUid = state.selectedUid || 0;
  const searchInp = el("input", { class: "inp", placeholder: "Имя или @username" });
  const directUidInp = el("input", { class: "inp tabular", placeholder: "ID участника" });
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
        listHost.appendChild(el("div", { class: "muted", text: "Участников пока нет. Они появятся по ходу общения." }));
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
          class: isSel ? "item-row active" : "item-row",
          style: "cursor:pointer",
          onclick: () => {
            selectedUid = Number(p.user_id);
            state.selectedUid = selectedUid;
            loadPeopleList(searchInp.value.trim());
            loadPerson360(selectedUid);
          },
        },
          el("div", { class: "row", style: "justify-content:space-between" },
            el("strong", { text: p.display_name || (p.username ? `@${p.username}` : `user_${p.user_id}`) }),
            el("div", { class: "row", style: "gap:5px" },
              p.stage_label ? el("span", { class: "badge accent", text: p.stage_label }) : null,
              el("span", { class: "badge mono", text: `фактов: ${p.fact_count || 0}` }),
            ),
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
    detailHost.appendChild(el("div", { class: "card muted", text: `Загружаю карточку…` }));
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
    if (!uid) return toast("Нужен числовой ID", "warn");
    selectedUid = uid;
    state.selectedUid = uid;
    loadPerson360(uid);
  });

  const layout = el("div", { class: "split" },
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
  const relEvents = data.relationship_events || [];
  const relStageLbl = data.relationship_stage_label || "";
  const ep = data.epochs || { global: 0, chat: 0 };

  // Header + forget_me
  const forgetChatBtn = el("button", { class: "btn danger sm", text: "Забыть в этом чате" });
  const forgetAllBtn = el("button", { class: "btn danger sm", text: "Забыть везде" });
  const receiptBox = el("div", { class: "code-box hidden", style: "margin-top:8px" });

  async function doForget(allChats) {
    const label = allChats ? `ВО ВСЕХ ЧАТАХ` : `в чате ${cid}`;
    const ok = await openModalConfirm({
      title: "Стереть память об участнике?",
      message: `Славик забудет этого человека ${label}, включая историю отношений. Вернуть память не получится.`,
      confirmText: "Стереть",
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await apiFetch(`/api/v2/chats/${cid}/people/${uid}/forget`, {
        method: "POST",
        body: { all_chats: allChats },
      });
      toast(allChats ? "Забыл во всех чатах" : "Забыл в этом чате", "ok");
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
          el("div", { class: "row", style: "gap:8px; align-items:center" },
            el("h2", { class: "card-title", style: "margin:0", text: `${port.display_name || `user_${uid}`} ${port.username ? `(@${port.username})` : ""}` }),
            relStageLbl ? el("span", { class: "badge ok", text: relStageLbl }) : null,
          ),
          el("div", { class: "muted mono", style: "margin-top:4px", text: `ID ${uid} · событий в отношениях: ${relEvents.length}` }),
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
  const { row: rRow, input: rInp } = makeNumRow("Respect", { value: port.respect ?? 0, min: -10, max: 10, step: 1, hint: "-10..10" });
  const { row: tRow, input: tInp } = makeNumRow("Trust", { value: port.trust ?? 0, min: -10, max: 10, step: 1, hint: "-10..10" });
  const { row: fRow, input: fInp } = makeNumRow("Friction", { value: port.friction ?? 0, min: 0, max: 10, step: 1, hint: "0..10" });
  const savePortBtn = el("button", { class: "btn primary sm", text: "Сохранить портрет" });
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
        el("div", {}, el("label", { class: "lbl", text: "Имя" }), dnInp),
        el("div", {}, el("label", { class: "lbl", text: "Username без @" }), unInp),
      ),
      el("div", {}, el("label", { class: "lbl", text: "Портрет участника" }), ptTa),
      el("div", { class: "grid-2" },
        el("div", {}, el("label", { class: "lbl", text: "Стиль спора" }), dsInp),
        el("div", {}, el("label", { class: "lbl", text: "Динамика со Славиком" }), dynInp),
      ),
      el("div", { class: "grid-3" }, rRow, tRow, fRow),
    ),
  );

  // Structured Dossier, Boundaries, Owned OCs & Relations (v37.28)
  const dos = data.dossier || {};
  const dSecs = dos.sections || {};
  const dIdent = dSecs.identity || {};
  const dApp = dSecs.appearance || {};
  const dChar = dSecs.character || {};
  const dIntr = dSecs.interests || {};
  const dPrefs = dSecs.preferences || {};
  const dBound = dSecs.boundaries || {};
  const dLore = dSecs.lore || {};
  const dRels = dos.relations || [];
  const dOcs = dos.owned_ocs || [];

  const dosPronInp = el("input", { class: "inp", placeholder: "she/it, он/его...", value: dIdent.pronouns || "" });
  const dosAgeInp = el("input", { class: "inp", placeholder: "возраст / пометка...", value: dIdent.age_note || "" });
  const dosRoleInp = el("input", { class: "inp", placeholder: "роль в чате...", value: dIdent.role || "" });
  const dosAppInp = el("input", { class: "inp", placeholder: "внешность / образ для артов...", value: dApp.summary || "" });
  const dosVibeInp = el("input", { class: "inp", placeholder: "характер, вайб, стиль юмора...", value: dChar.vibe || "" });
  const dosHobInp = el("input", {
    class: "inp",
    placeholder: "интересы / хобби через запятую...",
    value: Array.isArray(dIntr.hobbies) ? dIntr.hobbies.join(", ") : (dIntr.hobbies || ""),
  });
  const dosLoreInp = el("input", { class: "inp", placeholder: "знаковый лор / мемы...", value: dLore.highlights || "" });
  const dosPrefSlavikInp = el("input", {
    class: "inp",
    placeholder: "напр. всегда рисовать Славика парнем...",
    value: dPrefs.slavik_look || "",
  });
  const dosPrefArtInp = el("input", {
    class: "inp",
    placeholder: "любимый стиль артов / палитра...",
    value: dPrefs.art_style || "",
  });
  const dosPrefStyleInp = el("input", {
    class: "inp",
    placeholder: "формат ответов, голос, обращение...",
    value: dPrefs.interaction_style || dPrefs.reply_format || "",
  });
  const dosMinorChk = el("input", { type: "checkbox" });
  dosMinorChk.checked = Boolean(dBound.minor_flag);
  const dosNoShipChk = el("input", { type: "checkbox" });
  dosNoShipChk.checked = Boolean(dBound.no_shipping);
  const dosNoNsfwChk = el("input", { type: "checkbox" });
  dosNoNsfwChk.checked = Boolean(dBound.no_nsfw);
  const dosRulesInp = el("input", {
    class: "inp",
    placeholder: "доп. границы/табу (через запятую)...",
    value: Array.isArray(dBound.rules) ? dBound.rules.join(", ") : (dBound.rules || ""),
  });

  const initialDosState = {
    pronouns: dIdent.pronouns || "",
    age_note: dIdent.age_note || "",
    role: dIdent.role || "",
    appearance_summary: dApp.summary || "",
    vibe: dChar.vibe || "",
    hobbies: Array.isArray(dIntr.hobbies) ? dIntr.hobbies.join(", ") : (dIntr.hobbies || ""),
    slavik_look: dPrefs.slavik_look || "",
    art_style: dPrefs.art_style || "",
    interaction_style: dPrefs.interaction_style || dPrefs.reply_format || "",
    lore_highlights: dLore.highlights || "",
    minor_flag: Boolean(dBound.minor_flag),
    no_shipping: Boolean(dBound.no_shipping),
    no_nsfw: Boolean(dBound.no_nsfw),
    rules: Array.isArray(dBound.rules) ? dBound.rules.join(", ") : (dBound.rules || ""),
  };
  const saveDosBtn = el("button", { class: "btn primary sm", text: "Сохранить анкету" });
  saveDosBtn.addEventListener("click", async () => {
    try {
      const splitList = (s) => String(s || "").split(",").map((x) => x.trim()).filter(Boolean);
      const normList = (s) => JSON.stringify(splitList(s));
      const sections = {};
      const putDiff = (sec, key, curVal, initVal, asList = false, asBool = false) => {
        if (asBool) {
          if (Boolean(curVal) !== Boolean(initVal)) {
            sections[sec] = sections[sec] || {};
            sections[sec][key] = curVal ? true : null;
          }
          return;
        }
        if (asList) {
          if (normList(curVal) !== normList(initVal)) {
            const arr = splitList(curVal);
            sections[sec] = sections[sec] || {};
            sections[sec][key] = arr.length ? arr : null;
          }
          return;
        }
        const cTrim = String(curVal || "").trim();
        const iTrim = String(initVal || "").trim();
        if (cTrim !== iTrim) {
          sections[sec] = sections[sec] || {};
          sections[sec][key] = cTrim || null;
        }
      };
      putDiff("identity", "pronouns", dosPronInp.value, initialDosState.pronouns);
      putDiff("identity", "age_note", dosAgeInp.value, initialDosState.age_note);
      putDiff("identity", "role", dosRoleInp.value, initialDosState.role);
      putDiff("appearance", "summary", dosAppInp.value, initialDosState.appearance_summary);
      putDiff("character", "vibe", dosVibeInp.value, initialDosState.vibe);
      putDiff("interests", "hobbies", dosHobInp.value, initialDosState.hobbies, true);
      putDiff("preferences", "slavik_look", dosPrefSlavikInp.value, initialDosState.slavik_look);
      putDiff("preferences", "art_style", dosPrefArtInp.value, initialDosState.art_style);
      putDiff("preferences", "interaction_style", dosPrefStyleInp.value, initialDosState.interaction_style);
      putDiff("lore", "highlights", dosLoreInp.value, initialDosState.lore_highlights);
      putDiff("boundaries", "minor_flag", dosMinorChk.checked, initialDosState.minor_flag, false, true);
      putDiff("boundaries", "no_shipping", dosNoShipChk.checked, initialDosState.no_shipping, false, true);
      putDiff("boundaries", "no_nsfw", dosNoNsfwChk.checked, initialDosState.no_nsfw, false, true);
      putDiff("boundaries", "rules", dosRulesInp.value, initialDosState.rules, true);
      if (!Object.keys(sections).length) {
        toast("Изменений в анкете нет", "info");
        return;
      }
      await apiFetch(`/api/v2/chats/${cid}/dossiers/${encodeURIComponent(`u:${uid}`)}`, {
        method: "PATCH",
        body: {
          entity_kind: "person",
          user_id: uid,
          display_name: dnInp.value.trim() || port.display_name || `user_${uid}`,
          username: unInp.value.trim().replace(/^@/, "") || port.username || "",
          sections,
          merge_lists: false,
          expected_updated_at: dos.updated_at ? Number(dos.updated_at) : null,
        },
      });
      toast("Анкета сохранена", "ok");
      reloadSelf();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  // Relations & Ships list + quick add
  const relDstInp = el("input", { class: "inp", placeholder: "Второй участник (u:123 или oc:name)..." });
  const relNameInp = el("input", { class: "inp", placeholder: "Название шипа/связи (Риялок)..." });
  const relTypeSel = el(
    "select",
    { class: "sel" },
    ...["ship", "friend", "rival", "owner_of", "family", "meme_pair"].map((t) => el("option", { value: t, text: t })),
  );
  const relStatusSel = el(
    "select",
    { class: "sel" },
    ...["canon", "mutual", "joke", "one_sided", "vetoed_by_target", "rejected", "past"].map((s) => el("option", { value: s, text: s })),
  );
  const relAddBtn = el("button", { class: "btn sm", text: "Добавить связь" });
  relAddBtn.addEventListener("click", async () => {
    const dstRaw = relDstInp.value.trim();
    if (!dstRaw) return toast("Укажи второго участника или персонажа", "warn");
    const dstKey = /^(?:u:\d+|(?:oc|canon|bot):)/i.test(dstRaw) ? dstRaw.toLowerCase() : `oc:${dstRaw.toLowerCase().replace(/[^a-zа-яё0-9_]+/gi, "_")}`;
    try {
      await apiFetch(`/api/v2/chats/${cid}/relations`, {
        method: "POST",
        body: {
          src_key: `u:${uid}`,
          dst_key: dstKey,
          src_label: port.display_name || `user_${uid}`,
          dst_label: dstRaw,
          rel_type: relTypeSel.value,
          status: relStatusSel.value,
          ship_name: relNameInp.value.trim(),
        },
      });
      toast("Связь добавлена", "ok");
      reloadSelf();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const relCardsList = el("div", { class: "item-list" });
  if (!dRels.length) {
    relCardsList.appendChild(el("div", { class: "muted", text: "Явных связей и шипов пока нет." }));
  } else {
    for (const r of dRels) {
      const stCls = r.status === "vetoed_by_target" || r.status === "rejected" ? "danger" : (r.status === "canon" || r.status === "mutual" ? "ok" : "accent");
      relCardsList.appendChild(
        el("div", { class: "item-row row", style: "justify-content:space-between; align-items:center" },
          el("div", { class: "row", style: "gap:6px; flex-wrap:wrap" },
            el("strong", { text: `${r.src_label} × ${r.dst_label}` }),
            r.ship_name ? el("span", { class: "badge", text: `«${r.ship_name}»` }) : null,
            el("span", { class: `badge ${stCls}`, text: `${r.rel_type}:${r.status}` }),
            r.note ? el("span", { class: "muted", text: r.note }) : null,
          ),
          el("button", {
            type: "button",
            class: "btn danger sm",
            text: "✕",
            onclick: async () => {
              try {
                await apiFetch(`/api/v2/chats/${cid}/relations/${r.id}`, { method: "DELETE" });
                toast("Связь удалена");
                reloadSelf();
              } catch (e) {
                toast(e.message, "danger");
              }
            },
          }),
        ),
      );
    }
  }

  // Owned OCs quick creator
  const ocNameInp = el("input", { class: "inp", placeholder: "Имя ОСа / персонажа..." });
  const ocAppInp = el("input", { class: "inp", placeholder: "Краткий образ / характер ОСа..." });
  const ocAddBtn = el("button", { class: "btn sm", text: "Добавить ОСа" });
  ocAddBtn.addEventListener("click", async () => {
    const nm = ocNameInp.value.trim();
    if (!nm) return toast("Введи имя ОСа", "warn");
    const slug = nm.toLowerCase().replace(/[^a-zа-яё0-9_]+/gi, "_").replace(/^_+|_+$/g, "") || "oc";
    try {
      await apiFetch(`/api/v2/chats/${cid}/dossiers/${encodeURIComponent(`oc:${uid}:${slug}`)}`, {
        method: "PATCH",
        body: {
          entity_kind: "oc",
          owner_user_id: uid,
          display_name: nm,
          sections: {
            identity: { role: "OC" },
            appearance: { summary: ocAppInp.value.trim() || null },
          },
        },
      });
      toast(`ОС «${nm}» добавлен`, "ok");
      reloadSelf();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  host.appendChild(
    el("div", { class: "card col", style: "gap:10px" },
      el("div", { class: "card-head" },
        el("h3", { class: "card-title", text: "Анкета, границы, ОСы и связи" }),
        saveDosBtn,
      ),
      el("div", { class: "grid-3" },
        el("div", {}, el("label", { class: "lbl", text: "Местоимения" }), dosPronInp),
        el("div", {}, el("label", { class: "lbl", text: "Возраст / группа" }), dosAgeInp),
        el("div", {}, el("label", { class: "lbl", text: "Роль в чате" }), dosRoleInp),
      ),
      el("div", { class: "grid-2" },
        el("div", {}, el("label", { class: "lbl", text: "Образ / внешность (для артов)" }), dosAppInp),
        el("div", {}, el("label", { class: "lbl", text: "Характер и стиль" }), dosVibeInp),
      ),
      el("div", { class: "grid-2" },
        el("div", {}, el("label", { class: "lbl", text: "Интересы / хобби" }), dosHobInp),
        el("div", {}, el("label", { class: "lbl", text: "Лор и мемы" }), dosLoreInp),
      ),
      el("div", { class: "grid-3" },
        el("div", {}, el("label", { class: "lbl", text: "🎯 Образ Славика для него" }), dosPrefSlavikInp),
        el("div", {}, el("label", { class: "lbl", text: "🎯 Стиль артов" }), dosPrefArtInp),
        el("div", {}, el("label", { class: "lbl", text: "🎯 Формат / подача" }), dosPrefStyleInp),
      ),
      el("div", { class: "row", style: "gap:14px; flex-wrap:wrap; align-items:center" },
        el("label", { class: "row", style: "gap:6px; cursor:pointer" }, dosMinorChk, el("span", { text: "⛔ Несовершеннолетний" })),
        el("label", { class: "row", style: "gap:6px; cursor:pointer" }, dosNoShipChk, el("span", { text: "⛔ Не шипперить" })),
        el("label", { class: "row", style: "gap:6px; cursor:pointer" }, dosNoNsfwChk, el("span", { text: "⛔ Без 18+" })),
        el("div", { style: "flex:1; min-width:200px" }, dosRulesInp),
      ),
      el("div", { class: "col", style: "gap:6px; margin-top:4px" },
        el("label", { class: "lbl", text: `Связи и шипы (${dRels.length})` }),
        el("div", { class: "row", style: "gap:6px; flex-wrap:wrap" },
          el("div", { style: "flex:1; min-width:150px" }, relDstInp),
          el("div", { style: "width:140px" }, relNameInp),
          el("div", { style: "width:110px" }, relTypeSel),
          el("div", { style: "width:140px" }, relStatusSel),
          relAddBtn,
        ),
        relCardsList,
      ),
      el("div", { class: "col", style: "gap:6px; margin-top:4px" },
        el("label", { class: "lbl", text: `Персонажи / ОСы участника (${dOcs.length})` }),
        dOcs.length
          ? el("div", { class: "row", style: "gap:6px; flex-wrap:wrap" }, ...dOcs.map((o) => el("span", { class: "badge ok", text: `${o.display_name}${o.summary ? ` — ${o.summary.slice(0, 48)}` : ""}` })))
          : el("div", { class: "muted", text: "ОСов пока не привязано." }),
        el("div", { class: "row", style: "gap:6px" },
          el("div", { style: "width:180px" }, ocNameInp),
          el("div", { style: "flex:1" }, ocAppInp),
          ocAddBtn,
        ),
      ),
    ),
  );

  // Relationship Events Timeline (v10.6 shared history)
  const evKindSel = el(
    "select",
    { class: "sel" },
    ...Object.entries(REL_KIND_LABELS).map(([k, lbl]) => el("option", { value: k, text: `${lbl} (${k})` })),
  );
  const { row: evSalRow, input: evSalInp } = makeNumRow("Значимость", { value: 6, min: 1, max: 10, step: 1 });
  const evSumInp = el("input", { class: "inp", placeholder: "Общий момент, шутка, спор или помощь (до 280 симв.)..." });
  const evAddBtn = el("button", { class: "btn primary sm", text: "Добавить событие" });
  evAddBtn.addEventListener("click", async () => {
    const summary = evSumInp.value.trim();
    if (!summary) return toast("Опиши событие отношений", "warn");
    try {
      await apiFetch(`/api/v2/chats/${cid}/people/${uid}/relationship-events`, {
        method: "POST",
        body: {
          kind: evKindSel.value || "moment",
          summary,
          salience: Math.max(1, Math.min(10, Number(evSalInp.value || 6))),
        },
      });
      toast("Событие добавлено в историю отношений", "ok");
      reloadSelf();
    } catch (e) {
      toast(e.message, "danger");
    }
  });

  const relList = el("div", { class: "item-list" });
  if (!relEvents.length) {
    relList.appendChild(el("div", { class: "muted", text: "Важных событий пока нет. Славик записывает их сам, можно добавить и вручную." }));
  } else {
    for (const ev of relEvents) {
      const kCls = ev.kind === "conflict" ? "danger" : ev.kind === "help" || ev.kind === "milestone" ? "ok" : "accent";
      const evDate = ev.created_at ? new Date(Number(ev.created_at) * 1000).toLocaleDateString("ru-RU") : "—";
      relList.appendChild(
        el(
          "div",
          { class: "item-row row", style: "justify-content:space-between; align-items:flex-start" },
          el(
            "div",
            { class: "col", style: "flex:1; gap:4px" },
            el(
              "div",
              { class: "row" },
              el("span", { class: `badge ${kCls}`, text: REL_KIND_LABELS[ev.kind] || ev.kind || "moment" }),
              el("span", { class: "badge mono tabular", text: `важность ${ev.salience ?? 6}` }),
              el("span", { class: "muted mono", style: "font-size:11.5px", text: `${evDate}${ev.msg_id ? ` · #msg:${ev.msg_id}` : ""}` }),
            ),
            el("div", { text: ev.summary || "" }),
          ),
          el("button", {
            type: "button",
            class: "btn danger sm",
            text: "Удалить",
            onclick: async () => {
              const ok = await openModalConfirm({
                title: "Удалить событие отношений?",
                message: `Удалить запись «${String(ev.summary || "").slice(0, 80)}»?`,
                confirmText: "Удалить",
                danger: true,
              });
              if (!ok) return;
              try {
                await apiFetch(`/api/v2/chats/${cid}/people/${uid}/relationship-events/${ev.id}`, { method: "DELETE" });
                toast("Событие удалено", "ok");
                reloadSelf();
              } catch (e) {
                toast(e.message, "danger");
              }
            },
          }),
        ),
      );
    }
  }
  host.appendChild(
    el(
      "div",
      { class: "card col", style: "gap:10px" },
      el(
        "div",
        { class: "card-head" },
        el("h3", { class: "card-title", style: "margin:0", text: `Общая история и вехи отношений (${relEvents.length})` }),
        relStageLbl ? el("span", { class: "badge accent", text: `Стадия: ${relStageLbl}` }) : null,
      ),
      el("div", { class: "grid-2" }, evKindSel, evSalRow),
      el("div", { class: "row" }, el("div", { style: "flex:1" }, evSumInp), evAddBtn),
      relList,
    ),
  );

  // Add Fact + Facts List
  const fStmt = el("input", { class: "inp", placeholder: "Новый факт об участнике..." });
  const fSlot = el("input", { class: "inp", placeholder: "О чём: city, job, pet (не обязательно)" });
  const fCues = el("input", { class: "inp", placeholder: "По каким словам вспоминать" });
  const fTier = el("select", { class: "sel" },
    ...Object.entries(TIER_LABELS).map(([k, lbl]) => {
      const o = el("option", { value: k, text: lbl });
      if (k === "4") o.selected = true;
      return o;
    }),
  );
  const { row: fPinRow, input: fPin } = makeSwitchRow("Закрепить", false, { compact: true });
  const { row: fLocalRow, input: fLocal } = makeSwitchRow("Только локально", false, { compact: true });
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
            toast("Запись уже изменилась, обновляю карточку", "warn");
            reloadSelf();
          } else {
            toast(e.message, "danger");
          }
        }
      }
      const pinBtn = el("button", {
        class: "btn sm",
        text: f.pinned ? "Открепить" : "Закрепить",
        onclick: () => mutate(f.pinned ? "unpin" : "pin"),
      });
      const supBtn = el("button", {
        class: "btn sm",
        text: "Исправить",
        onclick: async () => {
          const next = await openModalPrompt({
            title: `Обновить факт #${f.id}`,
            label: "Как правильно? Прежняя версия останется в истории.",
            value: f.statement || "",
            confirmText: "Сохранить версию",
            multiline: true,
          });
          if (next && next.trim() && next.trim() !== (f.statement || "").trim()) {
            mutate("supersede", { statement: next.trim(), reason: "panel_edit" });
          }
        },
      });
      const arcBtn = el("button", {
        class: "btn danger sm",
        text: "В архив",
        onclick: () => mutate("archive", { reason: "panel_archive" }),
      });

      factsList.appendChild(
        el("div", { class: "item-row col" },
          el("div", { class: "row", style: "justify-content:space-between" },
            el("div", { class: "row" },
              el("span", { class: `badge ${statusCls}`, text: f.status }),
              el("span", { class: "badge accent mono", text: `версия ${f.version_num || 1} · ${TIER_LABELS[f.authority_tier] || `T${f.authority_tier}`}` }),
              f.slot_key ? el("span", { class: "badge mono", text: `${f.slot_key}` }) : null,
              f.share_scope === "local" ? el("span", { class: "badge danger", text: "только здесь" }) : null,
              f.pinned ? el("span", { class: "badge warn", text: "закреплён" }) : null,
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
        fPinRow,
        fLocalRow,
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
                el("span", { class: "badge accent", text: `${s.stage} · живость ${Math.round(Number(s.heat || 0) * 100)}%` }),
              ),
              el("div", { class: "muted", text: s.statement || "" }),
            ),
          ),
        ),
      ),
    );
  }
}
