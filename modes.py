"""
modes.py - every game mode and training drill (pure logic: no GUI, no camera).

    import modes
    g = modes.MODES["x01"](["Anna", "Ben"], start=501, legs=3)
    ev = g.add(hit)              # board.Hit -> {"type": ..., "text": ...}
    g.next_player(); g.undo(); g.replace(1, hit); g = g.rematch()
    g.state()                    # JSON for the window / the web view
    g.throws()                   # every dart with its board position and target (heatmap, stats.py)

    python modes.py              self test

Interface (shared with game.py / web/) - everything in the contract, plus these additions:
  * add(hit) returns {"type": "refused", "text": ...} when the dart is not accepted (turn over /
    game over) - the GUI keeps such a dart waiting like before (x01.X01Game.add returned False).
  * next_player() returns True/False (like X01Game), undo() returns the removed event
    (("dart", Hit) / ("next",) / None), replace() returns the old Hit (or None).
  * Mode.info() (classmethod) -> {"key","title","kind","description","options"} for menus,
    modes.catalog() -> list of those for all MODES, modes.create(key, names, **options).
  * state() also has "turn_hits" [{"label","x","y"}] (board positions of the turn's darts),
    "turn_over", "darts_left", "event" (last event), "options", "key", and per player "done".
  * summary() -> per player stats.session_stats() of their darts (for the training summary).
  * winner is a str (several names joined with " & " on a draw), not a Player object.
  * Option values from the web may come as strings ("501", "true"): they are converted.
x01.checkout is the checkout table used for hints.

Every mode keeps the whole game as a list of events ("dart", Hit) / ("next",). add() and
next_player() apply one event; undo() and replace() rebuild the state from the list - so
corrections are always consistent.
"""
import random

from board import hit_from_label
from x01 import checkout


def _opt(key, label, type_, default, choices=None, lo=None, hi=None):
    """An option for the menus. "int" options have "min"/"max" (any whole number in between) or
    "choices"; "choice" options always have "choices"."""
    o = {"key": key, "label": label, "type": type_, "default": default}
    if choices is not None:
        o["choices"] = list(choices)
    if lo is not None:
        o["min"], o["max"] = lo, hi
    return o


def _num(v):
    """A plain float (numpy floats from the detector are not JSON) or None."""
    return None if v is None else float(v)


def _pct(a, b):
    return round(100.0 * a / b, 1) if b else 0.0


class Player:
    def __init__(self, name):
        self.name = name
        self.darts = 0
        self.turns = []              # finished turns: list of [Hit, ...]
        self.done = False            # training: this player has finished the drill


