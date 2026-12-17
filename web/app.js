/* Dart Scorer - web view. Talks to webview.py:
 *   GET  /state?since=V&wait=S   long poll for the state game.py publishes
 *   POST /action {"do": ...}     undo, miss, next, check, select, board, correct, dart, start, rematch, menu, players, add_player,
 *                                mute, sound, say, effect, voices, make_voice, settings, delete_game
 *   GET  /api/stats, /api/game   the statistics of every saved game (history.db on the PC)
 *   GET  /heatmap.png?session=ID[&player=NAME]&size=..&board=0|1    (transparent, frame -1.22..1.22)
 *   GET  /session?session=ID     {"all": stats, "players": {name: stats}}
 * The menu / mode screens are navigated here on the phone; only what changes the game goes to the PC.
 */
"use strict";
const NS = "http://www.w3.org/2000/svg";
const $ = id => document.getElementById(id);
const EXTENT = 1.22;
let R = {bull: 6.35 / 170, outer_bull: 15.9 / 170, triple_in: 99 / 170, triple_out: 107 / 170,
         double_in: 162 / 170, double_out: 1.0};
let SECTORS = [20, 1, 18, 4, 13, 6, 10, 15, 2, 17, 3, 19, 7, 16, 8, 11, 14, 9, 12, 5];

let S = null, version = -1, view = "menu", lastScreen = null, lastGameKey = null, wantGame = false;
let modesKind = "game", modeSel = null;
const chosen = {}, optVals = {};
let localSummary = null, summaryKey = null;

// ------------------------------------------------------------------ helpers
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
function svgEl(tag, attrs, parent) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
const dir = a => { const r = a * Math.PI / 180; return [Math.sin(r), -Math.cos(r)]; };
function fmt(v) {
  if (v === null || v === undefined) return "–";
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (typeof v === "number") return Number.isInteger(v) ? String(v) : (Math.abs(v) < 1000 ? v.toFixed(1) : v.toFixed(0));
  return String(v);
}
let toastTimer = null;
function toast(text, color) {
  const t = $("toast");
  t.textContent = text;
  t.style.borderColor = color || "var(--accent)";
  t.classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("on"), 1800);
}
async function act(a) {
  try {
    const r = await fetch("/action", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(a)});
    if (!r.ok) {
      let msg = "not possible";
      try { msg = (await r.json()).error || msg; } catch (e) { /* not JSON */ }
      toast(msg, "var(--red)");
      return false;
    }
    return true;
  } catch (e) {
    toast("no connection to the game", "var(--red)");
    return false;
  }
}

// ------------------------------------------------------------------ board geometry (like board.py / game.py)
function partPoints(r0, r1, a0, a1, n = 10) {
  const p = [];
  for (let i = 0; i <= n; i++) { const d = dir(a0 + (a1 - a0) * i / n); p.push((d[0] * r1).toFixed(4) + "," + (d[1] * r1).toFixed(4)); }
  for (let i = n; i >= 0; i--) { const d = dir(a0 + (a1 - a0) * i / n); p.push((d[0] * r0).toFixed(4) + "," + (d[1] * r0).toFixed(4)); }
  return p.join(" ");
}
function fieldParts(label) {
  if (!label) return [];
  const t = String(label).trim().toUpperCase();
  if (["BULL", "DB", "D25", "50"].includes(t)) return [[0, R.bull, null, null]];
  if (["25", "SB", "OB", "S25"].includes(t)) return [[R.bull, R.outer_bull, null, null]];
  const m = "TDS".includes(t[0]) ? t[0] : "";
  const n = parseInt(m ? t.slice(1) : t, 10);
  const k = SECTORS.indexOf(n);
  if (Number.isNaN(n) || k < 0) return [];
  const a0 = 18 * k - 9, a1 = 18 * k + 9;
  if (m === "T") return [[R.triple_in, R.triple_out, a0, a1]];
  if (m === "D") return [[R.double_in, R.double_out, a0, a1]];
  if (m === "S") return [[R.outer_bull, R.triple_in, a0, a1], [R.triple_out, R.double_in, a0, a1]];
  return [[R.outer_bull, R.double_out, a0, a1]];
}
function fieldCenter(label) {                       // like stats.field_center
  if (!label) return null;
  const t = String(label).trim().toUpperCase();
  if (["BULL", "25", "DB", "SB", "D25"].includes(t)) return [0, 0];
  const m = "TDS".includes(t[0]) ? t[0] : "";
  const n = parseInt(m ? t.slice(1) : t, 10), k = SECTORS.indexOf(n);
  if (k < 0) return null;
  const r = m === "T" ? (R.triple_in + R.triple_out) / 2 : m === "D" ? (R.double_in + R.double_out) / 2
          : (R.triple_out + R.double_in) / 2;
  const d = dir(18 * k);
  return [d[0] * r, d[1] * r];
}
function drawBoard(svg, dimmed) {
  svg.innerHTML = "";
  const g = svgEl("g", dimmed ? {opacity: 0.55} : {}, svg);
  svgEl("circle", {cx: 0, cy: 0, r: 1.2, fill: "#0b0c0f"}, g);
  svgEl("circle", {cx: 0, cy: 0, r: 1.19, fill: "#0e0e0e", stroke: "#333", "stroke-width": 0.01}, g);
  for (let k = 0; k < 20; k++) {
    const a0 = 18 * k - 9, a1 = 18 * k + 9;
    const single = k % 2 ? "#ecdfc2" : "#1b1b1b", ring = k % 2 ? "#1d8a43" : "#d0342c";
    for (const [r0, r1, c] of [[R.double_in, R.double_out, ring], [R.triple_out, R.double_in, single],
                               [R.triple_in, R.triple_out, ring], [R.outer_bull, R.triple_in, single]])
      svgEl("polygon", {points: partPoints(r0, r1, a0, a1, 8), fill: c, stroke: "#8a8a8a", "stroke-width": 0.0025}, g);
    const d = dir(18 * k);
    const t = svgEl("text", {x: d[0] * 1.095, y: d[1] * 1.095 + 0.03, fill: "white", "font-size": 0.085,
                             "font-weight": "bold", "text-anchor": "middle", class: "num", "data-n": SECTORS[k]}, g);
    t.textContent = SECTORS[k];
  }
  svgEl("circle", {cx: 0, cy: 0, r: R.outer_bull, fill: "#1d8a43", stroke: "#8a8a8a", "stroke-width": 0.0025}, g);
  svgEl("circle", {cx: 0, cy: 0, r: R.bull, fill: "#d0342c", stroke: "#8a8a8a", "stroke-width": 0.0025}, g);
  return {target: svgEl("g", {}, svg), faded: svgEl("g", {}, svg), darts: svgEl("g", {}, svg), fx: svgEl("g", {}, svg)};
}
function outline(layer, part, cls) {
  const [r0, r1, a0, a1] = part;
  if (a0 === null) {
    for (const r of [r1, r0]) if (r > 0) svgEl("circle", {cx: 0, cy: 0, r, class: cls}, layer);
  } else {
    svgEl("polygon", {points: partPoints(r0, r1, a0, a1), class: cls}, layer);
  }
}

// ------------------------------------------------------------------ navigation
const TITLES = {menu: "🎯 Dart Scorer", stats: "Statistics", players: "Players", settings: "Settings"};
function go(v) {
  view = v;
  for (const s of document.querySelectorAll(".view")) s.classList.toggle("on", s.id === "v-" + v);
  if (v === "modes") renderModes(true);
  if (v === "players") renderPlayers();
  if (v === "stats") renderStats();
  if (v === "settings") renderSettings(true);
  render();
  $("v-" + v).scrollTop = 0;
}
function goBack() {
  if (view === "summary" && localSummary && localSummary.from === "stats") go("stats");
  else go("menu");
}
document.addEventListener("click", e => {
  const g = e.target.closest("[data-go]");
  if (g) {
    const [v, kind] = g.dataset.go.split(":");
    if (v === "modes") { modesKind = kind; modeSel = null; }
    go(v);
  }
  const a = e.target.closest("[data-act]");
  if (a) act({do: a.dataset.act});
});
$("back").onclick = goBack;
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && view !== "menu" && !(e.target.matches && e.target.matches("input"))) goBack();
});

// ------------------------------------------------------------------ top bar
function renderBar() {
  const g = S && S.game;
  $("back").classList.toggle("hidden", view === "menu");
  let title = TITLES[view] || "", sub = "";
  if (view === "modes") { title = modesKind === "game" ? "Play" : "Training"; sub = modesKind === "game" ? "Pick a game" : "Pick a drill"; }
  if (view === "game" && g) { title = g.title || ""; sub = g.subtitle || ""; }
  if (view === "summary") { const s = summarySource(); title = s ? s.title : "Summary"; sub = s ? [(s.names || []).join(", "), s.subtitle].filter(Boolean).join("  ·  ") : ""; }
  $("title").textContent = title;
  $("sub").textContent = sub;
  // sound on / off (the PC plays it) - on every screen
  const c = S && S.settings, ba = $("baractions");
  const want = c && c.sound_ok ? (c.sound.enabled ? "🔊" : "🔇") : "";
  if (ba.dataset.m !== want) {
    ba.dataset.m = want;
    ba.innerHTML = want ? `<button class="btn small" id="mute" aria-label="sound on / off">${want}</button>` : "";
    if (want) $("mute").onclick = () => act({do: "mute"});
  }
}

// ------------------------------------------------------------------ menu
function renderMenu() {
  const g = S && S.game;
  const running = g && !g.finished;
  $("resume").classList.toggle("hidden", !running);
  if (running) $("resume-text").textContent = `Running:  ${g.title}  ·  ${(g.players || []).map(p => p.name).join(" vs ")}`;
}
$("resume-btn").onclick = () => go("game");

