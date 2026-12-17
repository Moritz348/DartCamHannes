#!/usr/bin/env python3
"""
dartcam_server.py - the DartCam storage server (runs in the Proxmox container, Python standard library only).

Every PC that plays sends its data here (cloudsync.py in the game):
    <DATA>/<pc>/history.db                     all games of that PC (newest copy)
    <DATA>/<pc>/versions/history-YYYY-MM-DD.db one copy per day (older states, in case of a mistake)
    <DATA>/<pc>/throwlog/...                   the photos (throwlog/, throwlog/cam2, reports, ...)

Web page: http://<server>:8765/ (log in once with the access key; a cookie keeps it) - status, the PCs,
storage, "Check GitHub now", the statistics of all PCs, problem reports, a backup of all games.
The page (proxmox/admin.html) and the statistics code (history.py) come from the game copy, so they are
always the newest version without restarting this program.

HTTP API (every request needs  Authorization: Bearer <token>, or the web page's cookie):
    GET  /api/status                    server, game copy, disk, every PC (last sync, version, games, photos)
    POST /api/refresh                   ask GitHub now (and update this program if it changed)
    GET  /api/stats[?scope=&mode=]      leaderboard + games of all PCs   GET /api/stats/player?name=..[&throws=1]
    GET  /api/stats/game?id=N           one game with every dart (phone app: rounds + heatmap)
    GET  /api/reports                   every problem report             GET /api/backup  all history.db as zip
    GET  /api/ping                      -> {"ok": true, "server": "dartcam", "version": .., "free_gb": ..}
    GET  /api/list/<pc>                 -> {"files": {"throwlog/x.jpg": size, ...}}
    GET  /api/pcs                       -> {"pcs": {pc: {"size", "mtime"}}} - PCs with a history.db
    PUT  /api/file/<pc>/<path>          body = the file (written atomically)
    GET  /api/file/<pc>/<path>          the file (restore)
    GET  /api/update[?refresh=1]        -> {"version": sha, "date", "message"} of the game version kept here
                                           (refresh=1: ask GitHub first, at most once a minute)
    GET  /api/update/zip                the game itself (zip of that commit) - updater.py installs it
    GET  /api/phone                     -> {"version", "date", "message", "files": {path: sha256}}: the phone app's
                                           web files (phone/www/ of that commit) - the phone app updates itself
    GET  /api/phone/file/<path>         one of those files
    GET  /api/app/apk                   the phone app to install (DartCam.apk) - the web page links it
    PUT  /api/app/apk                   upload a new DartCam.apk (phone/publish_apk.py on the PC)

Game updates: the server keeps a copy of the newest commit of the GitHub repo (checks every
DARTCAM_UPDATE_EVERY seconds and on refresh=1), so the PCs update from here; GitHub is only their fallback.

Settings (environment, /etc/dartcam/server.env in the container):
    DARTCAM_TOKEN   the access key (required)
    DARTCAM_DATA    data folder           (default /opt/dartcam/data)
    DARTCAM_PORT    port                  (default 8765)
    DARTCAM_REPO    GitHub repo of the game (default Moritz348/DartCamHannes)
    DARTCAM_UPDATE  folder for the game copy (default /opt/dartcam/update)
    DARTCAM_UPDATE_EVERY  seconds between two GitHub checks (default 1800)
    DARTCAM_SELF_UPDATE   1 (default): this program updates itself from the game copy (proxmox/dartcam_server.py
                          in it): the new file must compile, the old one is kept as dartcam_server.py.bak, then
                          the program exits and systemd starts the new one. 0 = never.

    python3 dartcam_server.py           run (systemd: dartcam.service)
"""
import hashlib
import hmac
import http.cookies
import importlib.util
import io
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "8"
TOKEN = os.environ.get("DARTCAM_TOKEN", "").strip()
DATA = os.path.abspath(os.environ.get("DARTCAM_DATA", "/opt/dartcam/data"))
PORT = int(os.environ.get("DARTCAM_PORT", "8765"))
REPO = os.environ.get("DARTCAM_REPO", "Moritz348/DartCamHannes").strip()
UPDATE_DIR = os.path.abspath(os.environ.get("DARTCAM_UPDATE", "/opt/dartcam/update"))
UPDATE_EVERY = int(os.environ.get("DARTCAM_UPDATE_EVERY", "1800"))
SELF_UPDATE = os.environ.get("DARTCAM_SELF_UPDATE", "1").strip() != "0"
STARTED = time.time()
UA = {"User-Agent": "dartcam-server", "Accept": "application/vnd.github+json"}