# ============================================================================ base class
class Mode:
    key = ""
    title = ""
    kind = "game"                    # "game" | "training"
    counts = True                    # False: never saved to history.db (statistics) - test mode
    developer = False                # True: only offered in developer mode (Settings) - test mode
    description = ""
    OPTIONS = []
    DARTS_PER_TURN = 3

    def __init__(self, names, **options):
        names = [str(n).strip() for n in (names or []) if str(n).strip()]
        self.names = names or ["Player 1"]
        self.seed = options.pop("seed", None)
        if self.seed is None:
            self.seed = random.randrange(1 << 30)
        self.options = self.parse_options(options)
        self.events = []
        self._replay()

    # ------------------------------------------------------------------ options / menu
    @classmethod
    def parse_options(cls, given):
        """Defaults + the given options, converted to the right type (web values are strings)."""
        out = {}
        for o in cls.OPTIONS:
            k, v = o["key"], given.get(o["key"], o["default"])
            try:
                if o["type"] == "bool":
                    v = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
                elif o["type"] == "int":
                    v = int(v)
                    if "choices" in o and v not in o["choices"]:
                        v = o["default"]
                    if "min" in o:
                        v = max(o["min"], min(o["max"], v))
                elif o["type"] == "choice":
                    v = next((c for c in o["choices"] if str(c) == str(v)), o["default"])
            except (TypeError, ValueError):
                v = o["default"]
            out[k] = v
        return out

    @classmethod
    def info(cls):
        return {"key": cls.key, "title": cls.title, "kind": cls.kind, "description": cls.description,
                "counts": cls.counts, "developer": cls.developer, "options": [dict(o) for o in cls.OPTIONS]}

    # ------------------------------------------------------------------ state
    def _reset(self):
        self.players = [self._new_player(n) for n in self.names]
        self.current = 0
        self.turn = []
        self.finished = False
        self.winner = None
        self.round = 1
        self.last_event = None
        self._closed = False         # the mode ended the turn early (bust, checkout, ...)
        self._hooked = False         # _turn_closed() was called for the current turn
        self._throws = []
        self._setup()

    def _new_player(self, name):
        return Player(name)

    def _setup(self):
        pass

    def _replay(self):
        evs, self.events = self.events, []
        self._reset()
        for ev in evs:
            self._apply(ev)          # events without effect are dropped (Undo never "does nothing")

    @property
    def player(self):
        return self.players[self.current]

    @property
    def turn_over(self):
        return self.finished or self._closed or len(self.turn) >= self.DARTS_PER_TURN

    def _apply(self, ev):
        if ev[0] == "dart":
            if self.turn_over:
                return None
            hit, p = ev[1], self.player
            tgt = self.target()
            th = {"player": p.name, "pi": self.current, "x": _num(hit.x), "y": _num(hit.y), "label": hit.label,
                  "target": tgt, "points": hit.points, "turn": len(p.turns), "leg": getattr(self, "leg_no", 0)}
            self._throws.append(th)
            self.turn.append(hit)
            p.darts += 1
            res = self._dart(p, hit) or {"type": "score", "text": hit.label}
            th["hit"] = self._hit_flag(hit, tgt, res)
            if self.turn_over and not self._hooked:
                closing = self._close_turn(p)
                if res.get("type") not in ("game_won", "set_won", "leg_won"):   # keep e.g. "SHANGHAI!"
                    res = closing or res
        elif ev[0] == "next":
            if self.finished:
                return None
            p = self.player
            res = None
            if not self._hooked:
                res = self._close_turn(p)
            p.turns.append(list(self.turn))
            self.turn, self._closed, self._hooked = [], False, False
            if not self.finished:
                self._advance()
                res = {"type": "next", "text": f"{self.player.name}, you're up!"}
            res = res or {"type": "finished", "text": "Finished"}
        else:
            return None
        self.events.append(ev)
        self.last_event = res
        return res

    def _close_turn(self, p):
        """The turn of p is over: mode hook, then: is everybody done?"""
        self._hooked = True
        res = self._turn_closed(p)
        if not self.finished and self.kind == "training" and all(q.done for q in self.players):
            self._finish(self._best())
        if self.finished:
            return self._end_event()
        return res

    def _finish(self, winner):
        self.finished = True
        self.winner = winner

    def _end_event(self):
        if self.kind == "training":
            return {"type": "finished", "text": "Training finished" +
                    (f" - best: {self.winner}" if self.winner and len(self.players) > 1 else "")}
        return {"type": "game_won", "text": f"{self.winner} wins!" if self.winner else "Game over"}

    def _best(self):
        """Training with several players: the best one (None for one player)."""
        if len(self.players) < 2:
            return None
        keys = [self._rank(p) for p in self.players]
        top = max(keys)
        return " & ".join(p.name for p, k in zip(self.players, keys) if k == top)

    def _rank(self, p):
        return 0

    def _advance(self):
        """Next player who is not done; a new round when it wraps around."""
        n = len(self.players)
        i = self.current
        for _ in range(n):
            j = (i + 1) % n
            if j <= i:
                self.round += 1
            i = j
            if not self.players[i].done:
                break
        self.current = i

    # ------------------------------------------------------------------ hooks for the modes
    def _hit_flag(self, hit, target, res):
        """Did this dart hit the mode's target (by the mode's own rule)? None: no target rule.
        Stored as "hit" in throws() - stats.session_stats uses it for the hit rate."""
        t = (res or {}).get("type")
        if t in ("hit_target", "game_won"):
            return True
        if t == "miss_target":
            return False
        return None

    def _dart(self, p, hit):
        """Apply one dart of player p (already in self.turn). Returns an event dict or None."""
        return None

    def _turn_closed(self, p):
        """The turn is over (3 darts / closed by the mode / next pressed). Event dict or None."""
        return None

    # ------------------------------------------------------------------ actions
    def add(self, hit):
        if self.finished:
            return {"type": "refused", "text": f"{hit.label} ignored - finished"}
        if self.turn_over:
            return {"type": "refused", "text": f"{hit.label} ignored - the turn is over"}
        return self._apply(("dart", hit))

    def next_player(self):
        return self._apply(("next",)) is not None

    def undo(self):
        if not self.events:
            return None
        ev = self.events.pop()
        self._replay()
        return ev

    def replace(self, index_in_turn, hit):
        last_next = max([i for i, e in enumerate(self.events) if e[0] == "next"], default=-1)
        darts = [i for i, e in enumerate(self.events) if e[0] == "dart" and i > last_next]
        if 0 <= index_in_turn < len(darts):
            old = self.events[darts[index_in_turn]][1]
            self.events[darts[index_in_turn]] = ("dart", hit)
            self._replay()
            return old
        return None

    def rematch(self):
        return type(self)(self.names, **self.options)

    # ------------------------------------------------------------------ display
    def target(self):
        return None

    def hint(self):
        return ""

    def _main(self, p):
        return ""

    def _sub(self, p):
        return ""

    def _stats(self, p):
        return {"darts": p.darts}

    def state(self):
        return {
            "mode": self.key, "key": self.key, "title": self.title, "kind": self.kind,
            "options": dict(self.options),
            "players": [{"name": p.name, "main": self._main(p), "sub": self._sub(p),
                         "active": i == self.current and not self.finished, "done": p.done,
                         "stats": self._stats(p)} for i, p in enumerate(self.players)],
            "turn": [h.label for h in self.turn],
            "turn_hits": [{"label": h.label, "x": _num(h.x), "y": _num(h.y)} for h in self.turn],
            "turn_over": self.turn_over,
            "darts_left": 0 if self.turn_over else self.DARTS_PER_TURN - len(self.turn),
            "target": self.target(), "hint": self.hint(),
            "finished": self.finished, "winner": self.winner, "round": self.round,
            "event": self.last_event,
        }

    def throws(self):
        return [dict(t) for t in self._throws]

    def visits(self):
        """Finished visits (turns) with their score - only modes that keep them (X01); history.py."""
        return []

    def summary(self):
        """Per player: stats.session_stats() of their darts (training summary / heatmap)."""
        import stats
        out = {}
        for i, p in enumerate(self.players):
            th = [t for t in self._throws if t["pi"] == i]
            key = p.name if p.name not in out else f"{p.name} ({i + 1})"     # same name twice
            out[key] = stats.session_stats(th)
        return out


# ============================================================================ X01
class X01Player(Player):
    def __init__(self, name, start):
        super().__init__(name)
        self.start = start
        self.remaining = start
        self.opened = True           # double in: scored a double yet in this leg
        self.legs = 0
        self.sets = 0
        self.records = []            # finished visits: {"leg", "n", "points", "darts", "bust", "finish"}
        self.leg_visits = 0
        self.turn_start = start
        self.turn_opened = True
        self.co_attempts = 0         # darts thrown with a one-dart finish on
        self.co_hits = 0
        self.points_done = 0         # points scored in finished legs


