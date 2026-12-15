"""
reports.py - the problem reports of ALL PCs, from the Proxmox server (Settings → Server).

Every "Report problem" (F12 → ⚠ Report problem) is saved in throwlog/reports/<time>/ on the PC that
played and sent to the server with the photos (cloudsync.py). This gets them onto THIS PC, so they can be
read and measured later like local ones (python evaluate.py --round throwlog/reports/<folder>).

    py reports.py                       list all reports on the server (newest first) with their note
    py reports.py get <PC>/<time>       download one report   (e.g. py reports.py get Laptop/20261215_201500)
    py reports.py get all               download every report that is not on this PC yet

Reports of other PCs are saved as throwlog/reports/<PC>_<time>/ (own reports are already here: skipped).
"""
import json
import os
import sys

import cloudsync

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_DIR = os.path.join(HERE, "throwlog", "reports")
PREFIX = "throwlog/reports/"


def client():
    try:
        with open(os.path.join(HERE, "settings.json"), "r", encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    if not (s.get("server_url") and s.get("server_token")):
        sys.exit("No server set up - in the game: Settings → Server (Proxmox).")
    return cloudsync.Client(s["server_url"], s["server_token"], s.get("pc_name"))


def all_reports(c):
    """{(pc, stamp): {relative file path: size}} of every report on the server."""
    out = {}
    for pc in sorted(c.pcs()):
        for rel, size in c.listing(pc).items():
            if rel.startswith(PREFIX) and rel.count("/") >= 3:
                stamp, name = rel[len(PREFIX):].split("/", 1)
                out.setdefault((pc, stamp), {})[name] = size
    return out


def local_folder(c, pc, stamp):
    return os.path.join(REPORT_DIR, stamp if pc == c.pc else f"{pc}_{stamp}")


def note_of(c, pc, stamp, files):
    """The 'Note:' line of report.txt (from the local copy when there is one)."""
    path = os.path.join(local_folder(c, pc, stamp), "report.txt")
    try:
        if os.path.exists(path):
            text = open(path, encoding="utf-8", errors="replace").read()
        elif "report.txt" in files:
            text = c.download(pc, PREFIX + stamp + "/report.txt").decode("utf-8", "replace")
        else:
            return ""
    except cloudsync.SyncError:
        return ""
    for line in text.splitlines()[:8]:
        if line.startswith("Note:"):
            return line[5:].strip()
    return ""


def fetch(c, pc, stamp, files):
    folder = local_folder(c, pc, stamp)
    n = 0
    for name in sorted(files):
        dst = os.path.join(folder, *name.split("/"))
        if os.path.exists(dst) and os.path.getsize(dst) == files[name]:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        data = c.download(pc, PREFIX + stamp + "/" + name)
        with open(dst + ".part", "wb") as f:
            f.write(data)
        os.replace(dst + ".part", dst)
        n += 1
    return folder, n


def main(argv):
    c = client()
    try:
        reports = all_reports(c)
    except cloudsync.SyncError as e:
        sys.exit(f"Server: {e}")
    keys = sorted(reports, key=lambda k: k[1], reverse=True)
    if len(argv) < 2 or argv[0] != "get":
        if not keys:
            print("No problem reports on the server yet.")
        for pc, stamp in keys:
            here = "here " if os.path.isdir(local_folder(c, pc, stamp)) else "     "
            t = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}"
            print(f"{here}{pc}/{stamp}  {t}  {note_of(c, pc, stamp, reports[(pc, stamp)])}")
        print("\n'here' = already on this PC.  Download: py reports.py get <PC>/<time>   or   py reports.py get all")
        return
    want = argv[1]
    if want == "all":
        chosen = [k for k in keys if k[0] != c.pc and not os.path.isdir(local_folder(c, *k))]
    else:
        pc, _, stamp = want.partition("/")
        chosen = [k for k in keys if k == (pc, stamp)]
        if not chosen:
            sys.exit(f"No report {want} on the server (py reports.py lists them).")
    for pc, stamp in chosen:
        folder, n = fetch(c, pc, stamp, reports[(pc, stamp)])
        print(f"{pc}/{stamp} -> {os.path.relpath(folder, HERE)}  ({n} file(s))")
    if not chosen:
        print("Nothing new to download.")


if __name__ == "__main__":
    main(sys.argv[1:])
