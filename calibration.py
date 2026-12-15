"""
calibration.py - find the dartboard in a camera image and compute a precise mapping
                 image pixel  <->  board coordinates (see board.py).

How it works
------------
1. Coarse start
   * red/green pixels -> the largest elliptical blob is the double ring -> outer ellipse
   * the compact red/green blob near its middle is the bull -> centre
   * ellipse + centre -> first homography G (image -> board plane)
2. Fine fit (this is where the accuracy comes from)
   * for each of the 6 ring edges (bull, outer bull, triple in/out, double in/out) rays are
     cast from the centre in board coordinates, mapped into the ORIGINAL photo and the
     strongest colour edge along each ray is located with sub-pixel precision
   * one 8-parameter homography is fitted to ALL edge points of ALL rings at once
     (Levenberg-Marquardt, robust Huber weights, known ring radii)
   * repeated with a shrinking search window
3. Rotation
   * the 20 wires between the sectors are found the same way (angular colour edges)
     -> exact angle of the sector grid
   * which sector is the 20 comes from one click on the 20 (stored, so it is only needed once
     as long as the camera does not move)

The result is a Calibration object. calib.to_board(points) maps image pixels to board
coordinates, calib.to_image(points) the other way round.

Run this file directly to test it on a photo:
    python calibration.py [image]      (default: newest photo in samples/photos)
"""
import json
import math
import os
import sys
import time

import cv2 as cv
import numpy as np

import board
from board import RINGS, BOARD_RADIUS_MM, SECTORS

HERE = os.path.dirname(os.path.abspath(__file__))
CALIBRATION_FILE = os.path.join(HERE, "calibration.json")

# HSV colour thresholds for the red and green fields (OpenCV ranges)
RED_RANGES = [((0, 90, 70), (12, 255, 255)), ((165, 90, 70), (180, 255, 255))]
# Second try when the board is not found with RED_RANGES: some cameras show the red fields as
# a pale salmon pink (laptop 15.12.: red saturation ~90-97, half of it below 90 -> no ring).
# Only a fallback - as the first try it made weaker fits on the home camera.
RED_RANGES_PALE = [((0, 55, 70), (12, 255, 255)), ((165, 55, 70), (180, 255, 255))]
GREEN_RANGE = ((35, 60, 50), (95, 255, 255))

# Fine fit
SEARCH_WINDOWS = [0.03, 0.018, 0.010, 0.006]   # +- search width around each ring (board units), one per pass
STEP = 0.0007          # sampling step along a ray in board units (~0.12 mm)
EDGE_SIGMA_PX = 1.0    # gaussian blur of the photo before the edge search
REL_STRENGTH = 0.4     # a ray is ignored if its edge is weaker than this * median edge strength
MIN_STRENGTH = 1.0     # ... or weaker than this (Lab units per sample)
MIN_POINTS = 40        # minimum number of valid rays for a ring to be used
# Weights of the L, a, b channels for the ring edges. Mostly colour: the silver wires have
# no colour, so the colour edge always sits on the same side of a wire (brightness edges
# exist on both sides of it, which made the fit jump by a wire width).
EDGE_CHANNEL_WEIGHTS = np.array([0.15, 1.0, 1.0], np.float32)


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def apply_h(H, pts):
    """Apply a 3x3 homography to (N, 2) points."""
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    p = np.hstack([pts, np.ones((len(pts), 1))]) @ H.T
    return p[:, :2] / p[:, 2:3]


def rotation(alpha_deg):
    """3x3 matrix that turns the board clockwise by alpha (board/image coords, y down)."""
    a = math.radians(alpha_deg)
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def lab_image(img):
    lab = cv.cvtColor(img.astype(np.float32) / 255.0, cv.COLOR_BGR2LAB)
    return cv.GaussianBlur(lab, (0, 0), EDGE_SIGMA_PX)


def sample(lab, G_inv, board_pts):
    """Sample the Lab photo at board coordinates. board_pts: (..., 2) -> (..., 3)."""
    shape = board_pts.shape[:-1]
    img_pts = apply_h(G_inv, board_pts.reshape(-1, 2)).astype(np.float32)
    mx = img_pts[:, 0].reshape(shape)
    my = img_pts[:, 1].reshape(shape)
    if len(shape) == 1:
        mx, my = mx[None, :], my[None, :]
    out = cv.remap(lab, mx, my, cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE)
    return out.reshape(*shape, 3)


# ----------------------------------------------------------------------------
# Step 1: coarse start
# ----------------------------------------------------------------------------
def _touching(mask, other, k):
    """Keep only the connected components of `mask` that touch `other` (dilated by k px)."""
    n, labels = cv.connectedComponents(mask)
    if n <= 1:
        return mask
    near = cv.dilate(other, cv.getStructuringElement(cv.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1)))
    hit = np.unique(labels[(near > 0) & (labels > 0)])
    keep = np.zeros(n, np.uint8)
    keep[hit] = 255
    return keep[labels]


def red_green_mask(img, red_ranges=None):
    """
    Mask of the red and green fields. Red only counts where it touches green and the other way
    round - on the board they always alternate, while a reddish wall, wood or a green flight
    does not have both colours side by side.
    """
    hsv = cv.cvtColor(img, cv.COLOR_BGR2HSV)
    red = np.zeros(img.shape[:2], np.uint8)
    for lo, hi in (red_ranges or RED_RANGES):
        red |= cv.inRange(hsv, np.array(lo), np.array(hi))
    green = cv.inRange(hsv, np.array(GREEN_RANGE[0]), np.array(GREEN_RANGE[1]))
    small = np.ones((3, 3), np.uint8)
    red = cv.morphologyEx(red, cv.MORPH_OPEN, small)
    green = cv.morphologyEx(green, cv.MORPH_OPEN, small)
    k = max(3, int(round(0.009 * min(img.shape[:2]))))
    red2 = _touching(red, green, k)
    green2 = _touching(green, red, k)
    mask = red2 | green2
    k = max(3, int(round(0.005 * min(img.shape[:2]))) | 1)
    return cv.morphologyEx(mask, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_ELLIPSE, (k, k)))


def _ellipse_residuals(pts, ell):
    (cx, cy), (w, h), ang = ell
    a, b = w / 2, h / 2
    t = np.deg2rad(ang)
    dx, dy = pts[:, 0] - cx, pts[:, 1] - cy
    x = dx * np.cos(t) + dy * np.sin(t)
    y = -dx * np.sin(t) + dy * np.cos(t)
    return np.abs(np.sqrt((x / a) ** 2 + (y / b) ** 2) - 1) * (a + b) / 2