class X01Mode(Mode):
    key = "x01"
    title = "X01"
    kind = "game"
    description = "301 / 501 / 701 - legs and sets, double in / double out, full statistics."
    OPTIONS = [
        _opt("start", "Start score", "choice", 501, [301, 501, 701]),
        _opt("double_out", "Double out", "bool", True),
        _opt("double_in", "Double in", "bool", False),
        _opt("legs", "Legs to win (first to)", "int", 1, lo=1, hi=11),
        _opt("sets", "Sets to win (first to, 1 = no sets)", "int", 1, lo=1, hi=7),
    ]

    @classmethod
    def parse_options(cls, given):
        """Like Mode.parse_options, but any start score >= 2 is allowed (e.g. 401, 1001),
        not only the menu choices."""
        out = super().parse_options(given)
        try:
            start = int(given.get("start", out["start"]))
        except (TypeError, ValueError):
            raise ValueError(f"X01 start score must be a number, not {given.get('start')!r}")
        if start < 2:
            raise ValueError(f"X01 start score must be at least 2, not {start}")
        out["start"] = start
        return out

    def _hit_flag(self, hit, target, res):
        return None                          # X01 has no target rule (no hit rate)

    @property
    def start(self):
        return self.options["start"]

    @property
    def double_out(self):
        return self.options["double_out"]

    @property
    def bust(self):
        return self._bust

    @property
    def turn_points(self):
        return 0 if self._bust else sum(h.points for h in self.turn)

    def _new_player(self, name):
        p = X01Player(name, self.options["start"])
        p.opened = p.turn_opened = not self.options["double_in"]
        return p

    def _setup(self):
        self.title = f"{self.options['start']}" + (" DI" if self.options["double_in"] else "") + \
            (" DO" if self.options["double_out"] else " SO")
        self.leg_no = 0              # legs played so far (for who starts)
        self.leg_over = False
        self._bust = False

    @property
    def turn_over(self):
        return super().turn_over or self.leg_over

    def _dart(self, p, hit):
        do, di = self.options["double_out"], self.options["double_in"]
        if len(self.turn) == 1:
            p.turn_start, p.turn_opened = p.remaining, p.opened
        if p.opened and checkout(p.remaining, 1, do) is not None:
            p.co_attempts += 1
        pts = hit.points
        if di and not p.opened:
            if hit.is_double:
                p.opened = True
            else:
                pts = 0
        new = p.remaining - pts
        if new < 0 or (do and new == 1) or (new == 0 and do and not hit.is_double):
            self._bust = self._closed = True
            p.remaining, p.opened = p.turn_start, p.turn_opened
            return {"type": "bust", "text": f"BUST ({hit.label})"}
        p.remaining = new
        if new == 0:
            return self._leg_won(p)
        return {"type": "score", "text": hit.label}

    def _leg_won(self, p):
        p.co_hits += 1
        self._closed = self.leg_over = True
        p.legs += 1
        o = self.options
        if p.legs < o["legs"]:
            return {"type": "leg_won", "text": f"{p.name} wins the leg!"}
        if o["sets"] <= 1:
            self._finish(p.name)
            return {"type": "game_won", "text": f"{p.name} wins!"}
        p.sets += 1
        for q in self.players:
            q.legs = 0
        if p.sets >= o["sets"]:
            self._finish(p.name)
            return {"type": "game_won", "text": f"{p.name} wins!"}
        return {"type": "set_won", "text": f"{p.name} wins the set!"}

    def _turn_closed(self, p):
        p.leg_visits += 1
        pts = 0 if self._bust else p.turn_start - p.remaining if self.turn else 0
        finish = p.turn_start if p.remaining == 0 and self.turn else 0
        p.records.append({"leg": self.leg_no, "n": p.leg_visits, "points": pts, "darts": len(self.turn),
                          "bust": self._bust, "finish": finish})
        if pts == 180 and not self.finished and not self.leg_over:
            return {"type": "180", "text": "ONE HUNDRED AND EIGHTY!"}
        return None

    def _advance(self):
        self._bust = False
        if self.leg_over:                     # a new leg: everybody back to the start score
            self.leg_over = False
            self.leg_no += 1
            for q in self.players:
                q.points_done += q.start - q.remaining
                q.remaining = q.turn_start = q.start
                q.opened = q.turn_opened = not self.options["double_in"]
                q.leg_visits = 0
            self.current = self.leg_no % len(self.players)
            self.round = 1
            return
        super()._advance()

    # ------------------------------------------------------------------ display
    def _checkout(self):
        p = self.player
        if self.turn_over or not p.opened:
            return None
        return checkout(p.remaining, self.DARTS_PER_TURN - len(self.turn), self.options["double_out"])

    def target(self):
        co = self._checkout()
        return co[0] if co else None

    def hint(self):
        p = self.player
        if self.finished:
            return f"{self.winner} wins!"
        if self.leg_over:
            return "Leg won - next leg"
        if self._bust:
            return "BUST"
        if not p.opened:
            return "Double in!"
        co = self._checkout()
        return " · ".join(co) if co else ""

    def _main(self, p):
        return p.remaining

    def _sub(self, p):
        o = self.options
        parts = []
        if o["sets"] > 1:
            parts.append(f"Sets {p.sets}")
        if o["legs"] > 1 or o["sets"] > 1:
            parts.append(f"Legs {p.legs}")
        parts.append(f"Ø {self._stats(p)['avg']:.1f}")
        return " · ".join(parts)

    def _stats(self, p):
        recs = p.records
        current = (p.turn_start - p.remaining) if (p is self.player and self.turn and not self._hooked) else 0
        scored = p.points_done + (p.start - p.remaining)
        f9 = [r for r in recs if r["n"] <= 3]
        f9_pts = sum(r["points"] for r in f9)
        f9_darts = sum(r["darts"] for r in f9)
        if p is self.player and self.turn and not self._hooked and p.leg_visits < 3:
            f9_pts += current
            f9_darts += len(self.turn)
        visits = [r["points"] for r in recs if not r["bust"]]
        return {
            "darts": p.darts,
            "avg": round(3.0 * scored / p.darts, 2) if p.darts else 0.0,
            "first9": round(3.0 * f9_pts / f9_darts, 2) if f9_darts else 0.0,
            "checkout_pct": _pct(p.co_hits, p.co_attempts),
            "checkouts": f"{p.co_hits}/{p.co_attempts}",
            "highest_finish": max((r["finish"] for r in recs), default=0),
            "n180": sum(v == 180 for v in visits),
            "n140": sum(140 <= v < 180 for v in visits),
            "n100": sum(100 <= v < 140 for v in visits),
            "legs": p.legs, "sets": p.sets, "remaining": p.remaining,
            "last": recs[-1]["points"] if recs else None,
        }

    def visits(self):
        return [dict(r, player=p.name, pi=i) for i, p in enumerate(self.players) for r in p.records]

    def state(self):
        s = super().state()
        s["bust"] = self._bust
        s["turn_points"] = self.turn_points
        s["checkout"] = self._checkout()
        s["leg"] = self.leg_no + 1
        return s


