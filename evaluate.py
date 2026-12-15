"""
evaluate.py - accuracy test of the dart detector on the throws marked with label_tips.py

    python DartCamHannes/evaluate.py              (all labelled throws, with the tip AI)
    python DartCamHannes/evaluate.py --no-ai      (classic detector only)
    python DartCamHannes/evaluate.py --test-only  (only the throws the AI never trained on)
    python DartCamHannes/evaluate.py --show       (list every throw that is not right)

For every labelled throw the detector runs on the saved before/after pictures and every found
tip is matched with the marked tip (nearest, within 60 px):
    error     how far the found tip is from the mark (px and mm on the board)
    missed    a marked dart that was not found
    extra     a found "dart" where none was marked (a ghost dart)
Run it before and after every change of the detection to see whether it got better.
The calibration is made once per session from the first labelled picture of that session.
"""
import argparse
import json
import math
import os
import sys
import time

import cv2 as cv
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from calibration import calibrate                      # noqa: E402
from detection import DartDetector                     # noqa: E402

DATA_DIR = os.path.join(HERE, "dataset")
LOG_DIR = os.path.join(HERE, "throwlog")
LABELS = os.path.join(DATA_DIR, "labels.json")
MATCH_PX = 60.0


def is_test(stem, test_every=7):
    """The same split as train_tips.py: these throws were never used to train the AI."""
    return sum(map(ord, stem)) % test_every == 0


def image(stem, which):
    for d in (os.path.join(DATA_DIR, "images"), LOG_DIR):
        p = os.path.join(d, f"{stem}_{which}.jpg")
        if os.path.exists(p):
            return cv.imread(p)
    return None


def session_of(stems):
    """stem -> session key (a session starts where the check counter starts again at 001
    or after a gap of more than 20 minutes)."""
    out, key, last_t = {}, None, None
    for s in sorted(stems):
        t = time.mktime(time.strptime(s[:15], "%Y%m%d_%H%M%S"))
        n = int(s.split("_")[2])
        if key is None or n == 1 or (last_t is not None and t - last_t > 1200):
            key = s
        out[s], last_t = key, t
    return out


def match(found, marked):
    """Greedy nearest matching. Returns (errors px, missed, extra, pairs)."""
    pairs = sorted(((math.dist(f, m), i, j) for i, f in enumerate(found) for j, m in enumerate(marked)))
    used_f, used_m, errs, pr = set(), set(), [], []
    for d, i, j in pairs:
        if d > MATCH_PX or i in used_f or j in used_m:
            continue
        used_f.add(i), used_m.add(j)
        errs.append(d)
        pr.append((i, j, d))
    return errs, len(marked) - len(used_m), len(found) - len(used_f), pr


def noisy(img, rng):
    """The same picture with invisible changes (camera noise + JPEG) - the live camera picture
    differs from the saved one in exactly this way."""
    q = [cv.IMWRITE_JPEG_QUALITY, int(rng.integers(90, 98))]
    n = np.clip(img + rng.normal(0, 0.7, img.shape), 0, 255).astype(np.uint8)
    return cv.imdecode(cv.imencode(".jpg", n, q)[1], 1)


def round_truth(report_dir):
    """check id -> list of true labels, from the turns in a problem report (game.py).
    Darts that were not corrected are taken as right; darts that were undone are ghosts."""
    import re
    truth, in_turns = {}, False
    for line in open(os.path.join(report_dir, "report.txt"), encoding="utf-8"):
        if line.strip() == "turns:":
            in_turns = True
            continue
        if in_turns:
            if not line.startswith("  "):
                break
            for lab, rid in re.findall(r"(\S+) \[#(\d{3})[^\]]*\]", line):
                truth.setdefault(rid, []).append(lab.split("->")[-1])
    return truth


