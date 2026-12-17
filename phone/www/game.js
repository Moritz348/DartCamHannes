/*
 * game.js - X01, Cricket and the test mode for the phone: a 1:1 port of modes.py (Mode, X01Mode, CricketMode, TestMode),
 * x01.checkout and board.hit_from_label. Same events, same throws() / visits() / state() as on the PC,
 * so the games land in history.db exactly like games played there.
 *
 * Keep it in step with modes.py. Check with:  node phone/test_game.js
 */
(function (root) {
  "use strict";

  // ------------------------------------------------------------------ board.Hit
  function Hit(base, multiplier, label) {
    return { base: base, multiplier: multiplier, label: label, x: null, y: null,
             points: base * multiplier, is_double: multiplier === 2 };
  }

  function hitFromLabel(label) {
    var t = String(label).trim().toUpperCase();
    if (t === "MISS" || t === "M" || t === "0" || t === "") return Hit(0, 0, "MISS");
    if (t === "BULL" || t === "50" || t === "DB" || t === "D25") return Hit(25, 2, "BULL");
    if (t === "25" || t === "SB" || t === "OB") return Hit(25, 1, "25");
    var mult = 1;
    if ("TDS".indexOf(t[0]) >= 0) { mult = { T: 3, D: 2, S: 1 }[t[0]]; t = t.slice(1); }
    var n = parseInt(t, 10);
    if (!(n >= 1 && n <= 20) || String(n) !== t) throw new Error("not a dart: " + label);
    return Hit(n, mult, (mult === 3 ? "T" : mult === 2 ? "D" : "") + n);
  }

  // ------------------------------------------------------------------ x01.checkout
  var SETUP = [], FINISH = [], BY_POINTS = {}, coCache = {};
  (function () {
    var n;
    for (n = 20; n >= 1; n--) SETUP.push(Hit(n, 3, "T" + n));
    SETUP.push(Hit(25, 1, "25"));
    for (n = 20; n >= 1; n--) SETUP.push(Hit(n, 1, String(n)));
    for (n = 20; n >= 1; n--) SETUP.push(Hit(n, 2, "D" + n));
    SETUP.push(Hit(25, 2, "BULL"));
    [20, 16, 18, 12, 10, 8, 19, 17, 15, 14, 13, 11, 9, 7, 6, 5, 4, 3, 2, 1].forEach(function (d) {
      FINISH.push(Hit(d, 2, "D" + d));
    });
    FINISH.push(Hit(25, 2, "BULL"));
    SETUP.forEach(function (h) { if (!(h.points in BY_POINTS)) BY_POINTS[h.points] = h; });
  })();

  function checkout(remaining, dartsLeft, doubleOut) {
    if (doubleOut === undefined) doubleOut = true;
    var key = remaining + "," + dartsLeft + "," + doubleOut;
    if (key in coCache) return coCache[key];
    var result = null;
    var finishers = doubleOut ? FINISH : SETUP;
    if ((doubleOut && remaining >= 2 && remaining <= 170) || (!doubleOut && remaining >= 1 && remaining <= 180)) {
      outer:
      for (var n = 1; n <= dartsLeft; n++) {
        for (var i = 0; i < finishers.length; i++) {
          var f = finishers[i], rest = remaining - f.points;
          if (n === 1 && rest === 0) result = [f.label];
          else if (n === 2 && (rest in BY_POINTS)) result = [BY_POINTS[rest].label, f.label];
          else if (n === 3) {
            for (var j = 0; j < SETUP.length; j++) {
              var a = SETUP[j], b = BY_POINTS[rest - a.points];
              if (b) { result = [a.label, b.label, f.label]; break; }
            }
          }
          if (result) break outer;
        }
      }
    }
    coCache[key] = result;
    return result;
  }

  // ------------------------------------------------------------------ helpers
  // Python's round(x, n): the exact decimal value of the float, exact halves to the even digit
  function pyRound(x, n) {
    if (!isFinite(x)) return x;
    var neg = x < 0, s = Math.abs(x).toFixed(40);         // toFixed is exact for |x| < 1e21
    var dot = s.indexOf("."), keep = s.slice(0, dot) + s.slice(dot + 1, dot + 1 + n), rest = s.slice(dot + 1 + n);
    var v = BigInt(keep), first = rest.charCodeAt(0) - 48, tail = /[1-9]/.test(rest.slice(1));
    if (first > 5 || (first === 5 && (tail || v % 2n === 1n))) v += 1n;
    var r = Number(v) / Math.pow(10, n);
    return neg ? -r : r;
  }
  function pct(a, b) { return b ? pyRound(100.0 * a / b, 1) : 0.0; }
  function round2(v) { return pyRound(v, 2); }
  function sum(arr, f) { var s = 0; arr.forEach(function (x) { s += f ? f(x) : x; }); return s; }

  function newPlayer(name) {
    return { name: name, darts: 0, turns: [], done: false };
  }

  // ------------------------------------------------------------------ Mode (base)
  function Mode(names, options) {
    names = (names || []).map(function (n) { return String(n).trim(); }).filter(Boolean);
    this.names = names.length ? names : ["Player 1"];
    this.options = this.parseOptions(options || {});
    this.events = [];
    this._replay();
  }
  Mode.prototype.DARTS_PER_TURN = 3;
  Mode.prototype.kind = "game";
  Mode.prototype.counts = true;         // false: never saved to the statistics (test mode)
  Mode.prototype.developer = false;     // true: only offered in developer mode
  Mode.prototype.OPTIONS = [];

  Mode.prototype.parseOptions = function (given) {
    var out = {};
    this.OPTIONS.forEach(function (o) {
      var v = (o.key in given) ? given[o.key] : o.default;
      if (o.type === "bool") v = (typeof v === "boolean") ? v : ["1", "true", "yes", "on"].indexOf(String(v).trim().toLowerCase()) >= 0;
      else if (o.type === "int") {
        v = parseInt(v, 10);
        if (isNaN(v)) v = o.default;
        if ("min" in o) v = Math.max(o.min, Math.min(o.max, v));
      }
      out[o.key] = v;
    });
    return out;
  };

  Mode.prototype._reset = function () {
    var self = this;
    this.players = this.names.map(function (n) { return self._newPlayer(n); });
    this.current = 0;
    this.turn = [];
    this.finished = false;
    this.winner = null;
    this.round = 1;
    this.last_event = null;
    this._closed = false;
    this._hooked = false;
    this._throws = [];
    this._setup();
  };
  Mode.prototype._newPlayer = function (name) { return newPlayer(name); };
  Mode.prototype._setup = function () {};

  Mode.prototype._replay = function () {
    var evs = this.events;
    this.events = [];
    this._reset();
    for (var i = 0; i < evs.length; i++) this._apply(evs[i]);
  };

  Object.defineProperty(Mode.prototype, "player", { get: function () { return this.players[this.current]; } });
  Mode.prototype.turnOver = function () {
    return this.finished || this._closed || this.turn.length >= this.DARTS_PER_TURN;
  };

  Mode.prototype._apply = function (ev) {
    var res;
    if (ev[0] === "dart") {
      if (this.turnOver()) return null;
      var hit = ev[1], p = this.player, tgt = this.target();
      var th = { player: p.name, pi: this.current, x: null, y: null, label: hit.label, target: tgt,
                 points: hit.points, turn: p.turns.length, leg: this.leg_no || 0 };
      this._throws.push(th);
      this.turn.push(hit);
      p.darts += 1;
      res = this._dart(p, hit) || { type: "score", text: hit.label };
      th.hit = this._hitFlag(hit, tgt, res);
      if (this.turnOver() && !this._hooked) {
        var closing = this._closeTurn(p);
        if (["game_won", "set_won", "leg_won"].indexOf(res.type) < 0) res = closing || res;
      }
    } else if (ev[0] === "next") {
      if (this.finished) return null;
      var q = this.player;
      res = null;
      if (!this._hooked) res = this._closeTurn(q);
      q.turns.push(this.turn.slice());
      this.turn = []; this._closed = false; this._hooked = false;
      if (!this.finished) {
        this._advance();
        res = { type: "next", text: this.player.name + ", you're up!" };
      }
      res = res || { type: "finished", text: "Finished" };
    } else {
      return null;
    }
    this.events.push(ev);
    this.last_event = res;
    return res;
  };

  Mode.prototype._closeTurn = function (p) {
    this._hooked = true;
    var res = this._turnClosed(p);
    if (this.finished) return this._endEvent();
    return res;
  };
  Mode.prototype._finish = function (winner) { this.finished = true; this.winner = winner; };
  Mode.prototype._endEvent = function () {
    return { type: "game_won", text: this.winner ? this.winner + " wins!" : "Game over" };
  };
  Mode.prototype._advance = function () {
    var n = this.players.length, i = this.current;
    for (var k = 0; k < n; k++) {
      var j = (i + 1) % n;
      if (j <= i) this.round += 1;
      i = j;
      if (!this.players[i].done) break;
    }
    this.current = i;
  };
  Mode.prototype._hitFlag = function (hit, target, res) {
    var t = (res || {}).type;
    if (t === "hit_target" || t === "game_won") return true;
    if (t === "miss_target") return false;
    return null;
  };
  Mode.prototype._dart = function () { return null; };
  Mode.prototype._turnClosed = function () { return null; };

  // actions
  Mode.prototype.add = function (hit) {
    if (typeof hit === "string") hit = hitFromLabel(hit);
    if (this.finished) return { type: "refused", text: hit.label + " ignored - finished" };
    if (this.turnOver()) return { type: "refused", text: hit.label + " ignored - the turn is over" };
    return this._apply(["dart", hit]);
  };
  Mode.prototype.nextPlayer = function () { return this._apply(["next"]) !== null; };
  Mode.prototype.undo = function () {
    if (!this.events.length) return null;
    var ev = this.events.pop();
    this._replay();
    return ev;
  };
  // events as plain JSON (["T20", "next", ...]) and back
  Mode.prototype.eventLabels = function () {
    return this.events.map(function (e) { return e[0] === "dart" ? e[1].label : "next"; });
  };
  Mode.prototype.loadLabels = function (labels) {
    this.events = (labels || []).map(function (l) { return l === "next" ? ["next"] : ["dart", hitFromLabel(l)]; });
    this._replay();
  };

  Mode.prototype.target = function () { return null; };
  Mode.prototype.hint = function () { return ""; };
  Mode.prototype._main = function () { return ""; };
  Mode.prototype._sub = function () { return ""; };
  Mode.prototype._stats = function (p) { return { darts: p.darts }; };

  Mode.prototype.state = function () {
    var self = this;
    return {
      mode: this.key, key: this.key, title: this.title, kind: this.kind,
      options: Object.assign({}, this.options),
      players: this.players.map(function (p, i) {
        return { name: p.name, main: self._main(p), sub: self._sub(p),
                 active: i === self.current && !self.finished, done: p.done, stats: self._stats(p) };
      }),
      turn: this.turn.map(function (h) { return h.label; }),
      turn_hits: this.turn.map(function (h) { return { label: h.label, x: null, y: null }; }),
      turn_over: this.turnOver(),
      darts_left: this.turnOver() ? 0 : this.DARTS_PER_TURN - this.turn.length,
      target: this.target(), hint: this.hint(),
      finished: this.finished, winner: this.winner, round: this.round,
      event: this.last_event
    };
  };
  Mode.prototype.throws = function () {
    return this._throws.map(function (t) { return Object.assign({}, t); });
  };
  Mode.prototype.visits = function () { return []; };

  function inherit(Child, props) {
    Child.prototype = Object.create(Mode.prototype);
    Child.prototype.constructor = Child;
    Object.keys(props).forEach(function (k) { Child.prototype[k] = props[k]; });
  }

  // ------------------------------------------------------------------ X01
  function X01Mode(names, options) {
    options = Object.assign({}, options || {});
    var start = parseInt(options.start === undefined ? 501 : options.start, 10);
    if (isNaN(start)) throw new Error("X01 start score must be a number");
    if (start < 2) throw new Error("X01 start score must be at least 2");
    options.start = start;
    Mode.call(this, names, options);
  }
  inherit(X01Mode, {
    key: "x01",
    title: "X01",
    OPTIONS: [
      { key: "start", type: "int", default: 501, min: 2, max: 100000 },
      { key: "double_out", type: "bool", default: true },
      { key: "double_in", type: "bool", default: false },
      { key: "legs", type: "int", default: 1, min: 1, max: 11 },
      { key: "sets", type: "int", default: 1, min: 1, max: 7 }
    ],
    _hitFlag: function () { return null; },
    turnPoints: function () { return this._bust ? 0 : sum(this.turn, function (h) { return h.points; }); },
    _newPlayer: function (name) {
      var start = this.options.start;
      var p = newPlayer(name);
      Object.assign(p, { start: start, remaining: start, opened: true, legs: 0, sets: 0, records: [],
                         leg_visits: 0, turn_start: start, turn_opened: true, co_attempts: 0, co_hits: 0,
                         points_done: 0 });
      p.opened = p.turn_opened = !this.options.double_in;
      return p;
    },
    _setup: function () {
      var o = this.options;
      this.title = o.start + (o.double_in ? " DI" : "") + (o.double_out ? " DO" : " SO");
      this.leg_no = 0;
      this.leg_over = false;
      this._bust = false;
    },
    turnOver: function () { return Mode.prototype.turnOver.call(this) || this.leg_over; },
    _dart: function (p, hit) {
      var dOut = this.options.double_out, dIn = this.options.double_in;
      if (this.turn.length === 1) { p.turn_start = p.remaining; p.turn_opened = p.opened; }
      if (p.opened && checkout(p.remaining, 1, dOut) !== null) p.co_attempts += 1;
      var pts = hit.points;
      if (dIn && !p.opened) {
        if (hit.is_double) p.opened = true;
        else pts = 0;
      }
      var nw = p.remaining - pts;
      if (nw < 0 || (dOut && nw === 1) || (nw === 0 && dOut && !hit.is_double)) {
        this._bust = this._closed = true;
        p.remaining = p.turn_start; p.opened = p.turn_opened;
        return { type: "bust", text: "BUST (" + hit.label + ")" };
      }
      p.remaining = nw;
      if (nw === 0) return this._legWon(p);
      return { type: "score", text: hit.label };
    },
    _legWon: function (p) {
      p.co_hits += 1;
      this._closed = this.leg_over = true;
      p.legs += 1;
      var o = this.options;
      if (p.legs < o.legs) return { type: "leg_won", text: p.name + " wins the leg!" };
      if (o.sets <= 1) { this._finish(p.name); return { type: "game_won", text: p.name + " wins!" }; }
      p.sets += 1;
      this.players.forEach(function (q) { q.legs = 0; });
      if (p.sets >= o.sets) { this._finish(p.name); return { type: "game_won", text: p.name + " wins!" }; }
      return { type: "set_won", text: p.name + " wins the set!" };
    },
    _turnClosed: function (p) {
      p.leg_visits += 1;
      var pts = this._bust ? 0 : (this.turn.length ? p.turn_start - p.remaining : 0);
      var finish = (p.remaining === 0 && this.turn.length) ? p.turn_start : 0;
      p.records.push({ leg: this.leg_no, n: p.leg_visits, points: pts, darts: this.turn.length,
                       bust: this._bust, finish: finish });
      if (pts === 180 && !this.finished && !this.leg_over) return { type: "180", text: "ONE HUNDRED AND EIGHTY!" };
      return null;
    },
    _advance: function () {
      this._bust = false;
      if (this.leg_over) {
        this.leg_over = false;
        this.leg_no += 1;
        var di = this.options.double_in;
        this.players.forEach(function (q) {
          q.points_done += q.start - q.remaining;
          q.remaining = q.turn_start = q.start;
          q.opened = q.turn_opened = !di;
          q.leg_visits = 0;
        });
        this.current = this.leg_no % this.players.length;
        this.round = 1;
        return;
      }
      Mode.prototype._advance.call(this);
    },
    checkoutNow: function () {
      var p = this.player;
      if (this.turnOver() || !p.opened) return null;
      return checkout(p.remaining, this.DARTS_PER_TURN - this.turn.length, this.options.double_out);
    },
    target: function () { var co = this.checkoutNow(); return co ? co[0] : null; },
    hint: function () {
      var p = this.player;
      if (this.finished) return this.winner + " wins!";
      if (this.leg_over) return "Leg won - next leg";
      if (this._bust) return "BUST";
      if (!p.opened) return "Double in!";
      var co = this.checkoutNow();
      return co ? co.join(" · ") : "";
    },
    _main: function (p) { return p.remaining; },
    _sub: function (p) {
      var o = this.options, parts = [];
      if (o.sets > 1) parts.push("Sets " + p.sets);
      if (o.legs > 1 || o.sets > 1) parts.push("Legs " + p.legs);
      parts.push("Ø " + pyRound(this._stats(p).avg, 1).toFixed(1));
      return parts.join(" · ");
    },
    _stats: function (p) {
      var recs = p.records, live = p === this.player && this.turn.length && !this._hooked;
      var current = live ? p.turn_start - p.remaining : 0;
      var scored = p.points_done + (p.start - p.remaining);
      var f9 = recs.filter(function (r) { return r.n <= 3; });
      var f9Pts = sum(f9, function (r) { return r.points; }), f9Darts = sum(f9, function (r) { return r.darts; });
      if (live && p.leg_visits < 3) { f9Pts += current; f9Darts += this.turn.length; }
      var visits = recs.filter(function (r) { return !r.bust; }).map(function (r) { return r.points; });
      return {
        darts: p.darts,
        avg: p.darts ? round2(3.0 * scored / p.darts) : 0.0,
        first9: f9Darts ? round2(3.0 * f9Pts / f9Darts) : 0.0,
        checkout_pct: pct(p.co_hits, p.co_attempts),
        checkouts: p.co_hits + "/" + p.co_attempts,
        highest_finish: Math.max.apply(null, [0].concat(recs.map(function (r) { return r.finish; }))),
        n180: visits.filter(function (v) { return v === 180; }).length,
        n140: visits.filter(function (v) { return v >= 140 && v < 180; }).length,
        n100: visits.filter(function (v) { return v >= 100 && v < 140; }).length,
        legs: p.legs, sets: p.sets, remaining: p.remaining,
        last: recs.length ? recs[recs.length - 1].points : null
      };
    },
    visits: function () {
      var out = [];
      this.players.forEach(function (p, i) {
        p.records.forEach(function (r) { out.push(Object.assign({}, r, { player: p.name, pi: i })); });
      });
      return out;
    },
    state: function () {
      var s = Mode.prototype.state.call(this);
      s.bust = this._bust;
      s.turn_points = this.turnPoints();
      s.checkout = this.checkoutNow();
      s.leg = this.leg_no + 1;
      return s;
    }
  });

  // ------------------------------------------------------------------ Cricket
  function CricketMode(names, options) { Mode.call(this, names, options); }
  function cName(n) { return n === 25 ? "BULL" : String(n); }
  inherit(CricketMode, {
    key: "cricket",
    title: "Cricket",
    OPTIONS: [
      { key: "low", type: "int", default: 15, min: 1, max: 20 },
      { key: "bull", type: "bool", default: true },
      { key: "points", type: "bool", default: true }
    ],
    _setup: function () {
      var nums = [];
      for (var n = 20; n >= this.options.low; n--) nums.push(n);
      if (this.options.bull) nums.push(25);
      this.NUMBERS = nums;
      this.players.forEach(function (p) {
        p.marks = {};
        nums.forEach(function (k) { p.marks[k] = 0; });
        p.score = 0;
        p.hits = 0;
      });
    },
    _allClosed: function (p) { return this.NUMBERS.every(function (n) { return p.marks[n] >= 3; }); },
    _openForSomeone: function (p, n) {
      return this.players.some(function (q) { return q !== p && q.marks[n] < 3; });
    },
    _dart: function (p, hit) {
      var n = hit.base, self = this;
      if (!(n in p.marks)) return { type: "miss_target", text: hit.label + " - no Cricket number" };
      var before = p.marks[n];
      p.marks[n] = before + hit.multiplier;
      p.hits += 1;
      var extra = Math.max(0, p.marks[n] - 3) - Math.max(0, before - 3);
      var pts = (this.options.points && extra && this._openForSomeone(p, n)) ? extra * n : 0;
      p.score += pts;
      var text = hit.label + " - " + cName(n) + " " + Math.min(p.marks[n], 3) + "/3" +
                 (before < 3 && p.marks[n] >= 3 ? " closed" : "");
      if (pts) text += " +" + pts;
      var everyone = this.players.every(function (q) { return self._allClosed(q); });
      var top = Math.max.apply(null, this.players.map(function (q) { return q.score; }));
      if (everyone || (this._allClosed(p) && p.score >= top)) {
        var winners = this.players.filter(function (q) { return q.score === top && (self._allClosed(q) || everyone); });
        this._finish(winners.map(function (q) { return q.name; }).join(" & ") || p.name);
        this._closed = true;
        return { type: "game_won", text: this.winner + " wins!" };
      }
      return { type: "hit_target", text: text };
    },
    hint: function () {
      if (this.finished) return this.winner + " wins!";
      var p = this.player;
      var todo = this.NUMBERS.filter(function (n) { return p.marks[n] < 3; }).map(cName);
      var text = todo.length ? "To close: " + todo.join(", ") : "All closed - score more than your opponent";
      return this.options.points ? text : "NO POINTS (option off) - " + text;
    },
    _main: function (p) { return p.score; },
    _sub: function (p) {
      function sym(m) { return m <= 0 ? "·" : m === 1 ? "/" : m === 2 ? "X" : "✓"; }
      return this.NUMBERS.map(function (n) { return cName(n) + sym(p.marks[n]); }).join("  ");
    },
    _stats: function (p) {
      var marks = {};
      // Python dict order: the keys as they were inserted (20 .. low, then 25)
      this.NUMBERS.forEach(function (n) { marks[cName(n)] = Math.min(p.marks[n], 3); });
      return { darts: p.darts, score: p.score, hits: p.hits, hit_rate: pct(p.hits, p.darts), marks: marks };
    },
    state: function () {
      var s = Mode.prototype.state.call(this), self = this;
      s.cricket = {
        numbers: this.NUMBERS.map(cName),
        marks: this.players.map(function (p) { return self.NUMBERS.map(function (n) { return Math.min(p.marks[n], 3); }); })
      };
      return s;
    }
  });

  // ------------------------------------------------------------------ Test mode (developer mode only)
  function TestMode(names, options) { Mode.call(this, names, options); }
  inherit(TestMode, {
    key: "test",
    title: "Test mode",
    counts: false,
    developer: true,
    _setup: function () { this.players.forEach(function (p) { p.points = 0; }); },
    _dart: function (p, hit) {
      p.points += hit.points;
      return { type: "score", text: hit.label + " (" + hit.points + ")" };
    },
    hint: function () { return "TEST MODE - not saved to the statistics"; },
    _main: function (p) { return p.points; },
    _sub: function (p) { return p.darts + " darts · Ø " + (p.darts ? pyRound(3.0 * p.points / p.darts, 1) : 0).toFixed(1); },
    _stats: function (p) { return { darts: p.darts, points: p.points, avg: p.darts ? round2(3.0 * p.points / p.darts) : 0.0 }; }
  });

  var MODES = { x01: X01Mode, cricket: CricketMode, test: TestMode };
  function create(key, names, options) {
    if (!MODES[key]) throw new Error("unknown mode '" + key + "'");
    return new MODES[key](names, options);
  }

  var api = { Hit: Hit, hitFromLabel: hitFromLabel, checkout: checkout, MODES: MODES, create: create };
  root.DartGame = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
