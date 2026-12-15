"""
dart_ai.py - the tip AI: a small neural network that finds the exact dart tip

The classic detector (detection.py) finds the darts and guesses where each tip is. The AI
then looks at a CROP x CROP px piece of the picture around that guess - before AND after
the throw, so it sees what changed - and answers with a heat map of where the tip is.
The strongest spot (refined to a fraction of a px) becomes the new tip. Besides the heat map
the network has one "no tip in this piece" output; when that wins, or the network is unsure,
the detector's own tip is kept.

    TipAI.load()                 -> the trained model (dataset/tipnet.pt) or None
    ai.refine(before, after, (x, y)) -> (x, y, confidence) or None

Training: train_tips.py, with the tips marked in label_tips.py.
"""

import math
import os
import threading

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_FILE = os.path.join(HERE, "dataset", "tipnet.pt")
_NET_LOCK = threading.Lock()

CROP = 160          # input size in px (full resolution)
OUT_STRIDE = 2      # the heat map has half the resolution of the input


def _torch():
    import torch
    import torch.nn as nn
    return torch, nn


def build_net():
    torch, nn = _torch()

    def block(cin, cout, stride=1):
        return nn.Sequential(
            nn.Conv2d(cin, cout, 3, stride, 1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True),
            nn.Conv2d(cout, cout, 3, 1, 1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True))

    class TipNet(nn.Module):
        """Small U-Net: 6 x 160 x 160 (before + after) -> heat map 80 x 80 + 'no tip' logit."""

        def __init__(self):
            super().__init__()
            self.e1 = block(6, 32)            # 160
            self.e2 = block(32, 48, 2)        # 80
            self.e3 = block(48, 96, 2)        # 40
            self.e4 = block(96, 160, 2)       # 20
            self.e5 = block(160, 224, 2)      # 10
            self.up4 = nn.ConvTranspose2d(224, 160, 2, 2)
            self.d4 = block(320, 160)
            self.up3 = nn.ConvTranspose2d(160, 96, 2, 2)
            self.d3 = block(192, 96)
            self.up2 = nn.ConvTranspose2d(96, 48, 2, 2)
            self.d2 = block(96, 48)
            self.head = nn.Conv2d(48, 1, 1)
            self.none = nn.Sequential(nn.AdaptiveAvgPool2d(1), nn.Flatten(), nn.Linear(224, 1))

        def forward(self, x):
            e1 = self.e1(x)
            e2 = self.e2(e1)
            e3 = self.e3(e2)
            e4 = self.e4(e3)
            e5 = self.e5(e4)
            d4 = self.d4(torch.cat([self.up4(e5), e4], 1))
            d3 = self.d3(torch.cat([self.up3(d4), e3], 1))
            d2 = self.d2(torch.cat([self.up2(d3), e2], 1))
            heat = self.head(d2).flatten(1)                  # (N, 80*80) logits
            return torch.cat([heat, self.none(e5)], 1)       # last column: "no tip"

    return TipNet()


def to_input(before_crop, after_crop):
    """Two BGR uint8 crops -> float32 array (6, H, W), roughly zero centred."""
    x = np.concatenate([before_crop, after_crop], axis=2).astype(np.float32) / 255.0 - 0.5
    return np.ascontiguousarray(x.transpose(2, 0, 1))


def cut(img, cx, cy, size=CROP):
    """size x size piece of img centred on (cx, cy) (outside the picture: black)."""
    import cv2 as cv
    x0, y0 = int(round(cx)) - size // 2, int(round(cy)) - size // 2
    M = np.float32([[1, 0, -x0], [0, 1, -y0]])
    return cv.warpAffine(img, M, (size, size), flags=cv.INTER_NEAREST,
                         borderMode=cv.BORDER_CONSTANT), x0, y0


def upright_rotation(direction, limit_deg=None):
    """2x2 rotation that turns a dart pointing in `direction` (image, flight -> tip) to point
    straight down - the way the AI saw darts in training (camera 1 looks from above, flights
    above the tips; training added +-30 deg). None when the dart already points down enough
    (then the crop is cut exactly as before)."""
    if direction is None:
        return None
    dx, dy = float(direction[0]), float(direction[1])
    if math.hypot(dx, dy) < 1e-9:
        return None
    a = math.atan2(dx, dy)                       # 0 = pointing down (+y)
    if abs(math.degrees(a)) <= (UPRIGHT_LIMIT if limit_deg is None else limit_deg):
        return None
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s], [s, c]], np.float32)