// ------------------------------------------------------------------ mode select
const choiceText = c => typeof c === "boolean" ? (c ? "Yes" : "No") : String(c);
function modeList() {                   // the test mode only in developer mode (Settings)
  const dev = !!(S && S.settings && S.settings.developer);
  return ((S && S.modes) || []).filter(m => m.kind === modesKind && (dev || !m.developer));
}
function roster() { return (S && (S.players || S.roster)) || []; }
function renderModes(reset) {
  if (!S) return;
  const list = modeList();
  if (reset || !modeSel || !list.find(m => m.key === modeSel)) {
    const last = S.last_mode && S.last_mode[modesKind];
    modeSel = list.find(m => m.key === last) ? last : (list[0] && list[0].key);
  }
  const k = modesKind === "game" ? "var(--accent)" : "var(--blue)";
  $("mlist").innerHTML = list.map(m => `<button class="mcard ${m.key === modeSel ? "sel" : ""}" style="--k:${k}" data-mode="${esc(m.key)}">
      <b>${esc(m.title)}</b><small>${esc(m.description)}</small></button>`).join("");
  for (const b of $("mlist").querySelectorAll("[data-mode]")) b.onclick = () => { modeSel = b.dataset.mode; renderModes(false); };
  renderOptions();
}
// player picker: the chosen players (in throwing order) + search over every saved name
function matches(query) {
  const q = query.trim().toLowerCase(), left = roster().filter(n => !chosen[modesKind].includes(n));
  if (!q) return left.slice(0, 8);
  return left.filter(n => n.toLowerCase().startsWith(q)).concat(left.filter(n => n.toLowerCase().includes(q) && !n.toLowerCase().startsWith(q))).slice(0, 8);
}
function paintPick() {
  const sel = chosen[modesKind];
  $("selchips").innerHTML = sel.length
    ? sel.map((n, i) => `<button class="pchip on" data-unpick="${esc(n)}">${i + 1}.&nbsp; ${esc(n)} &nbsp;✕</button>`).join("")
    : '<span class="order">Nobody yet - search a name below.</span>';
  for (const b of $("selchips").querySelectorAll("[data-unpick]")) b.onclick = () => {
    chosen[modesKind] = chosen[modesKind].filter(x => x !== b.dataset.unpick);
    paintPick();
  };
  paintSuggest();
}
function paintSuggest() {
  const q = $("psearch").value.trim(), found = matches(q), box = $("suggest");
  box.innerHTML = found.map(n => `<button class="pchip" data-pick="${esc(n)}">${esc(n)}</button>`).join("");
  if (q && !roster().some(n => n.toLowerCase() === q.toLowerCase()))
    box.insertAdjacentHTML("beforeend", `<button class="pchip add" data-pick="${esc(q)}">＋ Add “${esc(q)}”</button>`);
  else if (!q && roster().length > found.length + chosen[modesKind].length)
    box.insertAdjacentHTML("beforeend", `<span class="order">… ${roster().length} saved names - type to search</span>`);
  for (const b of box.querySelectorAll("[data-pick]")) b.onclick = () => pickPlayer(b.dataset.pick);
}
function pickPlayer(name) {
  name = name.replace(/\s+/g, " ").trim().slice(0, 24);
  if (!name) return;
  const known = roster().find(n => n.toLowerCase() === name.toLowerCase());
  if (known) name = known; else act({do: "add_player", name});          // a new name is saved for good on the PC
  const sel = chosen[modesKind];
  if (!sel.includes(name)) {
    if (sel.length >= 8) { $("merr").textContent = "At most 8 players."; return; }
    sel.push(name);
  }
  $("merr").textContent = "";
  $("psearch").value = "";
  paintPick();
  $("psearch").focus();
}
function renderOptions() {
  const m = modeList().find(x => x.key === modeSel);
  const box = $("opts");
  if (!m) { box.innerHTML = '<div class="empty"><b>No modes</b>modes.py is not loaded on the PC.</div>'; return; }
  const ros = roster();
  if (!chosen[modesKind]) {
    const last = ((S.chosen || {})[modesKind] || []).filter(n => ros.includes(n));
    chosen[modesKind] = last.length ? last : (modesKind === "game" ? ros.slice(0, 2) : ros.slice(0, 1));
  }
  if (!optVals[m.key]) {
    const saved = (S.mode_options || {})[m.key] || {};
    optVals[m.key] = {};
    for (const o of m.options) optVals[m.key][o.key] = saved[o.key] !== undefined ? saved[o.key] : o.default;
  }
  const vals = optVals[m.key];
  let h = `<h3>${esc(m.title)}</h3><p class="desc">${esc(m.description)}</p>
    <div class="label">Players</div><div class="chips" id="selchips"></div>
    <input class="psearch" id="psearch" maxlength="24" autocomplete="off" autocapitalize="words" placeholder="🔍  Type a name to search or add a player">
    <div class="chips" id="suggest"></div>
    <div class="order"><button class="btn small" data-go="players">Manage players…</button></div>`;
  if (m.options.length) h += '<div class="label">Options</div>';
  for (const o of m.options) {
    const v = vals[o.key];
    let w;
    if (o.type === "bool") {
      w = `<button class="switch ${v ? "on" : ""}" data-bool="${esc(o.key)}" aria-label="${esc(o.label)}"></button>`;
    } else if (o.choices && o.choices.length) {
      const short = o.choices.length <= 6 && o.choices.map(choiceText).join("").length < 40;
      w = short ? `<div class="seg">` + o.choices.map((c, i) => `<button class="${choiceText(c) === choiceText(v) ? "on" : ""}" data-choice="${esc(o.key)}" data-i="${i}">${esc(choiceText(c))}</button>`).join("") + "</div>"
        : `<select class="sel" data-select="${esc(o.key)}">` + o.choices.map((c, i) => `<option value="${i}" ${choiceText(c) === choiceText(v) ? "selected" : ""}>${esc(choiceText(c))}</option>`).join("") + "</select>";
    } else {
      const big = (o.max ?? 999) - (o.min ?? 0) > 30;
      w = `<div class="step">${big ? `<button class="btn small" data-step="${esc(o.key)}" data-d="-10">−10</button>` : ""}
        <button class="btn small" data-step="${esc(o.key)}" data-d="-1">−</button><b>${esc(v)}</b>
        <button class="btn small" data-step="${esc(o.key)}" data-d="1">+</button>${big ? `<button class="btn small" data-step="${esc(o.key)}" data-d="10">+10</button>` : ""}</div>`;
    }
    h += `<div class="orow"><span>${esc(o.label)}</span>${w}</div>`;
  }
  h += `<div class="sticky"><div class="err" id="merr"></div>
    <button class="btn primary big" style="width:100%" id="mstart">${modesKind === "game" ? "Start ▶" : "Start training ▶"}</button></div>`;
  box.innerHTML = h;
  const opt = key => m.options.find(o => o.key === key);
  paintPick();
  $("psearch").oninput = paintSuggest;
  $("psearch").onkeydown = e => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    const q = $("psearch").value.trim();
    if (!q) return;
    const found = matches(q);
    pickPlayer((found.find(n => n.toLowerCase() === q.toLowerCase()) || found[0] || q));
  };
  for (const b of box.querySelectorAll("[data-bool]")) b.onclick = () => { vals[b.dataset.bool] = !vals[b.dataset.bool]; renderOptions(); };
  for (const b of box.querySelectorAll("[data-choice]")) b.onclick = () => { vals[b.dataset.choice] = opt(b.dataset.choice).choices[+b.dataset.i]; renderOptions(); };
  for (const s of box.querySelectorAll("[data-select]")) s.onchange = () => { vals[s.dataset.select] = opt(s.dataset.select).choices[+s.value]; };
  for (const b of box.querySelectorAll("[data-step]")) b.onclick = () => {
    const o = opt(b.dataset.step), lo = o.min ?? 0, hi = o.max ?? 999;
    vals[o.key] = Math.max(lo, Math.min(hi, (+vals[o.key] || 0) + (+b.dataset.d)));
    renderOptions();
  };
  $("mstart").onclick = async () => {
    const players = chosen[modesKind].slice();
    if (!players.length) { $("merr").textContent = "Pick at least one player."; return; }
    wantGame = true;
    if (!(await act({do: "start", mode: m.key, options: vals, players}))) wantGame = false;
  };
}

// ------------------------------------------------------------------ game
let B = null, shownDarts = [], shownTarget = undefined, cardKey = null, cardEls = [], dartEls = [], lastToast = null;
const STAT_NAMES = {avg: "Ø avg", first9: "First 9", checkout_pct: "Checkout", highest_finish: "Best out", n180: "180s",
  n140: "140+", n100: "100+", hit_rate: "Hit rate", success_rate: "Success", score: "Score", hits: "Hits",
  points: "Points", attempts: "Attempts", successes: "Checked out", best: "Best", darts: "Darts", last: "Last"};