# ============================================================================ Around the Clock
class AroundTheClockMode(Mode):
    key = "atc"
    title = "Around the Clock"
    kind = "game"
    description = "Hit 1 to 20 in order, then the bull. First one through wins."
    OPTIONS = [
        _opt("variant", "Fields that count", "choice", "singles", ["singles", "doubles", "trebles"]),
        _opt("bull", "Finish on the bull", "bool", True),
        _opt("jumps", "Doubles/trebles jump 2/3 (singles only)", "bool", False),
    ]

    def _setup(self):
        self.seq = list(range(1, 21)) + ([25] if self.options["bull"] else [])
        for p in self.players:
            p.idx = 0
            p.hits = 0

    def _label(self, n):
        v = self.options["variant"]
        if n == 25:
            return "BULL"
        return {"singles": str(n), "doubles": f"D{n}", "trebles": f"T{n}"}[v]

    def _counts(self, n, hit):
        v = self.options["variant"]
        if n == 25:
            return hit.base == 25 and (v != "doubles" or hit.multiplier == 2)
        if hit.base != n:
            return False
        return v == "singles" or (v == "doubles" and hit.multiplier == 2) or (v == "trebles" and hit.multiplier == 3)

    def _dart(self, p, hit):
        n = self.seq[p.idx]
        if not self._counts(n, hit):
            return {"type": "miss_target", "text": f"{hit.label} - need {self._label(n)}"}
        p.hits += 1
        step = hit.multiplier if (self.options["jumps"] and self.options["variant"] == "singles"
                                  and n != 25) else 1
        if self.seq[-1] == 25 and step > 1:
            p.idx = min(p.idx + step, len(self.seq) - 1)       # a jump never skips the bull
        else:
            p.idx = min(p.idx + step, len(self.seq))
        if p.idx >= len(self.seq):
            p.done = True
            self._finish(p.name)
            self._closed = True
            return {"type": "game_won", "text": f"{p.name} wins!"}
        return {"type": "hit_target", "text": f"{hit.label}! Next: {self._label(self.seq[p.idx])}"}

    def target(self):
        p = self.player
        return None if p.idx >= len(self.seq) else self._label(self.seq[p.idx])

    def hint(self):
        if self.finished:
            return f"{self.winner} wins!"
        t = self.target()
        return f"Hit {t}" if t else ""

    def _main(self, p):
        return "✓" if p.idx >= len(self.seq) else self._label(self.seq[p.idx])

    def _sub(self, p):
        return f"{p.idx}/{len(self.seq)} · {_pct(p.hits, p.darts):.0f}% hits"

    def _stats(self, p):
        return {"darts": p.darts, "hits": p.hits, "hit_rate": _pct(p.hits, p.darts),
                "progress": p.idx, "of": len(self.seq)}


# ============================================================================ Shanghai
class ShanghaiMode(Mode):
    key = "shanghai"
    title = "Shanghai"
    kind = "game"
    description = "Round n: only number n scores (single/double/treble = 1/2/3x). " \
                  "Single + double + treble of the number in one turn wins at once."
    OPTIONS = [
        _opt("rounds", "Rounds", "int", 7, lo=1, hi=20),
        _opt("shanghai_wins", "Shanghai wins instantly", "bool", True),
    ]

    def _setup(self):
        for p in self.players:
            p.score = 0
            p.hits = 0

    def _dart(self, p, hit):
        n = self.round
        if hit.base != n:
            return {"type": "miss_target", "text": f"{hit.label} - need {n}"}
        p.score += hit.points
        p.hits += 1
        mults = {h.multiplier for h in self.turn if h.base == n}
        if self.options["shanghai_wins"] and mults >= {1, 2, 3}:
            self._finish(p.name)
            return {"type": "game_won", "text": f"SHANGHAI! {p.name} wins!"}
        return {"type": "hit_target", "text": f"{hit.label} +{hit.points}"}

    def _turn_closed(self, p):
        if self.finished:                    # a Shanghai already won the game
            return None
        if self.current == len(self.players) - 1 and self.round >= self.options["rounds"]:
            top = max(q.score for q in self.players)
            self._finish(" & ".join(q.name for q in self.players if q.score == top))
        return None

    def target(self):
        return None if self.finished else str(self.round)

    def hint(self):
        if self.finished:
            return f"{self.winner} wins!"
        return f"Round {self.round}/{self.options['rounds']} - hit {self.round}s"

    def _main(self, p):
        return p.score

    def _sub(self, p):
        return f"{p.hits} hits"

    def _stats(self, p):
        return {"darts": p.darts, "score": p.score, "hits": p.hits, "hit_rate": _pct(p.hits, p.darts)}

    def state(self):
        s = super().state()
        s["round"] = min(self.round, self.options["rounds"])
        return s


# ============================================================================ Cricket
class CricketMode(Mode):
    key = "cricket"
    title = "Cricket"
    kind = "game"
    description = ("Close 15-20 and the bull (numbers and bull are options) by hitting each 3 times (single = 1, double = 2, treble = 3; "
                   "bull 1, bullseye 2). Once you closed a number, every further hit scores its value - "
                   "until your opponent closes it too. Most points when everything is closed wins.")
    OPTIONS = [
        _opt("low", "Lowest number (20 down to this one)", "int", 15, lo=1, hi=20),
        _opt("bull", "Bull counts as a number", "bool", True),
        _opt("points", "Score points on closed numbers", "bool", True),
    ]

    def _setup(self):
        self.NUMBERS = list(range(20, self.options["low"] - 1, -1)) + ([25] if self.options["bull"] else [])
        for p in self.players:
            p.marks = {n: 0 for n in self.NUMBERS}         # uncapped: marks beyond 3 are the scoring ones
            p.score = 0
            p.hits = 0

    @staticmethod
    def _name(n):
        return "BULL" if n == 25 else str(n)

    def _all_closed(self, p):
        return all(p.marks[n] >= 3 for n in self.NUMBERS)

    def _open_for_someone(self, p, n):
        """Can p still score on n? Only while at least one opponent has not closed it."""
        return any(q.marks[n] < 3 for q in self.players if q is not p)

    def _dart(self, p, hit):
        n = hit.base
        if n not in p.marks:
            return {"type": "miss_target", "text": f"{hit.label} - no Cricket number"}
        before = p.marks[n]
        p.marks[n] = before + hit.multiplier
        p.hits += 1
        extra = max(0, p.marks[n] - 3) - max(0, before - 3)       # marks beyond the third
        pts = extra * n if (self.options["points"] and extra and self._open_for_someone(p, n)) else 0
        p.score += pts
        text = f"{hit.label} - {self._name(n)} {min(p.marks[n], 3)}/3" + (" closed" if before < 3 <= p.marks[n] else "")
        if pts:
            text += f" +{pts}"
        everyone = all(self._all_closed(q) for q in self.players)
        top = max(q.score for q in self.players)
        if everyone or (self._all_closed(p) and p.score >= top):
            winners = [q for q in self.players if q.score == top and (self._all_closed(q) or everyone)]
            self._finish(" & ".join(q.name for q in winners) or p.name)
            self._closed = True
            return {"type": "game_won", "text": f"{self.winner} wins!"}
        return {"type": "hit_target", "text": text}

    def hint(self):
        if self.finished:
            return f"{self.winner} wins!"
        p = self.player
        todo = [self._name(n) for n in self.NUMBERS if p.marks[n] < 3]
        text = ("To close: " + ", ".join(todo)) if todo else "All closed - score more than your opponent"
        return text if self.options["points"] else "NO POINTS (option off) - " + text

    def _main(self, p):
        return p.score

    @staticmethod
    def _sym(m):
        return "·" if m <= 0 else "/" if m == 1 else "X" if m == 2 else "✓"

    def _sub(self, p):
        return "  ".join(f"{self._name(n)}{self._sym(p.marks[n])}" for n in self.NUMBERS)

    def _stats(self, p):
        return {"darts": p.darts, "score": p.score, "hits": p.hits, "hit_rate": _pct(p.hits, p.darts),
                "marks": dict((self._name(n), min(m, 3)) for n, m in p.marks.items())}

    def state(self):
        s = super().state()
        s["cricket"] = {"numbers": [self._name(n) for n in self.NUMBERS],
                        "marks": [[min(p.marks[n], 3) for n in self.NUMBERS] for p in self.players]}
        return s


