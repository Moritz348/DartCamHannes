"""
webview.py - the game in a web browser on another device (phone, tablet, second screen).

The game (game.py) starts this server; open the address it shows (http://<this PC>:8000) on any
device in the same network. The page is web/index.html (+ web/*.js, *.css, ...)
when that folder exists, otherwise the simple page embedded at the bottom of this file.

    GET  /                     the page (web/index.html or the embedded one)
    GET  /<file>               web/<file> (js, css, svg, png, fonts, ...)
    GET  /state                the newest snapshot as JSON (immediately)
    GET  /state?since=V&wait=S long poll: answers as soon as the version is > V (or after S s, max 30)
    GET  /events               Server-Sent Events: "data: <state JSON>" on every change, ": ping" every 15 s
    GET  /modes                modes.catalog(): every mode with its options (for the menu)
    GET  /heatmap.png?session=ID[&player=NAME][&size=600][&board=0|1][&marks=0|1]
                               heatmap of a session set with set_throws() (cached PNG, transparent
                               unless board=1; frame = board coords -1.22..1.22 like the SVG viewBox)
    GET  /session?session=ID   {"session", "count", "players": {name: stats.session_stats}, "all": {...}}
    POST /action               {"do": ..., ...}  -> ("web", {...}) into the window's event queue

Actions (checked here, so the window gets clean values):
    {"do": "undo"} {"do": "miss"} {"do": "next"} {"do": "menu"} {"do": "rematch"}
    {"do": "check"}                                  look at the board now
    {"do": "select", "i": 0..2}                      select a dart of the turn (then "board" corrects it)
    {"do": "board", "x": float, "y": float}          a dart at board coords (adds, or corrects the selected)
    {"do": "correct", "i": 0..2, "label": "T20"}     set dart i of the turn to this field
    {"do": "dart", "label": "D16"}                   add a dart by its field
    {"do": "setup", "mode": key}                     open the options screen of a mode
    {"do": "start", "mode": key, "options": {...}, "players": [names]}   start a mode
    {"do": "players", "players": [names]}            change the saved player list (menu)
    {"do": "add_player", "name": "Anna"}             save a new name for good
    {"do": "mute"}                                   sound on / off
    {"do": "sound", "settings": {...}}               change caller / sound settings (sound.clean_settings)
    {"do": "say", "parts": ["140"]} {"do": "effect", "name": "hit"}    test sounds (played on the PC)
    {"do": "voices"}                                 load the list of all voices
    {"do": "make_voice", "voice": id, "engine": "edge"|"sapi"}         make a voice pack
    {"do": "settings", "sources": [..], "web": bool, "web_port": int}  cameras + web view
    {"do": "delete_game", "id": N}                   delete a game from history.db

    GET  /api/stats?player=NAME&scope=KEY&mode=KEY   statistics of history.db (history.py); without a
                               player: {"players": [...], "games": [...]}, with one: player_stats()
                               plus "heat": a session id for /heatmap.png and /session
    GET  /api/game?id=N        one saved game (+ "heat" session id)

State: the window publishes whatever it wants with publish(state); build_state() makes the shared
shape for the screens "menu" / "setup" / "game" / "summary" (see its docstring).

The server only reads the snapshot the window publishes and puts actions into the window's
event queue, so the game itself is only ever changed by the window's own thread. publish() is
cheap: it only stores the dict and wakes the waiting clients; JSON is made once per version in
the HTTP threads, heatmap PNGs once per (session, player, size, number of darts).
"""
import json
import mimetypes
import os
import socket
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import board

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
SIMPLE_ACTIONS = ("undo", "miss", "next", "menu", "rematch", "check", "mute", "voices")
STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8",
                ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".ico": "image/x-icon",
                ".json": "application/json", ".woff2": "font/woff2", ".woff": "font/woff",
                ".webmanifest": "application/manifest+json", ".txt": "text/plain; charset=utf-8"}


