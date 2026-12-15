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
    PUT  /api/file/<pc>/<path>          body = the file (written atomically)
    GET  /api/file/<pc>/<path>          the file (restore)

Settings (environment, /etc/dartcam/server.env in the container):
    DARTCAM_TOKEN   the access key (required)
    DARTCAM_DATA    data folder           (default /opt/dartcam/data)
    DARTCAM_PORT    port                  (default 8765)

    python3 dartcam_server.py           run (systemd: dartcam.service)
"""
import json
import os
import re
import shutil
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

VERSION = "1"
TOKEN = os.environ.get("DARTCAM_TOKEN", "").strip()
DATA = os.path.abspath(os.environ.get("DARTCAM_DATA", "/opt/dartcam/data"))
PORT = int(os.environ.get("DARTCAM_PORT", "8765"))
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
    print(f"DartCam server {VERSION}: port {PORT}, data in {DATA}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
