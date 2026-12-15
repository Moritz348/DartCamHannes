"""
updater.py - update the game (Settings → Updates, or `python updater.py`).

The newest commit on the main branch of the GitHub repo is the newest version. When a Proxmox server is
set up (Settings → Server), the update comes from there - the server keeps a copy of that commit
(proxmox/dartcam_server.py) - and GitHub is only the fallback when the server cannot be reached.
An update downloads that commit as a zip and replaces the program files with it. No git is needed on the
playing PC.

Your own files are never written or deleted: settings.json, tuning.json, calibration*.json,
history.db, throwlog/, samples/, dataset/images/, dataset/labels.json and own voice packs. They are
not in the repo (.gitignore), and PROTECTED below keeps them safe even if one ever were.

installed_version.json (next to this file, not in the repo) remembers the installed commit and its
files, so a file that was removed from the repo is removed here too.

A folder that is a git checkout (has .git - the developer's copy) is never changed: use `git pull`.

    python updater.py            check, and update if there is something new
    python updater.py --check    only check
    python updater.py --no-pip   update, but leave the packages (requirements.txt) to the caller
"""

import fnmatch
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = "Moritz348/DartCamHannes"            # GitHub "user/repo"; settings.json "update_repo" overrides it
BRANCH = "main"
STATE_FILE = os.path.join(HERE, "installed_version.json")
UA = {"User-Agent": "DartCamHannes-updater", "Accept": "application/vnd.github+json"}

# paths (relative, with /) that an update never writes or deletes
PROTECTED = [
    "settings.json", "tuning.json", "calibration*.json", "history.db", "history.db-*",
    "installed_version.json", "throwlog/*", "samples/*", "dataset/images/*", "dataset/labels.json",
    "dataset/cam*", ".venv/*", "venv/*", ".git/*", "*/__pycache__/*", "__pycache__/*",
]


class UpdateError(Exception):
    pass


def is_protected(rel):
    rel = rel.replace("\\", "/")
    return any(fnmatch.fnmatch(rel, p) for p in PROTECTED)


def is_git_checkout():
    return os.path.exists(os.path.join(HERE, ".git"))


def repo_name():
    """DARTCAM_REPO (set by install.ps1), settings.json "update_repo" or REPO."""
    if os.environ.get("DARTCAM_REPO", "").strip():
        return os.environ["DARTCAM_REPO"].strip()
    try:
        with open(os.path.join(HERE, "settings.json"), "r", encoding="utf-8") as f:
            r = str(json.load(f).get("update_repo") or "").strip()
            if r:
                return r
    except (OSError, ValueError, AttributeError):
        pass
    return REPO