def build_state(screen, mode=None, players=None, session=None, selected=None, status=None,
                faded=None, setup=None, extra=None):
    """
    The JSON the web page (and anything else) gets - one shape for every screen:
        {"screen": "menu" | "setup" | "game" | "summary",
         "players": [names],                         the player list of the menu
         "modes": modes.catalog(),                   (menu / setup) every mode with its options
         "setup": {"mode": key, "info": {...}, "options": {...}}   (setup) the chosen mode
         "game": mode.state(),                       (game / summary) see modes.Mode.state()
         "selected": i | None,                       dart of the turn selected for a correction
         "faded": [{"x","y","label"}],               darts of earlier turns still in the board
         "status": {"text", "color"} | None,
         "session": ID | None,                       for /heatmap.png and /session
         "summary": {"players": {name: stats}, "heatmap": {name: url, "": url of all darts}}  (summary)
         ...extra}
    """
    import modes
    s = {"screen": screen, "players": list(players or (mode.names if mode is not None else [])),
         "selected": selected, "status": status, "session": session, "faded": faded or []}
    if screen in ("menu", "setup"):
        s["modes"] = _catalog(modes)
    if setup is not None:
        s["setup"] = setup
    if mode is not None:
        s["game"] = mode.state()
    if screen == "summary" and mode is not None:
        sid = session or ""
        q = f"/heatmap.png?session={sid}"
        s["summary"] = {"players": mode.summary(),
                        "heatmap": {"": q, **{p.name: q + "&player=" + _urlq(p.name) for p in mode.players}}}
    if extra:
        s.update(extra)
    return s


_catalog_cache = []


def _catalog(modes):
    if not _catalog_cache:
        _catalog_cache.append(modes.catalog())
    return _catalog_cache[0]


def _urlq(text):
    from urllib.parse import quote
    return quote(str(text), safe="")


def clean_action(act):
    """Check an action from the browser; returns the cleaned dict or raises ValueError."""
    if not isinstance(act, dict):
        raise ValueError("action must be an object")
    do = act.get("do")
    if do in SIMPLE_ACTIONS:
        return {"do": do}
    if do == "select":
        return {"do": do, "i": _index(act.get("i"))}
    if do == "board":
        x, y = float(act["x"]), float(act["y"])
        if not (abs(x) <= 1.5 and abs(y) <= 1.5):
            raise ValueError("x / y outside the board")
        return {"do": do, "x": x, "y": y}
    if do in ("correct", "dart"):
        label = board.hit_from_label(str(act.get("label", ""))).label      # raises ValueError
        out = {"do": do, "label": label}
        if do == "correct":
            out["i"] = _index(act.get("i"))
        return out
    if do in ("setup", "start"):
        import modes
        key = act.get("mode")
        if key not in modes.MODES:
            raise ValueError(f"unknown mode {key!r}")
        out = {"do": do, "mode": key}
        if do == "start":
            opts = act.get("options") or {}
            if not isinstance(opts, dict):
                raise ValueError("options must be an object")
            out["options"] = modes.MODES[key].parse_options(opts)
            if act.get("players") is not None:
                out["players"] = _names(act["players"])
        return out
    if do == "players":
        return {"do": do, "players": _names(act.get("players"), 500)}
    if do == "add_player":
        name = " ".join(str(act.get("name", "")).split())[:24]
        if not name:
            raise ValueError("no name")
        return {"do": do, "name": name}
    if do in ("sound", "say", "effect"):
        import sound
        if do == "sound":
            return {"do": do, "settings": sound.clean_settings(act.get("settings"))}
        if do == "say":
            return {"do": do, "parts": sound.clean_parts(act.get("parts"))}
        name = str(act.get("name", ""))
        if name not in sound.EFFECTS:
            raise ValueError("unknown effect")
        return {"do": do, "name": name}
    if do == "make_voice":
        voice, engine = str(act.get("voice", "")).strip(), act.get("engine")
        if engine not in ("edge", "sapi") or not 0 < len(voice) <= 80 or any(c in voice for c in "'\"\\/;`$"):
            raise ValueError("bad voice")
        return {"do": do, "voice": voice, "engine": engine}
    if do == "settings":
        src = act.get("sources")
        if not isinstance(src, list) or not 0 < len(src) <= 4:
            raise ValueError("1 to 4 cameras")
        sources = [str(x).strip()[:300] for x in src if str(x).strip()]
        if not sources or len(set(sources)) != len(sources):
            raise ValueError("cameras must be given and different")
        port = int(act.get("web_port", 8000))
        if not 1024 <= port <= 65535:
            raise ValueError("the port must be 1024..65535")
        return {"do": do, "sources": sources, "web": bool(act.get("web", True)), "web_port": port}
    if do == "delete_game":
        return {"do": do, "id": int(act["id"])}
    if do == "developer":
        return {"do": do, "on": bool(act.get("on"))}
    raise ValueError("unknown action")