def _trim_fit(pts, ell, bands=(0.05, 0.03, 0.015, 0.008)):
    """Refit an ellipse on the points close to it, with a shrinking band. Returns (ell, inliers)."""
    for f in bands:
        d = max(ell[1])
        if not np.isfinite(d) or d <= 0:
            return None, None
        inl = _ellipse_residuals(pts, ell) < f * d / 2 + 1.5
        if inl.sum() < 20:
            return None, None
        ell = cv.fitEllipseDirect(pts[inl])
    d = max(ell[1])
    if not np.isfinite(d) or d <= 0:
        return None, None
    return ell, _ellipse_residuals(pts, ell) < 0.008 * d / 2 + 1.5


def _robust_ellipse(pts, rng, iters=200):
    """
    Ellipse through most of the contour points (pixels), ignoring parts that belong to
    something glued to the ring. Returns (ellipse, inlier mask) or (None, None).
    """
    n = len(pts)
    if n < 30:
        return None, None
    starts = [cv.fitEllipse(cv.convexHull(pts))]
    # RANSAC: 6 points taken from 6 different parts of the contour
    best, best_cnt = None, 0
    edges = np.linspace(0, n, 7).astype(int)
    for _ in range(iters):
        idx = [rng.integers(edges[i], max(edges[i] + 1, edges[i + 1])) for i in range(6)]
        try:
            ell = cv.fitEllipseDirect(pts[idx])
        except cv.error:
            continue
        d1, d2 = ell[1]
        if not (np.isfinite(d1) and np.isfinite(d2)) or min(d1, d2) < 20:
            continue
        cnt = int((_ellipse_residuals(pts, ell) < 0.015 * max(d1, d2) / 2 + 1.5).sum())
        if cnt > best_cnt:
            best, best_cnt = ell, cnt
    if best is not None:
        starts.append(best)
    result, result_in = None, None
    for s in starts:
        try:
            ell, inl = _trim_fit(pts, s)
        except cv.error:
            continue
        if ell is not None and (result_in is None or inl.sum() > result_in.sum()):
            result, result_in = ell, inl
    return result, result_in


def _angular_coverage(pts, ell, bins=72):
    (cx, cy), _, _ = ell
    a = np.arctan2(pts[:, 1] - cy, pts[:, 0] - cx)
    b = ((a + np.pi) / (2 * np.pi) * bins).astype(int) % bins
    return len(np.unique(b)) / bins