# ============================================================================ training drills
def _double_label(n):
    return "BULL" if n == 25 else f"D{n}"


class DoublesDrill(Mode):
    key = "doubles"
    title = "Doubles practice"
    kind = "training"
    description = "Cycle through the doubles (D1..D20, bull) and track your hit rate on each."
    OPTIONS = [
        _opt("order", "Order", "choice", "1-20", ["1-20", "20-1", "random"]),
        _opt("advance", "Next double", "choice", "after 3 darts", ["after 3 darts", "when hit"]),
        _opt("bull", "Include the bull", "bool", True),
        _opt("passes", "Times through", "int", 1, lo=1, hi=5),
    ]

    def _setup(self):
        nums = list(range(1, 21))
        o = self.options
        if o["order"] == "20-1":
            nums.reverse()
        targets = []
        rng = random.Random(self.seed)
        for _ in range(o["passes"]):
            seq = list(nums)
            if o["order"] == "random":
                rng.shuffle(seq)
            targets += [_double_label(n) for n in seq] + (["BULL"] if o["bull"] else [])
        self.targets = targets
        for p in self.players:
            p.idx = 0
            p.hits = 0
            p.per = {}                       # label -> [hits, darts]

    def _dart(self, p, hit):
        t = self.targets[p.idx]
        rec = p.per.setdefault(t, [0, 0])
        rec[1] += 1
        if hit.label == t:
            rec[0] += 1
            p.hits += 1
            if self.options["advance"] == "when hit":
                p.idx += 1
                if p.idx >= len(self.targets):
                    p.done, self._closed = True, True
                    return {"type": "hit_target", "text": f"{t}! All doubles done"}
                return {"type": "hit_target", "text": f"{t}! Next: {self.targets[p.idx]}"}
            return {"type": "hit_target", "text": f"{t}!"}
        return {"type": "miss_target", "text": f"{hit.label} - aim {t}"}

    def _turn_closed(self, p):
        if self.options["advance"] == "after 3 darts" and self.turn:
            p.idx += 1
        if p.idx >= len(self.targets):
            p.done = True
        return None

    def _rank(self, p):
        return _pct(p.hits, p.darts)

    def target(self):
        p = self.player
        return self.targets[p.idx] if p.idx < len(self.targets) else None

    def hint(self):
        if self.finished:
            return "Training finished"
        p = self.player
        t = self.target()
        return f"{t}  ({p.idx + 1}/{len(self.targets)})" if t else ""

    def _main(self, p):
        return f"{_pct(p.hits, p.darts):.0f}%"

    def _sub(self, p):
        return f"{p.hits}/{p.darts} · " + ("done" if p.done else self.targets[min(p.idx, len(self.targets) - 1)])

    def _stats(self, p):
        return {"darts": p.darts, "hits": p.hits, "hit_rate": _pct(p.hits, p.darts),
                "per_target": {k: {"hits": v[0], "darts": v[1], "rate": _pct(*v)} for k, v in p.per.items()}}


class Bobs27Drill(Mode):
    key = "bobs27"
    title = "Bob's 27"
    kind = "training"
    description = "Start with 27. Three darts at each double D1..D20, bull: a hit adds the double, " \
                  "no hit in the round takes it away. At 0 or below you are out."
    OPTIONS = [
        _opt("bull", "Include the bull", "bool", True),
        _opt("allow_negative", "Keep playing below 0", "bool", False),
    ]

    def _setup(self):
        self.targets = [_double_label(n) for n in range(1, 21)] + (["BULL"] if self.options["bull"] else [])
        for p in self.players:
            p.idx = 0
            p.score = 27
            p.hits = 0
            p.round_hits = 0
            p.out = False
            p.per = {}

    @staticmethod
    def _value(label):
        return 50 if label == "BULL" else 2 * int(label[1:])

    def _dart(self, p, hit):
        t = self.targets[p.idx]
        rec = p.per.setdefault(t, [0, 0])
        rec[1] += 1
        if len(self.turn) == 1:
            p.round_hits = 0
        if hit.label == t:
            rec[0] += 1
            p.hits += 1
            p.round_hits += 1
            p.score += self._value(t)
            return {"type": "hit_target", "text": f"{t}! +{self._value(t)}"}
        return {"type": "miss_target", "text": f"{hit.label} - aim {t}"}

    def _turn_closed(self, p):
        if not self.turn:
            p.round_hits = 0
        t = self.targets[p.idx]
        res = None
        if p.round_hits == 0:
            p.score -= self._value(t)
            res = {"type": "miss_target", "text": f"No {t}: -{self._value(t)}"}
            if p.score <= 0 and not self.options["allow_negative"]:
                p.out = p.done = True
                res = {"type": "out", "text": f"{p.name} is out ({p.score})"}
        p.idx += 1
        if p.idx >= len(self.targets):
            p.done = True
        return res

    def _rank(self, p):
        return p.score

    def target(self):
        p = self.player
        return self.targets[p.idx] if p.idx < len(self.targets) else None

    def hint(self):
        if self.finished:
            return "Training finished"
        t = self.target()
        return f"{t} - round {self.player.idx + 1}/{len(self.targets)}" if t else ""

    def _main(self, p):
        return p.score

    def _sub(self, p):
        if p.out:
            return "OUT"
        return "done" if p.done else self.targets[p.idx]

    def _stats(self, p):
        return {"darts": p.darts, "score": p.score, "hits": p.hits, "hit_rate": _pct(p.hits, p.darts),
                "out": p.out, "per_target": {k: {"hits": v[0], "darts": v[1], "rate": _pct(*v)}
                                             for k, v in p.per.items()}}


ALL_FIELDS = (["T20", "T19", "BULL", "25", "T18", "T17", "D20", "D16", "D18", "20", "19"]
              + [f"T{n}" for n in range(16, 0, -1)]
              + [f"D{n}" for n in (19, 17, 15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1)]
              + [str(n) for n in range(18, 0, -1)])


