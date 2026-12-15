"""
label_tips.py - mark the true dart tips in the logged throws (training data for the tip AI)

    python DartCamHannes/label_tips.py            (starts at the first throw without labels)
    python DartCamHannes/label_tips.py --all      (also shows throws that are already labelled)

Left: the whole picture, right: a magnified view around the selected dart.
The detector's guesses are already placed (yellow). For every dart:

    click in the magnified view   put the tip exactly where the steel point enters the board
    Enter / Space                 tip is right -> next dart (after the last dart: next throw)
    D                             this is not a dart (wrong guess) -> remove it
    A, then click left            add a dart the detector missed (then place it exactly right)
    click left                    look at that place in the magnified view
    right click left              select the dart nearest to the click
    B                             magnified view: after / before / difference
    + / -                         magnify more / less
    N  /  P                       next / previous throw (N skips without saving)
    Q / Esc                       quit (everything confirmed so far is saved)

Labelled throws are copied to DartCamHannes/dataset/images and the tips written to
DartCamHannes/dataset/labels.json, so they are kept even when the throw log is cleaned up.

Other cameras:
    python label_tips.py --cam 2       throws of camera 2 (throwlog/cam2 -> dataset/cam2)
The guesses are made fresh by the current detector with that camera's calibration
(calibration_cam2.json), not taken from the log - the log has what the game found back then.
"""

import json
import os
import re
import shutil
import sys

import cv2 as cv
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "throwlog")
DATA_DIR = os.path.join(HERE, "dataset")
CAM = 1
if "--cam" in sys.argv:
    CAM = int(sys.argv[sys.argv.index("--cam") + 1])
    if CAM > 1:
        LOG_DIR = os.path.join(LOG_DIR, f"cam{CAM}")
        DATA_DIR = os.path.join(DATA_DIR, f"cam{CAM}")
IMG_DIR = os.path.join(DATA_DIR, "images")
LABELS = os.path.join(DATA_DIR, "labels.json")
_detector = None


def fresh_guesses(stem):
    """Tips the current detector finds (with this camera's calibration), or None."""
    global _detector
    try:
        if _detector is None:
            sys.path.insert(0, HERE)
            from calibration import Calibration, calibration_file
            from detection import DartDetector
            cal = Calibration.load(calibration_file(CAM - 1))
            _detector = DartDetector(cal) if cal is not None else False
        if not _detector:
            return None
        b, a = cv.imread(image_path(stem, "before")), cv.imread(image_path(stem, "after"))
        if b is None or a is None or tuple(_detector.calib.image_size) != (a.shape[1], a.shape[0]):
            return None
        return [[float(d.tip[0]), float(d.tip[1])] for d in _detector.find_darts(b, a)]
    except Exception as e:                               # labelling must still work
        print("fresh guesses failed:", e)
        return None

OV_SCALE = 0.5          # overview: picture scaled to this
ZOOM_SIZE = 540         # magnified view in screen px
WIN = "Dart tip labelling"