const STAT_HIDE = new Set(["remaining", "legs", "sets", "of", "progress", "out", "checkouts"]);
function pickStats(st) {
  const ks = Object.keys(st || {}).filter(k => !STAT_HIDE.has(k) && (st[k] === null || ["number", "string"].includes(typeof st[k])));
  const order = Object.keys(STAT_NAMES).filter(k => ks.includes(k)).concat(ks.filter(k => !(k in STAT_NAMES)));
  return order.slice(0, 6).map(k => {
    const v = st[k];
    const txt = v === null ? "–" : (/(pct|rate)$/.test(k) && typeof v === "number") ? v.toFixed(0) + "%" : fmt(v);
    return [STAT_NAMES[k] || k.replace(/_/g, " "), txt];
  });
}
function ensureBoard() {
  if (B) return;
  B = drawBoard($("board"), false);
  $("board").addEventListener("click", ev => {
    const svg = $("board"), pt = svg.createSVGPoint();
    pt.x = ev.clientX; pt.y = ev.clientY;
    const p = pt.matrixTransform(svg.getScreenCTM().inverse());
    if (Math.hypot(p.x, p.y) > 1.2) return;
    const c = svgEl("circle", {cx: p.x, cy: p.y, r: 0.06, class: "ripple"}, B.fx);
    setTimeout(() => c.remove(), 400);
    act({do: "board", x: p.x, y: p.y});
  });
}
function renderTarget(label) {
  if (label === shownTarget) return;
  shownTarget = label;
  B.target.innerHTML = "";
  for (const n of $("board").querySelectorAll(".num")) n.classList.remove("gold");
  const parts = fieldParts(label);
  for (const p of parts) outline(B.target, p, "tgt-glow");
  for (const p of parts) outline(B.target, p, "tgt-core");
  if (parts.length && parts[0][2] !== null) {
    const n = SECTORS[Math.round((parts[0][2] + 9) / 18) % 20];
    const t = $("board").querySelector(`.num[data-n="${n}"]`);
    if (t) t.classList.add("gold");
  }
}
function renderDarts(g) {
  const darts = g.darts || [], key = darts.map(d => `${d.label}@${d.x},${d.y}`);
  const isNew = key.length === shownDarts.length + 1 && shownDarts.every((k, i) => k === key[i]);
  shownDarts = key;
  B.faded.innerHTML = "";
  for (const h of g.faded || []) if (h.x !== null)
    svgEl("circle", {cx: h.x, cy: h.y, r: 0.027, fill: "#9e9e9e", "fill-opacity": 0.55, stroke: "#333", "stroke-width": 0.005}, B.faded);
  B.darts.innerHTML = "";
  const r = 0.038;
  darts.forEach((h, i) => {
    if (h.x === null) return;
    const grp = svgEl("g", isNew && i === darts.length - 1 ? {class: "drop"} : {}, B.darts);
    const ring = g.selected === i ? "#2196f3" : (h.close ? "#ff9800" : "black");
    svgEl("circle", {cx: h.x, cy: h.y, r: r * 1.6, fill: "none", stroke: "#ffd400", "stroke-width": 0.008}, grp);
    svgEl("circle", {cx: h.x, cy: h.y, r, fill: "#ffd400", stroke: ring, "stroke-width": ring === "black" ? 0.008 : 0.014}, grp);
    svgEl("text", {x: h.x, y: h.y + 0.017, "font-size": 0.05, "font-weight": "bold", "text-anchor": "middle", fill: "black"}, grp).textContent = i + 1;
    for (const [col, d] of [["black", 0.006], ["white", 0]])
      svgEl("text", {x: h.x + r * 1.9 + d, y: h.y - r * 1.2 + d, "font-size": 0.075, "font-weight": "bold", fill: col}, grp).textContent = h.label;
  });
  return isNew;
}
function renderCards(g) {
  const players = g.players || [];
  const key = players.map(p => p.name).join("|");
  const box = $("cards");
  if (key !== cardKey) {
    cardKey = key;
    box.innerHTML = "";
    cardEls = players.map(() => {
      const c = document.createElement("div");
      c.className = "pcard";
      c.innerHTML = '<div class="bar"></div><div class="nm"></div><div class="main"></div><div class="sb"></div><div class="st"></div>';
      box.appendChild(c);
      return {c, nm: c.querySelector(".nm"), main: c.querySelector(".main"), sb: c.querySelector(".sb"), st: c.querySelector(".st"), mainText: null};
    });
  }
  players.forEach((p, i) => {
    const e = cardEls[i];
    const win = g.finished && g.winner && String(g.winner).split(" & ").includes(p.name);
    e.c.classList.toggle("active", !!p.active && !g.finished);
    e.c.classList.toggle("winner", !!win);
    e.nm.textContent = p.name;
    e.sb.textContent = p.sub || "";
    const m = fmt(p.main);
    if (m !== e.mainText) {
      const first = e.mainText === null;
      e.mainText = m;
      e.main.textContent = m;
      if (!first) { e.main.classList.remove("pop"); void e.main.offsetWidth; e.main.classList.add("pop"); }
    }
    e.st.innerHTML = pickStats(p.stats).map(([k, v]) => `<div>${esc(v)}<small>${esc(k)}</small></div>`).join("");
    if (p.active && !g.finished && players.length > 3) e.c.scrollIntoView({block: "nearest", behavior: "smooth"});
  });
}
const CRICKET_SYM = ["·", "/", "✕", "✓"];
function renderCricket(g) {
  const box = $("cricket"), cr = g.cricket;
  document.querySelector(".game").classList.toggle("crick", !!cr);
  box.classList.toggle("hidden", !cr);
  if (!cr) { box.dataset.key = ""; return; }
  const players = g.players || [], n = cr.numbers.length;
  const key = players.map(p => p.name).join("|") + "#" + cr.numbers.join(",");
  if (box.dataset.key !== key) {                      // (re)build the grid
    box.dataset.key = key;
    box.style.gridTemplateColumns = `minmax(48px, .6fr) repeat(${players.length}, minmax(0, 1fr))`;
    box.style.setProperty("--cr-fs", (n <= 8 ? 40 : n <= 12 ? 30 : n <= 16 ? 24 : 19) + "px");
    box.innerHTML = '<div></div>' + players.map(() => '<div class="ch"></div>').join("") +
      cr.numbers.map(num => `<div class="cn">${esc(num)}</div>` + players.map(() => '<div class="cm"></div>').join("")).join("");
  }
  const kids = box.children, cols = players.length + 1;
  players.forEach((p, i) => {
    const h = kids[1 + i];
    h.textContent = p.name;
    h.classList.toggle("on", !!p.active && !g.finished);
  });
  cr.numbers.forEach((_, r) => {
    const marks = players.map((_, pi) => cr.marks[pi][r]);
    const dead = marks.every(m => m >= 3);
    const base = cols * (r + 1);
    kids[base].classList.toggle("dead", dead);
    marks.forEach((m, pi) => {
      const c = kids[base + 1 + pi], t = CRICKET_SYM[Math.min(m, 3)];
      if (c.textContent !== t) c.textContent = t;
      c.classList.toggle("closed", m >= 3);
      c.classList.toggle("part", m > 0 && m < 3);
      c.classList.toggle("dead", dead || m === 0);
    });
  });
}
function renderGame() {
  const g = S && S.game;
  if (!g) { $("tt").textContent = "No game running"; return; }
  ensureBoard();
  renderTarget(g.finished ? null : g.target);
  const isNew = renderDarts(g);
  renderCards(g);
  renderCricket(g);
  const active = (g.players || []).find(p => p.active);
  let tt = active ? active.name : "";
  if (g.round) tt += typeof g.round === "number" ? `  ·  Round ${g.round}` : `  ·  ${g.round}`;
  if (g.bust) tt += "  –  BUST";
  if (g.finished) tt = g.winner && g.kind === "game" ? `🏆 ${g.winner} wins!` : "Session complete";
  $("tt").textContent = tt;
  if (!dartEls.length) {
    for (let i = 0; i < 3; i++) {
      const b = document.createElement("button");
      b.className = "dart";
      b.onclick = () => act({do: "select", i});
      $("darts").appendChild(b);
      dartEls.push(b);
    }
  }
  const darts = g.darts || [];
  dartEls.forEach((b, i) => {
    const h = darts[i];
    b.className = "dart" + (h ? " has" : "") + (h && g.selected === i ? " sel" : h && g.bust ? " bust" : h && h.close ? " close" : "");
    if (h && isNew && i === darts.length - 1 && g.selected !== i) b.classList.add("flash");
    b.innerHTML = h ? `${esc(h.label)}<small>${esc(h.note || "")}</small>` : "–<small></small>";
  });
  $("total").textContent = g.turn_total || "";
  $("hint").textContent = g.finished ? "" : (g.hint || "");
  $("finbar").classList.toggle("hidden", !g.finished);
  $("tosummary").classList.toggle("hidden", !(g.kind === "training"));
  const st = S.status || {};
  $("status").textContent = st.text || "";
  $("status").style.color = st.color || "";
  // a small toast for the big moments (180, leg / set / game won, checkout, session done)
  const ev = g.event || null;
  const darts_total = (g.players || []).reduce((a, p) => a + ((p.stats && p.stats.darts) || 0), 0);
  const tkey = ev ? `${darts_total}|${ev.type}|${ev.text}` : null;
  if (tkey && tkey !== lastToast) {
    const first = lastToast === null;
    lastToast = tkey;
    const colors = {"180": "var(--gold)", leg_won: "var(--accent)", set_won: "var(--accent)", game_won: "var(--gold)", finished: "var(--blue)"};
    let type = ev.type;
    if (type === "hit_target" && g.key === "checkout" && /checked out/i.test(ev.text || "")) type = "leg_won";
    if (!first && colors[type]) toast((type === "game_won" ? "🏆 " : "") + (ev.text || type), colors[type]);
  }
}
$("rematch").onclick = () => act({do: "rematch"});
$("tosummary").onclick = () => {
  if (S && S.session) openSession({id: S.session, from: "game"});
};

