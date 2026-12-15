"""
detection.py - find new darts by comparing a camera frame before and after a throw.

How it works
------------
1. difference image of the two frames (blurred, global brightness change removed)
2. the strongest blob of change is the flight of the new dart
3. the straight shaft that leaves the flight is found by trying all directions
4. the shaft is followed (with a lower threshold, small gaps allowed) to where it ends
   -> that end is the tip, where the dart sits in the board
5. the tip is mapped to board coordinates with the calibration and scored

Several new darts in one image pair are found one after the other (their pixels are
removed after each one), so it also works when a throw was missed.

Run this file directly to test it on the photo pairs in samples/pairs:
    python detection.py
"""
import math
import os
import threading

import cv2 as cv
import numpy as np

import board

HERE = os.path.dirname(os.path.abspath(__file__))


class Dart:
    def __init__(self, tip, flight, direction, length, strength):
        self.tip = tip                # (x, y) image pixels
        self.flight = flight          # (x, y) image pixels, centre of the flight blob
        self.direction = direction    # unit vector flight -> tip
        self.length = length          # px
        self.strength = strength      # how clear the detection was (mask pixels on the shaft)
        self.board_xy = None          # board coordinates (set by the detector if calibrated)
        self.hit = None               # board.Hit
        self.has_flight = True        # False: only a piece of shaft was seen
        # filled in by the tip AI (if it ran)
        self.tip_detector = None      # the classic detector's tip before the AI moved it
        self.ai_tip = None            # where the AI put the tip
        self.ai_conf = None           # AI confidence (0..1)
        self.ai_p_none = None         # AI probability of "no tip here"
        self.ai_used = False          # True: tip == ai_tip
        self.ai_searched = False      # the AI rejected the tip and searched along the line
        self.ai_found_by_search = False
        self.weak = False             # little change and no flight: only kept if the AI confirms it

    def __repr__(self):
        return f"Dart(tip=({self.tip[0]:.0f},{self.tip[1]:.0f}), {self.hit})"