def load_labels():
    if os.path.exists(LABELS):
        with open(LABELS, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_labels(labels):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = LABELS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(labels, f, indent=1)
    os.replace(tmp, LABELS)


def read_log():
    """stem -> (log line, guessed tips) for every logged check."""
    out = {}
    path = os.path.join(LOG_DIR, "log.txt")
    if not os.path.exists(path):
        return out
    for line in open(path, encoding="utf-8"):
        p = line.split()
        if len(p) < 2 or p[1] not in ("darts", "nothing", "takeout"):
            continue
        tips = [[float(x), float(y)] for x, y in re.findall(r"tip=\((\d+),\s*(\d+)\)", line)]
        out[f"{p[0]}_{p[1]}"] = (line.strip(), tips)
    return out


def find_events(show_all, labels):
    log = read_log()
    stems = set()
    for d in (LOG_DIR, IMG_DIR):
        if os.path.isdir(d):
            for n in os.listdir(d):
                if n.endswith("_before.jpg") and ("_darts_" in n or "_nothing_" in n):
                    stems.add(n[:-len("_before.jpg")])
    events = []
    for stem in sorted(stems):
        if not show_all and stem in labels:
            continue
        info, tips = log.get(stem, ("", []))
        events.append({"stem": stem, "info": info, "guess": tips})
    return events


def image_path(stem, which):
    for d in (IMG_DIR, LOG_DIR):
        p = os.path.join(d, f"{stem}_{which}.jpg")
        if os.path.exists(p):
            return p
    return None


class Labeller:
    def __init__(self, events, labels):
        self.events, self.labels = events, labels
        self.i = 0
        self.zoom = 3.0
        self.view = 0                  # 0 after, 1 before, 2 difference
        self.adding = False
        self.load()

    # ------------------------------------------------------------------ event state
    def load(self):
        ev = self.events[self.i]
        self.before = cv.imread(image_path(ev["stem"], "before"))
        self.after = cv.imread(image_path(ev["stem"], "after"))
        d = cv.absdiff(self.before, self.after).max(axis=2).astype(np.float32)
        self.diff = cv.cvtColor(np.clip(d * 3, 0, 255).astype(np.uint8), cv.COLOR_GRAY2BGR)
        done = self.labels.get(ev["stem"])
        if done is not None:
            self.tips = [{"p": list(t), "ok": True} for t in done["tips"]]
        else:
            if CAM > 1 and not ev.get("fresh"):
                g = fresh_guesses(ev["stem"])
                if g is not None:
                    ev["guess"], ev["fresh"] = g, True
                    # the training reads the detector's guesses from "info"
                    old = re.sub(r"tip=\(\d+,\s*\d+\)", "", ev["info"])      # what the game found back then
                    ev["info"] = (old + "  fresh: " + " ".join(f"tip=({x:.0f},{y:.0f})" for x, y in g)).strip()
            self.tips = [{"p": list(t), "ok": False} for t in ev["guess"]]
        self.cur = 0
        h, w = self.after.shape[:2]
        self.centre = list(self.tips[0]["p"]) if self.tips else [w / 2, h / 2]
        self.adding = False

    def select(self, k):
        if self.tips:
            self.cur = max(0, min(k, len(self.tips) - 1))
            self.centre = list(self.tips[self.cur]["p"])

    def save_event(self):
        ev = self.events[self.i]
        os.makedirs(IMG_DIR, exist_ok=True)
        for which in ("before", "after"):
            src = image_path(ev["stem"], which)
            dst = os.path.join(IMG_DIR, f"{ev['stem']}_{which}.jpg")
            if src and os.path.abspath(src) != os.path.abspath(dst):
                shutil.copy2(src, dst)
        self.labels[ev["stem"]] = {
            "tips": [[round(t["p"][0], 1), round(t["p"][1], 1)] for t in self.tips],
            "size": [int(self.after.shape[1]), int(self.after.shape[0])],
            "info": ev["info"],
        }
        save_labels(self.labels)

    def go(self, k):
        if 0 <= k < len(self.events):
            self.i = k
            self.load()
            return True
        return False

    # ------------------------------------------------------------------ drawing
    def zoom_rect(self):
        half = ZOOM_SIZE / self.zoom / 2
        return self.centre[0] - half, self.centre[1] - half

    def draw(self):
        ov = cv.resize(self.after, None, fx=OV_SCALE, fy=OV_SCALE, interpolation=cv.INTER_AREA)
        x0, y0 = self.zoom_rect()
        span = ZOOM_SIZE / self.zoom
        cv.rectangle(ov, (int(x0 * OV_SCALE), int(y0 * OV_SCALE)),
                     (int((x0 + span) * OV_SCALE), int((y0 + span) * OV_SCALE)), (255, 255, 255), 1)
        src = (self.after, self.before, self.diff)[self.view]
        M = np.float32([[self.zoom, 0, -x0 * self.zoom], [0, self.zoom, -y0 * self.zoom]])
        zm = cv.warpAffine(src, M, (ZOOM_SIZE, ZOOM_SIZE), flags=cv.INTER_CUBIC,
                           borderMode=cv.BORDER_CONSTANT)
        for k, t in enumerate(self.tips):
            col = (0, 0, 255) if k == self.cur else ((0, 220, 0) if t["ok"] else (0, 220, 255))
            px, py = t["p"]
            cv.circle(ov, (int(px * OV_SCALE), int(py * OV_SCALE)), 7, col, 2)
            cv.putText(ov, str(k + 1), (int(px * OV_SCALE) + 9, int(py * OV_SCALE) - 6),
                       cv.FONT_HERSHEY_SIMPLEX, 0.5, col, 1, cv.LINE_AA)
            zx, zy = (px - x0) * self.zoom, (py - y0) * self.zoom
            if 0 <= zx < ZOOM_SIZE and 0 <= zy < ZOOM_SIZE:
                r = 12
                cv.line(zm, (int(zx) - r, int(zy)), (int(zx) - 3, int(zy)), col, 1)
                cv.line(zm, (int(zx) + 3, int(zy)), (int(zx) + r, int(zy)), col, 1)
                cv.line(zm, (int(zx), int(zy) - r), (int(zx), int(zy) - 3), col, 1)
                cv.line(zm, (int(zx), int(zy) + 3), (int(zx), int(zy) + r), col, 1)
        cv.putText(zm, ("after", "before", "difference")[self.view] + f"  x{self.zoom:g}", (8, 20),
                   cv.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv.LINE_AA)
        top = np.zeros((max(ov.shape[0], ZOOM_SIZE), ov.shape[1] + ZOOM_SIZE, 3), np.uint8)
        top[:ov.shape[0], :ov.shape[1]] = ov
        top[:ZOOM_SIZE, ov.shape[1]:] = zm
        bar = np.full((70, top.shape[1], 3), 30, np.uint8)
        ev = self.events[self.i]
        state = "labelled" if ev["stem"] in self.labels else "new"
        t1 = (f"{'cam %d  ' % CAM if CAM > 1 else ''}throw {self.i + 1}/{len(self.events)}  {ev['stem']}  ({state})   "
              f"darts: {len(self.tips)}" + ("   >>> click left where the missed dart is" if self.adding else ""))
        t2 = "click right view = tip | Enter = ok/next | D = not a dart | A = add | B = view | +/- | N/P = next/prev | Q = quit"
        cv.putText(bar, t1, (8, 24), cv.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv.LINE_AA)
        cv.putText(bar, t2, (8, 52), cv.FONT_HERSHEY_SIMPLEX, 0.5, (180, 180, 180), 1, cv.LINE_AA)
        self.ov_w = ov.shape[1]
        cv.imshow(WIN, np.vstack([top, bar]))

    # ------------------------------------------------------------------ input
    def mouse(self, event, x, y, flags, param):
        if event not in (cv.EVENT_LBUTTONDOWN, cv.EVENT_RBUTTONDOWN):
            return
        if x < self.ov_w:                                    # overview
            px, py = x / OV_SCALE, y / OV_SCALE
            if event == cv.EVENT_RBUTTONDOWN and self.tips:
                d = [np.hypot(t["p"][0] - px, t["p"][1] - py) for t in self.tips]
                self.select(int(np.argmin(d)))
            elif self.adding:
                self.tips.append({"p": [px, py], "ok": False})
                self.adding = False
                self.select(len(self.tips) - 1)
            else:
                self.centre = [px, py]
        elif event == cv.EVENT_LBUTTONDOWN and y < ZOOM_SIZE and self.tips:   # magnified view
            x0, y0 = self.zoom_rect()
            self.tips[self.cur]["p"] = [x0 + (x - self.ov_w) / self.zoom, y0 + y / self.zoom]
            self.tips[self.cur]["ok"] = True
        self.draw()

    def key(self, k):
        """False = quit."""
        if k in (ord("q"), 27):
            return False
        if k in (13, 32):                                   # confirm
            if self.tips:
                self.tips[self.cur]["ok"] = True
                open_ = [j for j, t in enumerate(self.tips) if not t["ok"]]
                if open_:
                    self.select(open_[0])
                    return True
            self.save_event()
            if not self.go(self.i + 1):
                print("all throws done")
                return False
        elif k in (ord("d"), 0x2E0000, 8) and self.tips:     # D / Delete / Backspace
            self.tips.pop(self.cur)
            self.select(min(self.cur, len(self.tips) - 1))
        elif k == ord("a"):
            self.adding = True
        elif k == ord("b"):
            self.view = (self.view + 1) % 3
        elif k in (ord("+"), ord("=")):
            self.zoom = min(8.0, self.zoom + 1)
        elif k == ord("-"):
            self.zoom = max(1.0, self.zoom - 1)
        elif k == ord("n"):
            self.go(self.i + 1)
        elif k == ord("p"):
            self.go(self.i - 1)
        return True


def main():
    labels = load_labels()
    events = find_events("--all" in sys.argv, labels)
    if not events:
        print("nothing to label (use --all to look at labelled throws again)")
        return
    print(f"{len(events)} throws to label, {len(labels)} already labelled")
    lab = Labeller(events, labels)
    cv.namedWindow(WIN, cv.WINDOW_AUTOSIZE)
    cv.setMouseCallback(WIN, lab.mouse)
    lab.draw()
    while True:
        k = cv.waitKeyEx(50)
        if cv.getWindowProperty(WIN, cv.WND_PROP_VISIBLE) < 1:
            break
        if k == -1:
            continue
        if not lab.key(k if k > 0xFFFF else k & 0xFF):
            break
        lab.draw()
    cv.destroyAllWindows()
    print(f"{len(lab.labels)} throws labelled -> {LABELS}")


if __name__ == "__main__":
    main()