def load_truth(report_dir):
    """truth.json in the report folder (hand-made, wins) or the turns of report.txt."""
    p = os.path.join(report_dir, "truth.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return {k: v for k, v in json.load(f).items() if not k.startswith("_")}
    return round_truth(report_dir)


def evaluate_round(args):
    from calibration import Calibration
    import glob
    truth = load_truth(args.round)
    cal = Calibration.load(os.path.join(args.round, "calibration.json"))
    stamp = os.path.basename(os.path.normpath(args.round))
    log = [l.split() for l in open(os.path.join(LOG_DIR, "log.txt"), encoding="utf-8")]
    # the session: from the last check #001 before the report
    starts = [p[0] for p in log if len(p) > 1 and p[0].endswith("_001") and p[0][:15] <= stamp]
    start = max(starts)[:15]
    if os.path.exists(os.path.join(args.round, "calibration_cam2.json")):
        return evaluate_round_multi(args, truth, start, stamp)
    det = DartDetector(cal)
    det.use_tip_ai = not args.no_ai
    apply_settings(det, args.set)
    rng = np.random.default_rng(0)
    ok = runs = ghosts = 0
    rows = []
    for rid, want in sorted(truth.items()):
        files = sorted(p for p in glob.glob(os.path.join(LOG_DIR, f"*_{rid}_darts_after.jpg"))
                       if start <= os.path.basename(p)[:15] <= stamp)
        if not files:
            continue
        a0 = cv.imread(files[0])
        b0 = cv.imread(files[0].replace("_after", "_before"))
        got_all = []
        for k in range(1 + args.noise):
            a, b = (a0, b0) if k == 0 else (noisy(a0, rng), noisy(b0, rng))
            got = [d.hit.label for d in det.find_darts(b, a)]
            runs += 1
            ok += sorted(got) == sorted(want)
            ghosts += max(0, len(got) - len(want))
            got_all.append(" ".join(got) or "-")
        rows.append((rid, " ".join(want), got_all))
    print(f"\nround {stamp}: {len(rows)} checks x {1 + args.noise} runs   (AI: {'off' if args.no_ai else 'on'})")
    print(f"  right {ok}/{runs} = {ok / max(runs, 1):.0%}   ghost darts {ghosts}")
    if args.show:
        for rid, want, got in rows:
            flag = "" if all(sorted(g.split()) == sorted(want.split()) for g in got) else "   <-- WRONG"
            print(f"  #{rid} truth {want:10s} got {' | '.join(got)}{flag}")


def evaluate_round_multi(args, truth, start, stamp):
    """A game with several cameras: every camera alone, and every fusion method."""
    import glob
    import fusion
    from calibration import Calibration
    cals, dirs = {}, {}
    for c in range(4):
        name = "calibration.json" if c == 0 else f"calibration_cam{c + 1}.json"
        p = os.path.join(args.round, name)
        if os.path.exists(p):
            cals[c] = Calibration.load(p)
            dirs[c] = LOG_DIR if c == 0 else os.path.join(LOG_DIR, f"cam{c + 1}")
    dets = {}
    for c, cal in cals.items():
        dets[c] = DartDetector(cal)
        dets[c].use_tip_ai = not args.no_ai
        apply_settings(dets[c], args.set)
        if c and dets[0].tip_ai is not None:
            dets[c].tip_ai = dets[0].tip_ai
    methods = (args.fusion or "nearest,lines,topview").split(",")
    names = [f"cam {c + 1} alone" for c in cals] + methods
    ok = {n: 0 for n in names}
    ghosts = {n: 0 for n in names}
    rows, runs = [], 0
    rng = np.random.default_rng(0)
    for rid, want in sorted(truth.items()):
        pics = {}
        for c, d in dirs.items():
            files = sorted(p for p in glob.glob(os.path.join(d, f"*_{rid}_*_after.jpg"))
                           if start <= os.path.basename(p)[:15] <= stamp)
            if files:
                pics[c] = (cv.imread(files[0].replace("_after", "_before")), cv.imread(files[0]))
        if len(pics) < len(cals):
            continue
        got = {n: [] for n in names}
        for k in range(1 + args.noise):
            runs += 1
            darts, diffs = {}, {}
            for c, (b0, a0) in pics.items():
                b, a = (b0, a0) if k == 0 else (noisy(b0, rng), noisy(a0, rng))
                dbg = {}
                darts[c] = dets[c].find_darts(b, a, debug=dbg)
                diffs[c] = dbg.get("diff")
            results = {f"cam {c + 1} alone": darts[c] for c in cals}
            for m in methods:
                fusion.S.method = m
                results[m] = fusion.fuse({c: list(v) for c, v in darts.items()}, cals, 3, diffs=diffs)
            for n, ds in results.items():
                labels = [d.hit.label for d in ds if d.hit is not None]
                ok[n] += sorted(labels) == sorted(want)
                ghosts[n] += max(0, len(labels) - len(want))
                how = ",".join(getattr(d, "how", "") for d in ds) if n in methods else ""
                got[n].append(" ".join(labels) or "-")
                if args.show and k == 0 and n in methods:
                    got[n][-1] += f" ({how})" if how else ""
        rows.append((rid, " ".join(want), got))
    n_checks = len(rows)
    print(f"\nround {stamp}: {n_checks} checks x {1 + args.noise} runs, cameras {len(cals)}   "
          f"(AI: {'off' if args.no_ai else 'on'})")
    for n in names:
        print(f"  {n:16s} right {ok[n]}/{n_checks * (1 + args.noise)} = {ok[n] / max(1, n_checks * (1 + args.noise)):.0%}"
              f"   extra darts {ghosts[n]}")
    if args.show:
        for rid, want, got in rows:
            print(f"  #{rid} truth {want}")
            for n in names:
                wrong = any(sorted(g.split(" (")[0].split()) != sorted(want.split()) for g in got[n])
                print(f"        {n:16s} {' | '.join(got[n])}" + ("   <-- WRONG" if wrong else ""))


def apply_settings(det, pairs):
    """tuning.json (like the game) and then --set name=value (several allowed): change
    detector settings for this run only."""
    import tuning
    over = tuning.load()
    _, problems = tuning.apply(det, over["detector"])
    for p in problems:
        print("tuning.json:", p)
    if over["tip_ai"] and det.use_tip_ai and det.load_tip_ai() and det.tip_ai:
        tuning.apply(det.tip_ai, over["tip_ai"])
    for kv in pairs or []:
        k, v = kv.split("=", 1)
        if not hasattr(det, k):
            raise SystemExit(f"DartDetector has no setting '{k}'")
        setattr(det, k, json.loads(v.lower()) if v.lower() in ("true", "false") else json.loads(v))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", action="append", metavar="NAME=VALUE",
                    help="change a detector setting for this run, e.g. --set ai_line_search=false")
    ap.add_argument("--no-ai", action="store_true")
    ap.add_argument("--test-only", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--round", help="a problem report folder (throwlog/reports/...): test on that game, "
                                    "with the turns (incl. corrections) as the truth")
    ap.add_argument("--noise", type=int, default=0, help="--round: also run every check N times with "
                                                         "invisible noise (shows unstable detections)")
    ap.add_argument("--fusion", help="--round with several cameras: fusion methods to compare "
                                     "(default nearest,lines,topview)")
    ap.add_argument("--cam", type=int, default=1, help="labelled throws of this camera (dataset/cam2, ...)")
    ap.add_argument("--model", help="test another tip AI file instead of dataset/tipnet.pt")
    args = ap.parse_args()
    global DATA_DIR, LOG_DIR, LABELS
    if args.model:
        import dart_ai
        dart_ai.MODEL_FILE = os.path.abspath(args.model)
        dart_ai.TipAI.load.__func__.__defaults__ = (dart_ai.MODEL_FILE,)
    if args.cam > 1 and not args.round:
        DATA_DIR = os.path.join(DATA_DIR, f"cam{args.cam}")
        LOG_DIR = os.path.join(LOG_DIR, f"cam{args.cam}")
        LABELS = os.path.join(DATA_DIR, "labels.json")
    if args.round:
        evaluate_round(args)
        return

    labels = json.load(open(LABELS, encoding="utf-8"))
    stems = sorted(s for s in labels if not args.test_only or is_test(s))
    if args.limit:
        stems = stems[:args.limit]
    sessions = session_of(labels.keys())
    calibs, det_cache = {}, {}
    errs, errs_mm, missed, extra, n_marked, bad = [], [], 0, 0, 0, []
    ai_status = None
    t0 = time.time()
    for s in stems:
        b, a = image(s, "before"), image(s, "after")
        if a is None or b is None:
            continue
        key = sessions[s]
        if key not in calibs:
            try:
                calibs[key] = calibrate(image(key, "before") if image(key, "before") is not None else b, log=None)
            except Exception as e:
                print(f"{s}: calibration failed ({e}) - skipped")
                calibs[key] = None
        cal = calibs[key]
        if cal is None:
            continue
        det = det_cache.get(key)
        if det is None:
            det = det_cache[key] = DartDetector(cal)
            det.use_tip_ai = not args.no_ai
            apply_settings(det, args.set)
            if ai_status is None and not args.no_ai:
                ai_status = det.load_tip_ai()
            elif not args.no_ai:
                det.tip_ai = next(d.tip_ai for d in det_cache.values() if d.tip_ai is not None)
        found = [d.tip for d in det.find_darts(b, a)]
        marked = [tuple(t) for t in labels[s]["tips"]]
        e, mi, ex, pairs = match(found, marked)
        n_marked += len(marked)
        missed += mi
        extra += ex
        errs += e
        for i, j, d in pairs:
            errs_mm.append(d * cal.mm_per_px(*marked[j]))
        worst = max(e, default=0.0)
        if mi or ex or worst > 6:
            bad.append((s, mi, ex, worst, found, marked))
    errs, errs_mm = np.array(errs), np.array(errs_mm)
    print(f"\n{len(stems)} throws, {n_marked} marked darts   (AI: {'off' if args.no_ai else ai_status}, "
          f"{'test set only' if args.test_only else 'all throws'}, {time.time() - t0:.0f} s)")
    if len(errs):
        print(f"  tip error   median {np.median(errs):.1f} px / {np.median(errs_mm):.1f} mm   "
              f"90% {np.percentile(errs, 90):.1f} px / {np.percentile(errs_mm, 90):.1f} mm")
        print(f"  within 3 px {np.mean(errs <= 3):.0%}   within 6 px {np.mean(errs <= 6):.0%}   "
              f"within 2 mm {np.mean(errs_mm <= 2):.0%}")
    print(f"  missed darts {missed}   ghost darts {extra}   throws not right {len(bad)}")
    if args.show:
        for s, mi, ex, worst, found, marked in bad:
            f = " ".join(f"({x:.0f},{y:.0f})" for x, y in found) or "-"
            m = " ".join(f"({x:.0f},{y:.0f})" for x, y in marked) or "-"
            print(f"  {s:32s} missed {mi} extra {ex} worst {worst:5.1f}px   found {f}   marked {m}")


if __name__ == "__main__":
    main()
