#!/usr/bin/env python3
"""
dartcam_server.py - the DartCam storage server (runs in the Proxmox container, Python standard library only).

Every PC that plays sends its data here (cloudsync.py in the game):
    <DATA>/<pc>/history.db                     all games of that PC (newest copy)
    <DATA>/<pc>/versions/history-YYYY-MM-DD.db one copy per day (older states, in case of a mistake)
    <DATA>/<pc>/throwlog/...                   the photos (throwlog/, throwlog/cam2, reports, ...)

HTTP API (every request needs  Authorization: Bearer <token>):
    GET  /api/ping                      -> {"ok": true, "server": "dartcam", "version": .., "free_gb": ..}
    GET  /api/list/<pc>                 -> {"files": {"throwlog/x.jpg": size, ...}}
    GET  /api/pcs                       -> {"pcs": {pc: {"size", "mtime"}}} - PCs with a history.db
    PUT  /api/file/<pc>/<path>          body = the file (written atomically)
    GET  /api/file/<pc>/<path>          the file (restore)
    GET  /api/update[?refresh=1]        -> {"version": sha, "date", "message"} of the game version kept here
                                           (refresh=1: ask GitHub first, at most once a minute)
    GET  /api/update/zip                the game itself (zip of that commit) - updater.py installs it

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
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "4"
TOKEN = os.environ.get("DARTCAM_TOKEN", "").strip()
DATA = os.path.abspath(os.environ.get("DARTCAM_DATA", "/opt/dartcam/data"))
PORT = int(os.environ.get("DARTCAM_PORT", "8765"))
REPO = os.environ.get("DARTCAM_REPO", "Moritz348/DartCamHannes").strip()
UPDATE_DIR = os.path.abspath(os.environ.get("DARTCAM_UPDATE", "/opt/dartcam/update"))
UPDATE_EVERY = int(os.environ.get("DARTCAM_UPDATE_EVERY", "1800"))
SELF_UPDATE = os.environ.get("DARTCAM_SELF_UPDATE", "1").strip() != "0"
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


class Handler(BaseHTTPRequestHandler):
    server_version = "dartcam/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):            # one short line per request into the journal
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, obj=None, body=None, ctype="application/json"):
        data = body if body is not None else json.dumps(obj if obj is not None else {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self):
        if TOKEN and self.headers.get("Authorization", "") == "Bearer " + TOKEN:
            return True
        self._send(401, {"error": "wrong or missing access key"})
        return False

    def _route(self):
        parts = [unquote(p) for p in urlparse(self.path).path.split("/") if p]
        if len(parts) < 2 or parts[0] != "api":
            return None, None, None
        return parts[1], (parts[2] if len(parts) > 2 else None), "/".join(parts[3:])

    def do_GET(self):
        if not self._auth():
            return
        what, pc, rel = self._route()
        if what == "ping":
            free = shutil.disk_usage(DATA).free / 1e9
            return self._send(200, {"ok": True, "server": "dartcam", "version": VERSION, "free_gb": round(free, 1)})
        if what == "list" and pc and PC_RE.match(pc):
            root = os.path.join(DATA, pc)
            files = {}
            for dirpath, _, names in os.walk(root):
                for n in names:
                    if n.endswith(".part"):
                        continue
                    full = os.path.join(dirpath, n)
                    try:
                        files[os.path.relpath(full, root).replace(os.sep, "/")] = os.path.getsize(full)
                    except OSError:
                        pass
            return self._send(200, {"files": files})
        if what == "pcs":                        # every PC with a games database (shared statistics)
            pcs = {}
            for name in sorted(os.listdir(DATA)):
                db = os.path.join(DATA, name, "history.db")
                if PC_RE.match(name) and os.path.isfile(db):
                    st = os.stat(db)
                    pcs[name] = {"size": st.st_size, "mtime": st.st_mtime_ns}
            return self._send(200, {"pcs": pcs})
        if what == "update" and pc is None:
            if parse_qs(urlparse(self.path).query).get("refresh") == ["1"] and MIRROR.refresh():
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
        if what == "file":
            path = safe_path(pc, rel)
            if path is None:
                return self._send(400, {"error": "bad path"})
            if not os.path.isfile(path):
                return self._send(404, {"error": "not found"})
            with open(path, "rb") as f:
                return self._send(200, body=f.read(), ctype="application/octet-stream")
        self._send(404, {"error": "unknown request"})

    def do_PUT(self):
        if not self._auth():
            return
        what, pc, rel = self._route()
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
