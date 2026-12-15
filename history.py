"""
history.py - every game and training session ever played, in a SQLite database (history.db).

Nothing here knows about the window: game.py hands over a finished (or running) session with
save_game(), the Statistics screen asks player_stats() / games() / game().

Tables
    players       id, name (unique, case-insensitive), created
    games         id, uid (game.py's session id), started, ended, mode, title, kind ("game"/"training"),
                  options (JSON), finished, winner, darts, state (JSON: mode.state() at the end)
    game_players  game_id, position, player_id, name, won, main (final score text), darts, stats (JSON)
    throws        game_id, seq, position, player_id, turn, leg, label, points, x, y, target, hit
    visits        game_id, position, player_id, leg, n, points, darts, bust, finish   (X01 only)

A game is saved again (replaced) every time it changes, so a correction after the end, an undo
or a crash in the middle never leaves wrong numbers behind.

    db = History()                                    # history.db next to this file
    db.save_game(uid, info)                           # see save_game
    db.player_stats("Anna", last=10, mode="x01")      # dict - see player_stats
    db.games(player="Anna", last=20)                  # newest first
    db.game(game_id)                                  # one game with its throws (heatmap)

    python history.py      self test (in memory, writes nothing)
"""
import json
import os
import sqlite3
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(HERE, "history.db")

# the time filters of the Statistics screen: key -> (label, number of games or None, days or None)
SCOPES = {
    "all": ("All time", None, None),
    "last10": ("Last 10 games", 10, None),
    "last25": ("Last 25 games", 25, None),
    "last50": ("Last 50 games", 50, None),
    "today": ("Today", None, 0),
    "7d": ("Last 7 days", None, 7),
    "30d": ("Last 30 days", None, 30),
    "365d": ("Last year", None, 365),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY, uid TEXT NOT NULL UNIQUE, started TEXT NOT NULL, ended TEXT,
    mode TEXT, title TEXT, kind TEXT, options TEXT, finished INTEGER NOT NULL DEFAULT 0,
    winner TEXT, darts INTEGER NOT NULL DEFAULT 0, state TEXT);
CREATE TABLE IF NOT EXISTS game_players (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, position INTEGER NOT NULL,
    player_id INTEGER NOT NULL REFERENCES players(id), name TEXT, won INTEGER NOT NULL DEFAULT 0,
    main TEXT, darts INTEGER NOT NULL DEFAULT 0, stats TEXT, PRIMARY KEY (game_id, position));
CREATE TABLE IF NOT EXISTS throws (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, seq INTEGER NOT NULL,
    position INTEGER, player_id INTEGER, turn INTEGER, leg INTEGER, label TEXT, points INTEGER,
    x REAL, y REAL, target TEXT, hit INTEGER, PRIMARY KEY (game_id, seq));
CREATE TABLE IF NOT EXISTS visits (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, position INTEGER, player_id INTEGER,
    leg INTEGER, n INTEGER, points INTEGER, darts INTEGER, bust INTEGER, finish INTEGER);
CREATE INDEX IF NOT EXISTS throws_player ON throws(player_id);
CREATE INDEX IF NOT EXISTS visits_player ON visits(player_id);
CREATE INDEX IF NOT EXISTS gp_player ON game_players(player_id);
CREATE INDEX IF NOT EXISTS games_started ON games(started);
CREATE TABLE IF NOT EXISTS remote_deletes (
    uid TEXT PRIMARY KEY, origin TEXT NOT NULL, at TEXT NOT NULL);
