"""
train_tips.py - train the tip AI on the tips marked with label_tips.py

    python DartCamHannes/train_tips.py                 (default: 40 rounds, ~25 min)
    python DartCamHannes/train_tips.py --epochs 100

Uses the graphics card when PyTorch sees one. The best model is saved to
DartCamHannes/dataset/tipnet.pt; the game uses it automatically from then on.

Every labelled throw goes either into training or into the test set (about 1 in 7),
so the test numbers show how well the AI does on throws it has never seen:
    detector  - how far the classic detector's tip was from your mark
    AI        - how far the AI's tip is from your mark (starting from the detector's guess)
"""

import argparse
import json
import math
import os
import random
import re
import time

import cv2 as cv
import numpy as np

import dart_ai
from dart_ai import CROP, OUT_STRIDE

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "dataset")
IMG_DIR = os.path.join(DATA_DIR, "images")
LABELS = os.path.join(DATA_DIR, "labels.json")
SIDE = CROP // OUT_STRIDE
MARGIN = 260            # px kept around the tips of a throw (room for shifts and rotation)
ANY_ANGLE = 0.25        # share of training crops turned to any angle


# ---------------------------------------------------------------------------- data
class Throw:
    """One labelled throw: the picture region around its tips, the tips, the detector guesses."""

    def __init__(self, stem, label, img_dir=IMG_DIR, cam=1):
        b = cv.imread(os.path.join(img_dir, stem + "_before.jpg"))
        a = cv.imread(os.path.join(img_dir, stem + "_after.jpg"))
        if b is None or a is None:
            raise FileNotFoundError(stem)
        # camera 1 keeps its old name (the train / test split depends on it)
        self.stem = stem if cam == 1 else f"cam{cam}_{stem}"
        self.cam = cam
        tips = np.array(label["tips"], np.float32).reshape(-1, 2)
        guesses = np.array([[float(x), float(y)] for x, y in
                            re.findall(r"tip=\((\d+),\s*(\d+)\)", label.get("info", ""))],
                           np.float32).reshape(-1, 2)
        # changed pixels: places where the detector may look (flights, barrels, shadows)
        d = cv.absdiff(a, b).max(axis=2)
        ys, xs = np.nonzero(d > 40)
        pts = [tips, guesses, np.stack([xs, ys], 1).astype(np.float32)[::50]]
        allp = np.concatenate([p for p in pts if len(p)]) if any(len(p) for p in pts) else \
            np.array([[a.shape[1] / 2, a.shape[0] / 2]], np.float32)
        h, w = a.shape[:2]
        x0 = int(max(0, allp[:, 0].min() - MARGIN)); x1 = int(min(w, allp[:, 0].max() + MARGIN))
        y0 = int(max(0, allp[:, 1].min() - MARGIN)); y1 = int(min(h, allp[:, 1].max() + MARGIN))
        self.off = np.array([x0, y0], np.float32)
        self.before, self.after = b[y0:y1, x0:x1].copy(), a[y0:y1, x0:x1].copy()
        self.tips = tips - self.off
        self.guesses = guesses - self.off if len(guesses) else guesses
        sub = (d[y0:y1, x0:x1] > 40)
        ys, xs = np.nonzero(sub)
        self.changed = np.stack([xs, ys], 1).astype(np.float32) if len(xs) else np.zeros((0, 2), np.float32)


def datasets():
    """(camera, labels.json, images folder): dataset/ is camera 1, dataset/cam2, ... the others."""
    out = [(1, LABELS, IMG_DIR)]
    for c in range(2, 5):
        d = os.path.join(DATA_DIR, f"cam{c}")
        if os.path.exists(os.path.join(d, "labels.json")):
            out.append((c, os.path.join(d, "labels.json"), os.path.join(d, "images")))
    return out


def load_throws():
    throws = []
    for cam, path, img_dir in datasets():
        with open(path, encoding="utf-8") as f:
            labels = json.load(f)
        n0 = len(throws)
        for stem, lab in sorted(labels.items()):
            try:
                throws.append(Throw(stem, lab, img_dir, cam))
            except FileNotFoundError:
                print("  missing pictures:", stem)
        print(f"  camera {cam}: {len(throws) - n0} labelled throws")
    return throws


def split(throws, test_every=7):
    """Fixed split by throw (the same throw is never in both)."""
    train, test = [], []
    for t in throws:
        h = sum(map(ord, t.stem)) % test_every
        (test if h == 0 else train).append(t)
    return train, test


