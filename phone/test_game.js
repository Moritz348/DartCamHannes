/*
 * test_game.js - plays random X01 / Cricket / test-mode games with modes.py (Python) and with www/game.js and checks
 * that throws(), visits(), state() and the winner are the same.   node phone/test_game.js [games]
 */
"use strict";
const { execFileSync } = require("child_process");
const path = require("path");
const DartGame = require("./www/game.js");

const N = parseInt(process.argv[2] || "400", 10);
const PY = `
import json, random, sys
sys.path.insert(0, ${JSON.stringify(path.resolve(__dirname, ".."))})
import modes
from board import hit_from_label
LABELS = ["MISS", "25", "BULL"] + [p + str(n) for n in range(1, 21) for p in ("", "D", "T")]
rnd = random.Random(7)
cases = []
for i in range(${N}):
    key = ["x01", "cricket", "test"][i % 3]
    names = ["A", "B", "C"][:rnd.randint(1, 3)]
    if key == "x01":
        opts = {"start": rnd.choice([101, 170, 301, 501]), "double_out": rnd.random() < .7,
                "double_in": rnd.random() < .2, "legs": rnd.randint(1, 3), "sets": rnd.randint(1, 2)}
        heavy = ["T20", "T19", "20", "D20", "D16", "D8", "BULL", "5", "1"]
    elif key == "test":
        opts = {}
        heavy = LABELS
    else:
        opts = {"low": rnd.randint(14, 18), "bull": rnd.random() < .7, "points": rnd.random() < .8}
        heavy = ["T20", "T19", "T18", "T17", "T16", "T15", "BULL", "25", "D20", "3"]
    g = modes.create(key, names, **opts)
    evs = []
    for _ in range(rnd.randint(5, 400)):
        if g.finished:
            break
        if g.turn_over or rnd.random() < .03:
            g.next_player(); evs.append("next")
        elif rnd.random() < .03 and g.events:
            g.undo(); evs.append("undo")
        else:
            lab = rnd.choice(heavy if rnd.random() < .6 else LABELS)
            g.add(hit_from_label(lab)); evs.append(lab)
    st = g.state()
    st.pop("event", None)
    cases.append({"key": key, "names": names, "opts": opts, "evs": evs, "throws": g.throws(),
                  "visits": g.visits(), "state": st})
print(json.dumps(cases))
`;

const out = execFileSync(process.platform === "win32" ? "py" : "python3", ["-c", PY],
  { maxBuffer: 1 << 30, cwd: path.resolve(__dirname, "..") }).toString();
const cases = JSON.parse(out);

function norm(v) {                // same numbers, keys in any order
  if (Array.isArray(v)) return v.map(norm);
  if (v && typeof v === "object") {
    const o = {};
    Object.keys(v).sort().forEach(k => { o[k] = norm(v[k]); });
    return o;
  }
  return v;
}

let bad = 0, finished = 0;
cases.forEach((c, i) => {
  const g = DartGame.create(c.key, c.names, c.opts);
  c.evs.forEach(e => { if (e === "next") g.nextPlayer(); else if (e === "undo") g.undo(); else g.add(e); });
  // and the events stored as labels replay the same game
  const g2 = DartGame.create(c.key, c.names, c.opts);
  g2.loadLabels(g.eventLabels());
  const st = g.state(); delete st.event;
  const got = { throws: g.throws(), visits: g.visits(), state: st };
  const replayed = { throws: g2.throws(), visits: g2.visits(), state: Object.assign(g2.state(), { event: undefined }) };
  delete replayed.state.event;
  for (const part of ["throws", "visits", "state"]) {
    const a = JSON.stringify(norm(c[part])), b = JSON.stringify(norm(got[part]));
    const r = JSON.stringify(norm(replayed[part]));
    if (a !== b || b !== r) {
      bad++;
      if (bad <= 3) {
        console.log(`case ${i} (${c.key} ${JSON.stringify(c.opts)}) differs in ${part}`);
        let k = 0; while (k < a.length && a[k] === b[k]) k++;
        console.log("  python:", a.slice(Math.max(0, k - 80), k + 120));
        console.log("  js    :", b.slice(Math.max(0, k - 80), k + 120));
      }
    }
  }
  if (c.state.finished) finished++;
});
console.log(`${cases.length} games (${finished} finished): ${bad ? bad + " differences" : "all the same"}`);
process.exit(bad ? 1 : 0);
