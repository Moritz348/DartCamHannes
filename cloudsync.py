"""
cloudsync.py - sends the games (history.db) and the photos (throwlog/) to the DartCam storage server
on Proxmox (proxmox/dartcam_server.py, set up with proxmox/dartcam-lxc.sh).

Settings (settings.json, Settings → Server in the game):
    "server_url"    e.g. http://dartcam:8765 (Tailscale) - empty = no sync
    "server_token"  the access key the setup script printed
    "pc_name"       the folder of this PC on the server (default: the computer name)

What happens, in a background thread, every SYNC_EVERY seconds (and right away after sync_now()):
    history.db   a consistent copy (sqlite backup) goes up when it changed since the last upload
    throwlog/    every photo / report file the server does not have yet (or with another size)
Everything stays on this PC as well: the game works the same without the server.

    python cloudsync.py http://dartcam:8765 <token>     one sync from the terminal
"""
import hashlib
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(HERE, "history.db")
LOG_DIR = os.path.join(HERE, "throwlog")
SYNC_EVERY = 120          # seconds between two syncs
SETTLE = 15               # files younger than this (still being written) wait for the next round
SKIP_EXT = (".tmp", ".part")


class SyncError(Exception):
    pass


DEFAULT_PORT = 8765


def default_pc_name():
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in socket.gethostname())[:64] or "pc"


def addresses(text):
    """'dartcam, 192.168.0.50' -> ['http://dartcam:8765', 'http://192.168.0.50:8765'].
    Several addresses (Tailscale name / IP, the IP in the home network) separated by commas or spaces;
    http:// and the port 8765 are added when missing."""
    out = []
    for a in (text or "").replace(";", ",").replace(" ", ",").split(","):
        a = a.strip().rstrip("/")
        if not a:
            continue
        if "://" not in a:
            a = "http://" + a
        host = a.split("://", 1)[1]
        if ":" not in host.split("/")[0].rsplit("]", 1)[-1]:
            a = a.split("://", 1)[0] + "://" + host + f":{DEFAULT_PORT}"
        if a not in out:
            out.append(a)
    return out


class Client:
    """Talks to the server; with several addresses it uses the one that answers (the last good one first)."""
    _good = {}                               # addresses text -> the address that answered last

    def __init__(self, url, token, pc=None):
        self.key = (url or "").strip()
        self.urls = addresses(url)
        self.token = (token or "").strip()
        self.pc = (pc or "").strip() or default_pc_name()

    @property
    def url(self):
        return Client._good.get(self.key) or (self.urls[0] if self.urls else "")

    def _req(self, method, path, data=None, timeout=20, raw=False):
        if not self.urls:
            raise SyncError("no server address")
        first = self.url
        order = [first] + [u for u in self.urls if u != first]
        errors = []
        for i, base in enumerate(order):
            req = urllib.request.Request(base + path, data=data, method=method,
                                         headers={"Authorization": "Bearer " + self.token,
                                                  "Content-Type": "application/octet-stream"})
            try:
                # an address that does not answer quickly: try the next one (only the last one waits long)
                t = timeout if i == len(order) - 1 else min(timeout, 6)
                with urllib.request.urlopen(req, timeout=t) as r:
                    body = r.read()
                Client._good[self.key] = base
                return body if raw else json.loads(body or b"{}")
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise SyncError("wrong access key") from e
                try:
                    msg = json.loads(e.read()).get("error")
                except Exception:
                    msg = None
                raise SyncError(msg or f"server answered {e.code}") from e
            except (urllib.error.URLError, OSError) as e:
                errors.append(f"{base}: {getattr(e, 'reason', e)}")
            except ValueError as e:
                raise SyncError("that is not a DartCam server") from e
        raise SyncError("server not reachable (" + "; ".join(errors) + ")")

    def ping(self):
        r = self._req("GET", "/api/ping", timeout=8)
        if r.get("server") != "dartcam":
            raise SyncError("that is not a DartCam server")
        return r

    def listing(self):
        return self._req("GET", "/api/list/" + quote(self.pc)).get("files", {})

    def put(self, rel, data):
        return self._req("PUT", f"/api/file/{quote(self.pc)}/{quote(rel)}", data=data, timeout=120)

    def update_info(self, refresh=True):
        """The game version the server keeps ({"version", "date", "message"})."""
        return self._req("GET", "/api/update" + ("?refresh=1" if refresh else ""), timeout=40)

    def update_zip(self):
        return self._req("GET", "/api/update/zip", timeout=300, raw=True)