# ---------------------------------------------------------------------------- samples
def make_sample(th, centre, rng, augment):
    """
    Crop around `centre` (region px) -> (input (6,CROP,CROP), target (SIDE*SIDE+1,), tip in crop or None)
    """
    if augment:
        # mostly as the camera saw it (+-30 deg), sometimes turned to any angle: cameras from
        # other sides see the darts turned (the game also turns them upright, see dart_ai.py)
        ang = math.radians(rng.uniform(-30, 30) if rng.random() < 1.0 - ANY_ANGLE else rng.uniform(-180, 180))
        sc = math.exp(rng.uniform(math.log(0.7), math.log(1.45)))
        flip = rng.random() < 0.5
    else:
        ang, sc, flip = 0.0, 1.0, False
    c, s = math.cos(ang) * sc, math.sin(ang) * sc
    A = np.array([[c, -s], [s, c]], np.float32)
    if flip:
        A = A @ np.array([[-1, 0], [0, 1]], np.float32)
    t = np.array([CROP / 2, CROP / 2], np.float32) - A @ centre
    M = np.hstack([A, t[:, None]]).astype(np.float32)
    b = cv.warpAffine(th.before, M, (CROP, CROP), flags=cv.INTER_LINEAR, borderMode=cv.BORDER_REFLECT)
    a = cv.warpAffine(th.after, M, (CROP, CROP), flags=cv.INTER_LINEAR, borderMode=cv.BORDER_REFLECT)
    if augment:
        b, a = photometric(b, a, rng)
    x = dart_ai.to_input(b, a)
    # the tip closest to the centre that lies well inside the crop is the target
    target = np.zeros(SIDE * SIDE + 1, np.float32)
    tip = None
    if len(th.tips):
        p = th.tips @ A.T + t
        inside = (p[:, 0] > 6) & (p[:, 0] < CROP - 6) & (p[:, 1] > 6) & (p[:, 1] < CROP - 6)
        if inside.any():
            q = p[inside]
            tip = q[np.argmin(((q - CROP / 2) ** 2).sum(1))]
    if tip is None:
        target[-1] = 1.0
    else:
        gx, gy = (tip[0] - 0.5) / OUT_STRIDE, (tip[1] - 0.5) / OUT_STRIDE
        yy, xx = np.mgrid[0:SIDE, 0:SIDE]
        g = np.exp(-((xx - gx) ** 2 + (yy - gy) ** 2) / (2 * 1.0 ** 2))
        target[:-1] = (g / g.sum()).ravel()
    return x, target, tip


def photometric(b, a, rng):
    b = b.astype(np.float32); a = a.astype(np.float32)
    gain, bias = rng.uniform(0.7, 1.3), rng.uniform(-25, 25)
    b = b * gain + bias
    a = a * gain + bias
    a = a * rng.uniform(0.95, 1.05) + rng.uniform(-6, 6)          # light change between pictures
    col = np.array([rng.uniform(0.92, 1.08) for _ in range(3)], np.float32)
    b *= col; a *= col
    if rng.random() < 0.3:
        k = rng.choice([3, 5])
        b = cv.GaussianBlur(b, (k, k), 0); a = cv.GaussianBlur(a, (k, k), 0)
    n = rng.uniform(0, 5)
    b += np.random.normal(0, n, b.shape).astype(np.float32)
    a += np.random.normal(0, n, a.shape).astype(np.float32)
    return np.clip(b, 0, 255).astype(np.uint8), np.clip(a, 0, 255).astype(np.uint8)


def random_centre(th, rng):
    """Where the crop is centred: near a tip (like a detector guess) or somewhere on the dart."""
    r = rng.random()
    if len(th.tips) and r < 0.75:
        tip = th.tips[rng.randrange(len(th.tips))]
        if rng.random() < 0.6:
            off = np.array([rng.gauss(0, 8), rng.gauss(0, 8)], np.float32)
        else:
            off = np.array([rng.uniform(-60, 60), rng.uniform(-60, 60)], np.float32)
        return tip + off
    if len(th.guesses) and r < 0.85:
        return th.guesses[rng.randrange(len(th.guesses))] + np.float32([rng.gauss(0, 5), rng.gauss(0, 5)])
    if len(th.changed):
        return th.changed[rng.randrange(len(th.changed))].copy()
    h, w = th.after.shape[:2]
    return np.array([rng.uniform(0, w), rng.uniform(0, h)], np.float32)


