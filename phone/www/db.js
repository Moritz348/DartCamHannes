/*
 * db.js - builds the phone's history.db (same tables as history.py SCHEMA, filled like History.save_game),
 * the file the phone uploads to the server as <device>/history.db - like cloudsync.py does for a PC.
 * The PCs and the server read it with History.import_remote.
 *
 *   PhoneDB.build(SQL, games, names) -> Uint8Array     (SQL = the loaded sql.js module)
 *   games: [{uid, key, names, options, events, started, ended}]  (events: labels, see game.js loadLabels)
 */
(function (root) {
  "use strict";

  var SCHEMA = [
    "CREATE TABLE IF NOT EXISTS players (" +
    "  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, created TEXT NOT NULL);",
    "CREATE TABLE IF NOT EXISTS games (" +
    "  id INTEGER PRIMARY KEY, uid TEXT NOT NULL UNIQUE, started TEXT NOT NULL, ended TEXT," +
    "  mode TEXT, title TEXT, kind TEXT, options TEXT, finished INTEGER NOT NULL DEFAULT 0," +
    "  winner TEXT, darts INTEGER NOT NULL DEFAULT 0, state TEXT, origin TEXT);",
    "CREATE TABLE IF NOT EXISTS game_players (" +
    "  game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, position INTEGER NOT NULL," +
    "  player_id INTEGER NOT NULL REFERENCES players(id), name TEXT, won INTEGER NOT NULL DEFAULT 0," +
    "  main TEXT, darts INTEGER NOT NULL DEFAULT 0, stats TEXT, PRIMARY KEY (game_id, position));",
    "CREATE TABLE IF NOT EXISTS throws (" +
    "  game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, seq INTEGER NOT NULL," +
    "  position INTEGER, player_id INTEGER, turn INTEGER, leg INTEGER, label TEXT, points INTEGER," +
    "  x REAL, y REAL, target TEXT, hit INTEGER, PRIMARY KEY (game_id, seq));",
    "CREATE TABLE IF NOT EXISTS visits (" +
    "  game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, position INTEGER, player_id INTEGER," +
    "  leg INTEGER, n INTEGER, points INTEGER, darts INTEGER, bust INTEGER, finish INTEGER);",
    "CREATE INDEX IF NOT EXISTS throws_player ON throws(player_id);",
    "CREATE INDEX IF NOT EXISTS visits_player ON visits(player_id);",
    "CREATE INDEX IF NOT EXISTS gp_player ON game_players(player_id);",
    "CREATE INDEX IF NOT EXISTS games_started ON games(started);",
    "CREATE TABLE IF NOT EXISTS remote_deletes (uid TEXT PRIMARY KEY, origin TEXT NOT NULL, at TEXT NOT NULL);"
  ].join("\n");

  function now() {
    var d = new Date(), p = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
           p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function build(SQL, games, names) {
    var db = new SQL.Database();
    db.run("PRAGMA foreign_keys = ON");
    db.exec(SCHEMA);
    var ids = {};                                        // casefolded name -> id
    function playerId(name) {
      name = String(name).trim();
      var k = name.toLowerCase();
      if (!(k in ids)) {
        db.run("INSERT INTO players (name, created) VALUES (?, ?)", [name, now()]);
        ids[k] = db.exec("SELECT last_insert_rowid()")[0].values[0][0];
      }
      return ids[k];
    }
    (names || []).forEach(function (n) { if (String(n).trim()) playerId(n); });

    db.run("BEGIN");
    (games || []).forEach(function (rec) {
      if (!DartGame.MODES[rec.key] || !DartGame.MODES[rec.key].prototype.counts) return;   // test mode: never saved
      var g = DartGame.create(rec.key, rec.names, rec.options);
      g.loadLabels(rec.events);
      var throws = g.throws();
      if (!throws.length) return;                        // save_game: a game without darts is not stored
      var st = g.state();
      var winners = {};
      String(g.winner || "").split(" & ").forEach(function (w) { if (w.trim()) winners[w.trim().toLowerCase()] = 1; });
      db.run("INSERT INTO games (mode, title, kind, options, finished, winner, darts, state, ended, uid, started) " +
             "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
             [g.key, st.title, g.kind, JSON.stringify(g.options), g.finished ? 1 : 0, g.winner,
              throws.length, JSON.stringify(st), g.finished ? (rec.ended || now()) : null, rec.uid, rec.started || now()]);
      var gid = db.exec("SELECT last_insert_rowid()")[0].values[0][0];
      var pids = g.names.map(playerId);
      g.names.forEach(function (n, i) {
        var ps = st.players[i] || {};
        var darts = throws.filter(function (t) { return t.pi === i; }).length;
        db.run("INSERT INTO game_players VALUES (?,?,?,?,?,?,?,?)",
               [gid, i, pids[i], n, (n.trim().toLowerCase() in winners) && g.finished ? 1 : 0,
                ps.main === undefined || ps.main === null ? null : String(ps.main), darts, JSON.stringify(ps.stats || {})]);
      });
      throws.forEach(function (t, seq) {
        db.run("INSERT INTO throws VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               [gid, seq, t.pi, pids[t.pi], t.turn, t.leg, t.label, t.points, null, null, t.target,
                t.hit === null || t.hit === undefined ? null : (t.hit ? 1 : 0)]);
      });
      g.visits().forEach(function (v) {
        db.run("INSERT INTO visits VALUES (?,?,?,?,?,?,?,?,?)",
               [gid, v.pi, pids[v.pi], v.leg || 0, v.n, v.points || 0, v.darts || 0, v.bust ? 1 : 0, v.finish || 0]);
      });
    });
    db.run("COMMIT");
    var bytes = db.export();
    db.close();
    return bytes;
  }

  var api = { build: build, SCHEMA: SCHEMA };
  root.PhoneDB = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