class Mirror:
    """The newest game version from GitHub, kept in UPDATE_DIR (info.json + game.zip)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.last_try = 0.0
        self.error = None

    def info(self):
        try:
            with open(os.path.join(UPDATE_DIR, "info.json"), "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def refresh(self, min_age=60):
        """Ask GitHub for the newest commit and download it if it is new. True = a new version came.
        Never raises."""
        with self.lock:
            if time.time() - self.last_try < min_age:
                return False
            self.last_try = time.time()
            try:
                req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/commits/main", headers=UA)
                with urllib.request.urlopen(req, timeout=20) as r:
                    data = json.loads(r.read())
                sha = data["sha"]
                cur = self.info()
                if cur and cur.get("version") == sha and os.path.exists(os.path.join(UPDATE_DIR, "game.zip")):
                    self.error = None
                    return False
                os.makedirs(UPDATE_DIR, exist_ok=True)
                part = os.path.join(UPDATE_DIR, "game.zip.part")
                req = urllib.request.Request(f"https://codeload.github.com/{REPO}/zip/{sha}", headers=UA)
                with urllib.request.urlopen(req, timeout=300) as r, open(part, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                os.replace(part, os.path.join(UPDATE_DIR, "game.zip"))
                c = data.get("commit", {})
                stamp = (c.get("committer") or {}).get("date", "")
                info = {"version": sha, "date": stamp[:10], "time": stamp,
                        "message": ((c.get("message") or "").strip().splitlines() or [""])[0],
                        "fetched": time.strftime("%Y-%m-%d %H:%M:%S")}
                with open(os.path.join(UPDATE_DIR, "info.json"), "w", encoding="utf-8") as f:
                    json.dump(info, f)
                self.error = None
                print(f"game version {sha[:7]} downloaded from GitHub", flush=True)
                return True
            except Exception as e:             # no internet, GitHub limit, ... - keep the old copy
                self.error = str(e)
                print(f"GitHub check failed: {e}", flush=True)
                return False

    def loop(self):
        while True:
            self.refresh(min_age=0)
            if self.error is None:               # only a copy that IS the newest version (no downgrade)
                self_update()
            time.sleep(UPDATE_EVERY)


def self_update():
    """Install proxmox/dartcam_server.py of the game copy over this program when it differs, then exit
    (systemd: Restart=always starts the new one). Never raises."""
    if not SELF_UPDATE:
        return
    me = os.path.abspath(__file__)
    try:
        with zipfile.ZipFile(os.path.join(UPDATE_DIR, "game.zip")) as z:
            names = [n for n in z.namelist() if n.endswith("/proxmox/dartcam_server.py") and n.count("/") == 2]
            if not names:
                return
            new = z.read(names[0])
        with open(me, "rb") as f:
            if f.read() == new:
                return
        compile(new, me, "exec")                 # a broken file is never installed
        with open(me + ".new", "wb") as f:
            f.write(new)
        shutil.copyfile(me, me + ".bak")
        os.replace(me + ".new", me)
    except Exception as e:
        print(f"self update failed: {e}", flush=True)
        return
    info = MIRROR.info() or {}
    print(f"server program updated to {str(info.get('version'))[:7]} - restarting "
          f"(old one: {me}.bak)", flush=True)
    os._exit(0)


MIRROR = Mirror()
MAX_BODY = 200 * 1024 * 1024            # one file at most 200 MB
PC_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PART_RE = re.compile(r"^[A-Za-z0-9 _.,()+=@#-]{1,128}$")


def safe_path(pc, rel):
    """<DATA>/<pc>/<rel> or None when pc / rel are not plain names (no .., no absolute paths)."""
    if not PC_RE.match(pc or "") or pc in (".", ".."):
        return None
    parts = [p for p in (rel or "").split("/") if p]
    if not parts or any(p in (".", "..") or not PART_RE.match(p) for p in parts):
        return None
    root = os.path.join(DATA, pc)
    path = os.path.abspath(os.path.join(root, *parts))
    return path if path.startswith(root + os.sep) else None


# ----------------------------------------------------------------------------- files from the game copy
def game_file(rel):
    """A file of the game copy (game.zip from GitHub), e.g. "history.py" or "proxmox/admin.html", as bytes.
    A file next to this program wins (the developer's copy runs from the repo). None = not there."""
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.path.basename(rel))
    if rel.startswith("proxmox/") and os.path.isfile(here):
        with open(here, "rb") as f:
            return f.read()
    try:
        with zipfile.ZipFile(os.path.join(UPDATE_DIR, "game.zip")) as z:
            for n in z.namelist():
                if n.count("/") == rel.count("/") + 1 and n.split("/", 1)[1] == rel:
                    return z.read(n)
    except (OSError, zipfile.BadZipFile):
        pass
    return None


