/*
 * test_db.js - builds a phone history.db (www/db.js) from random games, then in Python:
 *   1. History.import_remote() reads it like a PC / the server does
 *   2. the same games saved with History.save_game() the way game.py does it
 * and checks that player_stats() / leaderboard() come out the same.    node phone/test_db.js
 */
"use strict";
const fs = require("fs");
const os = require("os");
const path = require("path");
const { execFileSync } = require("child_process");
const initSqlJs = require("sql.js");
const DartGame = require("./www/game.js");
const PhoneDB = require("./www/db.js");

const LABELS = ["MISS", "25", "BULL"];
for (let n = 1; n <= 20; n++) LABELS.push(String(n), "D" + n, "T" + n);
let seed = 11;
const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
const pick = a => a[Math.floor(rnd() * a.length)];

const games = [];
for (let i = 0; i < 60; i++) {
  const key = i % 3 === 2 ? "cricket" : "x01";
  const names = [["Anna", "Ben"], ["Anna"], ["Ben", "Carl", "anna"]][i % 3];
  const options = key === "x01" ? { start: pick([101, 301, 501]), double_out: rnd() < .8, legs: 1 + (i % 2) }
                                : { low: 15, bull: true, points: true };
  const g = DartGame.create(key, names, options);
  const heavy = key === "x01" ? ["T20", "T19", "20", "D20", "D16", "D8", "BULL"] : ["T20", "T19", "T18", "T17", "T16", "T15", "BULL"];
  for (let k = 0; k < 600 && !g.finished; k++) {
    if (g.turnOver()) g.nextPlayer();
    else g.add(pick(rnd() < .7 ? heavy : LABELS));
  }
  if (i % 7 === 0) for (let k = 0; k < 5; k++) g.undo();          // some unfinished games
  games.push({ uid: "20261217-1200" + String(i).padStart(2, "0") + "-ph" + i, key, names, options,
               events: g.eventLabels(), started: "2026-12-17 12:" + String(i).padStart(2, "0") + ":00",
               ended: "2026-12-17 13:00:00" });
}

initSqlJs().then(SQL => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "dcphone-"));
  const file = path.join(dir, "phone.db");
  fs.writeFileSync(file, PhoneDB.build(SQL, games, ["Anna", "Ben", "Dora (no games)"]));
  fs.writeFileSync(path.join(dir, "games.json"), JSON.stringify(games));
  const py = `
import json, sys, os
sys.path.insert(0, ${JSON.stringify(path.resolve(__dirname, ".."))})
import history, modes
from board import hit_from_label
d = sys.argv[1]
games = json.load(open(os.path.join(d, "games.json")))
imp = history.History(os.path.join(d, "imported.db"))
r = imp.import_remote(os.path.join(d, "phone.db"), "Phone", "PC1")
ref = history.History(os.path.join(d, "reference.db"))
for rec in games:
    g = modes.create(rec["key"], rec["names"], **rec["options"])
    for e in rec["events"]:
        g.next_player() if e == "next" else g.add(hit_from_label(e))
    st = g.state()
    ref.save_game(rec["uid"], {"mode": g.key, "title": g.title, "kind": g.kind, "options": g.options,
        "started": rec["started"], "finished": g.finished, "winner": g.winner, "names": g.names,
        "players": st["players"], "throws": g.throws(), "visits": g.visits(), "state": st})
def clean(x):
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items() if k not in ("id", "ended", "origin", "recent", "trend", "last", "first")}
    if isinstance(x, list):
        return [clean(v) for v in x]
    return x
bad = 0
for name in ["Anna", "Ben", "Carl"]:
    for mode in (None, "x01", "cricket"):
        a = clean(imp.player_stats(name, mode=mode))
        b = clean(ref.player_stats(name, mode=mode))
        if a != b:
            bad += 1
            for k in a:
                if a[k] != b.get(k):
                    print("DIFF", name, mode, k, str(a[k])[:200], "|", str(b.get(k))[:200])
print("imported:", r, "| games in db:", len(imp.games()), "| names:", imp.player_names())
print("leaderboard same:", clean(imp.leaderboard()) == clean(ref.leaderboard()))
print("RESULT", "OK" if bad == 0 else f"{bad} differences")
`;
  const out = execFileSync(process.platform === "win32" ? "py" : "python3", ["-c", py, dir],
    { cwd: path.resolve(__dirname, "..") }).toString();
  console.log(out.trim());
  fs.rmSync(dir, { recursive: true, force: true });
  process.exit(/RESULT OK/.test(out) ? 0 : 1);
});