// ------------------------------------------------------------------ summary (heatmap + numbers)
let HB = null;
function summarySource() {
  if (localSummary) return localSummary;
  return S && S.summary;
}
function targetRows(st) {
  if (Array.isArray(st.per_target)) return st.per_target;
  const rows = Object.entries(st.per_target || {}).map(([label, v]) => ({label, hits: v.hits, count: v.darts,
    text: `${v.hits}/${v.darts}  ·  ${Math.round(100 * (v.rate || 0))}%`}));
  const order = l => { const u = l.toUpperCase(); const n = parseInt("TDS".includes(u[0]) ? u.slice(1) : u, 10);
    return u === "BULL" || u === "25" ? 99 : (Number.isNaN(n) ? 100 : n); };
  rows.sort((a, b) => order(a.label) - order(b.label));
  if (rows.length > 2) return rows;
  const seg = st.per_segment || {}, total = Object.values(seg).reduce((a, b) => a + b, 0);
  const fields = Object.entries(seg).sort((a, b) => b[1] - a[1])
    .map(([label, v]) => ({label, hits: v, count: total, text: `${v}  ·  ${Math.round(100 * v / total)}%`}));
  return rows.length && fields.length ? rows.concat([{label: "§Fields hit"}], fields) : rows.concat(fields);
}
function sessionUrl(s) {
  const sid = s.session || s.id, q = `session=${encodeURIComponent(sid)}` + (s.player ? `&player=${encodeURIComponent(s.player)}` : "");
  return q;
}
async function openSession(info) {
  // info: {id, player?, from} - a session of S.sessions or "all" (+ player)
  const meta = (S.sessions || []).find(x => x.id === info.id) || {};
  localSummary = Object.assign({}, meta, info, {session: info.id, stats: null,
    title: info.player ? `All darts – ${info.player}` : (meta.title || "Session"),
    subtitle: info.player ? "" : (meta.subtitle || ""), names: info.player ? [info.player] : meta.names});
  if (info.player) localSummary.key = null;
  summaryKey = null;
  go("summary");
}
function localRev(s) {
  if (s.player) return S.all_rev || 0;
  return ((S.sessions || []).find(x => x.id === s.session) || {}).rev || 0;
}
async function loadLocalStats(s) {
  // the numbers of a session the phone opened itself (statistics screen) - again after every change
  try {
    const r = await fetch("/session?" + sessionUrl({session: s.session}), {cache: "no-store"});
    const d = await r.json();
    if (localSummary === s) {
      s.stats = s.player ? (d.players || {})[s.player] : d.all;
      s.count = (s.stats || {}).count;
      renderSummary();
    }
  } catch (e) { toast("could not load the session", "var(--red)"); }
}
function renderSummary() {
  const s = summarySource();
  if (!s) return;
  if (!HB) { drawBoard($("heatboard"), true); HB = true; }
  const st = s.stats || {};
  const n = st.count ?? s.count ?? 0;
  const q = s.heatmap ? s.heatmap.replace(/^\/heatmap\.png\?/, "") : sessionUrl(s) + `&v=${localRev(s)}`;
  const key = q;
  if (key !== summaryKey) {
    summaryKey = key;
    if (s === localSummary) loadLocalStats(s);      // new darts / a correction: the numbers again too
    const img = $("heatimg");
    img.classList.remove("ready");
    $("heatwait").textContent = "drawing the heatmap…";
    $("heatwait").classList.remove("hidden");
    img.onload = () => { img.classList.add("ready"); $("heatwait").classList.add("hidden"); };
    img.onerror = () => { $("heatwait").textContent = "no heatmap for this session"; };
    img.src = "/heatmap.png?" + q + "&size=800";
    $("savepng").href = "/heatmap.png?" + q + "&size=1000&board=1";
    $("savepng").download = `heatmap_${(s.title || "session").replace(/[^\w-]+/g, "_")}.png`;
  }
  $("s-count").textContent = s.stats ? fmt(n) : "…";
  const noTargets = st.per_target && !Array.isArray(st.per_target) && !Object.keys(st.per_target).length;
  $("s-rate").textContent = noTargets || st.hit_rate === null || st.hit_rate === undefined ? "–" : Math.round(st.hit_rate * (st.hit_rate <= 1 ? 100 : 1)) + " %";
  $("s-spread").textContent = st.spread_mm === null || st.spread_mm === undefined ? "–" : Math.round(st.spread_mm) + " mm";
  const off = st.offset_mm;
  const cmp = $("compass");
  cmp.innerHTML = "";
  svgEl("circle", {cx: 0, cy: 0, r: 0.9, fill: "none", stroke: "#2f3540", "stroke-width": 0.08}, cmp);
  svgEl("path", {d: "M0 -0.8V0.8M-0.8 0H0.8", stroke: "#2f3540", "stroke-width": 0.05}, cmp);
  // the offset arrow on the board when the whole session had one target
  const old = $("heatboard").querySelector(".arrow");
  if (old) old.remove();
  if (off && off.length === 2) {
    const mag = Math.hypot(off[0], off[1]);
    $("s-off").textContent = Math.round(mag) + " mm";
    $("s-offtext").textContent = "average offset: " + (st.offset_text || "");
    if (mag >= 0.5) {
      const k = 0.75 / Math.max(mag, 20);
      svgEl("line", {x1: 0, y1: 0, x2: off[0] * k, y2: off[1] * k, stroke: "#7fd6ff", "stroke-width": 0.14, "stroke-linecap": "round"}, cmp);
      const c = fieldCenter(s.target);
      if (c) {
        const g = svgEl("g", {class: "arrow"}, $("heatboard"));
        const ex = c[0] + 2 * off[0] / 170, ey = c[1] + 2 * off[1] / 170;
        svgEl("line", {x1: c[0], y1: c[1], x2: ex, y2: ey, stroke: "#000", "stroke-width": 0.022, "stroke-linecap": "round"}, g);
        svgEl("line", {x1: c[0], y1: c[1], x2: ex, y2: ey, stroke: "#7fd6ff", "stroke-width": 0.012, "stroke-linecap": "round"}, g);
        svgEl("circle", {cx: ex, cy: ey, r: 0.018, fill: "#7fd6ff", stroke: "#000", "stroke-width": 0.006}, g);
      }
    }
  } else {
    $("s-off").textContent = "–";
    $("s-offtext").textContent = "average offset (no targets)";
  }
  svgEl("circle", {cx: 0, cy: 0, r: 0.12, fill: "#ffd400"}, cmp);
  const rows = s.stats ? targetRows(st) : [];
  $("trows").innerHTML = rows.length ? rows.slice(0, 40).map(r => r.label.startsWith("§")
      ? `<div class="label" style="margin:12px 0 4px">${esc(r.label.slice(1))}</div>`
      : `<div class="trow"><b>${esc(r.label)}</b><div class="pb"><i style="width:${r.count ? Math.round(100 * r.hits / r.count) : 0}%"></i></div><small>${esc(r.text || "")}</small></div>`).join("")
    : `<div class="status" style="padding:8px 0">${s.stats ? "No per-target numbers for this session." : "loading…"}</div>`;
  $("again").disabled = !s.key;
  renderSummaryExtras(s, st);
}

// ---- tooltips: any element with data-tip shows its text on hover / keyboard focus / tap
const tipEl = document.createElement("div");
tipEl.id = "tip"; tipEl.className = "hidden"; document.body.appendChild(tipEl);
function showTip(el) {
  tipEl.textContent = el.dataset.tip;
  tipEl.classList.remove("hidden");
  const r = el.getBoundingClientRect(), w = tipEl.offsetWidth, h = tipEl.offsetHeight;
  let x = Math.min(Math.max(8, r.left + r.width / 2 - w / 2), innerWidth - w - 8);
  let y = r.top - h - 8;
  if (y < 8) y = r.bottom + 8;
  tipEl.style.left = x + "px"; tipEl.style.top = y + "px";
}
function hideTip() { tipEl.classList.add("hidden"); }
document.addEventListener("mouseover", e => { const t = e.target.closest && e.target.closest("[data-tip]"); t ? showTip(t) : hideTip(); });
document.addEventListener("focusin", e => { const t = e.target.closest && e.target.closest("[data-tip]"); if (t) showTip(t); });
document.addEventListener("focusout", hideTip);
document.addEventListener("click", e => { const t = e.target.closest && e.target.closest("[data-tip]"); t ? showTip(t) : hideTip(); });   // phone: tap
document.addEventListener("scroll", hideTip, true);

// ---- a game's summary: who's heatmap, more numbers, every round
const dartKind = l => { const u = String(l || "").toUpperCase(); return u === "BULL" || u === "DB" ? "bull" : u === "25" || u === "SB" ? "sbull"
  : u[0] === "T" && /^\d+$/.test(u.slice(1)) ? "t" : u[0] === "D" && /^\d+$/.test(u.slice(1)) ? "d" : /^(MISS|0|OUT|-)?$/.test(u) ? "miss" : "s"; };