def _index(i):
    i = int(i)
    if not 0 <= i <= 2:
        raise ValueError("dart index must be 0..2")
    return i


def _names(names, cap=8):
    if not isinstance(names, list):
        raise ValueError("players must be a list")
    out = [" ".join(str(n).split())[:24] for n in names if str(n).strip()][:cap]
    if not out:
        raise ValueError("no player names")
    return out


def _json_default(o):
    """numpy numbers / arrays and other odd values in a state."""
    if hasattr(o, "tolist"):
        return o.tolist()
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


def lan_address():
    """This PC's address in the local network (no packet is sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


class WebView:
    def __init__(self, actions, port=8000, web_dir=WEB_DIR):
        self.actions = actions               # queue: ("web", {...}) goes to the window
        self.port = port
        self.web_dir = web_dir
        self._cond = threading.Condition()
        self._state = {"version": 0, "game": None, "rings": board.RINGS, "sectors": board.SECTORS}
        self._raw = None                     # the last published dict without the added keys
        self._json = None                    # JSON of _state (made on demand, once per version)
        self._sessions = OrderedDict()       # session id -> list of throws (for heatmaps / stats)
        self._png = OrderedDict()            # (session, player, size, board, marks, n) -> PNG bytes
        self._files = {}                     # path -> (mtime, bytes) of web/ files
        self._session_ver = {}               # session id -> version of its throws (set_throws counter)
        self._set_n = 0
        self.server = None
        self.error = None
        self.history = None                  # history.History (thread-safe) for /api/stats, /api/game

    # ------------------------------------------------------------------ called by the window
    def publish(self, state):
        """Cheap (Tk thread): stores the dict and wakes the waiting clients. An unchanged state
        does not make a new version. Do not change the dict after publishing it."""
        with self._cond:
            try:
                same = state == self._raw
            except (ValueError, TypeError):        # numpy arrays in the state cannot be compared
                same = False
            if same is True:
                return
            self._raw = dict(state)
            state["version"] = self._state.get("version", 0) + 1
            state["rings"] = board.RINGS
            state["sectors"] = board.SECTORS
            self._state, self._json = state, None
            self._cond.notify_all()

    def set_throws(self, session, throws):
        """The darts of a (training) session for /heatmap.png and /session: modes.Mode.throws().
        Call it when a session ends (or after darts, it is cheap: PNGs are only made on request)."""
        session = str(session)
        with self._cond:
            self._sessions[session] = [dict(t) for t in throws]
            self._sessions.move_to_end(session)
            self._set_n += 1                       # a correction with the same number of darts: new PNG
            self._session_ver[session] = self._set_n
            while len(self._sessions) > 20:
                self._session_ver.pop(self._sessions.popitem(last=False)[0], None)

    @property
    def version(self):
        return self._state.get("version", 0)

    def snapshot(self):
        with self._cond:
            if self._json is None:
                self._json = json.dumps(self._state, default=_json_default)
            return self._json

    def wait_snapshot(self, since, timeout):
        """Long poll: the snapshot as soon as its version is > since (or after timeout)."""
        end = time.time() + timeout
        with self._cond:
            while self._state.get("version", 0) <= since:
                left = end - time.time()
                if left <= 0:
                    break
                self._cond.wait(left)
        return self.snapshot()

    def heatmap_png(self, session, player=None, size=600, with_board=False, marks=True):
        """Cached PNG of a session's heatmap, or None for an unknown session."""
        import stats
        with self._cond:
            throws = self._sessions.get(str(session))
            ver = self._session_ver.get(str(session))
        if throws is None:
            return None
        if player:
            throws = [t for t in throws if t.get("player") == player]
        key = (str(session), player or "", size, bool(with_board), bool(marks), ver)
        with self._cond:
            png = self._png.get(key)
        if png is None:
            png = stats.heatmap_png(throws, size, with_board=with_board, marks=marks)
            with self._cond:
                self._png[key] = png
                while len(self._png) > 24:
                    self._png.popitem(last=False)
        return png

    def session_stats(self, session):
        import stats
        with self._cond:
            throws = self._sessions.get(str(session))
        if throws is None:
            return None
        names = list(OrderedDict.fromkeys(t.get("player") for t in throws))
        def both(ts):
            return {**stats.session_stats(ts), **stats.extra_stats(ts)}
        return {"session": str(session), "count": len(throws),
                "players": {n: both([t for t in throws if t.get("player") == n]) for n in names},
                "all": both(throws)}

    # ------------------------------------------------------------------ history.db (read only)
    def api_stats(self, player=None, scope="all", mode=None):
        import history
        db = self.history
        if db is None:
            raise LookupError("no game database")
        scope = scope if scope in history.SCOPES else "all"
        out = {"scopes": [[k, v[0]] for k, v in history.SCOPES.items()], "scope": scope, "mode": mode,
               "player": player, "names": [p["name"] for p in db.players()], "total": len(db.games())}
        if player and player not in out["names"]:
            player = out["player"] = None
        out["modes"] = db.modes_played(player)
        if player is None:
            rows = db.leaderboard(scope=scope, mode=mode or None)
            for r in rows:
                r.pop("recent", None)
                r.pop("throws", None)
            out["players"] = rows
            out["games"] = db.games(mode=mode or None, scope=scope, limit=100)
        else:
            st = db.player_stats(player, mode=mode or None, scope=scope)
            throws = st.pop("throws")
            st["recent"] = st["recent"][:100]
            if throws:
                sid = f"dbp:{player}:{scope}:{mode or ''}"
                self.set_throws(sid, throws)
                st["heat"] = sid
            out["stats"] = st
        for g in out.get("games", []) + (out.get("stats") or {}).get("recent", []):
            g.pop("state", None)
        return out

    def api_game(self, gid):
        db = self.history
        if db is None:
            raise LookupError("no game database")
        g = db.game(int(gid))
        if g is None:
            raise LookupError("no such game")
        g.pop("state", None)
        import stats
        g["heat"] = f"db{g['id']}"
        throws = g.pop("throws")
        self.set_throws(g["heat"], throws)
        start = (g.get("options") or {}).get("start") if g.get("mode") == "x01" else None
        g["rounds"] = stats.build_rounds(throws, g.pop("visits", None), start if isinstance(start, int) else None)
        return g

    def static_file(self, rel):
        """(bytes, content type) of a file in web/ or None. Never leaves the web folder."""
        if not self.web_dir or not os.path.isdir(self.web_dir):
            return None
        root = os.path.realpath(self.web_dir)
        path = os.path.realpath(os.path.join(root, rel.lstrip("/\\")))
        if not path.startswith(root + os.sep) or not os.path.isfile(path):
            return None
        ext = os.path.splitext(path)[1].lower()
        ctype = STATIC_TYPES.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"
        mtime = os.path.getmtime(path)
        hit = self._files.get(path)
        if hit is None or hit[0] != mtime:
            with open(path, "rb") as f:
                hit = (mtime, f.read())
            self._files[path] = hit
        return hit[1], ctype

    @property
    def url(self):
        return f"http://{lan_address()}:{self.port}"

    # ------------------------------------------------------------------ the server
    def start(self, host="0.0.0.0"):
        view = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"       # keep-alive: the phone does not reconnect for every request

            def log_message(self, *a):          # no console spam
                pass

            def _send(self, code, body, ctype, cache="no-store"):
                data = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", cache)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[-1] for k, v in parse_qs(u.query).items()}
                try:
                    if u.path in ("/", "/index.html"):
                        f = view.static_file("index.html")
                        self._send(200, f[0] if f else PAGE, "text/html; charset=utf-8")
                    elif u.path == "/state":
                        if "since" in q:
                            wait = max(0.0, min(float(q.get("wait", 25)), 30.0))
                            body = view.wait_snapshot(int(q["since"]), wait)
                        else:
                            body = view.snapshot()
                        self._send(200, body, "application/json")
                    elif u.path == "/events":
                        self._events()
                    elif u.path == "/modes":
                        import modes
                        self._send(200, json.dumps(_catalog(modes)), "application/json", "no-cache")
                    elif u.path == "/heatmap.png":
                        size = max(64, min(int(q.get("size", 600)), 1600))
                        png = view.heatmap_png(q.get("session", ""), q.get("player") or None, size,
                                               q.get("board", "0") in ("1", "true"),
                                               q.get("marks", "1") in ("1", "true"))
                        if png is None:
                            self._send(404, "unknown session", "text/plain")
                        else:
                            self._send(200, png, "image/png", "no-cache")
                    elif u.path in ("/api/stats", "/api/game"):
                        try:
                            data = view.api_stats(q.get("player") or None, q.get("scope", "all"),
                                                  q.get("mode") or None) if u.path == "/api/stats"                                 else view.api_game(q.get("id", ""))
                            self._send(200, json.dumps(data, default=_json_default), "application/json")
                        except LookupError as e:
                            self._send(404, json.dumps({"error": str(e)}), "application/json")
                    elif u.path == "/session":
                        s = view.session_stats(q.get("session", ""))
                        if s is None:
                            self._send(404, json.dumps({"error": "unknown session"}), "application/json")
                        else:
                            self._send(200, json.dumps(s, default=_json_default), "application/json")
                    else:
                        f = view.static_file(u.path)
                        if f is None:
                            self._send(404, "not found", "text/plain")
                        else:
                            self._send(200, f[0], f[1], "no-cache")
                except (ValueError, TypeError) as e:
                    self._send(400, json.dumps({"ok": False, "error": str(e)}), "application/json")
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def _events(self):
                """Server-Sent Events: every new version, a ping every 15 s (until the client goes)."""
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                since = -1
                try:
                    while True:
                        body = view.wait_snapshot(since, 15.0)
                        v = view.version
                        if v > since:
                            since = v
                            self.wfile.write(b"data: " + body.encode("utf-8") + b"\n\n")
                        else:
                            self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def do_POST(self):
                if urlparse(self.path).path != "/action":
                    self._send(404, "not found", "text/plain")
                    return
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 20000)
                    act = clean_action(json.loads(self.rfile.read(n) or b"{}"))
                    view.actions.put(("web", act))
                    self._send(200, '{"ok": true}', "application/json")
                except (ValueError, TypeError, KeyError) as e:
                    self._send(400, json.dumps({"ok": False, "error": str(e)}), "application/json")

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                # a phone that drops a long poll / SSE connection is normal - only real errors are printed
                if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
                    return
                super().handle_error(request, client_address)

        try:
            self.server = Server((host, self.port), Handler)
        except OSError as e:
            self.error = f"web view could not start on port {self.port}: {e}"
            return False
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, name="webview",
                         daemon=True).start()
        return True

    def stop(self):
        if self.server is not None:
            server, self.server = self.server, None
            with self._cond:
                self._cond.notify_all()

            def close():
                server.shutdown()
                server.server_close()            # free the port: the web view can start again on it
            th = threading.Thread(target=close, daemon=True)
            th.start()
            th.join(timeout=1.0)                 # serve_forever polls every 0.1 s: normally ~0.1 s


