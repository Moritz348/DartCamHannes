"""
cloudsync.py - sends the games (history.db) and the photos (throwlog/) to the DartCam storage server
on Proxmox (proxmox/dartcam_server.py, set up with proxmox/dartcam-lxc.sh).

Settings (settings.json, Settings → Server in the game):
    "server_url"    e.g. http://dartcam:8765 (Tailscale) - empty = no sync
    "server_token"  the access key the setup script printed
    "pc_name"       the folder of this PC on the server (default: the computer name)

What happens, in a background thread, every SYNC_EVERY seconds (and right away after sync_now()):
    history.db   a copy with only the games played on THIS PC (+ all player names) goes up when it changed
    other PCs    their history.db comes down when it changed and their games + names are put into this
                 PC's history.db (marked with their PC name) - so the statistics cover all devices and
                 every PC knows every player (History.import_remote / own_only_copy)
    throwlog/    every photo / report file the server does not have yet (or with another size)
Everything stays on this PC as well: the game works the same without the server.

Old photos: with "photo_keep_days" (Settings → Server: keep photos on this PC 7 / 30 / 90 days) photos that
are older AND on the server are deleted from this PC (never the problem reports or the logs).

    py cloudsync.py                     one sync from the terminal (the server of settings.json)
    py cloudsync.py restore [20261201]  get this PC's deleted photos back from the server (all / one day)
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


_VERSION = None


def client_version():
    """The game version running here (commit id): installed_version.json, or the git HEAD of a developer
    copy. "" = unknown. Sent to the server, which shows it on its web page."""
    global _VERSION
    if _VERSION is None:
        _VERSION = ""
        try:
            with open(os.path.join(HERE, "installed_version.json"), "r", encoding="utf-8") as f:
                _VERSION = str(json.load(f).get("version") or "")
        except (OSError, ValueError, AttributeError):
            pass
        if not _VERSION:
            try:
                git = os.path.join(HERE, ".git")
                with open(os.path.join(git, "HEAD"), "r", encoding="utf-8") as f:
                    head = f.read().strip()
                if head.startswith("ref: "):
                    ref = head[5:]
                    path = os.path.join(git, *ref.split("/"))
                    if os.path.exists(path):
                        with open(path, "r", encoding="utf-8") as f:
                            head = f.read().strip()
                    else:                                   # packed refs
                        with open(os.path.join(git, "packed-refs"), "r", encoding="utf-8") as f:
                            head = next((ln.split()[0] for ln in f if ln.strip().endswith(" " + ref)), "")
                _VERSION = head if len(head) == 40 else ""
            except (OSError, StopIteration):
                pass
    return _VERSION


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
                                                  "Content-Type": "application/octet-stream",
                                                  "X-DartCam-PC": self.pc,               # the server's web page
                                                  "X-DartCam-Version": client_version()})  # shows them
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

    def listing(self, pc=None):
        """{relative path: size} of the files of this PC (or of PC `pc`) on the server."""
        return self._req("GET", "/api/list/" + quote(pc or self.pc)).get("files", {})

    def put(self, rel, data):
        return self._req("PUT", f"/api/file/{quote(self.pc)}/{quote(rel)}", data=data, timeout=120)

    def update_info(self, refresh=True):
        """The game version the server keeps ({"version", "date", "message"})."""
        return self._req("GET", "/api/update" + ("?refresh=1" if refresh else ""), timeout=40)

    def update_zip(self):
        return self._req("GET", "/api/update/zip", timeout=300, raw=True)

    def pcs(self):
        """{pc name: {"size", "mtime"}} of every PC whose history.db is on the server."""
        try:
            return self._req("GET", "/api/pcs").get("pcs", {})
        except SyncError as e:
            if "404" in str(e) or "unknown request" in str(e):
                raise SyncError("the server is too old for shared statistics - update it in the Proxmox shell: "
                                "pct exec <container id> -- /usr/local/bin/dartcam-update") from e
            raise

    def download(self, pc, rel):
        return self._req("GET", f"/api/file/{quote(pc)}/{quote(rel)}", timeout=120, raw=True)


def db_snapshot(path=DB_FILE, history=None):
    """What this PC uploads as history.db, as bytes: with `history` (the game's History) only the games
    played here plus all player names; else a plain consistent copy of the file. None = no database."""
    if history is None and not os.path.exists(path):
        return None
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        if history is not None:
            history.own_only_copy(tmp)
        else:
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


def import_others(c, history, seen, stop=None):
    """Bring the games and names of every other PC into this PC's history.db (History.import_remote).
    seen: {pc: (size, mtime)} of the databases already imported - only changed ones are read again.
    Returns {"games", "names", "deleted", "pcs"} of what changed. Raises SyncError."""
    total = {"games": 0, "names": [], "deleted": 0, "pcs": []}
    for pc, meta in sorted(c.pcs().items()):
        if pc == c.pc or (stop is not None and stop.is_set()):
            continue
        key = (meta.get("size"), meta.get("mtime"))
        if seen.get(pc) == key:
            continue
        data = c.download(pc, "history.db")
        fd, tmp = tempfile.mkstemp(suffix=".db")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            r = history.import_remote(tmp, pc, c.pc)
        except sqlite3.DatabaseError as e:
            raise SyncError(f"the games of {pc} could not be read ({e})") from e
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        seen[pc] = key
        total["games"] += r["games"]
        total["deleted"] += r["deleted"]
        total["names"] += [n for n in r["names"] if n not in total["names"]]
        total["pcs"].append(pc)
    return total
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

    def __init__(self, get_settings, log=None, history=None, on_import=None):
        self.get_settings = get_settings          # () -> settings dict (read again every round)
        self.log = log or (lambda text, level="info": None)
        self.history = history                    # the game's History: shared games + names of all PCs
        self.on_import = on_import                # (result of import_others) -> None, from this thread
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._db_hash = None
        self._seen = {}                           # other PCs' databases already imported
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

        def shared():                             # between the games upload and the (long) photo upload
            if self.history is None:
                return
            try:
                res = import_others(c, self.history, self._seen, self._stop)
            except SyncError as e:
                self.state["shared"] = str(e)
                if self.state.get("shared_ok") is not False:
                    self.log(f"Server sync: {e}", "warn")
                self.state["shared_ok"] = False
                return
            self.state.update(shared_ok=True, shared="")
            if res["pcs"] and self.on_import is not None:
                self.on_import(res)

        def pruned(count, freed):
            self.log(f"Server sync: {count} old photo(s) deleted from this PC - they are on the server "
                     f"({freed / 1e6:.0f} MB freed; back with: py cloudsync.py restore)", "info")
            self.state["pruned"] = self.state.get("pruned", 0) + count

        s = self.get_settings() or {}
        try:
            keep = int(s.get("photo_keep_days") or 0)
        except (TypeError, ValueError):
            keep = 0
        n, self._db_hash = sync(c, self._db_hash, progress, self._stop, history=self.history,
                                roster=s.get("players") or [], after_db=shared, keep_days=keep, on_pruned=pruned)
        return n


def sync(c, db_hash=None, progress=None, stop=None, db_path=DB_FILE, log_dir=LOG_DIR, history=None, roster=(),
         after_db=None, keep_days=0, on_pruned=None):
    """Upload history.db (when its content differs from db_hash) and the missing photos. With `history`
    only this PC's games go up, plus every name of `roster` (the saved players). after_db() is called
    between the two (the games of the other PCs come in there).
    keep_days > 0: photos older than that are deleted from this PC once the server has them
    (prune_photos; on_pruned(count, bytes) is called when some were).
    Returns (number of uploaded files, hash of the uploaded database). Raises SyncError."""
    c.ping()
    n = 0
    if history is not None and roster:
        history.add_players(roster)
    snap = db_snapshot(db_path, history)
    if snap is not None:
        h = hashlib.sha256(snap).hexdigest()
        if h != db_hash:
            c.put("history.db", snap)
            db_hash = h
            n += 1
    if after_db is not None:
        after_db()
    remote = c.listing()
    k = 0
    # problem reports first (newest first), then the photos - a report never waits behind a big upload
    files = local_photos(log_dir)
    reports = sorted((k for k in files if k.startswith("throwlog/reports/")), reverse=True)
    order = reports + sorted(k for k in files if not k.startswith("throwlog/reports/"))
    for rel in order:
        full, size = files[rel]
        if stop is not None and stop.is_set():
            break
        if remote.get(rel) == size:
            continue
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            continue
        r = c.put(rel, data)
        if r.get("size") == size:                 # the server confirms it has the whole file
            remote[rel] = size
        n += 1
        k += 1
        if progress:
            progress(k)
    if keep_days and keep_days > 0 and not (stop is not None and stop.is_set()):
        count, freed = prune_photos(files, remote, keep_days)
        if count and on_pruned:
            on_pruned(count, freed)
    return n, db_hash


PHOTO_EXT = (".jpg", ".jpeg", ".png")


def prune_photos(files, remote, keep_days):
    """Delete the photos (throwlog/, throwlog/cam2 ... - never the problem reports or the logs) that are
    older than keep_days AND on the server with the same size (remote: the server's list of this round).
    Returns (number of deleted files, bytes freed). They come back with: py cloudsync.py restore"""
    cutoff = time.time() - keep_days * 86400
    count = freed = 0
    for rel, (full, size) in files.items():
        if rel.startswith("throwlog/reports/") or not rel.lower().endswith(PHOTO_EXT):
            continue
        if remote.get(rel) != size:
            continue
        try:
            if os.path.getmtime(full) >= cutoff:
                continue
            os.remove(full)
        except OSError:
            continue
        count += 1
        freed += size
    return count, freed


def restore_photos(c, log_dir=LOG_DIR, day=None, progress=None):
    """Download this PC's photos from the server that are not on this PC (any more) - e.g. to label old
    throws with label_tips.py. day: only those of one day ("20261201", the start of the file names).
    Returns the number of downloaded files."""
    n = 0
    for rel, size in sorted(c.listing().items()):
        if not rel.startswith("throwlog/") or rel.startswith("throwlog/reports/"):
            continue
        if day and not os.path.basename(rel).startswith(day):
            continue
        dst = os.path.join(log_dir, *rel[len("throwlog/"):].split("/"))
        if os.path.exists(dst) and os.path.getsize(dst) == size:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        data = c.download(c.pc, rel)
        with open(dst + ".part", "wb") as f:
            f.write(data)
        os.replace(dst + ".part", dst)
        n += 1
        if progress:
            progress(n)
    return n


def client_from_settings():
    """A Client for the server of Settings → Server (settings.json), or None."""
    try:
        with open(os.path.join(HERE, "settings.json"), "r", encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    if not (isinstance(s, dict) and s.get("server_url") and s.get("server_token")):
        return None
    return Client(s["server_url"], s["server_token"], s.get("pc_name"))


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    cl = client_from_settings()
    if cl is None:
        sys.exit("No server set up - in the game: Settings → Server (Proxmox).")
    try:
        print("server:", cl.ping(), "as", cl.pc)
        if args[:1] == ["restore"]:
            count = restore_photos(cl, day=args[1] if len(args) > 1 else None,
                                   progress=lambda k: print(f"\r{k} photo(s)", end="", flush=True))
            print(f"\ndone - {count} photo(s) downloaded into throwlog/")
        else:
            count, _ = sync(cl, progress=lambda k: print(f"\r{k} file(s)", end="", flush=True))
            print(f"\ndone - {count} file(s) uploaded")
    except SyncError as e:
        print("error:", e)
        sys.exit(1)