class TargetDrill(Mode):
    key = "target100"
    title = "100 darts at a target"
    kind = "training"
    description = "Throw a fixed number of darts at one field (T20, T19, bull, any field) - " \
                  "hit rate, points and the grouping on the heatmap."
    OPTIONS = [
        _opt("target", "Target", "choice", "T20", ALL_FIELDS),
        _opt("darts", "Darts", "int", 100, lo=1, hi=500),
        _opt("segment_counts", "Plain number: the whole segment counts", "bool", True),
    ]

    def _setup(self):
        for p in self.players:
            p.hits = 0
            p.points = 0
            p.per = {}

    def _is_hit(self, hit):
        t = self.options["target"]
        if t.isdigit() and t != "25" and self.options["segment_counts"]:
            return hit.base == int(t)
        if t == "25":
            return hit.base == 25          # outer or inner bull
        return hit.label == t

    def _dart(self, p, hit):
        p.points += hit.points
        p.per[hit.label] = p.per.get(hit.label, 0) + 1
        ok = self._is_hit(hit)
        p.hits += ok
        if p.darts >= self.options["darts"]:
            p.done, self._closed = True, True
        left = self.options["darts"] - p.darts
        return {"type": "hit_target" if ok else "miss_target",
                "text": f"{hit.label}" + ("!" if ok else "") + f"  ({left} left)"}

    def _rank(self, p):
        return _pct(p.hits, p.darts)

    def target(self):
        return self.options["target"]

    def hint(self):
        if self.finished:
            return "Training finished"
        p = self.player
        return f"{self.options['target']} - dart {p.darts + 1}/{self.options['darts']}"

    def _main(self, p):
        return f"{p.hits}/{p.darts}"

    def _sub(self, p):
        return f"{_pct(p.hits, p.darts):.0f}% · Ø {3.0 * p.points / p.darts if p.darts else 0:.1f}"

    def _stats(self, p):
        return {"darts": p.darts, "hits": p.hits, "hit_rate": _pct(p.hits, p.darts), "points": p.points,
                "avg": round(3.0 * p.points / p.darts, 2) if p.darts else 0.0, "fields": dict(p.per)}


CHECKOUT_RANGES = {"2-170": (2, 170), "2-40": (2, 40), "41-80": (41, 80), "81-120": (81, 120),
                   "121-170": (121, 170)}


class CheckoutDrill(Mode):
    key = "checkout"
    title = "Checkout trainer"
    kind = "training"
    description = "Random finishes: 3 darts (or 9 darts) per attempt. Tracks how many you check out."
    OPTIONS = [
        _opt("range", "Finishes", "choice", "2-170", list(CHECKOUT_RANGES)),
        _opt("darts", "Darts per attempt", "int", 3, [3, 6, 9]),
        _opt("attempts", "Attempts", "int", 10, lo=1, hi=100),
        _opt("double_out", "Double out", "bool", True),
    ]

    def _setup(self):
        o = self.options
        lo, hi = CHECKOUT_RANGES[o["range"]]
        pool = [n for n in range(lo, hi + 1) if checkout(n, 3, o["double_out"]) is not None]
        rng = random.Random(self.seed)
        self.finishes = [rng.choice(pool) for _ in range(o["attempts"])]
        for p in self.players:
            p.attempt = 0                    # index of the current attempt
            p.remaining = self.finishes[0]
            p.turn_start = p.remaining
            p.attempt_darts = 0
            p.successes = 0
            p.results = []                   # (finish, ok, darts)
            p.attempt_over = False
            p.best = 0

    def _dart(self, p, hit):
        do = self.options["double_out"]
        if len(self.turn) == 1:
            p.turn_start = p.remaining
        p.attempt_darts += 1
        new = p.remaining - hit.points
        finish = self.finishes[p.attempt]
        if new < 0 or (do and new == 1) or (new == 0 and do and not hit.is_double):
            p.remaining = p.turn_start
            self._closed = True              # a bust ends the turn; with 6/9 darts the attempt goes on
            if p.attempt_darts >= self.options["darts"]:
                self._attempt_done(p, False)
            return {"type": "bust", "text": f"BUST ({hit.label})"}
        p.remaining = new
        if new == 0:
            self._attempt_done(p, True)
            self._closed = True
            return {"type": "hit_target", "text": f"Checked out {finish}!"}
        if p.attempt_darts >= self.options["darts"]:
            self._attempt_done(p, False)
            self._closed = True
            return {"type": "miss_target", "text": f"{finish} not checked out"}
        return {"type": "score", "text": hit.label}

    def _hit_flag(self, hit, target, res):
        """The suggested field of the checkout path (the target shown before the dart)."""
        return None if not target else hit.label == target

    def _attempt_done(self, p, ok):
        f = self.finishes[p.attempt]
        p.results.append((f, ok, p.attempt_darts))
        p.successes += ok
        if ok:
            p.best = max(p.best, f)
        p.attempt_over = True

    def _turn_closed(self, p):
        if not p.attempt_over and p.attempt_darts > 0 and self.options["darts"] <= 3:
            self._attempt_done(p, False)         # next pressed early: the attempt is lost
        if p.attempt_over:
            p.attempt += 1
            p.attempt_over = False
            p.attempt_darts = 0
            if p.attempt >= len(self.finishes):
                p.done = True
            else:
                p.remaining = p.turn_start = self.finishes[p.attempt]
        return None

    def _rank(self, p):
        return p.successes

    def _co(self):
        p = self.player
        if self.turn_over or p.done:
            return None
        left = min(self.DARTS_PER_TURN - len(self.turn), self.options["darts"] - p.attempt_darts)
        return checkout(p.remaining, left, self.options["double_out"])

    def target(self):
        co = self._co()
        return co[0] if co else None

    def hint(self):
        if self.finished:
            return "Training finished"
        p = self.player
        co = self._co()
        head = f"Finish {self.finishes[min(p.attempt, len(self.finishes) - 1)]} " \
               f"({p.attempt + 1}/{len(self.finishes)})"
        return head + (": " + " · ".join(co) if co else "")

    def _main(self, p):
        return p.remaining if not p.done else f"{p.successes}/{len(p.results)}"

    def _sub(self, p):
        return f"{p.successes}/{len(p.results)} checked out ({_pct(p.successes, len(p.results)):.0f}%)"

    def _stats(self, p):
        return {"darts": p.darts, "attempts": len(p.results), "successes": p.successes,
                "success_rate": _pct(p.successes, len(p.results)), "best": p.best,
                "results": [{"finish": f, "ok": ok, "darts": d} for f, ok, d in p.results]}