# ----------------------------------------------------------------------------- the phone app's files
_PHONE = {"key": None, "files": {}}
_PHONE_LOCK = threading.Lock()


def phone_files():
    """{path: bytes} of phone/www/ in the game copy (cached until game.zip changes). {} = none."""
    path = os.path.join(UPDATE_DIR, "game.zip")
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (st.st_size, st.st_mtime_ns)
    with _PHONE_LOCK:
        if _PHONE["key"] != key:
            files = {}
            try:
                with zipfile.ZipFile(path) as z:
                    for n in z.namelist():
                        parts = n.split("/")
                        if len(parts) > 3 and parts[1:3] == ["phone", "www"] and not n.endswith("/"):
                            files["/".join(parts[3:])] = z.read(n)
            except (OSError, zipfile.BadZipFile):
                files = {}
            _PHONE["key"], _PHONE["files"] = key, files
        return _PHONE["files"]


# ----------------------------------------------------------------------------- the phone app to install
def app_paths():
    return os.path.join(DATA, "DartCam.apk"), os.path.join(DATA, "DartCam.apk.json")


def app_info():
    """{"size", "uploaded", "version", "sha256"} of the uploaded DartCam.apk, or None."""
    apk, meta = app_paths()
    if not os.path.isfile(apk):
        return None
    try:
        with open(meta, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        info = {}
    info["size"] = os.path.getsize(apk)
    info.setdefault("uploaded", os.path.getmtime(apk))
    return info


# ----------------------------------------------------------------------------- the PCs
SEEN = {}                        # pc -> {"version", "seen", "addr"} (also in <DATA>/<pc>/client.json)
SEEN_LOCK = threading.Lock()


def note_client(handler):
    """Remember which PC talked to us, when, and which game version it runs (headers from cloudsync.py)."""
    pc = handler.headers.get("X-DartCam-PC", "")
    if not PC_RE.match(pc or "") or pc in (".", ".."):
        return
    info = {"version": handler.headers.get("X-DartCam-Version", "")[:64], "seen": time.time(),
            "addr": handler.client_address[0]}
    with SEEN_LOCK:
        old = SEEN.get(pc) or {}
        SEEN[pc] = info
        if old.get("version") == info["version"] and info["seen"] - old.get("written", 0) < 60:
            info["written"] = old.get("written", 0)
            return
        info["written"] = info["seen"]
    try:
        os.makedirs(os.path.join(DATA, pc), exist_ok=True)
        with open(os.path.join(DATA, pc, "client.json"), "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in info.items() if k != "written"}, f)
    except OSError:
        pass


def pc_names():
    try:
        return sorted(n for n in os.listdir(DATA) if PC_RE.match(n) and os.path.isdir(os.path.join(DATA, n)))
    except OSError:
        return []


def pc_summary(pc):
    root = os.path.join(DATA, pc)
    out = {"name": pc, "photos": 0, "photo_bytes": 0, "reports": 0, "bytes": 0, "last_upload": None,
           "db_bytes": None, "games": None, "version": None, "seen": None, "addr": None}
    reports = set()
    for dirpath, _, names in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        for n in names:
            try:
                st = os.stat(os.path.join(dirpath, n))
            except OSError:
                continue
            out["bytes"] += st.st_size
            if n == "client.json" or n.endswith(".part"):
                continue
            out["last_upload"] = max(out["last_upload"] or 0, st.st_mtime)
            if rel_dir.startswith("throwlog/reports/"):
                reports.add(rel_dir.split("/")[2])
            elif rel_dir == "throwlog" or rel_dir.startswith("throwlog/"):
                out["photos"] += 1
                out["photo_bytes"] += st.st_size
    out["reports"] = len(reports)
    db = os.path.join(root, "history.db")
    if os.path.isfile(db):
        out["db_bytes"] = os.path.getsize(db)
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(games)")}
                out["games"] = con.execute("SELECT COUNT(*) FROM games" +
                                           (" WHERE origin IS NULL" if "origin" in cols else "")).fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            pass
    c = SEEN.get(pc)
    if c is None:
        try:
            with open(os.path.join(root, "client.json"), "r", encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError):
            c = {}
    out.update(version=c.get("version") or None, seen=c.get("seen"), addr=c.get("addr"))
    return out


_STATUS = {"at": 0, "pcs": []}


def status():
    if time.time() - _STATUS["at"] > 15:                # walking the photo folders: at most every 15 s
        _STATUS.update(at=time.time(), pcs=[pc_summary(p) for p in pc_names()])
    du = shutil.disk_usage(DATA)
    info = MIRROR.info() or {}
    return {"server": {"version": VERSION, "started": STARTED, "now": time.time(), "repo": REPO,
                       "self_update": SELF_UPDATE, "update_pending": server_update_available()},
            "game": {"version": info.get("version"), "date": info.get("date"), "time": info.get("time"),
                     "message": info.get("message"), "fetched": info.get("fetched"),
                     "last_check": MIRROR.last_try or None, "error": MIRROR.error},
            "disk": {"total": du.total, "used": du.used, "free": du.free,
                     "data": sum(p["bytes"] for p in _STATUS["pcs"])},
            "pcs": _STATUS["pcs"], "app": app_info()}


def reports():
    """Every problem report of every PC, newest first: [{pc, stamp, note, files}]."""
    out = []
    for pc in pc_names():
        base = os.path.join(DATA, pc, "throwlog", "reports")
        try:
            stamps = os.listdir(base)
        except OSError:
            continue
        for stamp in stamps:
            folder = os.path.join(base, stamp)
            if not os.path.isdir(folder):
                continue
            files = sorted(n for n in os.listdir(folder) if not n.endswith(".part"))
            note = ""
            try:
                with open(os.path.join(folder, "report.txt"), "r", encoding="utf-8", errors="replace") as f:
                    for line in [next(f, "") for _ in range(8)]:
                        if line.startswith("Note:"):
                            note = line[5:].strip()
                            break
            except OSError:
                pass
            out.append({"pc": pc, "stamp": stamp, "note": note, "files": files})
    return sorted(out, key=lambda r: r["stamp"], reverse=True)


def backup_zip():
    """All games databases (history.db of every PC) as one zip."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for pc in pc_names():
            db = os.path.join(DATA, pc, "history.db")
            if os.path.isfile(db):
                z.write(db, f"{pc}/history.db")
    return buf.getvalue()


# ----------------------------------------------------------------------------- statistics of all PCs
class Stats:
    """The games of all PCs in one database (<UPDATE>/combined.db), read with the game's own history.py
    (from the game copy, so the numbers are the same as in the game)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.mod = None
        self.code = None
        self.db = None
        self.seen = {}

    def _module(self):
        code = game_file("history.py")
        if code is None:
            raise RuntimeError("no game copy yet - the server has not reached GitHub")
        if code != self.code:                       # new history.py: load it and build the database again
            lib = os.path.join(UPDATE_DIR, "lib")
            os.makedirs(lib, exist_ok=True)
            path = os.path.join(lib, "dc_history.py")
            with open(path, "wb") as f:
                f.write(code)
            spec = importlib.util.spec_from_file_location("dc_history", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if self.db is not None:
                self.db.close()
            combined = os.path.join(UPDATE_DIR, "combined.db")
            for f in (combined, combined + "-journal"):
                if os.path.exists(f):
                    os.remove(f)
            self.mod, self.code, self.db, self.seen = mod, code, mod.History(combined), {}
        return self.mod

    def get(self):
        """(history module, History with every PC's games) - brought up to date first."""
        with self.lock:
            mod = self._module()
            pcs = {}
            for pc in pc_names():
                db = os.path.join(DATA, pc, "history.db")
                if os.path.isfile(db):
                    st = os.stat(db)
                    pcs[pc] = (st.st_size, st.st_mtime_ns)
            for pc in set(self.seen) - set(pcs):          # a PC folder that is gone
                with self.db.lock, self.db.con:
                    self.db.con.execute("DELETE FROM games WHERE origin = ?", (pc,))
                self.seen.pop(pc)
            for pc, key in pcs.items():
                if self.seen.get(pc) != key:
                    self.db.import_remote(os.path.join(DATA, pc, "history.db"), pc, "(server)")
                    self.seen[pc] = key
            return mod, self.db


STATS = Stats()


def _lean_game(g):
    g = dict(g)
    g.pop("state", None)
    g.pop("options", None)
    g["players"] = [{k: p.get(k) for k in ("name", "won", "main", "darts")} for p in g.get("players", [])]
    return g


def stats_overview(scope, mode):
    mod, db = STATS.get()
    board = []
    for s in db.leaderboard(scope=scope, mode=mode or None):
        s = {k: v for k, v in s.items() if k not in ("recent", "throws", "trend")}
        board.append(s)
    return {"scopes": [[k, v[0]] for k, v in mod.SCOPES.items()],
            "modes": [list(m) for m in db.modes_played()],
            "leaderboard": board, "total": len(db.games()),
            "games": [_lean_game(g) for g in db.games(mode=mode or None, scope=scope, limit=40)]}


def _r4(v):
    return None if v is None else round(float(v), 4)


def stats_player(name, scope, mode, throws=False):
    """throws=True: also "throws": [[x, y, label], ...] of every dart (x/y None when typed in) - heatmap."""
    _, db = STATS.get()
    s = db.player_stats(name, mode=mode or None, scope=scope, with_throws=throws)
    s["recent"] = [_lean_game(g) for g in (s.get("recent") or [])[:15]]
    if throws:
        s["throws"] = [[_r4(t.get("x")), _r4(t.get("y")), t.get("label")] for t in s.get("throws") or []]
    return s


def stats_game(gid):
    """One game of the combined statistics with its darts and visits, or None."""
    _, db = STATS.get()
    g = db.game(gid)
    if g is None:
        return None
    g.pop("state", None)
    g["throws"] = [{"pi": t["pi"], "x": _r4(t["x"]), "y": _r4(t["y"]), "label": t["label"], "points": t["points"],
                    "turn": t["turn"], "leg": t["leg"], "target": t["target"], "hit": t["hit"]} for t in g["throws"]]
    g["visits"] = [{k: v[k] for k in ("position", "leg", "n", "points", "darts", "bust", "finish")} for v in g["visits"]]
    return g


# ----------------------------------------------------------------------------- HTTP
LOGIN_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>DartCam server</title>
<style>body{background:#111318;color:#eef1f5;font:16px system-ui,sans-serif;display:flex;min-height:100vh;
align-items:center;justify-content:center;margin:0}form{background:#181b21;padding:28px;border-radius:16px;
width:min(360px,90vw)}h1{font-size:20px;margin:0 0 6px}p{color:#8b93a1;font-size:14px;margin:0 0 16px}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #2f3540;
background:#21252c;color:#eef1f5;font-size:16px}button{margin-top:12px;width:100%;padding:12px;border:0;
border-radius:10px;background:#4caf50;color:#fff;font-size:16px;font-weight:600}.err{color:#ef5350}</style>
</head><body><form method="post" action="/login"><h1>🎯 DartCam server</h1>
<p>Log in with the access key (DartCam: Settings → Server).</p>%ERR%
<input type="password" name="key" placeholder="Access key" autofocus>
<button>Log in</button></form></body></html>"""


def server_update_available():
    """The game copy has another dartcam_server.py than the one running."""
    new = None
    try:
        with zipfile.ZipFile(os.path.join(UPDATE_DIR, "game.zip")) as z:
            names = [n for n in z.namelist() if n.endswith("/proxmox/dartcam_server.py") and n.count("/") == 2]
            new = z.read(names[0]) if names else None
        with open(os.path.abspath(__file__), "rb") as f:
            return new is not None and f.read() != new
    except (OSError, zipfile.BadZipFile):
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "dartcam/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):            # one short line per request into the journal
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, obj=None, body=None, ctype="application/json", headers=()):
        data = body if body is not None else json.dumps(obj if obj is not None else {}, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        """Access key as 'Authorization: Bearer <key>' (the game) or as the cookie of the web page."""
        if not TOKEN:
            return False
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), TOKEN.encode()):
            return True
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        c = jar.get("dartcam")
        return c is not None and hmac.compare_digest(c.value.encode(), TOKEN.encode())

    def _auth(self):
        if self._authed():
            note_client(self)
            return True
        self._send(401, {"error": "wrong or missing access key"})
        return False

    def _route(self):
        parts = [unquote(p) for p in urlparse(self.path).path.split("/") if p]
        if len(parts) < 2 or parts[0] != "api":
            return None, None, None
        return parts[1], (parts[2] if len(parts) > 2 else None), "/".join(parts[3:])

    def _query(self, key, default=""):
        return (parse_qs(urlparse(self.path).query).get(key) or [default])[0]

    def _page(self):
        path = urlparse(self.path).path
        if path == "/logout":
            return self._send(303, body=b"", ctype="text/plain", headers=[
                ("Location", "/"), ("Set-Cookie", "dartcam=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict")])
        if not self._authed():
            return self._send(200, body=LOGIN_PAGE.replace("%ERR%", "").encode(), ctype="text/html; charset=utf-8")
        html = game_file("proxmox/admin.html")
        if html is None:
            html = b"<h1>DartCam server</h1><p>The page comes with the game copy from GitHub - not there yet.</p>"
        return self._send(200, body=html, ctype="text/html; charset=utf-8")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/login":
            try:
                n = min(int(self.headers.get("Content-Length", "0")), 4096)
            except ValueError:
                n = 0
            key = (parse_qs(self.rfile.read(n).decode("utf-8", "replace")).get("key") or [""])[0].strip()
            if TOKEN and hmac.compare_digest(key.encode(), TOKEN.encode()):
                return self._send(303, body=b"", ctype="text/plain", headers=[
                    ("Location", "/"),
                    ("Set-Cookie", f"dartcam={TOKEN}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Strict")])
            time.sleep(1)                                # slows down guessing
            page = LOGIN_PAGE.replace("%ERR%", '<p class="err">Wrong access key.</p>')
            return self._send(200, body=page.encode(), ctype="text/html; charset=utf-8")
        if not self._auth():
            return
        what, _, _ = self._route()
        if what == "refresh":                          # web page: "Check GitHub now"
            new = MIRROR.refresh(min_age=0)
            restart = MIRROR.error is None and SELF_UPDATE and server_update_available()
            if restart:
                threading.Timer(3, self_update).start()     # after this answer has gone out
            return self._send(200, {"new": new, "error": MIRROR.error, "restart": restart,
                                    "game": MIRROR.info()})
        self._send(404, {"error": "unknown request"})

    def do_GET(self):
        if not urlparse(self.path).path.startswith("/api/"):
            return self._page()
        if not self._auth():
            return
        what, pc, rel = self._route()
        try:
            return self._api_get(what, pc, rel)
        except Exception as e:                          # a broken database etc.: an answer, not a dead request
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def _api_get(self, what, pc, rel):
        if what == "ping":
            free = shutil.disk_usage(DATA).free / 1e9
            return self._send(200, {"ok": True, "server": "dartcam", "version": VERSION, "free_gb": round(free, 1)})
        if what == "status":
            return self._send(200, status())
        if what == "reports":
            return self._send(200, {"reports": reports()})
        if what == "stats" and pc in (None, "overview"):
            return self._send(200, stats_overview(self._query("scope", "all"), self._query("mode")))
        if what == "stats" and pc == "player":
            return self._send(200, stats_player(self._query("name"), self._query("scope", "all"),
                                                self._query("mode"), self._query("throws") == "1"))
        if what == "stats" and pc == "game":
            try:
                g = stats_game(int(self._query("id", "-1")))
            except ValueError:
                g = None
            if g is None:
                return self._send(404, {"error": "no such game"})
            return self._send(200, g)
        if what == "backup":
            return self._send(200, body=backup_zip(), ctype="application/zip", headers=[
                ("Content-Disposition", f'attachment; filename="dartcam-games-{time.strftime("%Y%m%d")}.zip"')])
        if what == "list" and pc and PC_RE.match(pc):
            root = os.path.join(DATA, pc)
            files = {}
            for dirpath, _, names in os.walk(root):
                for n in names:
                    if n.endswith(".part") or n == "client.json":
                        continue
                    full = os.path.join(dirpath, n)
                    try:
                        files[os.path.relpath(full, root).replace(os.sep, "/")] = os.path.getsize(full)
                    except OSError:
                        pass
            return self._send(200, {"files": files})
        if what == "pcs":                        # every PC with a games database (shared statistics)
            pcs = {}
            for name in pc_names():
                db = os.path.join(DATA, name, "history.db")
                if os.path.isfile(db):
                    st = os.stat(db)
                    pcs[name] = {"size": st.st_size, "mtime": st.st_mtime_ns}
            return self._send(200, {"pcs": pcs})
        if what == "update" and pc is None:
            if self._query("refresh") == "1" and MIRROR.refresh():
                threading.Timer(5, self_update).start()     # after this answer has gone out
            info = MIRROR.info()
            if info is None:
                return self._send(404, {"error": "no game version here yet" +
                                        (f" (GitHub: {MIRROR.error})" if MIRROR.error else "")})
            return self._send(200, info)
        if what == "update" and pc == "zip":
            path = os.path.join(UPDATE_DIR, "game.zip")
            try:
                f = open(path, "rb")
            except OSError:
                return self._send(404, {"error": "no game version here yet"})
            with f:
                size = os.fstat(f.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                shutil.copyfileobj(f, self.wfile, 1 << 20)
            return
        if what == "app" and pc == "apk":
            apk = app_paths()[0]
            try:
                f = open(apk, "rb")
            except OSError:
                return self._send(404, {"error": "no phone app uploaded yet (phone/publish_apk.py on the PC)"})
            with f:
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                self.send_header("Content-Disposition", 'attachment; filename="DartCam.apk"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(f, self.wfile, 1 << 20)
            return
        if what == "phone" and pc is None:
            files, info = phone_files(), MIRROR.info()
            if not files or info is None:
                return self._send(404, {"error": "no phone app in the game copy yet"})
            return self._send(200, {"version": info.get("version"), "date": info.get("date"),
                                    "message": info.get("message"),
                                    "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}})
        if what == "phone" and pc == "file":
            data = phone_files().get(rel)
            if data is None:
                return self._send(404, {"error": "not found"})
            ctype = mimetypes.guess_type(rel)[0] or "application/octet-stream"
            return self._send(200, body=data, ctype=ctype)
        if what == "file":
            path = safe_path(pc, rel)
            if path is None:
                return self._send(400, {"error": "bad path"})
            if not os.path.isfile(path):
                return self._send(404, {"error": "not found"})
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            if ctype.startswith("text/"):
                ctype += "; charset=utf-8"
            with open(path, "rb") as f:
                return self._send(200, body=f.read(), ctype=ctype)
        self._send(404, {"error": "unknown request"})

    def _put_app(self):
        """PUT /api/app/apk: a new DartCam.apk (an APK is a zip: it must start with PK)."""
        try:
            size = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            size = -1
        if not 0 < size <= MAX_BODY:
            return self._send(413, {"error": "missing or too large Content-Length"})
        apk, meta = app_paths()
        part = apk + ".part"
        h, left = hashlib.sha256(), size
        with open(part, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                left -= len(chunk)
        with open(part, "rb") as f:
            magic = f.read(2)
        if left or magic != b"PK":
            os.remove(part)
            return self._send(400, {"error": "upload cut off" if left else "that is not an APK"})
        os.replace(part, apk)
        info = {"version": self.headers.get("X-DartCam-App-Version", "")[:64], "uploaded": time.time(),
                "sha256": h.hexdigest()}
        with open(meta, "w", encoding="utf-8") as f:
            json.dump(info, f)
        self._send(200, dict(info, ok=True, size=size))

    def do_PUT(self):
        if not self._auth():
            return
        what, pc, rel = self._route()
        if what == "app" and pc == "apk":
            return self._put_app()
        path = safe_path(pc, rel) if what == "file" else None
        if path is None:
            return self._send(400, {"error": "bad path"})
        try:
            size = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            size = -1
        if not 0 <= size <= MAX_BODY:
            return self._send(413, {"error": "missing or too large Content-Length"})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        part = path + ".part"
        left = size
        with open(part, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            os.remove(part)
            return self._send(400, {"error": "upload cut off"})
        os.replace(part, path)
        if rel == "history.db":                  # one copy per day of the games database
            vdir = os.path.join(DATA, pc, "versions")
            os.makedirs(vdir, exist_ok=True)
            shutil.copyfile(path, os.path.join(vdir, time.strftime("history-%Y-%m-%d.db")))
        self._send(200, {"ok": True, "size": size})


def main():
    if not TOKEN:
        sys.exit("DARTCAM_TOKEN is not set (see /etc/dartcam/server.env)")
    os.makedirs(DATA, exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"DartCam server {VERSION}: port {PORT}, data in {DATA}, game updates from github.com/{REPO}", flush=True)
    if UPDATE_EVERY > 0:
        threading.Thread(target=MIRROR.loop, name="mirror", daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