PAGE = "<!doctype html><meta charset=utf-8><title>Dart Scorer</title><p>The web/ folder is missing next to webview.py.</p>"


# ----------------------------------------------------------------------------
# Self test:  python webview.py   (starts a server on a free port on 127.0.0.1 only)
# ----------------------------------------------------------------------------
def _selftest():
    import queue
    import urllib.request
    import modes
    from board import hit_from_label as H

    q = queue.Queue()
    v = WebView(q, port=0)
    assert v.start(host="127.0.0.1"), v.error
    base = f"http://127.0.0.1:{v.server.server_address[1]}"

    def get(path, timeout=5):
        with urllib.request.urlopen(base + path, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type"), r.read()

    def post(obj):
        req = urllib.request.Request(base + "/action", json.dumps(obj).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        assert get("/")[0] == 200
        g = modes.create("target100", ["A", "B"], darts=6)
        for lab in ("T20", "20", "T20"):
            h = H(lab)
            h.x, h.y = 0.01, -0.6
            g.add(h)
        v.publish(build_state("game", g, session="s1"))
        s = json.loads(get("/state")[2])
        ver = s["version"]
        assert s["screen"] == "game" and s["game"]["mode"] == "target100" and s["rings"]
        v.publish(build_state("game", g, session="s1"))           # unchanged: no new version
        assert v.version == ver
        # long poll: answers when the next version comes
        threading.Timer(0.3, lambda: v.publish(build_state("summary", g, session="s1"))).start()
        t0 = time.time()
        s = json.loads(get(f"/state?since={ver}&wait=5")[2])
        dt = time.time() - t0
        assert s["version"] == ver + 1 and 0.2 < dt < 2.0 and s["screen"] == "summary", dt
        assert "A" in s["summary"]["heatmap"]
        t0 = time.time()
        get(f"/state?since={ver + 1}&wait=0.3")
        assert time.time() - t0 >= 0.25
        # heatmap + session
        try:
            get("/heatmap.png?session=s1")
            raise AssertionError("unknown session must be 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        v.set_throws("s1", g.throws())
        st, ct, png = get("/heatmap.png?session=s1&player=A&size=200")
        assert st == 200 and ct == "image/png" and png[:4] == b"\x89PNG"
        t0 = time.time()
        assert get("/heatmap.png?session=s1&player=A&size=200")[2] == png and time.time() - t0 < 0.5
        ss = json.loads(get("/session?session=s1")[2])
        assert ss["players"]["A"]["count"] == 3
        assert len(json.loads(get("/modes")[2])) == len(modes.MODES)
        # SSE: first event at once
        with urllib.request.urlopen(base + "/events", timeout=5) as r:
            line = r.readline()
            assert line.startswith(b"data: {"), line
        # actions
        assert post({"do": "undo"}) == 200 and q.get_nowait() == ("web", {"do": "undo"})
        assert post({"do": "start", "mode": "x01", "options": {"start": "301", "double_out": "false"},
                     "players": ["A", " ", "B"]}) == 200
        act = q.get_nowait()[1]
        assert act["options"]["start"] == 301 and act["options"]["double_out"] is False and act["players"] == ["A", "B"]
        assert post({"do": "correct", "i": 1, "label": "t20"}) == 200 and q.get_nowait()[1]["label"] == "T20"
        assert post({"do": "correct", "i": 7, "label": "T20"}) == 400
        assert post({"do": "start", "mode": "nope"}) == 400
        assert post({"do": "rm -rf"}) == 400
        try:
            get("/..%2Fwebview.py")
            raise AssertionError("path traversal")
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        v.stop()
    print("webview self test OK")


if __name__ == "__main__":
    _selftest()