def installed():
    """{"version": sha, "date": ..., "files": [...]} of the installed version ({} = unknown)."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError(f"GitHub repo '{repo_name()}' not found (is it public? settings.json "
                              f"\"update_repo\")") from e
        if e.code == 403:
            raise UpdateError("GitHub says: too many requests - try again in an hour") from e
        raise UpdateError(f"GitHub answered {e.code}") from e
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError(f"no connection to GitHub ({getattr(e, 'reason', e)})") from e


def _settings():
    try:
        with open(os.path.join(HERE, "settings.json"), "r", encoding="utf-8") as f:
            s = json.load(f)
            return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def server_client():
    """A cloudsync.Client for the Proxmox server of Settings → Server, or None (not set up)."""
    s = _settings()
    if not (s.get("server_url") and s.get("server_token")):
        return None
    try:
        import cloudsync
    except Exception:
        return None
    return cloudsync.Client(s["server_url"], s["server_token"], s.get("pc_name"))


def _result(sha, stamp, message, source):
    """stamp: the commit time (ISO, e.g. 2026-12-15T10:00:00Z). A version OLDER than the installed one
    (a server whose copy is behind) is never offered."""
    inst = installed()
    cur, cur_stamp = inst.get("version"), inst.get("time", "")
    older = bool(stamp and cur_stamp and stamp < cur_stamp)
    return {"version": sha, "short": sha[:7], "date": (stamp or "")[:10], "time": stamp or "", "message": message,
            "source": source, "installed": cur, "available": cur != sha and not older, "git": is_git_checkout()}


def check():
    """The newest version: from the Proxmox server (Settings → Server) when there is one, else from
    GitHub. {"version", "short", "date", "message", "source", "available", "git"}. Raises UpdateError."""
    server_error = None
    c = server_client()
    if c is not None:
        try:
            i = c.update_info(refresh=True)
            return _result(i["version"], i.get("time") or i.get("date", ""), i.get("message", ""), "server")
        except Exception as e:                   # server off / old server / no copy yet -> GitHub
            server_error = str(e)
    repo = repo_name()
    if not repo or "/" not in repo:
        raise UpdateError("no GitHub repo set yet (updater.py REPO or settings.json \"update_repo\")")
    try:
        data = json.loads(_get(f"https://api.github.com/repos/{repo}/commits/{BRANCH}"))
    except UpdateError as e:
        raise UpdateError(f"server: {server_error}  ·  GitHub: {e}" if server_error else str(e)) from e
    c = data.get("commit", {})
    return _result(data["sha"], (c.get("committer") or {}).get("date", ""),
                   (c.get("message") or "").strip().splitlines()[0] if c.get("message") else "", "github")


def _sha256(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 16), b""):
                h.update(block)
    except OSError:
        return None
    return h.hexdigest()


def _python_console():
    """python.exe next to sys.executable (pythonw.exe has no pip output, but that is fine either way)."""
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(cand):
            return cand
    return exe


def update(info=None, progress=print, pip=True):
    """Download and install the newest version. Returns the list of changed files.
    progress(text) is called with short status lines. pip=False: do not install new packages
    (install.ps1 does that itself, with visible output). Raises UpdateError."""
    if is_git_checkout():
        raise UpdateError("this folder is a git checkout - update it with `git pull`")
    info = info or check()
    repo = repo_name()
    progress(f"downloading {info['short']} …")
    blob = None
    if info.get("source") == "server":
        c = server_client()
        try:
            blob = c.update_zip() if c is not None else None
        except Exception:
            blob = None                          # the server went away in between -> GitHub
    if blob is None:
        blob = _get(f"https://codeload.github.com/{repo}/zip/{info['version']}", timeout=180)
    req_file = os.path.join(HERE, "requirements.txt")
    req_before = _sha256(req_file)

    changed, new_files = [], []
    with tempfile.TemporaryDirectory(prefix="dartcam-update-") as tmp:
        try:
            zipfile.ZipFile(io.BytesIO(blob)).extractall(tmp)
        except zipfile.BadZipFile as e:
            raise UpdateError("the download is broken - try again") from e
        tops = os.listdir(tmp)
        if len(tops) != 1:
            raise UpdateError("unexpected download (not one folder)")
        src_root = os.path.join(tmp, tops[0])
        progress("installing …")
        for dirpath, _, files in os.walk(src_root):
            for name in files:
                src = os.path.join(dirpath, name)
                rel = os.path.relpath(src, src_root).replace("\\", "/")
                if is_protected(rel):
                    continue
                new_files.append(rel)
                dst = os.path.join(HERE, *rel.split("/"))
                if _sha256(dst) == _sha256(src):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                part = dst + ".update-part"
                shutil.copyfile(src, part)
                os.replace(part, dst)
                changed.append(rel)

    # files of the old version that are no longer in the repo
    for rel in set(installed().get("files") or []) - set(new_files):
        if is_protected(rel):
            continue
        try:
            os.remove(os.path.join(HERE, *rel.split("/")))
            changed.append(rel + " (removed)")
        except OSError:
            pass

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"version": info["version"], "date": info.get("date", ""), "time": info.get("time", ""),
                   "message": info.get("message", ""), "files": sorted(new_files)}, f, indent=1)

    if pip and _sha256(req_file) != req_before and os.path.exists(req_file):
        progress("installing new packages (pip) …")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run([_python_console(), "-m", "pip", "install", "-q", "-r", req_file],
                           capture_output=True, text=True, creationflags=flags)
        if r.returncode != 0:
            raise UpdateError("the update is installed, but pip failed:\n" + (r.stderr or r.stdout)[-800:])
    progress(f"done - {len(changed)} file(s) changed")
    return changed


def restart():
    """Start the game again (same python, same arguments); the caller then closes itself."""
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([sys.executable, os.path.join(HERE, "game.py")] + sys.argv[1:], cwd=HERE,
                     creationflags=flags)


if __name__ == "__main__":
    try:
        i = check()
        print(f"{i['source']}: {i['short']} from {i['date']} - {i['message']}")
        print(f"installed: {(i['installed'] or 'unknown')[:7]}")
        if "--check" in sys.argv or not i["available"]:
            print("update available" if i["available"] else "up to date")
        else:
            update(i, pip="--no-pip" not in sys.argv)
    except UpdateError as e:
        print("Update:", e)
        sys.exit(1)
