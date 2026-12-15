"""
fusion.py - one result from several cameras.

Every camera finds the new darts on its own (detection.py) and maps each tip onto the board
with its own calibration. fuse() decides which darts of the cameras are the same dart and
where it really is. Methods (FusionSettings.method):

  "nearest"  tips of different cameras closer than match_mm are one dart; positions combined
             with error ellipses (the first version, 29.11.)
  "lines"    LINE TRIANGULATION. A camera knows the LINE of a dart much better than where on
             that line the steel point ends. Mapped onto the board, the dart's image line is a
             line through the tip (the tip lies on the board plane). Darts of two cameras are
             the same dart when each tip lies on the other camera's line; the position is
             where the lines cross, helped by the tips along the lines (weighted least squares,
             a camera whose tip is far off along its line is down-weighted).
  "topview"  "lines" + TOP-VIEW OVERLAY. Every camera's change picture is looked at in board
             coordinates. Only what lies ON the board (the tip) lands at the same place in all
             cameras - the dart above the board falls on different places for every camera.
             The strongest common spot near the "lines" result becomes the tip.

The number of new darts is at most what the camera that saw the most darts found - a dart
whose tip one camera got wrong must not become an extra dart.

With one camera fuse() returns that camera's darts unchanged.
"""
import copy
import math

import cv2 as cv
import numpy as np

import board

MM = 1.0 / board.BOARD_RADIUS_MM            # one mm in board units


class FusionSettings:
    # measured on the 2-camera game of 29.11. (python evaluate.py --round throwlog/reports/20261129_154359):
    # nearest 87%, lines 87%, topview 67% (moved right darts into the next field) -> lines
    method = "lines"           # "nearest" | "lines" | "topview"
    match_mm = 25.0            # "nearest": tips closer than this are the same dart
    line_match_mm = 10.0       # "lines": a tip must lie this close to the other camera's line ...
    line_max_tip_mm = 70.0     # ... and the two tips must not be further apart than this
    sigma_across_px = 1.5      # tip error across the dart (image px) when the tip AI confirmed it
    sigma_along = 4.0          # ... along the dart it is this many times bigger
    no_ai_factor = 1.8         # tip not confirmed by the AI: error this many times bigger
    outlier_sigma = 3.0        # a tip further off along its line than this (x its error) is down-weighted
    count_rule = True          # never more darts than the camera that saw the most
    # Two cameras disagree about one dart (tips too far apart to be one dart): a camera knows
    # the LINE of its dart much better than where on the line the tip is. The dart whose tip
    # lies on the other camera's line is the right one - the other camera saw the same dart
    # but put the tip at the wrong place along it (29.11. #010: cam 1 "20" lies 8 mm from cam 2's
    # line, cam 2 "12" 64 mm from cam 1's line - the 20 was right; #160 the same with 5 / 20).
    line_vote = True
    line_vote_max_tip_mm = 150.0   # only darts this close together can be the same dart
    top_radius_mm = 10.0       # "topview": search this far around the "lines" result
    top_step_mm = 0.4          # grid step of the top view
    top_blur_mm = 0.8
    top_min_ratio = 1.6        # the common spot must be this much stronger than the area's median


S = FusionSettings()


# ----------------------------------------------------------------------------
# One camera's view of one dart
# ----------------------------------------------------------------------------
class Obs:
    def __init__(self, cam, d, cal):
        self.cam, self.d, self.cal = cam, d, cal
        self.P = np.array(d.board_xy, float)
        tip = np.array(d.tip, float)
        u = np.array(d.direction, float)
        n = float(np.linalg.norm(u))
        u = u / n if n > 1e-9 else np.array([0.0, -1.0])
        p = np.array([-u[1], u[0]])
        step = 6.0
        b0, ba, bp = cal.to_board([tip, tip - u * step, tip + p * step])
        ja, jp = (ba - b0) / step, (bp - b0) / step        # board units per image px
        nv = float(np.linalg.norm(ja))
        self.v = ja / nv if nv > 1e-12 else np.array([0.0, -1.0])   # line direction on the board
        self.n = np.array([-self.v[1], self.v[0]])                    # across the line
        s = S.sigma_across_px * (1.0 if (d.ai_used or d.ai_conf is None) else S.no_ai_factor)
        J = np.column_stack([ja, jp])
        self.cov = J @ np.diag([(S.sigma_along * s) ** 2, s ** 2]) @ J.T
        self.sig_along = math.sqrt(max(float(self.v @ self.cov @ self.v), 1e-14))

    def across_mm(self, X):
        """Distance of board point X from this camera's dart line, in mm."""
        return abs(float(self.n @ (np.asarray(X) - self.P))) / MM

    def along(self, X):
        return float(self.v @ (np.asarray(X) - self.P))