def cut_rotated(img, cx, cy, A, size=CROP):
    """size x size piece of img around (cx, cy), turned by A. Returns (crop, t): crop px q and
    image px p are related by q = A @ p + t."""
    import cv2 as cv
    t = np.array([size / 2, size / 2], np.float32) - A @ np.array([cx, cy], np.float32)
    M = np.hstack([A, t[:, None]]).astype(np.float32)
    return cv.warpAffine(img, M, (size, size), flags=cv.INTER_LINEAR, borderMode=cv.BORDER_CONSTANT), t


UPRIGHT_LIMIT = 50.0     # deg: darts tilted more than this from "down" are turned for the AI


def decode(logits):
    """
    Network output (numpy, one sample) -> (x, y) in crop px, confidence, p_none.
    The position is the centre of mass of the probability around the strongest spot.
    """
    side = CROP // OUT_STRIDE
    z = logits - logits.max()
    p = np.exp(z)
    p /= p.sum()
    p_none = float(p[-1])
    heat = p[:-1].reshape(side, side)
    iy, ix = np.unravel_index(int(np.argmax(heat)), heat.shape)
    y0, y1 = max(0, iy - 2), min(side, iy + 3)
    x0, x1 = max(0, ix - 2), min(side, ix + 3)
    w = heat[y0:y1, x0:x1]
    conf = float(w.sum())
    gy, gx = np.mgrid[y0:y1, x0:x1]
    fy = float((w * gy).sum() / w.sum())
    fx = float((w * gx).sum() / w.sum())
    # heat map cell centres: cell i covers input px [2i, 2i+2) -> centre 2i + 0.5 (px centres)
    return (fx * OUT_STRIDE + 0.5, fy * OUT_STRIDE + 0.5), conf, p_none


class TipAI:
    min_conf = 0.35          # probability mass at the found spot needed to trust it
    max_move = 70.0          # px - farther than this from the guess: not trusted

    def __init__(self, net, device, info=None):
        self.net, self.device, self.info = net, device, info or {}

    @classmethod
    def load(cls, path=MODEL_FILE):
        """The trained model, or None (no model file, or PyTorch not installed)."""
        if not os.path.exists(path):
            return None
        try:
            torch, _ = _torch()
        except ImportError:
            return None
        device = "cuda" if torch.cuda.is_available() else "cpu"
        data = torch.load(path, map_location=device, weights_only=False)
        net = build_net()
        net.load_state_dict(data["state"])
        net.to(device).eval()
        return cls(net, device, data.get("info"))

    def predict(self, before, after, points, directions=None):
        """For every guessed tip in points: ((x, y), confidence, p_none) in image px.
        directions: the dart direction (flight -> tip) of every point, or None. A dart that does
        not point down (another camera angle than in training) is turned upright for the AI."""
        torch, _ = _torch()
        if not len(points):
            return []
        if directions is None:
            directions = [None] * len(points)
        xs, maps = [], []
        for (gx, gy), u in zip(points, directions):
            A = upright_rotation(u)
            if A is None:
                b, x0, y0 = cut(before, gx, gy)
                a, _, _ = cut(after, gx, gy)
                maps.append(("shift", (x0, y0)))
            else:
                b, t = cut_rotated(before, gx, gy, A)
                a, _ = cut_rotated(after, gx, gy, A)
                maps.append(("rot", (A, t)))
            xs.append(to_input(b, a))
        with _NET_LOCK, torch.no_grad():         # several cameras may ask at the same time
            out = self.net(torch.from_numpy(np.stack(xs)).to(self.device)).float().cpu().numpy()
        res = []
        for o, (kind, m) in zip(out, maps):
            (cx, cy), conf, p_none = decode(o)
            if kind == "shift":
                res.append(((m[0] + cx, m[1] + cy), conf, p_none))
            else:
                A, t = m
                x, y = A.T @ (np.array([cx, cy], np.float32) - t)       # crop px -> image px
                res.append(((float(x), float(y)), conf, p_none))
        return res

    def refine(self, before, after, guess):
        """Better tip for one guess: (x, y, confidence), or None when the AI is not sure."""
        (x, y), conf, p_none = self.predict(before, after, [guess])[0]
        if p_none > 0.5 or conf < self.min_conf or math.dist((x, y), guess) > self.max_move:
            return None
        return x, y, conf