# ---------------------------------------------------------------------------- testing
def evaluate(net, throws, device):
    """Detector guess vs AI, on the detector's own guesses and on fixed shifted crops."""
    import torch
    net.eval()
    det_err, ai_err, kept = [], [], 0
    shift_err = []
    rng = random.Random(1)
    batches = []
    for th in throws:
        for tip in th.tips:
            # the detector's guess for this dart (the nearest logged guess)
            if len(th.guesses):
                g = th.guesses[np.argmin(((th.guesses - tip) ** 2).sum(1))]
                if np.hypot(*(g - tip)) < 80:
                    batches.append(("det", th, g, tip))
            for _ in range(4):
                g = tip + np.float32([rng.uniform(-40, 40), rng.uniform(-40, 40)])
                batches.append(("shift", th, g, tip))
    with torch.no_grad():
        for kind, th, g, tip in batches:
            x, _, _ = make_sample(th, g, rng, augment=False)
            out = net(torch.from_numpy(x[None]).to(device)).float().cpu().numpy()[0]
            (cx, cy), conf, p_none = dart_ai.decode(out)
            p = np.float32([cx, cy]) - CROP / 2 + g         # crop px -> region px (no rotation)
            ok = p_none <= 0.5 and conf >= dart_ai.TipAI.min_conf
            e = float(np.hypot(*(p - tip)))
            if kind == "det":
                det_err.append(float(np.hypot(*(g - tip))))
                ai_err.append(e if ok else det_err[-1])
                kept += ok
            else:
                shift_err.append(e if ok else 99.0)
    net.train()
    r = {}
    if det_err:
        d, a = np.array(det_err), np.array(ai_err)
        r.update(n=len(d), det_median=float(np.median(d)), ai_median=float(np.median(a)),
                 det_within3=float((d <= 3).mean()), ai_within3=float((a <= 3).mean()),
                 ai_used=kept / len(d))
    if shift_err:
        s = np.array(shift_err)
        r.update(shift_median=float(np.median(s)), shift_within3=float((s <= 3).mean()))
    return r


# ---------------------------------------------------------------------------- training
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs", type=int, default=40)
    ap.add_argument("--steps", type=int, default=100, help="batches per round")
    ap.add_argument("--batch", type=int, default=48)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--out", default=dart_ai.MODEL_FILE)
    args = ap.parse_args()

    import torch
    device = "cuda" if torch.cuda.is_available() else "cpu"
    throws = load_throws()
    train, test = split(throws)
    n_tips = sum(len(t.tips) for t in throws)
    print(f"{len(throws)} labelled throws, {n_tips} tips -> {len(train)} for training, "
          f"{len(test)} for testing   (device: {device})")
    if not train:
        print("not enough labelled throws - mark some tips with label_tips.py first")
        return

    net = build_and_move(device)
    opt = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=1e-4)
    total = args.epochs * args.steps
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=args.lr, total_steps=total, pct_start=0.1)
    use_amp = device == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
    rng = random.Random(0)
    weights = np.array([max(1, len(t.tips)) for t in train], np.float64)
    weights /= weights.sum()
    best, best_key = None, None
    t0 = time.time()
    for ep in range(args.epochs):
        losses = []
        for _ in range(args.steps):
            xs, ts = [], []
            for _ in range(args.batch):
                th = train[np.random.choice(len(train), p=weights)]
                x, tg, _ = make_sample(th, random_centre(th, rng), rng, augment=True)
                xs.append(x); ts.append(tg)
            x = torch.from_numpy(np.stack(xs)).to(device)
            tg = torch.from_numpy(np.stack(ts)).to(device)
            with torch.autocast(device_type="cuda", enabled=use_amp):
                logits = net(x)
            loss = -(tg * torch.log_softmax(logits.float(), 1)).sum(1).mean()
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.step(opt)
            scaler.update()
            sched.step()
            losses.append(float(loss.detach()))
        msg = f"round {ep + 1:3d}/{args.epochs}  loss {np.mean(losses):.3f}  {time.time() - t0:5.0f}s"
        if test and ((ep + 1) % 5 == 0 or ep + 1 == args.epochs):
            r = evaluate(net, test, device)
            if "ai_median" in r:
                msg += (f"   test: detector {r['det_median']:.1f}px ({r['det_within3']:.0%} <=3px)"
                        f"  AI {r['ai_median']:.1f}px ({r['ai_within3']:.0%} <=3px, used {r['ai_used']:.0%})")
            if "shift_median" in r:
                msg += f"  shifted crops {r['shift_median']:.1f}px"
            key = r.get("shift_median", 99) + r.get("ai_median", 0)
            if best_key is None or key < best_key:
                best_key = key
                best = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
                msg += "  *"
        print(msg, flush=True)
    if best is None:
        best = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    torch.save({"state": best, "info": {"throws": len(throws), "tips": n_tips,
                                        "time": time.strftime("%Y-%m-%d %H:%M")}}, args.out)
    print("saved", args.out)


def build_and_move(device):
    net = dart_ai.build_net()
    return net.to(device)


if __name__ == "__main__":
    main()
