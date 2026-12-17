/*
 * app.js - the DartCam phone app: play X01 / Cricket by tapping what you hit, keep every game on the phone
 * and upload them to the DartCam server as the device "<name>/history.db" (like cloudsync.py on a PC),
 * statistics of all devices from the server (/api/stats, /api/stats/player, /api/stats/game) with heatmaps.
 *
 * Stored in localStorage:
 *   dc.settings  {url, token, device, developer}   developer: the test mode is offered (never saved / uploaded)
 *   dc.games     [{uid, key, names, options, events, started, ended, finished, winner, title}]  every game
 *   dc.current   uid of the running game (Resume)
 *   dc.setup     {x01: {names, options}, cricket: {...}}  the last setup per mode
 *   dc.names     player names known from the server
 *   dc.sync      {rev, uploaded, last, error}
 */
(function () {
  "use strict";
  var VERSION = "phone-1.0.0";
  var $ = function (s) { return document.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };

  // ================================================================ storage
  function load(k, d) { try { var v = JSON.parse(localStorage.getItem(k)); return v === null ? d : v; } catch (e) { return d; } }
  function store(k, v) { localStorage.setItem(k, JSON.stringify(v)); }
  var settings = load("dc.settings", { url: "", token: "", device: "Phone" });
  var games = load("dc.games", []);
  var sync = load("dc.sync", { rev: 0, uploaded: -1, last: null, error: null });

  function saveGames() { store("dc.games", games); sync.rev += 1; store("dc.sync", sync); }
  function findGame(uid) { return games.filter(function (g) { return g.uid === uid; })[0]; }

  function esc(s) {
    return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function nowText() {
    var d = new Date();
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
           pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }
  function newUid() {                                   // like game.py: 20261217-153012-a1b2c3
    var d = new Date(), r = new Uint8Array(3);
    crypto.getRandomValues(r);
    return d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + "-" + pad(d.getHours()) + pad(d.getMinutes()) +
           pad(d.getSeconds()) + "-" + Array.prototype.map.call(r, function (b) { return (b < 16 ? "0" : "") + b.toString(16); }).join("");
  }
  function shortDate(t) {
    if (!t) return "";
    var today = nowText().slice(0, 10);
    return t.slice(0, 10) === today ? "today " + t.slice(11, 16) : t.slice(8, 10) + "." + t.slice(5, 7) + ". " + t.slice(11, 16);
  }
  function buzz(ms) { try { if (navigator.vibrate) navigator.vibrate(ms || 12); } catch (e) { /* no vibration */ } }

  // ================================================================ navigation (Android back = history back)
  var screens = ["home", "setup", "play", "stats", "player", "detail", "settings"];
  var renderers = {};
  function show(id) {
    screens.forEach(function (s) { $("#" + s).classList.toggle("hidden", s !== id); });
    if (renderers[id]) renderers[id]();
  }
  function go(id) { history.pushState({ s: id }, ""); show(id); }
  function home() { history.replaceState({ s: "home" }, ""); show("home"); }
  window.addEventListener("popstate", function (e) { show((e.state && e.state.s) || "home"); });
  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-go],[data-back],[data-new]");
    if (!t) return;
    if (t.hasAttribute("data-back")) history.back();
    else if (t.hasAttribute("data-new")) openSetup(t.getAttribute("data-new"));
    else go(t.getAttribute("data-go"));
  });

  // ================================================================ server (like cloudsync.Client)
  function bases() {
    return String(settings.url || "").split(",").map(function (u) { return u.trim().replace(/\/+$/, ""); })
      .filter(Boolean).map(function (u) { return /^https?:\/\//i.test(u) ? u : "http://" + u; });
  }
  var goodBase = null;
  function withTimeout(p, ms) {
    return Promise.race([p, new Promise(function (_, rej) { setTimeout(function () { rej(new Error("timeout")); }, ms); })]);
  }
  function request(method, path, body, ms) {
    var list = bases();
    if (!list.length) return Promise.reject(new Error("no server address set (Settings)"));
    if (!settings.token) return Promise.reject(new Error("no access key set (Settings)"));
    if (goodBase && list.indexOf(goodBase) > 0) { list.splice(list.indexOf(goodBase), 1); list.unshift(goodBase); }
    var errors = [];
    var headers = authHeaders();
    if (body) headers["Content-Type"] = "application/octet-stream";
    function attempt(i) {
      if (i >= list.length) {
        var tip = errors.every(function (e) { return /timeout$/.test(e); })
          ? " — is the phone in the home Wi-Fi / Tailscale on, and may DartCam use the local network " +
            "(Android settings → Apps → DartCam → Permissions → Nearby devices)?" : "";
        return Promise.reject(new Error("server not reachable (" + errors.join("; ") + ")" + tip));
      }
      var base = list[i];
      return withTimeout(fetch(base + path, { method: method, headers: headers, body: body }), ms || 10000)
        .then(function (r) {
          if (r.status === 401) { var e = new Error("wrong access key"); e.fatal = true; throw e; }
          return r.text().then(function (txt) {
            var data;
            try { data = txt ? JSON.parse(txt) : {}; } catch (e) { var e2 = new Error("that is not a DartCam server"); e2.fatal = true; throw e2; }
            if (!r.ok) { var e3 = new Error(data.error || "server answered " + r.status); e3.fatal = true; throw e3; }
            goodBase = base;
            return data;
          });
        })
        .catch(function (e) {
          if (e.fatal) throw e;
          errors.push(base.replace(/^https?:\/\//, "") + ": " + (e.message || e));
          return attempt(i + 1);
        });
    }
    return attempt(0);
  }
  function authHeaders() {
    return { "Authorization": "Bearer " + settings.token, "X-DartCam-PC": device(), "X-DartCam-Version": Updater.synced() || VERSION };
  }
  function device() {
    var d = String(settings.device || "").trim().replace(/[^A-Za-z0-9_.-]+/g, "-").replace(/^[-.]+|-+$/g, "");
    return d || "Phone";
  }
  function configured() { return bases().length > 0 && !!settings.token; }

  // ---------------------------------------------------------------- upload
  var sqlReady = null;
  function getSQL() {
    if (!sqlReady) sqlReady = initSqlJs({ locateFile: function (f) { return f; } });
    return sqlReady;
  }
  var uploading = null;
  function upload(force) {
    if (!configured()) { renderSyncPill(); return Promise.resolve(false); }
    if (!force && sync.uploaded === sync.rev) return Promise.resolve(true);
    if (uploading) return uploading;
    var rev = sync.rev;
    setPill("wait", "⟳ syncing");
    uploading = getSQL().then(function (SQL) {
      var bytes = PhoneDB.build(SQL, games, load("dc.names", []).concat(allLocalNames()));
      var file = new File([bytes], "history.db", { type: "application/octet-stream" });
      return request("PUT", "/api/file/" + encodeURIComponent(device()) + "/history.db", file, 60000);
    }).then(function () {
      sync.uploaded = rev; sync.last = nowText(); sync.error = null;
      store("dc.sync", sync);
      return true;
    }, function (e) {
      sync.error = e.message || String(e);
      store("dc.sync", sync);
      return false;
    }).then(function (ok) {
      uploading = null;
      renderSyncPill();
      if (!$("#settings").classList.contains("hidden")) renderSyncInfo();
      return ok;
    });
    return uploading;
  }
  function refreshNames() {
    if (!configured()) return Promise.resolve();
    return request("GET", "/api/stats?scope=all").then(function (d) {
      var names = (d.leaderboard || []).map(function (r) { return r.name; });
      store("dc.names", names);
    }, function () { /* offline: keep the old list */ });
  }
  function pending() { return sync.uploaded !== sync.rev && games.length > 0; }
  function setPill(cls, text) { var p = $("#syncPill"); p.className = "pill " + cls; p.textContent = text; }
  function renderSyncPill() {
    if (!configured()) return setPill("err", "⚠ no server");
    if (uploading) return setPill("wait", "⟳ syncing");
    if (sync.error && pending()) return setPill("err", "⚠ not synced");
    if (pending()) return setPill("wait", "● waiting");
    setPill("ok", "✓ synced");
  }
  setInterval(function () { if (pending()) upload(); }, 90000);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden" && pending()) upload();
    if (document.visibilityState === "visible") { if (pending()) upload(); }
  });

  // ================================================================ home
  function allLocalNames() {
    var seen = {}, out = [];
    games.slice().reverse().forEach(function (g) {
      g.names.forEach(function (n) { if (!seen[n.toLowerCase()]) { seen[n.toLowerCase()] = 1; out.push(n); } });
    });
    return out;
  }
  function gameLine(g) {
    return esc(g.title || g.key) + (counts(g) ? "" : '<span class="tag">TEST</span>') + " · " + esc(g.names.join(" vs "));
  }
  function counts(g) { var M = DartGame.MODES[g.key]; return !!(M && M.prototype.counts); }   // test mode: never uploaded
  function developer() { return !!settings.developer; }
  renderers.home = function () {
    renderSyncPill();
    var ub = $("#updateBtn"), up = Updater.ready();
    if (up) {
      ub.classList.remove("hidden");
      ub.innerHTML = "<b>⬆ New version ready — tap to update</b><span>" + esc(up.message || "") + " · " + esc(up.date || "") + "</span>";
      ub.onclick = function () { Updater.apply(); };
    } else ub.classList.add("hidden");
    var cur = findGame(load("dc.current", null));
    var rb = $("#resumeBtn");
    if (cur && !cur.finished && cur.events.length) {
      rb.classList.remove("hidden");
      rb.innerHTML = "<b>▶ Continue game</b><span>" + gameLine(cur) + " · " + shortDate(cur.started) + "</span>";
      rb.onclick = function () { openGame(cur); };
    } else rb.classList.add("hidden");
    $("#testCard").classList.toggle("hidden", !developer());
    var list = games.filter(function (g) { return g.events.some(function (e) { return e !== "next"; }); })
      .slice(-30).reverse();
    $("#recent").innerHTML = list.length ? list.map(function (g) {
      var res = !counts(g) ? "<b>" + g.events.filter(function (e) { return e !== "next"; }).length + "</b>darts · not saved"
              : g.finished ? "<b>" + esc(g.winner || "–") + "</b>won" : "<b>…</b>unfinished";
      return '<button class="item" data-uid="' + esc(g.uid) + '"><div class="l"><b>' + gameLine(g) + "</b><span>" +
             shortDate(g.started) + "</span></div><div class=\"r\">" + res + "</div></button>";
    }).join("") : '<div class="empty">No games yet — pick X01 or Cricket above.</div>';
    $$("#recent .item").forEach(function (el) {
      var g = findGame(el.getAttribute("data-uid"));
      el.onclick = function () { if (!g.finished) openGame(g); else showResult(g); };
      el.oncontextmenu = function (e) { e.preventDefault(); askDelete(g, function () { renderers.home(); }); };
    });
  };
  function askDelete(g, then) {
    if (!confirm("Delete this game (" + g.names.join(" vs ") + ", " + shortDate(g.started) + ")?\n" +
                 (counts(g) ? "It is also removed from the statistics on the server." : ""))) return;
    games = games.filter(function (x) { return x !== g; });
    saveGames();
    upload();
    if (then) then();
  }

  // ================================================================ setup
  var setup = null;            // {key, names, options}
  function openSetup(key) {
    var last = load("dc.setup", {})[key] || {};
    var proto = DartGame.create(key, ["x"], last.options || {});
    setup = { key: key, names: (last.names || []).slice(), options: Object.assign({}, proto.options) };
    go("setup");
  }
  renderers.setup = function () {
    if (!setup) return home();
    $("#setupTitle").textContent = DartGame.MODES[setup.key].prototype.title;
    $("#chosen").innerHTML = setup.names.length ? setup.names.map(function (n, i) {
      return '<button class="chip" data-i="' + i + '"><i>' + (i + 1) + "</i>" + esc(n) + " ✕</button>";
    }).join("") : '<span class="muted">Nobody yet — add players below.</span>';
    $$("#chosen .chip").forEach(function (b) {
      b.onclick = function () { setup.names.splice(+b.getAttribute("data-i"), 1); renderers.setup(); };
    });
    var chosen = setup.names.map(function (n) { return n.toLowerCase(); });
    var known = [], seen = {};
    allLocalNames().concat(load("dc.names", [])).forEach(function (n) {
      var k = n.toLowerCase();
      if (!seen[k] && chosen.indexOf(k) < 0) { seen[k] = 1; known.push(n); }
    });
    $("#known").innerHTML = known.map(function (n) { return '<button class="chip">+ ' + esc(n) + "</button>"; }).join("");
    $$("#known .chip").forEach(function (b, i) { b.onclick = function () { addName(known[i]); }; });
    renderOptions();
  };
  function addName(n) {
    n = String(n || "").trim();
    if (!n) return;
    if (setup.names.some(function (x) { return x.toLowerCase() === n.toLowerCase(); })) return;
    setup.names.push(n);
    renderers.setup();
  }
  $("#addName").onclick = function () { addName($("#newName").value); $("#newName").value = ""; };
  $("#newName").addEventListener("keydown", function (e) { if (e.key === "Enter") $("#addName").click(); });

  function renderOptions() {
    var o = setup.options, rows = [];
    function seg(key, label, values, labels) {
      var custom = values.indexOf(o[key]) < 0;
      rows.push('<div class="opt"><span>' + label + '</span><div class="seg" data-k="' + key + '">' +
        values.map(function (v, i) { return '<button data-v="' + v + '" class="' + (o[key] === v ? "on" : "") + '">' + (labels ? labels[i] : v) + "</button>"; }).join("") +
        (key === "start" ? '<button data-v="custom" class="' + (custom ? "on" : "") + '">' + (custom ? o.start : "…") + "</button>" : "") +
        "</div></div>");
    }
    function toggle(key, label) {
      rows.push('<div class="opt"><span>' + label + '</span><button class="toggle ' + (o[key] ? "on" : "") + '" data-t="' + key + '"></button></div>');
    }
    function stepper(key, label, lo, hi) {
      rows.push('<div class="opt"><span>' + label + '</span><div class="stepper" data-k="' + key + '" data-lo="' + lo + '" data-hi="' + hi +
        '"><button data-d="-1">−</button><b>' + o[key] + '</b><button data-d="1">+</button></div></div>');
    }
    if (setup.key === "x01") {
      seg("start", "Start score", [301, 501, 701]);
      toggle("double_out", "Double out");
      toggle("double_in", "Double in");
      stepper("legs", "Legs to win (first to)", 1, 11);
      stepper("sets", "Sets to win (1 = no sets)", 1, 7);
    } else if (setup.key === "test") {
      rows.push('<p class="muted">Throw freely to try out the app. The game never ends and is <b>not</b> saved to the ' +
                "statistics or uploaded to the server.</p>");
    } else {
      stepper("low", "Lowest number (20 down to)", 1, 20);
      toggle("bull", "Bull counts as a number");
      toggle("points", "Score points on closed numbers");
    }
    var box = $("#options");
    box.innerHTML = rows.join("");
    box.querySelectorAll(".seg button").forEach(function (b) {
      b.onclick = function () {
        var k = b.parentNode.getAttribute("data-k"), v = b.getAttribute("data-v");
        if (v === "custom") {
          var n = parseInt(prompt("Start score (e.g. 401, 1001):", o.start), 10);
          if (!(n >= 2)) return;
          o[k] = n;
        } else o[k] = parseInt(v, 10);
        renderOptions();
      };
    });
    box.querySelectorAll(".toggle").forEach(function (b) {
      b.onclick = function () { var k = b.getAttribute("data-t"); o[k] = !o[k]; renderOptions(); };
    });
    box.querySelectorAll(".stepper button").forEach(function (b) {
      b.onclick = function () {
        var s = b.parentNode, k = s.getAttribute("data-k");
        o[k] = Math.max(+s.getAttribute("data-lo"), Math.min(+s.getAttribute("data-hi"), o[k] + (+b.getAttribute("data-d"))));
        renderOptions();
      };
    });
  }
  $("#startBtn").onclick = function () {
    if ($("#newName").value.trim()) { addName($("#newName").value); $("#newName").value = ""; }
    if (!setup.names.length) { alert("Add at least one player."); return; }
    var all = load("dc.setup", {});
    all[setup.key] = { names: setup.names.slice(), options: setup.options };
    store("dc.setup", all);
    var g = DartGame.create(setup.key, setup.names, setup.options);
    var rec = { uid: newUid(), key: setup.key, names: g.names.slice(), options: g.options, events: [],
                started: nowText(), ended: null, finished: false, winner: null, title: g.state().title };
    games.push(rec);
    saveGames();
    history.replaceState({ s: "home" }, "");          // back from the game goes home, not to the setup
    openGame(rec);
  };

  // ================================================================ play
  var game = null, rec = null, mult = 1, toastTimer = null;
  function openGame(r) {
    rec = r;
    game = DartGame.create(r.key, r.names, r.options);
    game.loadLabels(r.events);
    mult = 1;
    store("dc.current", r.uid);
    if ($("#play").classList.contains("hidden")) go("play"); else renderers.play();
  }
  function persist() {
    rec.events = game.eventLabels();
    var wasFinished = rec.finished;
    rec.finished = game.finished;
    rec.winner = game.winner;
    rec.title = game.state().title;
    if (game.finished && !wasFinished) rec.ended = nowText();
    if (!game.finished) rec.ended = null;
    saveGames();
    if (game.finished && !wasFinished) upload();
  }

  function buildKeypad() {
    var h = [];
    h.push('<button class="mod d" data-m="2">Double</button>', '<button class="mod t" data-m="3">Triple</button>',
           '<button data-l="25">25</button>', '<button data-l="BULL">Bull</button>', '<button class="miss" data-l="MISS">Miss</button>');
    for (var n = 1; n <= 20; n++) h.push('<button class="n" data-n="' + n + '">' + n + "</button>");
    h.push('<button class="undo" data-a="undo">↶ Undo</button>', '<button class="next" data-a="next">Next ▶</button>',
           '<button class="undo" data-a="end" style="font-size:15px">⋯</button>');
    var kp = $("#keypad");
    kp.innerHTML = h.join("");
    kp.addEventListener("click", function (e) {
      var b = e.target.closest("button");
      if (!b || !game) return;
      if (b.hasAttribute("data-m")) { var m = +b.getAttribute("data-m"); mult = mult === m ? 1 : m; buzz(8); return renderKeys(); }
      if (b.hasAttribute("data-n")) return throwDart((mult === 3 ? "T" : mult === 2 ? "D" : "") + b.getAttribute("data-n"));
      if (b.hasAttribute("data-l")) {
        var l = b.getAttribute("data-l");
        if (l === "25" && mult === 2) l = "BULL";
        return throwDart(l);
      }
      var a = b.getAttribute("data-a");
      if (a === "undo") { if (game.undo()) { buzz(20); persist(); } mult = 1; return renderers.play(); }
      if (a === "next") { if (game.nextPlayer()) { buzz(15); persist(); showEvent(game.last_event); } mult = 1; return renderers.play(); }
      if (a === "end") return gameMenu();
    });
  }
  function throwDart(label) {
    if (game.finished) return;
    if (game.turnOver()) { game.nextPlayer(); }      // tapping on after a full / closed turn starts the next one
    var ev = game.add(label);
    mult = 1;
    buzz(12);
    persist();
    showEvent(ev);
    renderers.play();
  }
  function showEvent(ev) {
    if (!ev) return;
    var cls = { bust: "bust", "180": "k180", leg_won: "win", set_won: "win" }[ev.type];
    if (!cls) return;
    buzz(ev.type === "bust" ? [40, 60, 40] : [30, 40, 30, 40, 80]);
    var t = $("#toast");
    t.className = "toast " + cls;
    t.textContent = ev.type === "bust" ? "BUST" : ev.type === "180" ? "180!" : ev.text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.className = "toast hidden"; }, 1500);
  }
  function gameMenu() {
    var choice = prompt("1 = back to the menu (the game is kept)\n2 = delete this game", "1");
    if (choice === "1") history.back();
    else if (choice === "2") askDelete(rec, function () { game = null; store("dc.current", null); history.back(); });
  }
  function renderKeys() {
    var kp = $("#keypad");
    kp.classList.toggle("dbl", mult === 2);
    kp.classList.toggle("tpl", mult === 3);
    kp.querySelector('[data-m="2"]').classList.toggle("on", mult === 2);
    kp.querySelector('[data-m="3"]').classList.toggle("on", mult === 3);
    kp.querySelector('[data-l="25"]').disabled = mult === 3;
    kp.querySelector('[data-l="BULL"]').disabled = mult === 3;
    var nx = kp.querySelector('[data-a="next"]');
    nx.classList.toggle("go", game.turnOver() && !game.finished);
    nx.disabled = game.finished;
    kp.querySelector('[data-a="undo"]').disabled = !game.events.length;
  }

  renderers.play = function () {
    if (!game) return home();
    var s = game.state();
    $("#playTitle").textContent = s.title + (s.players.length > 1 ? "" : " · solo");
    var sub = [];
    if (game.key === "x01" && (game.options.legs > 1 || game.options.sets > 1)) sub.push("Leg " + s.leg);
    sub.push("Round " + s.round);
    $("#playSub").textContent = sub.join(" · ");

    var board = $("#board");
    if (game.key === "cricket") {
      var c = s.cricket;
      var head = "<tr><th></th>" + s.players.map(function (p) {
        return '<th class="' + (p.active ? "act" : "") + '">' + esc(p.name) + '<span class="sc">' + p.main + "</span></th>";
      }).join("") + "</tr>";
      var rows = c.numbers.map(function (num, j) {
        var allClosed = c.marks.every(function (m) { return m[j] >= 3; });
        return "<tr><td class=\"num" + (allClosed ? " dead" : "") + "\">" + num + "</td>" + c.marks.map(function (m) {
          var v = m[j];
          return '<td class="' + (v >= 3 ? "m3" : "") + (allClosed ? " dead" : "") + '">' + (v <= 0 ? "" : v === 1 ? "/" : v === 2 ? "✕" : "ⓧ") + "</td>";
        }).join("") + "</tr>";
      }).join("");
      board.className = "board";
      board.innerHTML = '<table class="cricket">' + head + rows + "</table>";
    } else {
      board.className = "board" + (s.players.length > 3 ? " many" : "");
      board.innerHTML = s.players.map(function (p) {
        return '<div class="pcard' + (p.active ? " active" : "") + '"><div><div class="nm">' + esc(p.name) +
               '</div><div class="sb">' + esc(p.sub) + '</div></div><div class="mn">' + p.main + "</div></div>";
      }).join("");
      var act = board.querySelector(".active");
      if (act && act.scrollIntoView) act.scrollIntoView({ block: "nearest" });
    }

    var d = [];
    for (var i = 0; i < 3; i++) {
      var l = s.turn[i];
      d.push('<div class="dart' + (l ? " set" : "") + (!l && i === s.turn.length && !s.turn_over ? " next" : "") + '">' + (l ? esc(l === "MISS" ? "–" : l) : "") + "</div>");
    }
    d.push('<div class="tp">' + (game.key === "x01" ? (s.bust ? '<span style="color:var(--red)">0</span>' : s.turn_points) : "") + "</div>");
    $("#darts").innerHTML = d.join("");
    var hint = s.hint;
    if (s.turn_over && !s.finished) hint = (hint ? hint + "  —  " : "") + "tap Next ▶";
    $("#hint").textContent = hint;
    renderKeys();

    var ov = $("#endOverlay");
    if (s.finished) { ov.classList.remove("hidden"); ov.innerHTML = resultHtml(rec, s, true); bindResult(ov, true); }
    else ov.classList.add("hidden");
  };

  function resultHtml(r, s, live) {
    var cols = r.key === "x01"
      ? [["Ø", "avg"], ["First 9", "first9"], ["CO %", "checkout_pct"], ["Best out", "highest_finish"], ["180", "n180"]]
      : r.key === "cricket" ? [["Score", "score"], ["Hits", "hits"], ["Hit %", "hit_rate"]] : [["Points", "points"], ["Ø", "avg"]];
    if (r.key === "x01" && (r.options.legs > 1 || r.options.sets > 1)) cols.splice(0, 0, r.options.sets > 1 ? ["Sets", "sets"] : ["Legs", "legs"]);
    var tbl = '<table class="endtbl"><tr><th>Player</th>' + cols.map(function (c) { return "<th>" + c[0] + "</th>"; }).join("") + "</tr>" +
      s.players.map(function (p) {
        return "<tr><td>" + esc(p.name) + "</td>" + cols.map(function (c) { var v = p.stats[c[1]]; return "<td>" + (v === undefined ? "" : esc(v)) + "</td>"; }).join("") + "</tr>";
      }).join("") + "</table>";
    return "<h1>🏆 " + esc(s.winner || "Game over") + (s.winner ? " wins!" : "") + "</h1>" +
      '<div class="muted">' + esc(s.title) + " · " + s.players.reduce(function (a, p) { return a + p.stats.darts; }, 0) + " darts · " + shortDate(r.started) + "</div>" +
      tbl + '<div class="actions">' +
      (live ? '<button class="btn primary big" data-r="rematch">Rematch</button><button class="btn" data-r="undo">↶ Undo last dart</button>' : "") +
      '<button class="btn" data-r="home">Home</button></div>';
  }
  function bindResult(ov, live) {
    ov.querySelectorAll("[data-r]").forEach(function (b) {
      b.onclick = function () {
        var a = b.getAttribute("data-r");
        if (a === "home") { ov.classList.add("hidden"); history.back(); }
        else if (a === "undo") { game.undo(); persist(); renderers.play(); }
        else if (a === "rematch") {
          var g = DartGame.create(rec.key, rec.names, rec.options);
          var r = { uid: newUid(), key: rec.key, names: rec.names.slice(), options: rec.options, events: [],
                    started: nowText(), ended: null, finished: false, winner: null, title: g.state().title };
          games.push(r);
          saveGames();
          openGame(r);
        }
      };
    });
  }
  function showResult(r) {
    game = DartGame.create(r.key, r.names, r.options);
    game.loadLabels(r.events);
    rec = r;
    go("play");
  }

  // ================================================================ statistics (from the server)
  // the same numbers as the statistics page of the PC / web view: /api/stats (overview), /api/stats/player
  // (one player, with every dart for the heatmap), /api/stats/game (one game: rounds, darts, heatmap)
  var statPlayer = null, statGame = null, modeTitles = {};
  renderers.stats = function () { loadStats(); };
  $("#statsReload").onclick = function () { loadStats(); };
  $("#scope").onchange = loadStats;
  $("#statMode").onchange = loadStats;
  function fmt(v, unit) { return v === null || v === undefined || v === "" ? "–" : esc(v) + (unit || ""); }
  function f1(v, d, pct) {                                       // like f1() of the web view
    if (v === null || v === undefined || v === "") return "–";
    return (typeof v === "number" && d !== undefined ? v.toFixed(d) : String(v)) + (pct ? " %" : "");
  }
  function kv(items, cls) {                                      // [value, caption, colour class]
    return '<div class="kv' + (cls ? " " + cls : "") + '">' + items.map(function (it) {
      return '<div class="' + (it[2] || "") + '"><b>' + esc(it[0]) + "</b><span>" + esc(it[1]) + "</span></div>";
    }).join("") + "</div>";
  }
  function modeTitle(key, title) { return title || modeTitles[key] || key; }
  function scopeQuery() {
    return "&scope=" + encodeURIComponent($("#scope").value || "all") + "&mode=" + encodeURIComponent($("#statMode").value || "");
  }
  function errBox(e) { return '<div class="empty">Statistics not available:<br>' + esc(e.message || e) + "</div>"; }
  function gameRows(list, me) {                                   // games of the statistics -> rows, tap = details
    if (!list.length) return '<div class="empty">No games.</div>';
    return '<div class="list">' + list.map(function (g) {
      var names = (g.players || []).map(function (p) { return p.name; });
      var mine = me && (g.players || []).filter(function (p) { return p.name && p.name.toLowerCase() === me.toLowerCase(); })[0];
      var res = mine ? (mine.won ? "won" : g.finished ? (g.winner && names.length > 1 ? "lost" : "finished") : "…")
                     : g.finished ? (g.winner && names.length > 1 ? "🏆 " + g.winner : "finished") : "…";
      return '<button class="item" data-game="' + g.id + '"><div class="l"><b>' + esc(modeTitle(g.mode, g.title)) + "</b><span>" +
             shortDate(g.started) + (g.origin ? " · " + esc(g.origin) : "") + " · " + esc(names.join(" vs ")) + " · " + g.darts + " darts" +
             '</span></div><div class="r"><b>' + esc(res) + "</b>" + (mine && mine.main !== undefined && mine.main !== null ? esc(mine.main) : "") + "</div></button>";
    }).join("") + "</div>";
  }
  function bindGames(box) {
    box.querySelectorAll("[data-game]").forEach(function (b) {
      b.onclick = function () { statGame = +b.getAttribute("data-game"); go("detail"); };
    });
  }
  function fillModes(modes) {
    var sel = $("#statMode"), cur = sel.value;
    (modes || []).forEach(function (m) { modeTitles[m[0]] = m[1]; });
    sel.innerHTML = '<option value="">All modes</option>' + (modes || []).map(function (m) {
      return '<option value="' + esc(m[0]) + '">' + esc(m[1] || m[0]) + "</option>";
    }).join("");
    sel.value = cur;
    if (sel.value !== cur) sel.value = "";
  }
  function loadStats() {
    var body = $("#statsBody");
    if (!configured()) { body.innerHTML = '<div class="empty">Set the server in Settings to see the statistics of all devices.</div>'; return; }
    body.innerHTML = '<div class="empty">Loading…</div>';
    var scope = $("#scope").value || "all";
    var before = pending() ? upload() : Promise.resolve();          // own new games first
    before.then(function () {
      return request("GET", "/api/stats?" + scopeQuery().slice(1), null, 20000);
    }).then(function (d) {
      var sel = $("#scope");
      if (!sel.options.length) {
        sel.innerHTML = (d.scopes || []).map(function (s) { return '<option value="' + esc(s[0]) + '">' + esc(s[1]) + "</option>"; }).join("");
        sel.value = scope;
      }
      fillModes(d.modes);
      if (!$("#statMode").value) store("dc.names", (d.leaderboard || []).map(function (r) { return r.name; }));
      var rows = (d.leaderboard || []).map(function (p) {
        var x = p.x01 || {};
        var right = x.avg ? "<b>Ø " + f1(x.avg, 2) + "</b>" + (p.multi ? p.won + "–" + p.lost : p.games + " games")
                          : "<b>" + (p.multi ? p.won + "–" + p.lost : p.games) + "</b>" + (p.multi ? f1(p.win_rate, 0, true) : "games");
        var sub = [p.games + " games", p.darts + " darts"];
        if (x.n180) sub.push(x.n180 + "× 180");
        if (x.highest_finish) sub.push("best out " + x.highest_finish);
        if (p.hit_rate !== null && p.hit_rate !== undefined) sub.push("hit " + f1(p.hit_rate, 0, true));
        return '<button class="item" data-n="' + esc(p.name) + '"><div class="l"><b>' + esc(p.name) + "</b><span>" + esc(sub.join(" · ")) +
               '</span></div><div class="r">' + right + "</div></button>";
      });
      body.innerHTML = '<p class="muted">' + d.total + " games on the server (all devices). Tap a player for everything about them.</p>" +
        '<div class="list">' + (rows.join("") || '<div class="empty">No games in this selection.</div>') + "</div>" +
        "<h2>Games</h2>" + gameRows(d.games || [], null);
      body.querySelectorAll("[data-n]").forEach(function (b) {
        b.onclick = function () { statPlayer = b.getAttribute("data-n"); go("player"); };
      });
      bindGames(body);
    }).catch(function (e) { body.innerHTML = errBox(e); });
  }

  function heatBox(id) {
    return '<div class="heat"><canvas id="' + id + '"></canvas><div class="muted" id="' + id + 'Note"></div></div>';
  }
  function drawHeat(id, darts) {
    var cv = document.getElementById(id);
    if (!cv) return;
    var r = Heat.draw(cv, darts || []);
    var n = [];
    if (!darts) n.push("The server sends no dart positions yet — it updates itself in a few minutes.");
    else if (!r.drawn) n.push("No darts here.");
    else {
      n.push(r.drawn + " darts");
      if (r.typed) n.push(r.located ? r.typed + " typed in, drawn in the middle of their field" : "typed in: drawn in the middle of their field");
    }
    document.getElementById(id + "Note").textContent = n.join(" · ");
  }

  function trendSvg(trend) {                                      // like trendSvg() of the web view
    var W = 600, H = 190, L = 34, Rp = 54, T = 16, Bt = 24;
    var vals = trend.map(function (t) { return t.value; });
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    if (hi - lo < 1) { lo -= 1; hi += 1; }
    var sp = hi - lo; lo -= sp * 0.12; hi += sp * 0.12;
    function X(i) { return L + 6 + i * (W - L - Rp - 12) / Math.max(1, vals.length - 1); }
    function Y(v) { return H - Bt - (v - lo) / (hi - lo) * (H - Bt - T); }
    var mean = vals.reduce(function (a, b) { return a + b; }, 0) / vals.length;
    var top = Math.max.apply(null, vals), best = vals.indexOf(top), low = Math.min.apply(null, vals);
    var s = '<div class="trend"><svg viewBox="0 0 ' + W + " " + H + '">' +
      '<line x1="' + L + '" x2="' + (W - Rp) + '" y1="' + Y(mean) + '" y2="' + Y(mean) + '" stroke="#5b626e" stroke-dasharray="4 4"/>' +
      '<text x="' + (W - Rp + 6) + '" y="' + (Y(mean) + 4) + '" fill="#8b93a1" font-size="13">Ø ' + mean.toFixed(1) + "</text>";
    if (vals.length >= 6) {
      var roll = vals.map(function (_, i) { var a = vals.slice(Math.max(0, i - 4), i + 1); return a.reduce(function (p, q) { return p + q; }, 0) / a.length; });
      s += '<polyline fill="none" stroke="#ffd400" stroke-width="2.5" points="' + roll.map(function (v, i) { return X(i) + "," + Y(v); }).join(" ") + '"/>';
    }
    s += '<polyline fill="none" stroke="#4caf50" stroke-width="2.5" points="' + vals.map(function (v, i) { return X(i) + "," + Y(v); }).join(" ") + '"/>';
    s += vals.map(function (v, i) { return '<circle cx="' + X(i) + '" cy="' + Y(v) + '" r="' + (i === best ? 6 : 3.5) + '" fill="' + (i === best ? "#ffd400" : "#8be08f") + '"/>'; }).join("");
    s += '<text x="' + X(best) + '" y="' + (Y(top) - 10) + '" fill="#ffd400" font-size="13" font-weight="bold" text-anchor="middle">' + top.toFixed(1) + "</text>" +
      '<text x="' + L + '" y="' + (H - 6) + '" fill="#5b626e" font-size="13">' + esc(trend[0].date.slice(0, 10)) + "</text>" +
      '<text x="' + (W - Rp) + '" y="' + (H - 6) + '" fill="#5b626e" font-size="13" text-anchor="end">' + esc(trend[trend.length - 1].date.slice(0, 10)) + "</text>" +
      '<text x="' + (L - 4) + '" y="' + (Y(top) + 4) + '" fill="#5b626e" font-size="13" text-anchor="end">' + top.toFixed(0) + "</text>" +
      '<text x="' + (L - 4) + '" y="' + (Y(low) + 4) + '" fill="#5b626e" font-size="13" text-anchor="end">' + low.toFixed(0) + "</text>";
    if (vals.length >= 6) s += '<text x="' + (L + 4) + '" y="13" fill="#8b93a1" font-size="13">green: each game · gold: Ø of 5 games</text>';
    return s + "</svg></div>";
  }

  renderers.player = function () {
    $("#playerName").textContent = statPlayer || "";
    var body = $("#playerBody");
    body.innerHTML = '<div class="empty">Loading…</div>';
    request("GET", "/api/stats/player?name=" + encodeURIComponent(statPlayer) + scopeQuery() + "&throws=1", null, 30000).then(function (st) {
      if (!st.games) { body.innerHTML = '<div class="empty"><b>No games of ' + esc(statPlayer) + " here</b><br>Choose another time span or mode on the statistics page.</div>"; return; }
      var h = [];
      var when = st.first.slice(0, 10) === st.last.slice(0, 10) ? st.first.slice(0, 10) : st.first.slice(0, 10) + " – " + st.last.slice(0, 10);
      var mode = $("#statMode").value;
      h.push('<p class="muted">' + st.games + " games · " + esc(when) + (mode ? " · " + esc(modeTitle(mode)) : "") + "</p>");
      h.push(kv([[st.multi ? st.won + "–" + st.lost : "–", st.multi ? "won–lost (" + f1(st.win_rate, 0, true) + ")" : "won–lost", "gold"],
                 [st.darts, "darts thrown"],
                 [f1(st.hit_rate, 0, true), st.target_darts ? "hit rate (" + st.hits + "/" + st.target_darts + ")" : "hit rate", "cyan"],
                 [st.finished, "finished (" + (st.games - st.finished) + " not)"]], "two"));
      var x = st.x01;
      if (x) {
        h.push("<h2>X01</h2>", kv([[f1(x.avg, 2), "3-dart average", "green"], [f1(x.first9, 2), "first 9 average"],
          [f1(x.best_avg, 2), "best game average"], [f1(x.checkout_pct, 1, true), "checkouts (" + x.co_hits + "/" + x.co_attempts + ")", "cyan"],
          [x.n180, "180s", x.n180 ? "gold" : ""], [x.highest_finish || "–", "highest finish"],
          [f1(x.best_leg), "best leg · Ø " + f1(x.avg_leg)], [x.highest_visit, "highest visit"]], "two"));
        h.push('<div class="line">' + [["140+", x.n140], ["100+", x.n100], ["60+", x.n60], ["26s", x.n26], ["busts", x.busts],
          ["visits", x.visits], ["legs won", x.legs_won]].map(function (a) { return a[0] + ": <b>" + fmt(a[1]) + "</b>"; }).join(" · ") + "</div>");
        var fin = Object.keys(x.finishes || {}).map(function (k) { return [+k, x.finishes[k]]; })
          .sort(function (a, b) { return b[0] - a[0]; }).slice(0, 12);
        if (fin.length) h.push('<div class="line">Finishes: ' + fin.map(function (f) { return "<b>" + f[0] + "</b>" + (f[1] > 1 ? " ×" + f[1] : ""); }).join(" · ") + "</div>");
      }
      h.push("<h2>Heatmap</h2>", heatBox("pHeat"));
      if ((st.top_fields || []).length) h.push('<div class="line">Most hit: ' + st.top_fields.map(function (f) { return "<b>" + esc(f[0]) + "</b> ×" + f[1]; }).join(" · ") + "</div>");
      if ((st.trend || []).length >= 2) {
        var onlyX = st.trend.every(function (t) { return t.mode === "x01"; });
        h.push("<h2>Trend <small>" + (onlyX ? "3-dart average per game" : "X01 average / training hit % per game") + "</small></h2>", trendSvg(st.trend));
      }
      if ((st.per_mode || []).length) {
        h.push("<h2>Modes <small>tap to show only this mode</small></h2>", '<div class="tblw"><table class="tbl"><tr><th>Mode</th><th>Games</th><th>Won</th><th>Best</th><th>Average</th></tr>' +
          st.per_mode.map(function (m) {
            return '<tr data-mf="' + esc(m.mode) + '"><td>' + esc(modeTitle(m.mode, m.title)) + "</td><td>" + m.games + "</td><td>" + m.won + "</td><td>" +
                   esc(String(m.best_text || "–").replace(/^best /i, "")) + "</td><td>" + esc(String(m.avg_text || "–").replace(/^Ø /, "")) + "</td></tr>";
          }).join("") + "</table></div>");
      }
      h.push("<h2>Head to head</h2>");
      h.push((st.opponents || []).length ? '<div class="tblw"><table class="tbl"><tr><th>Against</th><th>Games</th><th>Won</th><th>Lost</th></tr>' +
        st.opponents.map(function (o) { return '<tr data-pl="' + esc(o.name) + '"><td>' + esc(o.name) + "</td><td>" + o.games + "</td><td>" + o.won + "</td><td>" + o.lost + "</td></tr>"; }).join("") +
        "</table></div>" : '<div class="empty">No finished games against others.</div>');
      h.push("<h2>Games of " + esc(st.name) + " <small>tap for rounds &amp; heatmap</small></h2>", gameRows(st.recent || [], st.name));
      body.innerHTML = h.join("");
      drawHeat("pHeat", st.throws);
      body.querySelectorAll("[data-pl]").forEach(function (r) { r.onclick = function () { statPlayer = r.getAttribute("data-pl"); go("player"); }; });
      body.querySelectorAll("[data-mf]").forEach(function (r) {
        r.onclick = function () { $("#statMode").value = r.getAttribute("data-mf"); renderers.player(); body.parentNode.scrollTop = 0; };
      });
      bindGames(body);
    }).catch(function (e) { body.innerHTML = errBox(e); });
  };

  // ---------------------------------------------------------------- one game: players, heatmap, every round
  var GAME_COLS = {
    x01: [["Ø", "avg", 2], ["First 9", "first9", 2], ["CO %", "checkout_pct", 1], ["Best out", "highest_finish"], ["180", "n180"]],
    cricket: [["Score", "score"], ["Hits", "hits"], ["Hit %", "hit_rate", 1]]
  };
  function gameCols(g) {
    if (GAME_COLS[g.mode]) return GAME_COLS[g.mode];
    var cols = [], seen = {};                                    // other modes (PC training): what their stats have
    [["Score", "score"], ["Points", "points"], ["Hits", "hits"], ["Hit %", "hit_rate", 1], ["Ø", "avg", 2]].forEach(function (c) {
      if ((g.players || []).some(function (p) { return p.stats && typeof p.stats[c[1]] === "number"; }) && !seen[c[1]]) { seen[c[1]] = 1; cols.push(c); }
    });
    return cols;
  }
  renderers.detail = function () {
    var body = $("#detailBody");
    $("#detailTitle").textContent = "Game";
    body.innerHTML = '<div class="empty">Loading…</div>';
    request("GET", "/api/stats/game?id=" + encodeURIComponent(statGame), null, 20000).then(function (g) {
      $("#detailTitle").textContent = modeTitle(g.mode, g.title);
      var players = g.players || [], throws = g.throws || [], multi = players.length > 1;
      var h = ['<p class="muted">' + esc(shortDate(g.started)) + (g.origin ? " · " + esc(g.origin) : "") + " · " + g.darts + " darts · " +
               (g.finished ? (g.winner && multi ? "🏆 " + esc(g.winner) : "finished") : "not finished") + "</p>"];
      var cols = gameCols(g);
      h.push('<div class="tblw"><table class="tbl"><tr><th>Player</th><th>Darts</th>' + cols.map(function (c) { return "<th>" + c[0] + "</th>"; }).join("") + "</tr>" +
        players.map(function (p) {
          var s = p.stats || {};
          return '<tr data-pl="' + esc(p.name) + '"><td>' + (p.won && multi ? "🏆 " : "") + esc(p.name) + "</td><td>" + fmt(p.darts) + "</td>" +
                 cols.map(function (c) { var v = s[c[1]]; return "<td>" + (typeof v === "number" ? f1(v, c[2]) : fmt(v)) + "</td>"; }).join("") + "</tr>";
        }).join("") + "</table></div>");
      h.push("<h2>Heatmap</h2>");
      if (multi) h.push('<div class="chips sel" id="hSel"><button class="chip on" data-pi="">All</button>' +
        players.map(function (p, i) { return '<button class="chip" data-pi="' + (p.position === undefined ? i : p.position) + '">' + esc(p.name) + "</button>"; }).join("") + "</div>");
      h.push(heatBox("gHeat"));
      h.push("<h2>Rounds</h2>", roundsHtml(g));
      body.innerHTML = h.join("");
      function heatFor(pi) {
        drawHeat("gHeat", throws.filter(function (t) { return pi === "" || t.pi === +pi; }).map(function (t) { return [t.x, t.y, t.label]; }));
      }
      heatFor("");
      body.querySelectorAll("#hSel .chip").forEach(function (b) {
        b.onclick = function () {
          body.querySelectorAll("#hSel .chip").forEach(function (c) { c.classList.toggle("on", c === b); });
          heatFor(b.getAttribute("data-pi"));
        };
      });
      body.querySelectorAll("[data-pl]").forEach(function (r) { r.onclick = function () { statPlayer = r.getAttribute("data-pl"); go("player"); }; });
    }).catch(function (e) { body.innerHTML = errBox(/not found|404/.test(e.message || "") ? new Error("This game is not on the server (any more), or the server is still updating.") : e); });
  };
  function roundsHtml(g) {
    var players = g.players || [], names = {}, groups = [], last = null;
    players.forEach(function (p, i) { names[p.position === undefined ? i : p.position] = p.name; });
    (g.throws || []).forEach(function (t) {                       // consecutive darts of one player in one turn = one round
      var key = t.pi + "|" + t.leg + "|" + t.turn;
      if (!last || last.key !== key) { last = { key: key, pi: t.pi, leg: t.leg, turn: t.turn, darts: [] }; groups.push(last); }
      last.darts.push(t);
    });
    if (!groups.length) return '<div class="empty">No darts.</div>';
    var visits = {}, legs = {};                                  // X01: the k-th round of a player in a leg = their k-th visit
    (g.visits || []).forEach(function (v) { var k = v.position + "|" + v.leg; (visits[k] = visits[k] || []).push(v); });
    groups.forEach(function (gr) { legs[gr.leg] = 1; });
    var manyLegs = Object.keys(legs).length > 1, count = {}, curLeg = null, out = [], rest = {};
    var start = g.mode === "x01" && g.options && +g.options.start;           // X01: score left after each visit
    groups.forEach(function (gr) {
      if (manyLegs && gr.leg !== curLeg) { curLeg = gr.leg; out.push("<h2>Leg " + esc(gr.leg) + "</h2>"); }
      var k = gr.pi + "|" + gr.leg;
      count[k] = (count[k] || 0) + 1;
      var v = (visits[k] || [])[count[k] - 1];
      var pts = v ? v.points : gr.darts.reduce(function (a, t) { return a + (t.points || 0); }, 0);
      var cls = v && v.bust ? " bust" : v && v.finish ? " fin" : "";
      var left = "";
      if (start && v) {
        rest[k] = (rest[k] === undefined ? start : rest[k]) - (v.bust ? 0 : v.points);
        left = "<small>" + rest[k] + "</small>";
      }
      var darts = gr.darts.map(function (t) {
        var miss = !t.label || t.label === "MISS";
        return '<i class="' + (miss ? "miss" : "") + '">' + esc(miss ? "–" : t.label) + (t.hit === true ? "✓" : "") + "</i>";
      }).join("");
      out.push('<div class="round' + cls + '"><span class="w">' + esc(players.length > 1 ? names[gr.pi] || "?" : "") + "<br>R" + count[k] +
               '</span><span class="d">' + darts + '</span><span class="p">' + (v && v.bust ? "bust" : pts) + left + "</span></div>");
    });
    return '<div class="rounds">' + out.join("") + "</div>";
  }

  // ================================================================ settings
  renderers.settings = function () {
    $("#sUrl").value = settings.url || "";
    $("#sToken").value = settings.token || "";
    $("#sDevice").value = settings.device || "Phone";
    $("#sMsg").textContent = "";
    $("#sDev").classList.toggle("on", developer());
    renderSyncInfo();
    renderVersion();
  };
  function renderVersion(text, ok) {
    var c = Updater.current(), r = Updater.ready();
    $("#verInfo").textContent = "App " + (c.app || VERSION) + " · " +
      (c.version === "built-in" ? "built-in files" : "update " + c.version.slice(0, 7) + " (" + (c.date || "") + ": " + (c.message || "") + ")") +
      (r ? " · ready to install: " + r.version.slice(0, 7) : "");
    $("#vBuiltIn").disabled = c.version === "built-in";
    var m = $("#vMsg");
    m.textContent = text || "";
    m.className = "msg " + (ok ? "ok" : "err");
  }
  function updateOpts() {
    return { request: function (method, path) { return request(method, path, null, 20000); },
             base: function () { return goodBase; }, headers: authHeaders };
  }
  function checkUpdate(manual) {
    if (!configured()) { if (manual) renderVersion("Set the server first.", false); return Promise.resolve(); }
    if (manual) renderVersion("Checking…", true);
    return Updater.check(updateOpts()).then(function (r) {
      if (manual) {
        if (r.state === "ready") renderVersion("✓ New version " + r.version.slice(0, 7) + " downloaded — tap ‘Update now’ on the home screen.", true);
        else if (r.state === "current") renderVersion("✓ Up to date.", true);
        else renderVersion(r.text, false);
      }
      if (!$("#home").classList.contains("hidden")) renderers.home();
    }, function (e) {
      if (manual) renderVersion("✗ " + (e.message || e), false);
    });
  }
  $("#vCheck").onclick = function () {
    checkUpdate(true).then(function () { if (Updater.ready()) { renderVersion(); if (confirm("New version downloaded. Update now?")) Updater.apply(); } });
  };
  $("#vBuiltIn").onclick = function () {
    if (confirm("Go back to the version built into the app (until the next update)?")) Updater.builtIn();
  };
  function readSettings() {
    settings = { url: $("#sUrl").value.trim(), token: $("#sToken").value.trim(), device: $("#sDevice").value.trim() || "Phone",
                 developer: developer() };
    goodBase = null;
  }
  function msg(text, ok) { var m = $("#sMsg"); m.textContent = text; m.className = "msg " + (ok ? "ok" : "err"); }
  $("#sTest").onclick = function () {
    readSettings();
    msg("Connecting…", true);
    request("GET", "/api/ping", null, 8000).then(function (r) {
      if (r.server !== "dartcam") throw new Error("that is not a DartCam server");
      msg("✓ Connected to the DartCam server " + (r.version || "") + " (" + goodBase.replace(/^https?:\/\//, "") + ")", true);
    }).catch(function (e) { msg("✗ " + (e.message || e), false); });
  };
  $("#sSave").onclick = function () {
    readSettings();
    store("dc.settings", settings);
    $("#sDevice").value = settings.device;
    msg("Saved. Syncing…", true);
    upload(true).then(function (ok) {
      if (ok) { msg("✓ Saved and synced as \"" + device() + "\"", true); refreshNames(); }
      else msg("Saved, but the sync failed: " + sync.error, false);
    });
  };
  $("#sDev").onclick = function () {
    var s = load("dc.settings", settings);           // only this switch: unsaved server fields stay as typed
    s.developer = settings.developer = !developer();
    store("dc.settings", s);
    $("#sDev").classList.toggle("on", developer());
    msg(developer() ? "Developer mode on: the test mode is on the start screen." : "Developer mode off.", true);
  };
  function renderSyncInfo() {
    var n = games.filter(function (g) { return g.events.length && counts(g); }).length;
    var t = n + " game" + (n === 1 ? "" : "s") + " on this phone, uploaded as \"" + device() + "\" — they show up in the " +
            "statistics of the PCs and of the server like the games of a PC.";
    t += sync.last ? " Last sync: " + shortDate(sync.last) + "." : " Not synced yet.";
    if (pending()) t += " Changes are waiting" + (sync.error ? " (" + sync.error + ")" : "") + ".";
    $("#syncInfo").textContent = t;
  }

  // ================================================================ start
  buildKeypad();
  home();
  Updater.started();                                    // this version starts fine (MainActivity safety net)
  Updater.cleanup();
  if (configured()) { refreshNames(); if (pending()) upload(); checkUpdate(false); }
  getSQL();                                            // load the database engine early
})();