# ============================================================================ test mode
class TestMode(Mode):
    """Free throwing for testing the system (camera, detection, corrections, web view).
    counts = False: game.py never saves it to history.db, so it stays out of every statistic."""
    key = "test"
    title = "Test mode"
    kind = "game"
    counts = False
    developer = True                 # only in developer mode (Settings)
    description = "Throw freely to test the system (camera, detection, corrections). " \
                  "Never ends and is NOT saved to the statistics."

    def _setup(self):
        for p in self.players:
            p.points = 0

    def _dart(self, p, hit):
        p.points += hit.points
        return {"type": "score", "text": f"{hit.label} ({hit.points})"}

    def hint(self):
        return "TEST MODE - not saved to the statistics"

    def _main(self, p):
        return p.points

    def _sub(self, p):
        return f"{p.darts} darts · Ø {3.0 * p.points / p.darts if p.darts else 0:.1f}"

    def _stats(self, p):
        return {"darts": p.darts, "points": p.points,
                "avg": round(3.0 * p.points / p.darts, 2) if p.darts else 0.0}


# ============================================================================ registry
MODES = {
    "x01": X01Mode, "atc": AroundTheClockMode, "shanghai": ShanghaiMode, "cricket": CricketMode,
    "doubles": DoublesDrill, "bobs27": Bobs27Drill, "target100": TargetDrill, "checkout": CheckoutDrill,
    "test": TestMode,
}


def catalog():
    """Every mode for a menu: [{"key","title","kind","description","options"}, ...]."""
    return [cls.info() for cls in MODES.values()]


def create(key, names, **options):
    if key not in MODES:
        raise ValueError(f"unknown mode '{key}'")
    return MODES[key](names, **options)