def _quality(d):
    return (bool(d.ai_used) and not d.ai_found_by_search, bool(d.ai_used), bool(d.has_flight), not d.weak,
            float(d.strength))


quality = _quality          # used by watcher.py to pick a one-camera dart


def _confident(d):
    return not d.weak and (d.ai_used or d.ai_conf is None)


# ----------------------------------------------------------------------------
# Grouping: which darts of the cameras are the same dart
# ----------------------------------------------------------------------------
def _group_nearest(obs):
    groups = []
    lim = S.match_mm * MM
    for o in sorted(obs, key=lambda o: _quality(o.d), reverse=True):
        best, best_dist = None, lim
        for g in groups:
            if o.cam in g:
                continue
            dist = min(math.dist(o.P, x.P) for x in g.values())
            if dist < best_dist:
                best, best_dist = g, dist
        if best is None:
            groups.append({o.cam: o})
        else:
            best[o.cam] = o
    return groups


def _pair_cost(a, b):
    """mm: how badly two darts of different cameras fit as one dart (None: not at all)."""
    if math.dist(a.P, b.P) / MM > S.line_max_tip_mm:
        return None
    c = max(a.across_mm(b.P), b.across_mm(a.P))
    return c if c <= S.line_match_mm else None


def _group_lines(obs):
    pairs = []
    for i, a in enumerate(obs):
        for b in obs[i + 1:]:
            if a.cam != b.cam:
                c = _pair_cost(a, b)
                if c is not None:
                    pairs.append((c, a, b))
    pairs.sort(key=lambda x: x[0])
    group_of = {id(o): {o.cam: o} for o in obs}
    for _c, a, b in pairs:
        ga, gb = group_of[id(a)], group_of[id(b)]
        if ga is gb or set(ga) & set(gb):
            continue
        if all(_pair_cost(x, y) is not None for x in ga.values() for y in gb.values()):
            ga.update(gb)
            for o in gb.values():
                group_of[id(o)] = ga
    out, seen = [], set()
    for o in obs:
        g = group_of[id(o)]
        if id(g) not in seen:
            seen.add(id(g))
            out.append(g)
    return out


# ----------------------------------------------------------------------------
# Position of one group
# ----------------------------------------------------------------------------
def _solve(members, inflate=None):
    A, b = np.zeros((2, 2)), np.zeros(2)
    for o in members:
        cov = o.cov
        if inflate and o.cam in inflate:            # tip far off along its line: keep the line only
            cov = cov + 400.0 * o.sig_along ** 2 * np.outer(o.v, o.v)
        info = np.linalg.inv(cov + np.eye(2) * 1e-12)
        A += info
        b += info @ o.P
    return np.linalg.solve(A, b)


def _position(g):
    members = list(g.values())
    if len(members) == 1:
        return members[0].P.copy(), []
    try:
        X = _solve(members)
        if S.method != "nearest":
            off = [o.cam for o in members if abs(o.along(X)) > S.outlier_sigma * o.sig_along]
            if off and len(off) < len(members):
                X = _solve(members, inflate=set(off))
                return X, off
    except np.linalg.LinAlgError:
        X = np.mean([o.P for o in members], axis=0)
    return X, []


# ----------------------------------------------------------------------------
# Top view: where do the change pictures of all cameras agree?
# ----------------------------------------------------------------------------
def _topview(X, members, diffs):
    """The strongest spot common to all cameras' change pictures within top_radius_mm of X,
    or None when there is no clear one."""
    r = S.top_radius_mm * MM
    k = int(round(S.top_radius_mm / S.top_step_mm))
    ax = np.linspace(-r, r, 2 * k + 1)
    gx, gy = np.meshgrid(ax + X[0], ax + X[1])
    pts = np.column_stack([gx.ravel(), gy.ravel()])
    prod = None
    for o in members:
        diff = diffs.get(o.cam)
        if diff is None:
            return None
        img = o.cal.to_image(pts).astype(np.float32)
        mx = img[:, 0].reshape(gx.shape)
        my = img[:, 1].reshape(gx.shape)
        v = cv.remap(diff.astype(np.float32), mx, my, cv.INTER_LINEAR, borderMode=cv.BORDER_CONSTANT)
        v = cv.GaussianBlur(v, (0, 0), S.top_blur_mm / S.top_step_mm) + 1.0
        prod = np.log(v) if prod is None else prod + np.log(v)
    prod /= len(members)                                # log of the geometric mean
    i = int(np.argmax(prod))
    peak, med = math.exp(float(prod.flat[i])), math.exp(float(np.median(prod)))
    if peak < S.top_min_ratio * med:
        return None
    iy, ix = np.unravel_index(i, prod.shape)
    return np.array([gx[iy, ix], gy[iy, ix]])