def find_ring_candidates(mask, max_candidates=3):
    """
    Ring-shaped red/green blobs (double ring, triple ring), largest first; each as the
    ellipse of its OUTER edge. Points of the outer contour are fitted with RANSAC, so a dart
    or a blob that is glued to the ring does not disturb the fit.
    """
    h, w = mask.shape
    rng = np.random.default_rng(1)
    contours, _ = cv.findContours(mask, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_NONE)
    found = []
    for c in contours:
        if len(c) < 50 or cv.contourArea(cv.convexHull(c)) < 0.004 * h * w:
            continue
        pts = c[:, 0, :].astype(np.float32)
        if len(pts) > 3000:
            pts = pts[:: len(pts) // 3000 + 1]
        ell, inl = _robust_ellipse(np.ascontiguousarray(pts), rng)
        if ell is None:
            continue
        d1, d2 = ell[1]
        if min(d1, d2) / max(d1, d2) < 0.15 or max(d1, d2) > 3 * max(h, w):
            continue
        if _angular_coverage(pts[inl], ell) < 0.5:       # must go most of the way round
            continue
        # it must be a ring: the band just inside the edge is coloured, the middle mostly not
        inner = np.zeros_like(mask)
        cv.ellipse(inner, ((ell[0][0], ell[0][1]), (d1 * 0.8, d2 * 0.8), ell[2]), 255, -1)
        fill = cv.countNonZero(mask & inner) / max(1, cv.countNonZero(inner))
        band = np.zeros_like(mask)
        cv.ellipse(band, ell, 255, -1)
        cv.ellipse(band, ((ell[0][0], ell[0][1]), (d1 * 0.96, d2 * 0.96), ell[2]), 0, -1)
        band_fill = cv.countNonZero(mask & band) / max(1, cv.countNonZero(band))
        if fill > 0.6 or band_fill < 0.4:
            continue
        found.append((math.pi * d1 * d2 / 4, ell))
    found.sort(key=lambda t: -t[0])
    return [e for _, e in found[:max_candidates]]


def find_bull(mask, ellipse):
    """Compact red/green blob closest to the middle of the ellipse = bull."""
    (ex, ey), (d1, d2), _ = ellipse
    a = max(d1, d2) / 2
    ell_area = math.pi * d1 * d2 / 4
    contours, hier = cv.findContours(mask, cv.RETR_CCOMP, cv.CHAIN_APPROX_NONE)
    best, best_d = None, 1e18
    if hier is None:
        return (ex, ey)
    for c, hi in zip(contours, hier[0]):
        if hi[3] != -1:
            continue
        area = cv.contourArea(c)
        if area < 15 or area > 0.03 * ell_area:
            continue
        hull_area = cv.contourArea(cv.convexHull(c))
        if hull_area == 0 or area / hull_area < 0.8:
            continue
        m = cv.moments(c)
        if m["m00"] == 0:
            continue
        cx, cy = m["m10"] / m["m00"], m["m01"] / m["m00"]
        d = math.hypot(cx - ex, cy - ey)
        if d < 0.35 * a and d < best_d:
            best, best_d = (cx, cy), d
    return best if best is not None else (ex, ey)


def initial_homography(ellipse, center):
    """G (image -> board) that turns the ellipse into the unit circle and `center` into 0."""
    (ex, ey), (w, h), angle = ellipse
    a, b = w / 2.0, h / 2.0
    t = np.deg2rad(angle)
    ct, st = np.cos(t), np.sin(t)
    A = np.array([[a * ct, -b * st, ex],
                  [a * st, b * ct, ey],
                  [0.0, 0.0, 1.0]])                  # unit circle -> ellipse
    p = (np.linalg.inv(A) @ np.array([center[0], center[1], 1.0]))[:2]
    r = float(np.hypot(*p))
    if r > 0.9:
        p *= 0.9 / r
        r = 0.9
    B = np.eye(3)                                    # keeps the unit circle, moves 0 -> p
    if r > 1e-12:
        n = p / r
        g = 1.0 / np.sqrt(1.0 - r * r)
        B[:2, :2] = np.eye(2) + (g - 1.0) * np.outer(n, n)
        B[:2, 2] = g * r * n
        B[2, :2] = g * r * n
        B[2, 2] = g
    G = np.linalg.inv(A @ B)
    return G / G[2, 2]


# ----------------------------------------------------------------------------
# Step 2: sub-pixel ring edges + homography fit
# ----------------------------------------------------------------------------
def _subpixel_peak(mag):
    """Index of the maximum of every row with parabola refinement. Returns (pos, peak, ok)."""
    n_rows, n = mag.shape
    idx = np.arange(n_rows)
    k = mag.argmax(axis=1)
    peak = mag[idx, k]
    ok = (k > 0) & (k < n - 1)
    kc = np.clip(k, 1, n - 2)
    m0, mm, mp = mag[idx, kc], mag[idx, kc - 1], mag[idx, kc + 1]
    den = mm - 2 * m0 + mp
    safe = np.where(den < -1e-9, den, -1.0)
    delta = np.where(den < -1e-9, 0.5 * (mm - mp) / safe, 0.0)
    return kc + np.clip(delta, -0.5, 0.5), peak, ok


def measure_ring(lab, G_inv, r_nom, half_width):
    """Edge points (board coords, (N, 2)) of the ring with nominal radius r_nom."""
    n_rays = int(np.clip(2 * np.pi * r_nom / 0.006, 120, 900))
    theta = np.linspace(0, 2 * np.pi, n_rays, endpoint=False)
    hw = min(half_width, 0.8 * r_nom)
    offsets = np.arange(-hw, hw + 1e-12, STEP)
    rad = r_nom + offsets
    pts = np.stack([np.cos(theta)[:, None] * rad[None, :],
                    np.sin(theta)[:, None] * rad[None, :]], axis=-1)
    prof = sample(lab, G_inv, pts)                               # (rays, S, 3)
    grad = (prof[:, 2:, :] - prof[:, :-2, :]) * EDGE_CHANNEL_WEIGHTS
    mag = np.linalg.norm(grad, axis=2)
    pos, peak, ok = _subpixel_peak(mag)
    med = np.median(peak)
    if med < MIN_STRENGTH:
        return np.empty((0, 2))
    ok &= peak >= max(REL_STRENGTH * med, MIN_STRENGTH)
    rho = r_nom + offsets[0] + (pos[ok] + 1) * STEP
    th = theta[ok]
    return np.column_stack([rho * np.cos(th), rho * np.sin(th)])


def _residuals(q, Uh, rnom):
    D = np.eye(3) + np.array([[q[0], q[1], q[2]], [q[3], q[4], q[5]], [q[6], q[7], 0.0]])
    P = Uh @ D.T
    xy = P[:, :2] / P[:, 2:3]
    return np.hypot(xy[:, 0], xy[:, 1]) - rnom


def fit_correction(U, rnom, max_iter=60):
    """
    Homography D (board -> board, close to identity) so that every measured edge point lies
    on its ring: |D u| = r. Levenberg-Marquardt with Huber weights. (The rotation about the
    centre cannot be seen from circles - the damping keeps it at zero; the wires fix it later.)
    """
    Uh = np.hstack([U, np.ones((len(U), 1))])
    q = np.zeros(8)
    lam, h = 1e-3, 1e-7
    r = _residuals(q, Uh, rnom)

    def huber(res, c):
        a = np.abs(res)
        return np.where(a <= c, 0.5 * res * res, c * a - 0.5 * c * c).sum()

    for _ in range(max_iter):
        sigma = max(1.4826 * np.median(np.abs(r - np.median(r))), 1e-5)
        c = 2.0 * sigma
        w = np.where(np.abs(r) <= c, 1.0, c / np.maximum(np.abs(r), 1e-12))
        J = np.empty((len(r), 8))
        for j in range(8):
            d = np.zeros(8)
            d[j] = h
            J[:, j] = (_residuals(q + d, Uh, rnom) - _residuals(q - d, Uh, rnom)) / (2 * h)
        JTW = J.T * w
        A, g = JTW @ J, JTW @ r
        cost = huber(r, c)
        improved = False
        dq = np.zeros(8)
        for _ in range(12):
            dq = -np.linalg.solve(A + lam * np.diag(np.diag(A)) + 1e-12 * np.eye(8), g)
            r_new = _residuals(q + dq, Uh, rnom)
            if huber(r_new, c) < cost:
                q, r = q + dq, r_new
                lam = max(lam / 3, 1e-9)
                improved = True
                break
            lam *= 5
        if not improved or np.linalg.norm(dq) < 1e-10:
            break
    return np.eye(3) + np.array([[q[0], q[1], q[2]], [q[3], q[4], q[5]], [q[6], q[7], 0.0]])


def measure_all(lab, G, half_width, log=None):
    G_inv = np.linalg.inv(G)
    pts, rn, names = [], [], []
    for name, r in RINGS.items():
        U = measure_ring(lab, G_inv, r, half_width)
        if len(U) < MIN_POINTS:
            if log:
                log(f"  ring '{name}' not found reliably ({len(U)} points) - skipped")
            continue
        pts.append(U)
        rn.append(np.full(len(U), r))
        names += [name] * len(U)
    if len(pts) < 4:
        raise RuntimeError("Fewer than 4 rings were found - cannot fit the board reliably.")
    return np.vstack(pts), np.concatenate(rn), np.array(names)


def refine(lab, G):
    for hw in SEARCH_WINDOWS:
        U, rnom, _ = measure_all(lab, G, hw)
        D = fit_correction(U, rnom)
        G = D @ G
        G /= G[2, 2]
    return G


def fit_score(lab, G, tol_mm=1.0):
    """Share of all possible ring edge points that are found within tol_mm of the model (0..1)."""
    try:
        U, rnom, _ = measure_all(lab, G, SEARCH_WINDOWS[-1])
    except RuntimeError:
        return 0.0
    res = np.abs(np.hypot(U[:, 0], U[:, 1]) - rnom) * BOARD_RADIUS_MM
    total = sum(int(np.clip(2 * np.pi * r / 0.006, 120, 900)) for r in RINGS.values())
    return float((res < tol_mm).sum()) / total


def colour_contrast(lab, G):
    """
    How much more colourful (red/green) the double, triple and outer-bull bands are than the
    black/white single fields under this model. Clearly positive only for the right fit.
    """
    G_inv = np.linalg.inv(G)
    t = np.linspace(0, 2 * np.pi, 240, endpoint=False)
    # (the bull is left out: darts around it often hide it)
    rings = [(RINGS["triple_in"] + RINGS["triple_out"]) / 2,
             (RINGS["double_in"] + RINGS["double_out"]) / 2]
    singles = [0.25, 0.4, 0.5, 0.75, 0.85]

    def chroma(r):
        p = sample(lab, G_inv, np.column_stack([r * np.cos(t), r * np.sin(t)]))
        return float(np.median(np.hypot(p[:, 1], p[:, 2])))

    return min(chroma(r) for r in rings) - max(chroma(r) for r in singles)


def ring_quality(lab, G):
    """Per-ring median offset and robust spread of the edges against the model (in mm)."""
    U, rnom, names = measure_all(lab, G, SEARCH_WINDOWS[-1])
    err = (np.hypot(U[:, 0], U[:, 1]) - rnom) * BOARD_RADIUS_MM
    out = {}
    for name in RINGS:
        e = err[names == name]
        if len(e):
            out[name] = {"rays": int(len(e)),
                         "offset_mm": float(np.median(e)),
                         "spread_mm": float(1.4826 * np.median(np.abs(e - np.median(e))))}
    return out


# ----------------------------------------------------------------------------
# Step 3: the sector wires (rotation)
# ----------------------------------------------------------------------------
def wire_angles(lab, G, step_deg=0.05):
    """
    Find the angle of the sector grid. Returns (phase, residuals):
        phase     : angle (deg, clockwise from board-up of G) of one wire; all wires are phase + 18k
        residuals : deviation of each of the 20 wires from the perfect 18-degree grid (deg)
    """
    G_inv = np.linalg.inv(G)
    ang = np.arange(0.0, 360.0, step_deg)
    # radii between the rings (avoid the ring wires themselves and the bull)
    radii = np.concatenate([np.linspace(0.12, 0.55, 30), np.linspace(0.66, 0.93, 20)])
    a = np.deg2rad(ang)
    pts = np.stack([np.sin(a)[None, :] * radii[:, None],
                    -np.cos(a)[None, :] * radii[:, None]], axis=-1)   # (radii, angles, 2)
    prof = sample(lab, G_inv, pts)
    k = max(1, int(round(0.3 / step_deg)))
    grad = np.roll(prof, -k, axis=1) - np.roll(prof, k, axis=1)
    mag = np.linalg.norm(grad, axis=2)
    score = np.median(mag, axis=0)                 # median over radii: darts don't disturb it
    score = score - np.median(score)

    def s(theta):
        return np.interp(np.mod(theta, 360.0), ang, score, period=360.0)

    phis = np.arange(0.0, 18.0, step_deg)
    ks = np.arange(20) * 18.0
    totals = np.array([s(p + ks).sum() for p in phis])
    phi = phis[int(np.argmax(totals))]

    # refine every wire
    offs = np.arange(-1.5, 1.5 + 1e-9, step_deg / 2)
    found = []
    for kk in ks:
        cand = phi + kk + offs
        found.append(cand[int(np.argmax(s(cand)))])
    found = np.array(found)
    dev = (found - ks - phi + 9.0) % 18.0 - 9.0
    phase = (phi + float(np.median(dev))) % 18.0
    residuals = (found - ks - phase + 9.0) % 18.0 - 9.0
    return phase, residuals


WIRE_BANDS = [(0.10, 0.30), (0.30, 0.55), (0.66, 0.95)]
RING_BINS = 24


def _circ_interp(theta, knots, values, period=360.0):
    """Periodic linear interpolation (knots need not be sorted)."""
    order = np.argsort(np.mod(knots, period))
    k = np.mod(np.asarray(knots, float)[order], period)
    v = np.asarray(values, float)[order]
    return np.interp(np.mod(theta, period), k, v, period=period)


WIRE_SEARCH_MM = 3.0      # ring wires are searched this far on both sides of the colour edge
WIRE_RIDGE_MIN = 10.0     # grey levels a wire must be brighter than the board on both sides
WIRE_MAX_DEV_MM = 1.2     # a bin further than this from the ring's median wire offset is ignored


def measure_ring_wires(gray, G, r_nom, n_rays=None, search_mm=WIRE_SEARCH_MM):
    """
    Where the silver wire of a ring really is: a thin bright ridge in the grey picture, searched
    along rays around the nominal radius. The colour edges (used for the fit) lie ~1-1.5 mm
    inside the band, on the field side of the wire - but the wire is the scoring boundary.
    Returns (angles in deg clockwise from the top, radial offsets in board units) of the rays
    where a wire was found.
    """
    G_inv = np.linalg.inv(G)
    n_rays = n_rays or int(np.clip(2 * np.pi * r_nom / 0.004, 90, 1400))
    ang = np.linspace(0.0, 360.0, n_rays, endpoint=False)
    hw = min(search_mm / BOARD_RADIUS_MM, 0.45 * r_nom)
    step = 0.1 / BOARD_RADIUS_MM                                  # 0.1 mm
    offs = np.arange(-hw, hw + 1e-12, step)
    a = np.deg2rad(ang)
    rad = r_nom + offs
    pts = np.stack([np.sin(a)[:, None] * rad[None, :], -np.cos(a)[:, None] * rad[None, :]], axis=-1)
    img_pts = apply_h(G_inv, pts.reshape(-1, 2)).astype(np.float32).reshape(*pts.shape)
    v = cv.remap(gray, img_pts[..., 0].copy(), img_pts[..., 1].copy(), cv.INTER_LINEAR,
                 borderMode=cv.BORDER_REPLICATE)                  # (rays, samples)
    found_a, found_d = [], []
    for w in (6, 10):                                             # wire half width 0.6 / 1.0 mm
        ridge = v[:, w:-w] - np.maximum(v[:, :-2 * w], v[:, 2 * w:])
        j = ridge.argmax(axis=1)
        peak = ridge[np.arange(n_rays), j]
        ok = (peak > WIRE_RIDGE_MIN) & (j > 0) & (j < ridge.shape[1] - 1)
        jc = np.clip(j, 1, ridge.shape[1] - 2)
        rm, r0, rp = (ridge[np.arange(n_rays), jc - 1], ridge[np.arange(n_rays), jc],
                      ridge[np.arange(n_rays), jc + 1])
        den = rm - 2 * r0 + rp
        d = np.where(den < -1e-9, 0.5 * (rm - rp) / np.where(den < -1e-9, den, -1.0), 0.0)
        pos = offs[w + jc] + np.clip(d, -0.5, 0.5) * step
        found_a.append(ang[ok]), found_d.append(pos[ok])
    return np.concatenate(found_a), np.concatenate(found_d)


def _ring_wire_bins(ang, dev, bins=RING_BINS):
    """Median wire offset per angle bin (NaN where nothing reliable was found)."""
    vals = np.full(bins, np.nan)
    if len(dev) < 10:
        return vals
    med = np.median(dev)
    keep = np.abs(dev - med) < WIRE_MAX_DEV_MM / BOARD_RADIUS_MM
    ang, dev = ang[keep], dev[keep]
    idx = (ang // (360.0 / bins)).astype(int) % bins
    for bi in range(bins):
        sel = idx == bi
        if sel.sum() >= 4:
            vals[bi] = np.median(dev[sel])
    return vals


def measure_corrections(lab, G, step_deg=0.025, gray=None):
    """
    Measure where the wires and ring edges really are relative to the (oriented) model G.
    Perspective alone does not describe a phone camera perfectly (lens distortion, a wire
    that is not exactly straight) - these local corrections make the scoring follow the
    real wires. Returns a dict that Calibration understands.
    """
    G_inv = np.linalg.inv(G)
    nominal = np.array(board.sector_boundary_angles())        # -9 + 18k
    offs = np.arange(-2.5, 2.5 + 1e-9, step_deg)
    k = max(1, int(round(0.3 / step_deg)))
    wire_res = np.zeros((len(WIRE_BANDS), 20))
    band_r = []
    for b, (r0, r1) in enumerate(WIRE_BANDS):
        radii = np.linspace(r0, r1, 15)
        band_r.append((r0 + r1) / 2)
        for i, nom in enumerate(nominal):
            ang = nom + np.concatenate([offs[:1] - step_deg * np.arange(k, 0, -1), offs,
                                        offs[-1:] + step_deg * np.arange(1, k + 1)])
            a = np.deg2rad(ang)
            pts = np.stack([np.sin(a)[None, :] * radii[:, None],
                            -np.cos(a)[None, :] * radii[:, None]], axis=-1)
            prof = sample(lab, G_inv, pts)
            g = np.linalg.norm(prof[:, 2 * k:, :] - prof[:, :-2 * k, :], axis=2)
            s = np.median(g, axis=0)                              # aligned with offs
            j = int(np.argmax(s))
            if 0 < j < len(s) - 1 and s[j] > 1.5 * np.median(s):
                den = s[j - 1] - 2 * s[j] + s[j + 1]
                d = 0.5 * (s[j - 1] - s[j + 1]) / den if den < -1e-9 else 0.0
                wire_res[b, i] = offs[j] + float(np.clip(d, -0.5, 0.5)) * step_deg
            else:
                wire_res[b, i] = np.nan
    # missing wires: take the other bands of the same wire, else 0
    for i in range(20):
        col = wire_res[:, i]
        if np.isnan(col).all():
            col[:] = 0.0
        else:
            col[np.isnan(col)] = np.nanmean(col)
    # local ring deviations. Best: the real ring wires (the scoring boundaries). Where a wire
    # cannot be seen well enough, the colour edges (minus the ring's overall offset) are used.
    U, rnom, names = measure_all(lab, G, SEARCH_WINDOWS[-1])
    ang = np.array([board.angle_of(x, y) for x, y in U])
    dev = np.hypot(U[:, 0], U[:, 1]) - rnom
    bin_ang = (np.arange(RING_BINS) + 0.5) * 360.0 / RING_BINS
    rings, wire_mm = {}, {}
    for name in RINGS:
        vals = np.full(RING_BINS, np.nan)
        if gray is not None:
            wa, wd = measure_ring_wires(gray, G, RINGS[name])
            vals = _ring_wire_bins(wa, wd)
        if (~np.isnan(vals)).sum() >= RING_BINS // 3:
            wire_mm[name] = round(float(np.nanmedian(vals)) * BOARD_RADIUS_MM, 2)
        else:
            sel = names == name
            if sel.sum() < MIN_POINTS:
                continue
            d = dev[sel] - np.median(dev[sel])
            idx = (ang[sel] // (360.0 / RING_BINS)).astype(int) % RING_BINS
            vals = np.full(RING_BINS, np.nan)
            for bi in range(RING_BINS):
                if (idx == bi).sum() >= 3:
                    vals[bi] = np.median(d[idx == bi])
        ok = ~np.isnan(vals)
        if ok.sum() < RING_BINS // 3:
            continue
        vals = _circ_interp(bin_ang, bin_ang[ok], vals[ok])
        vals = (np.roll(vals, 1) + 2 * vals + np.roll(vals, -1)) / 4       # smooth
        rings[name] = np.clip(vals, -0.025, 0.025).tolist()
    return {"wire_angles": nominal.tolist(), "wire_band_r": band_r,
            "wire_res": np.clip(wire_res, -3, 3).tolist(),
            "ring_bin_angles": bin_ang.tolist(), "ring_dev": rings, "ring_wire_mm": wire_mm}


# ----------------------------------------------------------------------------
# Calibration object
# ----------------------------------------------------------------------------
class Calibration:
    def __init__(self, G, image_size, twenty_point=None, quality=None, oriented=True,
                 corrections=None):
        self.G = np.asarray(G, dtype=np.float64)          # image px -> board units, 20 at the top
        self.G_inv = np.linalg.inv(self.G)
        self.image_size = tuple(int(v) for v in image_size)  # (w, h)
        self.twenty_point = None if twenty_point is None else tuple(map(float, twenty_point))
        self.quality = quality or {}
        self.oriented = oriented                           # False -> the 20 is not known yet
        self.corrections = corrections                     # see measure_corrections()

    # --- local corrections (measured wires / ring edges) ------------------
    def _correction(self, r, theta):
        """(dr, dtheta_deg) at polar board positions; the true position is (r - dr, theta - dth)."""
        c = self.corrections
        if not c:
            return np.zeros_like(r), np.zeros_like(r)
        wa = np.array(c["wire_angles"])
        res = np.array(c["wire_res"])                       # (bands, 20)
        per_band = np.array([_circ_interp(theta, wa, res[b]) for b in range(len(res))])
        band_r = np.array(c["wire_band_r"])
        dth = np.array([np.interp(r[i], band_r, per_band[:, i]) for i in range(len(r))]) \
            if len(r) else np.zeros(0)
        names = [n for n in RINGS if n in c["ring_dev"]]
        if names:
            ba = np.array(c["ring_bin_angles"])
            radii = np.array([RINGS[n] for n in names])
            devs = np.array([_circ_interp(theta, ba, c["ring_dev"][n]) for n in names])
            radii = np.concatenate([[0.0], radii])
            devs = np.vstack([np.zeros((1, len(r))), devs])
            dr = np.array([np.interp(r[i], radii, devs[:, i]) for i in range(len(r))])
        else:
            dr = np.zeros_like(r)
        return dr, dth

    def _correct(self, pts):
        pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
        if not self.corrections:
            return pts
        r = np.hypot(pts[:, 0], pts[:, 1])
        th = np.degrees(np.arctan2(pts[:, 0], -pts[:, 1])) % 360.0
        dr, dth = self._correction(r, th)
        r2 = np.maximum(r - dr, 0.0)
        t2 = np.radians(th - dth)
        return np.column_stack([r2 * np.sin(t2), -r2 * np.cos(t2)])

    def _uncorrect(self, pts):
        pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
        if not self.corrections:
            return pts
        raw = pts.copy()
        for _ in range(4):                                 # fixed-point inverse (corrections are small)
            raw = raw + (pts - self._correct(raw))
        return raw

    # --- mapping ---------------------------------------------------------
    def to_board(self, pts):
        """Image pixels -> board coordinates (true positions, corrections applied)."""
        return self._correct(apply_h(self.G, pts))

    def to_image(self, pts):
        """Board coordinates -> image pixels."""
        return apply_h(self.G_inv, self._uncorrect(pts))

    def score_pixel(self, x, y):
        bx, by = self.to_board([[x, y]])[0]
        return board.score(bx, by)

    def camera_pose(self):
        """
        Rough camera model from the homography (square pixels, principal point in the
        middle of the image). Returns (K, R, t) with board units, or None.
        """
        if getattr(self, "_pose", None) is not None:
            return self._pose
        w, h = self.image_size
        T = np.array([[1, 0, -w / 2], [0, 1, -h / 2], [0, 0, 1.0]])
        Hm = T @ self.G_inv                               # board -> centred image
        h1, h2 = Hm[:, 0], Hm[:, 1]
        a = np.array([h1[0] * h2[0] + h1[1] * h2[1], (h1[0] ** 2 + h1[1] ** 2) - (h2[0] ** 2 + h2[1] ** 2)])
        b = np.array([h1[2] * h2[2], h1[2] ** 2 - h2[2] ** 2])
        w_inv_f2 = -(a @ b) / max(a @ a, 1e-30)           # least squares for 1/f^2
        f = 1.0 / math.sqrt(w_inv_f2) if w_inv_f2 > 0 else float(max(w, h))
        f = float(np.clip(f, 0.3 * max(w, h), 5.0 * max(w, h)))
        K = np.array([[f, 0, w / 2], [0, f, h / 2], [0, 0, 1.0]])
        A = np.linalg.inv(K) @ self.G_inv
        lam = 2.0 / (np.linalg.norm(A[:, 0]) + np.linalg.norm(A[:, 1]))
        r1, r2, t = A[:, 0] * lam, A[:, 1] * lam, A[:, 2] * lam
        if t[2] < 0:                                      # board must be in front of the camera
            r1, r2, t = -r1, -r2, -t
        r3 = np.cross(r1, r2)
        R = np.column_stack([r1, r2, r3])
        self._pose = (K, R, t)
        return self._pose

    def dart_direction(self, tip_px, length=0.3):
        """
        Unit vector (image) from a dart tip at tip_px towards its flight. Darts stand
        perpendicular to the board on the camera side; length is in board units.
        """
        pose = self.camera_pose()
        bx, by = apply_h(self.G, [tip_px])[0]
        if pose is None:
            return np.array([0.0, -1.0])
        K, R, t = pose
        cam_in_board = -R.T @ t
        n = 1.0 if cam_in_board[2] > 0 else -1.0          # the side of the board the camera is on
        X0 = R @ np.array([bx, by, 0.0]) + t
        X1 = R @ np.array([bx, by, n * length]) + t
        p0, p1 = K @ X0, K @ X1
        d = p1[:2] / p1[2] - p0[:2] / p0[2]
        nd = np.linalg.norm(d)
        return d / nd if nd > 1e-9 else np.array([0.0, -1.0])

    def mm_per_px(self, x, y):
        """Size of one image pixel on the board at (x, y), in mm (worst direction)."""
        p = self.to_board([[x, y], [x + 1, y], [x, y + 1]])
        return max(np.linalg.norm(p[1] - p[0]), np.linalg.norm(p[2] - p[0])) * BOARD_RADIUS_MM

    def board_mask(self, scale=1.0, radius=1.0):
        """uint8 mask (image size * scale) of the board area up to `radius`."""
        w, h = self.image_size
        poly = self.to_image(board.circle_points(radius, 360)) * scale
        m = np.zeros((int(round(h * scale)), int(round(w * scale))), np.uint8)
        cv.fillPoly(m, [np.round(poly).astype(np.int32)], 255)
        return m

    def set_twenty(self, image_point):
        """Rotate so that the sector containing image_point becomes the 20."""
        bx, by = apply_h(self.G, [image_point])[0]
        a = board.angle_of(bx, by)
        centre = round(a / 18.0) * 18.0                 # sectors are centred on multiples of 18
        self.G = rotation(-centre) @ self.G
        self.G /= self.G[2, 2]
        self.G_inv = np.linalg.inv(self.G)
        self._pose = None
        if self.corrections:                            # the measured corrections turn along
            c = self.corrections
            c["wire_angles"] = [(v - centre) % 360.0 for v in c["wire_angles"]]
            c["ring_bin_angles"] = [(v - centre) % 360.0 for v in c["ring_bin_angles"]]
        self.twenty_point = tuple(map(float, image_point))
        self.oriented = True

    # --- storage ---------------------------------------------------------
    def to_dict(self):
        return {"G": self.G.tolist(), "image_size": list(self.image_size),
                "twenty_point": self.twenty_point, "quality": self.quality,
                "oriented": self.oriented, "corrections": self.corrections,
                "time": time.strftime("%Y-%m-%d %H:%M:%S")}

    def save(self, path=CALIBRATION_FILE):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)

    @classmethod
    def load(cls, path=CALIBRATION_FILE):
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return cls(d["G"], d["image_size"], d.get("twenty_point"), d.get("quality"),
                   d.get("oriented", True), d.get("corrections"))

    # --- drawing ---------------------------------------------------------
    def draw_overlay(self, img, color_rings=(0, 255, 255), color_wires=(255, 255, 0),
                     thickness=1, numbers=True):
        out = img.copy()
        shift = 4
        S = 1 << shift
        for name, r in RINGS.items():
            pts = self.to_image(board.circle_points(r, 720))
            cv.polylines(out, [np.round(pts * S).astype(np.int32)], True, color_rings,
                         thickness, cv.LINE_AA, shift)
        rr = np.linspace(RINGS["outer_bull"], 1.0, 40)
        for a in board.sector_boundary_angles():
            dx, dy = board.direction(a)
            p = self.to_image(np.column_stack([dx * rr, dy * rr]))
            cv.polylines(out, [np.round(p * S).astype(np.int32)], False, color_wires,
                         thickness, cv.LINE_AA, shift)
        if numbers and self.oriented:
            for k, n in enumerate(SECTORS):
                dx, dy = board.direction(18.0 * k)
                p = self.to_image([[dx * 1.1, dy * 1.1]])[0]
                txt = str(n)
                (tw, th), _ = cv.getTextSize(txt, cv.FONT_HERSHEY_SIMPLEX, 0.8, 2)
                org = (int(p[0] - tw / 2), int(p[1] + th / 2))
                cv.putText(out, txt, org, cv.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4, cv.LINE_AA)
                cv.putText(out, txt, org, cv.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv.LINE_AA)
        c = self.to_image([[0, 0]])[0]
        cv.drawMarker(out, (int(round(c[0])), int(round(c[1]))), (0, 0, 255), cv.MARKER_CROSS, 14, 1)
        return out

    def top_view(self, img, size=800, margin=1.25, overlay=True):
        """Rectified view of the board: rings are circles, 20 at the top."""
        R = size / (2 * margin)
        S = np.array([[R, 0, size / 2], [0, R, size / 2], [0, 0, 1.0]])
        view = cv.warpPerspective(img, S @ self.G, (size, size), flags=cv.INTER_LINEAR)
        if overlay:   # true field edges (with the measured corrections) in the warped view
            def to_view(pts):
                return np.round(apply_h(S, self._uncorrect(pts)) * 16).astype(np.int32)
            for r in RINGS.values():
                cv.polylines(view, [to_view(board.circle_points(r, 360))], True, (0, 255, 255),
                             1, cv.LINE_AA, 4)
            rr = np.linspace(RINGS["outer_bull"], 1.0, 30)
            for a in board.sector_boundary_angles():
                dx, dy = board.direction(a)
                cv.polylines(view, [to_view(np.column_stack([dx * rr, dy * rr]))], False,
                             (255, 255, 0), 1, cv.LINE_AA, 4)
        return view

    def summary(self):
        q = self.quality
        if not q:
            return "no quality data"
        return (f"ring fit {q.get('ring_error_mm', float('nan')):.2f} mm, "
                f"wires {q.get('wire_error_mm', float('nan')):.2f} mm, "
                f"{q.get('rings_found', 0)}/6 rings")


# ----------------------------------------------------------------------------
# Main entry point
# ----------------------------------------------------------------------------
def calibration_file(cam=0):
    """calibration.json for the first camera, calibration_cam2.json, ... for the others."""
    return CALIBRATION_FILE if cam == 0 else os.path.join(HERE, f"calibration_cam{cam + 1}.json")


def calibrate(img, twenty_point=None, previous=None, log=print, path=CALIBRATION_FILE):
    """
    Calibrate on a BGR image of the board (best without darts, but a few darts are fine).

    twenty_point : image pixel inside the 20 sector. If None, the one stored in `previous`
                   (or in the file `path`) is used. Without any, calib.oriented is False and
                   you have to call calib.set_twenty(point) afterwards.
    """
    t0 = time.time()
    log = log or (lambda *a: None)
    lab = lab_image(img)

    found, best_G, best_score = _coarse_fit(img, lab, RED_RANGES, log)
    if best_G is None or best_score < 0.35:
        # pale red (see RED_RANGES_PALE) - keep whichever try matches better
        found2, G2, s2 = _coarse_fit(img, lab, RED_RANGES_PALE, log, note=" (pale red)")
        found = found or found2
        if G2 is not None and s2 > best_score:
            best_G, best_score = G2, s2
    if not found:
        raise RuntimeError("Could not find the dartboard (no red/green ring). "
                           "Is the whole board visible and well lit?")
    if best_G is None or best_score < 0.35:
        raise RuntimeError(f"The board rings could not be fitted (best match {best_score:.0%}). "
                           "Is the whole board visible and well lit?")
    G = best_G

    rings = ring_quality(lab, G)
    spreads = [v["spread_mm"] for v in rings.values()]
    offsets = [abs(v["offset_mm"]) for v in rings.values()]
    ring_err = float(np.sqrt(np.mean(np.square(spreads)) + np.mean(np.square(offsets))))

    # Turn the board so that a wire lies exactly on angle -9 deg (= a sector centre on 0 deg)
    phase, wires = wire_angles(lab, G)
    G = rotation(-(phase + 9.0)) @ G
    G /= G[2, 2]
    wire_err_deg = float(1.4826 * np.median(np.abs(wires - np.median(wires))))
    wire_err_mm = math.radians(wire_err_deg) * BOARD_RADIUS_MM * 0.6   # at a typical radius

    quality = {"rings": rings, "ring_error_mm": ring_err, "rings_found": len(rings),
               "match": round(best_score, 3),
               "wire_error_deg": wire_err_deg, "wire_error_mm": wire_err_mm,
               "wire_residuals_deg": [round(float(v), 3) for v in wires],
               "seconds": round(time.time() - t0, 2)}
    gray = cv.GaussianBlur(cv.cvtColor(img, cv.COLOR_BGR2GRAY).astype(np.float32), (0, 0), 0.8)
    corrections = measure_corrections(lab, G, gray=gray)
    wr = np.array(corrections["wire_res"])
    quality["wire_correction_max_deg"] = round(float(np.abs(wr).max()), 2)
    quality["ring_wire_mm"] = corrections.get("ring_wire_mm", {})   # wire vs. colour edge
    calib = Calibration(G, (img.shape[1], img.shape[0]), quality=quality, oriented=False,
                        corrections=corrections)

    if twenty_point is None:
        if previous is None:
            previous = Calibration.load(path)
        if previous is not None and previous.twenty_point is not None \
                and tuple(previous.image_size) == calib.image_size:
            # not the old pixel: when the camera was moved it lies in another sector now
            # (laptop 15.12.: board 130 px higher -> the 20 turned by 2 sectors, a 2 scored 3)
            twenty_point = _carry_twenty(previous, calib) if previous.oriented \
                else previous.twenty_point
    if twenty_point is not None:
        calib.set_twenty(twenty_point)

    log(f"calibration done in {quality['seconds']} s: {calib.summary()}")
    return calib


def _coarse_fit(img, lab, red_ranges, log, note=""):
    """Find the board rings with the given red thresholds.
    Returns (rings found?, best G or None, its match score)."""
    mask = red_green_mask(img, red_ranges)
    candidates = find_ring_candidates(mask)
    # Each candidate could be the double ring or the triple ring (e.g. when a dart breaks the
    # double ring). Try both, keep the fit whose edges match the photo best.
    best_G, best_score = None, 0.0
    for ellipse in candidates:
        center = find_bull(mask, ellipse)
        G0 = initial_homography(ellipse, center)
        for name in ("double_out", "triple_out"):
            G = np.diag([RINGS[name], RINGS[name], 1.0]) @ G0
            try:
                G = refine(lab, G)
            except (RuntimeError, np.linalg.LinAlgError):
                continue
            contrast = colour_contrast(lab, G)
            s = fit_score(lab, G) if contrast > 5.0 else 0.0
            if s > best_score:
                best_G, best_score = G, s
                log(f"coarse{note}: ellipse at ({ellipse[0][0]:.0f}, {ellipse[0][1]:.0f}) "
                    f"{ellipse[1][0]:.0f}x{ellipse[1][1]:.0f} px as {name}: "
                    f"match {s:.0%}, colour contrast {contrast:.0f}")
            if best_score > 0.75:
                break
        if best_score > 0.75:
            break
    return bool(candidates), best_G, best_score


CAMERA_MOVED_PX = 12.0      # board outline shifted more than this between calibrations = camera moved


def camera_moved(old, new):
    """How far (px) the board moved in the picture between two calibrations: the bull and the
    double-ring outline, so a different 20 (same board, only turned) is no move. 0.0 when there
    is no old one, the picture size changed, or it moved less than CAMERA_MOVED_PX."""
    if old is None or new is None or tuple(old.image_size) != tuple(new.image_size):
        return 0.0
    ring = board.circle_points(RINGS["double_out"], 720)
    a = apply_h(old.G_inv, ring)
    b = apply_h(new.G_inv, ring)
    bull = np.linalg.norm(apply_h(old.G_inv, [[0.0, 0.0]])[0] - apply_h(new.G_inv, [[0.0, 0.0]])[0])
    d = np.sqrt(((b[:, None, :] - a[None, :, :]) ** 2).sum(axis=2)).min(axis=1).max()
    moved = float(max(bull, d))
    return moved if moved > CAMERA_MOVED_PX else 0.0


def _image_angle(cal, angle_deg, r=0.6):
    """Image direction (radians, from the bull) and pixel of the board point at angle_deg, radius r."""
    a = math.radians(angle_deg)
    p, c = cal.to_image([[r * math.sin(a), -r * math.cos(a)], [0.0, 0.0]])
    return math.atan2(p[1] - c[1], p[0] - c[0]), (float(p[0]), float(p[1]))


def _carry_twenty(previous, calib):
    """Image point in the sector of the new (not yet oriented) calibration that lies in the
    same direction from the bull, as seen by the camera, as the 20 of `previous`. The same
    point as before when nothing moved; follows the board when the camera was shifted."""
    want, _ = _image_angle(previous, 0.0)
    best = None
    for k in range(20):
        ang, pt = _image_angle(calib, 18.0 * k)
        d = abs((ang - want + math.pi) % (2 * math.pi) - math.pi)
        if best is None or d < best[0]:
            best = (d, pt)
    return best[1]


# ----------------------------------------------------------------------------
# Test on a photo
# ----------------------------------------------------------------------------
def _pick_twenty_interactively(img, calib):
    """Show the photo with the grid, the user clicks into the 20."""
    win = "Click into the 20 sector (Esc = skip)"
    scale = min(1.0, 1400 / img.shape[1])
    shown = cv.resize(calib.draw_overlay(img, numbers=False), None, fx=scale, fy=scale)
    clicked = []
    cv.namedWindow(win)
    cv.setMouseCallback(win, lambda e, x, y, *_: clicked.append((x / scale, y / scale))
                        if e == cv.EVENT_LBUTTONDOWN else None)
    cv.imshow(win, shown)
    while not clicked:
        if cv.waitKey(30) == 27:
            break
    cv.destroyWindow(win)
    if clicked:
        calib.set_twenty(clicked[0])


def main():
    if len(sys.argv) > 1:
        path = sys.argv[1]
    else:
        folder = os.path.join(HERE, "samples", "photos")
        files = [os.path.join(folder, f) for f in os.listdir(folder)
                 if f.lower().endswith((".jpg", ".jpeg", ".png"))]
        path = max(files, key=os.path.getmtime)
    img = cv.imread(path)
    if img is None:
        sys.exit(f"Could not read {path}")
    print("image:", path)
    calib = calibrate(img)
    for name, v in calib.quality["rings"].items():
        print(f"  {name:<11} {v['rays']:4d} rays  offset {v['offset_mm']:+.2f} mm  spread {v['spread_mm']:.2f} mm")
    print(f"  wires: {calib.quality['wire_error_deg']:.3f} deg")
    if not calib.oriented:
        _pick_twenty_interactively(img, calib)
    if calib.oriented:
        calib.save()
        print("saved", CALIBRATION_FILE)
    overlay = calib.draw_overlay(img)
    top = calib.top_view(img)
    scale = min(1.0, 1400 / img.shape[1])
    cv.imshow("overlay", cv.resize(overlay, None, fx=scale, fy=scale))
    cv.imshow("top view", top)
    cv.waitKey(0)
    cv.destroyAllWindows()


if __name__ == "__main__":
    main()
