/*
 * app.js - the DartCam phone app: play X01 / Cricket by tapping what you hit, keep every game on the phone
 * and upload them to the DartCam server as the device "<name>/history.db" (like cloudsync.py on a PC),
 * statistics of all devices from the server (/api/stats).
 *
 * Stored in localStorage:
 *   dc.settings  {url, token, device}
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
  var screens = ["home", "setup", "play", "stats", "player", "settings"];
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
    return { "Authorization": "Bearer " + settings.token, "X-DartCam-PC": device(), "X-DartCam-Version": VERSION };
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
    return esc(g.title || g.key) + " · " + esc(g.names.join(" vs "));
  }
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
    var list = games.filter(function (g) { return g.events.some(function (e) { return e !== "next"; }); })
      .slice(-30).reverse();
    $("#recent").innerHTML = list.length ? list.map(function (g) {
      var res = g.finished ? "<b>" + esc(g.winner || "–") + "</b>won" : "<b>…</b>unfinished";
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
                 "It is also removed from the statistics on the server.")) return;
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
    $("#setupTitle").textContent = setup.key === "x01" ? "X01" : "Cricket";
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
      : [["Score", "score"], ["Hits", "hits"], ["Hit %", "hit_rate"]];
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
  var statPlayer = null;
  renderers.stats = function () { loadStats(); };
  $("#statsReload").onclick = function () { loadStats(); };
  $("#scope").onchange = loadStats;
  $("#statMode").onchange = loadStats;
  function fmt(v, unit) { return v === null || v === undefined || v === "" ? "–" : esc(v) + (unit || ""); }
  function loadStats() {
    var body = $("#statsBody");
    if (!configured()) { body.innerHTML = '<div class="empty">Set the server in Settings to see the statistics of all devices.</div>'; return; }
    body.innerHTML = '<div class="empty">Loading…</div>';
    var scope = $("#scope").value || "all", mode = $("#statMode").value;
    var before = pending() ? upload() : Promise.resolve();          // own new games first
    before.then(function () {
      return request("GET", "/api/stats?scope=" + encodeURIComponent(scope) + "&mode=" + encodeURIComponent(mode), null, 20000);
    }).then(function (d) {
      var sel = $("#scope");
      if (!sel.options.length) {
        sel.innerHTML = (d.scopes || []).map(function (s) { return '<option value="' + esc(s[0]) + '">' + esc(s[1]) + "</option>"; }).join("");
        sel.value = scope;
      }
      store("dc.names", (d.leaderboard || []).map(function (r) { return r.name; }));
      var rows = (d.leaderboard || []).map(function (p) {
        var right = p.x01 && p.x01.avg ? "<b>Ø " + fmt(p.x01.avg) + "</b>" + fmt(p.won) + " won"
                                       : "<b>" + fmt(p.won) + " won</b>" + (p.win_rate === null ? "" : fmt(p.win_rate, " %"));
        return '<button class="item" data-n="' + esc(p.name) + '"><div class="l"><b>' + esc(p.name) + "</b><span>" + p.games + " games · " +
               p.darts + " darts" + (p.win_rate !== null && p.x01 && p.x01.avg ? " · " + p.win_rate + " % won" : "") + '</span></div><div class="r">' + right + "</div></button>";
      });
      body.innerHTML = '<p class="muted">' + d.total + " games on the server (all devices).</p>" +
        '<div class="list">' + (rows.join("") || '<div class="empty">No games in this selection.</div>') + "</div>";
      body.querySelectorAll(".item").forEach(function (b) {
        b.onclick = function () { statPlayer = b.getAttribute("data-n"); go("player"); };
      });
    }).catch(function (e) {
      body.innerHTML = '<div class="empty">Statistics not available:<br>' + esc(e.message || e) + "</div>";
    });
  }
  renderers.player = function () {
    $("#playerName").textContent = statPlayer || "";
    var body = $("#playerBody");
    body.innerHTML = '<div class="empty">Loading…</div>';
    var scope = $("#scope").value || "all", mode = $("#statMode").value;
    request("GET", "/api/stats/player?name=" + encodeURIComponent(statPlayer) + "&scope=" + encodeURIComponent(scope) +
            "&mode=" + encodeURIComponent(mode), null, 20000).then(function (s) {
      function kv(items) {
        return '<div class="kv">' + items.map(function (it) { return "<div><b>" + fmt(it[1], it[2]) + "</b><span>" + it[0] + "</span></div>"; }).join("") + "</div>";
      }
      var h = [kv([["games", s.games], ["won", s.won], ["win rate", s.win_rate, " %"], ["darts", s.darts],
                   ["hit rate", s.hit_rate, " %"], ["lost", s.lost]])];
      var x = s.x01;
      if (x) {
        h.push("<h2>X01</h2>", kv([["average", x.avg], ["first 9", x.first9], ["best game Ø", x.best_avg],
          ["checkout", x.checkout_pct, " %"], ["best finish", x.highest_finish], ["best visit", x.highest_visit],
          ["180s", x.n180], ["140+", x.n140], ["100+", x.n100], ["legs won", x.legs_won], ["best leg", x.best_leg, x.best_leg ? " darts" : ""],
          ["busts", x.busts]]));
      }
      if ((s.per_mode || []).length) {
        h.push("<h2>Per mode</h2>", '<div class="list">' + s.per_mode.map(function (m) {
          return '<div class="item"><div class="l"><b>' + esc(m.title || m.mode) + "</b><span>" + m.games + " games · " + m.won + ' won</span></div><div class="r">' +
                 esc(m.avg_text || "") + (m.best_text ? "<br>best " + esc(m.best_text) : "") + "</div></div>";
        }).join("") + "</div>");
      }
      if ((s.opponents || []).length) {
        h.push("<h2>Against</h2>", '<div class="list">' + s.opponents.map(function (o) {
          return '<div class="item"><div class="l"><b>' + esc(o.name) + "</b><span>" + o.games + ' games</span></div><div class="r"><b>' + o.won + " : " + o.lost + "</b>won : lost</div></div>";
        }).join("") + "</div>");
      }
      if ((s.recent || []).length) {
        h.push("<h2>Recent games</h2>", '<div class="list">' + s.recent.map(function (g) {
          var me = (g.players || []).filter(function (p) { return p.name && p.name.toLowerCase() === statPlayer.toLowerCase(); })[0] || {};
          return '<div class="item"><div class="l"><b>' + esc(g.title || g.mode) + "</b><span>" + shortDate(g.started) + (g.origin ? " · " + esc(g.origin) : "") +
                 " · " + esc((g.players || []).map(function (p) { return p.name; }).join(" vs ")) + '</span></div><div class="r"><b>' +
                 (me.won ? "won" : g.finished ? (g.winner ? "lost" : "–") : "…") + "</b>" + esc(me.main === undefined ? "" : me.main) + "</div></div>";
        }).join("") + "</div>");
      }
      body.innerHTML = h.join("");
    }).catch(function (e) { body.innerHTML = '<div class="empty">' + esc(e.message || e) + "</div>"; });
  };

  // ================================================================ settings
  renderers.settings = function () {
    $("#sUrl").value = settings.url || "";
    $("#sToken").value = settings.token || "";
    $("#sDevice").value = settings.device || "Phone";
    $("#sMsg").textContent = "";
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
    settings = { url: $("#sUrl").value.trim(), token: $("#sToken").value.trim(), device: $("#sDevice").value.trim() || "Phone" };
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
  function renderSyncInfo() {
    var n = games.filter(function (g) { return g.events.length; }).length;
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