class DartDetector:
    def __init__(self, calibration=None):
        self._lock = threading.Lock()
        self.calib = calibration
        # tuning
        self.blur_sigma = 1.5
        self.min_threshold = 16          # minimum colour difference that counts as change
        self.noise_factor = 6.0          # threshold = max(min_threshold, noise_factor * noise)
        self.low_factor = 0.6            # threshold used while following the shaft
        self.min_flight_area = 400       # px (at 1080p) - smaller blobs are ignored as noise
        self.corridor = 4                # half width of the shaft search corridor (px)
        self.max_gap = 12                # px of shaft that may be invisible
        self.max_darts = 3
        self.long_gaps = True            # bridge long invisible shaft parts if the dart is too short
        # The wire check (hidden / visible silver wires) put tips onto the wire in real
        # games: the thin point leaves the wire half visible. Off until it is better.
        self.use_wire_check = False
        # Shadows of the darts on the board (seen from a higher camera) are removed from the
        # change images, so they are neither taken for a dart nor pull the shaft line aside.
        self.use_shadow_mask = True
        # The tip AI (dart_ai.py) places the tips exactly once it is trained
        # (dataset/tipnet.pt). None = load on first use, False = not available.
        self.use_tip_ai = True
        self.tip_ai = None

    # ------------------------------------------------------------------
    def difference(self, before, after):
        """Per-pixel colour difference (uint8) with the global brightness change removed."""
        a = cv.GaussianBlur(before, (0, 0), self.blur_sigma).astype(np.int16)
        b = cv.GaussianBlur(after, (0, 0), self.blur_sigma).astype(np.int16)
        d = b - a
        # remove a global exposure shift (auto exposure of the phone camera)
        for c in range(3):
            d[:, :, c] -= np.int16(np.median(d[::4, ::4, c]))
        d = np.abs(d)
        # per-channel maximum (much faster than d.max(axis=2), same result)
        return np.maximum(np.maximum(d[:, :, 0], d[:, :, 1]), d[:, :, 2]).clip(0, 255).astype(np.uint8)

    def align(self, before, after, max_shift=12.0):
        """
        Shift `before` onto `after` when the board or the camera moved a little (pulling
        darts out, a bump). Without this every wire and number shows up as a change.
        """
        g1 = cv.cvtColor(before, cv.COLOR_BGR2GRAY).astype(np.float32)
        g2 = cv.cvtColor(after, cv.COLOR_BGR2GRAY).astype(np.float32)
        if self.calib is not None:
            # bounding box of the dart region: cached with the region (np.nonzero on a 1080p mask
            # costs several ms and the region only changes with the calibration)
            region = self.dart_region(after.shape)
            if getattr(self, "_align_box_of", None) is not region:
                ys, xs = np.nonzero(region)
                self._align_box = (ys.min(), ys.max() + 1, xs.min(), xs.max() + 1) if len(xs) else None
                self._align_box_of = region
            if self._align_box is not None:
                y0, y1, x0, x1 = self._align_box
                g1, g2 = g1[y0:y1, x0:x1], g2[y0:y1, x0:x1]
        wkey = (g1.shape[1], g1.shape[0])
        if getattr(self, "_hann_key", None) != wkey:
            self._hann_key, self._hann = wkey, cv.createHanningWindow(wkey, cv.CV_32F)
        win = self._hann
        (dx, dy), resp = cv.phaseCorrelate(g1, g2, win)
        if math.hypot(dx, dy) < 0.3 or math.hypot(dx, dy) > max_shift or resp < 0.05:
            return before
        M = np.float32([[1, 0, dx], [0, 1, dy]])
        return cv.warpAffine(before, M, (before.shape[1], before.shape[0]),
                             flags=cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE)

    # bent-shaft fit: half width (px), largest offset of the barrel from the line (px),
    # largest angle between barrel and line (deg)
    wide_fit = (22, 30, 15)

    def _refine_axis(self, m, u, end, s):
        """
        The line from the flight to the tip can be tilted a little (the flight is not
        symmetric), then it misses the thin point by a few px at the tip. Barrel and point
        are perfectly straight: fit the line to the centre of the change across the line
        over the last part of the dart. Returns (m, u) of the better line.
        """
        if getattr(self, "_raw_s", None) is None:
            return m, u
        # normal case: a small correction close to the line
        narrow = self._axis_fit(m, u, end, s, width=12, max_c=10, max_tilt=6, core=False)
        # bent shaft: the barrel can be ~20 px beside the line from the flight
        wide = self._axis_fit(m, u, end, s, width=self.wide_fit[0], max_c=self.wide_fit[1],
                              max_tilt=self.wide_fit[2], core=True)
        if wide is not None:
            wide = self._axis_fit(*wide, end, s, width=12, max_c=10, max_tilt=6, core=False) or wide
            p = m + u * end
            mw, uw = wide
            if abs(float((p - mw) @ np.array([-uw[1], uw[0]]))) > 10 * s and \
                    float(uw @ u) > math.cos(math.radians(self.wide_fit[2] + 2)):
                return wide
        return narrow if narrow is not None else (m, u)

    def _axis_fit(self, m, u, end, s, width, max_c, max_tilt, core):
        """One robust fit of the shaft centre line near the tip, or None."""
        raw = self._raw_s
        perp = np.array([-u[1], u[0]])
        offs = np.arange(-width, width + 0.5, 1.0) * s
        ks, cs = [], []
        for k in np.arange(end - 90 * s, end - 1.0, 2.0):
            pts = m[None, :] + u[None, :] * k + perp[None, :] * offs[:, None]
            v = self._sample(raw, pts)
            peak = v.max()
            if peak < 30:
                continue
            if core:
                # only the connected bright part around the peak (ignores other objects)
                j = int(np.argmax(v))
                a_, b_ = j, j
                while a_ > 0 and v[a_ - 1] > 0.5 * peak:
                    a_ -= 1
                while b_ < len(v) - 1 and v[b_ + 1] > 0.5 * peak:
                    b_ += 1
                w = v[a_:b_ + 1] - 0.5 * peak
                c = float((w * offs[a_:b_ + 1]).sum() / max(w.sum(), 1e-6))
            else:
                w = np.clip(v - 0.5 * peak, 0, None)
                c = float((w * offs).sum() / w.sum())
            if abs(c) > max_c * s:
                continue
            ks.append(k), cs.append(c)
        if len(ks) < 10:
            return None
        ks, cs = np.array(ks), np.array(cs)
        ws = np.ones_like(ks)
        for _ in range(4):                              # robust line fit c = a*k + b
            A = np.column_stack([ks, np.ones_like(ks)]) * ws[:, None]
            a, b = np.linalg.lstsq(A, cs * ws, rcond=None)[0]
            r = cs - (a * ks + b)
            sig = 1.4826 * np.median(np.abs(r)) + 0.3
            ws = 1.0 / np.maximum(1.0, np.abs(r) / (2 * sig))
        if abs(a) > math.tan(math.radians(max_tilt)):
            return None                                 # implausible
        v = u + a * perp
        v /= np.linalg.norm(v)
        return m + perp * b, v

    # shortest steel point seen past the barrel end, in board units (~9.5 mm)
    min_point = 0.056
    # usual visible point length, and from which length on the point must really be seen
    # (median change along it >= weak_point) - otherwise the usual length is taken
    typical_point = 0.066
    max_point = 0.18
    min_barrel = 0.05         # shortest visible barrel piece taken as the barrel
    barrel_search = 0.45       # how far back from the tip the barrel end is searched
    long_point = 0.10
    weak_point = 25.0
    weak_point_side = 1.5      # ... and at least this many times the change beside the line

    def _point_check(self, m, u, end, lateral, s):
        """
        The barrel is wide and its end always shows clearly; the thin point can disappear
        (black point on a black field). The tip is at least one point length past the end
        of the barrel - the calibration says how long that is at this place in the picture.
        """
        if self.calib is None or getattr(self, "_raw_s", None) is None:
            return end
        perp = np.array([-u[1], u[0]])
        base = np.asarray(m, float) + perp * lateral
        unit = self._projected_length(base + u * end, 1.0)
        if not unit:
            return end
        ks = np.arange(end - max(90 * s, self.barrel_search * unit), end + 0.5, 1.0)
        offs = np.arange(-10, 10.5, 1.0) * s
        P = base[None, None, :] + ks[:, None, None] * u + offs[None, :, None] * perp
        v = self._sample(self._raw_s, P.reshape(-1, 2)).reshape(P.shape[:2])
        wide = (v > 30).sum(axis=1) >= 12               # barrel (or flight) width: >= 12*s px
        # the barrel is long; short wide patches (a wire or ring edge lighting up) are not it
        run = int(round(max(9 * s, self.min_barrel * unit)))
        barrel_end = None
        for i in range(len(ks) - 1, run - 2, -1):        # last run of wide samples
            if wide[max(0, i - run + 1):i + 1].all():
                barrel_end = float(ks[i])
                break
        if barrel_end is None:
            return end
        end = max(end, barrel_end + self.min_point * unit)
        end = min(end, barrel_end + self.max_point * unit)     # no point is longer
        if end - barrel_end > self.long_point * unit:
            # a long point must be visible along its length; a dark point over a black
            # field is not, and then the trace runs on into noise (wires, ring edges)
            kk = np.arange(barrel_end + 0.03 * unit, end, 1.0)

            def along(shift):
                lat = (shift + np.arange(-2.5, 2.6, 0.5)) * s
                Q = base[None, None, :] + kk[:, None, None] * u + lat[None, :, None] * perp
                return float(np.median(self._sample(self._raw, Q.reshape(-1, 2))
                                       .reshape(Q.shape[:2]).max(axis=1)))
            on = along(0.0)
            # the same noise (wires, ring edges, camera noise) shows beside the line too
            side = max(along(-9.0), along(9.0)) if self.weak_point_side else 0.0
            if on < self.weak_point or on < self.weak_point_side * side:
                end = barrel_end + self.typical_point * unit
        return end

    @staticmethod
    def raw_difference(before, after):
        """Like difference(), but without the blur: keeps the thin steel point sharp (float32)."""
        d = after.astype(np.int16) - before.astype(np.int16)
        for c in range(3):
            d[:, :, c] -= np.int16(np.median(d[::4, ::4, c]))
        d = np.abs(d)
        return np.maximum(np.maximum(d[:, :, 0], d[:, :, 1]), d[:, :, 2]).astype(np.float32)

    def _refine_tip(self, m, u, end, lateral, hw, s):
        """
        Exact position (along the shaft line m + k*u) where the point ends.

        The corridor test that finds `end` reaches hw px beyond the real end and the blurred
        difference image is wider than the point, so `end` lies a few px too far. Here the
        unblurred difference is sampled along the point and the tip is put where the change
        drops to half way between "point" and "background" (sub-pixel).
        """
        raw = getattr(self, "_raw", None)
        fallback = max(0.0, end - hw - 1.0)
        if raw is None:
            return fallback
        perp = np.array([-u[1], u[0]])
        step = 0.5
        ks = np.arange(end - 30 * s, end + 14 * s, step, dtype=np.float32)
        lats = (lateral + np.arange(-2.5 * s, 2.5 * s + 1e-6, 0.5)).astype(np.float32)
        X = (m[0] + u[0] * ks[None, :] + perp[0] * lats[:, None]).astype(np.float32)
        Y = (m[1] + u[1] * ks[None, :] + perp[1] * lats[:, None]).astype(np.float32)
        vals = cv.remap(raw, X, Y, cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE)
        prof = vals.max(axis=0)
        prof = np.convolve(np.pad(prof, 1, mode="edge"), [0.25, 0.5, 0.25], mode="valid")
        inside = (ks > end - 22 * s) & (ks < end - 6 * s)
        outside = ks > end + 5 * s
        if inside.sum() < 4 or outside.sum() < 4:
            return fallback
        ref = float(np.percentile(prof[inside], 60))
        bg = float(np.median(prof[outside]))
        if ref - bg < 10:
            return fallback
        half = bg + 0.5 * (ref - bg)
        # walk from the point outwards; short dips (a wire, a dark spot) are allowed
        start = np.nonzero(inside & (prof > half))[0]
        if start.size == 0:
            return fallback
        i = int(start[0])
        last, gap = i, 0
        max_gap = int(round(3 * s / step))
        while i < len(ks):
            if prof[i] > half:
                last, gap = i, 0
            else:
                gap += 1
                if gap > max_gap:
                    break
            i += 1
        if last + 1 < len(ks) and prof[last] != prof[last + 1]:
            frac = (prof[last] - half) / (prof[last] - prof[last + 1])
            return float(ks[last] + step * min(1.0, max(0.0, frac)))
        return float(ks[last])

    @staticmethod
    def _sample(img, pts):
        """Bilinear values of img at the (N, 2) float points."""
        pts = np.asarray(pts, np.float32).reshape(-1, 1, 2)
        return cv.remap(img, pts[:, :, 0].copy(), pts[:, :, 1].copy(), cv.INTER_LINEAR,
                        borderMode=cv.BORDER_REPLICATE).ravel()

    def _wire_crossings(self, m, u, base, ks):
        """
        Where the image line base + k*u crosses a wire of the board (rings and the radial
        wires between the sectors). Returns a list of (k, image direction of the wire).
        """
        pts = base[None, :] + ks[:, None] * u[None, :]
        b = self.calib.to_board(pts)
        r = np.hypot(b[:, 0], b[:, 1])
        ang = np.degrees(np.arctan2(b[:, 0], -b[:, 1])) % 360.0
        out = []

        def wire_dir(bx, by, tx, ty):
            e = 0.004
            p = self.calib.to_image(np.array([[bx - tx * e, by - ty * e], [bx + tx * e, by + ty * e]]))
            d = p[1] - p[0]
            return d / (np.linalg.norm(d) + 1e-12)

        for R in board.RINGS.values():
            f = r - R
            for i in np.nonzero(np.sign(f[:-1]) * np.sign(f[1:]) < 0)[0]:
                t = f[i] / (f[i] - f[i + 1])
                k = ks[i] + t * (ks[i + 1] - ks[i])
                bx, by = b[i] + t * (b[i + 1] - b[i])
                rr = math.hypot(bx, by) + 1e-12
                out.append((float(k), wire_dir(bx, by, -by / rr, bx / rr)))
        ok = (r > board.RINGS["outer_bull"]) & (r < board.RINGS["double_out"])
        for a in board.sector_boundary_angles():
            f = (ang - a + 180.0) % 360.0 - 180.0
            for i in np.nonzero((np.sign(f[:-1]) * np.sign(f[1:]) < 0) & (np.abs(f[:-1]) < 20)
                                & ok[:-1] & ok[1:])[0]:
                t = f[i] / (f[i] - f[i + 1])
                k = ks[i] + t * (ks[i + 1] - ks[i])
                dx, dy = board.direction(a)
                bx, by = b[i] + t * (b[i + 1] - b[i])
                out.append((float(k), wire_dir(bx, by, dx, dy)))
        return sorted(out, key=lambda c: c[0])

    def _wire_check(self, m, u, end, lateral, s):
        """
        The silver wires tell whether the point reaches over them: where the black point
        is in front of a wire, the wire is hidden (bright before, dark after) while the
        board right beside the point is unchanged. Where the wire is still visible on the
        line, the point cannot reach past it.
        Returns the corrected end position along the line.
        """
        if self.calib is None or getattr(self, "_gray_before", None) is None:
            return end
        perp = np.array([-u[1], u[0]])
        base = np.asarray(m, float) + perp * lateral
        ks = np.arange(end - 30 * s, end + 30 * s, 0.5)
        gb, ga, raw = self._gray_before, self._gray_after, self._raw
        side = 8 * s
        hidden, visible = [], []
        for kc, wd in self._wire_crossings(m, u, base, ks):
            if abs(float(wd @ u)) > math.cos(math.radians(30)):
                continue                       # wire runs along the dart: tells nothing
            # the wire is a few px wide and the calibration ~1-2 px exact: find it as a thin
            # bright ridge in the 'before' picture. Next to the cream fields a silver wire
            # hardly stands out - then this wire tells nothing.
            w = int(round(3 * s / 0.5))                     # ridge half width in samples
            kk = np.arange(kc - 4 * s - 3 * s, kc + 4 * s + 3 * s + 1e-6, 0.5)
            lat = np.arange(-1.5, 1.51, 0.75) * max(1.0, s)
            P = base[None, None, :] + kk[:, None, None] * u + lat[None, :, None] * perp
            vb = self._sample(gb, P.reshape(-1, 2)).reshape(P.shape[:2])
            va = self._sample(ga, P.reshape(-1, 2)).reshape(P.shape[:2])
            prof = np.median(vb, axis=1)
            idx = np.arange(w, len(kk) - w)
            ridge = prof[idx] - np.maximum(prof[idx - w], prof[idx + w])
            j = int(idx[np.argmax(ridge)])
            contrast = float(ridge.max())
            if contrast < 15:
                continue
            k_w = float(kk[j])
            sl = slice(max(0, j - 2), j + 3)                # the wire itself (+-1 px)
            drop = float(np.median(vb[sl] - va[sl], axis=0).max())   # how much darker it got
            change = float(self._sample(raw, P[sl].reshape(-1, 2)).max())
            # the same wire a little beside the dart: was it changed as well (shadow)?
            q = base + u * k_w
            side_pts = np.array([q + wd * side, q - wd * side, q + wd * 2 * side, q - wd * 2 * side])
            side_change = float(np.median(self._sample(raw, side_pts)))
            if drop > max(25.0, 0.5 * contrast) and side_change < 15:
                hidden.append(k_w)
            elif change < max(12.0, 0.3 * contrast) and side_change < 15:
                visible.append(k_w)
        new_end = end
        # a visible wire between the barrel and the tip: the tip is before that wire
        before_tip = [k for k in visible if end - 25 * s < k < new_end]
        if before_tip:
            new_end = min(before_tip) - 1.5
        # a hidden wire just past the tip (and no visible wire in between): the tip is beyond it
        for k in hidden:
            if new_end < k < end + 25 * s and not any(new_end < v < k for v in visible):
                new_end = k + 1.5
        return new_end

    def threshold_for(self, diff):
        noise = 1.4826 * np.median(diff[::3, ::3]) + 1.0
        return max(self.min_threshold, self.noise_factor * noise)

    # The pixel tuning values were chosen for a board of this radius (px) in a 1920x1080 picture.
    TUNED_BOARD_RADIUS = 318.0

    def _size_scale(self, w, h):
        """Factor for all pixel tuning values: how big the board (and so a dart) is in the picture
        compared with the setup the values were tuned on. Falls back to the resolution alone."""
        key = (w, h, id(self.calib), self.calib.G.tobytes())
        if getattr(self, "_scale_key", None) != key:
            res = math.sqrt(h * w / (1920 * 1080))
            try:
                a = np.linspace(0, 2 * np.pi, 72, endpoint=False)
                pts = self.calib.to_image(np.stack([np.cos(a), np.sin(a)], axis=1)).astype(np.float32)
                pts *= w / float(self.calib.image_size[0])
                radius = math.sqrt(abs(cv.contourArea(pts)) / math.pi)
                scale = radius / self.TUNED_BOARD_RADIUS
                if not 0.3 < scale / res < 3.0:
                    scale = res
            except Exception:
                scale = res
            self._scale_key, self._scale = key, scale
        return self._scale

    @staticmethod
    def shadow_mask(before, after, s=1.0):
        """
        uint8 mask of areas that only got a bit darker: a shadow. A shadow darkens every
        colour channel by a similar, moderate factor; a dart (black barrel, coloured flight,
        steel point) changes the colour much more. Thin lines (the steel point) are never
        a shadow area - the mask is opened with a kernel wider than the point.
        """
        a = cv.blur(before.astype(np.float32), (5, 5)) + 4.0
        b = cv.blur(after.astype(np.float32), (5, 5)) + 4.0
        r = b / a
        r0, r1, r2 = r[:, :, 0], r[:, :, 1], r[:, :, 2]          # per channel: much faster
        rmax = np.maximum(np.maximum(r0, r1), r2)                   # than r.max(axis=2)
        rmin = np.minimum(np.minimum(r0, r1), r2)
        amax = np.maximum(np.maximum(a[:, :, 0], a[:, :, 1]), a[:, :, 2])
        m = ((rmax < 0.98) & (rmin > 0.45) & ((rmax - rmin) < 0.22)
             & (amax > 40)).astype(np.uint8)
        k = max(3, int(round(7 * s)))
        return cv.morphologyEx(m, cv.MORPH_OPEN, np.ones((k, k), np.uint8))

    # ------------------------------------------------------------------
    def find_darts(self, before, after, max_darts=None, debug=None):
        """
        All new darts in `after` compared with `before`, best first.
        debug: optional dict that receives intermediate images.
        Thread safe: the steps keep their intermediate images on the detector (self._raw, ...),
        so two calls at the same time are run one after the other.
        """
        with self._lock:
            return self._find_darts(before, after, max_darts, debug)

    def _find_darts(self, before, after, max_darts=None, debug=None):
        max_darts = max_darts or self.max_darts
        h, w = after.shape[:2]
        s = self._size_scale(w, h)                    # scale tuning values to the board size
        self._last_scale = s
        before = self.align(before, after)
        diff = self.difference(before, after)
        self._raw = self.raw_difference(before, after)
        if self.use_shadow_mask:
            face = self._face(after.shape) if self.calib is not None else None
            if face is not None:
                # dart shadows fall on the board face; off the board (a hand in front of
                # the wall) a moderate darkening is not taken as a shadow - so the shadow
                # mask is only computed around the face (same result, much less work)
                mask, (y0, y1, x0, x1) = face
                shadow = np.zeros((h, w), bool)
                shadow[y0:y1, x0:x1] = (self.shadow_mask(before[y0:y1, x0:x1], after[y0:y1, x0:x1], s) > 0) \
                    & mask[y0:y1, x0:x1]
            else:
                shadow = self.shadow_mask(before, after, s) > 0
            diff[shadow] = 0                          # diff is a fresh array: no copy needed
            self._raw[shadow] = 0
            if debug is not None:
                debug["shadow"] = shadow
        self._raw_s = cv.blur(self._raw, (3, 3))
        if self.use_wire_check:                       # only the wire check needs these
            self._gray_before = cv.cvtColor(before, cv.COLOR_BGR2GRAY).astype(np.float32)
            self._gray_after = cv.cvtColor(after, cv.COLOR_BGR2GRAY).astype(np.float32)
        t = self.threshold_for(diff)
        high = (diff > t).astype(np.uint8)
        high = cv.morphologyEx(high, cv.MORPH_OPEN, np.ones((2, 2), np.uint8))
        self._low_thr = max(10.0, t * self.low_factor)
        low = (diff > self._low_thr).astype(np.uint8)
        if self.calib is not None:
            # only changes where a dart can be: the board plus the space above it that a
            # dart standing in the board takes up in the image
            high &= (self.dart_region(after.shape) > 0).astype(np.uint8)
        if debug is not None:
            debug["diff"], debug["threshold"], debug["mask"] = diff, t, high.copy()

        darts = []
        work = high.copy()
        for _ in range(max_darts + 3):
            if len(darts) >= max_darts:
                break
            dart = self._one_dart(work, low, diff, s, before, after)
            if dart is None:
                break
            same = self._same_dart(darts, dart, s)
            if same is not None:
                # another piece of a dart we already have (the shaft can be invisible in
                # the middle): keep the end that lies furthest towards the board
                d0 = darts[same]
                u0 = np.array(d0.direction)
                if (np.array(dart.tip) - d0.tip) @ u0 > 0:
                    d0.tip = dart.tip
                    d0.length = float((np.array(d0.tip) - d0.flight) @ u0)
            else:
                darts.append(dart)
            # remove this dart's pixels and look for the next one
            cv.line(work, tuple(map(int, dart.flight)), tuple(map(int, dart.tip)), 0,
                    int(2 * self.corridor * s + 9))
            r = int(45 * s)
            cv.circle(work, tuple(map(int, dart.flight)), r, 0, -1)
        # no flight and only a little change: not a dart, but edges that moved (the board
        # wobbles when darts are pulled out) or a bit of light
        # A dart whose flight sticks out of the picture is only barrel + shaft: it is kept
        # with less change, but only when a whole dart really cannot fit into the picture.
        for d in darts:
            d.weak = not (d.has_flight or d.strength >= 3000 * s * s
                          or (d.strength >= self.cut_off_strength * s * s and self._flight_outside(d, after.shape)))
        if not (self.ai_rescue_weak and self.use_tip_ai):
            darts = [d for d in darts if not d.weak]
        self._ai_tips(before, after, darts)
        # a weak trace (little change, no flight) only counts when the AI confirms its tip and
        # nothing clearer was found (next to a real dart it is mostly a piece of an old one)
        strong = any(not d.weak for d in darts)
        darts = [d for d in darts if not d.weak or (d.ai_used and (not strong or (d.ai_conf or 0) >= self.weak_keep_conf))]
        for d in darts:
            self.score(d)
        return darts

    def _face(self, shape):
        """(bool mask of the board face up to r = 1.3, its bounding box + margin) - cached."""
        key = (shape[0], shape[1], id(self.calib), self.calib.G.tobytes())
        if getattr(self, "_face_key", None) != key:
            m = self.calib.board_mask(radius=1.3)
            if m.shape != tuple(shape[:2]):
                self._face_key, self._face_val = key, None
                return None
            ys, xs = np.nonzero(m)
            pad = 24                     # > blur + opening kernel: no border effects inside the face
            box = (max(0, ys.min() - pad), min(shape[0], ys.max() + 1 + pad),
                   max(0, xs.min() - pad), min(shape[1], xs.max() + 1 + pad))
            self._face_key, self._face_val = key, (m > 0, box)
        return self._face_val

    cut_off_strength = 1200        # (x s^2) least change of a dart whose flight is outside

    def _flight_outside(self, d, shape):
        """True if the dart, followed back from its tip, leaves the picture before a whole
        dart's length - then its flight is outside the picture and cannot be seen."""
        if self.calib is None:
            return False
        h, w = shape[:2]
        u = np.array(d.direction, float)
        tip = np.array(d.tip, float)
        ts = []
        for k, lim in ((0, w - 1), (1, h - 1)):
            if u[k] > 1e-6:
                ts.append(tip[k] / u[k])                 # going back reaches coordinate 0
            elif u[k] < -1e-6:
                ts.append((tip[k] - lim) / u[k])          # ... or the far border
        if not ts:
            return False
        to_border = min(ts)
        full = self._projected_length(d.tip, 0.7)       # tip to end of the flight
        return bool(full) and to_border < full

    ai_status = "not loaded yet"

    def load_tip_ai(self):
        """Load the tip AI now (instead of at the first dart). Returns a status text."""
        if self.tip_ai is None:
            try:
                import dart_ai
                self.tip_ai = dart_ai.TipAI.load() or False
                if self.tip_ai:
                    self.ai_status = f"loaded ({self.tip_ai.device})"
                else:
                    self.ai_status = "not available (no dataset/tipnet.pt or no PyTorch)"
            except Exception as e:                     # no PyTorch, broken model file, ...
                self.ai_status = f"not available: {type(e).__name__}: {e}"
                self.tip_ai = False
        return self.ai_status

    def _ai_tips(self, before, after, darts):
        """Let the tip AI (dart_ai.py, if trained) put each tip exactly; keeps the detector's
        tip when the AI is unsure."""
        if not self.use_tip_ai or not darts:
            return
        self.load_tip_ai()
        if not self.tip_ai:
            return
        try:
            res = self.tip_ai.predict(before, after, [d.tip for d in darts],
                                      [d.direction if self.ai_upright else None for d in darts])
        except Exception as e:
            self.ai_status = f"failed at the last dart: {type(e).__name__}: {e}"
            return
        ai = self.tip_ai
        for d, ((x, y), conf, p_none) in zip(darts, res):
            d.tip_detector = d.tip
            d.ai_conf = conf
            d.ai_p_none = p_none
            d.ai_tip = (float(x), float(y))
            d.ai_used = bool(p_none <= 0.5 and conf >= ai.min_conf
                             and math.dist((x, y), d.tip) <= ai.max_move)
            if d.ai_used:
                d.tip = (float(x), float(y))
            elif self.ai_line_search:
                self._ai_line_search(before, after, d)
        if self.ai_drop_rejected and len(darts) > 1 and any(d.ai_used for d in darts):
            # a check with a confirmed dart: the darts the AI rejects are ghosts (old darts
            # that wobbled, a takeout hand, the shadow of the new dart, ...)
            darts[:] = [d for d in darts if d.ai_used]
        # two traces that the AI put onto the same tip are one dart
        keep = []
        for d in darts:
            if not any(math.dist(d.tip, k.tip) < 12 * self._last_scale for k in keep):
                keep.append(d)
        darts[:] = keep

    # The classic detector can run past the tip along the shaft line (it bridges a gap onto
    # changing ring edges) or stop short / swap tip and flight when it sees only a piece of
    # shaft. When the AI says "no tip here", it is asked at more places on the dart's line
    # (both directions) and the best confirmed tip ON that line is taken.
    ai_line_search = True
    # The AI only saw darts pointing down (camera 1 from above). A camera from below or the side
    # sees them turned: their crops are turned upright first (29.11.: camera 2 from below got
    # its tips moved 170-210 px to wrong places without this).
    ai_upright = True
    # "pulled out, not new" needs the flight blob AND the whole traced dart to look like that
    # (29.11. #003 cam 2: a flight in front of the busy number ring has fewer edges than the
    # ring behind it - the blob test alone threw a clear new dart away)
    appeared_both = True
    ai_drop_rejected = True
    # A weak trace (no flight / little change) next to a clear dart is kept when the AI is this
    # sure (2 = never). 1.12.: 8 darts of 3-dart groups were dropped that way and had to be entered
    # by hand (or were lost: #038 15); at 0.7 all 8 came back right, no wrong dart on 190 throws.
    weak_keep_conf = 0.7
    ai_rescue_weak = True         # keep weak traces (no flight, little change) the AI confirms
    ai_search_step = 0.12          # board units between the places that are asked
    ai_search_back = 1.0           # how far towards the flight (x dart length) ...
    ai_search_ahead = 0.5          # ... and beyond the tip
    ai_search_off_line = 14        # px (x scale): an AI tip further beside the line is another dart

    def _ai_line_search(self, before, after, d):
        ai = self.tip_ai
        unit = self._projected_length(d.tip, 1.0) if self.calib is not None else 420.0 * self._last_scale
        if not unit:
            return
        u = np.array(d.direction, float)
        tip = np.array(d.tip, float)
        step = self.ai_search_step * unit
        ks = np.arange(-self.ai_search_back * 0.6 * unit, self.ai_search_ahead * 0.6 * unit + 1e-6, step)
        ks = ks[np.abs(ks) > 0.3 * step]                      # the tip itself was already asked
        pts = [tuple(tip + u * k) for k in ks]
        h, w = after.shape[:2]
        pts = [p for p in pts if 0 <= p[0] < w and 0 <= p[1] < h]
        if not pts:
            return
        res = ai.predict(before, after, pts, [d.direction if self.ai_upright else None] * len(pts))
        perp = np.array([-u[1], u[0]])
        best = None
        for q, ((x, y), conf, p_none) in zip(pts, res):
            if p_none > 0.5 or conf < ai.min_conf or math.dist((x, y), q) > ai.max_move:
                continue
            if abs(float((np.array([x, y]) - tip) @ perp)) > self.ai_search_off_line * self._last_scale:
                continue                                       # beside the line: another dart
            if best is None or conf > best[1]:
                best = ((float(x), float(y)), conf, p_none)
        d.ai_searched = True
        if best is not None:
            d.tip, d.ai_conf, d.ai_p_none = best
            d.ai_tip = best[0]
            d.ai_used = True
            d.ai_found_by_search = True

    @staticmethod
    def _same_dart(darts, d, s):
        """Index of an earlier dart that `d` is a piece of (collinear), else None."""
        # without its own flight it is very likely a piece of a dart already found
        max_angle, max_off = (15, 35 * s) if not getattr(d, "has_flight", True) else (8, 10 * s)
        best, best_off = None, 1e9
        for i, d0 in enumerate(darts):
            # the same flight and the same direction: one dart traced twice
            if (math.dist(d0.flight, d.flight) < 30 * s or math.dist(d0.tip, d.tip) < 12 * s) and \
                    float(np.dot(d0.direction, d.direction)) > math.cos(math.radians(12)):
                return i
            u0 = np.array(d0.direction)
            if abs(float(u0 @ np.array(d.direction))) < math.cos(math.radians(max_angle)):
                continue
            pu = np.array([-u0[1], u0[0]])
            f0 = np.array(d0.flight)
            off = max(abs(float((np.array(p) - f0) @ pu)) for p in (d.tip, d.flight))
            if off < max_off and off < best_off:
                best, best_off = i, off
        return best

    def dart_region(self, shape):
        """Mask of the image area where darts (incl. flights) can appear. Cached."""
        key = (shape[0], shape[1], id(self.calib), self.calib.G.tobytes())
        if getattr(self, "_region_key", None) == key:
            return self._region
        pts = []
        for p in self.calib.to_image(board.circle_points(1.4, 72)):
            pts.append(p)
            pts.append(p + self.calib.dart_direction(p) * self._projected_length(p, 1.0))
        hull = cv.convexHull(np.array(pts, np.float32)).astype(np.int32)
        region = np.zeros(shape[:2], np.uint8)
        cv.fillConvexPoly(region, hull, 255)
        self._region_key, self._region = key, region
        return region

    @staticmethod
    def _appeared(before, after, pts):
        """True if the object at pixels pts is in `after` (new), False if it was in `before`."""
        x0, y0 = pts.min(axis=0).astype(int) - 6
        x1, y1 = pts.max(axis=0).astype(int) + 7
        x0, y0 = max(x0, 0), max(y0, 0)

        def edges(img):
            g = cv.cvtColor(img[y0:y1, x0:x1], cv.COLOR_BGR2GRAY).astype(np.float32)
            return float(np.mean(np.abs(cv.Sobel(g, cv.CV_32F, 1, 0)) + np.abs(cv.Sobel(g, cv.CV_32F, 0, 1))))
        # a dart (flight outline, barrel rings) has more edges than the wall/board behind it
        return edges(after) >= edges(before)

    @staticmethod
    def _appeared_line(before, after, dart, half_width=6):
        """Like _appeared, but along the whole traced dart (flight -> tip) instead of one blob."""
        f = np.array(dart.flight)
        t = np.array(dart.tip)
        x0, y0 = np.floor(np.minimum(f, t) - half_width - 2).astype(int)
        x1, y1 = np.ceil(np.maximum(f, t) + half_width + 3).astype(int)
        H, W = after.shape[:2]
        x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, W), min(y1, H)
        if x1 - x0 < 3 or y1 - y0 < 3:
            return True
        m = np.zeros((y1 - y0, x1 - x0), np.uint8)
        cv.line(m, tuple(map(int, f - (x0, y0))), tuple(map(int, t - (x0, y0))), 1, 2 * half_width + 1)
        m = m > 0

        def edges(img):
            g = cv.cvtColor(img[y0:y1, x0:x1], cv.COLOR_BGR2GRAY).astype(np.float32)
            e = np.abs(cv.Sobel(g, cv.CV_32F, 1, 0)) + np.abs(cv.Sobel(g, cv.CV_32F, 0, 1))
            return float(e[m].mean())
        return edges(after) >= edges(before)

    @staticmethod
    def _moved(before, after, dart, r=10, search=5):
        """
        True if the 'dart' is an object that was already there and only moved a little:
        along its shaft the after picture then matches the before picture shifted by a few
        px. A new dart never matches. (Measured: wobbled old dart 0.29, new darts >= 0.65.)
        """
        H, W = after.shape[:2]
        f, t = np.array(dart.flight), np.array(dart.tip)
        ratios = []
        for a in np.linspace(0.3, 0.95, 6):
            x, y = map(int, f + (t - f) * a)
            if not (r + search <= x < W - r - search and r + search <= y < H - r - search):
                continue
            pa = after[y - r:y + r, x - r:x + r].astype(np.int16)
            e0 = float(np.abs(pa - before[y - r:y + r, x - r:x + r]).mean())
            if e0 <= 8:
                continue
            best = e0
            for dy in range(-search, search + 1):
                for dx in range(-search, search + 1):
                    pb = before[y - r + dy:y + r + dy, x - r + dx:x + r + dx]
                    best = min(best, float(np.abs(pa - pb).mean()))
            ratios.append(best / e0)
        return bool(ratios) and float(np.median(ratios)) < 0.45

    def score(self, dart):
        if self.calib is not None:
            bx, by = self.calib.to_board([dart.tip])[0]
            dart.board_xy = (float(bx), float(by))
            dart.hit = board.score(bx, by)
        return dart

    @staticmethod
    def _blob_pixels(labels, stats, lab):
        """(ys, xs) of the pixels of blob `lab` - searched only inside its bounding box
        (same pixels, same order as np.nonzero(labels == lab), but much faster)."""
        x0, y0, w, h = stats[lab, :4]
        ys, xs = np.nonzero(labels[y0:y0 + h, x0:x0 + w] == lab)
        return ys + y0, xs + x0

    # ------------------------------------------------------------------
    def _one_dart(self, mask, low, diff, s, before, after):
        closed = cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        n, labels, stats, _ = cv.connectedComponentsWithStats(closed, connectivity=8)
        if n <= 1:
            return None
        order = np.argsort(-stats[1:, cv.CC_STAT_AREA]) + 1
        for lab in order[:6]:
            if stats[lab, cv.CC_STAT_AREA] < self.min_flight_area * s * s:
                return None
            ys, xs = self._blob_pixels(labels, stats, lab)
            blob = np.column_stack([xs, ys])
            dart = self._trace(mask, low, diff, labels, stats, lab, s)
            if dart is not None and not self._appeared(before, after, blob) and \
                    (not self.appeared_both or not self._appeared_line(before, after, dart)):
                dart = None                  # a dart that was pulled out / fell out, not a new one
            if dart is not None and self._moved(before, after, dart):
                dart = None                  # an old dart that only wobbled (hit by the new one)
            if dart is not None and not self._appeared_line(before, after, dart):
                dart = None                  # the traced line is a dart that was pulled out
            if dart is not None:
                # a real flight is a big, wide blob; a piece of shaft is small or thin
                rect = cv.minAreaRect(blob.astype(np.float32))
                dart.has_flight = (stats[lab, cv.CC_STAT_AREA] > 1200 * s * s
                                   and min(rect[1]) > 22 * s)
                if self.calib is not None and dart.has_flight:
                    # ... and sits about a dart length away from the tip
                    full = self._projected_length(dart.tip, 0.7)
                    dart.has_flight = dart.length > 0.6 * full
            if dart is None and stats[lab, cv.CC_STAT_AREA] > 2500 * s * s:
                # several darts close together melt into one blob: split it at the flights
                dart = self._split_and_trace(mask, low, diff, labels, lab, s, before, after)
            if dart is not None:
                return dart
            mask[ys, xs] = 0                 # not a (new) dart - do not try it again
        return None

    def _split_and_trace(self, mask, low, diff, labels, lab, s, before, after):
        """
        A blob that is more than one dart: erode away the thin shafts, the flights stay as
        separate cores. Each flight (with what is left of its shaft) is traced on its own.
        """
        comp = labels == lab
        r = max(3, int(round(7 * s)))
        ker = cv.getStructuringElement(cv.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
        core = cv.erode(comp.astype(np.uint8), ker)
        n, cl, cs, _ = cv.connectedComponentsWithStats(core, connectivity=8)
        cores = sorted((i for i in range(1, n) if cs[i, cv.CC_STAT_AREA] >= 120 * s * s),
                       key=lambda i: -cs[i, cv.CC_STAT_AREA])
        if len(cores) < 2:
            return None
        for c in cores:
            own = cl == c
            region = (cv.dilate(own.astype(np.uint8), ker) > 0) & comp
            sub = mask.copy()
            sub[comp & ~region] = 0                       # the other darts' flights
            closed = cv.morphologyEx(sub, cv.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            n2, l2, st2, _ = cv.connectedComponentsWithStats(closed, connectivity=8)
            hit = l2[own]
            hit = hit[hit > 0]
            if hit.size == 0:
                continue
            lab2 = int(np.bincount(hit).argmax())
            dart = self._trace(sub, low, diff, l2, st2, lab2, s)
            if dart is None:
                continue
            ys, xs = np.nonzero(region)
            if not self._appeared(before, after, np.column_stack([xs, ys])) or \
                    self._moved(before, after, dart):
                continue
            mask[region] = 0
            dart.has_flight = True
            return dart
        return None

    def _toward_board(self, p):
        """
        Image direction (unit vector) in which a dart through image point p runs towards the
        board. All darts are parallel (perpendicular to the board), so their image lines meet
        in one vanishing point - this works for a flight as well as for a tip.
        """
        K, R, t = self.calib.camera_pose()
        n = 1.0 if (-R.T @ t)[2] > 0 else -1.0
        v = K @ (R[:, 2] * n)                          # vanishing point of "out of the board"
        p = np.asarray(p, float)
        if abs(v[2]) < 1e-9:
            d = v[:2].copy()                           # parallel in the image
        else:
            d = v[:2] / v[2] - p
            if v[2] < 0:
                d = -d
        d /= np.linalg.norm(d) + 1e-12
        return -d                                      # out of the board -> towards the board

    def _best_shaft_line(self, diff, low_thr, start, guide, s, skip, max_angle=25.0):
        """
        Line (direction u, point m) from `start` (the flight) along the shaft. Every candidate
        line within +-max_angle of `guide` (and a few px to the side) is sampled in the
        difference image; its score is the summed change strength along the part that runs
        on from the flight without a long gap. The bright barrel beats weak streaks (wires,
        ring edges) that appear when the camera moves a tiny bit.
        """
        H, W = diff.shape
        L = int(450 * s)
        k = np.arange(L, dtype=np.float32)
        n_off, n_band = 25, 5                  # line offsets -12..12 (x s), band -2..2 (x s)
        offsets = np.arange(-12, 12.01, 1.0, dtype=np.float32) * s
        angles = np.radians(math.degrees(math.atan2(guide[1], guide[0]))
                            + np.arange(-max_angle, max_angle + 1e-9, 0.75)).astype(np.float32)
        ux, uy = np.cos(angles), np.sin(angles)                      # (A,)
        px_, py_ = -uy, ux                                            # perpendicular
        # offset + band position fall on 29 lateral positions (-14..14 x s): sample each once,
        # the band maximum of every offset is then a sliding maximum over 5 of them
        lat = np.arange(-14, 14.01, 1.0, dtype=np.float32) * s       # (29,)
        X = (start[0] + ux[:, None, None] * k[None, None, :] + px_[:, None, None] * lat[None, :, None])
        Y = (start[1] + uy[:, None, None] * k[None, None, :] + py_[:, None, None] * lat[None, :, None])
        xi = np.rint(X).astype(np.int32)
        yi = np.rint(Y).astype(np.int32)
        inside = (X >= 0) & (X < W - 1) & (Y >= 0) & (Y < H - 1)
        vals = diff[np.clip(yi, 0, H - 1), np.clip(xi, 0, W - 1)]
        vals[~inside] = 0
        prof = vals[:, 0:n_off]
        for b in range(1, n_band):
            prof = np.maximum(prof, vals[:, b:b + n_off])
        prof = prof.astype(np.float32)                                # (A, O, L)
        on = prof > low_thr
        on[:, :, :int(skip)] = True                                   # inside the flight blob
        # position of the first gap longer than max_gap
        gap = int(self.max_gap * s)
        off_run = np.ones_like(on, dtype=np.int32)
        off_run[on] = 0
        csum = np.cumsum(off_run, axis=2)
        run = csum - np.maximum.accumulate(np.where(on, csum, 0), axis=2)
        broken = run > gap
        cut = np.where(broken.any(axis=2), broken.argmax(axis=2), L)
        mask_k = k[None, None, :] < cut[:, :, None]
        score = (np.minimum(prof, 80.0) * mask_k).sum(axis=2)
        a_i, o_i = np.unravel_index(int(np.argmax(score)), score.shape)
        u = np.array([ux[a_i], uy[a_i]], float)
        pu = np.array([px_[a_i], py_[a_i]], float)
        return u, np.asarray(start, float) + pu * float(offsets[o_i]), prof[a_i, o_i], int(cut[a_i, o_i])

    @staticmethod
    def _strong_piece_ahead(high, m, u, start, hw, s, look=40, need=8, reject=None):
        """Position of a run of >= need px of `high` pixels within `look` px after start."""
        H, W = high.shape
        run = 0
        for kk in range(int(start) + 1, int(start + look * s) + 1):
            ix, iy = (m + u * kk).round().astype(int)
            if not (hw <= ix < W - hw and hw <= iy < H - hw):
                return None
            if high[iy - hw:iy + hw + 1, ix - hw:ix + hw + 1].any() and \
                    (reject is None or not reject(high, kk)):
                run += 1
                if run >= need * s:
                    return float(kk)
            else:
                run = 0
        return None

    @staticmethod
    def _far_piece(high, m, u, start, s, look=110, need=8, side=8, reject=None):
        """
        Like _strong_piece_ahead, but in a wider corridor (+-side px): after a long
        invisible stretch the line from the flight can be a few px beside the barrel.
        Returns (k, point) - the start of the piece and its centre - or None.
        """
        H, W = high.shape
        perp = np.array([-u[1], u[0]])
        offs = np.arange(-side * s, side * s + 0.5, 1.0)
        run, cents = 0, []
        for kk in range(int(start) + 1, int(start + look * s) + 1):
            p = m + u * kk
            xs = np.round(p[0] + perp[0] * offs).astype(int)
            ys = np.round(p[1] + perp[1] * offs).astype(int)
            ok = (xs >= 0) & (xs < W) & (ys >= 0) & (ys < H)
            if not ok.any():
                return None
            on = np.zeros(len(offs), bool)
            on[ok] = high[ys[ok], xs[ok]] > 0
            if on.any() and (reject is None or not reject(high, kk)):
                run += 1
                cents.append(float(offs[on].mean()))
                if run >= need * s:
                    k0 = kk - run + 1
                    return float(k0), m + u * k0 + perp * float(np.median(cents))
            else:
                run, cents = 0, []
        return None

    def _projected_length(self, tip_px, length):
        """Image length (px) of a stick of `length` board units standing on the board at tip_px."""
        from calibration import apply_h
        K, R, t = self.calib.camera_pose()
        bx, by = apply_h(self.calib.G, [tip_px])[0]
        n = 1.0 if (-R.T @ t)[2] > 0 else -1.0
        p0 = K @ (R @ np.array([bx, by, 0.0]) + t)
        p1 = K @ (R @ np.array([bx, by, n * length]) + t)
        return float(np.linalg.norm(p1[:2] / p1[2] - p0[:2] / p0[2]))

    @staticmethod
    def _centre_line(P, u, m, bin_px):
        """Robust centre line of the pixels P: median across the line per bin, then a line fit."""
        perp_u = np.array([-u[1], u[0]])
        along = (P - m) @ u
        perp = (P - m) @ perp_u
        bins = np.floor(along / bin_px).astype(int)
        xs, ys, ws = [], [], []
        for b in np.unique(bins):
            sel = bins == b
            if sel.sum() >= 2:
                xs.append(float(np.median(along[sel])))
                ys.append(float(np.median(perp[sel])))
                ws.append(1.0)                     # every bin counts the same: the thin shaft
        if len(xs) < 4:                            # matters as much as the wide flight
            return u, m
        xs, ys, ws = np.array(xs), np.array(ys), np.array(ws)
        for _ in range(3):                          # robust straight line perp = a*along + b
            A = np.column_stack([xs, np.ones_like(xs)]) * ws[:, None]
            a, b = np.linalg.lstsq(A, ys * ws, rcond=None)[0]
            r = ys - (a * xs + b)
            sig = 1.4826 * np.median(np.abs(r)) + 0.5
            ws = 1.0 / np.maximum(1.0, np.abs(r) / (2 * sig))
        v = u + a * perp_u
        v /= np.linalg.norm(v)
        return v, m + b * perp_u

    cone_search = True
    short_dart = 0.55             # traced flight->tip shorter than this (x projected unit): look further
    cone_angle = 25.0             # deg around the traced direction

    def _barrel_in_cone(self, mask, flight, u, s, unit):
        """An elongated piece of change (the barrel) below the flight, inside a cone around u,
        whose own axis points back at the flight. Returns (near end, far end) or None."""
        n, lab, st, cen = cv.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
        best, best_area = None, 0
        cos_cone = math.cos(math.radians(self.cone_angle))
        for i in range(1, n):
            area = st[i, cv.CC_STAT_AREA]
            if area < 60 * s * s:
                continue
            v = cen[i] - flight
            dist = float(np.linalg.norm(v))
            if not 0.2 * unit < dist < 1.15 * unit or float(v @ u) / dist < cos_cone:
                continue
            ys, xs = self._blob_pixels(lab, st, i)
            P = np.column_stack([xs, ys]).astype(np.float64)
            c = P.mean(axis=0)
            _, sv, vt = np.linalg.svd(P - c, full_matrices=False)
            if len(sv) < 2 or sv[0] < 2.5 * max(sv[1], 1e-6):
                continue                                   # not elongated: not a barrel
            axis = vt[0] if vt[0] @ v > 0 else -vt[0]
            if float(axis @ (v / dist)) < math.cos(math.radians(12)):
                continue                                   # does not point at the flight
            if area > best_area:
                along = (P - c) @ axis
                best, best_area = (c + axis * along.min(), c + axis * along.max()), area
        return best

    def _trace(self, mask, low, diff, labels, stats, lab, s):
        H, W = mask.shape
        L = 450 * s
        ys, xs = self._blob_pixels(labels, stats, lab)
        P = np.column_stack([xs, ys]).astype(np.float64)
        m = P.mean(axis=0)
        _, _, vt = np.linalg.svd(P - m, full_matrices=False)
        u = vt[0]

        # 1) add the other pieces of the same dart (shaft parts often fall apart)
        pieces = [lab]
        for _ in range(2):
            perp_u = np.array([-u[1], u[0]])
            for other in range(1, labels.max() + 1):
                if other in pieces or stats[other, cv.CC_STAT_AREA] < 8 * s * s:
                    continue
                x0, y0, ww, hh = stats[other, :4]
                cx, cy = x0 + ww / 2, y0 + hh / 2
                d_perp = abs((np.array([cx, cy]) - m) @ perp_u)
                d_along = abs((np.array([cx, cy]) - m) @ u)
                if d_perp < 12 * s + 0.5 * max(ww, hh) and d_along < L:
                    oy, ox = np.nonzero(labels[y0:y0 + hh, x0:x0 + ww] == other)
                    Q = np.column_stack([ox + x0, oy + y0]).astype(np.float64)
                    if np.median(np.abs((Q - m) @ perp_u)) < 10 * s:
                        pieces.append(other)
                        P = np.vstack([P, Q])
            u, m = self._centre_line(P, u, P.mean(axis=0), 4 * s)

        if self.calib is not None:
            along = (P - m) @ u
            if np.percentile(along, 99) - np.percentile(along, 1) < 150 * s:
                # only a flight (e.g. split off from a group of darts): its own shape says
                # little about the axis - take the direction every dart has at this place
                u = self._toward_board(m)

        perp_u = np.array([-u[1], u[0]])
        along = (P - m) @ u
        perp = (P - m) @ perp_u
        lo, hi = np.percentile(along, 1), np.percentile(along, 99)
        length = hi - lo
        if length < 60 * s:
            return None

        # 2) which end is the tip?
        q = length * 0.25
        if self.calib is not None:
            # darts stand perpendicular to the board: the calibration knows which way
            # "out of the board" points in the image at each place
            e_lo, e_hi = m + u * lo, m + u * hi
            c_hi = float(self.calib.dart_direction(e_hi) @ (e_lo - e_hi)) / length   # tip at hi?
            c_lo = float(self.calib.dart_direction(e_lo) @ (e_hi - e_lo)) / length   # tip at lo?
            tip_dir = 1.0 if c_hi >= c_lo else -1.0
        else:
            # the flight end is wide, the tip end thin; tie -> the lower end is the tip
            def width(v):
                return np.percentile(v, 90) - np.percentile(v, 10) if len(v) > 5 else 0.0
            w_lo, w_hi = width(perp[along < lo + q]), width(perp[along > hi - q])
            if abs(w_lo - w_hi) > 3 * s:
                tip_dir = -1.0 if w_lo < w_hi else 1.0
            else:
                tip_dir = 1.0 if u[1] > 0 else -1.0
        if tip_dir < 0:
            u, perp_u = -u, -perp_u
            along = -along
            lo, hi = -hi, -lo
        flight = m + u * (lo + q / 2)

        guide = u
        if self.calib is not None:
            # the measured axis must roughly look like a dart standing in the board
            expect = -self.calib.dart_direction(m + u * hi)          # flight -> tip
            if float(u @ expect) < math.cos(math.radians(40)):
                return None
            if length < 150 * s:          # only the flight: its own axis is unreliable
                guide = expect

        # 3) the shaft: of all lines from the flight within +-25 deg of the guide (with a
        #    small sideways shift), take the one that is covered best by changed pixels
        q_flight = max(0.0, float((m + u * (lo + q) - flight) @ guide))   # flight part of the line
        u, m, prof, cut = self._best_shaft_line(diff, self._low_thr, flight, guide, s, q_flight)
        perp_u = np.array([-u[1], u[0]])
        along_f = (P - m) @ u
        lo = float(np.percentile(along_f, 1))

        # 4) follow the shaft with the low threshold to its end. Small gaps are bridged:
        #    the thin steel point often shows only partly.
        #    Once we are on the (narrow) shaft, a wide patch of change on the line is not the
        #    shaft any more: shadows of the darts or a light change on the board.
        hw = max(2, int(round(self.corridor * s * 0.75)))
        mask_hi = mask
        R = int(round(32 * s))
        cross = np.arange(-R, R + 1)
        perp_line = np.array([-u[1], u[0]])

        def wide(img, kk):
            """True if the changed area at kk on the line is wider than a dart barrel."""
            p = m + u * kk
            xs = np.clip(np.round(p[0] + perp_line[0] * cross).astype(int), 0, W - 1)
            ys = np.clip(np.round(p[1] + perp_line[1] * cross).astype(int), 0, H - 1)
            row = img[ys, xs].astype(bool)
            near = np.nonzero(row[R - hw:R + hw + 1])[0]
            if near.size == 0:
                return False
            c = R - hw + int(near[np.argmin(np.abs(near - hw))])
            a = b = c                                    # the run of changed pixels around the line
            while a > 0 and (row[a - 1] or (a > 1 and row[a - 2])):
                a -= 1
            while b < len(row) - 1 and (row[b + 1] or (b < len(row) - 2 and row[b + 2])):
                b += 1
            return (b - a + 1) > 34 * s

        last_on, gap, k = 0.0, 0.0, 0.0
        # a flight cut off by the picture edge puts the start of the line (almost) outside
        # the picture: start following where the line enters it instead of giving up
        while k < 450 * s:
            ix, iy = (m + u * (k + 1.0)).round().astype(int)
            if hw <= ix < W - hw and hw <= iy < H - hw:
                break
            k += 1.0
        last_on = k
        while k < 450 * s:
            k += 1.0
            ix, iy = (m + u * k).round().astype(int)
            if not (hw <= ix < W - hw and hw <= iy < H - hw):
                break
            if low[iy - hw:iy + hw + 1, ix - hw:ix + hw + 1].any():
                last_on, gap = k, 0.0
            else:
                gap += 1.0
                if gap > self.max_gap * s:
                    # a longer gap is only bridged if a clearly visible, narrow piece of
                    # shaft follows on the same line (e.g. where it crosses another dart) -
                    # not onto a wide patch (shadow of the darts, light change on the board)
                    jump = self._strong_piece_ahead(mask_hi, m, u, last_on, hw, s, reject=wide)
                    if jump is None and self.calib is not None and self.long_gaps:
                        # the shaft vanished outside the scoring area: most likely the black
                        # shaft runs in front of the black number ring - look further for
                        # the rest of the dart before calling it a miss
                        bx, by = self.calib.to_board([m + u * last_on])[0]
                        if board.RINGS["double_out"] < math.hypot(bx, by) < 1.6:   # number ring
                            far = self._far_piece(mask_hi, m, u, last_on, s, reject=wide)
                            if far is not None:
                                # aim the line from the flight at the piece that was found
                                k_far, p_far = far
                                v = p_far - m
                                u = v / np.linalg.norm(v)
                                perp_line[:] = [-u[1], u[0]]
                                jump = float(np.linalg.norm(v))
                    if jump is None:
                        break
                    k, last_on, gap = jump, jump, 0.0
        # 4b) much too short for a dart: the (black) shaft can be invisible over a long
        #     stretch (black number ring behind it) and the flight alone gives a poor
        #     direction. Look for the barrel in a cone below the flight and follow it.
        if self.calib is not None and self.cone_search:
            unit_len = self._projected_length(m + u * max(last_on, 1.0), 1.0)
            if unit_len and last_on - lo < self.short_dart * unit_len:
                piece = self._barrel_in_cone(mask, m + u * lo, u, s, unit_len)
                if piece is not None:
                    p_near, p_far = piece
                    v = p_far - m
                    u = v / np.linalg.norm(v)
                    perp_u = np.array([-u[1], u[0]])
                    perp_line[:] = perp_u
                    k = float((p_near - m) @ u)
                    last_on, gap = k, 0.0
                    self.cone_used = getattr(self, "cone_used", 0) + 1
                    while k < 1.6 * unit_len:
                        k += 1.0
                        ix, iy = (m + u * k).round().astype(int)
                        if not (hw <= ix < W - hw and hw <= iy < H - hw):
                            break
                        if low[iy - hw:iy + hw + 1, ix - hw:ix + hw + 1].any():
                            last_on, gap = k, 0.0
                        else:
                            gap += 1.0
                            if gap > self.max_gap * s:
                                break
        if last_on < 60 * s:
            return None

        # 5) tip = end of the shaft, centred across it
        if self.calib is not None:
            m2, u2 = self._refine_axis(m, u, last_on, s)
            # how far apart are the old and the new line at the end of the dart?
            p_old = m + u * last_on
            moved = abs(float((p_old - m2) @ np.array([-u2[1], u2[0]])))
            # keep the positions along the line: k is measured from the new base point
            shift = float((m - m2) @ u2)
            last_on += shift
            lo += shift
            m, u = m2, u2
            perp_u = np.array([-u[1], u[0]])
            perp_line[:] = perp_u
            # follow the corrected line again: if the old line left the barrel too early
            # (bent shaft), the barrel and point go on further along the new one
            k, gap = last_on - 30 * s, 0.0
            k_end = last_on + 120 * s if moved > 10 * s else last_on
            while k < k_end:
                k += 1.0
                ix, iy = (m + u * k).round().astype(int)
                if not (hw <= ix < W - hw and hw <= iy < H - hw):
                    break
                if low[iy - hw:iy + hw + 1, ix - hw:ix + hw + 1].any() and not wide(low, k):
                    if k > last_on:
                        last_on = k
                    gap = 0.0
                else:
                    gap += 1.0
                    if gap > self.max_gap * s:
                        break
        offs = []
        for kk in np.arange(last_on - 12 * s, last_on - hw + 0.1, 1.0):
            base = m + u * kk
            for o in range(-hw, hw + 1):
                x, y = (base + perp_u * o).round().astype(int)
                if 0 <= x < W and 0 <= y < H and low[y, x]:
                    offs.append(o)
        lateral = float(np.median(offs)) if offs else 0.0
        end = self._refine_tip(m, u, last_on, lateral, hw, s)
        end = self._point_check(m, u, end, lateral, s)
        if self.use_wire_check:
            end = self._wire_check(m, u, end, lateral, s)
        tip = m + u * end + perp_u * lateral

        for p in pieces:                        # these pixels belong to this dart now
            mask[self._blob_pixels(labels, stats, p)] = 0

        if self.calib is not None:
            # plausibility: the tip is on (or right next to) the board and the dart is long enough
            bx, by = self.calib.to_board([tip])[0]
            if math.hypot(bx, by) > 1.35:
                return None
            expected_len = self._projected_length(tip, 0.5)
            if expected_len and (last_on - lo) < 0.35 * expected_len:
                return None
        return Dart((float(tip[0]), float(tip[1])), (float(flight[0]), float(flight[1])),
                    (float(u[0]), float(u[1])), float(last_on - lo), float(len(P)))


def draw_darts(img, darts, color=(0, 0, 255)):
    out = img.copy()
    for d in darts:
        cv.line(out, tuple(map(int, d.flight)), tuple(map(int, d.tip)), (255, 255, 0), 1, cv.LINE_AA)
        cv.circle(out, tuple(map(int, d.tip)), 6, color, 2, cv.LINE_AA)
        if d.hit is not None:
            cv.putText(out, d.hit.label, (int(d.tip[0]) + 10, int(d.tip[1]) + 25),
                       cv.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 4, cv.LINE_AA)
            cv.putText(out, d.hit.label, (int(d.tip[0]) + 10, int(d.tip[1]) + 25),
                       cv.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2, cv.LINE_AA)
    return out


def main():
    import glob
    from calibration import calibrate, Calibration
    wo = sorted(glob.glob(os.path.join(HERE, "samples", "pairs", "without", "*.jpg")))
    wi = sorted(glob.glob(os.path.join(HERE, "samples", "pairs", "with", "*.jpg")))
    prev = Calibration.load()
    for a, b in zip(wo, wi):
        before, after = cv.imread(a), cv.imread(b)
        calib = calibrate(before, previous=prev, log=None)
        det = DartDetector(calib)
        darts = det.find_darts(before, after)
        print(os.path.basename(b), darts)
        out = draw_darts(calib.draw_overlay(after, numbers=True), darts)
        cv.imshow("darts", cv.resize(out, None, fx=0.7, fy=0.7))
        if cv.waitKey(0) == 27:
            break
    cv.destroyAllWindows()


if __name__ == "__main__":
    main()