const dartTip = (d, target) => {
  const u = String(d.label || "").toUpperCase(), k = dartKind(u), n = u.replace(/^[TDS]/, "");
  const what = {t: `triple ${n}`, d: `double ${n}`, bull: "bullseye (double 25)", sbull: "single bull (25)", miss: "missed the board / no score", s: `single ${n}`}[k];
  return `${d.label || "miss"}: ${what} = ${d.points} points` + (target ? ` · aimed at ${target}` : "") + (d.hit === true ? " · hit" : d.hit === false ? " · missed the target" : "");
};
function renderSummaryExtras(s, st) {
  // who's heatmap
  const names = s.names || [], sel = $("heatsel");
  if (s === localSummary && s.rounds && names.length > 1) {
    sel.classList.remove("hidden");
    sel.innerHTML = [["", "Both players"]].concat(names.map(n => [n, n])).map(([v, l]) =>
      `<button data-p="${esc(v)}" class="${(s.player || "") === v ? "on" : ""}" data-tip="${v ? "Only the darts of " + esc(v) : "All darts of every player in one heatmap"}">${esc(l)}</button>`).join("");
    for (const b of sel.querySelectorAll("button")) b.onclick = () => { s.player = b.dataset.p || null; s.stats = null; renderSummary(); };
  } else sel.classList.add("hidden");

  const rounds = (s.rounds || []).filter(r => !s.player || r.player === s.player);
  const xc = [], num = (v, d = 1) => (+v).toFixed(d).replace(/\.0+$/, "");
  if (s.stats) {
    if (st.points) xc.push([fmt(st.points), "points scored", "All points of the selected darts added up (a bust scores 0 in X01)."]);
    if (st.per_dart !== null && st.per_dart !== undefined) xc.push([num(st.per_dart, 2), "points per dart", "Average points of one dart. Multiply by 3 for the classic 3-dart average."]);
    if (st.count) {
      xc.push([fmt(st.triples), "triples", "Darts that landed in the triple ring (T1–T20)."]);
      xc.push([fmt(st.doubles), "doubles", "Darts that landed in a double ring (D1–D20), not counting the bullseye."]);
      xc.push([fmt(st.bulls), "bulls", "Darts in the bull: the outer 25 and the bullseye (50)."]);
      xc.push([fmt(st.misses), "misses", "Darts that scored nothing: off the board or no field recognised."]);
    }
    if (st.best_dart && st.best_dart[1]) xc.push([st.best_dart[0], "best dart", `Highest scoring single dart (${st.best_dart[1]} points).`]);
    if (st.mean_dist_mm !== null && st.mean_dist_mm !== undefined) xc.push([Math.round(st.mean_dist_mm) + " mm", "avg distance to target", "Mean distance of the darts from the centre of their target. Lower is more accurate."]);
    if (st.r50_mm !== null && st.r50_mm !== undefined) xc.push([Math.round(st.r50_mm) + " mm", "r50 (half the darts)", "Radius around your mean landing point that contains half of your darts. Your typical grouping."]);
    if (st.r90_mm !== null && st.r90_mm !== undefined) xc.push([Math.round(st.r90_mm) + " mm", "r90 (90% of darts)", "Radius around your mean landing point that contains 90% of your darts. Shows how bad the wild ones are."]);
  }
  if (rounds.length) {
    const pts = rounds.map(r => r.points), tot = pts.reduce((a, b) => a + b, 0);
    xc.push([rounds.length, "rounds", "A round (visit) is up to 3 darts of one player in a row."]);
    if (tot) {
      xc.push([num(tot / rounds.length), "points per round", "Average score of a round of 3 darts (busts count as 0)."]);
      xc.push([Math.max(...pts), "best round", "Highest score of a single round."]);
      const c = (lo, hi) => pts.filter(p => p >= lo && p < hi).length;
      xc.push([c(180, 181), "180s", "Rounds with the maximum score of 180 (three triple 20s)."]);
      xc.push([c(140, 180), "140+", "Rounds scoring 140 to 179."]);
      xc.push([c(100, 140), "100+", "Rounds scoring 100 to 139 (a “ton”)."]);
      xc.push([c(60, 100), "60–99", "Solid rounds scoring 60 to 99."]);
    }
    const busts = rounds.filter(r => r.bust).length;
    if (rounds.some(r => r.remaining !== null)) xc.push([busts, "busts", "Rounds where the player scored too much (or left 1 / no double) and the score did not count."]);
  }
  $("xcards").innerHTML = xc.map(([v, c, t]) => `<div class="scard" data-tip="${esc(t)}" tabindex="0"><b>${esc(v)}</b><small>${esc(c)}</small></div>`).join("");

  // round by round
  const box = $("rounds");
  if (!rounds.length) { box.innerHTML = ""; return; }
  const multi = new Set(rounds.map(r => r.player)).size > 1, hasRem = rounds.some(r => r.remaining !== null);
  const legs = new Set(rounds.map(r => r.leg)).size > 1;
  let h = `<div class="label" style="margin-top:22px">Round by round (${rounds.length})</div><div class="tblw"><table class="tbl rnd"><thead><tr>
    ${legs ? '<th data-tip="Leg of the game">Leg</th>' : ""}<th data-tip="Round number of that player in the leg">#</th>${multi ? "<th>Player</th>" : ""}<th data-tip="The darts of the round in order. Gold = triple, blue = double, green = bull, red = miss. Hover a dart for details.">Darts</th>
    <th data-tip="Points scored in the round">Score</th>${hasRem ? '<th data-tip="Points left after the round">Left</th>' : ""}</tr></thead><tbody>`;
  for (const r of rounds) {
    const chips = r.darts.map(d => `<span class="chip ${dartKind(d.label)} ${d.hit === false ? "off" : ""}" data-tip="${esc(dartTip(d, d.target))}" tabindex="0">${esc(d.label || "–")}</span>`).join("");
    const tag = r.finish ? ` <span class="chip fin" data-tip="Checkout! This round finished the leg from ${r.finish}.">OUT ${r.finish}</span>` : r.bust ? ' <span class="chip miss" data-tip="Bust: the score did not count.">BUST</span>' : "";
    h += `<tr>${legs ? `<td>${r.leg + 1}</td>` : ""}<td>${r.n}</td>${multi ? `<td>${esc(r.player)}</td>` : ""}<td>${chips}${tag}</td>
      <td><b class="${r.points >= 100 ? "won" : ""}">${r.points}</b></td>${hasRem ? `<td>${r.remaining === null ? "–" : r.remaining}</td>` : ""}</tr>`;
  }
  box.innerHTML = h + "</tbody></table></div>";
}
$("again").onclick = () => {
  const s = summarySource();
  if (!s || !s.key) return;
  wantGame = true;
  act({do: "start", mode: s.key, options: s.options || {}, players: s.names || []});
};

// ------------------------------------------------------------------ statistics (history.db on the PC: /api/stats)
const stF = {player: "", scope: "all", mode: ""};
let stData = null, stRev = -1, stTimer = null;
async function loadStats() {
  const q = new URLSearchParams(stF);
  try {
    const r = await fetch("/api/stats?" + q, {cache: "no-store"});
    const d = await r.json();
    stData = r.ok ? d : {error: d.error || "not available"};
  } catch (e) { stData = {error: "no connection to the game"}; }
  stRev = S ? S.history_rev : -1;
  if (view === "stats") drawStats();
}
function renderStats() { drawStats(); loadStats(); }
function maybeReloadStats() {          // a game was saved / deleted on the PC: fresh numbers (not on every dart at once)
  if (view !== "stats" || !S || S.history_rev === stRev) return;
  clearTimeout(stTimer);
  stTimer = setTimeout(loadStats, 800);
}
const f1 = (v, d = 1, pct = false) => v === null || v === undefined ? "–"
  : (typeof v === "number" && !Number.isInteger(v) ? v.toFixed(d) : String(v)) + (pct ? "%" : "");
