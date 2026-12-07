/** Screen 7: Live Chat Games & «Башня» (Blood on the Clocktower: Sects & Violets) Operator Console. */
import { apiFetch, el, makeNumRow, openModalConfirm, toast, wrapResponsiveTable } from "../api.js?v=109";

const GAME_LABELS = {
  clocktower: "Башня · Секты и Фиалки",
  spy: "Шпион",
  danetki: "Данетки",
  quiz: "Викторина",
  crop_guess: "Угадай по кропу",
  custom_show: "Своё шоу",
};

function fmtDur(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  if (s < 60) return `${s}с`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m < 60) return `${m}м ${r}с`;
  const h = Math.floor(m / 60);
  return `${h}ч ${m % 60}м`;
}

function fmtTime(ts) {
  if (!ts) return "—";
  try {
    return new Date(Number(ts) * 1000).toLocaleString("ru-RU", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "—";
  }
}

export async function renderGames(root, state) {
  root.innerHTML = "";
  const cid = Number(state.chatId || 0);
  let recentScopeAll = state.gamesRecentAll !== false;

  const activeHost = el("div", { class: "col", style: "gap:14px" });
  const grimoireHost = el("div", { class: "col", style: "gap:14px" });
  const bottomGrid = el("div", { class: "grid-2" });
  const lbCard = el("div", { class: "card col", style: "gap:10px" });
  const recentCard = el("div", { class: "card col", style: "gap:10px" });
  bottomGrid.append(lbCard, recentCard);
  root.append(activeHost, grimoireHost, bottomGrid);

  let activeGames = [];
  let inspectedCid = Number(state.gamesInspectCid || 0);

  async function loadGrimoire(targetCid) {
    grimoireHost.innerHTML = "";
    if (!targetCid) return;
    inspectedCid = Number(targetCid);
    state.gamesInspectCid = inspectedCid;
    grimoireHost.appendChild(el("div", { class: "card muted", text: `Загружаю состояние игры в чате ${targetCid}...` }));
    try {
      const data = await apiFetch(`/api/v2/games/${targetCid}/grimoire`, { abortKey: "games_grim" });
      grimoireHost.innerHTML = "";
      const sum = data.summary || {};
      const isBtC = sum.game_type === "clocktower";

      const headBtns = [
        el("button", {
          type: "button",
          class: "btn sm",
          text: "Обновить",
          onclick: () => loadGrimoire(targetCid),
        }),
        el("button", {
          type: "button",
          class: "btn sm",
          text: "Закрыть",
          onclick: () => {
            inspectedCid = 0;
            state.gamesInspectCid = 0;
            grimoireHost.innerHTML = "";
          },
        }),
      ];

      const card = el(
        "div",
        { class: "card col", style: "gap:12px" },
        el(
          "div",
          { class: "card-head" },
          el(
            "div",
            {},
            el("h3", { class: "card-title", style: "margin:0", text: `${GAME_LABELS[sum.game_type] || sum.game_type} · ${sum.chat_title || targetCid}` }),
            el("div", {
              class: "muted mono",
              text: `chat:${targetCid} · phase:${sum.phase} · players:${sum.alive_count}/${sum.players_count}${sum.thread_id ? ` · topic:${sum.thread_id}` : ""} · idle:${fmtDur(sum.idle_sec)}`,
            }),
          ),
          el("div", { class: "row" }, ...headBtns),
        ),
      );

      if (isBtC) {
        // Timeout control + PNG Board Preview buttons
        const { row: timeoutRow, input: timeoutInp } = makeNumRow("Ночной таймер AFK", {
          value: Number(sum.night_timeout_sec || 240),
          min: 60,
          max: 600,
          step: 30,
          unit: "с",
          hint: "Автопилот, если игрок молчит в ЛС",
        });
        const saveToBtn = el("button", {
          type: "button",
          class: "btn primary sm",
          text: "Применить таймер",
          onclick: async () => {
            try {
              const sec = Math.max(60, Math.min(600, Math.round(Number(timeoutInp.value || 240))));
              await apiFetch(`/api/v2/games/${targetCid}/timeout`, { method: "PATCH", body: { seconds: sec } });
              toast(`Ночной таймаут обновлён: ${sec}с`, "ok");
              await loadAllGames();
            } catch (e) {
              toast(e.message, "danger");
            }
          },
        });

        const imgSlot = el("div", { class: "hidden" });
        const loadBoardPng = (reveal) => {
          imgSlot.classList.remove("hidden");
          const url = `/api/v2/games/${targetCid}/board.png?reveal=${reveal ? 1 : 0}&t=${Date.now()}`;
          imgSlot.replaceChildren(
            el(
              "div",
              { class: "col", style: "gap:6px" },
              el(
                "div",
                { class: "row", style: "justify-content:space-between" },
                el("span", { class: `badge ${reveal ? "danger" : "accent"}`, text: reveal ? "ГРИМУАР PNG (СПОЙЛЕР РОЛЕЙ)" : "ГОРОДСКАЯ ПЛОЩАДЬ PNG (ПУБЛИЧНАЯ)" }),
                el("button", { type: "button", class: "btn sm", text: "Скрыть PNG", onclick: () => imgSlot.classList.add("hidden") }),
              ),
              el("img", { src: url, alt: reveal ? "Гримуар Башни" : "Городская площадь Башни", class: "game-board-img" }),
            ),
          );
        };

        card.appendChild(
          el(
            "div",
            { class: "row", style: "justify-content:space-between; align-items:center; flex-wrap:wrap" },
            el("div", { style: "min-width:260px; flex:1; max-width:420px" }, timeoutRow),
            el(
              "div",
              { class: "row" },
              saveToBtn,
              el("button", { type: "button", class: "btn sm", text: "Площадь PNG", onclick: () => loadBoardPng(false) }),
              el("button", { type: "button", class: "btn danger sm", text: "Гримуар PNG (спойлер)", onclick: () => loadBoardPng(true) }),
            ),
          ),
        );
        card.appendChild(imgSlot);

        // Public Board
        card.appendChild(
          el(
            "div",
            { class: "col", style: "gap:6px" },
            el("div", { class: "lbl", style: "margin:0", text: "Публичный стол (без спойлеров)" }),
            el("div", { class: "code-box", style: "max-height:220px", text: data.public_board || "(пусто)" }),
          ),
        );

        // Spoiler-protected Storyteller Grimoire
        const nq = Array.isArray(data.night_queue) ? data.night_queue : [];
        const nIdx = Number(data.night_idx || 0);
        const nqNodes = nq.length
          ? el(
              "div",
              { class: "row", style: "gap:6px; flex-wrap:wrap" },
              ...nq.map((st, idx) => {
                const isCur = idx === nIdx && sum.phase === "night";
                const done = idx < nIdx;
                return el("span", {
                  class: `badge ${isCur ? "warn" : done ? "ok" : ""} mono`,
                  text: `${idx + 1}. ${st.kind || st.role || "?"} (${st.uid || "—"})${isCur ? " ◀" : ""}`,
                });
              }),
            )
          : el("div", { class: "muted", text: "Ночная очередь пуста (сейчас не ночь или шаги завершены)." });

        const grimDetails = el(
          "details",
          { class: "list-item" },
          el(
            "summary",
            { style: "cursor:pointer; font-weight:600; display:flex; align-items:center; justify-content:space-between; gap:8px" },
            el("span", { text: "Раскрыть секретный Гримуар Ведущего (роли, пьянство/яд, Вихрь, очередь)" }),
            el("span", { class: "badge danger", text: "СПОЙЛЕР" }),
          ),
          el(
            "div",
            { class: "col", style: "gap:10px; margin-top:10px" },
            el("div", { class: "lbl", style: "margin:0", text: `Ночная очередь (шаг ${nIdx}/${nq.length})` }),
            nqNodes,
            el("div", { class: "code-box", style: "max-height:320px", text: data.grimoire || "(пусто)" }),
            (data.grimoire_log || []).length
              ? el(
                  "div",
                  { class: "col", style: "gap:4px" },
                  el("div", { class: "lbl", style: "margin:0", text: `Лог Ведущего (последние ${(data.grimoire_log || []).length})` }),
                  el("div", { class: "code-box", style: "max-height:180px", text: (data.grimoire_log || []).join("\n") }),
                )
              : null,
          ),
        );
        card.appendChild(grimDetails);
      } else {
        card.appendChild(
          el(
            "details",
            { class: "list-item" },
            el("summary", { style: "cursor:pointer; font-weight:600", text: "Раскрыть скрытое состояние ведущего (host_state — спойлер)" }),
            el("pre", { class: "code-box", style: "margin-top:8px", text: JSON.stringify(data.host_state || {}, null, 2) }),
          ),
        );
      }

      grimoireHost.appendChild(card);
    } catch (e) {
      if (e.name !== "AbortError") {
        grimoireHost.replaceChildren(el("div", { class: "card err-text", text: `Не удалось загрузить Гримуар: ${e.message}` }));
      }
    }
  }

  async function loadAllGames() {
    activeHost.replaceChildren(el("div", { class: "card muted", text: "Загружаю активные игры..." }));
    try {
      const [actRes, recRes, lbRes] = await Promise.all([
        apiFetch("/api/v2/games/active", { abortKey: "games_active" }),
        apiFetch(`/api/v2/games/recent?limit=25${!recentScopeAll && cid ? `&chat_id=${cid}` : ""}`, { abortKey: "games_recent" }),
        cid ? apiFetch(`/api/v2/games/${cid}/leaderboard?limit=15`, { abortKey: "games_lb" }).catch(() => ({ leaderboard: [] })) : Promise.resolve({ leaderboard: [] }),
      ]);
      activeGames = actRes.games || [];

      // Sync sidebar pill
      const navCnt = document.getElementById("navGamesCount");
      if (navCnt) navCnt.textContent = String(activeGames.length);

      // --- 1. Active Games Banner / Cards ---
      const actCard = el("div", { class: "card col", style: "gap:12px" });
      actCard.appendChild(
        el(
          "div",
          { class: "card-head" },
          el(
            "div",
            {},
            el("h2", { class: "card-title", style: "margin:0", text: `Активные игры сейчас (${activeGames.length})` }),
            el("div", { class: "muted", text: "Оперативный пульт: стоп-кран, таймеры AFK и живой Гримуар «Башни»" }),
          ),
          el("button", { type: "button", class: "btn sm", text: "Обновить статус", onclick: loadAllGames }),
        ),
      );

      if (!activeGames.length) {
        actCard.appendChild(el("div", { class: "muted", text: "Сейчас активных игр ни в одном чате нет. Игроки могут запустить партию командой /слигра или в разговоре со Славиком." }));
      } else {
        const list = el("div", { class: "item-list" });
        for (const g of activeGames) {
          const isBtC = g.game_type === "clocktower";
          const awaitTxt = g.awaited_uid
            ? `Ждём в ЛС: ${g.awaited_name} (${fmtDur(g.night_elapsed_sec)} / ${fmtDur(g.night_timeout_sec)})`
            : "";
          const inspectBtn = el("button", {
            type: "button",
            class: "btn primary sm",
            text: isBtC ? "Гримуар и PNG" : "Инспектор",
            onclick: () => loadGrimoire(g.chat_id),
          });
          const stopBtn = el("button", {
            type: "button",
            class: "btn danger sm",
            text: "Стоп игра",
            onclick: async () => {
              const ok = await openModalConfirm({
                title: "Остановить игру?",
                message: `Принудительно завершить «${GAME_LABELS[g.game_type] || g.game_type}» в чате «${g.chat_title || g.chat_id}»?`,
                confirmText: "Остановить",
                danger: true,
              });
              if (!ok) return;
              try {
                await apiFetch(`/api/v2/games/${g.chat_id}/stop`, { method: "POST" });
                toast("Игра остановлена", "ok");
                if (inspectedCid === g.chat_id) {
                  inspectedCid = 0;
                  grimoireHost.innerHTML = "";
                }
                await loadAllGames();
              } catch (e) {
                toast(e.message, "danger");
              }
            },
          });

          list.appendChild(
            el(
              "div",
              { class: "item-row col", style: "gap:6px" },
              el(
                "div",
                { class: "row", style: "justify-content:space-between" },
                el(
                  "div",
                  { class: "row" },
                  el("strong", { text: g.chat_title || `chat ${g.chat_id}` }),
                  el("span", { class: `badge ${isBtC ? "accent" : "ok"}`, text: GAME_LABELS[g.game_type] || g.game_type }),
                  el("span", { class: "badge", text: `phase: ${g.phase}` }),
                  isBtC ? el("span", { class: `badge ${g.watchdog_running ? "ok" : "warn"} mono`, text: `watchdog:${g.watchdog_running ? "ON" : "off"}` }) : null,
                  g.thread_id ? el("span", { class: "badge mono", text: `topic:${g.thread_id}` }) : null,
                ),
                el("div", { class: "row" }, inspectBtn, stopBtn),
              ),
              el("div", {
                class: "muted mono tabular",
                text: `chat:${g.chat_id} · игроков: ${g.alive_count}/${g.players_count}${isBtC ? ` · день ${g.day_num} / ночь ${g.night_num}` : ""} · простой: ${fmtDur(g.idle_sec)} · идёт: ${fmtDur(g.age_sec)}`,
              }),
              awaitTxt ? el("div", { class: "badge warn", style: "align-self:flex-start", text: awaitTxt }) : null,
              g.topic ? el("div", { class: "muted", text: `Тема: ${g.topic}` }) : null,
            ),
          );
        }
        actCard.appendChild(list);
      }
      activeHost.replaceChildren(actCard);

      if (inspectedCid && activeGames.some((x) => Number(x.chat_id) === inspectedCid)) {
        await loadGrimoire(inspectedCid);
      } else if (!inspectedCid && activeGames.length === 1) {
        await loadGrimoire(activeGames[0].chat_id);
      }

      // --- 2. Leaderboard Card ---
      lbCard.innerHTML = "";
      lbCard.appendChild(
        el("h3", { class: "card-title", style: "margin:0", text: cid ? `Лидерборд игр (чат ${cid})` : "Лидерборд игр" }),
      );
      const lbRows = lbRes.leaderboard || [];
      if (!cid) {
        lbCard.appendChild(el("div", { class: "muted", text: "Выбери чат вверху панели, чтобы увидеть таблицу очков." }));
      } else if (!lbRows.length) {
        lbCard.appendChild(el("div", { class: "muted", text: "В этом чате пока нет сохранённых игровых очков." }));
      } else {
        const tbody = el("tbody");
        lbRows.forEach((r, idx) => {
          tbody.appendChild(
            el(
              "tr",
              {},
              el("td", { class: "tabular mono", text: `#${idx + 1}` }),
              el("td", {}, el("strong", { text: r.display_name || `user_${r.user_id}` }), el("div", { class: "mono muted", style: "font-size:11.5px", text: String(r.user_id) })),
              el("td", { class: "tabular", style: "font-weight:600", text: String(r.points ?? r.score ?? 0) }),
              el("td", { class: "tabular muted", text: `${r.wins ?? 0} / ${r.games_played ?? 0}` }),
            ),
          );
        });
        const tbl = el(
          "table",
          { class: "tbl" },
          el("thead", {}, el("tr", {}, el("th", { text: "Место" }), el("th", { text: "Игрок" }), el("th", { text: "Очки" }), el("th", { text: "Побед / Игр" }))),
          tbody,
        );
        lbCard.appendChild(wrapResponsiveTable(tbl, "Лидерборд игр"));
      }

      // --- 3. Recent Sessions Card ---
      recentCard.innerHTML = "";
      const recScopeSeg = el(
        "div",
        { class: "seg-group" },
        el("button", {
          type: "button",
          class: `seg-btn${recentScopeAll ? " active" : ""}`,
          text: "Все чаты",
          onclick: () => {
            recentScopeAll = true;
            state.gamesRecentAll = true;
            loadAllGames();
          },
        }),
        el("button", {
          type: "button",
          class: `seg-btn${!recentScopeAll ? " active" : ""}`,
          text: "Текущий чат",
          onclick: () => {
            recentScopeAll = false;
            state.gamesRecentAll = false;
            loadAllGames();
          },
        }),
      );
      recentCard.appendChild(
        el(
          "div",
          { class: "card-head" },
          el("h3", { class: "card-title", style: "margin:0", text: `История партий (${(recRes.games || []).length})` }),
          recScopeSeg,
        ),
      );
      const recs = recRes.games || [];
      if (!recs.length) {
        recentCard.appendChild(el("div", { class: "muted", text: "История партий пока пуста." }));
      } else {
        const tbody = el("tbody");
        for (const r of recs) {
          const stCls = r.status === "active" ? "ok" : r.status === "finished" ? "accent" : "warn";
          tbody.appendChild(
            el(
              "tr",
              {},
              el("td", { class: "mono tabular", text: fmtTime(r.updated_at || r.created_at) }),
              el("td", {}, el("div", { text: r.chat_title || String(r.chat_id) }), el("div", { class: "mono muted", style: "font-size:11px", text: GAME_LABELS[r.game_type] || r.game_type })),
              el("td", {}, el("span", { class: `badge ${stCls}`, text: r.status })),
              el("td", { class: "tabular muted", text: `${r.players_count} игр. · ${r.phase}` }),
            ),
          );
        }
        const tbl = el(
          "table",
          { class: "tbl" },
          el("thead", {}, el("tr", {}, el("th", { text: "Обновлено" }), el("th", { text: "Чат / Игра" }), el("th", { text: "Статус" }), el("th", { text: "Детали" }))),
          tbody,
        );
        recentCard.appendChild(wrapResponsiveTable(tbl, "История партий"));
      }
    } catch (e) {
      if (e.name !== "AbortError") {
        activeHost.replaceChildren(el("div", { class: "card err-text", text: `Ошибка загрузки игр: ${e.message}` }));
      }
    }
  }

  await loadAllGames();
}