# ----------------------------------------------------------------------------
def fuse(view_darts, calibs, max_darts=3, log=None, diffs=None):
    """
    view_darts: {cam: [Dart, ...]} (scored darts of every camera that looked)
    calibs:     {cam: Calibration}
    diffs:      {cam: change picture (uint8, from DartDetector debug "diff")} - for "topview"
    Returns a list of Darts (best first). A fused dart is a copy of its best camera's Dart
    with board_xy / hit from the combined position and these extra attributes:
        cam     the camera whose picture the dart (tip, flight) belongs to
        views   [(cam, label, board_xy), ...] what every camera saw
        fused   True if more than one camera saw it
        how     how the position was found ("1 camera", "lines", "topview", ...)
    """
    for c, darts in view_darts.items():
        for d in darts:
            d.cam = c
            d.views = [(c, d.hit.label if d.hit else "?", d.board_xy)]
            d.fused = False
            d.how = "1 camera"
    looked = list(view_darts)
    if len(looked) <= 1:
        return list(view_darts[looked[0]]) if looked else []

    obs = [Obs(c, d, calibs[c]) for c in looked for d in view_darts[c] if d.board_xy is not None]
    groups = _group_nearest(obs) if S.method == "nearest" else _group_lines(obs)

    out, notes = [], []
    for g in groups:
        rep = max(g.values(), key=lambda o: _quality(o.d))
        f = copy.copy(rep.d)
        f.cam = rep.cam
        f.views = [(o.cam, o.d.hit.label if o.d.hit else "?", o.d.board_xy) for o in sorted(g.values(),
                                                                                             key=lambda o: o.cam)]
        f.fused = len(g) > 1
        f.support = len(g)
        f.confident = any(_confident(o.d) for o in g.values())
        if f.fused:
            X, off = _position(g)
            f.how = "lines" if S.method != "nearest" else "nearest"
            if off:
                f.how += f" (cam {'+'.join(str(c + 1) for c in off)} tip off its line)"
            if S.method == "topview" and diffs:
                T = _topview(X, list(g.values()), diffs)
                if T is not None:
                    X, f.how = T, f.how.replace("lines", "topview")
            f.board_xy = (float(X[0]), float(X[1]))
            f.hit = board.score(*f.board_xy)
        out.append(f)

    # one-camera darts: does the line of another camera's (also unmatched) dart go through the tip?
    for f in out:
        f.line_support = 0
    if S.line_vote:
        singles = [(f, g) for f, g in zip(out, groups) if f.support == 1]
        for f, g in singles:
            o = next(iter(g.values()))
            for f2, g2 in singles:
                o2 = next(iter(g2.values()))
                if o2.cam != o.cam and math.dist(o.P, o2.P) / MM <= S.line_vote_max_tip_mm \
                        and o2.across_mm(o.P) <= S.line_match_mm:
                    f.line_support += 1
            if f.line_support:
                f.how = f"1 camera, on the line of {f.line_support} other"

    # a dart seen by only one of several cameras: kept only when that camera is sure
    # (the other cameras may not see it because another dart hides it)
    kept = [f for f in out if f.support > 1 or f.confident]
    kept.sort(key=lambda f: (f.support, f.line_support, _quality(f)), reverse=True)
    if S.count_rule:
        most = max(len(view_darts[c]) for c in looked)
        if len(kept) > most:
            notes.append(f"{len(kept) - most} extra (more than any camera saw)")
        kept = kept[:most]
    dropped = [f for f in out if f not in kept]
    if log and dropped:
        log(f"fusion: ignored {', '.join(f.views[0][1] + ' (cam %d)' % (f.cam + 1) for f in dropped)}"
            + (" - " + "; ".join(notes) if notes else " - seen by one camera only and not confirmed"))
    return kept[:max_darts]