function modeTitle(key, title) {
  if (key === "x01") return "X01";
  const m = ((S && S.modes) || []).find(x => x.key === key);
  return m ? m.title : (title || key);
}
const TIPS = {
  "won–lost": "Finished games against other players that you won / lost. Solo games and training are not counted.",
  "darts thrown": "Every dart thrown in the selected games and time span.",
  "hit rate": "Share of darts that hit their target field. Only counts modes with a target (training), not plain X01.",
  "finished": "Games played to the end. The rest were stopped early.",
  "3-dart average": "Average points per 3 darts over all X01 legs (busts count as 0). The most common measure of X01 strength.",
  "first 9 average": "Average of the first 3 visits (9 darts) of each leg - your scoring power before the checkout phase.",
  "best game average": "Highest 3-dart average you reached in a single X01 game (at least 3 visits).",
  "checkouts": "How often you finished a leg when a one-dart finish was on (hits/attempts).",
  "180s": "Visits with the maximum score of 180 (three triple 20s).",
  "highest finish": "Biggest score you ever checked out with.",
  "best leg": "Fewest darts needed to win a leg.",
  "highest visit": "Best score of a single visit of three darts.",
};
const tipFor = cap => TIPS[Object.keys(TIPS).find(k => String(cap).toLowerCase().startsWith(k))] || "";
function card(v, cap, cls = "", tip = tipFor(cap)) {
  return `<div class="scard ${cls}"${tip ? ` data-tip="${esc(tip)}" tabindex="0"` : ""}><b>${esc(v)}</b><small>${esc(cap)}</small></div>`;
}
function drawStats() {
  const box = $("statsbox"), d = stData;
  if (!d) { box.innerHTML = '<div class="empty" style="margin-top:20px">loading…</div>'; return; }
  if (d.error) { box.innerHTML = `<div class="empty" style="margin-top:20px"><b>No statistics</b>${esc(d.error)}</div>`; return; }
  stF.player = d.player || ""; stF.scope = d.scope; stF.mode = d.mode || "";
  let h = `<div class="filters">
    <select class="sel" id="f-player"><option value="">Overview – all players</option>${d.names.map(n =>
      `<option ${n === d.player ? "selected" : ""}>${esc(n)}</option>`).join("")}</select>
    <select class="sel" id="f-scope">${d.scopes.map(([k, l]) => `<option value="${k}" ${k === d.scope ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>
    <select class="sel" id="f-mode"><option value="">All modes</option>${d.modes.map(([k, t]) =>
      `<option value="${esc(k)}" ${k === d.mode ? "selected" : ""}>${esc(modeTitle(k, t))}</option>`).join("")}</select>
    <button class="btn small" id="f-reload" aria-label="reload">↻</button></div>`;
  if (!d.total) h += '<div class="empty" style="margin-top:20px"><div style="font-size:42px">📊</div><b>No games yet</b>Play or train – every game is saved for good, with every dart.</div>';
  else h += d.player ? playerHtml(d) : overviewHtml(d);
  box.innerHTML = h;
  $("f-player").onchange = e => { stF.player = e.target.value; stF.mode = ""; loadStats(); };
  $("f-scope").onchange = e => { stF.scope = e.target.value; loadStats(); };
  $("f-mode").onchange = e => { stF.mode = e.target.value; loadStats(); };
  $("f-reload").onclick = loadStats;
  for (const r of box.querySelectorAll("[data-pl]")) r.onclick = () => { stF.player = r.dataset.pl; stF.mode = ""; loadStats(); $("v-stats").scrollTop = 0; };
  for (const r of box.querySelectorAll("[data-mf]")) r.onclick = () => { stF.mode = r.dataset.mf; loadStats(); };
  for (const r of box.querySelectorAll("[data-game]")) r.onclick = () => openGame(+r.dataset.game);
  for (const b of box.querySelectorAll("[data-del]")) b.onclick = async e => {
    e.stopPropagation();
    if (confirm(`Delete ${b.dataset.t}? This cannot be undone.`) && await act({do: "delete_game", id: +b.dataset.del})) {
      toast("Game deleted"); setTimeout(loadStats, 400);
    }
  };
  const hb = $("st-heat");
  if (hb) hb.onclick = () => {
    const st = d.stats;
    localSummary = {session: st.heat, id: st.heat, player: null, from: "stats", key: null, stats: null,
      title: `${st.name} – ${(d.scopes.find(s => s[0] === d.scope) || [, ""])[1]}`, names: [st.name],
      subtitle: `${st.darts} darts in ${st.games} games` + (d.mode ? " · " + modeTitle(d.mode) : "")};
    summaryKey = null; go("summary");
  };
}
function overviewHtml(d) {
  let h = '<div class="label">Players</div>';
  if (!d.players.length) return h + '<div class="status">No games in this selection.</div>' + gamesHtml(d.games, "Games", null);
  h += `<div class="tblw"><table class="tbl"><thead><tr><th>Player</th><th>Games</th><th>W–L</th><th>Win</th>
    <th data-tip="3-dart average over all X01 games">Ø 3-dart</th><th data-tip="Best 3-dart average of a single game">Best Ø</th><th data-tip="Visits of 180 per player">180s</th>
    <th data-tip="Highest finish (checkout) ever">Hi out</th><th data-tip="Fewest darts to win a leg">Best leg</th><th data-tip="Share of darts that hit their target (training modes)">Hit</th></tr></thead><tbody>` +
    d.players.map(st => { const x = st.x01 || {};
      return `<tr data-pl="${esc(st.name)}"><td>${esc(st.name)}</td><td>${st.games}</td><td>${st.won}–${st.lost}</td>
        <td>${f1(st.win_rate, 0, true)}</td><td>${f1(x.avg)}</td><td>${f1(x.best_avg)}</td><td>${f1(x.n180)}</td>
        <td>${x.highest_finish || "–"}</td><td>${f1(x.best_leg)}</td><td>${f1(st.hit_rate, 0, true)}</td></tr>`; }).join("") +
    '</tbody></table></div><p class="note">Tap a player for everything about them. W–L: finished games against others.</p>';
  return h + gamesHtml(d.games, "Games", null);
}
function playerHtml(d) {
  const st = d.stats;
  if (!st.games) return `<div class="empty" style="margin-top:20px"><b>No games of ${esc(d.player)} here</b>Choose another time span or mode.</div>`;
  const when = st.first.slice(0, 10) === st.last.slice(0, 10) ? st.first.slice(0, 10) : `${st.first.slice(0, 10)} – ${st.last.slice(0, 10)}`;
  let h = `<div class="phead"><h2>${esc(st.name)}</h2><small>${st.games} games · ${when}</small>
    ${st.heat ? '<button class="btn primary" id="st-heat">🎯 Heatmap</button>' : ""}</div><div class="scards wide">` +
    card(st.multi ? `${st.won}–${st.lost}` : "–", st.multi ? `won–lost (${f1(st.win_rate, 0, true)})` : "won–lost", "gold") +
    card(st.darts, "darts thrown") +
    card(f1(st.hit_rate, 0, true), st.target_darts ? `hit rate (${st.hits}/${st.target_darts})` : "hit rate", "cyan") +
    card(st.finished, `finished (${st.games - st.finished} not)`) + "</div>";
  const x = st.x01;
  if (x) {
    h += '<div class="label">X01</div><div class="scards wide">' +
      card(f1(x.avg, 2), "3-dart average", "green") + card(f1(x.first9, 2), "first 9 average") +
      card(f1(x.best_avg, 2), "best game average") + card(f1(x.checkout_pct, 1, true), `checkouts (${x.co_hits}/${x.co_attempts})`, "cyan") +
      card(x.n180, "180s", x.n180 ? "gold" : "") + card(x.highest_finish || "–", "highest finish") +
      card(f1(x.best_leg), `best leg · Ø ${f1(x.avg_leg)}`) + card(x.highest_visit, "highest visit") + "</div>" +
      `<div class="line">${[["140+", x.n140, "Visits scoring 140-179"], ["100+", x.n100, "Visits scoring 100-139"], ["60+", x.n60, "Visits scoring 60-99"],
        ["26s", x.n26, "Visits of exactly 26 (the classic 'bed and breakfast' score)"], ["busts", x.busts, "Visits where the score did not count (too much, or left 1 / no double)"],
        ["visits", x.visits, "Number of 3-dart visits thrown"], ["legs won", x.legs_won, "Legs you won"]]
        .map(([k, v, t]) => `<span data-tip="${t}" tabindex="0">${k}: ${v}</span>`).join(" · ")}</div>`;
    const fin = Object.entries(x.finishes || {}).map(([k, v]) => [+k, v]).sort((a, b) => b[0] - a[0]).slice(0, 12);
    if (fin.length) h += `<div class="line">Finishes: ${fin.map(([k, v]) => k + (v > 1 ? " ×" + v : "")).join(" · ")}</div>`;
  }
  if (st.trend.length >= 2) {
    const onlyX = st.trend.every(t => t.mode === "x01");
    h += `<div class="label">Trend – ${onlyX ? "3-dart average per game" : "X01 average / training hit % per game"}</div>` + trendSvg(st.trend);
  }
  h += '<div class="two"><div><div class="label">Modes</div><div class="tblw"><table class="tbl"><thead><tr><th>Mode</th><th>Games</th><th>Won</th><th>Best</th><th>Average</th></tr></thead><tbody>' +
    st.per_mode.map(m => `<tr data-mf="${esc(m.mode)}"><td>${esc(modeTitle(m.mode, m.title))}</td><td>${m.games}</td><td>${m.won}</td><td>${esc(m.best_text || "–")}</td><td>${esc(m.avg_text || "–")}</td></tr>`).join("") +
    '</tbody></table></div></div><div><div class="label">Head to head</div>' +
    (st.opponents.length ? '<div class="tblw"><table class="tbl"><thead><tr><th>Against</th><th>Games</th><th>Won</th><th>Lost</th></tr></thead><tbody>' +
      st.opponents.map(o => `<tr data-pl="${esc(o.name)}"><td>${esc(o.name)}</td><td>${o.games}</td><td>${o.won}</td><td>${o.lost}</td></tr>`).join("") + "</tbody></table></div>"
      : '<div class="status">No finished games against others.</div>') + "</div></div>";
  if (st.top_fields.length) h += `<div class="line">Most hit: ${st.top_fields.map(([l, n]) => `${esc(l)} ×${n}`).join("  ")}</div>`;
  return h + gamesHtml(st.recent, `Games of ${st.name}`, st.name);
}
function trendSvg(trend) {
  const W = 600, H = 170, L = 34, Rp = 54, T = 16, Bt = 24;
  const vals = trend.map(t => t.value);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 1) { lo -= 1; hi += 1; }
  const sp = hi - lo; lo -= sp * 0.12; hi += sp * 0.12;
  const X = i => L + 6 + i * (W - L - Rp - 12) / Math.max(1, vals.length - 1);
  const Y = v => H - Bt - (v - lo) / (hi - lo) * (H - Bt - T);
  const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
  const best = vals.indexOf(Math.max(...vals));
  let s = `<div class="trend"><svg viewBox="0 0 ${W} ${H}">
    <line x1="${L}" x2="${W - Rp}" y1="${Y(mean)}" y2="${Y(mean)}" stroke="#5b626e" stroke-dasharray="4 4"/>
    <text x="${W - Rp + 6}" y="${Y(mean) + 4}" fill="#8b93a1" font-size="11">Ø ${mean.toFixed(1)}</text>`;
  if (vals.length >= 6) {
    const roll = vals.map((_, i) => { const a = vals.slice(Math.max(0, i - 4), i + 1); return a.reduce((p, q) => p + q, 0) / a.length; });
    s += `<polyline fill="none" stroke="#ffd400" stroke-width="2" points="${roll.map((v, i) => `${X(i)},${Y(v)}`).join(" ")}"/>`;
  }
  s += `<polyline fill="none" stroke="#4caf50" stroke-width="2" points="${vals.map((v, i) => `${X(i)},${Y(v)}`).join(" ")}"/>`;
  s += vals.map((v, i) => `<circle cx="${X(i)}" cy="${Y(v)}" r="${i === best ? 5 : 3}" fill="${i === best ? "#ffd400" : "#8be08f"}"/>`).join("");
  s += `<text x="${X(best)}" y="${Y(vals[best]) - 9}" fill="#ffd400" font-size="11" font-weight="bold" text-anchor="middle">${vals[best].toFixed(1)}</text>
    <text x="${L}" y="${H - 6}" fill="#5b626e" font-size="11">${esc(trend[0].date.slice(0, 10))}</text>
    <text x="${W - Rp}" y="${H - 6}" fill="#5b626e" font-size="11" text-anchor="end">${esc(trend[trend.length - 1].date.slice(0, 10))}</text>
    <text x="${L - 4}" y="${Y(Math.max(...vals)) + 4}" fill="#5b626e" font-size="11" text-anchor="end">${Math.max(...vals).toFixed(0)}</text>
    <text x="${L - 4}" y="${Y(Math.min(...vals)) + 4}" fill="#5b626e" font-size="11" text-anchor="end">${Math.min(...vals).toFixed(0)}</text>`;
  if (vals.length >= 6) s += `<text x="${L + 4}" y="12" fill="#8b93a1" font-size="11">green: each game · gold: Ø of 5 games</text>`;
  return s + "</svg></div>";
}
function gamesHtml(games, title, me) {
  let h = `<div class="label">${esc(title)} (${games.length})</div>`;
  if (!games.length) return h + '<div class="status">No games.</div>';
  return h + games.map(g => {
    const names = g.players.map(p => p.name);
    const res = g.finished && g.winner && names.length > 1 ? `🏆 ${g.winner}` : g.finished ? "finished" : "not finished";
    const mine = me ? g.players.find(p => p.name.toLowerCase() === me.toLowerCase()) : null;
    let det = "";
    if (mine) {
      const ms = mine.stats || {};
      if (g.mode === "x01" && ms.avg !== undefined && ms.avg !== null) det = `Ø ${(+ms.avg).toFixed(1)}` + (ms.n180 ? ` · ${ms.n180}×180` : "") + (ms.highest_finish ? ` · out ${ms.highest_finish}` : "");
      else if (ms.score !== undefined && ms.score !== null) det = `score ${ms.score}`;
      else if (ms.success_rate !== undefined) det = `${Math.round(ms.success_rate)}% checked out`;
      else if (ms.hit_rate !== undefined) det = `${Math.round(ms.hit_rate)}% hits`;
    }
    const won = mine && mine.won && names.length > 1;
    const t = `${g.title} of ${g.started.slice(0, 16)}`;
    return `<div class="grow" data-game="${g.id}"><span style="font-size:20px">${g.kind === "training" ? "🏹" : "🎯"}</span>
      <div><b class="${won ? "won" : ""}">${esc(g.title)}</b><small>${esc(g.started.slice(0, 16))} · ${esc(names.join(", "))} · ${g.darts} darts · ${esc(res)}${det ? " · " + esc(det) : ""}</small></div>
      <button class="btn small del" data-del="${g.id}" data-t="${esc(t)}" aria-label="delete">✕</button></div>`;
  }).join("");
}
async function openGame(id) {
  try {
    const r = await fetch("/api/game?id=" + id, {cache: "no-store"});
    if (!r.ok) { toast("this game is not there any more", "var(--red)"); loadStats(); return; }
    const g = await r.json();
    const names = g.players.map(p => p.name);
    const parts = [g.started.slice(0, 16)];
    if (g.finished && g.winner && names.length > 1) parts.push("🏆 " + g.winner);
    for (const p of g.players) if (g.mode === "x01" && p.stats && p.stats.avg !== undefined) parts.push(`${p.name} Ø ${(+p.stats.avg).toFixed(1)}`);
    localSummary = {session: g.heat, id: g.heat, from: "stats", key: g.mode, options: g.options, title: g.title,
      names, subtitle: parts.join("  ·  "), stats: null, rounds: g.rounds || [], player: null};
    summaryKey = null;
    go("summary");
  } catch (e) { toast("no connection to the game", "var(--red)"); }
}

// ------------------------------------------------------------------ settings (cameras, web view, sound & caller)
let camEdit = null, webEdit = true, portEdit = 8000, numsLocal = null, numsTimer = null, sliding = false, tapHear = false;
function parseNums(text) {
  const out = new Set();
  for (const part of String(text || "").split(/[,;\s]+/)) {
    const m = part.match(/^(\d+)-(\d+)$/);
    if (m) { const a = Math.min(+m[1], +m[2]), b = Math.min(180, Math.max(+m[1], +m[2])); for (let i = a; i <= b; i++) out.add(i); }
    else if (/^\d+$/.test(part) && +part <= 180) out.add(+part);
  }
  return out;
}
function formatNums(set) {
  const n = [...set].filter(x => x >= 0 && x <= 180).sort((a, b) => a - b), parts = [];
  for (let i = 0; i < n.length;) {
    let j = i;
    while (j + 1 < n.length && n[j + 1] === n[j] + 1) j++;
    if (j - i >= 2) parts.push(`${n[i]}-${n[j]}`); else for (let k = i; k <= j; k++) parts.push(String(n[k]));
    i = j + 1;
  }
  return parts.join(", ");
}
function sendSound(obj) {
  const c = S && S.settings;
  if (c && c.sound) Object.assign(c.sound, obj);        // shown right away; the PC confirms with the next state
  act({do: "sound", settings: obj});
}
const sw = (key, on, label) => `<div class="orow"><span>${esc(label)}</span><button class="switch ${on ? "on" : ""}" data-sw="${esc(key)}" aria-label="${esc(label)}"></button></div>`;
function slider(key, label, v, lo, hi, step) {
  return `<div class="vrow"><span>${esc(label)}</span><input type="range" min="${lo}" max="${hi}" step="${step}" value="${v}" data-range="${key}"><b id="rv-${key}">${v}</b></div>`;
}
function renderSettings(entering) {
  const c = S && S.settings, box = $("setbox");
  if (!c) { box.innerHTML = '<div class="empty" style="margin-top:20px">loading…</div>'; return; }
  if (entering || camEdit === null) { camEdit = c.sources.slice(); webEdit = c.web; portEdit = c.web_port; }
  if (!entering) {                     // a new state while the user is typing / dragging: later
    const a = document.activeElement;
    if (sliding || (a && box.contains(a) && a.matches("input, select"))) return;
  }
  const top = $("v-settings").scrollTop;
  let h = `<div class="label">Cameras</div><div class="panel">` +
    camEdit.map((src, i) => `<div class="prow" style="margin-top:8px"><span>${i + 1}.</span><input class="tin" data-cam="${i}" value="${esc(src)}" placeholder="IP Webcam URL, webcam number or folder"><button class="btn small" data-camdel="${i}" aria-label="remove">✕</button></div>`).join("") +
    `<div class="btns"><button class="btn small" id="camadd" ${camEdit.length >= (c.max_cameras || 4) ? "disabled" : ""}>＋ Add camera</button></div>
    <p class="note">More cameras from different sides = better scores. Calibration is done on the PC (F12).</p>
    ${sw("_web", webEdit, "Web view (this page) in the local network")}
    <div class="orow"><span>Port</span><input class="tin" style="max-width:120px" id="webport" inputmode="numeric" value="${portEdit}"></div>
    <div class="err" id="seterr"></div>
    <button class="btn primary" style="width:100%" id="setsave">Save cameras &amp; web view</button></div>
    <div class="label">Developer</div><div class="panel">${sw("_dev", c.developer, "Developer mode (shows the test mode under Play)")}</div>`;
  h += '<div class="label">Sound &amp; caller</div>';
  if (!c.sound_ok) {
    box.innerHTML = h + `<div class="panel"><p class="status" style="padding:12px 0">🔇 No sound on the PC: ${esc(c.sound_error || "")}</p></div>`;
    bindSettings(c);
    $("v-settings").scrollTop = top;
    return;
  }
  const s = c.sound;
  if (numsLocal === null || numsTimer === null) numsLocal = parseNums(s.numbers);
  const pack = c.packs.find(p => p.name === c.pack);
  const vs = c.voice_status || {};
  h += `<div class="panel">${sw("enabled", s.enabled, "Sound on")}
    ${slider("volume", "Caller volume", s.volume, 0, 100, 5)}${slider("effects_volume", "Effects volume", s.effects_volume, 0, 100, 5)}
    ${slider("gap_ms", "Pause between words (ms)", s.gap_ms, 0, 400, 10)}</div>
    <div class="label">Caller voice</div><div class="panel"><div class="orow"><select class="sel" id="packsel" style="flex:1">` +
    (c.packs.length ? c.packs.map(p => `<option ${p.name === c.pack ? "selected" : ""}>${esc(p.name)}</option>`).join("") : "<option>(no voice yet)</option>") +
    `</select><button class="btn small" data-say='["game_on",400,"180"]'>▶ Hear it</button></div>
    <p class="note">${pack ? `${pack.clips} clips · ${esc(pack.voice || "own recordings")} · ${pack.lang === "de" ? "German" : "English"}` : "No voice pack yet – make one below."}</p>
    <div class="label" style="margin-top:12px">Make a new voice</div>
    <p class="note">Every score 0–180 and all phrases in one voice (about 1 minute; the natural voices need the internet once).</p>
    <div class="orow"><select class="sel" id="voicesel" style="flex:1 1 200px">${(c.voices || []).map(([id, lab, eng], i) => `<option value="${i}">${esc(lab)}</option>`).join("")}</select>
      <button class="btn small" id="morevoices">More voices</button>
      <button class="btn small primary" id="makevoice" ${vs.running ? "disabled" : ""}>Make voice pack</button></div>
    <div class="vstat ${esc(vs.level || "")}">${esc(vs.text || "")}</div></div>
    <div class="label">What the caller says</div><div class="panel">`;
  for (const [k, lab] of c.switches) {
    h += sw(k, s[k], lab);
    if (k === "call_require") h += slider("require_max", "…only when the rest is at most", s.require_max, 2, 170, 1);
  }
  h += `<div class="orow"><span>Call every single dart ("Treble twenty")</span><div class="seg">` +
    [["off", "Off"], ["training", "Training"], ["always", "Always"]].map(([v, l]) => `<button class="${s.call_darts === v ? "on" : ""}" data-darts="${v}">${l}</button>`).join("") +
    `</div></div></div>
    <div class="label">Which scores are called</div><div class="panel">
    <div class="btns" style="margin-top:10px">${c.presets.map(([n, t]) => `<button class="btn small" data-preset="${esc(t)}">${esc(n)}</button>`).join("")}</div>
    <div class="orow"><span>Tap a number to</span><div class="seg"><button class="${tapHear ? "" : "on"}" data-tap="0">switch it on / off</button><button class="${tapHear ? "on" : ""}" data-tap="1">hear it</button></div></div>
    <div class="numgrid" id="numgrid">` +
    Array.from({length: 181}, (_, n) => `<button class="nc ${numsLocal.has(n) ? "on" : ""} ${n === 180 ? "n180" : ""}" data-n="${n}">${n}</button>`).join("") +
    `</div><input class="tin" id="numtext" value="${esc(formatNums(numsLocal))}" placeholder="e.g. 0, 26, 60-180"></div>
    <div class="label">Effects</div><div class="panel">` + c.effect_switches.map(([k, lab]) => sw(k, s[k], lab)).join("") +
    `<div class="btns" style="margin-top:8px">${c.effects.map(e => `<button class="btn small" data-fx="${esc(e)}">▶ ${esc(e)}</button>`).join("")}</div></div>
    <div class="label">Try it (plays on the PC)</div><div class="panel"><div class="btns" style="margin-top:10px">` +
    [["26", ["26"]], ["100", ["100"]], ["140", ["140"]], ["180", ["180"]], ["No score", ["0"]], ["Bust", ["bust"]],
     ["You require 32", ["name:" + (c.first_player || "Player 1"), "you_require", "32"]], ["Game shot", ["game_shot", "and_the_match"]]]
      .map(([l, p]) => `<button class="btn small" data-say='${esc(JSON.stringify(p))}'>${esc(l)}</button>`).join("") + "</div></div>";
  box.innerHTML = h;
  bindSettings(c);
  $("v-settings").scrollTop = top;
}
function bindSettings(c) {
  const box = $("setbox");
  for (const i of box.querySelectorAll("[data-cam]")) i.oninput = () => { camEdit[+i.dataset.cam] = i.value; };
  for (const b of box.querySelectorAll("[data-camdel]")) b.onclick = () => { if (camEdit.length > 1) { camEdit.splice(+b.dataset.camdel, 1); renderSettings(false); } };
  $("camadd").onclick = () => { camEdit.push(""); renderSettings(false); };
  $("webport").oninput = e => { portEdit = e.target.value; };
  $("setsave").onclick = async () => {
    const sources = camEdit.map(x => x.trim()).filter(Boolean), port = parseInt(portEdit, 10);
    if (!sources.length) { $("seterr").textContent = "Enter at least one camera."; return; }
    if (new Set(sources).size !== sources.length) { $("seterr").textContent = "The same camera is entered twice."; return; }
    if (!(port >= 1024 && port <= 65535)) { $("seterr").textContent = "The port must be a number between 1024 and 65535."; return; }
    if (!webEdit && !confirm("Switch the web view off? This page stops working until it is switched on again on the PC.")) return;
    const moved = webEdit && port !== c.web_port;
    if (await act({do: "settings", sources, web: webEdit, web_port: port})) {
      toast("Settings saved");
      if (moved) setTimeout(() => { location.href = `${location.protocol}//${location.hostname}:${port}/#settings`; }, 1500);
    }
  };
  for (const b of box.querySelectorAll("[data-sw]")) b.onclick = () => {
    const k = b.dataset.sw;
    if (k === "_web") { webEdit = !webEdit; b.classList.toggle("on", webEdit); return; }
    if (k === "_dev") { const on = !b.classList.contains("on"); b.classList.toggle("on", on); act({do: "developer", on}); return; }
    const v = !b.classList.contains("on");
    b.classList.toggle("on", v);
    sendSound({[k]: v});
  };
  for (const r of box.querySelectorAll("[data-range]")) {
    r.oninput = () => { sliding = true; $("rv-" + r.dataset.range).textContent = r.value; };
    r.onchange = () => { sliding = false; sendSound({[r.dataset.range]: +r.value}); };
  }
  if (!c.sound_ok) return;
  $("packsel").onchange = e => { if (c.packs.length) sendSound({pack: e.target.value}); };
  $("morevoices").onclick = () => act({do: "voices"});
  $("makevoice").onclick = () => {
    const v = (c.voices || [])[+$("voicesel").value];
    if (v) act({do: "make_voice", voice: v[0], engine: v[2]});
  };
  for (const b of box.querySelectorAll("[data-darts]")) b.onclick = () => sendSound({call_darts: b.dataset.darts});
  for (const b of box.querySelectorAll("[data-say]")) b.onclick = () => act({do: "say", parts: JSON.parse(b.dataset.say)});
  for (const b of box.querySelectorAll("[data-fx]")) b.onclick = () => act({do: "effect", name: b.dataset.fx});
  for (const b of box.querySelectorAll("[data-preset]")) b.onclick = () => setNums(parseNums(b.dataset.preset));
  for (const b of box.querySelectorAll("[data-tap]")) b.onclick = () => { tapHear = b.dataset.tap === "1"; renderSettings(false); };
  $("numgrid").onclick = e => {
    const b = e.target.closest("[data-n]");
    if (!b) return;
    const n = +b.dataset.n;
    if (tapHear) { act({do: "say", parts: [String(n)]}); return; }
    if (numsLocal.has(n)) numsLocal.delete(n); else numsLocal.add(n);
    b.classList.toggle("on", numsLocal.has(n));
    $("numtext").value = formatNums(numsLocal);
    queueNums();
  };
  $("numtext").onchange = e => setNums(parseNums(e.target.value));
}
function setNums(set) {
  numsLocal = set;
  for (const b of $("numgrid").querySelectorAll("[data-n]")) b.classList.toggle("on", set.has(+b.dataset.n));
  $("numtext").value = formatNums(set);
  queueNums();
}
function queueNums() {                  // several taps: one message
  clearTimeout(numsTimer);
  numsTimer = setTimeout(() => { numsTimer = null; sendSound({numbers: formatNums(numsLocal)}); }, 500);
}

// ------------------------------------------------------------------ players
function renderPlayers() {
  const names = roster().length ? roster().slice() : [""];
  $("plist").innerHTML = "";
  names.forEach(n => addPlayerRow(n));
  $("perr").textContent = "";
}
function addPlayerRow(name) {
  const rows = $("plist").children;
  if (rows.length >= 500) return;
  const d = document.createElement("div");
  d.className = "prow";
  d.innerHTML = `<span></span><input maxlength="24" placeholder="Name"><button class="btn small" aria-label="remove">✕</button>`;
  d.querySelector("input").value = name || "";
  d.querySelector("button").onclick = () => { if ($("plist").children.length > 1) { d.remove(); numberRows(); } };
  $("plist").appendChild(d);
  numberRows();
}
function numberRows() { [...$("plist").children].forEach((r, i) => { r.querySelector("span").textContent = (i + 1) + "."; }); }
$("padd").onclick = () => addPlayerRow("");
$("psave").onclick = async () => {
  const names = [...$("plist").querySelectorAll("input")].map(i => i.value.trim()).filter(Boolean);
  if (!names.length) { $("perr").textContent = "Enter at least one player name."; return; }
  if (new Set(names.map(n => n.toLowerCase())).size !== names.length) { $("perr").textContent = "Every player needs a different name."; return; }
  if (await act({do: "players", players: names})) { for (const k in chosen) delete chosen[k]; toast("Players saved"); go("menu"); }
};

// ------------------------------------------------------------------ state from the PC
function render() {
  if (!S) return;
  renderBar();
  if (view === "menu") renderMenu();
  if (view === "game") renderGame();
  if (view === "summary") renderSummary();
  if (view === "settings") renderSettings(false);
}
function onState() {
  if (S.rings) R = S.rings;
  if (S.sectors) SECTORS = S.sectors;
  const g = S.game;
  const gameKey = g ? `${S.session}|${g.key}|${g.title}` : null;
  // follow the PC into a new game / the training summary; menus stay where the phone is
  if (initialView) {                  // index.html#stats, #players, #modes:training, #game
    const v = initialView;
    initialView = null;
    lastScreen = S.screen;
    lastGameKey = gameKey;
    go(v);
    return;
  }
  let moved = false;
  if (S.screen !== lastScreen || gameKey !== lastGameKey) {
    moved = true;
    if (S.screen === "game" && g) { wantGame = false; localSummary = null; go("game"); }
    else if (S.screen === "summary" && S.summary) { localSummary = null; go("summary"); }
    else if (lastScreen === null) go(g && !g.finished ? "game" : "menu");
    else moved = false;
    lastScreen = S.screen;
    lastGameKey = gameKey;
  }
  if (moved) return;                  // go() rendered already
  maybeReloadStats();
  render();
}
function setConn(ok) { $("conn").classList.toggle("off", !ok); }
async function poll() {
  try {
    const r = await fetch(`/state?since=${version}&wait=20`, {cache: "no-store"});
    const s = await r.json();
    setConn(true);
    if (s.version !== version) { version = s.version; S = s; onState(); }
    setTimeout(poll, 0);
  } catch (e) {
    setConn(false);
    setTimeout(poll, 1500);
  }
}
let initialView = null;
{
  const [v, k] = location.hash.slice(1).split(":");
  if (["menu", "modes", "game", "stats", "players", "settings"].includes(v)) {
    initialView = v;
    if (v === "modes") modesKind = k === "training" ? "training" : "game";
    if (v === "stats" && k) stF.player = decodeURIComponent(k);      // #stats:Anna - one player's page
  }
}
go("menu");
poll();