# ============================================================================ self test
def _selftest():
    import json
    H = hit_from_label

    def play(g, labels):
        for t in labels:
            if t == "|":
                assert g.next_player()
            else:
                ev = g.add(H(t))
                assert ev["type"] != "refused", (t, ev)
        return g

    # --- X01: basics like x01.py
    g = X01Mode(["A", "B"], start=501)
    play(g, ["T20", "T20", "T20"])
    assert g.player.remaining == 321 and g.turn_over and g.last_event["type"] == "180"
    assert g.add(H("5"))["type"] == "refused"
    g.next_player()
    assert g.player.name == "B"
    assert g.undo() == ("next",) and g.player.name == "A" and len(g.turn) == 3
    g.next_player()
    g.add(H("T20"))
    assert g.replace(0, H("20")).label == "T20" and g.player.remaining == 481
    st = g.players[0]
    assert g._stats(st)["n180"] == 1 and g._stats(st)["avg"] == 180.0
    # bust / double out / correction of the winning dart
    g = X01Mode(["A"], start=301)
    play(g, ["T20", "T20", "T20", "|", "T20", "T20"])
    assert g.bust and g.player.remaining == 121 and g.turn_over, "61 -> 1 left = bust (double out)"
    g.undo()
    play(g, ["T19", "D2"])
    assert g.finished and g.winner == "A" and g.last_event["type"] == "game_won"
    s = g._stats(g.players[0])
    assert s["highest_finish"] == 121 and s["checkouts"] == "1/1", s
    g.replace(2, H("2"))
    assert not g.finished and g.player.remaining == 2 and g.turn_over
    # legs: first to 2, starter rotates, score resets
    g = X01Mode(["A", "B"], start=301, legs=2, double_out=False)
    play(g, ["T20", "T20", "T20", "|", "1", "1", "1", "|", "T20", "T20", "1"])
    assert g.last_event["type"] == "leg_won" and g.players[0].legs == 1 and g.turn_over
    g.next_player()
    assert g.player.name == "B" and all(p.remaining == 301 for p in g.players), "B starts leg 2"
    # sets: first to 1 set of 1 leg each -> 2 sets needed
    g = X01Mode(["A"], start=301, legs=1, sets=2, double_out=False)
    play(g, ["T20"] * 3 + ["|"] + ["T20", "T20", "1"])
    assert g.last_event["type"] == "set_won" and g.players[0].sets == 1 and not g.finished
    g.next_player()
    assert g.player.remaining == 301
    play(g, ["T20"] * 3 + ["|"] + ["T20", "T20", "1"])
    assert g.finished and g.winner == "A"
    # double in
    g = X01Mode(["A"], start=301, double_in=True)
    play(g, ["T20", "D10"])
    assert g.player.remaining == 281 and g.player.opened
    g.add(H("T20"))
    assert g.player.remaining == 221
    g.undo(), g.undo()
    assert g.player.remaining == 301 and not g.player.opened
    # first 9
    g = X01Mode(["A"], start=501)
    play(g, ["T20"] * 3 + ["|"] + ["20"] * 3 + ["|"] + ["T20"] * 3 + ["|"] + ["1"] * 3)
    s = g._stats(g.players[0])
    assert abs(s["first9"] - (180 + 60 + 180) / 3) < 0.01, s
    assert json.dumps(g.state())

    # --- Around the clock
    g = AroundTheClockMode(["A", "B"])
    ev = g.add(H("1"))
    assert ev["type"] == "hit_target" and g.target() == "2"
    assert g.add(H("5"))["type"] == "miss_target"
    g = AroundTheClockMode(["A"], variant="doubles", bull=False)
    for n in range(1, 21):
        if g.turn_over:
            g.next_player()
        g.add(H(f"D{n}"))
    assert g.finished and g.winner == "A"
    g = AroundTheClockMode(["A"], jumps="true")
    g.add(H("T1"))
    assert g.target() == "4"

    # --- Shanghai
    g = ShanghaiMode(["A", "B"])
    play(g, ["1", "D1", "5", "|", "1", "1", "1", "|"])
    assert g.players[0].score == 3 and g.players[1].score == 3 and g.target() == "2"
    play(g, ["2", "D2"])
    assert g.add(H("T2"))["type"] == "game_won" and g.winner == "A"
    g = ShanghaiMode(["A", "B"], rounds=1)
    play(g, ["1", "1", "1", "|", "D1", "1", "5"])
    assert g.finished and g.winner == "A & B"

    # --- Cricket
    g = CricketMode(["A", "B"])
    play(g, ["T18"])                                         # a treble closes at once
    assert g.players[0].marks[18] == 3 and g.players[0].score == 0
    play(g, ["18", "D18"])                                   # opponent has not closed 18: 18 + 36
    assert g.players[0].score == 54 and g.turn_over
    g.next_player()
    play(g, ["18", "18", "18", "|", "18"])                   # B closes 18 -> A's 18 is dead
    assert g.players[0].score == 54
    g.add(H("18"))
    assert g.players[0].score == 54 and g.players[1].score == 0
    g.undo()
    g = CricketMode(["A", "B"])                              # double 18 on 2 marks: 1 mark closes, 1 scores
    play(g, ["18", "18", "D18"])
    assert g.players[0].marks[18] == 4 and g.players[0].score == 18
    g = CricketMode(["A", "B"])                              # bull: outer = 1, inner = 2
    play(g, ["25", "BULL"])
    assert g.players[0].marks[25] == 3 and g.players[0].score == 0
    g = CricketMode(["A", "B"])
    play(g, ["5"])
    assert g.last_event["type"] == "miss_target"
    g = CricketMode(["A"])                                   # alone: wins when everything is closed
    play(g, ["T20", "T19", "T18", "|", "T17", "T16", "T15", "|", "BULL", "25"])
    assert g.finished and g.winner == "A"
    # closing everything while behind does not win; scoring ahead of the opponent does
    g = CricketMode(["A", "B"])
    play(g, ["5", "5", "5", "|", "T20", "T20", "5", "|"])    # B: 20 closed + 3 marks scored = 60
    assert g.players[1].score == 60
    play(g, ["T20", "T19", "T18", "|", "5", "5", "5", "|", "T17", "T16", "T15", "|", "5", "5", "5", "|"])
    play(g, ["BULL", "25", "5"])                             # A closed everything but has 0 points
    assert not g.finished and g.players[0].score == 0
    g.next_player(); g.next_player()
    play(g, ["T19", "T19"])                                   # 19 is still open for B: A scores
    assert g.players[0].score == 114 and g.finished and g.winner == "A"
    json.dumps(g.state())

    # --- Doubles drill
    g = DoublesDrill(["A"], bull=False)
    play(g, ["D1", "1", "1", "|", "5", "5", "5"])
    assert g.players[0].per == {"D1": [1, 3], "D2": [0, 3]} and g.target() == "D3"
    g = DoublesDrill(["A"], advance="when hit", bull=False)
    play(g, ["D1", "D2", "D3", "|"])
    assert g.target() == "D4"
    g = DoublesDrill(["A"], advance="when hit", order="random", bull=False, seed=5)
    g2 = g.rematch()
    assert sorted(g.targets) == sorted(g2.targets)

    # --- Bob's 27
    g = Bobs27Drill(["A"])
    play(g, ["D1", "D1", "5", "|"])
    assert g.players[0].score == 31
    play(g, ["5", "5", "5", "|"])
    assert g.players[0].score == 27
    play(g, ["5", "5", "5", "|", "5", "5", "5", "|", "5", "5", "5", "|"])
    assert g.players[0].score == 3 and not g.finished
    play(g, ["5", "5", "5"])
    assert g.players[0].score == -9 and g.finished and g.players[0].out
    assert g.last_event["type"] == "finished"

    # --- Target drill
    g = TargetDrill(["A"], target="T20", darts=4)
    play(g, ["T20", "20", "T20", "|", "5"])
    assert g.finished and g.players[0].hits == 2
    g = TargetDrill(["A"], target="20", darts=3)
    play(g, ["T20", "20", "5"])
    assert g.players[0].hits == 2 and g.finished

    # --- Checkout drill
    g = CheckoutDrill(["A"], attempts=2, seed=1)
    f0 = g.finishes[0]
    co = checkout(f0, 3)
    for lab in co:
        g.add(H(lab))
    assert g.players[0].successes == 1 and g.turn_over
    g.next_player()
    assert g.player.remaining == g.finishes[1]
    play(g, ["MISS", "MISS", "MISS"])
    assert g.finished and g.players[0].results[-1][1] is False
    g = CheckoutDrill(["A"], attempts=1, darts=9, seed=3, range="2-40")
    f0 = g.finishes[0]
    play(g, ["MISS", "MISS", "MISS", "|"])
    assert not g.finished and g.player.remaining == f0
    co = checkout(f0, 3)
    for lab in co:
        g.add(H(lab))
    assert g.finished and g.players[0].successes == 1

    # --- review fixes (29.11.)
    g = ShanghaiMode(["A", "B"], rounds=2)
    play(g, ["T1", "T1", "T1", "|", "1", "5", "5", "|", "T2", "T2", "T2", "|", "2", "D2"])
    assert g.add(H("T2"))["type"] == "game_won" and g.winner == "B", "a Shanghai wins, even when behind"
    assert "SHANGHAI" in g.last_event["text"]
    g = AroundTheClockMode(["A"], jumps=True)
    g.players[0].idx = 18                                      # (on 19)
    g.add(H("T19"))
    assert not g.finished and g.target() == "BULL", "a jump never skips the bull"
    g = AroundTheClockMode(["A"])
    for n in range(1, 21):
        if g.turn_over:
            g.next_player()
        g.add(H(str(n)))
    if g.turn_over:
        g.next_player()
    g.add(H("25"))
    assert g.finished and g.summary()["A"]["hit_rate"] == 1.0, "25 counts for the bull (own rule)"
    g = TargetDrill(["A"], target="20", darts=3, segment_counts=False)
    play(g, ["T20", "20", "5"])
    assert g.summary()["A"]["hits"] == 1
    g = X01Mode(["A", "A"], start=401)
    play(g, ["T20"])
    sm = g.summary()
    assert g.player.remaining == 341 and sm["A"]["hit_rate"] is None and set(sm) == {"A", "A (2)"}
    try:
        X01Mode(["A"], start=1)
        raise AssertionError("start 1 must be refused")
    except ValueError:
        pass

    # --- test mode: free throwing, never finishes, does not count
    g = TestMode(["A"])
    play(g, ["T20", "5", "MISS", "|", "BULL"])
    assert g.players[0].points == 115 and not g.finished and not TestMode.counts and X01Mode.counts

    # --- every mode: generic contract
    for key, cls in MODES.items():
        g = create(key, ["A", "B"])
        for o in cls.OPTIONS:
            assert {"key", "label", "type", "default"} <= set(o)
        for _ in range(30):
            if g.finished:
                break
            if g.turn_over:
                g.next_player()
            else:
                h = H(g.target() or "20") if g.target() not in (None,) else H("20")
                h.x, h.y = 0.1, -0.6
                g.add(h)
        s = g.state()
        json.dumps(s)
        assert {"mode", "title", "kind", "players", "turn", "target", "hint", "finished", "winner",
                "round"} <= set(s)
        t = g.throws()
        assert t and {"player", "x", "y", "label", "target"} <= set(t[0])
        n = len(g.events)
        g.undo()
        assert len(g.events) == n - 1
        r = g.rematch()
        assert r.events == [] and r.options == g.options
    json.dumps(catalog())
    print("modes self test OK")


if __name__ == "__main__":
    _selftest()