"""
# Games of other PCs (cloudsync.py, via the Proxmox server) live in the same tables with games.origin = the
# name of the PC they were played on (NULL = played here). import_remote() replaces all games of one PC;
# own_only_copy() is what this PC uploads (only its own games, so nothing is passed around twice).
# remote_deletes: games of other PCs deleted here - their PC deletes them too when it reads this database.


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _json(v):
    def default(o):                       # numpy numbers, sets, Hit objects ... -> something readable
        for cast in (int, float):
            try:
                return cast(o)
            except (TypeError, ValueError):
                pass
        return str(o)
    return json.dumps(v, default=default, ensure_ascii=False)


def _num(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _flag(v):
    return None if v is None else int(bool(v))


def _ratio(text):
    """'3/7' -> (3, 7); anything else -> (0, 0)."""
    try:
        a, b = str(text).split("/")
        return int(a), int(b)
    except (ValueError, AttributeError):
        return 0, 0


class History:
    def __init__(self, path=DB_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.executescript(SCHEMA)
        cols = {r["name"] for r in self.con.execute("PRAGMA table_info(games)")}
        if "origin" not in cols:                     # databases from before the server sync
            self.con.execute("ALTER TABLE games ADD COLUMN origin TEXT")
        self.con.commit()

    def close(self):
        with self.lock:
            self.con.close()

    # ------------------------------------------------------------------ players
    def player_id(self, name, create=True):
        name = str(name).strip()
        row = self.con.execute("SELECT id FROM players WHERE name = ?", (name,)).fetchone()
        if row:
            return row["id"]
        if not create:
            return None
        return self.con.execute("INSERT INTO players (name, created) VALUES (?, ?)", (name, now())).lastrowid

    def rename_player(self, old, new):
        """Rename a player everywhere (their history stays theirs). False if the new name is taken."""
        with self.lock, self.con:
            pid = self.player_id(old, create=False)
            if pid is None:
                return False
            other = self.player_id(new, create=False)
            if other is not None and other != pid:
                return False
            self.con.execute("UPDATE players SET name = ? WHERE id = ?", (new, pid))
            self.con.execute("UPDATE game_players SET name = ? WHERE player_id = ?", (new, pid))
            self.con.execute("UPDATE games SET winner = ? WHERE winner = ? COLLATE NOCASE", (new, old))
            return True

    def players(self):
        """Every player with games: [{"name", "games", "darts", "last"}], most recently played first."""
        with self.lock:
            rows = self.con.execute("""
                SELECT p.name, COUNT(gp.game_id) AS games, COALESCE(SUM(gp.darts), 0) AS darts,
                       MAX(g.started) AS last
                FROM players p JOIN game_players gp ON gp.player_id = p.id JOIN games g ON g.id = gp.game_id
                GROUP BY p.id ORDER BY last DESC""").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ saving
    def save_game(self, uid, info):
        """
        Insert or replace one game. info:
            mode, title, kind, options (dict), started (text, optional), finished (bool), winner (str),
            names [str] (throwing order), players [{"name", "main", "stats"}] (mode.state()["players"]),
            throws [dict from mode.throws()], visits [dict from mode.visits()], state (dict, optional)
        Returns the game id (None when the game has no darts: it is deleted / not stored).
        """
        throws = list(info.get("throws") or [])
        with self.lock, self.con:
            row = self.con.execute("SELECT id, started FROM games WHERE uid = ?", (uid,)).fetchone()
            if not throws:
                if row:
                    self.con.execute("DELETE FROM games WHERE id = ?", (row["id"],))
                return None
            winners = {w.strip().lower() for w in str(info.get("winner") or "").split(" & ") if w.strip()}
            fields = (info.get("mode"), info.get("title"), info.get("kind") or "game",
                      _json(info.get("options") or {}), int(bool(info.get("finished"))), info.get("winner"),
                      len(throws), _json(info.get("state") or {}),
                      now() if info.get("finished") else None)
            if row:
                gid = row["id"]
                self.con.execute("""UPDATE games SET mode=?, title=?, kind=?, options=?, finished=?, winner=?,
                                    darts=?, state=?, ended=COALESCE(?, ended) WHERE id=?""", fields + (gid,))
                for t in ("game_players", "throws", "visits"):
                    self.con.execute(f"DELETE FROM {t} WHERE game_id = ?", (gid,))
            else:
                gid = self.con.execute("""INSERT INTO games (mode, title, kind, options, finished, winner, darts,
                                          state, ended, uid, started) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                       fields + (uid, info.get("started") or now())).lastrowid
            names = list(info.get("names") or [])
            pstate = list(info.get("players") or [])
            for i, t in enumerate(throws):                     # names only in the throws (old data)
                if t.get("player") and t["player"] not in names and t.get("pi") is None:
                    names.append(t["player"])
            pids = [self.player_id(n) for n in names]
            for i, n in enumerate(names):
                ps = pstate[i] if i < len(pstate) else {}
                darts = sum(1 for t in throws if (t.get("pi") == i if t.get("pi") is not None
                                                  else t.get("player") == n))
                self.con.execute("INSERT INTO game_players VALUES (?,?,?,?,?,?,?,?)",
                                 (gid, i, pids[i], n, int(n.strip().lower() in winners and bool(info.get("finished"))),
                                  None if ps.get("main") is None else str(ps.get("main")), darts,
                                  _json(ps.get("stats") or {})))

            def pos_of(d):
                i = d.get("pi")
                if isinstance(i, int) and 0 <= i < len(names):
                    return i
                return names.index(d["player"]) if d.get("player") in names else None

            rows = []
            for seq, t in enumerate(throws):
                i = pos_of(t)
                rows.append((gid, seq, i, pids[i] if i is not None else None, t.get("turn"), t.get("leg"),
                             t.get("label"), t.get("points"), _num(t.get("x")), _num(t.get("y")), t.get("target"),
                             _flag(t.get("hit"))))
            self.con.executemany("INSERT INTO throws VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            vrows = []
            for v in info.get("visits") or []:
                i = pos_of(v)
                vrows.append((gid, i, pids[i] if i is not None else None, v.get("leg", 0), v.get("n"),
                              v.get("points", 0), v.get("darts", 0), int(bool(v.get("bust"))), v.get("finish", 0)))
            self.con.executemany("INSERT INTO visits VALUES (?,?,?,?,?,?,?,?,?)", vrows)
            return gid

    def delete_game(self, game_id):
        with self.lock, self.con:
            row = self.con.execute("SELECT uid, origin FROM games WHERE id = ?", (game_id,)).fetchone()
            if row is not None and row["origin"]:        # played on another PC: it deletes it there too
                self.con.execute("INSERT OR REPLACE INTO remote_deletes VALUES (?, ?, ?)",
                                 (row["uid"], row["origin"], now()))
            self.con.execute("DELETE FROM games WHERE id = ?", (game_id,))

    # ------------------------------------------------------------------ other PCs (cloudsync.py)
    def add_players(self, names):
        """Make sure these names are in the players table (so they reach the other PCs)."""
        with self.lock, self.con:
            for n in names or []:
                if str(n).strip():
                    self.player_id(n)

    def player_names(self):
        """Every name in the players table (also those without games)."""
        with self.lock:
            return [r["name"] for r in self.con.execute("SELECT name FROM players ORDER BY id")]

    def import_remote(self, path, origin, me):
        """Replace the games of PC `origin` with those in its database file `path` (only the games that
        were played there), and delete own games that the other PC deleted. me = this PC's name.
        Returns {"games": n, "names": [new player names], "deleted": n}."""
        out = {"games": 0, "names": [], "deleted": 0}
        with self.lock:
            before = {n.casefold() for n in self.player_names()}
            self.con.execute("ATTACH DATABASE ? AS r", (path,))
            try:
                with self.con:
                    rt = {r["name"] for r in self.con.execute("SELECT name FROM r.sqlite_master WHERE type='table'")}
                    if "games" not in rt:
                        return out
                    # own games the other PC deleted
                    if "remote_deletes" in rt:
                        for r in self.con.execute("SELECT uid FROM r.remote_deletes WHERE origin = ?", (me,)).fetchall():
                            out["deleted"] += self.con.execute(
                                "DELETE FROM games WHERE uid = ? AND origin IS NULL", (r["uid"],)).rowcount
                    # all names (also of players without games)
                    pmap = {}
                    for p in self.con.execute("SELECT id, name FROM r.players").fetchall():
                        pmap[p["id"]] = self.player_id(p["name"])
                    # the games of that PC: replace them all
                    self.con.execute("DELETE FROM games WHERE origin = ?", (origin,))
                    gcols = {r["name"] for r in self.con.execute("PRAGMA r.table_info(games)")}
                    where = " WHERE origin IS NULL" if "origin" in gcols else ""
                    skip = {r["uid"] for r in self.con.execute("SELECT uid FROM remote_deletes")}
                    have = {r["uid"] for r in self.con.execute("SELECT uid FROM games")}
                    for g in self.con.execute(f"SELECT * FROM r.games{where}").fetchall():
                        if g["uid"] in skip or g["uid"] in have:
                            continue
                        gid = self.con.execute(
                            """INSERT INTO games (uid, started, ended, mode, title, kind, options, finished, winner,
                               darts, state, origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (g["uid"], g["started"], g["ended"], g["mode"], g["title"], g["kind"], g["options"],
                             g["finished"], g["winner"], g["darts"], g["state"], origin)).lastrowid
                        rid = g["id"]
                        self.con.executemany("INSERT INTO game_players VALUES (?,?,?,?,?,?,?,?)", [
                            (gid, r["position"], pmap.get(r["player_id"]) or self.player_id(r["name"] or "?"),
                             r["name"], r["won"], r["main"], r["darts"], r["stats"])
                            for r in self.con.execute("SELECT * FROM r.game_players WHERE game_id = ?", (rid,))])
                        self.con.executemany("INSERT INTO throws VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
                            (gid, r["seq"], r["position"], pmap.get(r["player_id"]), r["turn"], r["leg"], r["label"],
                             r["points"], r["x"], r["y"], r["target"], r["hit"])
                            for r in self.con.execute("SELECT * FROM r.throws WHERE game_id = ?", (rid,))])
                        self.con.executemany("INSERT INTO visits VALUES (?,?,?,?,?,?,?,?,?)", [
                            (gid, r["position"], pmap.get(r["player_id"]), r["leg"], r["n"], r["points"],
                             r["darts"], r["bust"], r["finish"])
                            for r in self.con.execute("SELECT * FROM r.visits WHERE game_id = ? ORDER BY rowid",
                                                      (rid,))])
                        out["games"] += 1
            finally:
                self.con.execute("DETACH DATABASE r")
            out["names"] = [n for n in self.player_names() if n.casefold() not in before]
        return out

    def own_only_copy(self, dest):
        """A copy of this database in the file `dest` with only the games played here (what is uploaded).
        The player names and remote_deletes stay in it."""
        with self.lock:
            dst = sqlite3.connect(dest)
            try:
                self.con.backup(dst)
            finally:
                dst.close()
        dst = sqlite3.connect(dest)
        try:
            dst.execute("PRAGMA foreign_keys = ON")
            dst.execute("DELETE FROM games WHERE origin IS NOT NULL")
            dst.commit()
            dst.execute("VACUUM")
        finally:
            dst.close()

    # ------------------------------------------------------------------ reading
    def _game_ids(self, player=None, mode=None, kind=None, scope="all", finished_only=False):
        """Ids of the games that match, newest first (scope: a key of SCOPES)."""
        _, last, days = SCOPES.get(scope, SCOPES["all"])
        sql = "SELECT DISTINCT g.id, g.started FROM games g"
        where, args = [], []
        if player:
            sql += " JOIN game_players gp ON gp.game_id = g.id JOIN players p ON p.id = gp.player_id"
            where.append("p.name = ?")
            args.append(player)
        if mode:
            where.append("g.mode = ?")
            args.append(mode)
        if kind:
            where.append("g.kind = ?")
            args.append(kind)
        if finished_only:
            where.append("g.finished = 1")
        if days is not None:
            start = time.strftime("%Y-%m-%d 00:00:00", time.localtime(time.time() - days * 86400))
            where.append("g.started >= ?")
            args.append(start)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY g.started DESC, g.id DESC"
        if last:
            sql += f" LIMIT {int(last)}"
        return [r["id"] for r in self.con.execute(sql, args).fetchall()]

    def games(self, player=None, mode=None, kind=None, scope="all", finished_only=False, limit=None):
        """[{"id", "started", "mode", "title", "kind", "finished", "winner", "darts", "options",
             "players": [{"name", "won", "main", "darts", "stats"}]}], newest first."""
        with self.lock:
            ids = self._game_ids(player, mode, kind, scope, finished_only)
            if limit:
                ids = ids[:limit]
            return [self._game_row(i) for i in ids]

    def _game_row(self, gid, with_throws=False):
        g = dict(self.con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone())
        g["options"] = json.loads(g["options"] or "{}")
        g["state"] = json.loads(g["state"] or "{}")
        g["players"] = []
        for r in self.con.execute("SELECT * FROM game_players WHERE game_id = ? ORDER BY position", (gid,)):
            d = dict(r)
            d["stats"] = json.loads(d["stats"] or "{}")
            g["players"].append(d)
        if with_throws:
            names = {p["position"]: p["name"] for p in g["players"]}
            g["throws"] = [{"player": names.get(r["position"]), "pi": r["position"], "x": r["x"], "y": r["y"],
                            "label": r["label"], "target": r["target"], "points": r["points"],
                            "turn": r["turn"], "leg": r["leg"],
                            "hit": None if r["hit"] is None else bool(r["hit"])}
                           for r in self.con.execute("SELECT * FROM throws WHERE game_id = ? ORDER BY seq", (gid,))]
            g["visits"] = [dict(r) for r in self.con.execute(
                "SELECT * FROM visits WHERE game_id = ? ORDER BY rowid", (gid,))]
        return g

    def game(self, game_id):
        """One game with its throws and visits (None if it does not exist)."""
        with self.lock:
            if not self.con.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone():
                return None
            return self._game_row(game_id, with_throws=True)

    def modes_played(self, player=None):
        """[(mode, title)] of the modes in the history (for the filter menu)."""
        with self.lock:
            if player:
                rows = self.con.execute("""SELECT g.mode, MIN(g.title) AS title FROM games g
                    JOIN game_players gp ON gp.game_id = g.id JOIN players p ON p.id = gp.player_id
                    WHERE p.name = ? GROUP BY g.mode ORDER BY COUNT(*) DESC""", (player,)).fetchall()
            else:
                rows = self.con.execute("SELECT mode, MIN(title) AS title FROM games GROUP BY mode "
                                        "ORDER BY COUNT(*) DESC").fetchall()
        return [(r["mode"], r["title"]) for r in rows]

    # ------------------------------------------------------------------ statistics
    def player_stats(self, name, mode=None, scope="all", kind=None, with_throws=True):
        """
        Everything about one player in the chosen games (scope: key of SCOPES, mode: e.g. "x01").
        Returns a dict:
            name, scope, games, finished, multi (games against others), won, lost, win_rate (0..100 or None),
            darts, first (date of the first game), last (date of the last one),
            x01: None or {avg, first9, best_avg (one game), highest_visit, n180, n140, n100, n60, n26, busts,
                          visits, highest_finish, checkout_pct, co_hits, co_attempts, legs_won, best_leg
                          (fewest darts), avg_leg (darts per won leg), finishes {score: count}}
            hit_rate (0..100 or None: darts with a target rule), hits, target_darts,
            top_fields [(label, count)], per_mode [{mode, title, games, won, best, best_text, avg_text}],
            opponents [{name, games, won, lost}], trend [{"date", "value", "title"}] (oldest first;
            X01: game average, else hit rate),
            recent [game rows like games()], throws [throw dicts] (for the heatmap)
        """
        with self.lock:
            pid = self.player_id(name, create=False)
            empty = {"name": name, "scope": scope, "games": 0, "darts": 0, "x01": None, "recent": [],
                     "throws": [], "trend": [], "per_mode": [], "opponents": [], "top_fields": [],
                     "won": 0, "lost": 0, "multi": 0, "finished": 0, "win_rate": None, "hit_rate": None,
                     "hits": 0, "target_darts": 0, "first": None, "last": None}
            if pid is None:
                return empty
            ids = self._game_ids(name, mode, kind, scope)
            if not ids:
                return empty
            q = ",".join("?" * len(ids))
            games = [self._game_row(i) for i in ids]                 # newest first
            out = dict(empty)
            out["games"] = len(games)
            out["first"], out["last"] = games[-1]["started"], games[0]["started"]

            mine = []                                                # (game, my game_players row)
            for g in games:
                me = next((p for p in g["players"] if p["player_id"] == pid), None)
                if me is not None:
                    mine.append((g, me))
            out["darts"] = sum(me["darts"] for _, me in mine)
            out["finished"] = sum(1 for g, _ in mine if g["finished"])
            multi = [(g, me) for g, me in mine if len(g["players"]) > 1 and g["finished"]]
            out["multi"] = len(multi)
            out["won"] = sum(me["won"] for _, me in multi)
            out["lost"] = out["multi"] - out["won"]
            out["win_rate"] = round(100.0 * out["won"] / out["multi"], 1) if multi else None

            # opponents (head to head)
            opp = {}
            for g, me in multi:
                for p in g["players"]:
                    if p["player_id"] == pid:
                        continue
                    o = opp.setdefault(p["name"], {"name": p["name"], "games": 0, "won": 0, "lost": 0})
                    o["games"] += 1
                    if me["won"]:
                        o["won"] += 1
                    elif p["won"]:
                        o["lost"] += 1
            out["opponents"] = sorted(opp.values(), key=lambda o: -o["games"])

            # throws: hit rate, favourite fields, heatmap
            rows = self.con.execute(f"""SELECT t.*, g.started FROM throws t JOIN games g ON g.id = t.game_id
                                       WHERE t.player_id = ? AND t.game_id IN ({q})
                                       ORDER BY g.started, t.seq""", [pid] + ids).fetchall()
            with_target = [r for r in rows if r["hit"] is not None]
            out["target_darts"] = len(with_target)
            out["hits"] = sum(r["hit"] for r in with_target)
            out["hit_rate"] = round(100.0 * out["hits"] / len(with_target), 1) if with_target else None
            counts = {}
            for r in rows:
                if r["label"] and r["label"] != "MISS":
                    counts[r["label"]] = counts.get(r["label"], 0) + 1
            out["top_fields"] = sorted(counts.items(), key=lambda kv: -kv[1])[:8]
            if with_throws:
                out["throws"] = [{"player": name, "x": r["x"], "y": r["y"], "label": r["label"],
                                  "target": r["target"], "hit": None if r["hit"] is None else bool(r["hit"])}
                                 for r in rows]

            # X01
            x01_games = [(g, me) for g, me in mine if g["mode"] == "x01"]
            if x01_games:
                out["x01"] = self._x01_stats(pid, [g["id"] for g, _ in x01_games], x01_games)

            # per mode: best result
            out["per_mode"] = self._per_mode(mine)

            # trend (oldest first)
            trend = []
            for g, me in reversed(mine):
                s = me["stats"] or {}
                if g["mode"] == "x01":
                    v = s.get("avg")
                elif s.get("hit_rate") is not None:
                    v = s.get("hit_rate")
                elif s.get("success_rate") is not None:
                    v = s.get("success_rate")
                else:
                    v = None
                if v is not None and me["darts"]:
                    trend.append({"date": g["started"], "value": float(v), "title": g["title"], "mode": g["mode"]})
            out["trend"] = trend
            out["recent"] = games
            return out

    def _x01_stats(self, pid, gids, x01_games):
        q = ",".join("?" * len(gids))
        vis = [dict(r) for r in self.con.execute(
            f"SELECT * FROM visits WHERE player_id = ? AND game_id IN ({q}) ORDER BY game_id, rowid",
            [pid] + gids)]
        scored = [v for v in vis if not v["bust"]]
        pts = sum(v["points"] for v in scored)
        darts = sum(v["darts"] for v in vis)
        f9 = [v for v in vis if v["n"] is not None and v["n"] <= 3]
        f9_pts = sum(v["points"] for v in f9 if not v["bust"])
        f9_darts = sum(v["darts"] for v in f9)
        # every won leg: darts of the player in that leg
        legs = {}
        for v in vis:
            legs.setdefault((v["game_id"], v["leg"]), []).append(v)
        won_legs = [sum(x["darts"] for x in vs) for vs in legs.values() if any(x["finish"] for x in vs)]
        finishes = {}
        for v in vis:
            if v["finish"]:
                finishes[v["finish"]] = finishes.get(v["finish"], 0) + 1
        co_hits = co_att = 0
        best_avg, game_avgs = None, []
        for g, me in x01_games:
            s = me["stats"] or {}
            h, a = _ratio(s.get("checkouts"))
            co_hits, co_att = co_hits + h, co_att + a
            if s.get("avg") and me["darts"] >= 9:              # a game average only counts after 3 visits
                game_avgs.append(float(s["avg"]))
        if game_avgs:
            best_avg = max(game_avgs)
        values = [v["points"] for v in scored]
        if not vis and not darts:
            # old games without visits: the stored game averages
            avg = round(sum(game_avgs) / len(game_avgs), 2) if game_avgs else 0.0
        else:
            avg = round(3.0 * pts / darts, 2) if darts else 0.0
        return {
            "avg": avg,
            "first9": round(3.0 * f9_pts / f9_darts, 2) if f9_darts else 0.0,
            "best_avg": best_avg,
            "visits": len(vis),
            "highest_visit": max(values, default=0),
            "n180": sum(v == 180 for v in values),
            "n140": sum(140 <= v < 180 for v in values),
            "n100": sum(100 <= v < 140 for v in values),
            "n60": sum(60 <= v < 100 for v in values),
            "n26": sum(v == 26 for v in values),
            "busts": sum(v["bust"] for v in vis),
            "highest_finish": max(finishes, default=0),
            "finishes": finishes,
            "co_hits": co_hits, "co_attempts": co_att,
            "checkout_pct": round(100.0 * co_hits / co_att, 1) if co_att else None,
            "legs_won": len(won_legs),
            "best_leg": min(won_legs, default=None),
            "avg_leg": round(sum(won_legs) / len(won_legs), 1) if won_legs else None,
        }

    @staticmethod
    def _per_mode(mine):
        by = {}
        for g, me in mine:
            m = by.setdefault(g["mode"], {"mode": g["mode"], "title": g["title"], "games": 0, "won": 0,
                                          "darts": 0, "_vals": [], "kind": g["kind"]})
            m["games"] += 1
            m["won"] += me["won"]
            m["darts"] += me["darts"]
            s = me["stats"] or {}
            for key in ("avg", "score", "success_rate", "hit_rate"):
                if s.get(key) is not None:
                    m.setdefault("_key", key)
                    if m["_key"] == key:
                        m["_vals"].append(float(s[key]))
                    break
        out = []
        unit = {"avg": "Ø", "score": "score", "success_rate": "% success", "hit_rate": "% hits"}
        for m in by.values():
            vals, key = m.pop("_vals"), m.pop("_key", None)
            if key and vals:
                best, avg = max(vals), sum(vals) / len(vals)
                pct = key.endswith("rate")
                fmt = (lambda v: f"{v:.0f}%") if pct else (lambda v: f"{v:.1f}" if key == "avg" else f"{v:.0f}")
                m["best"] = best
                m["best_text"] = f"best {fmt(best)}"
                m["avg_text"] = f"Ø {fmt(avg)}" + ("" if pct or key == "avg" else f" {unit[key]}")
            else:
                m["best"], m["best_text"], m["avg_text"] = None, "", ""
            out.append(m)
        return sorted(out, key=lambda m: -m["games"])

    def leaderboard(self, scope="all", mode=None):
        """One row per player: player_stats without the throws, sorted by games played."""
        rows = []
        for p in self.players():
            s = self.player_stats(p["name"], mode=mode, scope=scope, with_throws=False)
            if s["games"]:
                rows.append(s)
        return sorted(rows, key=lambda s: (-(s["x01"] or {}).get("avg", 0), -s["games"]))


# ----------------------------------------------------------------------------- self test
def _selftest():
    import modes
    from board import hit_from_label
    db = History(":memory:")

    def play(names, labels, uid, **opts):
        g = modes.create("x01", names, **opts)
        for lab in labels:
            if lab == "next":
                g.next_player()
            else:
                g.add(hit_from_label(lab))
        st = g.state()
        db.save_game(uid, {"mode": "x01", "title": st["title"], "kind": "game", "options": g.options,
                           "finished": g.finished, "winner": g.winner, "names": names,
                           "players": st["players"], "throws": g.throws(), "visits": g.visits(), "state": st})
        return g

    # Anna: 180, 180, 141 checkout (T20 T19 D12) on 501 = 9 darter; Ben: 3 x 26
    seq = ["T20", "T20", "T20", "next", "20", "5", "1", "next",
           "T20", "T20", "T20", "next", "20", "5", "1", "next",
           "T20", "T19", "D12"]
    g = play(["Anna", "Ben"], seq, "u1", start=501, double_out=True)
    assert g.finished and g.winner == "Anna", g.state()
    s = db.player_stats("anna")                     # case-insensitive
    x = s["x01"]
    assert s["games"] == 1 and s["won"] == 1 and s["win_rate"] == 100.0, s
    assert x["n180"] == 2 and x["highest_finish"] == 141 and x["best_leg"] == 9, x
    assert abs(x["avg"] - 167.0) < 0.01, x["avg"]
    assert x["checkout_pct"] == 100.0, x
    b = db.player_stats("Ben")
    assert b["lost"] == 1 and b["x01"]["n26"] == 2 and b["x01"]["avg"] == 26.0, b["x01"]
    assert b["opponents"][0] == {"name": "Anna", "games": 1, "won": 0, "lost": 1}, b["opponents"]
    # saving the same game again replaces it (no double rows)
    play(["Anna", "Ben"], seq, "u1", start=501, double_out=True)
    assert db.player_stats("Anna")["darts"] == 9 and len(db.games()) == 1
    # a second game, unfinished; "last 1 game" only sees it
    play(["Anna"], ["1", "1", "1"], "u2", start=301)
    assert db.player_stats("Anna")["games"] == 2
    one = db.player_stats("Anna", scope="last10")
    assert one["games"] == 2
    db.con.execute("UPDATE games SET started = '2000-01-01 10:00:00' WHERE uid = 'u1'")
    assert db.player_stats("Anna", scope="7d")["games"] == 1
    assert db.player_stats("Anna", scope="all")["x01"]["n180"] == 2
    # a training drill
    t = modes.create("target100", ["Anna"], target="T20", darts=3)
    for lab in ("T20", "1", "T20"):
        t.add(hit_from_label(lab))
    st = t.state()
    db.save_game("u3", {"mode": "target100", "title": st["title"], "kind": "training", "options": t.options,
                        "finished": t.finished, "winner": t.winner, "names": ["Anna"], "players": st["players"],
                        "throws": t.throws(), "visits": t.visits(), "state": st})
    a = db.player_stats("Anna", mode="target100")
    assert a["hit_rate"] is not None and abs(a["hit_rate"] - 66.7) < 0.1, a["hit_rate"]
    assert db.player_stats("Anna")["games"] == 3
    gm = db.game(db.games(player="Anna", mode="target100")[0]["id"])
    assert len(gm["throws"]) == 3 and gm["throws"][0]["label"] == "T20"
    # empty game: not stored, and an existing one disappears
    db.save_game("u3", {"throws": []})
    assert db.player_stats("Anna")["games"] == 2
    assert db.rename_player("Ben", "Benjamin") and db.player_stats("Benjamin")["games"] == 1
    assert {p["name"] for p in db.players()} == {"Anna", "Benjamin"}
    assert db.leaderboard()[0]["name"] == "Anna"
    print("history self test OK")


if __name__ == "__main__":
    _selftest()