def db_snapshot(path=DB_FILE):
    """A consistent copy of history.db as bytes (sqlite backup: safe while the game writes)."""
    if not os.path.exists(path):
        return None
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(path)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def local_photos(root=LOG_DIR):
    """{"throwlog/<rel path>": (full path, size)} of the finished files in throwlog/."""
    out, now = {}, time.time()
    for dirpath, _, names in os.walk(root):
        for n in names:
            if n.endswith(SKIP_EXT):
                continue
            full = os.path.join(dirpath, n)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if now - st.st_mtime < SETTLE:
                continue
            rel = "throwlog/" + os.path.relpath(full, root).replace(os.sep, "/")
            out[rel] = (full, st.st_size)
    return out


class CloudSync:
    """The background sync. status() -> dict for the Settings screen; never raises."""

    def __init__(self, get_settings, log=None):
        self.get_settings = get_settings          # () -> settings dict (read again every round)
        self.log = log or (lambda text, level="info": None)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._db_hash = None
        self.state = {"enabled": False, "ok": None, "text": "not set up", "last": None, "uploaded": 0,
                      "busy": False}
        self._thread = threading.Thread(target=self._run, name="cloudsync", daemon=True)
        self._thread.start()

    def client(self):
        s = self.get_settings() or {}
        if not (s.get("server_url") and s.get("server_token")):
            return None
        return Client(s.get("server_url"), s.get("server_token"), s.get("pc_name"))

    def sync_now(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def status(self):
        return dict(self.state)

    def _run(self):
        time.sleep(5)                              # let the game start first
        while not self._stop.is_set():
            c = self.client()
            if c is None:
                self.state.update(enabled=False, ok=None, text="not set up")
            else:
                self.state.update(enabled=True, busy=True)
                try:
                    n = self.sync_once(c)
                    self.state.update(ok=True, last=time.strftime("%H:%M"),
                                      text=f"synced {time.strftime('%H:%M')}" + (f" · {n} new file(s)" if n else ""))
                except SyncError as e:
                    if self.state.get("ok") is not False:
                        self.log(f"Server sync: {e}", "warn")
                    self.state.update(ok=False, text=str(e))
                except Exception as e:             # never let the sync thread die
                    self.log(f"Server sync failed: {e!r}", "warn")
                    self.state.update(ok=False, text=f"error: {e}")
                finally:
                    self.state["busy"] = False
            self._wake.wait(SYNC_EVERY)
            self._wake.clear()

    def sync_once(self, c):
        """One round. Returns the number of uploaded files. Raises SyncError."""
        def progress(k):
            self.state["uploaded"] = self.state.get("uploaded", 0) + 1
            self.state["text"] = f"uploading photos … {k}"
        n, self._db_hash = sync(c, self._db_hash, progress, self._stop)
        return n


def sync(c, db_hash=None, progress=None, stop=None, db_path=DB_FILE, log_dir=LOG_DIR):
    """Upload history.db (when its content differs from db_hash) and the missing photos.
    Returns (number of uploaded files, hash of the uploaded database). Raises SyncError."""
    c.ping()
    n = 0
    snap = db_snapshot(db_path)
    if snap is not None:
        h = hashlib.sha256(snap).hexdigest()
        if h != db_hash:
            c.put("history.db", snap)
            db_hash = h
            n += 1
    remote = c.listing()
    k = 0
    for rel, (full, size) in sorted(local_photos(log_dir).items()):
        if stop is not None and stop.is_set():
            break
        if remote.get(rel) == size:
            continue
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            continue
        c.put(rel, data)
        n += 1
        k += 1
        if progress:
            progress(k)
    return n, db_hash


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    cl = Client(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    try:
        print("server:", cl.ping())
        count, _ = sync(cl, progress=lambda k: print(f"\r{k} file(s)", end="", flush=True))
        print(f"\ndone - {count} file(s) uploaded as '{cl.pc}'")
    except SyncError as e:
        print("error:", e)
        sys.exit(1)
